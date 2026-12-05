"""Cost Insights with a custom attribute selected.

With an attribute filter active, the headline and the daily chart are served by
/attribution/xtab/cost-summary and /attribution/xtab/cost-by-model. Those
multiplied the whole Cost Explorer total by one token fraction. Two reviews
reproduced what that gets wrong:

  * $100 billed to Claude and only tagged Nova usage: selecting Amazon showed
    $100 in the headline and chart and $0 in the account table.
  * $100 billed to Claude and tagged Claude usage reported by a proxy under the
    model's own name ("claude-sonnet-4-5"): selecting Anthropic showed $0.
  * The handlers read their own window, so the values of one attribute could add
    up to more than the bill.
  * Dividing by provider was still too coarse: one account's charge went to
    another account's team, Opus dollars were drawn on a Sonnet bar, and a caller
    that tags 1% of the traffic was shown the whole bill.

The rule pinned here, with every figure driven through the real handlers: each
model's allocated dollars for an account, day and endpoint are divided among the
usage of that model there that carries the attribute, in proportion to the
tokens it accounts for.

    sum over values(total_cost) + not_attributable_cost == selection_total_cost
    headline == sum(chart)
    all == runtime + mantle + (dollars with no endpoint basis)
    a model's bar <= that model's native figure           (no credits in the window)
    the fleet view == the sum of the per-account views    (usage that names its account)

Run: .venv/bin/python -m pytest tests/test_cost_attribute_share.py -q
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
sys.path.insert(0, str(ROOT / "tests"))

from app import cost_alloc  # noqa: E402
from app.routers import attribution, cost  # noqa: E402
from test_cost_selection import (  # noqa: E402
    ACCT_A, ACCT_B, BEDROCK, CLAUDE_SERVICE, FakeDB, MON, NOVA, SONNET, TUE, WED, ce, fs, tok)

OPUS = "anthropic.claude-opus-4-1-20250805-v1:0"
OPUS_SERVICE = "Claude Opus 4.1 (Amazon Bedrock Edition)"
SONNET_SERVICE = "Claude Sonnet 4.5 (Amazon Bedrock Edition)"
NO_ACCOUNT = "__none__"                       # what ingestion stores when none is reported

SONNET_PROXY = "claude-sonnet-4-5"            # how a proxy may name the model
AIP = "abc123def456"                          # an application inference profile id
AIP_ARN = f"arn:aws:bedrock:us-east-1:{ACCT_A}:application-inference-profile/{AIP}"


def use(d, model, key, value, in_tok, out_tok, endpoint="runtime", acct=ACCT_A,
        region="us-east-1"):
    """One row of usage carrying an attribute (a proxy event or a tagged call)."""
    return {"event_date": d, "accountId": acct, "endpoint": endpoint, "modelId": model,
            "key": key, "value": value, "region": region, "in_tok": in_tok, "out_tok": out_tok}


class AttrDB(FakeDB):
    """FakeDB plus the two attribute tables, answering the SQL the handlers send.

    Predicates are read from the statement itself (which column is bound to
    which `$n`), so a filter the handler forgets to send is a filter not applied.
    """

    def __init__(self, ce_rows, tok_rows, usage):
        super().__init__(ce_rows, tok_rows)
        self.usage = usage
        self.attribute_sql: list[str] = []

    @staticmethod
    def _bound(sql, column, params):
        m = re.search(rf"\b{column} = (?:ANY\()?\$(\d+)", sql)
        return params[int(m.group(1)) - 1] if m else None

    def _usage(self, sql, params):
        self.attribute_sql.append(sql)
        tagged = "FROM f_daily_tagged" in sql
        key_col, val_col = ("tag_key", "tag_value") if tagged else ("dim_key", "dim_value")
        m = re.search(r"event_date BETWEEN \$(\d+)::date AND \$(\d+)::date", sql)
        assert m, f"the attribute query must use the selection's window: {sql}"
        start, end = params[int(m.group(1)) - 1], params[int(m.group(2)) - 1]
        key = self._bound(sql, key_col, params)
        values = self._bound(sql, val_col, params)
        endpoints = self._bound(sql, "endpoint", params)
        accounts = self._bound(sql, "accountId", params)
        region = self._bound(sql, "region", params)
        rows = [r for r in self.usage
                if r["key"] == key and start <= r["event_date"] <= end
                and (values is None or r["value"] in values)
                and (endpoints is None or r["endpoint"] in endpoints)
                and (accounts is None or r["accountId"] in accounts)
                and (region is None or r["region"] == region)]
        if tagged:
            assert all(r["endpoint"] == "runtime" for r in rows), "tagged usage is runtime only"
        return rows

    async def fetch(self, sql, *params):
        if "FROM f_proxy_dim_hourly" in sql or "FROM f_daily_tagged" in sql:
            rows = self._usage(sql, params)
            if "AS tok" in sql:                      # direct-provider split
                by = {}
                for r in rows:
                    by[r["endpoint"]] = by.get(r["endpoint"], 0) + r["in_tok"] + r["out_tok"]
                return [{"endpoint": e, "tok": t} for e, t in by.items()]
            by = {}
            for r in rows:
                k = (r["event_date"], r["accountId"], r["endpoint"], r["modelId"])
                cur = by.setdefault(k, [0, 0])
                cur[0] += r["in_tok"]
                cur[1] += r["out_tok"]
            # Column names as asyncpg returns them (folded to lower case).
            return [{"event_date": d, "accountid": a, "endpoint": e, "modelid": m,
                     "in_tok": i, "out_tok": o} for (d, a, e, m), (i, o) in by.items()]
        return await super().fetch(sql, *params)


def install(monkeypatch, ce_rows, tok_rows, usage, source="proxy"):
    db = AttrDB(ce_rows, tok_rows, usage)
    for module in (cost_alloc, cost, attribution):
        monkeypatch.setattr(module, "db", db)

    async def effective_source():
        return source
    monkeypatch.setattr(attribution, "_effective_source", effective_source)
    return db


def args(key="team", values=None, provider="all", endpoint="all", start=MON, end=WED,
         accounts=None, region="all", dim_filter=None):
    return dict(days=7, start=start.isoformat(), end=end.isoformat(), endpoint=endpoint,
                dim_key=key, dim_value=values, accounts=accounts, region=region,
                dim_filter=dim_filter, provider=provider)


async def view(**kw):
    """Headline and chart for one attribute selection."""
    summary = await attribution.xtab_cost_summary(**args(**kw))
    chart = await attribution.xtab_cost_by_model(**args(**kw))
    return summary, chart


def total(rows):
    return sum(r["total_cost"] for r in rows)


# ----------------------------------------------------- the reproduced cases
ONE = dict(start=MON, end=MON)


@pytest.mark.asyncio
async def test_a_claude_charge_is_not_amazon_spend_because_only_nova_is_tagged(monkeypatch):
    """Reproduced: headline and chart $100 under Amazon, account table $0."""
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
            [tok(MON, ACCT_A, "runtime", NOVA, 1_000_000, 100_000)],
            [use(MON, NOVA, "team", "search", 1_000_000, 100_000)])
    amazon, amazon_chart = await view(values=["search"], provider="amazon", **ONE)
    accounts = await cost.cost_by_account(fs(provider="amazon", **ONE))
    assert amazon["total_cost"] == 0
    assert amazon_chart == []
    assert total(accounts) == 0, "headline, chart and account table agree"

    whole, whole_chart = await view(values=["search"], **ONE)
    assert whole["total_cost"] == 0 and whole_chart == []
    assert whole["selection_total_cost"] == pytest.approx(100.0)
    assert whole["not_attributable_cost"] == pytest.approx(100.0)
    assert whole["not_attributable_by_provider"] == [{"provider": "anthropic", "total_cost": 100.0}]
    assert whole["scope_has_billing"] is True


@pytest.mark.parametrize("proxy_model", [
    SONNET_PROXY, "bedrock/" + SONNET, "bedrock/converse/us." + SONNET, "claude-sonnet-4.5",
    "claude-sonnet-4-5-20250929", "anthropic.claude-sonnet-4-5"])
@pytest.mark.asyncio
async def test_claude_usage_a_proxy_names_its_own_way_counts_for_anthropic(monkeypatch, proxy_model):
    """Reproduced: selecting Anthropic hid $100 of tagged Claude usage, because
    the provider was matched only on a Bedrock-shaped model id."""
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 100_000)],
            [use(MON, proxy_model, "team", "search", 1_000_000, 100_000)])
    anthropic, chart = await view(values=["search"], provider="anthropic", **ONE)
    assert anthropic["total_cost"] == pytest.approx(100.0)
    assert [(r["event_date"], r["model_label"], r["total_cost"]) for r in chart] == [
        (MON.isoformat(), proxy_model, pytest.approx(100.0))]
    assert (anthropic["unique_accounts"], anthropic["unique_services"]) == (1, 1)
    assert anthropic["by_provider"] == {"anthropic": pytest.approx(100.0)}
    assert anthropic["unmatched_usage_models"] == []
    amazon, _ = await view(values=["search"], provider="amazon", **ONE)
    assert amazon["total_cost"] == 0 and amazon["unique_services"] == 0


@pytest.mark.asyncio
async def test_a_name_that_is_not_a_billed_model_takes_no_share_and_is_listed(monkeypatch):
    """Nothing is guessed. Usage reported under an alias cannot be matched to a
    model, so it gets no dollars and the response names it."""
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 100_000)],
            [use(MON, "smart-model", "team", "search", 1_000_000, 100_000)])
    summary, chart = await view(values=["search"], **ONE)
    assert summary["total_cost"] == 0 and chart == []
    assert summary["not_attributable_cost"] == pytest.approx(100.0)
    assert summary["unmatched_usage_models"] == ["smart-model"]


@pytest.mark.asyncio
async def test_a_charge_the_native_tab_cannot_attribute_is_not_attributed_here_either(monkeypatch):
    """No CloudWatch usage was collected, so the native tab shows the charge as
    unattributed (and counts it for the provider its service names). Tagged calls
    say who used the model, not how much of an unexplained charge they are: with
    no usage of its own to measure them against, dividing it among them would
    hand the whole charge to whatever part of the traffic happens to be tagged."""
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)], [],
            [use(MON, SONNET_PROXY, "team", "search", 3_000_000, 0),
             use(MON, SONNET_PROXY, "team", "ads", 1_000_000, 0)])
    native = await cost.cost_summary(fs(provider="anthropic", **ONE))
    search, chart = await view(values=["search"], provider="anthropic", **ONE)
    assert native["total_cost"] == pytest.approx(100.0) and native["unattributed_cost"] == pytest.approx(100.0)
    assert search["total_cost"] == 0 and chart == []
    assert search["selection_total_cost"] == pytest.approx(100.0)
    assert search["not_attributable_cost"] == pytest.approx(100.0)
    assert search["not_attributable_by_provider"] == [{"provider": "anthropic", "total_cost": 100.0}]


@pytest.mark.asyncio
async def test_a_charge_with_no_usage_anywhere_is_not_given_to_usage_already_paid_for(monkeypatch):
    """$100 of Sonnet, all of it team=search. $50 of Opus with no Opus usage in
    CloudWatch or in the tagged stream. Nothing new is known about the $50, and
    Sonnet usage is not evidence for an Opus charge."""
    install(monkeypatch,
            [ce(MON, ACCT_A, SONNET_SERVICE, 100.0), ce(MON, ACCT_A, OPUS_SERVICE, 50.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0)],
            [use(MON, SONNET, "team", "search", 1_000_000, 0)])
    native = await cost.cost_summary(fs(**ONE))
    summary, chart = await view(values=["search"], **ONE)
    assert native["scope_unattributed_cost"] == pytest.approx(50.0)
    assert summary["total_cost"] == pytest.approx(100.0)
    assert summary["not_attributable_cost"] == pytest.approx(50.0)
    assert total(chart) == pytest.approx(100.0)


# -------------------------------------------- the grain of the native allocation
@pytest.mark.asyncio
async def test_one_accounts_charge_is_not_handed_to_another_accounts_team(monkeypatch):
    """Account A: $100 of Claude, none of its usage tagged. Account B: $1 of
    Claude, tagged team=search. Dividing by provider across the fleet showed
    search $101, while the two account views showed $0 and $1."""
    install(monkeypatch,
            [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0), ce(MON, ACCT_B, CLAUDE_SERVICE, 1.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 9_000_000, 0),
             tok(MON, ACCT_B, "runtime", SONNET, 1_000_000, 0)],
            [use(MON, SONNET, "team", "search", 1_000_000, 0, acct=ACCT_B)])
    fleet, _ = await view(values=["search"], **ONE)
    only_a, _ = await view(values=["search"], accounts=[ACCT_A], **ONE)
    only_b, _ = await view(values=["search"], accounts=[ACCT_B], **ONE)
    assert (only_a["total_cost"], only_b["total_cost"]) == (0, pytest.approx(1.0))
    assert fleet["total_cost"] == pytest.approx(1.0)
    assert fleet["not_attributable_cost"] == pytest.approx(100.0)
    assert fleet["unique_accounts"] == 1


@pytest.mark.asyncio
async def test_a_model_is_not_shown_more_than_it_was_billed(monkeypatch):
    """$100 of Opus and $1 of Sonnet. team=search only called Sonnet. Dividing
    by provider drew $101 on the Sonnet bar."""
    install(monkeypatch,
            [ce(MON, ACCT_A, OPUS_SERVICE, 100.0), ce(MON, ACCT_A, SONNET_SERVICE, 1.0)],
            [tok(MON, ACCT_A, "runtime", OPUS, 1_000_000, 0),
             tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0)],
            [use(MON, SONNET, "team", "search", 1_000_000, 0)])
    native = {r["modelId"]: r["total_cost"] for r in await cost.cost_by_model_detailed(fs(**ONE))}
    summary, chart = await view(values=["search"], **ONE)
    assert [(r["model_label"], r["total_cost"]) for r in chart] == [(SONNET, pytest.approx(1.0))]
    assert all(r["total_cost"] <= native[r["model_label"]] + 0.01 for r in chart)
    assert summary["not_attributable_cost"] == pytest.approx(100.0)


@pytest.mark.parametrize("source", ["invocation_logs", "proxy"])
@pytest.mark.asyncio
async def test_a_value_with_one_percent_of_the_usage_is_not_shown_the_whole_bill(monkeypatch, source):
    """CloudWatch saw 100M Claude tokens ($300). One caller tags its requests and
    accounts for 1M of them. Requests without the key have no row for it, so
    dividing only among tagged usage handed that caller all $300."""
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 300.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 100_000_000, 0)],
            [use(MON, SONNET, "team", "search", 1_000_000, 0)], source=source)
    summary, chart = await view(values=["search"], **ONE)
    assert summary["total_cost"] == pytest.approx(3.0)
    assert summary["not_attributable_cost"] == pytest.approx(297.0)
    assert total(chart) == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_tagged_usage_that_reports_more_tokens_than_cloudwatch_still_adds_up(monkeypatch):
    """A proxy may count tokens CloudWatch does not. The values then share the
    model's dollars between them; they never add up to more than it was billed."""
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0)],
            [use(MON, SONNET, "team", "search", 3_000_000, 0),
             use(MON, SONNET, "team", "ads", 1_000_000, 0)])
    search, _ = await view(values=["search"], **ONE)
    ads, _ = await view(values=["ads"], **ONE)
    assert (search["total_cost"], ads["total_cost"]) == (pytest.approx(75.0), pytest.approx(25.0))
    assert search["not_attributable_cost"] == 0


