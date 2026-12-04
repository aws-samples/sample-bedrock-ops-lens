"""Cost Insights: one calculation, and a selection that takes its own share.

Reported from a customer's first week with the dashboard:

  * Choosing a provider in the top-bar filter left every figure on the tab
    unchanged. Cost queries ignored the provider filter entirely.
  * Billed spend with no usage data was drawn as ONE bar on the last day of the
    window, whatever days it was billed on.
  * The model table split the window's whole spend by raw token counts, while
    the chart used priced tokens per account and day. The headline, the chart
    and the table were three different calculations.

The contract pinned here:

    sum over providers(selection total) + unattributed == billed total
    headline == sum(daily) == sum(chart) == sum(table) == sum(by account)

for the same selection, with every route driven through the real handlers.

Run: .venv/bin/python -m pytest tests/test_cost_selection.py -q
"""
from __future__ import annotations

import re
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app import cost_alloc  # noqa: E402
from app.filters import FilterSet, _GEO_STRIP_RE  # noqa: E402
from app.routers import cost  # noqa: E402

MON, TUE, WED = date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2)
ACCT_A, ACCT_B = "111111111111", "222222222222"
SONNET = "anthropic.claude-sonnet-4-5-20250929-v1:0"
SONNET_US = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
NOVA = "amazon.nova-lite-v1:0"
LLAMA = "meta.llama3-70b-instruct-v1:0"
BEDROCK = "Amazon Bedrock"


def fs(provider="all", endpoint="all", accounts=None, start=MON, end=WED, invalid=()):
    return FilterSet(start=start, end=end, provider=provider, region="all",
                     accounts=tuple(accounts or ()), traffic_type="all",
                     tag_filter=(), endpoint=endpoint, invalid=tuple(invalid))


def ce(d, acct, service, amount):
    return {"event_date": d, "accountId": acct, "service": service,
            "amount": amount, "currency": "USD"}


def tok(d, acct, endpoint, model, in_tok, out_tok, requests=10):
    return {"event_date": d, "accountId": acct, "endpoint": endpoint, "modelId": model,
            "in_tok": in_tok, "out_tok": out_tok, "requests": requests}


class FakeDB:
    """Answers the queries the cost routes and the allocator run, from two lists.

    It applies the same scoping the SQL does (dates, accounts, endpoint and the
    provider LIKE), so the route code under test is production code end to end.
    """

    def __init__(self, ce_rows, tok_rows):
        self.ce, self.tok = ce_rows, tok_rows

    @staticmethod
    def rows_to_dicts(rows):
        return rows

    @staticmethod
    def _scope(rows, params):
        start, end = params[0], params[1]
        accounts = next((p for p in params[2:] if isinstance(p, list)), None)
        return [r for r in rows if start <= r["event_date"] <= end
                and (accounts is None or r["accountId"] in accounts)]

    def _tokens(self, sql, params):
        if "AND FALSE" in sql:
            return []
        rows = self._scope(self.tok, params)
        endpoint = next((p for p in params[2:] if p in ("runtime", "mantle")), None)
        if endpoint:
            rows = [r for r in rows if r["endpoint"] == endpoint]
        like = next((p for p in params[2:] if isinstance(p, str) and p.endswith("%")), None)
        if like:
            rows = [r for r in rows
                    if re.sub(_GEO_STRIP_RE, "", r["modelId"]).startswith(like[:-1])]
        return rows

    async def fetch(self, sql, *params):
        if "FROM f_daily_cost" in sql:
            rows = self._scope(self.ce, params)
            if "GROUP BY event_date, accountId, service" in sql:
                return rows
            if "GROUP BY event_date" in sql:
                by = {}
                for r in rows:
                    by[r["event_date"]] = by.get(r["event_date"], 0) + r["amount"]
                return [{"event_date": d, "total_cost": v, "currency": "USD"}
                        for d, v in sorted(by.items())]
            if "GROUP BY accountId" in sql:
                key = "prev_cost" if "prev_cost" in sql else "total_cost"
                by = {}
                for r in rows:
                    by[r["accountId"]] = by.get(r["accountId"], 0) + r["amount"]
                return [{"accountId": a, key: v, "currency": "USD"} for a, v in by.items()]
            raise AssertionError(f"unexpected cost query: {sql}")
        if "FROM f_daily" in sql:
            rows = self._tokens(sql, params)
            if "in_tok" in sql:
                return rows
            by = {}
            for r in rows:
                m = by.setdefault(r["modelId"], {"modelId": r["modelId"], "total_tokens": 0,
                                                 "input_tokens": 0, "output_tokens": 0,
                                                 "total_requests": 0})
                m["total_tokens"] += r["in_tok"] + r["out_tok"]
                m["input_tokens"] += r["in_tok"]
                m["output_tokens"] += r["out_tok"]
                m["total_requests"] += r["requests"]
            return list(by.values())
        raise AssertionError(f"unexpected query: {sql}")

    async def fetchrow(self, sql, *params):
        rows = self._scope(self.ce, params)
        total = sum(r["amount"] for r in rows)
        if "COUNT(DISTINCT accountId)" in sql:
            return {"total_cost": total, "currency": "USD" if rows else None,
                    "unique_accounts": len({r["accountId"] for r in rows}),
                    "unique_services": len({r["service"] for r in rows})}
        return {"total_cost": total}

    async def fetchval(self, sql, *params):
        raise AssertionError("the model table must not run its own cost query")


