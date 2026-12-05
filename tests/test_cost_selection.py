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
        if "AND FALSE" in sql:
            return []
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
        rows = [] if "AND FALSE" in sql else self._scope(self.ce, params)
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
    # The same reconciliation, from the allocation's own provider split.
    assert sum(whole.by_provider.values()) + whole.unattributed_no_provider == pytest.approx(BILLED)
    assert {p: v for p, v in whole.by_provider.items()} == {
        p: pytest.approx(v) for p, v in shares.items()}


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
    assert "'Unattributed (no matching usage)'" in src
    assert "no usage data" not in src, "usage may have been collected and simply not match the charge"
    assert "dangerouslySetInnerHTML" not in src


# =========================================================================== #
# Review of the first release of this tab (reproduction cases, one per finding)
# =========================================================================== #
CLAUDE_SERVICE = "Claude Sonnet (Amazon Bedrock Edition)"
PROFILE_ID = "abc123def456"          # application inference profile, not resolved


def _install(monkeypatch, ce_rows, tok_rows):
    db = FakeDB(ce_rows, tok_rows)
    monkeypatch.setattr(cost_alloc, "db", db)
    monkeypatch.setattr(cost, "db", db)
    return db


@pytest.mark.asyncio
async def test_a_named_charge_never_becomes_another_providers_spend(monkeypatch):
    """$100 of Claude, and only Nova usage collected that day. The allocator's
    fallback shared the charge over whatever models were present, so the Amazon
    selection showed $100, Anthropic $0 and unattributed $0."""
    _install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
             [tok(MON, ACCT_A, "runtime", NOVA, 1_000_000, 100_000)])
    one_day = dict(start=MON, end=MON)
    amazon = await cost.cost_summary(fs(provider="amazon", **one_day))
    anthropic = await cost.cost_summary(fs(provider="anthropic", **one_day))
    whole = await cost.cost_summary(fs(**one_day))
    assert amazon["total_cost"] == 0
    assert anthropic["total_cost"] == pytest.approx(100.0), "the bill is Anthropic's"
    assert whole["scope_unattributed_cost"] == pytest.approx(100.0)
    assert whole["unattributed_by_service"] == [{"service": CLAUDE_SERVICE, "total_cost": 100.0}]
    # Provider view, chart and table agree: the dollars are the provider's, on
    # the day they were billed, and on no model.
    chart = await cost.cost_by_model(fs(provider="anthropic", **one_day), derive=True)
    assert [(r["event_date"], r["total_cost"], r["provider"], r["service"]) for r in chart] == [
        (MON.isoformat(), 100.0, "anthropic", CLAUDE_SERVICE)]
    assert all(r["unattributed"] for r in chart)
    assert await cost.cost_by_model_detailed(fs(provider="anthropic", **one_day)) == []
    assert await cost.cost_by_model(fs(provider="amazon", **one_day), derive=True) == []
    table = await cost.cost_by_model_detailed(fs(**one_day))
    assert [(r["modelId"], r["total_cost"]) for r in table] == [(NOVA, 0.0)]


@pytest.mark.asyncio
async def test_a_named_charge_with_its_own_usage_is_still_allocated_to_it(monkeypatch):
    _install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
             [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 100_000),
              tok(MON, ACCT_A, "runtime", NOVA, 9_000_000, 900_000)])
    a = await cost_alloc.allocate(fs(start=MON, end=MON))
    assert a.by_model == {SONNET: pytest.approx(100.0)}
    assert a.scope_unattributed == 0


