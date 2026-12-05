#!/usr/bin/env python3
"""
AgentCore CloudWatch metrics ingester (G2 — Agents & MCP tab).

Reads the AWS/Bedrock-AgentCore namespace (service-provided metrics:
Runtime, Gateway, Memory, built-in Tools) plus the `bedrock-agentcore`
EMF namespace (ADOT-instrumented agent custom metrics), and populates
f_daily_agentcore.

Verified metric names (docs, 2026-07): Runtime → Invocations, SessionCount,
ActiveSessionCount, Latency, Throttles, SystemErrors, UserErrors.
Gateway → per-tool breakdown via the `Name` dimension, target type via
`TargetType` (MCP|Lambda|OpenAPI), plus TargetExecutionTime.

Generic metric-per-row schema: AgentCore is a young service whose metric
set moves fast; a column per metric would need an ALTER per launch.
Stat map is explicit (counts → Sum, latency → p50/p99/avg) — never blindly
percentile a count metric.

Semantics: REPLACE upsert (rolling window re-read, like cw_metrics.py).
Table self-created (schema-init custom resource doesn't re-run on
image-only redeploys).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg
import boto3
from botocore.config import Config

from .accounts import metric_window, _add_common_args, discover_accounts, session_for
from .outcomes import note_metric_status, require_metric_data

DEFAULT_DB_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://bedrock_lens:bedrock_lens_dev@localhost:5432/bedrock_lens",
)

NAMESPACES = ["AWS/Bedrock-AgentCore", "bedrock-agentcore"]

# metric name → list of stats to pull. Explicit map: counts get Sum,
# latency gets percentiles. Unknown metric names default to Sum only.
LATENCY_RE = re.compile(r"latency|duration|time", re.IGNORECASE)
COUNT_STATS = ["Sum"]
LATENCY_STATS = ["Average", "p50", "p99"]

def _cw_client(region: str, session: boto3.Session | None = None):
    s = session or boto3._get_default_session()
    return s.client("cloudwatch", region_name=region,
                    config=Config(retries={"max_attempts": 5, "mode": "adaptive"}))


async def _ensure_agentcore_table(conn: asyncpg.Connection) -> None:
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS f_daily_agentcore (
            event_date      DATE NOT NULL,
            accountId       TEXT NOT NULL,
            region          TEXT NOT NULL,
            namespace       TEXT NOT NULL,
            resource_type   TEXT NOT NULL,
            resource_id     TEXT NOT NULL,
            metric_name     TEXT NOT NULL,
            stat            TEXT NOT NULL,
            value           DOUBLE PRECISION NOT NULL,
            PRIMARY KEY (event_date, accountId, region, namespace,
                         resource_type, resource_id, metric_name, stat)
        )
    """)
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_f_daily_agentcore_res "
        "ON f_daily_agentcore (resource_type, resource_id, event_date)")
    # How much of each stored day was read from CloudWatch, and when, per account
    # and Region. _replace_target uses it to decide which of two reads of a day
    # stands.
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS f_daily_agentcore_snapshot (
            accountId       TEXT NOT NULL,
            region          TEXT NOT NULL,
            event_date      DATE NOT NULL,
            snapshot_at     TIMESTAMPTZ NOT NULL,
            covered_through TIMESTAMPTZ,
            PRIMARY KEY (accountId, region, event_date)
        )
    """)
    # A deployment that already created the table before it had this column.
    await conn.execute(
        "ALTER TABLE f_daily_agentcore_snapshot ADD COLUMN IF NOT EXISTS covered_through TIMESTAMPTZ")


def _classify(dims: dict) -> tuple[str, str]:
    """(resource_type, resource_id) from a metric's dimension set.

    ARN values identify the resource directly — dimension NAMES vary
    (Resource/Service/Name all may carry the ARN), so classify by value.
    """
    for v in dims.values():
        for marker, rtype in ((":runtime/", "runtime"),
                              (":gateway/", "gateway"),
                              (":memory/", "memory")):
            if marker in v:
                return rtype, v.split(marker, 1)[1]
    if dims.get("TargetType"):
        return "tool", dims.get("Name", dims["TargetType"])
    for k in ("Operation", "AggregateOperation", "ItemType"):
        if k in dims:
            return "operation", dims[k]
    if dims:
        k = sorted(dims.keys())[0]
        return "other", f"{k}={dims[k]}"
    return "account", "__all__"


# ListMetrics returns only metrics that reported within the last two weeks.
# One day of margin on the days that may be wiped and reloaded.
LIST_METRICS_SAFE_DAYS = 13


def _discover(cw, namespace: str) -> list[tuple[str, dict]]:
    combos: list[tuple[str, dict]] = []
    paginator = cw.get_paginator("list_metrics")
    for page in paginator.paginate(Namespace=namespace):
        for m in page["Metrics"]:
            dims = {d["Name"]: d["Value"] for d in m.get("Dimensions", [])}
            combos.append((m["MetricName"], dims))
    return combos


def _get_metric_data(cw, queries: list[dict], start: datetime, end: datetime) -> dict[str, dict]:
    out: dict[str, dict] = {}
    statuses: dict[str, str] = {}
    CHUNK = 500
    for i in range(0, len(queries), CHUNK):
        batch = queries[i:i + CHUNK]
        next_token = None
        while True:
            kwargs: dict[str, Any] = dict(
                StartTime=start, EndTime=end,
                MetricDataQueries=batch, ScanBy="TimestampAscending",
            )
            if next_token:
                kwargs["NextToken"] = next_token
            resp = cw.get_metric_data(**kwargs)
            for r in resp["MetricDataResults"]:
                note_metric_status(statuses, r)
                cur = out.setdefault(r["Id"], {"timestamps": [], "values": []})
                cur["timestamps"].extend(r.get("Timestamps", []))
                cur["values"].extend(r.get("Values", []))
            next_token = resp.get("NextToken")
            if not next_token:
                break
    # A Forbidden or failed query returns no datapoints and raises nothing.
    require_metric_data(statuses, [q["Id"] for q in queries])
    return out


async def _fetch_target(cw, account: str, region: str,
                        start: datetime, end: datetime) -> tuple[datetime, list[tuple]]:
    """Read every namespace for one account and Region. Returns the moment the
    read began and the rows; a query CloudWatch did not answer raises, so a
    returned snapshot is complete. Nothing stored is touched here."""
    snapshot_at = datetime.now(timezone.utc)
    rows: list[tuple] = []
    for namespace in NAMESPACES:
        combos = _discover(cw, namespace)
        if not combos:
            print(f"  [{account}/{region}] {namespace}: no metrics — skipping")
            continue
        print(f"  [{account}/{region}] {namespace}: {len(combos)} metric/dim combos")

        queries, meta = [], {}
        qn = 0
        for name, dims in combos:
            stats = LATENCY_STATS if LATENCY_RE.search(name) else COUNT_STATS
            for stat in stats:
                qid = f"a{qn}"; qn += 1
                queries.append({
                    "Id": qid,
                    "MetricStat": {
                        "Metric": {
                            "Namespace": namespace, "MetricName": name,
                            "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()],
                        },
                        "Period": 86400, "Stat": stat,
                    },
                    "ReturnData": True,
                })
                meta[qid] = (name, stat, dims)

        raw = _get_metric_data(cw, queries, start, end)

        for qid, (name, stat, dims) in meta.items():
            rtype, rid = _classify(dims)
            for ts, v in zip(raw.get(qid, {}).get("timestamps", []),
                             raw.get(qid, {}).get("values", [])):
                d = ts.astimezone(timezone.utc).date()
                rows.append((d, account, region, namespace, rtype, rid,
                             name, stat.lower(), float(v)))
    return snapshot_at, rows


def _covered_days(start: datetime, end: datetime) -> list:
    """The UTC days a window covers. CloudWatch's EndTime is exclusive, so a
    window that ends exactly at midnight does not include that day; one that
    ends later in the day includes it as a partial day."""
    first = start.astimezone(timezone.utc).date()
    last = (end.astimezone(timezone.utc) - timedelta(microseconds=1)).date()
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def _covered_through(day, end: datetime) -> datetime:
    """How far into UTC day `day` a window ending at `end` reads: the end of the
    window, or the end of the day when the window runs past it."""
    next_midnight = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(days=1)
    return min(end.astimezone(timezone.utc), next_midnight)


def _stored_read_stands(stored, covered_through: datetime, snapshot_at: datetime) -> bool:
    """Whether the read already stored for a day stands against a new one.

    The read that covers more of the day stands. A whole run shares one window
    end, so a scheduled run that reaches an account late can hold a shorter view
    of today than a manual run that started after it; taking the later read
    alone let that shorter view replace 100 invocations with 40. At equal
    coverage the later read stands, which is how a genuine downward revision or
    an empty day replaces what was stored. A row written before coverage was
    recorded is compared on read time alone.
    """
    covered = stored["covered_through"]
    if covered is not None and covered != covered_through:
        return covered > covered_through
    return stored["snapshot_at"] >= snapshot_at


async def _replace_target(conn: asyncpg.Connection, account: str, region: str,
                          snapshot: tuple[datetime, list[tuple]],
                          start: datetime, end: datetime) -> int:
    """Store a complete snapshot, day by day, except the days for which a better
    read is already stored.

    Two runs for the same account and Region can overlap (a scheduled run and a
    manual backfill). Each used to delete the window and insert what it had
    read, so the run that finished last won: a run that saw nothing could erase
    rows a newer run had just saved.

    For each stored day, f_daily_agentcore_snapshot keeps how far into the day
    it was read and when. Under a transaction lock per account and Region, this
    snapshot is applied to each day it covers unless the stored read stands
    (see _stored_read_stands: more of the day first, then the later read):

      * same window, read earlier, committing last: nothing is written and the
        newer rows stay;
      * a read of today up to 10:00 arriving after a read up to 10:03: today is
        left alone, and the other days are written normally;
      * a 90-day backfill overlapped by a newer one-day run: the backfill keeps
        the newer day and still stores the other 89, which the regular 14-day
        schedule would never read again;
      * a full-day read replaces a partial one, including with nothing when
        CloudWatch has nothing for that day.

    The lock is held only for this short transaction, never during the read.

    Only covered days are touched (see _covered_days: the end of the window is
    exclusive). Of those, rows are deleted before the insert only on the days
    ListMetrics can vouch for (LIST_METRICS_SAFE_DAYS); older days are upserted.
    """
    snapshot_at, rows = snapshot
    days = _covered_days(start, end)
    if not days:
        return 0
    wipe_from = max(days[0], days[-1] - timedelta(days=LIST_METRICS_SAFE_DAYS - 1))
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))",
                           f"agentcore:{account}:{region}")
        stored = await conn.fetch(
            "SELECT event_date, snapshot_at, covered_through FROM f_daily_agentcore_snapshot "
            "WHERE accountId=$1 AND region=$2 AND event_date >= $3 AND event_date <= $4",
            account, region, days[0], days[-1])
        kept = {r["event_date"] for r in stored
                if _stored_read_stands(r, _covered_through(r["event_date"], end), snapshot_at)}
        fresh = [d for d in days if d not in kept]
        if not fresh:
            print(f"  [{account}/{region}] a better read is already stored for every day of this "
                  "window; nothing is written")
            return 0
        if kept:
            print(f"  [{account}/{region}] keeping {len(kept)} day(s) for which a better read is stored")
        wipe = [d for d in fresh if d >= wipe_from]
        if wipe:
            await conn.execute(
                "DELETE FROM f_daily_agentcore WHERE accountId=$1 AND region=$2 "
                "AND event_date = ANY($3::date[])",
                account, region, wipe)
        fresh_days = set(fresh)
        keep = [r for r in rows if r[0] in fresh_days]
        if keep:
            await conn.executemany(
                """
                INSERT INTO f_daily_agentcore (
                    event_date, accountId, region, namespace,
                    resource_type, resource_id, metric_name, stat, value
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
                ON CONFLICT (event_date, accountId, region, namespace,
                             resource_type, resource_id, metric_name, stat)
                DO UPDATE SET value = EXCLUDED.value
                """,
                keep,
            )
        await conn.executemany(
            """
            INSERT INTO f_daily_agentcore_snapshot
                (accountId, region, event_date, snapshot_at, covered_through)
            VALUES ($1,$2,$3,$4,$5)
            ON CONFLICT (accountId, region, event_date)
            DO UPDATE SET snapshot_at = EXCLUDED.snapshot_at,
                          covered_through = EXCLUDED.covered_through
            """,
            [(account, region, d, snapshot_at, _covered_through(d, end)) for d in fresh])
    print(f"  [{account}/{region}] upserted {len(keep)} f_daily_agentcore rows")
    return len(keep)


async def _ingest_target(conn: asyncpg.Connection, account: str, region: str,
                          session, start: datetime, end: datetime) -> int:
    # Fetch everything first. The stored window used to be deleted before the
    # first CloudWatch call, so a denied or failed query left this account and
    # Region with no observations at all until a later run succeeded.
    snapshot = await _fetch_target(_cw_client(region, session), account, region, start, end)
    return await _replace_target(conn, account, region, snapshot, start, end)


async def main() -> int:
    ap = argparse.ArgumentParser(description="Ingest AgentCore CW metrics.")
    _add_common_args(ap)
    ap.add_argument("--regions", default="")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--db-url", default=DEFAULT_DB_URL)
    args = ap.parse_args()

    accts = discover_accounts(args)
    if not accts:
        print("ERROR: no monitored accounts resolved", file=sys.stderr)
        return 2
    if args.regions:
        regions = [r.strip() for r in args.regions.split(",") if r.strip()]
    else:
        try:
            from .config import load_config
            regions = load_config().resolved_regions()
        except Exception:
            regions = ["us-east-1"]
    if not regions:
        from .outcomes import NO_REGIONS_MESSAGE
        print(NO_REGIONS_MESSAGE, file=sys.stderr)
        return 1

    # Hour/midnight-aligned window — CloudWatch buckets align to StartTime, so an
    # unaligned start mislabels every hourly and daily bucket. See
    # accounts.metric_window for the measured evidence.
    start, end = metric_window(args.days)

    conn = await asyncpg.connect(args.db_url)
    total = 0
    # A skipped account or a denied Region is a failure of this run, not a note
    # in the log: returning 0 here reported full coverage after collecting none.
    failures: list[tuple[str, str, str]] = []
    try:
        await _ensure_agentcore_table(conn)
        for monitored in accts:
            acct = monitored.accountId
            try:
                session = session_for(acct, role_name=args.role_name,
                                      external_id=args.external_id)
            except Exception as e:
                print(f"  [{acct}] SKIP — sts:AssumeRole failed: {e}")
                failures.append((acct, "*", f"sts:AssumeRole failed: {type(e).__name__}"))
                continue
            for region in regions:
                try:
                    total += await _ingest_target(conn, acct, region,
                                                   session, start, end)
                except Exception as e:
                    print(f"  [{acct}/{region}] ERROR: {type(e).__name__}: {e}")
                    failures.append((acct, region, type(e).__name__))
    finally:
        await conn.close()
    from .outcomes import failed_pairs, record_coverage
    record_coverage("cw_agentcore", len(accts) * len(regions), failed_pairs(failures, len(regions)))
    if failures:
        print(f"DONE with {len(failures)} failure(s); {total} agentcore rows.")
        return 1
    print(f"DONE. {total} agentcore rows.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
