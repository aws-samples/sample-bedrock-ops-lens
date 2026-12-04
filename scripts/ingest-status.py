#!/usr/bin/env python3
"""Say what the initial ingestion actually did, separately from the deployment.

A stack can deploy cleanly while ingestion fails: deploy.sh used to print the
raw result and then "DEPLOYED", so a collection failure (for example a Region
list that could not be reached) went unnoticed until the dashboard showed spend
with no usage. This turns one `aws lambda invoke` into a verdict:

    ok          every module completed (or the selected OU scope is empty)
    incomplete  a module stopped at its time budget and resumes on the next run
    partial     at least one module failed
    failed      the function could not be invoked, or raised
    unknown     the result could not be read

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


def verdict(invoke_rc: int, meta_text: str, result_text: str) -> tuple[str, str, list[str]]:
    """(state, one-line summary, detail lines) for one ingester invocation."""
    if invoke_rc != 0:
        return "failed", f"could not be invoked (aws lambda invoke exited {invoke_rc})", []

    meta = _load(meta_text)
    meta = meta if isinstance(meta, dict) else {}
    result = _load(result_text)

    function_error = meta.get("FunctionError")
    status_code = meta.get("StatusCode")
    if function_error or (status_code is not None and status_code != 200):
        kind = ""
        if isinstance(result, dict) and result.get("errorType"):
            kind = f": {str(result['errorType'])[:80]}"
        why = f"FunctionError {function_error}" if function_error else f"HTTP {status_code}"
        return "failed", f"failed inside Lambda ({why}{kind})", []

    if not isinstance(result, dict) or not isinstance(result.get("runs"), list):
        return "unknown", "returned a result that could not be read", []

    runs = [r for r in result["runs"] if isinstance(r, dict)]
    details: list[str] = []
    for run in runs:
        line = f"{str(run.get('module', '?')):<20} rc={run.get('rc')}"
        if run.get("elapsed_s") is not None:
            line += f"  {run['elapsed_s']}s"
        if run.get("incomplete_reason"):
            line += f"  ({run['incomplete_reason']})"
        details.append(line)
    for note in result.get("config_problems") or []:
        first, *rest = str(note).splitlines()
        details.append(f"config: {first}")
        details.extend(f"        {line}" for line in rest)

    incomplete = [r for r in runs
                  if r.get("rc") == 2 and r.get("incomplete_reason") == "time_budget"]
    failed = [r for r in runs if r.get("rc") not in (0, None) and r not in incomplete]
    names = lambda rows: ", ".join(str(r.get("module", "?")) for r in rows)  # noqa: E731

    if failed:
        summary = f"partially failed: {names(failed)}"
        if incomplete:
            summary += f"; incomplete (time budget): {names(incomplete)}"
        return "partial", summary, details
    if not runs:
        if result.get("skipped_reason") == "empty_ou_scope":
            return "ok", "skipped: the selected OU scope has no accounts", details
        return "partial", "ran no modules", details
    if incomplete:
        return ("incomplete",
                f"incomplete (time budget): {names(incomplete)}; "
                "the remaining work resumes on the next run", details)
    if result.get("status") not in (None, "ok"):
        return "partial", f"reported status '{result.get('status')}'", details
    return "ok", f"completed: {len(runs)} modules", details


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--invoke-rc", type=int, required=True)
    parser.add_argument("--meta", required=True, help="stdout/stderr of aws lambda invoke")
    parser.add_argument("--result", required=True, help="function response payload file")
    parser.add_argument("--summary-out", required=True,
                        help="file to write '<state>' and '<summary>' lines to")
    args = parser.parse_args()

    def read(path: str) -> str:
        try:
            return Path(path).read_text()
        except OSError:
            return ""

    state, summary, details = verdict(args.invoke_rc, read(args.meta), read(args.result))
    for line in details:
        print(f"      {line}")
    Path(args.summary_out).write_text(f"{state}\n{summary}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