@pytest.mark.asyncio
async def test_a_consolidated_charge_covers_the_models_no_named_service_billed(monkeypatch):
    """Claude is billed under its own service; "Amazon Bedrock" is everything
    else. Sharing the consolidated charge over every model gave most of the Nova
    bill to Claude, because Claude tokens are priced higher."""
    _install(monkeypatch,
             [ce(MON, ACCT_A, CLAUDE_SERVICE, 90.0), ce(MON, ACCT_A, BEDROCK, 10.0)],
             [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 100_000),
              tok(MON, ACCT_A, "runtime", NOVA, 1_000_000, 100_000)])
    a = await cost_alloc.allocate(fs(start=MON, end=MON))
    assert a.by_model == {SONNET: pytest.approx(90.0), NOVA: pytest.approx(10.0)}
    assert a.by_provider == {"anthropic": pytest.approx(90.0), "amazon": pytest.approx(10.0)}
    a.check_conserved()


@pytest.mark.asyncio
async def test_a_consolidated_charge_with_only_named_usage_is_unattributed(monkeypatch):
    """$30 billed to Claude by name, $70 under "Amazon Bedrock", and only Claude
    usage. Claude's bill is the $30. The consolidated $70 has no usage behind it
    and stays unattributed; a fallback to "every model" put it on Claude too and
    showed $100 of Anthropic spend."""
    _install(monkeypatch,
             [ce(MON, ACCT_A, CLAUDE_SERVICE, 30.0), ce(MON, ACCT_A, BEDROCK, 70.0)],
             [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 100_000)])
    one_day = dict(start=MON, end=MON)
    a = await cost_alloc.allocate(fs(**one_day))
    assert a.by_model == {SONNET: pytest.approx(30.0)}
    assert a.scope_unattributed == pytest.approx(70.0)
    assert a.unattributed_by_service == {BEDROCK: pytest.approx(70.0)}
    assert a.unattributed_no_provider == pytest.approx(70.0), "it names no provider"
    assert a.by_provider == {"anthropic": pytest.approx(30.0)}
    a.check_conserved()
    whole = await cost.cost_summary(fs(**one_day))
    anthropic = await cost.cost_summary(fs(provider="anthropic", **one_day))
    assert whole["total_cost"] == pytest.approx(100.0)
    assert whole["scope_unattributed_cost"] == pytest.approx(70.0)
    assert anthropic["total_cost"] == pytest.approx(30.0)
    table = await cost.cost_by_model_detailed(fs(**one_day))
    assert [(r["modelId"], r["total_cost"]) for r in table] == [(SONNET, pytest.approx(30.0))]


COHERE_EMBED = "Cohere Embed v2 (Amazon Bedrock Edition)"
TITAN_EMBED = "amazon.titan-embed-text-v2:0"


@pytest.mark.asyncio
async def test_a_named_charge_needs_its_provider_as_well_as_its_words(monkeypatch):
    """$100 of Cohere Embed, and only Amazon Titan Embed usage. "Cohere" is
    dropped from the name as a vendor word, and the rest ("embed", "v2") matches
    amazon.titan-embed-text-v2, so the whole charge became Amazon spend."""
    _install(monkeypatch, [ce(MON, ACCT_A, COHERE_EMBED, 100.0)],
             [tok(MON, ACCT_A, "runtime", TITAN_EMBED, 9_000_000, 0)])
    one_day = dict(start=MON, end=MON)
    a = await cost_alloc.allocate(fs(**one_day))
    assert a.by_model == {}, "Titan usage is not what a Cohere service billed"
    assert a.unattributed_by_service == {COHERE_EMBED: pytest.approx(100.0)}
    assert a.by_provider == {"cohere": pytest.approx(100.0)}
    a.check_conserved()
    assert (await cost.cost_summary(fs(provider="amazon", **one_day)))["total_cost"] == 0
    assert (await cost.cost_summary(fs(provider="cohere", **one_day)))["total_cost"] == pytest.approx(100.0)
    assert await cost.cost_by_account(fs(provider="amazon", **one_day)) == []


