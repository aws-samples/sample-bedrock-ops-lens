"""Explicit outcomes shared by ingesters and their Lambda runner."""
from enum import IntEnum


class IngestOutcome(IntEnum):
    # Retain CLI exit code 2, but use identity (not equality) in the runner:
    # a plain return 2 or argparse's SystemExit(2) is still an error.
    TIME_BUDGET_EXHAUSTED = 2


# ---------------------------------------------------------------------------
# Coverage. A collector that loops over accounts and Regions can finish with
# rc=0 after doing no work at all (an empty Region list) or after every call was
# denied and merely logged. The runner needs the number of (account, Region)
# pairs a module set out to collect and how many of them failed, so "completed"
# is never reported for zero coverage.
# ---------------------------------------------------------------------------
_COVERAGE: dict[str, dict] = {}


def record_coverage(module: str, attempted: int, failed: int, skipped: int = 0) -> None:
    """`attempted` pairs the collector set out to collect, `failed` of those, and
    `skipped` pairs it does not apply to (a Region the service is not in). A
    skipped pair is not collected and is not a failure; it is reported so that
    "0 collected" and "1 of 1 collected" are never said about a Region the
    collector never called."""
    _COVERAGE[module] = {"pairs_attempted": int(attempted), "pairs_failed": int(failed)}
    if skipped:
        _COVERAGE[module]["pairs_skipped"] = int(skipped)


def take_coverage(module: str) -> dict:
    return _COVERAGE.pop(module, {})


def failed_pairs(failures, region_count: int) -> int:
    """(account, region, message) failures as a pair count; region '*' is a
    whole account (its role could not be assumed)."""
    return sum(region_count if region == "*" else 1 for _acct, region, _msg in failures)


class MetricDataIncomplete(RuntimeError):
    """CloudWatch answered GetMetricData without the data for some queries."""


def note_metric_status(statuses: dict, result: dict) -> None:
    """Remember a query's latest StatusCode. Pages before the last one report
    PartialData, so the final page's status is the one that counts. A result
    that carries no StatusCode is recorded as exactly that."""
    statuses[result["Id"]] = result.get("StatusCode") or "no StatusCode"


def require_metric_data(statuses: dict, query_ids) -> None:
    """Raise unless CloudWatch reported every query Complete, in so many words.

    GetMetricData does not raise when it may not read a metric or fails to read
    it. It returns the query with StatusCode Forbidden or InternalError and no
    datapoints, which is indistinguishable from a metric with no traffic unless
    the status is read. A result with no StatusCode at all, or no result for a
    query, is not known to be complete either: accepting it let a Guardrails
    response carrying only an Id replace 55 stored text units with zero.
    """
    bad: dict[str, int] = {}
    total = 0
    for qid in query_ids:
        total += 1
        status = statuses.get(qid, "no result returned")
        if status != "Complete":
            bad[status] = bad.get(status, 0) + 1
    if bad:
        detail = ", ".join(f"{status} for {n}" for status, n in sorted(bad.items()))
        raise MetricDataIncomplete(
            f"CloudWatch did not return data for {sum(bad.values())} of {total} "
            f"metric queries ({detail}); the results of this batch were not written")


NO_REGIONS_MESSAGE = ("ERROR: no Regions to collect from: monitored_regions resolved to an "
                      "empty list. Check monitored_regions in config.yaml and any "
                      "MONITORED_REGIONS_* override on the function")
