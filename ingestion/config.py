#!/usr/bin/env python3
"""
Bedrock Ops Lens — config loader.

Reads `config.yaml` (project root, customer-edited) and exposes a typed
view of the settings. Env vars override individual fields at runtime.

Region preset resolution lives here so every consumer (ingesters, setup
scripts, CDK stack inputs) gets the same expanded list.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

try:
    import yaml
except ImportError:
    print(
        "FATAL: PyYAML not installed. Install with: pip install pyyaml",
        file=sys.stderr,
    )
    raise


# ---------------------------------------------------------------------------
# Region presets
# ---------------------------------------------------------------------------
REGION_PRESETS: dict[str, list[str]] = {
    "us-major":   ["us-east-1", "us-east-2", "us-west-2"],
    "us-eu-apac": [
        "us-east-1", "us-east-2", "us-west-2",
        "eu-west-1", "eu-west-2", "eu-central-1",
        "ap-southeast-1", "ap-northeast-1",
    ],
    # "all" is resolved at runtime via account:ListRegions — see resolve_regions().
}


def _live_discover_regions(session=None) -> list[str]:
    """Live-discover every region enabled in the running account, filtered
    to the ones where Bedrock is reachable. Used when preset=all."""
    import boto3
    s = session or boto3._get_default_session() or boto3.Session()
    # account:ListRegions enumerates every region enabled in the running account.
    # Falls back to the static AWS-published list if the API isn't available.
    try:
        client = s.client("account")
        out: list[str] = []
        paginator = client.get_paginator("list_regions")
        for page in paginator.paginate(RegionOptStatusContains=["ENABLED", "ENABLED_BY_DEFAULT"]):
            for r in page.get("Regions", []) or []:
                out.append(r["RegionName"])
        if out:
            return sorted(set(out))
    except Exception:
        pass
    # Fallback: union of all preset values + a few extras.
    return sorted(set(
        REGION_PRESETS["us-eu-apac"]
        + ["eu-west-3", "ap-south-1", "ap-northeast-2", "ca-central-1", "sa-east-1"]
    ))


# ---------------------------------------------------------------------------
# Typed config view
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MonitoredAccountsConfig:
    mode: str = "single"            # "single" | "explicit" | "discover-org" | "discover-ou"
    ids: tuple[str, ...] = ()       # explicit: 12-digit account IDs
    ou_ids: tuple[str, ...] = ()    # discover-ou: OU IDs (child OUs included at resolution time)


@dataclass(frozen=True)
class MonitoredRegionsConfig:
    preset: str = "us-eu-apac"      # "us-major" | "us-eu-apac" | "all" | "explicit"
    regions: tuple[str, ...] = ()   # used only when preset == "explicit"


@dataclass(frozen=True)
class InvocationLoggingConfig:
    enabled: bool = True
    text_data: bool = True
    image_data: bool = False
    embedding_data: bool = False
    video_data: bool = False


@dataclass(frozen=True)
class OpsReviewConfig:
    bedrock_region: str = "us-east-1"
    bedrock_model_id: str = "us.anthropic.claude-opus-5"


@dataclass(frozen=True)
class IamConfig:
    reader_role_name: str = "BedrockOpsLensReader"
    external_id: str = ""


@dataclass(frozen=True)
class Config:
    deploy_region: str = "us-east-1"
    # Optional accountId -> friendly-name overrides from config.yaml
    # (`account_names:` map). Highest-precedence source for dim_account —
    # zero IAM, works in every deployment mode, and lets a customer label
    # accounts however they like regardless of the org name.
    account_names: dict = field(default_factory=dict)
    monitored_accounts: MonitoredAccountsConfig = field(default_factory=MonitoredAccountsConfig)
    monitored_regions: MonitoredRegionsConfig = field(default_factory=MonitoredRegionsConfig)
    invocation_logging: InvocationLoggingConfig = field(default_factory=InvocationLoggingConfig)
    ops_review: OpsReviewConfig = field(default_factory=OpsReviewConfig)
    iam: IamConfig = field(default_factory=IamConfig)

    def resolved_regions(self, session=None) -> list[str]:
        """Expand the regions preset into a concrete list."""
        cfg = self.monitored_regions
        if cfg.preset == "explicit":
            return list(cfg.regions)
        if cfg.preset == "all":
            return _live_discover_regions(session)
        if cfg.preset in REGION_PRESETS:
            return list(REGION_PRESETS[cfg.preset])
        # Unknown preset — fall back to default list and warn. deploy.sh rejects
        # this before deploying (scripts/check-config.py); a running stack keeps
        # the historical fallback rather than starting to fail.
        errors, _ = config_problems(self)
        hint = errors[0] if errors else f"unknown monitored_regions preset '{cfg.preset}'"
        print(f"WARN: {hint}\nWARN: collecting from the default us-eu-apac Regions "
              "until this is corrected", file=sys.stderr)
        return list(REGION_PRESETS["us-eu-apac"])


# ---------------------------------------------------------------------------
# List values and validation
# ---------------------------------------------------------------------------
VALID_REGION_PRESETS = ("us-major", "us-eu-apac", "all", "explicit")
# Shape only (us-east-1, us-gov-west-1, ap-southeast-2). Whether Bedrock is
# offered in a Region is for the API to say; this catches typos and mis-typed
# YAML before they become nine unreachable endpoints.
_REGION_RE = re.compile(r"[a-z]{2}(-[a-z]+)+-[0-9]{1,2}")


def _as_list(value, key: str) -> list[str]:
    """A YAML list, or one value / comma-separated text, as a list of strings.

    `regions: us-east-1` is a STRING in YAML, and iterating a string yields its
    characters. The ingester then called `monitoring.u.amazonaws.com`,
    `monitoring.s.amazonaws.com`, ... for every module, collected no usage, and
    the dashboard showed billed spend with nothing to attribute it to. Accept
    the single-value spelling instead of exploding it.
    """
    if value is None:
        return []
    if isinstance(value, (bool, dict, float)):
        raise ValueError(
            f"{key} must be a list, for example [a, b] (got {type(value).__name__})")
    items = value if isinstance(value, (list, tuple)) else [value]
    out: list[str] = []
    for item in items:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            raise ValueError(
                f"{key} must be a list of plain values, for example [a, b] "
                f"(found {type(item).__name__})")
        out.extend(part.strip() for part in str(item).split(",") if part.strip())
    return out


def _account_ids(value, key: str) -> list[str]:
    """Account IDs as text.

    YAML reads an unquoted ID as a number. One that starts with 0 then loses its
    leading zeros (or is read as octal) and cannot be recovered, so it must be
    quoted. A 12-digit number never came from such an ID and is accepted.
    """
    items = value if isinstance(value, (list, tuple)) else ([] if value is None else [value])
    for item in items:
        if isinstance(item, int) and not isinstance(item, bool) and len(str(item)) != 12:
            raise ValueError(
                f'{key}: quote account IDs, for example "012345678901". An unquoted ID '
                "that starts with 0 is read as a number and loses its leading zeros")
    return _as_list(value, key)


def _section(raw: dict, name: str) -> dict:
    value = raw.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a mapping of settings (see config.example.yaml)")
    return value


def config_problems(cfg: "Config") -> tuple[list[str], list[str]]:
    """(errors, warnings) for Region settings that cannot work as written.

    Errors can never collect anything; warnings are settings that are silently
    ignored. Account scope is validated where the deployment state is known
    (scripts/deployment-scope.py), because an update keeps the running scope.
    """
    errors: list[str] = []
    warnings: list[str] = []
    regs = cfg.monitored_regions
    if regs.preset not in VALID_REGION_PRESETS:
        try:
            named = _as_list(regs.preset, "monitored_regions.preset")
        except ValueError:
            named = []
        if named and all(_REGION_RE.fullmatch(r) for r in named):
            errors.append(
                f"monitored_regions.preset: '{regs.preset}' is a Region, not a preset. Use:\n"
                f"  preset: explicit\n"
                f"  regions: [{', '.join(named)}]")
        else:
            errors.append(
                f"monitored_regions.preset: unknown preset '{regs.preset}'. "
                f"Use one of: {', '.join(VALID_REGION_PRESETS)}")
    elif regs.preset == "explicit":
        if not regs.regions:
            errors.append(
                "monitored_regions: preset 'explicit' needs at least one Region, "
                "for example regions: [us-east-1]")
        for r in regs.regions:
            if not _REGION_RE.fullmatch(r):
                errors.append(
                    f"monitored_regions.regions: '{r}' is not an AWS Region name "
                    "(expected a name like us-east-1)")
    elif regs.regions:
        warnings.append(
            f"monitored_regions.regions ({', '.join(regs.regions)}) is ignored because "
            f"preset is '{regs.preset}'. Set preset: explicit to collect only from that list")
    return errors, warnings


def check_file(path: str | Path) -> tuple[list[str], list[str]]:
    """Validate config.yaml as written, ignoring environment overrides.

    The file is baked into the Lambda image, so this is what a deployment will
    run with. Returns (errors, warnings); never raises for a bad file.
    """
    p = Path(path)
    try:
        cfg = load_config(p, env={})
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark is not None else ""
        return [f"{p.name} is not valid YAML{where}: {getattr(e, 'problem', None) or e}"], []
    except ValueError as e:
        return [str(e)], []
    return config_problems(cfg)


# ---------------------------------------------------------------------------
# Load
# ---------------------------------------------------------------------------
def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _env_bool(key: str, default: bool) -> bool:
    v = os.environ.get(key)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _env_str(key: str, default: str) -> str:
    return os.environ.get(key, default)


def load_config(path: str | Path | None = None, env=None) -> Config:
    """Load config.yaml from the project root (or `path`). Missing file
    is OK — returns defaults with env-var overrides applied.

    `env` is the mapping overrides are read from (default: the process
    environment). Pass `{}` to see the file exactly as written."""
    env = os.environ if env is None else env

    def _env_str(key: str, default):
        return env.get(key, default)

    def _env_bool(key: str, default: bool) -> bool:
        v = env.get(key)
        if v is None:
            return default
        return str(v).strip().lower() in ("1", "true", "yes", "on")

    p = Path(path) if path else (_project_root() / "config.yaml")
    raw: dict = {}
    if p.exists():
        with p.open() as fh:
            raw = yaml.safe_load(fh) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{p.name} must be a mapping of settings (see config.example.yaml)")

    # ---- env overrides -----------------------------------------------------
    deploy_region = _env_str("DEPLOY_REGION", raw.get("deploy_region", "us-east-1"))

    accts_raw = _section(raw, "monitored_accounts")
    accts_mode = _env_str("MONITORED_ACCOUNTS_MODE", accts_raw.get("mode", "single"))
    accts_ids_env = env.get("MONITORED_ACCOUNTS_IDS")
    accts_ids = tuple(_account_ids(
        accts_ids_env if accts_ids_env is not None else accts_raw.get("ids"),
        "monitored_accounts.ids"))
    if any(not re.fullmatch(r"[0-9]{12}", a) for a in accts_ids):
        raise ValueError("monitored_accounts.ids must contain only 12-digit account IDs")
    ou_ids_env = env.get("MONITORED_OU_IDS")
    ou_ids = tuple(_as_list(
        ou_ids_env if ou_ids_env is not None else accts_raw.get("ou_ids"),
        "monitored_accounts.ou_ids"))
    if any(not re.fullmatch(r"(ou-[0-9a-z]{4,32}-[0-9a-z]{8,32}|r-[0-9a-z]{4,32})", o) for o in ou_ids):
        raise ValueError("monitored_accounts.ou_ids must contain valid OU/root IDs")
    accts = MonitoredAccountsConfig(mode=accts_mode, ids=accts_ids, ou_ids=ou_ids)

    regs_raw = _section(raw, "monitored_regions")
    regs_preset = _env_str("MONITORED_REGIONS_PRESET", regs_raw.get("preset", "us-eu-apac"))
    regs_explicit_env = env.get("MONITORED_REGIONS_LIST", "")
    regs_explicit = tuple(_as_list(
        regs_explicit_env if regs_explicit_env else regs_raw.get("regions"),
        "monitored_regions.regions"))
    regs = MonitoredRegionsConfig(preset=str(regs_preset), regions=regs_explicit)

    log_raw = raw.get("invocation_logging") or {}
    log = InvocationLoggingConfig(
        enabled=        _env_bool("INVOCATION_LOGGING_ENABLED", log_raw.get("enabled", True)),
        text_data=      _env_bool("INVOCATION_LOG_TEXT",        log_raw.get("text_data", True)),
        image_data=     _env_bool("INVOCATION_LOG_IMAGE",       log_raw.get("image_data", False)),
        embedding_data= _env_bool("INVOCATION_LOG_EMBEDDING",   log_raw.get("embedding_data", False)),
        video_data=     _env_bool("INVOCATION_LOG_VIDEO",       log_raw.get("video_data", False)),
    )

    or_raw = raw.get("ops_review") or {}
    op = OpsReviewConfig(
        bedrock_region=   _env_str("BEDROCK_REGION",   or_raw.get("bedrock_region", "us-east-1")),
        bedrock_model_id= _env_str("BEDROCK_MODEL_ID", or_raw.get("bedrock_model_id",
                                                                   "us.anthropic.claude-opus-5")),
    )

    iam_raw = raw.get("iam") or {}
    iam = IamConfig(
        reader_role_name= _env_str("BEDROCK_OPS_LENS_ROLE_NAME", iam_raw.get("reader_role_name", "BedrockOpsLensReader")),
        external_id=      _env_str("BEDROCK_OPS_LENS_EXTERNAL_ID", iam_raw.get("external_id", "")),
    )

    names_raw = raw.get("account_names") or {}
    account_names = {str(k).strip(): str(v).strip()
                     for k, v in names_raw.items()
                     if str(k).strip().isdigit() and len(str(k).strip()) == 12 and str(v).strip()}

    return Config(
        deploy_region=deploy_region,
        account_names=account_names,
        monitored_accounts=accts,
        monitored_regions=regs,
        invocation_logging=log,
        ops_review=op,
        iam=iam,
    )


# ---------------------------------------------------------------------------
# CLI for ad-hoc inspection — `python -m ingestion.config`
# ---------------------------------------------------------------------------
def main() -> int:
    cfg = load_config()
    print(f"deploy_region:       {cfg.deploy_region}")
    print(f"monitored_accounts:  mode={cfg.monitored_accounts.mode}, "
          f"ids={list(cfg.monitored_accounts.ids)}")
    print(f"monitored_regions:   preset={cfg.monitored_regions.preset}, "
          f"resolved={cfg.resolved_regions()}")
    print(f"invocation_logging:  enabled={cfg.invocation_logging.enabled}, "
          f"text={cfg.invocation_logging.text_data}, "
          f"image={cfg.invocation_logging.image_data}, "
          f"embedding={cfg.invocation_logging.embedding_data}, "
          f"video={cfg.invocation_logging.video_data}")
    print(f"ops_review:          region={cfg.ops_review.bedrock_region}, "
          f"model={cfg.ops_review.bedrock_model_id}")
    print(f"iam:                 reader_role={cfg.iam.reader_role_name}, "
          f"external_id={'<set>' if cfg.iam.external_id else '<empty>'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