@pytest.mark.asyncio
async def test_a_named_charge_goes_to_its_own_providers_model_among_lookalikes(monkeypatch):
    _install(monkeypatch, [ce(MON, ACCT_A, COHERE_EMBED, 100.0), ce(MON, ACCT_A, BEDROCK, 40.0)],
             [tok(MON, ACCT_A, "runtime", "cohere.embed-v2:0", 1_000_000, 0),
              tok(MON, ACCT_A, "runtime", TITAN_EMBED, 9_000_000, 0)])
    a = await cost_alloc.allocate(fs(start=MON, end=MON))
    # The Cohere charge is Cohere's; the lookalike Titan model is not "named" by
    # it, so it is what the consolidated charge covers.
    assert a.by_model == {"cohere.embed-v2:0": pytest.approx(100.0), TITAN_EMBED: pytest.approx(40.0)}
    assert a.scope_unattributed == 0
    a.check_conserved()


@pytest.mark.parametrize("model,expected", [
    ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "anthropic"),
    ("claude-3-5-sonnet", "anthropic"),                         # a proxy's own name
    ("claude-3.5-sonnet", "anthropic"),                         # the dot is not a provider
    ("bedrock/anthropic.claude-3-5-sonnet-20240620-v1:0", "anthropic"),
    ("bedrock/converse/us.amazon.nova-pro-v1:0", "amazon"),
    ("arn:aws:bedrock:us-east-1:111111111111:inference-profile/us.anthropic.claude-sonnet-4-20250514-v1:0",
     "anthropic"),
    ("arn:aws:bedrock:us-east-1:111111111111:application-inference-profile/abc123def456", None),
    ("abc123def456", None),
    ("llama3.1:8b", "meta"),
    ("moonshot.kimi-k2-thinking", "moonshot"),                  # what the id states, as the
    ("moonshotai.kimi-k3", "moonshotai"),                       # provider filter reads it
    ("kimi-k2", "moonshotai"),
    ("zai.glm-4.6", "zai"),                                     # a provider with no word list
    ("innovation/llama3-70b-instruct", "meta"),                 # "nova" inside a routing prefix
    ("gateway-nova/claude-3-haiku", "anthropic"),
    ("xnova", None),                                            # not where a word begins
    ("gemini-1.5-pro", None),
    ("", None),
])
def test_the_provider_of_a_model_name_however_it_is_written(model, expected):
    assert cost_alloc.usage_provider(model) == expected


@pytest.mark.asyncio
async def test_usage_under_an_unresolved_profile_is_an_explicit_unknown_provider(monkeypatch):
    """$100 and tokens under a bare profile id. All showed $100 while every
    provider and Unattributed showed $0: a gap between the provider totals and
    the bill. The tokens do establish an endpoint, so this is not unattributed;
    it is usage with no identifiable provider."""
    _install(monkeypatch, [ce(MON, ACCT_A, BEDROCK, 100.0)],
             [tok(MON, ACCT_A, "runtime", PROFILE_ID, 1_000_000, 100_000)])
    one_day = dict(start=MON, end=MON)
    whole = await cost.cost_summary(fs(**one_day))
    assert whole["total_cost"] == pytest.approx(100.0)
    assert whole["unknown_provider_cost"] == pytest.approx(100.0)
    assert whole["scope_unattributed_cost"] == 0
    assert whole["by_endpoint"]["runtime"] == pytest.approx(100.0)
    for provider in ("anthropic", "amazon", "meta"):
        assert (await cost.cost_summary(fs(provider=provider, **one_day)))["total_cost"] == 0
    assert sum(whole["by_provider"].values()) + whole["unattributed_no_provider_cost"] == \
        pytest.approx(whole["total_cost"])


@pytest.mark.asyncio
@pytest.mark.parametrize("model,expected", [
    (SONNET, "anthropic"), (SONNET_US, "anthropic"), ("global.amazon.nova-pro-v1:0", "amazon"),
    (PROFILE_ID, None), ("arn:aws:bedrock:us-east-1:111111111111:application-inference-profile/x", None),
    ("", None), (None, None),
])
async def test_provider_is_read_from_the_model_id_or_is_unknown(model, expected):
    assert cost_alloc.resolved_provider(model) == expected