@pytest.mark.asyncio
async def test_usage_that_reports_no_account_is_matched_across_accounts(monkeypatch):
    """A proxy need not report the AWS account. Its usage cannot be placed in
    one, so it is matched against the model's dollars across the accounts in
    view, and the account tile says the accounts are not known rather than "1"."""
    install(monkeypatch,
            [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0), ce(MON, ACCT_B, CLAUDE_SERVICE, 50.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 2_000_000, 0),
             tok(MON, ACCT_B, "runtime", SONNET, 1_000_000, 0)],
            [use(MON, SONNET_PROXY, "team", "search", 3_000_000, 0, acct=NO_ACCOUNT)])
    summary, _ = await view(values=["search"], **ONE)
    assert summary["total_cost"] == pytest.approx(150.0)
    assert summary["unique_accounts"] is None and summary["unique_services"] == 1
    assert summary["accounts_identified"] is False
    scoped, _ = await view(values=["search"], accounts=[ACCT_A], **ONE)
    assert scoped["total_cost"] == 0, "an account scope selects only usage known to be in it"
    assert scoped["not_attributable_cost"] == pytest.approx(100.0)
    assert scoped["unique_accounts"] == 0


@pytest.mark.asyncio
async def test_usage_with_an_account_comes_first_and_only_in_its_own_account(monkeypatch):
    """Account A's usage names A; other usage names no account. A's dollars go
    to A's own usage. Usage without an account takes what is left: account B's."""
    install(monkeypatch,
            [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0), ce(MON, ACCT_B, CLAUDE_SERVICE, 50.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0),
             tok(MON, ACCT_B, "runtime", SONNET, 1_000_000, 0)],
            [use(MON, SONNET, "team", "search", 1_000_000, 0, acct=ACCT_A),
             use(MON, SONNET, "team", "ads", 1_000_000, 0, acct=NO_ACCOUNT)])
    search, _ = await view(values=["search"], **ONE)
    ads, _ = await view(values=["ads"], **ONE)
    every, _ = await view(**ONE)
    assert search["total_cost"] == pytest.approx(100.0)
    assert ads["total_cost"] == pytest.approx(50.0)
    assert every["total_cost"] == pytest.approx(150.0) and every["not_attributable_cost"] == 0
    assert every["unique_accounts"] == 1 and every["accounts_identified"] is True


