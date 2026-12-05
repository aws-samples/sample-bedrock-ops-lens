"""deploy.sh reports the stack and the initial ingestion separately.

It used to print the raw ingester result and then "DEPLOYED". A deployment whose
metrics collection failed in every Region therefore looked successful, and the
first sign of trouble was a dashboard with spend and no usage.

Run: .venv/bin/python -m pytest tests/test_ingest_status.py -q
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ingest_status", ROOT / "scripts/ingest-status.py")
ingest_status = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ingest_status)

OK_META = json.dumps({"StatusCode": 200, "ExecutedVersion": "$LATEST"})


def _result(runs, **extra):
    return json.dumps({"runs": runs, **extra})


def test_all_modules_ok():
    state, summary, details, _hint = ingest_status.verdict(0, OK_META, _result(
        [{"module": "cw_metrics", "rc": 0, "elapsed_s": 5.2}, {"module": "cost", "rc": 0}],
        status="ok", failed_count=0))
    assert (state, summary) == ("ok", "completed: 2 modules")
    assert any("cw_metrics" in d and "rc=0" in d for d in details)


def test_a_failed_module_is_named():
    state, summary, _, _hint = ingest_status.verdict(0, OK_META, _result(
        [{"module": "model_lifecycle", "rc": 1}, {"module": "cw_metrics", "rc": 1},
         {"module": "cost", "rc": 0}, {"module": "quotas", "rc": "error"}],
        status="partial", failed_count=3))
    assert state == "partial"
    assert summary == "partially failed: model_lifecycle, cw_metrics, quotas"


def test_a_time_budget_stop_is_incomplete_not_failed():
    state, summary, _, _hint = ingest_status.verdict(0, OK_META, _result(
        [{"module": "cw_metrics", "rc": 0},
         {"module": "invocation_logs", "rc": 2, "incomplete_reason": "time_budget"}],
        status="incomplete", failed_count=0))
    assert state == "incomplete"
    assert "invocation_logs" in summary and "next run resumes it" in summary
    assert "backfill" in summary, "work older than the next run's lookback is not resumed"


def test_a_plain_rc_2_is_a_failure_and_failures_take_precedence():
    state, summary, _, _hint = ingest_status.verdict(0, OK_META, _result(
        [{"module": "quotas", "rc": 2},
         {"module": "invocation_logs", "rc": 2, "incomplete_reason": "time_budget"}]))
    assert state == "partial"
    assert summary == "partially failed: quotas; incomplete (time budget): invocation_logs"


def test_function_error_is_read_from_the_invocation_metadata():
    meta = json.dumps({"StatusCode": 200, "FunctionError": "Unhandled"})
    payload = json.dumps({"errorType": "RuntimeError",
                          "errorMessage": "postgresql://user:hunter2@db.internal/lens refused"})
    state, summary, details, _hint = ingest_status.verdict(0, meta, payload)
    assert state == "failed"
    assert "FunctionError Unhandled" in summary and "RuntimeError" in summary
    assert "hunter2" not in summary and details == [], "error text stays in CloudWatch Logs"


def test_invoke_failure_and_unreadable_output():
    assert ingest_status.verdict(254, "An error occurred (AccessDenied)", "")[0] == "failed"
    assert ingest_status.verdict(0, OK_META, "not json")[0] == "unknown"
    assert ingest_status.verdict(0, OK_META, json.dumps({"status": "ok"}))[0] == "unknown"


def test_empty_ou_scope_is_not_a_failure_but_no_modules_otherwise_is():
    state, summary, _, _hint = ingest_status.verdict(0, OK_META, _result([], skipped_reason="empty_ou_scope"))
    assert state == "ok" and "no accounts" in summary
    assert ingest_status.verdict(0, OK_META, _result([]))[0] == "partial"


def test_config_problems_from_the_handler_are_shown():
    _, _, details, _hint = ingest_status.verdict(0, OK_META, _result(
        [{"module": "cw_metrics", "rc": 1}],
        config_problems=["monitored_regions.regions: 'u' is not an AWS Region name"]))
    assert any(d.startswith("config error: monitored_regions.regions") for d in details)


def test_handler_status_is_not_overridden_to_ok():
    state, _, _, _hint = ingest_status.verdict(0, OK_META, _result(
        [{"module": "cost", "rc": 0}], status="partial"))
    assert state == "partial"


# ------------------------------------------------------------- deploy.sh wiring
@pytest.fixture
def deploy_step(tmp_path):
    """Run deploy.sh's real ingestion step and final banner with a fake AWS CLI."""
    src = (ROOT / "deploy.sh").read_text()
    step = 'INGESTER_NAME="${MAIN_STACK}-ingester"' + src.split(
        'INGESTER_NAME="${MAIN_STACK}-ingester"', 1)[1].split("\nDASHBOARD_URL=", 1)[0]
    banner = 'echo "✅ STACK DEPLOYED"' + src.split('echo "✅ STACK DEPLOYED"', 1)[1].split(
        "# Tell the operator how to actually GET IN", 1)[0]
    script = tmp_path / "step.sh"
    script.write_text("set -euo pipefail\n" + step + "\n" + banner)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws = bin_dir / "aws"
    aws.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys
