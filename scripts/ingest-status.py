#!/usr/bin/env python3
"""Say what the initial ingestion actually did, separately from the deployment.

A stack can deploy cleanly while ingestion fails: deploy.sh used to print the
raw result and then "DEPLOYED", so a collection failure (for example a Region
list that could not be reached) went unnoticed until the dashboard showed spend
with no usage. This turns one `aws lambda invoke` into a verdict:

    ok          every module completed (or the selected OU scope is empty)
    incomplete  a module stopped at its time budget and resumes on the next run
    partial     a module failed, covered no account/Region pair, or the run's
                configuration cannot work as written
    failed      the function could not be invoked, or raised
    unknown     the result could not be read

and a hint for the operator: `logs` when the function ran (its CloudWatch log
has the detail) or `invoke` when it never started (the log has nothing).

The handler already separates a failed module from one that ran out of time
(`rc == 2` with `incomplete_reason: time_budget`); the same rule is used here.
Error payloads are summarized by type only. Module output can contain resource
names, so the full text stays in CloudWatch Logs.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

STATES = ("ok", "incomplete", "partial", "failed", "unknown")


def _load(text: str):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _invoke_failure(invoke_rc: int, err_text: str) -> tuple[str, str]:
    """(summary, hint) for an `aws lambda invoke` that exited non-zero. Only a
    fixed phrase is shown; the CLI's own message can name resources."""
    text = (err_text or "").lower()
    if "accessdenied" in text or "not authorized" in text:
        return ("was rejected before the function started: these credentials may not "
                "invoke it (lambda:InvokeFunction)"), "invoke"
    if "resourcenotfound" in text or "function not found" in text:
        return "could not start: the ingester function was not found", "invoke"
    if "timeout" in text or "timed out" in text:
        return ("did not return before the CLI stopped waiting; the function may "
                "still be running"), "logs"
    return f"could not be invoked (aws lambda invoke exited {invoke_rc})", "invoke"


def verdict(invoke_rc: int, meta_text: str, result_text: str,
            err_text: str = "") -> tuple[str, str, list[str], str]:
    """(state, one-line summary, detail lines, hint) for one ingester invocation."""
    if invoke_rc != 0:
        summary, hint = _invoke_failure(invoke_rc, err_text)
        return "failed", summary, [], hint

    meta = _load(meta_text)
    result = _load(result_text)
    if not isinstance(meta, dict):
        # deploy.sh asks for JSON, but never let an unreadable metadata block
        # turn a function error into "unknown".
        meta = {"FunctionError": "Unhandled"} if "FunctionError" in (meta_text or "") else {}

    function_error = meta.get("FunctionError")
    status_code = meta.get("StatusCode")
    if function_error or (status_code is not None and status_code != 200):
        kind = ""
        if isinstance(result, dict):
            if "Task timed out" in str(result.get("errorMessage", "")):
                kind = ": the function timed out"
            elif result.get("errorType"):
                kind = f": {str(result['errorType'])[:80]}"
        why = f"FunctionError {function_error}" if function_error else f"HTTP {status_code}"
        return "failed", f"failed inside Lambda ({why}{kind})", [], "logs"

    if not isinstance(result, dict) or not isinstance(result.get("runs"), list):
        return "unknown", "returned a result that could not be read", [], "logs"

    runs = [r for r in result["runs"] if isinstance(r, dict)]
    details: list[str] = []
    for run in runs:
        line = f"{str(run.get('module', '?')):<20} rc={run.get('rc')}"
        if run.get("elapsed_s") is not None:
            line += f"  {run['elapsed_s']}s"
        if run.get("incomplete_reason"):
            line += f"  ({run['incomplete_reason']})"
        if run.get("pairs_attempted") is not None:
            attempted = int(run["pairs_attempted"])
            line += (f"  {attempted - int(run.get('pairs_failed') or 0)}/{attempted} "
                     "account/Region pairs collected")
            if run.get("pairs_skipped"):
                line += f", {int(run['pairs_skipped'])} skipped (Region not supported)"
        details.append(line)
    config_errors = [str(n) for n in (result.get("config_problems") or [])]
    for label, notes in (("config error", config_errors),
                         ("config warning", result.get("config_warnings") or [])):
        for note in notes:
            first, *rest = str(note).splitlines()
            details.append(f"{label}: {first}")
            details.extend(f"        {line}" for line in rest)

    incomplete = [r for r in runs
                  if r.get("rc") == 2 and r.get("incomplete_reason") == "time_budget"]
    failed = [r for r in runs if r.get("rc") not in (0, None) and r not in incomplete]
    # A collector that set out to cover account/Region pairs and covered none
    # did not complete, whatever its return code says.
    uncovered = [r for r in runs if r.get("pairs_attempted") == 0
                 and not r.get("pairs_skipped") and r not in failed]
    names = lambda rows: ", ".join(str(r.get("module", "?")) for r in rows)  # noqa: E731

    if failed or uncovered:
        parts = []
        if failed:
            parts.append(f"partially failed: {names(failed)}")
        if uncovered:
            parts.append(f"collected from no account/Region pairs: {names(uncovered)}")
        if incomplete:
            parts.append(f"incomplete (time budget): {names(incomplete)}")
        return "partial", "; ".join(parts), details, "logs"
    if not runs:
        if result.get("skipped_reason") == "empty_ou_scope" and not config_errors:
            return "ok", "skipped: the selected OU scope has no accounts", details, "none"
        return "partial", "ran no modules", details, "logs"
    if config_errors:
        return ("partial",
                "ran with a configuration that cannot work: "
                + config_errors[0].splitlines()[0], details, "logs")
    if incomplete:
        # The next run resumes from the recorded objects, but only inside its
        # lookback window: older pending work needs a wider backfill.
        return ("incomplete",
                f"incomplete (time budget): {names(incomplete)}; the next run resumes it, "
                "and anything older than that run's lookback needs a backfill", details, "logs")
    if result.get("status") not in (None, "ok"):
        return "partial", f"reported status '{result.get('status')}'", details, "logs"
    return "ok", f"completed: {len(runs)} modules", details, "none"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--invoke-rc", type=int, required=True)
    parser.add_argument("--meta", required=True, help="stdout/stderr of aws lambda invoke")
    parser.add_argument("--result", required=True, help="function response payload file")
    parser.add_argument("--invoke-err", default="",
                        help="stderr of aws lambda invoke, kept apart from the metadata")
    parser.add_argument("--summary-out", required=True,
                        help="file to write '<state>', '<summary>' and '<hint>' lines to")
    args = parser.parse_args()

    def read(path: str) -> str:
        try:
            return Path(path).read_text()
        except OSError:
            return ""

    state, summary, details, hint = verdict(
        args.invoke_rc, read(args.meta), read(args.result),
        read(args.invoke_err) if args.invoke_err else "")
    for line in details:
        print(f"      {line}")
    Path(args.summary_out).write_text(f"{state}\n{summary}\n{hint}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
