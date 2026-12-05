#!/usr/bin/env python3
"""
Account discovery + cross-account session helper for Bedrock Ops Lens
ingestion.

Four account sources, picked by argv:

  1. --accounts ID,ID,...    Explicit comma-separated list (testing, small fleets).
  2. --accounts-config FILE  JSON file: {"accounts": [{"accountId": "123", "name": "..."}]}
  3. --discover-org          Calls organizations:ListAccounts from the running
                             credentials. Requires the central account to be
                             the AWS Organizations management account, or a
                             delegated administrator for Organizations.
  4. --discover-ou OU,OU     Calls organizations:ListAccountsForParent for each
                             OU (and its child OUs). Same credential requirement
                             as --discover-org, but collection stays inside the
                             OUs the reader roles were rolled out to. Resolution
                             failure is an error, never a silent widening to the
                             whole organization or narrowing to one account.

For each discovered accountId, the ingester needs a boto3.Session that
makes API calls AS that account. The session is constructed via:

   sts:AssumeRole(
     RoleArn='arn:aws:iam::<accountId>:role/BedrockOpsLensReader',
     ExternalId=<optional, set in env>,
   )

The role must already exist in the target account. Its owner can deploy
infra/monitored-account-role.yaml directly or manage the equivalent IAM role
through their own workflow; StackSets are an optional deployment method.

Special case: if accountId == the running credentials' account, we skip
the assume-role and use the running credentials directly (the role would
have to exist in the central account too, which is unnecessary churn for
the development loop). Cross-account behavior is identical regardless;
this just removes one IAM dependency for the home account.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError


DEFAULT_ROLE_NAME = os.environ.get("BEDROCK_OPS_LENS_ROLE_NAME", "BedrockOpsLensReader")
DEFAULT_EXTERNAL_ID = os.environ.get("BEDROCK_OPS_LENS_EXTERNAL_ID", "")
DEFAULT_SESSION_TTL_SECONDS = int(os.environ.get("BEDROCK_OPS_LENS_SESSION_TTL", "3600"))


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MonitoredAccount:
    accountId: str
    name: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> "MonitoredAccount":
        return cls(accountId=str(d["accountId"]).strip(), name=d.get("name", ""))


# ---------------------------------------------------------------------------
# Discovery — three sources
# ---------------------------------------------------------------------------
def discover_from_list(csv: str) -> list[MonitoredAccount]:
    out: list[MonitoredAccount] = []
    for piece in (csv or "").split(","):
        a = piece.strip()
        if a.isdigit() and len(a) == 12:
            out.append(MonitoredAccount(accountId=a))
    return out


def discover_from_file(path: str) -> list[MonitoredAccount]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"accounts config not found: {path}")
    raw = json.loads(p.read_text())
    accts = raw.get("accounts") or raw   # allow bare list or {"accounts":[...]}
    if not isinstance(accts, list):
        raise ValueError(f"{path} must contain a list (or {{accounts: [...]}})")
    return [MonitoredAccount.from_dict(a) for a in accts]


def discover_from_org() -> list[MonitoredAccount]:
    """List all ACTIVE accounts in the Organization. Requires the running
    credentials to be in the management account (or a delegated administrator)."""
    org = boto3.client(
        "organizations",
        config=Config(retries={"max_attempts": 5, "mode": "adaptive"}),
    )
    out: list[MonitoredAccount] = []
    paginator = org.get_paginator("list_accounts")
    for page in paginator.paginate():
        for a in page.get("Accounts", []) or []:
            if a.get("State", a.get("Status")) == "ACTIVE":
                out.append(MonitoredAccount(accountId=a["Id"], name=a.get("Name", "")))
    return out


def discover_from_ous(ou_ids: Iterable[str]) -> list[MonitoredAccount]:
    """List ACTIVE accounts under the given OUs, including nested child OUs.

    Membership is resolved on every run, so accounts that join or leave an OU
    are picked up without reconfiguration (service-managed StackSets with
    auto-deployment add the reader role to joiners the same way). Raises on
    any Organizations error: scope must never silently change."""
    ids = [o.strip() for o in ou_ids if o and o.strip()]
    if not ids:
        raise ValueError("discover-ou needs at least one OU ID (MONITORED_OU_IDS / monitored_accounts.ou_ids)")
    org = boto3.client(
        "organizations",
        config=Config(retries={"max_attempts": 5, "mode": "adaptive"}),
    )
    out: dict[str, MonitoredAccount] = {}
    seen_parents: set[str] = set()
    pending = list(ids)
    while pending:
        parent = pending.pop(0)
        if parent in seen_parents:
            continue
        seen_parents.add(parent)
        for page in org.get_paginator("list_accounts_for_parent").paginate(ParentId=parent):
            for a in page.get("Accounts", []) or []:
                if a.get("State", a.get("Status")) == "ACTIVE":
                    out.setdefault(a["Id"], MonitoredAccount(accountId=a["Id"], name=a.get("Name", "")))
        for page in org.get_paginator("list_organizational_units_for_parent").paginate(ParentId=parent):
            for ou in page.get("OrganizationalUnits", []) or []:
                pending.append(ou["Id"])
    return list(out.values())


# ---------------------------------------------------------------------------
# Assume-role
# ---------------------------------------------------------------------------
class _SessionCache:
    """Process-local cache of assumed-role sessions, keyed by accountId.

    Sessions expire when their underlying STS credentials expire (the
    refresh_using mechanism handles that automatically). We re-use the
    same Session across CW Metrics + Service Quotas + Invocation logs in a
    single ingestion run."""
    def __init__(self) -> None:
        self._cache: dict[str, boto3.Session] = {}
        self._sts = boto3.client(
            "sts",
            config=Config(retries={"max_attempts": 5, "mode": "adaptive"}),
        )
        # Cache the running creds' account so we can short-circuit self-assume.
        try:
            self._self_account = self._sts.get_caller_identity()["Account"]
        except (BotoCoreError, ClientError) as e:
            raise RuntimeError(f"failed to read caller identity: {e}") from e

    @property
    def self_account(self) -> str:
        return self._self_account

    def session_for(self, account_id: str, role_name: str = DEFAULT_ROLE_NAME,
                     external_id: str = DEFAULT_EXTERNAL_ID) -> boto3.Session:
        cached = self._cache.get(account_id)
        if cached is not None:
            return cached

        # Self-account short-circuit, UNLESS the operator has explicitly
        # opted in to "always assume-role" for testing the cross-account
        # path against the central account itself.
        force_assume = os.environ.get("BEDROCK_OPS_LENS_FORCE_ASSUME_SELF") in ("1", "true", "yes")
        if account_id == self._self_account and not force_assume:
            # Use the running credentials directly. Functionally identical to
            # assume-role into self, but avoids requiring the role to exist
            # in the central account.
            session = boto3.Session()
            self._cache[account_id] = session
            return session

        role_arn = f"arn:aws:iam::{account_id}:role/{role_name}"
        kwargs: dict = dict(
            RoleArn=role_arn,
            RoleSessionName=f"bedrock-ops-lens-{int(datetime.now(timezone.utc).timestamp())}",
            DurationSeconds=DEFAULT_SESSION_TTL_SECONDS,
        )
        if external_id:
            kwargs["ExternalId"] = external_id

        resp = self._sts.assume_role(**kwargs)
        creds = resp["Credentials"]
        session = boto3.Session(
            aws_access_key_id=creds["AccessKeyId"],
            aws_secret_access_key=creds["SecretAccessKey"],
            aws_session_token=creds["SessionToken"],
        )
        self._cache[account_id] = session
        return session


# Singleton — keeps assumed-role creds alive across all ingester modules in
# a given process.
_session_cache: _SessionCache | None = None


def session_cache() -> _SessionCache:
    global _session_cache
    if _session_cache is None:
        _session_cache = _SessionCache()
    return _session_cache


def session_for(account_id: str, role_name: str = DEFAULT_ROLE_NAME,
                 external_id: str = DEFAULT_EXTERNAL_ID) -> boto3.Session:
    return session_cache().session_for(account_id, role_name, external_id)


def new_session_cache() -> _SessionCache:
    """A session cache that is not shared with the rest of the process.

    For on-demand callers in long-lived warm processes, where the process-wide
    cache would hand out an assumed-role session after its STS credentials
    expired."""
    return _SessionCache()


# ---------------------------------------------------------------------------
# CLI for ad-hoc inspection
# ---------------------------------------------------------------------------
def _add_common_args(ap: argparse.ArgumentParser) -> None:
    src = ap.add_mutually_exclusive_group()
    src.add_argument(
        "--accounts",
        help="comma-separated 12-digit account IDs (overrides config/discovery)",
    )
    src.add_argument(
        "--accounts-config",
        help="JSON file with {\"accounts\": [{\"accountId\": \"123\", \"name\": \"...\"}]}",
    )
    src.add_argument(
        "--discover-org", action="store_true",
        help="enumerate every ACTIVE account via organizations:ListAccounts",
    )
    src.add_argument(
        "--discover-ou", metavar="OU_ID[,OU_ID]",
        help="enumerate ACTIVE accounts under these OUs (and child OUs) via "
             "organizations:ListAccountsForParent",
    )
    ap.add_argument(
        "--role-name", default=DEFAULT_ROLE_NAME,
        help=f"cross-account role name (default: {DEFAULT_ROLE_NAME}; env BEDROCK_OPS_LENS_ROLE_NAME)",
    )
    ap.add_argument(
        "--external-id", default=DEFAULT_EXTERNAL_ID,
        help="external ID passed in sts:AssumeRole (env BEDROCK_OPS_LENS_EXTERNAL_ID)",
    )


def discover_accounts(args) -> list[MonitoredAccount]:
    """Resolve the active account-source argv into a list of MonitoredAccount.

    Precedence (first match wins):
      1. --accounts CSV         (explicit args override everything)
      2. --accounts-config FILE (explicit args override everything)
      3. --discover-org / --discover-ou (explicit args override everything)
      4. config.yaml monitored_accounts.mode + ids / ou_ids
      5. Default: just the running credentials' account.

    discover-ou never falls back: a membership lookup failure raises, so the
    run fails visibly instead of collecting from a different set of accounts.
    """
    if getattr(args, "accounts", None):
        return discover_from_list(args.accounts)
    if getattr(args, "accounts_config", None):
        return discover_from_file(args.accounts_config)
    if getattr(args, "discover_org", False):
        return discover_from_org()
    if getattr(args, "discover_ou", None):
        return discover_from_ous(str(args.discover_ou).split(","))

    # Missing config is handled by load_config's defaults. Invalid config must
    # propagate: its intended scope may only be declared in the YAML file.
    from .config import load_config
    cfg = load_config()
    if cfg.monitored_accounts.mode == "discover-ou":
        return discover_from_ous(cfg.monitored_accounts.ou_ids)   # strict: no fallback
    m = cfg.monitored_accounts.mode
    if m == "explicit":
        # An explicit scope with no IDs is not "the caller's account": falling
        # through to it silently changed which account was collected.
        if not cfg.monitored_accounts.ids:
            raise ValueError(
                "monitored_accounts mode is 'explicit' but no account IDs are configured")
        return [MonitoredAccount(accountId=a) for a in cfg.monitored_accounts.ids]
    if m == "discover-org":
        try:
            return discover_from_org()
        except Exception:
            pass  # Preserve the legacy discover-org fallback.

    sc = session_cache()
    return [MonitoredAccount(accountId=sc.self_account, name="(running creds)")]


def main() -> int:
    """Stand-alone CLI for inspecting which accounts will be ingested.
    Useful for verifying StackSet rollout: `python -m ingestion.accounts --discover-org`."""
    ap = argparse.ArgumentParser(description="Inspect monitored-account discovery.")
    _add_common_args(ap)
    ap.add_argument(
        "--probe-assume", action="store_true",
        help="also call sts:AssumeRole on each discovered account and print the result",
    )
    args = ap.parse_args()

    accts = discover_accounts(args)
    print(f"Discovered {len(accts)} account(s):")
    for a in accts:
        print(f"  {a.accountId}  {a.name}")

    if args.probe_assume:
        print("\nProbing assume-role on each...")
        for a in accts:
            try:
                s = session_for(a.accountId, role_name=args.role_name, external_id=args.external_id)
                ident = s.client("sts").get_caller_identity()
                print(f"  ✓ {a.accountId}  → {ident['Arn']}")
            except (BotoCoreError, ClientError) as e:
                print(f"  ✗ {a.accountId}  → {type(e).__name__}: {e}")

    return 0


if __name__ == "__main__":
    sys.exit(main())


# ---------------------------------------------------------------------------
# Account-name resolution (008) — feeds dim_account
# ---------------------------------------------------------------------------
def resolve_account_names(accounts: list[MonitoredAccount],
                          config_names: dict | None = None) -> list[tuple[str, str, str]]:
    """Resolve a friendly name for each monitored account.

    Chain (first hit wins), per account:
      1. config.yaml `account_names` map        → source 'config'
      2. name already carried on MonitoredAccount (org ListAccounts in
         discover-org mode, or the accounts-file `name` field) → 'org'
      3. account:GetAccountInformation via the reader role (works WITHOUT
         Organizations — each account reports its own name; requires the
         permission in the reader role, present in new deployments) → 'account_api'
      4. unresolved → omitted (UI shows the bare ID)

    Returns [(accountId, name, source)] for resolved accounts only.
    Failures are per-account and non-fatal — name resolution must never
    break ingestion.
    """
    if not accounts:
        return []
    config_names = config_names or {}
    out: list[tuple[str, str, str]] = []
    sc = session_cache()
    for a in accounts:
        if a.accountId in config_names:
            out.append((a.accountId, config_names[a.accountId], "config"))
            continue
        if a.name and a.name != "(running creds)":
            out.append((a.accountId, a.name, "org"))
            continue
        try:
            sess = sc.session_for(a.accountId)
            info = sess.client("account").get_account_information()
            name = (info.get("AccountName") or "").strip()
            if name:
                out.append((a.accountId, name, "account_api"))
        except Exception:  # noqa: BLE001 — missing permission / no role: skip
            pass
    return out


async def upsert_dim_account(conn, resolved: list[tuple[str, str, str]]) -> int:
    """Write resolved names into dim_account (self-creating for existing
    stacks — DDL must stay identical to db/schema.sql)."""
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dim_account (
            accountId    TEXT PRIMARY KEY,
            account_name TEXT NOT NULL,
            source       TEXT NOT NULL DEFAULT '',
            refreshed_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    if not resolved:
        return 0
    await conn.executemany(
        """
        INSERT INTO dim_account (accountId, account_name, source, refreshed_at)
        VALUES ($1, $2, $3, now())
        ON CONFLICT (accountId) DO UPDATE SET
            account_name = EXCLUDED.account_name,
            source       = EXCLUDED.source,
            refreshed_at = now()
        """,
        resolved,
    )
    return len(resolved)


def metric_window(days: int, now: datetime | None = None) -> tuple[datetime, datetime]:
    """The (start, end) window every CloudWatch ingester must use.

    CloudWatch aligns GetMetricData buckets to the requested StartTime, NOT to
    the wall clock. Every ingester used to pass `start = now() - days`, so a run
    at 03:37 produced Period=3600 buckets stamped 16:37, 17:37, ... and
    Period=86400 buckets stamped 03:37 — then stored them with `ts.hour` and
    `ts.date()`, labelling a 16:37-17:37 window as "hour 16" and an
    03:37-to-03:37 window as a calendar day.

    Measured on real Bedrock traffic (us-east-1, Claude Haiku 4.5):

        request start 03:00  ->  bucket 2026-09-09T16:00  =   236,840
        request start 03:37  ->  bucket 2026-09-09T16:37  =   496,302
        daily, start 03:00   ->  4,556,604
        daily, start 03:37   ->  4,752,045      (4.3% apart)

    So the same traffic produced different stored numbers depending on the
    MINUTE the ingester happened to run, hourly peaks were attributed to the
    wrong hour, and re-running the ingester silently rewrote history. A
    reconciliation against CloudWatch disagreed on 140 of 163 overlapping hours.

    Flooring START to UTC midnight fixes both grains at once: midnight is also an
    hour boundary, so 3600s buckets land on :00 and 86400s buckets land on
    midnight. END stays at `now` on purpose — bucket alignment depends only on
    StartTime, so keeping it live preserves the current partial hour/day instead
    of throwing away the freshest data.
    """
    now = now or datetime.now(timezone.utc)
    end = now
    start = (now - timedelta(days=days)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return start, end