@pytest.mark.asyncio
async def test_a_credit_stays_reported_and_the_identity_still_holds(monkeypatch):
    """Monday: $100 of Claude, all of it team=search. Tuesday: a $50 credit on a
    day with no tagged usage. search did use $100 of Claude; the credit belongs
    to no value. The figure without the attribute is $50, so the response has to
    carry the -$50 or the two would not reconcile, and the tab has to show it."""
    install(monkeypatch,
            [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0), ce(TUE, ACCT_A, CLAUDE_SERVICE, -50.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0),
             tok(TUE, ACCT_A, "runtime", SONNET, 1_000_000, 0)],
            [use(MON, SONNET, "team", "search", 1_000_000, 0)])
    native = await cost.cost_summary(fs(provider="anthropic"))
    summary, chart = await view(values=["search"], provider="anthropic")
    assert native["total_cost"] == pytest.approx(50.0)
    assert summary["total_cost"] == pytest.approx(100.0) and total(chart) == pytest.approx(100.0)
    assert summary["not_attributable_cost"] == pytest.approx(-50.0)
    assert summary["total_cost"] + summary["not_attributable_cost"] == pytest.approx(
        summary["selection_total_cost"])
    tab = (ROOT / "frontend/src/tabs/CostTab.jsx").read_text()
    assert "notAttributable < -0.005" in tab, "a credit that no value takes is shown, not hidden"


@pytest.mark.asyncio
async def test_the_provider_split_is_the_one_the_selection_uses(monkeypatch):
    """Usage recorded under an inference-profile ARN states no provider to the
    provider filter. The attribute view labelled it anthropic while selecting
    anthropic returned nothing."""
    arn = f"arn:aws:bedrock:us-east-1:{ACCT_A}:inference-profile/us.{SONNET}"
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
            [tok(MON, ACCT_A, "runtime", arn, 1_000_000, 0)],
            [use(MON, arn, "team", "search", 1_000_000, 0)], source="invocation_logs")
    whole, _ = await view(values=["search"], **ONE)
    native = await cost.cost_summary(fs(**ONE))
    assert whole["total_cost"] == pytest.approx(100.0)
    assert whole["by_provider"] == {k: pytest.approx(v) for k, v in native["by_provider"].items()}
    for provider, amount in whole["by_provider"].items():
        if provider != "unknown":
            picked, _ = await view(values=["search"], provider=provider, **ONE)
            assert picked["total_cost"] == pytest.approx(amount)
    anthropic, _ = await view(values=["search"], provider="anthropic", **ONE)
    assert anthropic["total_cost"] == pytest.approx(whole["by_provider"].get("anthropic", 0.0))


@pytest.mark.asyncio
async def test_an_attribute_value_gets_only_dollars_of_models_in_the_selection(monkeypatch):
    """Provider "moonshot" selected. `search` only called the moonshot.* model,
    `ads` only the moonshotai.* model, which the selection excludes."""
    old, new = "moonshot.kimi-k2-thinking", "moonshotai.kimi-k2.5"
    install(monkeypatch, [ce(MON, ACCT_A, BEDROCK, 100.0)],
            [tok(MON, ACCT_A, "runtime", old, 1_000_000, 0),
             tok(MON, ACCT_A, "runtime", new, 1_000_000, 0)],
            [use(MON, old, "team", "search", 1_000_000, 0),
             use(MON, new, "team", "ads", 1_000_000, 0)])
    table = await cost.cost_by_model_detailed(fs(provider="moonshot", **ONE))
    search, _ = await view(values=["search"], provider="moonshot", **ONE)
    ads, ads_chart = await view(values=["ads"], provider="moonshot", **ONE)
    assert [r["modelId"] for r in table] == [old]
    assert search["total_cost"] == pytest.approx(50.0)
    assert ads["total_cost"] == 0 and ads_chart == []


@pytest.mark.asyncio
async def test_the_headline_is_the_sum_of_the_chart_rows_however_small(monkeypatch):
    models = [f"anthropic.claude-sonnet-4-5-x{i}" for i in range(300)]
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 0.01)],
            [tok(MON, ACCT_A, "runtime", m, 1_000_000, 0) for m in models],
            [use(MON, m, "team", "search", 1_000_000, 0) for m in models])
    summary, chart = await view(values=["search"], **ONE)
    assert len(chart) == 300
    assert total(chart) == pytest.approx(summary["total_cost"], abs=0.005)


