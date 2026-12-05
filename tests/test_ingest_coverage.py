"""Ingestion must not report full coverage after collecting nothing.

Reproduced in review: with only MONITORED_REGIONS_PRESET=explicit set on the
function (no Region list), every CloudWatch collector made zero regional calls,
Cost Explorer completed, and the run was reported as successful. That is the
original "spend but no usage" symptom. Separately, the AgentCore and Guardrails
collectors logged an access denial and returned 0.

Run: .venv/bin/python -m pytest tests/test_ingest_coverage.py -q
"""
from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path

import pytest

from ingestion import config, lambda_handler, outcomes
from ingestion.accounts import MonitoredAccount

ROOT = Path(__file__).resolve().parents[1]
REGIONAL = ["cw_metrics", "cw_mantle_metrics", "cw_agentcore", "cw_guardrails",
            "cw_minute_peak", "quotas", "model_lifecycle", "inference_profiles"]
ACCT = "111111111111"


def _explicit_with_no_regions():
    return config.load_config("/nonexistent/config.yaml", env={
        "MONITORED_REGIONS_PRESET": "explicit", "MONITORED_REGIONS_LIST": ""})


def test_the_reproduced_configuration_resolves_to_no_regions_and_is_an_error():
    cfg = _explicit_with_no_regions()
    assert cfg.resolved_regions() == []
    errors, _ = config.config_problems(cfg)
    assert errors and "needs at least one Region" in errors[0]


@pytest.mark.parametrize("module", REGIONAL)
def test_every_regional_collector_refuses_an_empty_region_list(module):
    """Static: the guard sits right after the Region list is resolved."""
    src = (ROOT / f"ingestion/{module}.py").read_text()
    after = src.split("resolved_regions()", 1)[1][:700]
    assert "if not regions:" in after and "NO_REGIONS_MESSAGE" in after and "return 1" in after


@pytest.mark.parametrize("module", ["cw_agentcore", "cw_guardrails"])
def test_a_collector_with_no_regions_fails_before_touching_the_database(module, monkeypatch, capsys):
    mod = importlib.import_module(f"ingestion.{module}")
    monkeypatch.setattr(mod, "discover_accounts", lambda args: [MonitoredAccount(accountId=ACCT)])
    cfg = _explicit_with_no_regions()          # resolve before load_config is replaced
    monkeypatch.setattr("ingestion.config.load_config", lambda *a, **k: cfg)

    async def no_db(*a, **k):
        raise AssertionError("must stop before connecting")
    monkeypatch.setattr(mod.asyncpg, "connect", no_db)
    monkeypatch.setattr(sys, "argv", [module, "--db-url", "postgresql://unused"])
    assert asyncio.run(mod.main()) == 1
    assert "no Regions to collect from" in capsys.readouterr().err


class _Conn:
    async def close(self):
        pass


@pytest.mark.parametrize("module,table", [("cw_agentcore", "_ensure_agentcore_table"),
                                          ("cw_guardrails", "_ensure_guardrails_table")])
def test_denied_collection_is_a_failure_with_its_coverage_recorded(module, table, monkeypatch):
    """Both collectors printed the denial and returned 0."""
    mod = importlib.import_module(f"ingestion.{module}")
    monkeypatch.setattr(mod, "discover_accounts",
                        lambda args: [MonitoredAccount(accountId=ACCT), MonitoredAccount(accountId="222222222222")])

    async def connect(*a, **k):
        return _Conn()

    async def ensure(conn):
        return None

    async def denied(conn, acct, region, session, start, end):
        if region == "us-west-2":
            raise PermissionError("AccessDenied")
        return 3

    def session_for(acct, **kw):
        if acct == "222222222222":
            raise RuntimeError("sts:AssumeRole AccessDenied")
        return object()

    monkeypatch.setattr(mod.asyncpg, "connect", connect)
    monkeypatch.setattr(mod, table, ensure)
    monkeypatch.setattr(mod, "_ingest_target", denied)
    monkeypatch.setattr(mod, "session_for", session_for)
    monkeypatch.setattr(sys, "argv", [module, "--db-url", "postgresql://unused",
                                      "--regions", "us-east-1,us-west-2"])
    assert asyncio.run(mod.main()) == 1
    # 2 accounts x 2 Regions; one Region denied, and one whole account skipped.
    assert outcomes.take_coverage(module) == {"pairs_attempted": 4, "pairs_failed": 3}


def test_full_coverage_still_returns_success(monkeypatch):
    from ingestion import cw_guardrails as mod
    monkeypatch.setattr(mod, "discover_accounts", lambda args: [MonitoredAccount(accountId=ACCT)])

    async def connect(*a, **k):
        return _Conn()

    async def ensure(conn):
        return None

    async def fine(conn, acct, region, session, start, end):
        return 2

    monkeypatch.setattr(mod.asyncpg, "connect", connect)
    monkeypatch.setattr(mod, "_ensure_guardrails_table", ensure)
    monkeypatch.setattr(mod, "_ingest_target", fine)
    monkeypatch.setattr(mod, "session_for", lambda acct, **kw: object())
    monkeypatch.setattr(sys, "argv", ["cw_guardrails", "--db-url", "postgresql://unused",
                                      "--regions", "us-east-1"])
    assert asyncio.run(mod.main()) == 0
    assert outcomes.take_coverage("cw_guardrails") == {"pairs_attempted": 1, "pairs_failed": 0}