@pytest.fixture
def fleet(monkeypatch):
    """Three days, two accounts. Tuesday's and part of Monday's spend have usage;
    Wednesday's has none, and account B was billed on Monday with no usage."""
    db = FakeDB(
        ce_rows=[
            ce(MON, ACCT_A, BEDROCK, 300.0),
            ce(MON, ACCT_B, BEDROCK, 10.0),       # no usage for B on Monday
            ce(TUE, ACCT_A, BEDROCK, 200.0),
            ce(TUE, ACCT_B, BEDROCK, 100.0),
            ce(WED, ACCT_A, BEDROCK, 20.0),       # no usage at all on Wednesday
        ],
        tok_rows=[
            tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 100_000),
            tok(MON, ACCT_A, "runtime", NOVA, 5_000_000, 1_000_000),
            tok(TUE, ACCT_A, "runtime", SONNET_US, 2_000_000, 200_000),
            tok(TUE, ACCT_A, "mantle", SONNET, 1_000_000, 100_000),
            tok(TUE, ACCT_A, "runtime", LLAMA, 4_000_000, 1_000_000),
            tok(TUE, ACCT_B, "runtime", NOVA, 3_000_000, 500_000),
        ],
    )
    monkeypatch.setattr(cost_alloc, "db", db)
    monkeypatch.setattr(cost, "db", db)
    return db


BILLED = 630.0
UNATTRIBUTED = 30.0          # $10 Monday (account B) + $20 Wednesday


async def _views(f):
    """Every figure the tab shows for one selection."""
    summary = await cost.cost_summary(f)
    daily = await cost.cost_daily(f)
    chart = await cost.cost_by_model(f, derive=True)
    table = await cost.cost_by_model_detailed(f)
    accounts = await cost.cost_by_account(f)
    return summary, daily, chart, table, accounts


# ------------------------------------------------------------------ provider
@pytest.mark.asyncio
async def test_a_provider_selection_changes_the_headline(fleet):
    everything = (await cost.cost_summary(fs()))["total_cost"]
    anthropic = (await cost.cost_summary(fs(provider="anthropic")))["total_cost"]
    assert everything == pytest.approx(BILLED)
    assert 0 < anthropic < everything, "the provider filter used to change nothing"


@pytest.mark.asyncio
async def test_provider_shares_plus_unattributed_equal_the_billed_total(fleet):
    shares = {}
    for provider in ("anthropic", "amazon", "meta"):
        shares[provider] = (await cost_alloc.allocate(fs(provider=provider))).selected_total
    whole = await cost_alloc.allocate(fs())
    assert whole.scope_unattributed == pytest.approx(UNATTRIBUTED)
    assert sum(shares.values()) + whole.scope_unattributed == pytest.approx(BILLED)
    assert all(v > 0 for v in shares.values())