# ---------------------------------------- one pool per billed id, any row order
ARN = f"arn:aws:bedrock:us-east-1:{ACCT_A}:inference-profile/us.{SONNET}"
V1 = "anthropic.claude-3-5-sonnet-20240620-v1:0"
V2 = "anthropic.claude-3-5-sonnet-20241022-v2:0"
T1, T2 = "amazon.titan-embed-text-v1", "amazon.titan-embed-text-v2:0"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.asyncio
async def test_a_model_recorded_under_its_id_and_an_arn_gives_one_answer(monkeypatch, reverse):
    """CloudWatch has the model under its id and under a profile ARN. Merging the
    two into one pool took the price and provider of whichever row came first:
    $85.71 or $14.29 for the same data, and a provider split that selecting the
    provider did not return."""
    tok_rows = [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0),
                tok(MON, ACCT_A, "runtime", ARN, 1_000_000, 0)]
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
            tok_rows[::-1] if reverse else tok_rows,
            [use(MON, SONNET, "team", "search", 1_000_000, 0)])       # all of the id's traffic
    native = {r["modelId"]: r["total_cost"] for r in await cost.cost_by_model_detailed(fs(**ONE))}
    whole, chart = await view(values=["search"], **ONE)
    picked, _ = await view(values=["search"], provider="anthropic", **ONE)
    assert native[SONNET] == pytest.approx(85.71, abs=0.01), "the ARN is weighed at the default price"
    assert whole["total_cost"] == pytest.approx(native[SONNET], abs=0.01)
    assert [(r["model_label"], r["total_cost"]) for r in chart] == [(SONNET, pytest.approx(native[SONNET]))]
    assert whole["by_provider"] == {"anthropic": pytest.approx(native[SONNET])}
    assert picked["total_cost"] == pytest.approx(whole["by_provider"]["anthropic"], abs=0.01)
    assert whole["not_attributable_cost"] == pytest.approx(native[ARN], abs=0.01)


@pytest.mark.parametrize("ce_rows,tok_rows,usage", [
    # $10 billed as "Claude 3.5 Sonnet", $100 as "... v2". search called v1 only.
    ([ce(MON, ACCT_A, "Claude 3.5 Sonnet (Amazon Bedrock Edition)", 10.0),
      ce(MON, ACCT_A, "Claude 3.5 Sonnet v2 (Amazon Bedrock Edition)", 100.0)],
     [tok(MON, ACCT_A, "runtime", V1, 1_000_000, 0), tok(MON, ACCT_A, "runtime", V2, 1_000_000, 0)],
     [use(MON, V1, "team", "search", 1_000_000, 0)]),
    # Titan v1 $10, v2 $90; the proxy counts more v1 tokens than CloudWatch.
    ([ce(MON, ACCT_A, BEDROCK, 100.0)],
     [tok(MON, ACCT_A, "runtime", T1, 1_000_000, 0), tok(MON, ACCT_A, "runtime", T2, 9_000_000, 0)],
     [use(MON, T1, "team", "search", 5_000_000, 0)]),
    # v1 usage on a day only v2 was billed: it is not v2's usage.
    ([ce(MON, ACCT_A, BEDROCK, 100.0)],
     [tok(MON, ACCT_A, "runtime", T2, 9_000_000, 0)],
     [use(MON, T1, "team", "search", 5_000_000, 0)]),
], ids=["claude 3.5 sonnet v1/v2", "titan embed v1/v2", "v1 usage, only v2 billed"])
@pytest.mark.asyncio
async def test_a_model_is_not_drawn_with_another_releases_dollars(monkeypatch, ce_rows, tok_rows, usage):
    """Dropping "-v2" from the name put two releases of a model in one pool."""
    install(monkeypatch, ce_rows, tok_rows, usage)
    native = {r["modelId"]: r["total_cost"] for r in await cost.cost_by_model_detailed(fs(**ONE))}
    summary, chart = await view(values=["search"], **ONE)
    for row in chart:
        assert row["total_cost"] <= native.get(row["model_label"], 0.0) + 0.01, row
    assert summary["total_cost"] == pytest.approx(native.get(usage[0]["modelId"], 0.0))


@pytest.mark.asyncio
async def test_a_name_without_a_release_is_divided_among_the_releases_in_use(monkeypatch):
    """`claude-3-5-sonnet` could be either release. It is divided between them in
    proportion to each one's own usage, so neither is drawn above its figure;
    `claude-3-5-sonnet-20241022` names the October release and only that."""
    install(monkeypatch,
            [ce(MON, ACCT_A, "Claude 3.5 Sonnet (Amazon Bedrock Edition)", 100.0)],
            [tok(MON, ACCT_A, "runtime", V1, 1_000_000, 0), tok(MON, ACCT_A, "runtime", V2, 3_000_000, 0)],
            [use(MON, "claude-3-5-sonnet", "team", "search", 2_000_000, 0),
             use(MON, "claude-3-5-sonnet-20241022", "team", "ads", 1_500_000, 0)])
    search, _ = await view(values=["search"], **ONE)
    ads, _ = await view(values=["ads"], **ONE)
    every, _ = await view(**ONE)
    # $25 on v1 and $75 on v2. search: 0.5M of v1's 1M and 1.5M of v2's 3M.
    assert search["total_cost"] == pytest.approx(12.5 + 37.5)
    assert ads["total_cost"] == pytest.approx(75.0 * 1.5 / 3)
    assert every["total_cost"] + every["not_attributable_cost"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_a_billed_model_that_took_its_share_is_not_listed_as_unmatched(monkeypatch):
    """Tuesday has tagged usage and no charge yet (Cost Explorer lags). The model
    was given Monday's $100 and was also listed as matching no billed model."""
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0),
             tok(TUE, ACCT_A, "runtime", SONNET, 1_000_000, 0)],
            [use(MON, SONNET, "team", "search", 1_000_000, 0),
             use(TUE, SONNET, "team", "search", 1_000_000, 0)])
    summary, chart = await view(values=["search"])
    assert total(chart) == pytest.approx(100.0)
    assert summary["unmatched_usage_models"] == []
    # ... and the list does not depend on which provider or endpoint is selected.
    amazon, _ = await view(values=["search"], provider="amazon")
    assert amazon["total_cost"] == 0 and amazon["unmatched_usage_models"] == []


@pytest.mark.asyncio
async def test_usage_without_an_account_takes_nothing_where_the_account_names_that_model(monkeypatch):
    """Account A names itself on its runtime Sonnet usage. Sonnet usage on mantle
    that names no account was still given A's mantle dollars: the check was per
    endpoint instead of per model and day."""
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0),
             tok(MON, ACCT_A, "mantle", SONNET, 1_000_000, 0)],
            [use(MON, SONNET, "team", "search", 1_000_000, 0, acct=ACCT_A),
             use(MON, SONNET, "team", "ads", 1_000_000, 0, acct=NO_ACCOUNT, endpoint="mantle")])
    ads, _ = await view(values=["ads"], **ONE)
    search, _ = await view(values=["search"], **ONE)
    assert ads["total_cost"] == 0
    assert search["total_cost"] == pytest.approx(50.0)


# --------------------------------------------------- from the release review
OPUS4, OPUS3 = "anthropic.claude-opus-4-20250514-v1:0", "anthropic.claude-3-opus-20240229-v1:0"
OPUS4_SERVICE = "Claude Opus 4 (Amazon Bedrock Edition)"


