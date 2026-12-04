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
    state, summary, details = ingest_status.verdict(0, OK_META, _result(
        [{"module": "cw_metrics", "rc": 0, "elapsed_s": 5.2}, {"module": "cost", "rc": 0}],
        status="ok", failed_count=0))
    assert (state, summary) == ("ok", "completed: 2 modules")
    assert any("cw_metrics" in d and "rc=0" in d for d in details)


def test_a_failed_module_is_named():
    state, summary, _ = ingest_status.verdict(0, OK_META, _result(
        [{"module": "model_lifecycle", "rc": 1}, {"module": "cw_metrics", "rc": 1},
         {"module": "cost", "rc": 0}, {"module": "quotas", "rc": "error"}],
        status="partial", failed_count=3))
    assert state == "partial"
    assert summary == "partially failed: model_lifecycle, cw_metrics, quotas"


def test_a_time_budget_stop_is_incomplete_not_failed():
    state, summary, _ = ingest_status.verdict(0, OK_META, _result(
        [{"module": "cw_metrics", "rc": 0},
         {"module": "invocation_logs", "rc": 2, "incomplete_reason": "time_budget"}],
        status="incomplete", failed_count=0))
    assert state == "incomplete"
    assert "invocation_logs" in summary and "resumes on the next run" in summary


def test_a_plain_rc_2_is_a_failure_and_failures_take_precedence():
    state, summary, _ = ingest_status.verdict(0, OK_META, _result(
        [{"module": "quotas", "rc": 2},
         {"module": "invocation_logs", "rc": 2, "incomplete_reason": "time_budget"}]))
    assert state == "partial"
    assert summary == "partially failed: quotas; incomplete (time budget): invocation_logs"


def test_function_error_is_read_from_the_invocation_metadata():
    meta = json.dumps({"StatusCode": 200, "FunctionError": "Unhandled"})
    payload = json.dumps({"errorType": "RuntimeError",
                          "errorMessage": "postgresql://user:hunter2@db.internal/lens refused"})
    state, summary, details = ingest_status.verdict(0, meta, payload)
    assert state == "failed"
    assert "FunctionError Unhandled" in summary and "RuntimeError" in summary
    assert "hunter2" not in summary and details == [], "error text stays in CloudWatch Logs"


def test_invoke_failure_and_unreadable_output():
    assert ingest_status.verdict(254, "An error occurred (AccessDenied)", "")[0] == "failed"
    assert ingest_status.verdict(0, OK_META, "not json")[0] == "unknown"
    assert ingest_status.verdict(0, OK_META, json.dumps({"status": "ok"}))[0] == "unknown"


def test_empty_ou_scope_is_not_a_failure_but_no_modules_otherwise_is():
    state, summary, _ = ingest_status.verdict(0, OK_META, _result([], skipped_reason="empty_ou_scope"))
    assert state == "ok" and "no accounts" in summary
    assert ingest_status.verdict(0, OK_META, _result([]))[0] == "partial"


def test_config_problems_from_the_handler_are_shown():
    _, _, details = ingest_status.verdict(0, OK_META, _result(
        [{"module": "cw_metrics", "rc": 1}],
        config_problems=["monitored_regions.regions: 'u' is not an AWS Region name"]))
    assert any(d.startswith("config: monitored_regions.regions") for d in details)


def test_handler_status_is_not_overridden_to_ok():
    state, _, _ = ingest_status.verdict(0, OK_META, _result(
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
    print("An error occurred (AccessDeniedException) when calling the Invoke operation")
    raise SystemExit(int(os.environ["FAKE_INVOKE_RC"]))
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
    assert "⚠️  initial ingestion could not be invoked" in done.stdout


def test_deploy_says_when_ingestion_was_skipped(deploy_step):
    done = deploy_step(SKIP_INITIAL_INGEST="1")
    assert done.returncode == 0, done.stderr
    assert "Ingestion:   initial ingestion not run (SKIP_INITIAL_INGEST is set)" in done.stdout