@pytest.mark.asyncio
async def test_one_provider_does_not_absorb_a_consolidated_charge(fleet):
    """Monday, account A: $300 over Sonnet and Nova. Narrowing the candidates to
    the selected provider before sharing would give Anthropic all $300."""
    f = fs(provider="anthropic", start=MON, end=MON, accounts=[ACCT_A])
    a = await cost_alloc.allocate(f)
    sonnet_w = 1.0 * 3.00 + 0.1 * 15.00          # $4.50 priced weight
    nova_w = 5.0 * 0.20 + 1.0 * 0.80             # $1.80
    assert a.selected_total == pytest.approx(300.0 * sonnet_w / (sonnet_w + nova_w))
    assert a.selected_total < 300.0


@pytest.mark.asyncio
async def test_a_profile_prefixed_model_counts_for_its_provider_at_its_price(fleet):
    """us.anthropic.* is Anthropic for the filter AND for the pricing weight."""
    assert cost_alloc.model_in_provider(SONNET_US, "anthropic")
    assert not cost_alloc.model_in_provider(SONNET_US, "amazon")
    assert cost_alloc._priced_weight(1_000_000, 100_000, SONNET_US) == pytest.approx(
        cost_alloc._priced_weight(1_000_000, 100_000, SONNET))
    table = await cost.cost_by_model_detailed(fs(provider="anthropic"))
    assert {r["modelId"] for r in table} == {SONNET, SONNET_US}


@pytest.mark.asyncio
async def test_an_unhonourable_provider_selects_nothing_not_everything(fleet):
    f = fs(provider="not a provider!", invalid=[("provider", "not a provider!")])
    summary, daily, chart, table, accounts = await _views(f)
    assert summary["total_cost"] == 0
    assert sum(d["total_cost"] for d in daily) == 0
    assert chart == [] and table == [] and accounts == []