@pytest.mark.asyncio
async def test_a_fully_tagged_view_keeps_the_split_between_two_models(monkeypatch):
    """$40 of "Claude Opus 4" and $60 of "Amazon Bedrock", equal usage of Opus 4
    and Claude 3 Opus, all of it tagged. The tagged view is the native split:
    $40 on Opus 4, $60 on Opus 3, $100 under Anthropic."""
    install(monkeypatch, [ce(MON, ACCT_A, OPUS4_SERVICE, 40.0), ce(MON, ACCT_A, BEDROCK, 60.0)],
            [tok(MON, ACCT_A, "runtime", OPUS4, 1_000_000, 0),
             tok(MON, ACCT_A, "runtime", OPUS3, 1_000_000, 0)],
            [use(MON, OPUS4, "team", "search", 1_000_000, 0),
             use(MON, OPUS3, "team", "search", 1_000_000, 0)])
    native = {r["modelId"]: r["total_cost"] for r in await cost.cost_by_model_detailed(fs(**ONE))}
    summary, chart = await view(values=["search"], provider="anthropic", **ONE)
    assert native == {OPUS4: pytest.approx(40.0), OPUS3: pytest.approx(60.0)}
    assert summary["total_cost"] == pytest.approx(100.0) and summary["not_attributable_cost"] == 0
    assert {r["model_label"]: r["total_cost"] for r in chart} == {
        OPUS4: pytest.approx(40.0), OPUS3: pytest.approx(60.0)}


@pytest.mark.asyncio
async def test_an_account_filter_with_no_readable_id_selects_nothing_here_too(monkeypatch):
    """An eleven-digit account in the attribute cost API returned the same $100
    as no filter at all."""
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0)],
            [use(MON, SONNET, "team", "search", 1_000_000, 0)])
    unfiltered, _ = await view(values=["search"], **ONE)
    eleven, chart = await view(values=["search"], accounts=["11111111111"], **ONE)
    unmonitored, _ = await view(values=["search"], accounts=["999999999999"], **ONE)
    assert unfiltered["total_cost"] == pytest.approx(100.0)
    assert eleven["total_cost"] == 0 and eleven["selection_total_cost"] == 0 and chart == []
    assert eleven["scope_has_billing"] is False
    assert unmonitored["total_cost"] == 0


# --------------------------------------------- found by a third independent pass
@pytest.mark.asyncio
async def test_usage_without_an_account_is_not_blocked_by_another_release(monkeypatch):
    """Account A names itself on the June release. Usage of the October release
    that names no account was refused A's October dollars, and the billed id was
    listed as matching no model: the rule was keyed by model name, not by id."""
    install(monkeypatch, [ce(MON, ACCT_A, BEDROCK, 100.0)],
            [tok(MON, ACCT_A, "runtime", V1, 1_000_000, 0), tok(MON, ACCT_A, "runtime", V2, 1_000_000, 0)],
            [use(MON, V1, "team", "search", 1_000_000, 0, acct=ACCT_A),
             use(MON, V2, "team", "ads", 1_000_000, 0, acct=NO_ACCOUNT)])
    ads, _ = await view(values=["ads"], **ONE)
    assert ads["total_cost"] == pytest.approx(50.0)
    assert ads["unmatched_usage_models"] == []


@pytest.mark.parametrize("name,billed", [
    ("gpt-oss-120b", "openai.gpt-oss-120b-1:0"),
    ("openai.gpt-oss-120b", "openai.gpt-oss-120b-1:0"),
    ("mistral-large", "mistral.mistral-large-2402-v1:0"),
    ("mistral-large-latest", "mistral.mistral-large-2402-v1:0"),
    ("pixtral-large", "mistral.pixtral-large-2502-v1:0"),
    ("rerank-v3.5", "cohere.rerank-v3-5:0"),
    ("gateway/llama3-70b-instruct", "meta.llama3-70b-instruct-v1:0"),
    ("innovation/llama3-70b-instruct", "meta.llama3-70b-instruct-v1:0"),   # "nova" is not a word here
])
@pytest.mark.asyncio
async def test_a_name_without_a_release_means_the_billed_release(monkeypatch, name, billed):
    """Releases are also written `-2402` (year and month) and `-1:0`. Reading
    only `-YYYYMMDD` and `-vN` left these names matching nothing. And the
    provider is read from the model part of a name, never from a routing prefix."""
    install(monkeypatch, [ce(MON, ACCT_A, BEDROCK, 100.0)],
            [tok(MON, ACCT_A, "runtime", billed, 1_000_000, 1_000_000)],
            [use(MON, name, "team", "search", 1_000_000, 1_000_000)])
    summary, _ = await view(values=["search"], **ONE)
    assert summary["total_cost"] == pytest.approx(100.0)
    assert summary["unmatched_usage_models"] == []


@pytest.mark.parametrize("name,billed", [
    ("mistral-large-2407", "mistral.mistral-large-2402-v1:0"),            # another release
    ("claude-opus-4", "anthropic.claude-opus-4-1-20250805-v1:0"),         # another model
    ("claude-sonnet-4", SONNET),
    ("cohere.embed-v3", "cohere.embed-v4:0"),
])
def test_a_different_release_or_model_is_not_matched(name, billed):
    assert cost_alloc._refers_to(name, billed) is False


@pytest.mark.asyncio
async def test_a_model_used_in_the_window_is_not_listed_as_matching_no_model(monkeypatch):
    """CloudWatch has the model on Monday; the tagged calls are on Tuesday. They
    take no dollars (there are none to take that day), and the name is still a
    model that was used, so it is not reported as matching none."""
    install(monkeypatch, [ce(MON, ACCT_A, BEDROCK, 100.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0)],
            [use(TUE, SONNET, "team", "search", 1_000_000, 0),
             use(TUE, "smart-model", "team", "search", 1_000_000, 0)])
    summary, _ = await view(values=["search"])
    assert summary["total_cost"] == 0
    assert summary["unmatched_usage_models"] == ["smart-model"]


@pytest.mark.asyncio
async def test_usage_that_accounts_for_every_token_takes_every_dollar(monkeypatch):
    """One model addressed three ways with different input and output mixes, and
    a proxy that reports the model's own name for all of it. Dividing the name's
    tokens by each id's total left $30 unassigned; input now follows input and
    output follows output."""
    m = 1_000_000
    install(monkeypatch, [ce(MON, ACCT_A, BEDROCK, 100.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, m, 0),
             tok(MON, ACCT_A, "runtime", "us." + SONNET, 0, m),
             tok(MON, ACCT_A, "runtime", ARN, m, m)],
            [use(MON, SONNET_PROXY, "team", "search", 2 * m, 2 * m)])
    summary, _ = await view(values=["search"], **ONE)
    assert summary["total_cost"] == pytest.approx(100.0)
    assert summary["not_attributable_cost"] == pytest.approx(0.0, abs=0.01)


@pytest.mark.asyncio
async def test_one_reported_name_collects_every_id_it_was_placed_on(monkeypatch):
    """The chart is labelled with the name the caller reported. Here the name is
    the id on Monday and the same model through a profile on Tuesday, so its bar
    is the two ids together: what is bounded is each id's own dollars."""
    install(monkeypatch, [ce(MON, ACCT_A, BEDROCK, 100.0), ce(TUE, ACCT_A, BEDROCK, 60.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 1_000_000, 0),
             tok(TUE, ACCT_A, "runtime", "us." + SONNET, 1_000_000, 0)],
            [use(MON, SONNET, "team", "search", 1_000_000, 0),
             use(TUE, SONNET, "team", "search", 500_000, 0)])
    native = {r["modelId"]: r["total_cost"] for r in await cost.cost_by_model_detailed(fs())}
    _, chart = await view(values=["search"])
    assert {r["event_date"]: r["total_cost"] for r in chart} == {
        MON.isoformat(): pytest.approx(native[SONNET]), TUE.isoformat(): pytest.approx(30.0)}
    assert total(chart) <= native[SONNET] + native["us." + SONNET] + 0.01