@pytest.mark.asyncio
async def test_known_providers_plus_unknowns_reconcile_to_the_bill(fleet):
    """For every endpoint scope: providers (including unknown) plus the
    unattributed dollars no provider can be named for equal that scope's total."""
    whole = await cost.cost_summary(fs())
    assert sum(whole["by_provider"].values()) + whole["unattributed_no_provider_cost"] == \
        pytest.approx(BILLED)
    for endpoint in ("runtime", "mantle"):
        s = await cost.cost_summary(fs(endpoint=endpoint))
        assert sum(s["by_provider"].values()) == pytest.approx(s["total_cost"])
        for provider, amount in s["by_provider"].items():
            picked = await cost.cost_summary(fs(provider=provider, endpoint=endpoint))
            assert picked["total_cost"] == pytest.approx(amount)


@pytest.mark.asyncio
async def test_a_selection_with_no_spend_is_not_reported_as_a_billing_failure(monkeypatch):
    """Two billed accounts using only Nova; Anthropic selected. The headline was
    $0 beside "2 active accounts" and "1 active service", and the empty chart
    told the operator to check Cost Explorer permissions."""
    _install(monkeypatch,
             [ce(MON, ACCT_A, BEDROCK, 60.0), ce(MON, ACCT_B, BEDROCK, 40.0)],
             [tok(MON, ACCT_A, "runtime", NOVA, 1_000_000, 100_000),
              tok(MON, ACCT_B, "runtime", NOVA, 1_000_000, 100_000)])
    one_day = dict(start=MON, end=MON)
    empty = await cost.cost_summary(fs(provider="anthropic", **one_day))
    assert (empty["total_cost"], empty["unique_accounts"], empty["unique_services"]) == (0, 0, 0)
    assert empty["scope_has_billing"] is True
    assert empty["scope_total_all_endpoints"] == pytest.approx(100.0)
    amazon = await cost.cost_summary(fs(provider="amazon", **one_day))
    assert (amazon["unique_accounts"], amazon["unique_services"]) == (2, 1)
    whole = await cost.cost_summary(fs(**one_day))
    assert (whole["unique_accounts"], whole["unique_services"]) == (2, 1)
    nothing = await cost.cost_summary(fs(start=WED, end=WED))
    assert nothing["scope_has_billing"] is False


def test_the_tab_tells_an_empty_selection_from_missing_billing_and_lists_unattributed_services():
    src = (ROOT / "frontend/src/tabs/CostTab.jsx").read_text()
    assert "No spend matches this selection" in src and "scope_has_billing" in src
    assert "(scopeTotal - unattributed) < 0.005" in src, \
        "'no usage' must mean nothing was attributed, not a 99.5% threshold"
    assert "unattributed_by_service" in src and "unknown_provider_cost" in src


# ------------------------------------------------- provider + custom attribute
# The attribute handlers are exercised end to end in
# tests/test_cost_attribute_share.py.
def test_the_frontend_forwards_the_provider_on_redirected_cost_requests_and_discloses_the_tables():
    api = (ROOT / "frontend/src/api.js").read_text()
    redirect = api.split("const { tag_filter, ...rest } = params;", 1)[1].split("}", 2)[0]
    assert "...rest" in redirect, "the provider must travel with the redirected request"
    tab = (ROOT / "frontend/src/tabs/CostTab.jsx").read_text()
    assert "isAttributionActive()" in tab
    assert "are not filtered by attribute" in tab



# ------------------------------------------- found by reviewing the review fixes
KIMI_OLD, KIMI_NEW = "moonshot.kimi-k2-thinking", "moonshotai.kimi-k2.5"
KIMI_SERVICE = "Kimi K2 (Amazon Bedrock Edition)"