# ----------------------------------------------------------------- the handler
def _run_handler(monkeypatch, runs, config_notes=([], []), **extra):
    async def orchestrate(only, days, logs_budget_s=0):
        return {"runs": list(runs), **extra}
    monkeypatch.setattr(lambda_handler, "_orchestrate", orchestrate)
    monkeypatch.setattr(lambda_handler, "_config_notes", lambda: config_notes)
    return lambda_handler.handler({}, None)


def test_cost_explorer_work_is_kept_but_the_run_is_partial_when_config_cannot_work(monkeypatch):
    error = "monitored_regions: preset 'explicit' needs at least one Region, for example regions: [us-east-1]"
    result = _run_handler(monkeypatch, [{"module": "cost", "rc": 0}], config_notes=([error], []))
    assert result["status"] == "partial"
    assert result["config_problems"] == [error]
    assert result["runs"] == [{"module": "cost", "rc": 0}], "successful work is preserved"
    assert result["failed_count"] == 0


def test_a_collector_that_attempted_no_pairs_makes_the_run_partial(monkeypatch):
    result = _run_handler(monkeypatch, [
        {"module": "cw_metrics", "rc": 0, "pairs_attempted": 0, "pairs_failed": 0},
        {"module": "cost", "rc": 0}])
    assert result["status"] == "partial"


def test_a_warning_or_a_clean_run_stays_ok(monkeypatch):
    warning = "monitored_regions.regions (eu-west-1) is ignored because preset is 'us-major'"
    result = _run_handler(monkeypatch, [{"module": "cw_metrics", "rc": 0, "pairs_attempted": 3,
                                         "pairs_failed": 0}], config_notes=([], [warning]))
    assert result["status"] == "ok"
    assert result["config_warnings"] == [warning] and "config_problems" not in result


def test_the_runner_attaches_each_collectors_coverage(monkeypatch):
    async def collector():
        outcomes.record_coverage("cw_metrics", attempted=6, failed=2)
        return 1
    row = asyncio.run(lambda_handler._run_module("cw_metrics", collector))
    assert (row["rc"], row["pairs_attempted"], row["pairs_failed"]) == (1, 6, 2)
    assert outcomes.take_coverage("cw_metrics") == {}, "coverage is consumed, not reused by the next run"


def test_failed_pairs_counts_a_skipped_account_as_all_of_its_regions():
    failures = [(ACCT, "*", "assume failed"), ("222222222222", "us-east-1", "denied")]
    assert outcomes.failed_pairs(failures, region_count=3) == 4