# ------------------------------------------------------------- the contract
@pytest.fixture
def mixed(monkeypatch):
    """Two providers, two endpoints, two accounts, three days, and usage that
    carries `team` for only part of it.

    Allocated natively: Monday $600 of Claude is $450 runtime + $150 mantle and
    $100 of Nova; Tuesday $300 of Claude (account A) and $80 of Nova (account
    B); Wednesday $50 of Claude and $15 of a non-model service have no usage."""
    return install(
        monkeypatch,
        ce_rows=[
            ce(MON, ACCT_A, CLAUDE_SERVICE, 600.0), ce(MON, ACCT_A, BEDROCK, 100.0),
            ce(TUE, ACCT_A, CLAUDE_SERVICE, 300.0), ce(TUE, ACCT_B, BEDROCK, 80.0),
            ce(WED, ACCT_A, CLAUDE_SERVICE, 50.0),
            ce(WED, ACCT_A, "Amazon Bedrock AgentCore", 15.0),
        ],
        tok_rows=[
            tok(MON, ACCT_A, "runtime", SONNET, 3_000_000, 300_000),
            tok(MON, ACCT_A, "mantle", SONNET, 1_000_000, 100_000),
            tok(MON, ACCT_A, "runtime", NOVA, 5_000_000, 1_000_000),
            tok(TUE, ACCT_A, "runtime", SONNET, 2_000_000, 200_000),
            tok(TUE, ACCT_B, "runtime", NOVA, 3_000_000, 500_000),
        ],
        usage=[
            # Monday runtime Claude is fully tagged: search 2/3, ads 1/3.
            use(MON, SONNET_PROXY, "team", "search", 2_000_000, 200_000),
            use(MON, SONNET_PROXY, "team", "ads", 1_000_000, 100_000),
            # Half of Monday's mantle Claude is tagged.
            use(MON, SONNET_PROXY, "team", "search", 500_000, 50_000, endpoint="mantle"),
            # 80% of Monday's Nova is tagged.
            use(MON, "nova-lite", "team", "ads", 4_000_000, 800_000),
            # Half of Tuesday's Claude is tagged.
            use(TUE, SONNET_PROXY, "team", "search", 1_000_000, 100_000),
            use(TUE, "gpt-4o", "team", "search", 9_000_000, 900_000, endpoint="openai-api"),
            use(MON, SONNET_PROXY, "env", "prod", 1_000_000, 100_000),
        ])


SEARCH = 300.0 + 75.0 + 150.0          # Mon runtime + Mon mantle + Tue
ADS = 150.0 + 80.0                     # Mon runtime Claude + Mon Nova
NOT_ATTRIBUTABLE = 75.0 + 20.0 + 150.0 + 80.0 + 50.0 + 15.0
SELECTIONS = [dict(), dict(provider="anthropic"), dict(provider="amazon"),
              dict(endpoint="runtime"), dict(endpoint="mantle"),
              dict(provider="anthropic", endpoint="runtime"),
              dict(provider="anthropic", endpoint="mantle"), dict(accounts=[ACCT_A]),
              dict(accounts=[ACCT_B]), dict(provider="amazon", accounts=[ACCT_B])]


@pytest.mark.asyncio
async def test_each_value_is_shown_the_spend_its_tokens_account_for(mixed):
    search, _ = await view(values=["search"])
    ads, _ = await view(values=["ads"])
    every, _ = await view()
    assert search["total_cost"] == pytest.approx(SEARCH)
    assert ads["total_cost"] == pytest.approx(ADS)
    assert every["total_cost"] == pytest.approx(SEARCH + ADS)
    assert every["attributable_cost"] == pytest.approx(SEARCH + ADS)
    assert every["not_attributable_cost"] == pytest.approx(NOT_ATTRIBUTABLE)
    assert every["selection_total_cost"] == pytest.approx(1145.0)
    assert {r["provider"]: r["total_cost"] for r in every["not_attributable_by_provider"]} == {
        "anthropic": 275.0, "amazon": 100.0, "unknown": 15.0}


@pytest.mark.parametrize("sel", SELECTIONS)
@pytest.mark.asyncio
async def test_the_values_of_an_attribute_divide_the_same_selection(mixed, sel):
    native = await cost.cost_summary(fs(**sel))
    parts = []
    for value in ("search", "ads"):
        summary, chart = await view(values=[value], **sel)
        assert total(chart) == pytest.approx(summary["total_cost"], abs=0.01), "headline == chart"
        assert summary["selection_total_cost"] == pytest.approx(native["total_cost"], abs=0.01)
        assert summary["total_cost"] <= native["total_cost"] + 0.01
        assert sum(summary["by_provider"].values()) == pytest.approx(summary["total_cost"], abs=0.01)
        parts.append(summary)
    every, _ = await view(**sel)                     # the key with no value chosen
    assert every["total_cost"] == pytest.approx(sum(p["total_cost"] for p in parts), abs=0.02)
    assert every["total_cost"] + every["not_attributable_cost"] == pytest.approx(
        native["total_cost"], abs=0.02), "nothing is created and nothing is lost"
    assert every["attributable_cost"] == pytest.approx(every["total_cost"], abs=0.02)


@pytest.mark.asyncio
async def test_the_fleet_view_is_the_sum_of_the_account_views(mixed):
    for value in ("search", "ads"):
        fleet, _ = await view(values=[value])
        a, _ = await view(values=[value], accounts=[ACCT_A])
        b, _ = await view(values=[value], accounts=[ACCT_B])
        assert fleet["total_cost"] == pytest.approx(a["total_cost"] + b["total_cost"])