args = sys.argv[1:]
assert args[:2] == ["lambda", "invoke"], args
if os.environ.get("FAKE_INVOKE_RC"):
    print("An error occurred (AccessDeniedException) when calling the Invoke operation: "
          "User is not authorized to perform: lambda:InvokeFunction", file=sys.stderr)
    raise SystemExit(int(os.environ["FAKE_INVOKE_RC"]))
assert args[args.index("--output") + 1] == "json", "metadata must not depend on the CLI's default format"
print("urllib3 warning: this goes to stderr and must not corrupt the metadata", file=sys.stderr)
open(args[-1], "w").write(os.environ["FAKE_PAYLOAD"])
print(os.environ.get("FAKE_META", json.dumps({"StatusCode": 200})))
''')
    aws.chmod(0o755)

    def run(payload="", **extra):
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "TMPDIR": str(tmp_path),
               "ROOT": str(ROOT), "ER_PY": sys.executable, "MAIN_STACK": "BedrockOpsLens-example",
               "REGION": "us-east-1", "DASHBOARD_URL": "https://example.invalid",
               "COGNITO_DOMAIN": "example", "FAKE_PAYLOAD": payload, **extra}
        return subprocess.run(["/bin/bash", str(script)], env=env, capture_output=True,
                              text=True, timeout=30)
    return run


def test_deploy_reports_a_collection_failure_next_to_the_deployed_stack(deploy_step):
    done = deploy_step(_result([{"module": "cw_metrics", "rc": 1, "elapsed_s": 5.2},
                                {"module": "cost", "rc": 0}], status="partial", failed_count=1))
    assert done.returncode == 0, done.stderr
    out = done.stdout
    assert "✅ STACK DEPLOYED" in out
    assert "initial ingestion partially failed: cw_metrics" in out
    assert "aws logs tail /aws/lambda/BedrockOpsLens-example-ingester" in out
    assert "cw_metrics" in out.split("module results:")[1].split("✅")[0]


def test_deploy_reports_a_clean_ingestion_without_a_warning(deploy_step):
    done = deploy_step(_result([{"module": "cw_metrics", "rc": 0}], status="ok", failed_count=0))
    assert done.returncode == 0, done.stderr
    assert "Ingestion:   initial ingestion completed: 1 modules" in done.stdout
    assert "⚠️" not in done.stdout


def test_deploy_reports_a_function_error_and_an_invoke_failure(deploy_step):
    done = deploy_step(json.dumps({"errorType": "RuntimeError", "errorMessage": "boom"}),
                       FAKE_META=json.dumps({"StatusCode": 200, "FunctionError": "Unhandled"}))
    assert "⚠️  initial ingestion failed inside Lambda (FunctionError Unhandled: RuntimeError)" in done.stdout
    done = deploy_step(FAKE_INVOKE_RC="254")
    assert done.returncode == 0, done.stderr
    assert "⚠️  initial ingestion was rejected before the function started" in done.stdout
    # The function never ran, so its log has nothing: do not send the operator there.
    assert "aws logs tail" not in done.stdout
    assert "Fix the invocation, then run a manual ingest" in done.stdout


def test_deploy_says_when_ingestion_was_skipped(deploy_step):
    done = deploy_step(SKIP_INITIAL_INGEST="1")
    assert done.returncode == 0, done.stderr
    assert "Ingestion:   initial ingestion not run (SKIP_INITIAL_INGEST is set)" in done.stdout


# --------------------------------------------------------------------------- #
# Review findings: success must not be reported for zero coverage
# --------------------------------------------------------------------------- #
def test_a_run_whose_configuration_cannot_work_is_not_ok():
    """Lambda env MONITORED_REGIONS_PRESET=explicit with no Region list: the
    collectors made zero regional calls, Cost Explorer completed, and the banner
    said "completed". That recreates the original "spend but no usage" symptom."""
    state, summary, details, hint = ingest_status.verdict(0, OK_META, _result(
        [{"module": "cost", "rc": 0}], status="partial",
        config_problems=["monitored_regions: preset 'explicit' needs at least one Region, "
                         "for example regions: [us-east-1]"]))
    assert state == "partial" and hint == "logs"
    assert summary.startswith("ran with a configuration that cannot work: monitored_regions")
    assert any(d.startswith("config error:") for d in details)


def test_a_collector_that_covered_no_account_region_pair_is_not_ok():
    state, summary, details, _ = ingest_status.verdict(0, OK_META, _result(
        [{"module": "cw_metrics", "rc": 0, "pairs_attempted": 0, "pairs_failed": 0},
         {"module": "cost", "rc": 0}], status="ok"))
    assert state == "partial"
    assert summary == "collected from no account/Region pairs: cw_metrics"
    assert any("0/0 account/Region pairs collected" in d for d in details)


def test_coverage_is_shown_per_collector():
    _, _, details, _ = ingest_status.verdict(0, OK_META, _result(
        [{"module": "cw_metrics", "rc": 1, "pairs_attempted": 6, "pairs_failed": 2}]))
    assert any("4/6 account/Region pairs collected" in d for d in details)


def test_a_config_warning_alone_does_not_fail_the_run():
    state, _, details, _ = ingest_status.verdict(0, OK_META, _result(
        [{"module": "cost", "rc": 0}], status="ok",
        config_warnings=["monitored_regions.regions (eu-west-1) is ignored because preset is 'us-major'"]))
    assert state == "ok"
    assert any(d.startswith("config warning:") for d in details)


# --------------------------------------------------------------------------- #
# Review findings: CLI formatting must not hide what actually happened
# --------------------------------------------------------------------------- #
def test_text_formatted_metadata_does_not_turn_a_function_error_into_unknown():
    """An operator whose CLI defaults to text output got unparseable metadata,
    and an unhandled timeout became "returned a result that could not be read"."""
    text_meta = "200\tUnhandled\t$LATEST\nFunctionError: Unhandled"
    payload = json.dumps({"errorMessage": "2026-12-03T00:00:00Z abc Task timed out after 900.00 seconds"})
    state, summary, _, hint = ingest_status.verdict(0, text_meta, payload)
    assert state == "failed" and hint == "logs"
    assert summary == "failed inside Lambda (FunctionError Unhandled: the function timed out)"


@pytest.mark.parametrize("stderr,expected,hint", [
    ("An error occurred (AccessDeniedException) when calling the Invoke operation: User: arn:aws:iam::"
     "111111111111:user/x is not authorized to perform: lambda:InvokeFunction",
     "was rejected before the function started", "invoke"),
    ("An error occurred (ResourceNotFoundException) when calling the Invoke operation: Function not found",
     "the ingester function was not found", "invoke"),
    ("Read timeout on endpoint URL: https://lambda.us-east-1.amazonaws.com/...",
     "did not return before the CLI stopped waiting", "logs"),
    ("something else entirely", "could not be invoked (aws lambda invoke exited 254)", "invoke"),
])
def test_an_invoke_that_never_started_the_function_is_told_apart(stderr, expected, hint):
    state, summary, details, got_hint = ingest_status.verdict(254, "", "", stderr)
    assert state == "failed" and got_hint == hint
    assert expected in summary
    assert "111111111111" not in summary and details == [], "the CLI's own text is not echoed"


def test_deploy_keeps_stderr_out_of_the_metadata_and_asks_for_json():
    src = (ROOT / "deploy.sh").read_text()
    invoke = src.split('aws lambda invoke \\\n        --function-name "$INGESTER_NAME"', 1)[1].split("INGEST_RC=$?", 1)[0]
    assert "--output json" in invoke
    assert '>"$INGEST_META" 2>"$INGEST_ERR"' in invoke
    pipeline = (ROOT / "setup-pipeline.sh").read_text()
    assert "--output json" in pipeline.split("AWS_MAX_ATTEMPTS=1 aws lambda invoke", 1)[1].split("RC=$?", 1)[0]