def test_a_failure_of_the_config_check_itself_does_not_fail_the_run(monkeypatch):
    """Diagnostics must not break ingestion: only a real finding is an error."""
    monkeypatch.setattr("ingestion.config.load_config",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    errors, warnings = lambda_handler._config_notes()
    assert errors == [] and "could not be checked" in warnings[0]


# ------------------------------------------- CloudWatch answered without data
# Reproduced in review: AgentCore and Guardrails reported 1/1 collected when
# CloudWatch returned Forbidden for every query. GetMetricData does not raise for
# that: it returns each query with StatusCode Forbidden and no datapoints. The
# earlier tests replaced `_ingest_target`, so the real one was never exercised.
# These run the real collector against a CloudWatch stand-in.
from datetime import datetime, timedelta, timezone  # noqa: E402

NOON = datetime(2026, 12, 1, tzinfo=timezone.utc)
AGENT_ARN = f"arn:aws:bedrock-agentcore:us-east-1:{ACCT}:runtime/agent-1"
GUARDRAIL_ARN = f"arn:aws:bedrock:us-east-1:{ACCT}:guardrail/gr1"


class FakeCloudWatch:
    """list_metrics + get_metric_data. `status` is a StatusCode, or a function
    of the query returning one. A non-Complete query carries no datapoints,
    which is what CloudWatch sends."""

    def __init__(self, metrics, status="Complete", fail_namespace=None):
        self.metrics, self.status, self.fail_namespace = metrics, status, fail_namespace
        self.events: list[str] = []

    def get_paginator(self, name):
        assert name == "list_metrics"
        return self

    def paginate(self, Namespace):
        self.events.append(f"list:{Namespace}")
        if Namespace == self.fail_namespace:
            raise PermissionError("AccessDenied on ListMetrics")
        yield {"Metrics": [m for m in self.metrics if m["Namespace"] == Namespace]}

    def get_metric_data(self, **kw):
        self.events.append("get_metric_data")
        results = []
        for q in kw["MetricDataQueries"]:
            status = self.status(q) if callable(self.status) else self.status
            done = status == "Complete"
            results.append({"Id": q["Id"], "StatusCode": status,
                            "Timestamps": [NOON] if done else [], "Values": [7.0] if done else []})
        return {"MetricDataResults": results}


class RecordingConn:
    def __init__(self, events):
        self.events = events
        self.rows: list = []
        self.snapshots: dict = {}

    async def execute(self, sql, *args):
        verb = sql.split()[0].upper()
        if "pg_advisory_xact_lock" in sql:
            verb = "LOCK"
        self.events.append(verb)
        if verb == "DELETE":
            self.deleted_days = sorted(args[2])
            self.deleted_from, self.deleted_to = self.deleted_days[0], self.deleted_days[-1]

    async def fetch(self, sql, *args):
        return [{"event_date": d, "snapshot_at": at, "covered_through": through}
                for (acct, region, d), (at, through) in self.snapshots.items()
                if (acct, region) == args[:2] and args[2] <= d <= args[3]]

    async def executemany(self, sql, rows):
        if "f_daily_agentcore_snapshot" in sql:
            self.events.append("STAMP")
            for acct, region, d, at, through in rows:
                self.snapshots[(acct, region, d)] = (at, through)
            return
        self.events.append("INSERT")
        self.rows.extend(rows)

    def transaction(self):
        events = self.events

        class Tx:
            async def __aenter__(self):
                events.append("BEGIN")

            async def __aexit__(self, exc_type, exc, tb):
                events.append("ROLLBACK" if exc_type else "COMMIT")
                return False
        return Tx()

    async def close(self):
        pass


def _metric(namespace, name, **dims):
    return {"Namespace": namespace, "MetricName": name,
            "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()]}


AGENTCORE_METRICS = [_metric("AWS/Bedrock-AgentCore", "Invocations", Resource=AGENT_ARN),
                     _metric("AWS/Bedrock-AgentCore", "Latency", Resource=AGENT_ARN)]
GUARDRAIL_METRICS = [_metric("AWS/Bedrock/Guardrails", name, GuardrailArn=GUARDRAIL_ARN,
                             GuardrailVersion="1")
                     for name in ("Invocations", "InvocationsIntervened", "TextUnitCount")]
COLLECTORS = {"cw_agentcore": AGENTCORE_METRICS, "cw_guardrails": GUARDRAIL_METRICS}


def _run_collector(monkeypatch, module, cw, days=14):
    mod = importlib.import_module(f"ingestion.{module}")
    conn = RecordingConn(cw.events)

    async def connect(*a, **k):
        return conn
    monkeypatch.setattr(mod, "discover_accounts", lambda args: [MonitoredAccount(accountId=ACCT)])
    monkeypatch.setattr(mod.asyncpg, "connect", connect)
    monkeypatch.setattr(mod, "session_for", lambda acct, **kw: object())
    monkeypatch.setattr(mod, "_cw_client", lambda region, session=None: cw)
    monkeypatch.setattr(sys, "argv", [module, "--db-url", "postgresql://unused",
                                      "--regions", "us-east-1", "--days", str(days)])
    rc = asyncio.run(mod.main())
    return rc, outcomes.take_coverage(module), conn


@pytest.mark.parametrize("module", sorted(COLLECTORS))
@pytest.mark.parametrize("status", ["Forbidden", "InternalError"])
def test_a_query_cloudwatch_did_not_answer_is_a_failed_pair(module, status, monkeypatch, capsys):
    cw = FakeCloudWatch(COLLECTORS[module], status=status)
    rc, coverage, conn = _run_collector(monkeypatch, module, cw)
    assert rc == 1
    assert coverage == {"pairs_attempted": 1, "pairs_failed": 1}, "not 1 of 1 collected"
    assert "DELETE" not in cw.events and "INSERT" not in cw.events, "stored data is left alone"
    assert status in capsys.readouterr().out


@pytest.mark.parametrize("module", sorted(COLLECTORS))
def test_a_complete_answer_is_collected(module, monkeypatch):
    cw = FakeCloudWatch(COLLECTORS[module])
    rc, coverage, conn = _run_collector(monkeypatch, module, cw)
    assert rc == 0 and coverage == {"pairs_attempted": 1, "pairs_failed": 0}
    assert conn.rows, "the datapoints were written"


def test_agentcore_replaces_stored_rows_only_after_every_query_completed(monkeypatch):
    """The window was deleted before the first CloudWatch call."""
    cw = FakeCloudWatch(AGENTCORE_METRICS)
    rc, _, conn = _run_collector(monkeypatch, "cw_agentcore", cw)
    assert rc == 0
    work = [e for e in cw.events if e != "CREATE"]
    assert work[-6:] == ["BEGIN", "LOCK", "DELETE", "INSERT", "STAMP", "COMMIT"], work
    assert work.index("BEGIN") > max(i for i, e in enumerate(work)
                                     if e == "get_metric_data" or e.startswith("list:"))


def test_agentcore_keeps_stored_rows_when_a_later_namespace_fails(monkeypatch):
    cw = FakeCloudWatch(AGENTCORE_METRICS, fail_namespace="bedrock-agentcore")
    rc, coverage, _ = _run_collector(monkeypatch, "cw_agentcore", cw)
    assert rc == 1 and coverage["pairs_failed"] == 1
    assert "get_metric_data" in cw.events, "the first namespace was fetched"
    assert "DELETE" not in cw.events and "INSERT" not in cw.events


def test_agentcore_does_not_delete_days_it_cannot_reload(monkeypatch):
    """ListMetrics omits a metric that has not reported for two weeks. On a
    90-day run, deleting the whole window would drop the history of every
    resource that went quiet, with nothing to put back."""
    from ingestion import cw_agentcore
    cw = FakeCloudWatch(AGENTCORE_METRICS)
    rc, _, conn = _run_collector(monkeypatch, "cw_agentcore", cw, days=90)
    assert rc == 0
    start, end = cw_agentcore.metric_window(90)
    last_day = cw_agentcore._covered_days(start, end)[-1]
    assert conn.deleted_from == last_day - timedelta(days=cw_agentcore.LIST_METRICS_SAFE_DAYS - 1)
    assert conn.deleted_from > start.date() and conn.deleted_to == last_day
    cw = FakeCloudWatch(AGENTCORE_METRICS)
    _, _, conn = _run_collector(monkeypatch, "cw_agentcore", cw, days=7)
    start, end = cw_agentcore.metric_window(7)
    assert conn.deleted_days == cw_agentcore._covered_days(start, end), "a short window is replaced whole"


def test_guardrails_writes_nothing_when_one_of_its_metrics_is_refused(monkeypatch):
    """One stored row holds three metrics. Writing the two that answered would
    store 0 text units over the real count."""
    refused = lambda q: ("Forbidden" if q["MetricStat"]["Metric"]["MetricName"] == "TextUnitCount"  # noqa: E731
                         else "Complete")
    cw = FakeCloudWatch(GUARDRAIL_METRICS, status=refused)
    rc, coverage, conn = _run_collector(monkeypatch, "cw_guardrails", cw)
    assert rc == 1 and coverage == {"pairs_attempted": 1, "pairs_failed": 1}
    assert conn.rows == []


class _PagedCloudWatch:
    """Two pages: PartialData with a token, then the final status."""

    def __init__(self, final):
        self.final, self.calls = final, 0

    def get_metric_data(self, **kw):
        self.calls += 1
        last = "NextToken" in kw
        return {"MetricDataResults": [
            {"Id": q["Id"], "StatusCode": self.final if last else "PartialData",
             "Timestamps": [NOON], "Values": [1.0]} for q in kw["MetricDataQueries"]],
            **({} if last else {"NextToken": "more"})}


QUERIES = [{"Id": "q0"}, {"Id": "q1"}]


@pytest.mark.parametrize("module", ["cw_metrics", "cw_mantle_metrics", "cw_agentcore", "cw_guardrails"])
def test_every_metric_collector_reads_the_final_status_of_each_query(module):
    mod = importlib.import_module(f"ingestion.{module}")
    ok = _PagedCloudWatch("Complete")
    data = mod._get_metric_data(ok, QUERIES, NOON, NOON + timedelta(days=1))
    assert ok.calls == 2 and data["q0"]["values"] == [1.0, 1.0], "PartialData mid-way is paging"
    for status in ("Forbidden", "InternalError", "PartialData"):
        with pytest.raises(outcomes.MetricDataIncomplete, match=status):
            mod._get_metric_data(_PagedCloudWatch(status), QUERIES, NOON, NOON + timedelta(days=1))


def test_a_query_with_no_result_at_all_is_not_complete():
    statuses: dict = {}
    outcomes.note_metric_status(statuses, {"Id": "q0", "StatusCode": "Complete"})
    with pytest.raises(outcomes.MetricDataIncomplete, match="1 of 2"):
        outcomes.require_metric_data(statuses, ["q0", "q1"])
    outcomes.require_metric_data(statuses, ["q0"])


def test_only_an_explicit_complete_counts():
    """A result that carries no StatusCode was accepted as complete."""
    statuses: dict = {}
    outcomes.note_metric_status(statuses, {"Id": "q0"})                      # only an Id
    with pytest.raises(outcomes.MetricDataIncomplete, match="no StatusCode"):
        outcomes.require_metric_data(statuses, ["q0"])
    outcomes.note_metric_status(statuses, {"Id": "q0", "StatusCode": "PartialData"})
    outcomes.note_metric_status(statuses, {"Id": "q0", "StatusCode": "Complete"})   # the last page
    outcomes.require_metric_data(statuses, ["q0"])
    outcomes.note_metric_status(statuses, {"Id": "q0"})                      # a later page with none
    with pytest.raises(outcomes.MetricDataIncomplete):
        outcomes.require_metric_data(statuses, ["q0"])


# -------------------------------------------------- the main metrics collector
MODEL = "anthropic.claude-sonnet-4-5-20250929-v1:0"
BEDROCK_METRICS = [_metric("AWS/Bedrock", "Invocations", ModelId=MODEL)]


class StatementConn(RecordingConn):
    """Keeps the statements, for collectors that also read."""

    def __init__(self, events):
        super().__init__(events)
        self.statements: list[str] = []

    async def execute(self, sql, *args):
        self.statements.append(" ".join(sql.split()))

    async def executemany(self, sql, rows):
        self.statements.append(" ".join(sql.split()))

    async def fetch(self, sql, *args):
        return []


def _run_cw_metrics(monkeypatch, cw):
    from ingestion import cw_metrics
    conn = StatementConn(cw.events)

    async def connect(*a, **k):
        return conn
    monkeypatch.setattr(cw_metrics, "discover_accounts", lambda args: [MonitoredAccount(accountId=ACCT)])
    monkeypatch.setattr(cw_metrics.asyncpg, "connect", connect)
    monkeypatch.setattr(cw_metrics, "session_for", lambda acct, **kw: object())
    monkeypatch.setattr(cw_metrics, "_cw_client", lambda region, session=None: cw)
    monkeypatch.setattr(sys, "argv", ["cw_metrics", "--db-url", "postgresql://unused",
                                      "--regions", "us-east-1"])
    rc = asyncio.run(cw_metrics.main())
    return rc, outcomes.take_coverage("cw_metrics"), conn


class _BedrockCloudWatch(FakeCloudWatch):
    def paginate(self, Namespace, **kw):
        yield {"Metrics": [m for m in self.metrics if m["Namespace"] == Namespace]}


def test_a_run_that_collected_nothing_does_not_record_a_fresh_refresh(monkeypatch):
    """Every query Forbidden. The pair failed and no metric row was written, yet
    last_cw_metrics_refresh moved and the dashboard header read "Fresh"."""
    cw = _BedrockCloudWatch(BEDROCK_METRICS, status="Forbidden")
    rc, coverage, conn = _run_cw_metrics(monkeypatch, cw)
    assert rc == 1 and coverage == {"pairs_attempted": 1, "pairs_failed": 1}
    assert not any("INSERT INTO f_" in s for s in conn.statements)
    assert not any("last_cw_metrics_refresh" in s for s in conn.statements)


def test_a_run_that_collected_something_records_its_refresh(monkeypatch):
    cw = _BedrockCloudWatch(BEDROCK_METRICS)
    rc, coverage, conn = _run_cw_metrics(monkeypatch, cw)
    assert rc == 0 and coverage == {"pairs_attempted": 1, "pairs_failed": 0}
    assert any("last_cw_metrics_refresh" in s for s in conn.statements)


def test_the_failure_message_does_not_claim_nothing_was_written(monkeypatch, capsys):
    """Daily queries answer and are stored; hourly ones are refused. The pair is
    failed, and the message must not say the target was left untouched."""
    hourly_refused = lambda q: ("Forbidden" if q["MetricStat"]["Period"] == 3600 else "Complete")  # noqa: E731
    cw = _BedrockCloudWatch(BEDROCK_METRICS, status=hourly_refused)
    rc, coverage, conn = _run_cw_metrics(monkeypatch, cw)
    out = capsys.readouterr().out
    assert rc == 1 and coverage["pairs_failed"] == 1
    assert "Forbidden" in out and "nothing was written" not in out
    assert "the results of this batch were not written" in out


# ------------------------------------------------ from the release review of this patch
class GuardrailsStore:
    """Stands in for f_daily_guardrails with one recorded row: 55 text units."""

    def __init__(self):
        self.text_units = 55
        self.writes = 0

    async def execute(self, sql, *args):
        pass

    async def executemany(self, sql, rows):
        for row in rows:
            self.writes += 1
            self.text_units = row[9]

    async def close(self):
        pass


def _run_guardrails(monkeypatch, cw):
    from ingestion import cw_guardrails as mod
    store = GuardrailsStore()

    async def connect(*a, **k):
        return store
    monkeypatch.setattr(mod, "discover_accounts", lambda args: [MonitoredAccount(accountId=ACCT)])
    monkeypatch.setattr(mod.asyncpg, "connect", connect)
    monkeypatch.setattr(mod, "session_for", lambda acct, **kw: object())
    monkeypatch.setattr(mod, "_cw_client", lambda region, session=None: cw)
    monkeypatch.setattr(sys, "argv", ["cw_guardrails", "--db-url", "postgresql://unused",
                                      "--regions", "us-east-1"])
    rc = asyncio.run(mod.main())
    return rc, outcomes.take_coverage("cw_guardrails"), store


class _GuardrailsCloudWatch(FakeCloudWatch):
    """`answer(metric name)` gives the result fields besides Id."""

    def __init__(self, answer):
        super().__init__(GUARDRAIL_METRICS)
        self.answer = answer

    def get_metric_data(self, **kw):
        return {"MetricDataResults": [
            {"Id": q["Id"], **self.answer(q["MetricStat"]["Metric"]["MetricName"])}
            for q in kw["MetricDataQueries"]]}


_SEVEN = {"StatusCode": "Complete", "Timestamps": [NOON], "Values": [7.0]}


def test_a_result_with_no_status_leaves_recorded_guardrails_usage_alone(monkeypatch):
    """Two complete results and one that carries only its Id, for text units.
    The missing status was accepted, the run reported success, and 55 recorded
    text units became 0."""
    cw = _GuardrailsCloudWatch(lambda name: {} if name == "TextUnitCount" else _SEVEN)
    rc, coverage, store = _run_guardrails(monkeypatch, cw)
    assert rc == 1
    assert coverage == {"pairs_attempted": 1, "pairs_failed": 1}
    assert store.writes == 0 and store.text_units == 55
    row = asyncio.run(lambda_handler._run_module("cw_guardrails", _failed_guardrails))
    assert lambda_handler_status([row]) == "partial", "an incomplete fetch is a partial run"


async def _failed_guardrails():
    outcomes.record_coverage("cw_guardrails", attempted=1, failed=1)
    return 1


def lambda_handler_status(runs, monkeypatch=None):
    import ingestion.lambda_handler as lh
    saved = lh._orchestrate, lh._config_notes

    async def orchestrate(only, days, logs_budget_s=0):
        return {"runs": list(runs)}
    lh._orchestrate, lh._config_notes = orchestrate, lambda: ([], [])
    try:
        return lh.handler({}, None)["status"]
    finally:
        lh._orchestrate, lh._config_notes = saved


def test_an_explicit_complete_with_no_datapoints_is_a_real_zero(monkeypatch):
    """Complete and empty means CloudWatch has nothing for that metric: the
    other two metrics are written and the pair is collected."""
    cw = _GuardrailsCloudWatch(
        lambda name: {"StatusCode": "Complete", "Timestamps": [], "Values": []}
        if name == "TextUnitCount" else _SEVEN)
    rc, coverage, store = _run_guardrails(monkeypatch, cw)
    assert rc == 0 and coverage == {"pairs_attempted": 1, "pairs_failed": 0}
    assert store.writes == 1 and store.text_units == 0


class AgentCoreStore:
    """f_daily_agentcore and f_daily_agentcore_snapshot, with the statements that matter."""

    def __init__(self):
        self.rows: dict = {}
        self.snapshots: dict = {}
        self.deletes: list = []

    async def execute(self, sql, *args):
        sql = " ".join(sql.split())
        if sql.startswith("DELETE FROM f_daily_agentcore"):
            assert "event_date = ANY($3::date[])" in sql, "only named days are deleted"
            account, region, days = args
            self.deletes.append(sorted(days))
            self.rows = {k: v for k, v in self.rows.items()
                         if not (k[1] == account and k[2] == region and k[0] in days)}

    async def fetch(self, sql, *args):
        assert "f_daily_agentcore_snapshot" in sql
        return [{"event_date": d, "snapshot_at": at, "covered_through": through}
                for (acct, region, d), (at, through) in self.snapshots.items()
                if (acct, region) == args[:2] and args[2] <= d <= args[3]]

    async def executemany(self, sql, rows):
        if "f_daily_agentcore_snapshot" in sql:
            for acct, region, d, at, through in rows:
                self.snapshots[(acct, region, d)] = (at, through)
            return
        for row in rows:
            self.rows[row[:8]] = row[8]

    def transaction(self):
        class Tx:
            async def __aenter__(self_inner):
                return None

            async def __aexit__(self_inner, *exc):
                return False
        return Tx()


class _AgentCoreCloudWatch(FakeCloudWatch):
    def __init__(self, metrics, value):
        super().__init__(metrics)
        self.value = value

    def get_metric_data(self, **kw):
        return {"MetricDataResults": [
            {"Id": q["Id"], "StatusCode": "Complete", "Timestamps": [NOON], "Values": [self.value]}
            for q in kw["MetricDataQueries"]]}


LATENCY_ONLY = [_metric("AWS/Bedrock-AgentCore", "Latency", Resource=AGENT_ARN)]


def test_an_older_agentcore_run_that_finishes_last_does_not_erase_a_newer_one():
    """Run A reads CloudWatch and sees nothing. Run B reads later, sees three
    latency rows and stores them. A then commits. Both runs succeed; A used to
    delete the window and leave it empty."""
    from ingestion import cw_agentcore as mod
    store = AgentCoreStore()
    start, end = mod.metric_window(14, now=NOON + timedelta(days=1))

    async def overlap():
        older = await mod._fetch_target(_AgentCoreCloudWatch([], 0.0), ACCT, "us-east-1", start, end)
        await asyncio.sleep(0.002)
        newer = await mod._fetch_target(_AgentCoreCloudWatch(LATENCY_ONLY, 9.0), ACCT, "us-east-1", start, end)
        assert older[1] == [] and len(newer[1]) == 3 and newer[0] > older[0]
        assert await mod._replace_target(store, ACCT, "us-east-1", newer, start, end) == 3
        saved = dict(store.rows)
        assert await mod._replace_target(store, ACCT, "us-east-1", older, start, end) == 0
        return saved
    saved = asyncio.run(overlap())
    assert len(saved) == 3 and store.rows == saved, "the newer run's rows survive"
    assert len(store.deletes) == 1, "the stale snapshot deleted nothing"


def test_two_agentcore_runs_for_the_same_dates_are_ordered_by_when_they_read(monkeypatch):
    from ingestion import cw_agentcore as mod
    store = AgentCoreStore()
    start, end = mod.metric_window(14, now=NOON + timedelta(days=1))

    async def in_order():
        first = await mod._fetch_target(_AgentCoreCloudWatch(LATENCY_ONLY, 1.0), ACCT, "us-east-1", start, end)
        await mod._replace_target(store, ACCT, "us-east-1", first, start, end)
        await asyncio.sleep(0.002)
        second = await mod._fetch_target(_AgentCoreCloudWatch(LATENCY_ONLY, 9.0), ACCT, "us-east-1", start, end)
        await mod._replace_target(store, ACCT, "us-east-1", second, start, end)
        # the same snapshot offered again is not newer than what is stored
        assert await mod._replace_target(store, ACCT, "us-east-1", second, start, end) == 0
    asyncio.run(in_order())
    assert set(store.rows.values()) == {9.0}, "the later read replaced the earlier one"
    assert {key[:2] for key in store.snapshots} == {(ACCT, "us-east-1")}, \
        "each account and Region has its own order"
    assert {key[2] for key in store.snapshots} == set(mod._covered_days(start, end))


def test_an_agentcore_replacement_keeps_observations_outside_its_dates():
    from ingestion import cw_agentcore as mod
    store = AgentCoreStore()
    start, end = mod.metric_window(7, now=NOON + timedelta(days=1))
    before = (start.date() - timedelta(days=3), ACCT, "us-east-1", "AWS/Bedrock-AgentCore", "runtime", "old", "Latency", "p50")
    after = (end.date() + timedelta(days=2), ACCT, "us-east-1", "AWS/Bedrock-AgentCore", "runtime", "later", "Latency", "p50")
    other_region = (NOON.date(), ACCT, "us-west-2", "AWS/Bedrock-AgentCore", "runtime", "x", "Latency", "p50")
    inside = (NOON.date(), ACCT, "us-east-1", "AWS/Bedrock-AgentCore", "runtime", "stale", "Latency", "p50")
    store.rows = {before: 1.0, after: 2.0, other_region: 3.0, inside: 4.0}

    async def run():
        snapshot = await mod._fetch_target(_AgentCoreCloudWatch(LATENCY_ONLY, 9.0), ACCT, "us-east-1", start, end)
        await mod._replace_target(store, ACCT, "us-east-1", snapshot, start, end)
    asyncio.run(run())
    assert store.deletes == [mod._covered_days(start, end)]
    assert store.rows[before] == 1.0 and store.rows[after] == 2.0 and store.rows[other_region] == 3.0
    assert inside not in store.rows, "a row inside the replaced dates that was not re-read is removed"


def test_a_region_without_mantle_is_skipped_not_collected(monkeypatch, capsys):
    """With only a Region bedrock-mantle is not in, the collector made no call
    and reported 1 of 1 collected."""
    from ingestion import cw_mantle_metrics as mod
    unsupported = next(r for r in ("af-south-1", "me-south-1") if r not in mod.SUPPORTED_REGIONS)
    monkeypatch.setattr(mod, "discover_accounts", lambda args: [MonitoredAccount(accountId=ACCT)])

    async def no_db(*a, **k):
        raise AssertionError("nothing to collect, so nothing to connect to")
    monkeypatch.setattr(mod.asyncpg, "connect", no_db)
    monkeypatch.setattr(sys, "argv", ["cw_mantle_metrics", "--db-url", "postgresql://unused",
                                      "--regions", unsupported])
    assert asyncio.run(mod.main()) == 0
    coverage = outcomes.take_coverage("cw_mantle_metrics")
    assert coverage == {"pairs_attempted": 0, "pairs_failed": 0, "pairs_skipped": 1}
    assert "without bedrock-mantle" in capsys.readouterr().out
    # A module that only skipped is not "collected from no pairs": the run stays ok,
    # and the deploy summary says what happened.
    run = {"module": "cw_mantle_metrics", "rc": 0, **coverage}
    assert lambda_handler_status([run, {"module": "cost", "rc": 0}]) == "ok"
    import importlib.util
    spec = importlib.util.spec_from_file_location("ingest_status", ROOT / "scripts/ingest-status.py")
    status = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(status)
    import json
    state, _summary, details, _hint = status.verdict(
        0, json.dumps({"StatusCode": 200}), json.dumps({"status": "ok", "failed_count": 0, "runs": [run]}))
    assert state == "ok"
    assert any("0/0 account/Region pairs collected, 1 skipped (Region not supported)" in d for d in details)


def test_mantle_counts_only_the_regions_it_applies_to(monkeypatch):
    from ingestion import cw_mantle_metrics as mod
    unsupported = next(r for r in ("af-south-1", "me-south-1") if r not in mod.SUPPORTED_REGIONS)
    monkeypatch.setattr(mod, "discover_accounts", lambda args: [MonitoredAccount(accountId=ACCT)])

    async def connect(*a, **k):
        return _Conn()

    async def region(conn, account, region, start, end, session=None):
        assert region == "us-east-1", "the unsupported Region is never called"
        return {"f_daily": 0}
    monkeypatch.setattr(mod.asyncpg, "connect", connect)
    monkeypatch.setattr(mod, "session_for", lambda acct, **kw: object())
    monkeypatch.setattr(mod, "_ingest_region", region)
    monkeypatch.setattr(sys, "argv", ["cw_mantle_metrics", "--db-url", "postgresql://unused",
                                      "--regions", f"us-east-1,{unsupported}"])
    assert asyncio.run(mod.main()) == 0
    assert outcomes.take_coverage("cw_mantle_metrics") == {
        "pairs_attempted": 1, "pairs_failed": 0, "pairs_skipped": 1}


def test_a_wide_backfill_keeps_the_days_a_newer_short_run_did_not_read():
    """A 90-day backfill reads first: 77 on an old day and 1 on the last day. A
    one-day run reads later, sees 100 on the last day and commits first. Dropping
    the whole backfill as stale kept the 100 and lost the old day for good, since
    the regular 14-day schedule never reads that far back."""
    from ingestion import cw_agentcore as mod
    store = AgentCoreStore()
    end = datetime(2026, 12, 1, 13, tzinfo=timezone.utc)
    wide, narrow = end - timedelta(days=90), datetime(2026, 11, 30, tzinfo=timezone.utc)
    old_day = end - timedelta(days=45)

    def row(day, value):
        return (day.date(), ACCT, "us-east-1", "AWS/Bedrock-AgentCore", "runtime", "agent-1", "Invocations", "sum", value)

    async def overlap():
        backfill = (datetime(2026, 12, 1, 14, 0, 0, tzinfo=timezone.utc), [row(old_day, 77.0), row(narrow, 1.0)])
        later = (datetime(2026, 12, 1, 14, 0, 5, tzinfo=timezone.utc), [row(narrow, 100.0)])
        assert await mod._replace_target(store, ACCT, "us-east-1", later, narrow, end) == 1
        assert await mod._replace_target(store, ACCT, "us-east-1", backfill, wide, end) == 1
    asyncio.run(overlap())
    assert {key[0]: value for key, value in store.rows.items()} == {old_day.date(): 77.0, narrow.date(): 100.0}


def test_a_window_that_ends_at_midnight_does_not_touch_that_day():
    """CloudWatch's EndTime is exclusive. A window ending exactly at 00:00 on
    December 1 cannot see December 1, and it deleted that day's stored row."""
    from ingestion import cw_agentcore as mod
    midnight = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert mod._covered_days(midnight - timedelta(days=1), midnight) == [midnight.date() - timedelta(days=1)]
    assert mod._covered_days(midnight - timedelta(days=1), midnight + timedelta(hours=13))[-1] == midnight.date(), \
        "a window ending during the day includes it as a partial day"
    store = AgentCoreStore()
    december_first = (midnight.date(), ACCT, "us-east-1", "fixture", "resource", "id", "Invocations", "sum")
    store.rows = {december_first: 55.0}

    async def run():
        snapshot = await mod._fetch_target(_AgentCoreCloudWatch([], 0.0), ACCT, "us-east-1",
                                           midnight - timedelta(days=1), midnight)
        await mod._replace_target(store, ACCT, "us-east-1", snapshot, midnight - timedelta(days=1), midnight)
    asyncio.run(run())
    assert store.rows == {december_first: 55.0}
    assert store.deletes == [[midnight.date() - timedelta(days=1)]]


DAY = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("case,reads,expected", [
    # (hours of the day the window covers, value CloudWatch returned or None for nothing), in read order
    ("a later read that covers less of today does not shorten it", [(10.05, 100.0), (10.0, 40.0)], 100.0),
    ("at equal coverage the later read stands, also downward", [(10, 100.0), (10, 40.0)], 40.0),
    ("a completed day stands against a later partial read", [(24, 100.0), (23, 40.0)], 100.0),
    ("a later read of the whole day with nothing in it is authoritative", [(23, 100.0), (24, None)], None),
    ("a partial read cannot undo an empty whole day", [(24, None), (23, 40.0)], None),
    ("more coverage replaces less, whichever was read first", [(10, 40.0), (12, 100.0)], 100.0),
])
def test_the_read_that_covers_more_of_a_day_stands(case, reads, expected):
    """A run takes its window end once and then works through its accounts. A
    scheduled run with end 10:00 can reach an account after a manual run with
    end 10:03 has stored it; both reads are valid, and ordering by read time
    alone let the 10:00 view replace 100 invocations with 40."""
    from ingestion import cw_agentcore as mod
    store = AgentCoreStore()
    key = (DAY.date(), ACCT, "us-east-1", "AWS/Bedrock-AgentCore", "runtime", "agent-1", "Invocations", "sum")

    async def run():
        for n, (hours, value) in enumerate(reads):
            rows = [] if value is None else [key + (value,)]
            snapshot = (DAY + timedelta(days=1, seconds=n), rows)          # read order
            await mod._replace_target(store, ACCT, "us-east-1", snapshot, DAY, DAY + timedelta(hours=hours))
    asyncio.run(run())
    assert store.rows.get(key) == expected, case


def test_a_shorter_view_of_today_still_writes_its_other_days():
    from ingestion import cw_agentcore as mod
    store = AgentCoreStore()
    yesterday = DAY - timedelta(days=1)

    def row(day, value):
        return (day.date(), ACCT, "us-east-1", "AWS/Bedrock-AgentCore", "runtime", "agent-1", "Invocations", "sum", value)

    async def run():
        manual = (DAY + timedelta(hours=11), [row(DAY, 100.0)])
        await mod._replace_target(store, ACCT, "us-east-1", manual, DAY, DAY + timedelta(hours=10, minutes=3))
        scheduled = (DAY + timedelta(hours=11, minutes=1), [row(yesterday, 7.0), row(DAY, 40.0)])
        return await mod._replace_target(store, ACCT, "us-east-1", scheduled, yesterday, DAY + timedelta(hours=10))
    assert asyncio.run(run()) == 1
    assert {k[0]: v for k, v in store.rows.items()} == {yesterday.date(): 7.0, DAY.date(): 100.0}


def test_a_day_stored_before_coverage_was_recorded_is_compared_on_read_time():
    from ingestion import cw_agentcore as mod
    earlier, later = DAY + timedelta(hours=1), DAY + timedelta(hours=2)
    legacy = {"snapshot_at": later, "covered_through": None}
    assert mod._stored_read_stands(legacy, DAY + timedelta(hours=10), earlier) is True
    assert mod._stored_read_stands({"snapshot_at": earlier, "covered_through": None},
                                   DAY + timedelta(hours=10), later) is False
    assert mod._covered_through(DAY.date(), DAY + timedelta(hours=10)) == DAY + timedelta(hours=10)
    assert mod._covered_through(DAY.date(), DAY + timedelta(days=3)) == DAY + timedelta(days=1)
    src = (ROOT / "ingestion/cw_agentcore.py").read_text()
    assert "ADD COLUMN IF NOT EXISTS covered_through" in src, "a table created without the column gains it"