@pytest.mark.asyncio
async def test_no_model_is_drawn_above_its_native_figure(mixed):
    native: dict = {}
    for r in await cost.cost_by_model_detailed(fs()):
        key = cost_alloc.model_key(r["modelId"])
        native[key] = native.get(key, 0.0) + r["total_cost"]
    _, chart = await view()
    drawn: dict = {}
    for r in chart:
        key = cost_alloc.model_key(r["model_label"])
        drawn[key] = drawn.get(key, 0.0) + r["total_cost"]
    assert drawn == {"claude-sonnet-4-5": pytest.approx(675.0), "nova-lite": pytest.approx(80.0)}
    assert all(drawn[k] <= native[k] + 0.01 for k in drawn)
    # Tuesday's Amazon charge is account B's, where nothing is tagged.
    amazon, _ = await view(provider="amazon")
    assert amazon["total_cost"] == pytest.approx(80.0)
    assert amazon["not_attributable_cost"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_endpoints_add_up(mixed):
    whole, _ = await view(values=["search"])
    runtime, _ = await view(values=["search"], endpoint="runtime")
    mantle, _ = await view(values=["search"], endpoint="mantle")
    assert runtime["total_cost"] == pytest.approx(whole["by_endpoint"]["runtime"], abs=0.01)
    assert mantle["total_cost"] == pytest.approx(whole["by_endpoint"]["mantle"], abs=0.01)
    assert mantle["total_cost"] == pytest.approx(75.0), "the mantle share is the real one, not a constant 0"
    assert whole["total_cost"] == pytest.approx(
        runtime["total_cost"] + mantle["total_cost"] + whole["by_endpoint"]["unknown"], abs=0.02)


@pytest.mark.asyncio
async def test_calls_made_straight_to_a_provider_take_no_share_of_the_aws_bill(mixed):
    summary, chart = await view(values=["search"])
    assert "gpt-4o" not in {r["model_label"] for r in chart}
    assert summary["cost_scope"] == "aws_cost_explorer_bedrock_only"
    assert summary["direct_provider_traffic"]["endpoints"] == ["openai-api"]
    assert summary["direct_provider_traffic"]["direct_provider_tokens"] == 9_900_000
    assert "gpt-4o" not in summary["unmatched_usage_models"], "it is not AWS-billed usage at all"


@pytest.mark.asyncio
async def test_the_chart_is_on_the_day_the_dollars_were_billed(mixed):
    _, chart = await view(values=["search"], provider="anthropic")
    by_day = {}
    for r in chart:
        by_day[r["event_date"]] = by_day.get(r["event_date"], 0) + r["total_cost"]
    assert by_day == {MON.isoformat(): pytest.approx(375.0), TUE.isoformat(): pytest.approx(150.0)}


@pytest.mark.asyncio
async def test_the_attribute_view_uses_the_selections_window(mixed):
    """It read `current_date - days` and ignored a custom range, so it covered
    different days than the figure beside it."""
    monday, _ = await view(start=MON, end=MON)
    native = await cost.cost_summary(fs(start=MON, end=MON))
    assert monday["window"] == {"start": MON.isoformat(), "end": MON.isoformat(), "days": 1}
    assert monday["selection_total_cost"] == pytest.approx(native["total_cost"])
    assert monday["total_cost"] == pytest.approx(605.0)
    assert monday["not_attributable_cost"] == pytest.approx(95.0)
    assert all("BETWEEN" in sql and "current_date" not in sql for sql in mixed.attribute_sql)


@pytest.mark.asyncio
async def test_a_region_narrows_the_slice_and_the_rest_is_reported(monkeypatch):
    install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
            [tok(MON, ACCT_A, "runtime", SONNET, 4_000_000, 0)],
            [use(MON, SONNET_PROXY, "team", "search", 3_000_000, 0, region="us-east-1"),
             use(MON, SONNET_PROXY, "team", "search", 1_000_000, 0, region="eu-west-1")])
    everywhere, _ = await view(values=["search"], **ONE)
    ireland, chart = await view(values=["search"], region="eu-west-1", **ONE)
    assert everywhere["total_cost"] == pytest.approx(100.0) and everywhere["other_regions_cost"] == 0
    assert ireland["total_cost"] == pytest.approx(25.0)
    assert total(chart) == pytest.approx(25.0)
    assert ireland["other_regions_cost"] == pytest.approx(75.0)
    assert ireland["total_cost"] + ireland["other_regions_cost"] + ireland["not_attributable_cost"] \
        == pytest.approx(ireland["selection_total_cost"])
    every, _ = await view(region="eu-west-1", **ONE)             # the key, no value chosen
    assert every["total_cost"] + every["other_regions_cost"] + every["not_attributable_cost"] \
        == pytest.approx(every["selection_total_cost"])


@pytest.mark.asyncio
async def test_an_unidentified_model_is_matched_only_to_itself(monkeypatch):
    """Usage under an application inference profile states no provider. Its
    dollars go to tagged usage of that same profile, and never to some other
    model that also states no provider."""
    install(monkeypatch, [ce(MON, ACCT_A, BEDROCK, 100.0)],
            [tok(MON, ACCT_A, "runtime", AIP, 1_000_000, 100_000)],
            [use(MON, AIP_ARN, "team", "search", 1_000_000, 100_000),
             use(MON, "some-local-model", "team", "ads", 5_000_000, 500_000)], source="invocation_logs")
    search, chart = await view(values=["search"], **ONE)
    ads, _ = await view(values=["ads"], **ONE)
    assert search["total_cost"] == pytest.approx(100.0)
    assert search["by_provider"] == {"unknown": pytest.approx(100.0)}
    assert [r["model_label"] for r in chart] == [AIP_ARN]
    assert ads["total_cost"] == 0
    assert ads["unmatched_usage_models"] == ["some-local-model"]


@pytest.mark.asyncio
async def test_invocation_log_tags_are_runtime_usage(monkeypatch):
    """Tagged usage comes from bedrock-runtime invocation logs, so it can claim
    runtime dollars only. The handler reported mantle as a constant 0 and gave
    the whole bill to runtime."""
    db = install(monkeypatch, [ce(MON, ACCT_A, CLAUDE_SERVICE, 100.0)],
                 [tok(MON, ACCT_A, "runtime", SONNET, 3_000_000, 0),
                  tok(MON, ACCT_A, "mantle", SONNET, 1_000_000, 0)],
                 [use(MON, SONNET, "team", "search", 3_000_000, 0)], source="invocation_logs")
    summary, chart = await view(values=["search"], **ONE)
    assert summary["total_cost"] == pytest.approx(75.0)
    assert summary["by_endpoint"]["runtime"] == pytest.approx(75.0)
    assert summary["not_attributable_cost"] == pytest.approx(25.0), "the mantle dollars"
    assert total(chart) == pytest.approx(75.0)
    assert all("FROM f_daily_tagged" in sql for sql in db.attribute_sql)
    assert summary["direct_provider_traffic"]["direct_provider_tokens"] == 0


@pytest.mark.asyncio
async def test_cost_is_divided_by_one_attribute_and_says_which_was_dropped(mixed):
    both = dict(dim_filter=["team:search", "env:prod"], values=["search"], start=MON, end=MON)
    summary, chart = await view(**both)
    alone, _ = await view(values=["search"], start=MON, end=MON)
    assert summary["partial"] is True and summary["filters_dropped"] == ["env=prod"]
    assert summary["total_cost"] == pytest.approx(alone["total_cost"])
    assert total(chart) == pytest.approx(summary["total_cost"], abs=0.01), \
        "the chart divides by the same attribute as the headline"


@pytest.mark.asyncio
async def test_an_unhonourable_provider_selects_nothing(mixed):
    summary, chart = await view(values=["search"], provider="not a provider!")
    assert summary["total_cost"] == 0 and chart == []
    assert (summary["unique_accounts"], summary["unique_services"]) == (0, 0)


@pytest.mark.parametrize("name,key", [
    ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4-5"),
    ("bedrock/anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4-5"),
    ("claude-sonnet-4.5", "claude-sonnet-4-5"),
    ("anthropic.claude-sonnet-4-20250514-v1:0", "claude-sonnet-4"),       # not sonnet 4.5
    ("claude-3-5-sonnet-latest", "claude-3-5-sonnet"),
    ("amazon.nova-lite-v1:0", "nova-lite"),
    ("arn:aws:bedrock:us-east-1:111111111111:application-inference-profile/abc123def456", "abc123def456"),
    ("moonshot.kimi-k2-thinking", "kimi-k2-thinking"),
    ("moonshotai.kimi-k2.5", "kimi-k2-5"),
    ("mistral.mistral-large-2402-v1:0", "mistral-large"),
    ("openai.gpt-oss-120b-1:0", "gpt-oss-120b"),
    ("anthropic.claude-opus-4-1-20250805-v1:0", "claude-opus-4-1"),     # "-1" is the model's name
    ("cohere.rerank-v3-5:0", "rerank-v3-5"),
    ("cohere.command-r-08-2024-v1:0", "command-r-08-2024"),            # not a year and month
])
def test_one_key_for_a_model_however_it_is_named(name, key):
    assert cost_alloc.model_key(name) == key


@pytest.mark.parametrize("name,refers_to", [
    ("claude-3-5-sonnet", [V1, V2]),                              # no release stated
    ("claude-3-5-sonnet-20241022", [V2]),                         # the October release
    ("bedrock/us." + V2, [V2]),
    (V1, [V1]),
    ("amazon.titan-embed-text-v1", []),                           # v1 is not v2
    ("titan-embed-text", [T2]),
    ("cohere.claude-3-5-sonnet", []),                             # names another provider
    ("smart-model", []),
])
def test_a_reported_name_never_contradicts_the_id_it_is_placed_on(name, refers_to):
    assert cost_alloc._candidates(name, [V1, V2, T2]) == sorted(refers_to)