@pytest.fixture
def kimi(monkeypatch):
    """Bedrock spells one provider two ways. Monday: $100 consolidated over one
    model of each spelling. Tuesday: $40 that names Kimi and has no usage."""
    _install(monkeypatch, [ce(MON, ACCT_A, BEDROCK, 100.0), ce(TUE, ACCT_A, KIMI_SERVICE, 40.0)],
             [tok(MON, ACCT_A, "runtime", KIMI_OLD, 1_000_000, 0),
              tok(MON, ACCT_A, "runtime", KIMI_NEW, 1_000_000, 0)])


@pytest.mark.asyncio
async def test_a_charge_with_no_usage_is_in_one_provider_selection_not_two(kimi):
    """Treating the two spellings as one provider when placing the charge, and
    as two when selecting, put the $40 inside both selections: $90 + $90 for a
    $140 bill."""
    whole = await cost.cost_summary(fs())
    picked = {p: (await cost.cost_summary(fs(provider=p)))["total_cost"] for p in whole["by_provider"]}
    assert picked == {"moonshot": pytest.approx(50.0), "moonshotai": pytest.approx(90.0)}
    assert sum(picked.values()) + whole["unattributed_no_provider_cost"] == pytest.approx(140.0)
    for provider, amount in whole["by_provider"].items():
        assert picked[provider] == pytest.approx(amount), provider


@pytest.mark.asyncio
async def test_a_named_charge_is_its_providers_under_either_spelling(monkeypatch):
    _install(monkeypatch, [ce(MON, ACCT_A, KIMI_SERVICE, 40.0)],
             [tok(MON, ACCT_A, "runtime", KIMI_OLD, 1_000_000, 0),
              tok(MON, ACCT_A, "runtime", NOVA, 9_000_000, 0)])
    a = await cost_alloc.allocate(fs(start=MON, end=MON))
    assert a.by_model == {KIMI_OLD: pytest.approx(40.0)}


@pytest.mark.asyncio
async def test_on_an_endpoint_the_provider_split_adds_up_to_the_endpoint_total(monkeypatch):
    """Monday: $100 of Claude on runtime. Tuesday: $50 of Claude with no usage,
    so it has no endpoint. The runtime sub-tab's provider split still counted
    it: anthropic $150 under a $100 total."""
    _install(monkeypatch,
             [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0), ce(TUE, ACCT_A, CLAUDE_SERVICE, 50.0)],
             [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0)])
    runtime = await cost.cost_summary(fs(endpoint="runtime"))
    picked = await cost.cost_summary(fs(endpoint="runtime", provider="anthropic"))
    assert runtime["by_provider"] == {"anthropic": pytest.approx(100.0)}
    assert sum(runtime["by_provider"].values()) == pytest.approx(runtime["total_cost"])
    assert picked["total_cost"] == pytest.approx(runtime["by_provider"]["anthropic"])
    whole = await cost.cost_summary(fs())
    assert whole["by_provider"] == {"anthropic": pytest.approx(150.0)}, "the whole scope still counts it"


@pytest.mark.asyncio
async def test_the_account_table_adds_up_to_the_headline_when_an_account_has_a_credit(monkeypatch):
    """Account A $100 of Claude, account B a $20 credit. Under a selection the
    account table kept only rows above zero: $100 in the table, $80 above it."""
    _install(monkeypatch,
             [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0), ce(MON, ACCT_B, CLAUDE_SERVICE, -20.0)],
             [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0),
              tok(MON, ACCT_B, "runtime", SONNET, 1_000_000, 0)])
    f = fs(provider="anthropic")
    headline = (await cost.cost_summary(f))["total_cost"]
    accounts = await cost.cost_by_account(f)
    assert headline == pytest.approx(80.0)
    assert {r["accountId"]: r["total_cost"] for r in accounts} == {
        ACCT_A: pytest.approx(100.0), ACCT_B: pytest.approx(-20.0)}


# --------------------------------------------- from the release review of this patch
OPUS4, OPUS3 = "anthropic.claude-opus-4-20250514-v1:0", "anthropic.claude-3-opus-20240229-v1:0"
OPUS4_SERVICE = "Claude Opus 4 (Amazon Bedrock Edition)"