# -------------------------------------------------- one calculation, all views
SELECTIONS = [
    fs(), fs(provider="anthropic"), fs(provider="amazon"), fs(provider="meta"),
    fs(endpoint="runtime"), fs(endpoint="mantle"),
    fs(provider="anthropic", endpoint="runtime"), fs(provider="anthropic", endpoint="mantle"),
    fs(provider="amazon", endpoint="mantle"),          # legitimately empty
    fs(accounts=[ACCT_B]), fs(provider="amazon", accounts=[ACCT_B]),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("f", SELECTIONS, ids=lambda f: f"{f.provider}/{f.endpoint}/{len(f.accounts)}acct")
async def test_headline_chart_table_and_accounts_agree(fleet, f):
    summary, daily, chart, table, accounts = await _views(f)
    headline = summary["total_cost"]
    whole_scope = f.provider == "all" and f.endpoint == "all"

    assert sum(d["total_cost"] for d in daily) == pytest.approx(headline, abs=0.01)
    assert sum(r["total_cost"] for r in chart) == pytest.approx(headline, abs=0.01)
    assert sum(r["total_cost"] for r in accounts) == pytest.approx(headline, abs=0.01)
    # The table lists models; unattributed spend is not a model.
    in_table = sum(r["total_cost"] for r in table)
    expected = headline - (summary["unattributed_cost"] if whole_scope else 0)
    assert in_table == pytest.approx(expected, abs=0.01)
    # Per model, the chart and the table are the same numbers.
    by_model_chart = {}
    for r in chart:
        if not r.get("unattributed"):
            by_model_chart[r["model_label"]] = by_model_chart.get(r["model_label"], 0) + r["total_cost"]
    for r in table:
        assert r["total_cost"] == pytest.approx(by_model_chart.get(r["modelId"], 0), abs=0.01)


@pytest.mark.asyncio
async def test_endpoint_shares_plus_unattributed_equal_the_billed_total(fleet):
    runtime = (await cost.cost_summary(fs(endpoint="runtime")))["total_cost"]
    mantle = (await cost.cost_summary(fs(endpoint="mantle")))["total_cost"]
    whole = await cost.cost_summary(fs())
    assert runtime > 0 and mantle > 0 and runtime != mantle
    assert runtime + mantle + whole["scope_unattributed_cost"] == pytest.approx(BILLED)
    assert whole["by_endpoint"]["runtime"] == pytest.approx(runtime)


@pytest.mark.asyncio
async def test_the_model_table_uses_the_priced_per_day_basis(fleet):
    """Raw whole-window token share would give Nova (the most tokens) the most
    money. Priced per account and day, Sonnet carries more of Monday's $300."""
    table = {r["modelId"]: r for r in await cost.cost_by_model_detailed(
        fs(start=MON, end=MON, accounts=[ACCT_A]))}
    assert table[NOVA]["total_tokens"] > table[SONNET]["total_tokens"]
    assert table[SONNET]["total_cost"] > table[NOVA]["total_cost"]
    assert table[SONNET]["total_cost"] + table[NOVA]["total_cost"] == pytest.approx(300.0)


# -------------------------------------------------------------- unattributed
@pytest.mark.asyncio
async def test_unattributed_spend_stays_on_the_day_it_was_billed(fleet):
    """$10 on Monday and $20 on Wednesday were drawn as one $30 bar on the last
    day of the window. Each amount belongs on its own billing date."""
    chart = await cost.cost_by_model(fs(), derive=True)
    bars = {r["event_date"]: r["total_cost"] for r in chart if r.get("unattributed")}
    assert bars == {MON.isoformat(): pytest.approx(10.0), WED.isoformat(): pytest.approx(20.0)}


@pytest.mark.asyncio
async def test_monday_ten_and_tuesday_twenty_are_two_bars_not_one(monkeypatch):
    db = FakeDB([ce(MON, ACCT_A, BEDROCK, 10.0), ce(TUE, ACCT_A, BEDROCK, 20.0)], [])
    monkeypatch.setattr(cost_alloc, "db", db)
    monkeypatch.setattr(cost, "db", db)
    chart = await cost.cost_by_model(fs(end=WED), derive=True)
    assert [(r["event_date"], r["total_cost"]) for r in chart] == [
        (MON.isoformat(), 10.0), (TUE.isoformat(), 20.0)]
    summary = await cost.cost_summary(fs(end=WED))
    assert summary["total_cost"] == pytest.approx(30.0)
    assert summary["scope_unattributed_cost"] == pytest.approx(30.0)


@pytest.mark.asyncio
async def test_a_selection_still_reports_that_unattributed_spend_exists(fleet):
    """The amount belongs to no provider, so it is outside the selection's total,
    but the view must be able to say it is there."""
    summary = await cost.cost_summary(fs(provider="anthropic"))
    assert summary["unattributed_cost"] == 0
    assert summary["scope_unattributed_cost"] == pytest.approx(UNATTRIBUTED)
    assert summary["scope_total_all_endpoints"] == pytest.approx(BILLED)
    assert summary["selection"] == {"endpoint": "all", "provider": "anthropic", "allocated": True}
    chart = await cost.cost_by_model(fs(provider="anthropic"), derive=True)
    assert not any(r.get("unattributed") for r in chart)


@pytest.mark.asyncio
async def test_previous_window_uses_the_same_selection(fleet):
    f = fs(provider="anthropic", start=TUE, end=TUE)
    summary = await cost.cost_summary(f)
    monday = (await cost_alloc.allocate(fs(provider="anthropic", start=MON, end=MON))).selected_total
    assert summary["previous_total_cost"] == pytest.approx(monday)
    assert summary["previous_total_cost"] < 310.0, "not the whole previous window"


@pytest.mark.asyncio
async def test_allocation_stays_conserved_for_every_selection(fleet):
    for f in SELECTIONS:
        (await cost_alloc.allocate(f)).check_conserved()


def test_the_tab_reads_the_headline_from_the_api_and_explains_unattributed_spend():
    src = (ROOT / "frontend/src/tabs/CostTab.jsx").read_text()
    assert "be[endpoint]" not in src, "the tile must show the selection's total_cost"
    assert "scope_unattributed_cost" in src
    assert "'Unattributed (no usage data)'" in src
    assert "dangerouslySetInnerHTML" not in src