def test_a_share_that_does_not_reconcile_is_caught():
    share = cost_alloc.AttributeShare(selection_total=10.0, attributable=8.0, not_attributable=3.0)
    with pytest.raises(AssertionError):
        share.check_reconciles()


def test_the_tab_explains_dollars_no_attribute_value_can_claim():
    tab = (ROOT / "frontend/src/tabs/CostTab.jsx").read_text()
    for field in ("not_attributable_cost", "selection_total_cost", "other_regions_cost",
                  "unmatched_usage_models"):
        assert field in tab, field
    assert "No spend is attributed to this attribute selection" in tab


# --------------------------------------------------------- generated selections
ACCT_C = "333333333333"
_CW = [SONNET, "us." + SONNET, ARN, "global.anthropic.claude-opus-4-1-20250805-v1:0", V1, V2, NOVA,
       "us.amazon.nova-pro-v1:0", T1, T2, "meta.llama3-70b-instruct-v1:0", "moonshot.kimi-k2-thinking",
       "moonshotai.kimi-k2.5", AIP]
_NAMES = _CW + [SONNET_PROXY, "claude-sonnet-4.5", "bedrock/" + SONNET, "claude-3-5-sonnet", "nova-lite",
                "kimi-k2-thinking", "smart-model", "gpt-4o", AIP_ARN, "titan-embed-text"]
_SERVICES = [BEDROCK, "Amazon Bedrock Service", SONNET_SERVICE, OPUS_SERVICE,
             "Claude 3.5 Sonnet (Amazon Bedrock Edition)", "Claude 3.5 Sonnet v2 (Amazon Bedrock Edition)",
             "Cohere Embed v2 (Amazon Bedrock Edition)", "Kimi K2 (Amazon Bedrock Edition)",
             "Amazon Bedrock AgentCore", "Llama 3 70B Instruct (Amazon Bedrock Edition)"]


def _generated(rng, credits, anonymous):
    days, accounts, endpoints = [MON, TUE, WED], [ACCT_A, ACCT_B, ACCT_C], ["runtime", "mantle"]
    sign = lambda: -1 if credits and rng.random() < 0.15 else 1  # noqa: E731
    ces = [ce(rng.choice(days), rng.choice(accounts), rng.choice(_SERVICES),
              round(sign() * rng.choice([5, 10, 40, 100, 250]) * rng.random() + 0.01, 2))
           for _ in range(rng.randint(1, 8))]
    toks = [tok(rng.choice(days), rng.choice(accounts), rng.choice(endpoints), rng.choice(_CW),
                rng.choice([0, 1, 5, 20]) * 100_000, rng.choice([0, 1, 3]) * 50_000)
            for _ in range(rng.randint(0, 10))]
    uses = [use(rng.choice(days), rng.choice(_NAMES), "team", rng.choice(["search", "ads", "ops"]),
                rng.choice([0, 1, 4, 30]) * 100_000, rng.choice([0, 1, 2]) * 50_000,
                endpoint=rng.choice(endpoints + ["openai-api", "unknown", "anthropic-api"]),
                acct=(NO_ACCOUNT if anonymous and rng.random() < 0.4 else rng.choice(accounts)),
                region=rng.choice(["us-east-1", "eu-west-1"]))
            for _ in range(rng.randint(0, 12))]
    return ces, toks, uses


@pytest.mark.parametrize("credits,anonymous,source", [
    (False, False, "proxy"), (False, True, "proxy"), (True, True, "proxy"), (False, False, "invocation_logs")],
    ids=["proxy", "proxy, some usage without an account", "proxy, credits", "invocation logs"])
@pytest.mark.asyncio
async def test_the_contract_holds_on_generated_data(monkeypatch, credits, anonymous, source):
    """120 generated fleets per mode, same seed every run, through the real
    handlers: the values reconcile to the native figure, the chart to the
    headline, no reported name is drawn above what the ids it refers to were
    billed, the fleet is the sum of its accounts, a provider's split is what
    selecting it returns, and the answer does not depend on the order rows
    arrive in."""
    import random
    rng = random.Random(20261204)
    near = lambda a, b, tol=0.05: abs(a - b) <= tol  # noqa: E731
    selections = [dict(), dict(provider="anthropic"), dict(provider="amazon"), dict(endpoint="runtime"),
                  dict(endpoint="mantle"), dict(provider="anthropic", endpoint="runtime"),
                  dict(accounts=[ACCT_A]), dict(start=MON, end=TUE), dict(provider="moonshot")]
    for _ in range(120):
        ces, toks, uses = _generated(rng, credits, anonymous)
        if source == "invocation_logs":
            uses = [dict(u, endpoint="runtime") for u in uses if u["accountId"] != NO_ACCOUNT]
        install(monkeypatch, ces, toks, uses, source=source)
        for sel in rng.sample(selections[1:], 3) + [dict()]:
            native = (await cost.cost_summary(fs(**sel)))["total_cost"]
            every, chart = await view(**sel)
            parts = [(await view(values=[v], **sel))[0]["total_cost"] for v in ("search", "ads", "ops")]
            assert near(every["selection_total_cost"], native), (sel, ces, toks, uses)
            assert near(sum(parts), every["total_cost"]), (sel, ces, toks, uses)
            assert near(every["total_cost"] + every["not_attributable_cost"], native), (sel, ces, toks, uses)
            assert near(every["attributable_cost"], every["total_cost"]), (sel, ces, toks, uses)
            assert near(total(chart), every["total_cost"]), (sel, ces, toks, uses)
            assert near(sum(every["by_provider"].values()), every["total_cost"]), (sel, ces, toks, uses)
            assert near(sum(every["by_endpoint"][k] for k in ("runtime", "mantle", "unknown")),
                        every["total_cost"]), (sel, ces, toks, uses)
            assert not {r["model_label"] for r in chart} & {"gpt-4o", "smart-model"}
        every, chart = await view()
        for provider, amount in every["by_provider"].items():
            if provider != "unknown":
                assert near((await view(provider=provider))[0]["total_cost"], amount), (provider, ces, toks, uses)
        for endpoint in ("runtime", "mantle"):
            assert near((await view(endpoint=endpoint))[0]["total_cost"], every["by_endpoint"][endpoint])
        if not credits:
            native_models = {r["modelId"]: r["total_cost"] for r in await cost.cost_by_model_detailed(fs())}
            drawn: dict = {}
            for r in chart:
                drawn[r["model_label"]] = drawn.get(r["model_label"], 0.0) + r["total_cost"]
            for label, amount in drawn.items():
                billed = sum(native_models[m] for m in cost_alloc._candidates(label, list(native_models)))
                assert amount <= billed + 0.03, (label, ces, toks, uses)
            if not anonymous:
                per_account = [(await view(accounts=[a]))[0]["total_cost"] for a in (ACCT_A, ACCT_B, ACCT_C)]
                assert near(sum(per_account), every["total_cost"]), (ces, toks, uses)
        install(monkeypatch, ces[::-1], toks[::-1], uses[::-1], source=source)
        again, _ = await view()
        assert near(again["total_cost"], every["total_cost"], 0.005), "row order changed the answer"
        assert again["by_provider"].keys() == every["by_provider"].keys()
        assert sorted(again["unmatched_usage_models"]) == sorted(every["unmatched_usage_models"])