@pytest.mark.asyncio
async def test_a_version_in_a_service_name_is_the_models_version_not_a_digit_in_its_id(monkeypatch):
    """$40 billed as "Claude Opus 4" and $60 as "Amazon Bedrock", with equal usage
    of Claude Opus 4 and Claude 3 Opus. The service was matched as substrings of
    the model id, and the "4" was found in the release date of
    claude-3-opus-20240229: both models got $20 of the named charge, both were
    excluded from the consolidated one, and Anthropic showed $40 of $100."""
    _install(monkeypatch, [ce(MON, ACCT_A, OPUS4_SERVICE, 40.0), ce(MON, ACCT_A, BEDROCK, 60.0)],
             [tok(MON, ACCT_A, "runtime", OPUS4, 1_000_000, 0),
              tok(MON, ACCT_A, "runtime", OPUS3, 1_000_000, 0)])
    one_day = dict(start=MON, end=MON)
    a = await cost_alloc.allocate(fs(**one_day))
    assert a.by_model == {OPUS4: pytest.approx(40.0), OPUS3: pytest.approx(60.0)}
    assert a.scope_unattributed == 0
    a.check_conserved()
    anthropic = await cost.cost_summary(fs(provider="anthropic", **one_day))
    assert anthropic["total_cost"] == pytest.approx(100.0)
    table = {r["modelId"]: r["total_cost"] for r in await cost.cost_by_model_detailed(fs(**one_day))}
    assert table == {OPUS4: pytest.approx(40.0), OPUS3: pytest.approx(60.0)}


@pytest.mark.asyncio
async def test_the_consolidated_charge_is_unattributed_when_only_the_named_model_was_used(monkeypatch):
    """The same bill with Opus 4 usage alone: $40 on Opus 4, and the $60 has no
    model that is not already billed by name."""
    _install(monkeypatch, [ce(MON, ACCT_A, OPUS4_SERVICE, 40.0), ce(MON, ACCT_A, BEDROCK, 60.0)],
             [tok(MON, ACCT_A, "runtime", OPUS4, 1_000_000, 0)])
    a = await cost_alloc.allocate(fs(start=MON, end=MON))
    assert a.by_model == {OPUS4: pytest.approx(40.0)}
    assert a.unattributed_by_service == {BEDROCK: pytest.approx(60.0)}
    a.check_conserved()


@pytest.mark.parametrize("service,model,bills", [
    ("Claude Opus 4 (Amazon Bedrock Edition)", OPUS4, True),
    ("Claude Opus 4 (Amazon Bedrock Edition)", OPUS3, False),                      # a 4 in the date
    ("Claude Opus 4 (Amazon Bedrock Edition)", "anthropic.claude-opus-4-1-20250805-v1:0", False),
    ("Claude Opus 4.1 (Amazon Bedrock Edition)", "anthropic.claude-opus-4-1-20250805-v1:0", True),
    ("Claude Sonnet 4 (Amazon Bedrock Edition)", SONNET, False),                   # that is Sonnet 4.5
    ("Claude Sonnet 4.5 (Amazon Bedrock Edition)", SONNET_US, True),
    ("Claude Sonnet (Amazon Bedrock Edition)", SONNET, True),                      # no version stated
    ("Claude 3.5 Sonnet (Amazon Bedrock Edition)", "anthropic.claude-3-5-sonnet-20240620-v1:0", True),
    ("Claude 3.5 Sonnet v2 (Amazon Bedrock Edition)", "anthropic.claude-3-5-sonnet-20240620-v1:0", False),
    ("Claude 3.5 Sonnet v2 (Amazon Bedrock Edition)", "anthropic.claude-3-5-sonnet-20241022-v2:0", True),
    ("Claude 3 Haiku (Amazon Bedrock Edition)", "anthropic.claude-3-5-haiku-20241022-v1:0", False),
    ("Llama 3 70B Instruct (Amazon Bedrock Edition)", LLAMA, True),
    ("Amazon Nova (Amazon Bedrock Edition)", NOVA, True),
    ("Kimi K2 (Amazon Bedrock Edition)", "moonshot.kimi-k2-thinking", True),
    ("Amazon Bedrock AgentCore", SONNET, False),
])
def test_a_named_service_is_matched_on_the_models_own_name(service, model, bills):
    tokens = cost_alloc.service_model_tokens(service)
    assert cost_alloc.service_matches_model(tokens, model) is bills


@pytest.mark.asyncio
async def test_an_account_filter_with_no_readable_id_selects_nothing(monkeypatch):
    """`accounts=11111111111` (eleven digits) was dropped and every figure was
    the whole fleet's. An id that is well formed and not monitored returned $0."""
    from app.filters import parse_filters
    _install(monkeypatch, [ce(MON, ACCT_A, BEDROCK, 100.0)],
             [tok(MON, ACCT_A, "runtime", NOVA, 1_000_000, 0)])

    def parsed(accounts):
        return parse_filters(days=7, start=MON.isoformat(), end=MON.isoformat(), provider="all",
                             region="all", accounts=accounts, traffic_type="all", tag_filter=None,
                             endpoint="all")
    assert ("accounts", "11111111111") in parsed("11111111111").invalid
    assert parsed(ACCT_A).invalid == () and parsed(f"{ACCT_A},123").accounts == (ACCT_A,)
    for accounts in ("11111111111", "not-an-account", "999999999999"):
        f = parsed(accounts)
        summary = await cost.cost_summary(f)
        assert summary["total_cost"] == 0, accounts
        assert await cost.cost_daily(f) == [] and await cost.cost_by_account(f) == []
        assert await cost.cost_by_model(f, derive=True) == []
    assert (await cost.cost_summary(parsed(ACCT_A)))["total_cost"] == pytest.approx(100.0)
    assert (await cost.cost_summary(parsed(None)))["total_cost"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_stored_charges_and_credits_that_sum_to_zero_are_still_billing(monkeypatch):
    """+$20 on Monday and -$20 on Tuesday with no usage. The window total is $0,
    which was read as "nothing billed", and the chart dropped both entries
    because their sum was zero. (The collector does not store a day that nets to
    zero or below today; this is for rows that are stored.)"""
    _install(monkeypatch, [ce(MON, ACCT_A, BEDROCK, 20.0), ce(TUE, ACCT_A, BEDROCK, -20.0)], [])
    summary = await cost.cost_summary(fs())
    chart = await cost.cost_by_model(fs(), derive=True)
    assert summary["total_cost"] == 0
    assert summary["scope_has_billing"] is True
    assert sorted((r["event_date"], r["total_cost"]) for r in chart) == [
        (MON.isoformat(), 20.0), (TUE.isoformat(), -20.0)]
    assert all(r["unattributed"] for r in chart)
    empty = await cost.cost_summary(fs(start=WED, end=WED))
    assert empty["scope_has_billing"] is False


def test_the_tab_does_not_say_no_usage_was_collected_or_promise_the_invoice():
    tab = (ROOT / "frontend/src/tabs/CostTab.jsx").read_text()
    assert "No usage was collected" not in tab and "No usage data for this period" not in tab
    assert "No collected model usage matched these charges" in tab
    assert "invoice-accurate" not in tab and "exact Cost Explorer dollars" not in tab
    assert "Cost Explorer total for this window and is not in the" in tab, "the unknown-provider alert names its total"
    guide = (ROOT / "docs/dashboard-guide.md").read_text()
    assert "exact Cost Explorer dollars" not in guide
    assert "not stored, so a period with such days reads higher than the invoice" in guide
    help_text = (ROOT / "frontend/src/components/SectionInfo.jsx").read_text()
    assert "actual invoice" not in help_text and "real invoice dollars" not in help_text
