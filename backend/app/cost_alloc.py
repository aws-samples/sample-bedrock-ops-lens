"""One Cost Explorer allocation, computed once per request scope.

Audit findings 05, 06, 07. Cost widgets used three different bases and
lost money in two places:

  05  /cost-by-model returned BEFORE any endpoint slicing whenever CE reported
      a per-model "... (Amazon Bedrock Edition)" service, so the model chart and
      the concentration table showed COMBINED spend under a Mantle headline —
      $96,699.54 of chart against an $11,428.82 headline (8.46x), with a
      concentration row ($24,638 of Nova Lite) exceeding the whole headline.
  06  Two paths dropped charges: any Edition row suppressed the consolidated
      "Amazon Bedrock" service entirely ($30 + $70 -> a $30 chart under a $100
      headline), and the fallback iterated TOKEN rows, so a billed account-day
      with no token rows produced no output bucket at all.
  07  The headline allocated endpoints on whole-window token weights while the
      daily chart allocated per day. Those are not additive: $90 at 90% + $10 at
      10% is $82 by day but $50 by window. Prior-period values also reused the
      CURRENT window's endpoint fraction.

CONTRACT
  * ONE basis: every figure is allocated per (event_date, accountId), then
    aggregated. Whatever a caller groups by, it is summing the same numbers.
  * Money is conserved. For any scope:
        sum(by_model) + unattributed_selected == selected-endpoint total
        sum(by_endpoint.values()) + unattributed == scope_total
  * CE dollars carry no endpoint dimension (AWS does not bill per endpoint), so
    the endpoint split is an ESTIMATE derived from each endpoint's priced-token
    weight. `basis` says so, and callers surface it.
  * Charges with no token basis in their (date, account) are NOT redistributed
    onto other accounts or models: they land in `unattributed`, on the date
    they were billed.
  * A charge that NAMES a model family ("Claude Sonnet (Amazon Bedrock
    Edition)") stays within that family. When the family has no usage that
    day the dollars are unattributed, never handed to another family's models:
    a Claude charge next to Nova-only usage used to become Amazon spend. The
    provider the service name identifies is kept, so those dollars still count
    for that provider.
  * A name that identifies a provider is only ever the bill for that provider's
    models. Vendor words are dropped before the name is matched to a model id,
    so "Cohere Embed v2" matched amazon.titan-embed-text-v2 on "embed" and
    "v2" until the provider had to agree as well.
  * A consolidated charge ("Amazon Bedrock") is shared over the models that no
    named service billed the same account and day, because a named service is
    that family's bill. When every model present is billed by a named service
    the consolidated charge has no usage behind it and is unattributed: $30 of
    Claude plus $70 of "Amazon Bedrock" next to Claude-only usage is $30 of
    Claude and $70 unattributed, not $100 of Claude.
  * A selection (endpoint, provider) is applied AFTER each charge is shared
    across every model eligible for it. Narrowing the candidates first would
    hand the selected provider 100% of a consolidated charge.
  * Provider totals reconcile for the unselected endpoint scope:
        sum(by_provider.values()) + unattributed_no_provider == scope_total
    where by_provider["unknown"] holds usage whose provider cannot be read from
    its model id (an unresolved application inference profile, an ARN).
  * A custom-attribute view (share_by_attribute) divides the dollars of the SAME
    selection, at the grain they were allocated: the dollars of one model id in
    one account, day and endpoint go to usage of THAT model in THAT account
    which carries the attribute, in proportion to the tokens it accounts for.
    Nothing moves to another account, another model or another provider, and
    the result does not depend on the order rows arrive in or on what else is
    selected. Dollars the attribute's usage does not account for (no such usage,
    or usage without the attribute) go to no value and are reported:
        sum over values(share.total) + share.not_attributable == selected total
    With no credits in the window a value therefore never exceeds the native
    figure for the same model. A credit on a day with no matching usage stays in
    not_attributable as a negative amount.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from . import db
from .filters import FilterSet, PROVIDER_PREFIX, _GEO_STRIP_RE, _SAFE_PROVIDER_RE
from .routers.model_insights import BEDROCK_PRICING

ALLOCATION_BASIS = "per_account_day_priced_token_share"
UNATTRIBUTED_LABEL = "__unattributed__"

# Vendor / marketing words that appear in CE service names but not model ids.
_SERVICE_NOISE = {
    "amazon", "bedrock", "edition", "aws", "anthropic", "meta", "mistral",
    "ai21", "cohere", "stability", "labs", "inc", "the", "for", "model",
    "models", "service", "services", "openai",
}


_GEO_PREFIX = re.compile(_GEO_STRIP_RE)


def _provider_of(model_id: str | None) -> str:
    """Provider segment of a modelId, for pricing. An inference-profile geo
    prefix is stripped first: "us.anthropic.claude-..." is priced as anthropic.
    Reading the prefix as the provider priced every cross-Region profile at the
    default rate, so the same Claude traffic weighed about a sixth as much when
    it was called through a profile."""
    if not model_id:
        return "other"
    stripped = _GEO_PREFIX.sub("", model_id)
    return stripped.split(".")[0].lower() if "." in stripped else "other"


def model_in_provider(model_id: str | None, provider: str) -> bool:
    """The provider filter, exactly as every usage tab applies it in SQL
    (filters.build_where): strip an inference-profile geo prefix, then match the
    provider's leading segment. "us.anthropic.claude-..." is anthropic."""
    if provider == "all":
        return True
    stripped = _GEO_PREFIX.sub("", model_id or "")
    return stripped.startswith(PROVIDER_PREFIX.get(provider, provider + "."))


UNKNOWN_PROVIDER = "unknown"


def resolved_provider(model_id: str | None) -> str | None:
    """The provider a model id states, or None when it states none.

    A bare application-inference-profile id ("abc123def456") or an ARN carries no
    provider segment. Such usage is real and is allocated its share of the bill,
    but it belongs to no provider selection, so it is tracked as its own
    "unknown" amount rather than vanishing from the provider totals."""
    stripped = _GEO_PREFIX.sub("", model_id or "")
    if "." not in stripped:
        return None
    segment = stripped.split(".")[0].lower()
    return segment if _SAFE_PROVIDER_RE.match(segment) else None


# Words in a Cost Explorer service name that identify the provider it bills
# for. Used only for a named service with NO matching usage, so its dollars can
# still be counted for the right provider. "amazon" is deliberately absent: it
# appears in every "(Amazon Bedrock Edition)" name.
_SERVICE_PROVIDER_WORDS = (
    ("anthropic", ("anthropic", "claude")),
    ("amazon", ("nova", "titan")),
    ("meta", ("llama",)),
    ("mistral", ("mistral", "pixtral")),
    ("cohere", ("cohere",)),
    ("ai21", ("ai21", "jurassic", "jamba")),
    ("stability", ("stability", "stable diffusion", "stable image")),
    ("deepseek", ("deepseek",)),
    ("qwen", ("qwen",)),
    ("writer", ("palmyra",)),
    ("twelvelabs", ("twelvelabs", "marengo", "pegasus")),
    ("openai", ("openai",)),
    ("nvidia", ("nvidia",)),
    ("moonshotai", ("moonshot", "kimi")),
)


def service_provider(service: str | None) -> str | None:
    """Provider a named Cost Explorer service bills for, when its name says so."""
    name = (service or "").lower()
    for provider, words in _SERVICE_PROVIDER_WORDS:
        if any(word in name for word in words):
            return provider
    return None


# Bedrock spells one provider two ways in model ids (moonshot.kimi-k2-thinking,
# moonshotai.kimi-k2.5).
_PROVIDER_ALIASES = {"moonshot": "moonshotai"}

# A provider segment as Bedrock writes it: letters only, plus "ai21".
_PROVIDER_SEGMENT = re.compile(r"^(?:[a-z]{2,31}|ai21)$")

# Words that identify the provider in a model name a client or proxy reports,
# which need not be a Bedrock model id ("claude-3-5-sonnet", "bedrock/nova-pro").
_USAGE_PROVIDER_WORDS = (
    ("anthropic", ("anthropic", "claude")),
    ("amazon", ("nova", "titan")),
    ("meta", ("llama",)),
    ("mistral", ("mistral", "pixtral", "mixtral", "codestral")),
    ("cohere", ("cohere", "command-r")),
    ("ai21", ("ai21", "jurassic", "jamba")),
    ("stability", ("stability", "stable-diffusion", "stable-image")),
    ("deepseek", ("deepseek",)),
    ("qwen", ("qwen",)),
    ("writer", ("palmyra",)),
    ("twelvelabs", ("twelvelabs", "marengo", "pegasus")),
    ("openai", ("openai", "gpt-")),
    ("nvidia", ("nvidia", "nemotron")),
    ("moonshotai", ("moonshot", "kimi")),
)


def canonical_provider(provider: str | None) -> str | None:
    return _PROVIDER_ALIASES.get(provider, provider) if provider else provider


def usage_provider(model: str | None) -> str | None:
    """Provider of a model name however it is written, or None.

    A Bedrock model id states it ("us.anthropic.claude-...", also as the last
    segment of an ARN or of a routed name such as "bedrock/anthropic.claude-...").
    A proxy may report only the model's own name ("claude-3-5-sonnet"), where the
    family word identifies it. The provider filter matched only the dotted form,
    so Claude usage reported through a proxy was under no provider at all."""
    name = (model or "").strip().lower()
    if not name:
        return None
    tail = _GEO_PREFIX.sub("", name.rsplit("/", 1)[-1])
    if "." in tail:
        segment = tail.split(".", 1)[0]
        if _PROVIDER_SEGMENT.match(segment):
            return segment
    # Family words are looked for in the model part only, and only where a word
    # begins: "innovation/llama3-70b" is not Amazon because it contains "nova".
    for provider, words in _USAGE_PROVIDER_WORDS:
        if any(re.search(r"(?:^|[^a-z0-9])" + re.escape(word), tail) for word in words):
            return provider
    return None


def _priced_weight(in_tok: int, out_tok: int, model_id: str | None) -> float:
    """Dollar-shaped weight for a token bundle, so allocation tracks spend mix
    rather than raw token counts (an embedding call and an Opus call are not
    worth the same per token)."""
    price = BEDROCK_PRICING.get(_provider_of(model_id),
                                {"input": 0.50, "output": 1.50})
    return (in_tok / 1_000_000) * price["input"] + (out_tok / 1_000_000) * price["output"]


def _canon(s: str) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


def service_model_tokens(service: str) -> list[str]:
    """Distinctive tokens of a CE service name, for matching against modelIds.

    "Claude Sonnet (Amazon Bedrock Edition)" -> ['claude', 'sonnet']
    "Amazon Nova (Amazon Bedrock Edition)"   -> ['nova']
    "Amazon Bedrock"                         -> []   (consolidated: no model)
    """
    cleaned = (service or "").replace("(", " ").replace(")", " ").replace("-", " ")
    toks = [t for t in cleaned.lower().split() if t and t not in _SERVICE_NOISE]
    return toks


def _name_runs(text: str | None) -> list[str]:
    """A name as runs of letters and runs of digits: "llama3-70b" -> llama, 3, 70, b."""
    return re.findall(r"[a-z]+|\d+", (text or "").lower())


def _service_shape(service_tokens: list[str]) -> tuple[set[str], list[str], str | None]:
    """What a named service states: its words, its version numbers in order, and
    a release written "v2" (None when it states none)."""
    runs = _name_runs(" ".join(service_tokens))
    words: set[str] = set()
    numbers: list[str] = []
    release = None
    i = 0
    while i < len(runs):
        run = runs[i]
        if run == "v" and i + 1 < len(runs) and runs[i + 1].isdigit():
            release = str(int(runs[i + 1]))
            i += 2
            continue
        if run.isdigit():
            numbers.append(str(int(run)))
        else:
            words.add(run)
        i += 1
    return words, numbers, release


def service_matches_model(service_tokens: list[str], model_id: str) -> bool:
    """Whether a named service is the bill for this model, by the model's own
    name: every word the service states is a word of the model's name, and the
    version numbers it states are exactly the model's.

    The service used to be matched as substrings of the whole id, so the "4" in
    "Claude Opus 4" was found in the release date of claude-3-opus-20240229 and
    an Opus 4 charge was shared with Opus 3. The date, the "-v1" version and the
    revision are not part of the model's name (see model_parts) and take no part
    here, except that a service which states a release ("... v2") only bills
    that release.
    """
    if not service_tokens:
        return False
    words, numbers, release = _service_shape(service_tokens)
    base, _date, version = model_parts(model_id)
    runs = _name_runs(base)
    model_words = {r for r in runs if not r.isdigit()}
    model_numbers = [str(int(r)) for r in runs if r.isdigit()]
    if not words or not words <= model_words:
        return False
    if numbers and numbers != model_numbers:
        return False
    if release is not None and (version is None or release != str(int(version))):
        return False
    return True


def named_service_bills(service_tokens: list[str], hint: str | None, model_id: str) -> bool:
    """Whether a NAMED Cost Explorer service is the bill for this model.

    The name has to match the model id, and when the name identifies a provider
    the model has to be that provider's."""
    if not service_matches_model(service_tokens, model_id):
        return False
    if hint is None:
        return True
    # Either spelling of a two-spelling provider is that provider's model.
    return canonical_provider(usage_provider(model_id)) == canonical_provider(hint)


@dataclass
class CostAllocation:
    """Result of allocating one scope's CE charges."""
    basis: str = ALLOCATION_BASIS
    currency: str = "USD"
    scope_total: float = 0.0
    # Endpoint split of the whole scope. 'unknown' = charges with no token basis.
    by_endpoint: dict = field(default_factory=lambda: {"runtime": 0.0, "mantle": 0.0,
                                                       "unknown": 0.0})
    # Charges with no token basis, for the whole scope and by the date they were
    # billed. Independent of the selection: these dollars belong to no endpoint
    # and no provider, and a view must be able to say they exist.
    scope_unattributed: float = 0.0
    unattributed_by_date: dict = field(default_factory=dict)
    # The same dollars by the Cost Explorer service that billed them, so a view
    # can say WHICH charges have no usage behind them.
    unattributed_by_service: dict = field(default_factory=dict)
    # Unattributed dollars whose service name identifies no provider.
    unattributed_no_provider: float = 0.0
    # Provider split of the endpoint scope, ignoring any provider selection:
    # attributed dollars by the provider their model id states ("unknown" when it
    # states none), plus unattributed dollars whose service names a provider.
    by_provider: dict = field(default_factory=dict)
    # Unattributed rows INSIDE the selection: (date, service, provider) -> amount.
    selected_unattributed: dict = field(default_factory=dict)
    # What the selection actually drew on, for the "active" counts.
    selected_accounts: set = field(default_factory=set)
    selected_services: set = field(default_factory=set)
    # Everything below is for the SELECTION: the chosen endpoint and provider, or
    # the whole scope when neither is narrowed.
    selected_total: float = 0.0
    unattributed: float = 0.0
    by_model: dict = field(default_factory=dict)
    by_date: dict = field(default_factory=dict)
    by_date_model: dict = field(default_factory=dict)
    by_account: dict = field(default_factory=dict)
    by_account_model: dict = field(default_factory=dict)
    # The selection at the grain a custom-attribute view divides it.
    #   selected_cells: (date, account, endpoint, model) -> dollars allocated to
    #     that model there.
    #   selected_unattributed_cells: (date, account, service, provider) -> amount
    #     for the unattributed dollars inside the selection.
    #   usage_tokens: (date, account, endpoint, model) -> (input, output) tokens
    #     of EVERY model used in the scope, whatever the selection, so that
    #     matching usage to a model does not depend on what is selected.
    selected_cells: dict = field(default_factory=dict)
    selected_unattributed_cells: dict = field(default_factory=dict)
    usage_tokens: dict = field(default_factory=dict)
    # Cost Explorer rows in scope with a non-zero amount. "Is anything billed
    # here" is this count, not the total: charges and credits can sum to zero.
    billed_rows: int = 0
    # True when at least one charge had to be allocated rather than read
    # directly from a per-model CE service.
    derived: bool = False
    # True when at least one charge could not be attributed to any model.
    has_unattributed: bool = False

    def check_conserved(self, tol: float = 0.01) -> None:
        """Assert money conservation; raises AssertionError on a leak."""
        alloc = sum(self.by_model.values()) + self.unattributed
        assert abs(alloc - self.selected_total) <= tol, (
            f"model allocations {alloc} + unattributed != selected total "
            f"{self.selected_total}")
        ep = sum(self.by_endpoint.values())
        assert abs(ep - self.scope_total) <= tol, (
            f"endpoint split {ep} != scope total {self.scope_total}")
        dated = sum(self.unattributed_by_date.values())
        assert abs(dated - self.scope_unattributed) <= tol, (
            f"dated unattributed {dated} != scope unattributed {self.scope_unattributed}")
        in_selection = sum(self.selected_unattributed.values())
        assert abs(in_selection - self.unattributed) <= tol, (
            f"selection unattributed rows {in_selection} != {self.unattributed}")


async def allocate(f: FilterSet) -> CostAllocation:
    """Allocate the scope's CE charges once, on the per-(date, account) basis."""
    # An account filter in which no id could be read selects nothing. Dropping
    # it showed the whole fleet under a filter that looked applied.
    if any(name == "accounts" for name, _ in (f.invalid or ())):
        return CostAllocation()
    parts = ["event_date BETWEEN $1::date AND $2::date"]
    params: list = [f.start, f.end]
    if f.accounts:
        parts.append(f"accountId = ANY(${len(params)+1}::text[])")
        params.append(list(f.accounts))
    where = " AND ".join(parts)

    # 1. Every CE charge in scope — ALL services, not just "Bedrock Edition".
    ce_rows = db.rows_to_dicts(await db.fetch(
        f"""
        SELECT event_date, accountId, service,
               SUM(total_cost)::numeric AS amount,
               MIN(currency) AS currency
        FROM f_daily_cost
        WHERE {where}
        GROUP BY event_date, accountId, service
        """,
        *params,
    ))

    # 2. Priced-token weight per (date, account, endpoint, model).
    tok_rows = db.rows_to_dicts(await db.fetch(
        f"""
        SELECT event_date, accountId, endpoint, modelId,
               SUM(total_input_tokens)::BIGINT  AS in_tok,
               SUM(total_output_tokens)::BIGINT AS out_tok
        FROM f_daily
        WHERE {where}
        GROUP BY event_date, accountId, endpoint, modelId
        """,
        *params,
    ))

    # weights[(date, acct)][(endpoint, model)] = priced weight
    weights: dict[tuple, dict[tuple[str, str], float]] = defaultdict(dict)
    usage_tokens: dict[tuple, list[int]] = {}
    for r in tok_rows:
        d = r["event_date"]
        acct = r.get("accountid") or r.get("accountId")
        mid = r.get("modelid") or r.get("modelId")
        ep = r.get("endpoint") if r.get("endpoint") in ("runtime", "mantle") else "runtime"
        w = _priced_weight(int(r.get("in_tok") or 0), int(r.get("out_tok") or 0), mid)
        if w <= 0:
            continue
        key = (ep, mid)
        weights[(d, acct)][key] = weights[(d, acct)].get(key, 0.0) + w
        cell_tokens = usage_tokens.setdefault((d, acct, ep, mid), [0, 0])
        cell_tokens[0] += int(r.get("in_tok") or 0)
        cell_tokens[1] += int(r.get("out_tok") or 0)

    sel = f.endpoint if f.endpoint in ("runtime", "mantle") else "all"
    provider = f.provider or "all"
    # A provider the filter layer could not honour selects nothing; it must not
    # fall back to the whole fleet.
    provider_invalid = any(field_name == "provider" for field_name, _ in (f.invalid or ()))
    whole_scope = sel == "all" and provider == "all" and not provider_invalid
    out = CostAllocation()
    out.usage_tokens = {cell: tuple(v) for cell, v in usage_tokens.items()}

    # Models that a NAMED service bills on each (date, account). A consolidated
    # charge on the same account-day covers what is left.
    named_services: dict[tuple, list[tuple[list[str], str | None]]] = defaultdict(list)
    for ce in ce_rows:
        tokens = service_model_tokens(ce.get("service") or "")
        if tokens and float(ce["amount"] or 0) != 0:
            named_services[(ce["event_date"], ce.get("accountid") or ce.get("accountId"))].append(
                (tokens, service_provider(ce.get("service"))))

    def unattributed(d, acct, service, amount, hint):
        """Dollars with no model to put them on. They keep their billing date,
        their service name and, when the name identifies one, their provider."""
        out.by_endpoint["unknown"] += amount
        out.scope_unattributed += amount
        out.unattributed_by_date[d] = out.unattributed_by_date.get(d, 0.0) + amount
        out.unattributed_by_service[service] = out.unattributed_by_service.get(service, 0.0) + amount
        if not hint:
            out.unattributed_no_provider += amount
        elif sel == "all":
            # by_provider splits the endpoint scope. On an endpoint sub-tab these
            # dollars are outside it; counting them made the providers add up to
            # more than the endpoint's total.
            out.by_provider[hint] = out.by_provider.get(hint, 0.0) + amount
        # There is no endpoint basis, so an endpoint selection excludes them. A
        # provider selection includes the ones whose service names that provider.
        # The provider key is compared exactly, as by_provider records it. Treating
        # two spellings of a provider as one here put the same charge inside both
        # of their selections.
        in_selection = whole_scope or (
            sel == "all" and not provider_invalid and hint is not None and hint == provider)
        if not in_selection:
            return
        out.selected_total += amount
        out.unattributed += amount
        out.has_unattributed = True
        out.by_date[d] = out.by_date.get(d, 0.0) + amount
        out.by_account[acct] = out.by_account.get(acct, 0.0) + amount
        key = (d, service, hint)
        out.selected_unattributed[key] = out.selected_unattributed.get(key, 0.0) + amount
        cell = (d, acct, service, hint)
        out.selected_unattributed_cells[cell] = \
            out.selected_unattributed_cells.get(cell, 0.0) + amount
        out.selected_accounts.add(acct)
        out.selected_services.add(service)

    for ce in ce_rows:
        d: date = ce["event_date"]
        acct = ce.get("accountid") or ce.get("accountId")
        service = ce.get("service") or ""
        amount = float(ce["amount"] or 0)
        out.currency = ce.get("currency") or out.currency
        out.scope_total += amount
        if amount == 0:
            continue
        out.billed_rows += 1

        svc_tokens = service_model_tokens(service)
        cell = weights.get((d, acct), {})

        # Candidate (endpoint, model) pairs this charge may be attributed to.
        if svc_tokens:
            # A named service stays within its own family. With no usage for
            # that family there is nothing honest to put it on: sharing it over
            # the other families present made a Claude charge look like Amazon
            # spend whenever only Nova usage had been collected.
            hint = service_provider(service)
            cands = {k: w for k, w in cell.items()
                     if named_service_bills(svc_tokens, hint, k[1])}
        else:
            # Consolidated service (plain "Amazon Bedrock"): everything that is
            # not billed under its own named service on this account-day. When
            # that leaves nothing, the charge has no usage behind it. Sharing it
            # over the named models anyway billed them twice.
            named = named_services.get((d, acct), [])
            cands = {k: w for k, w in cell.items()
                     if not any(named_service_bills(t, h, k[1]) for t, h in named)}
            hint = None
            out.derived = True

        total_w = sum(cands.values())
        if total_w <= 0:
            # Billed account-day with no usage to allocate by. Previously this
            # money disappeared, then it was stamped on the last day of the
            # window. It stays visible on the date it was billed.
            unattributed(d, acct, service, amount, hint)
            continue

        # Endpoint and provider split of this charge, from the candidates' own
        # weights. Neither depends on the provider selection.
        for (ep, mid), w in cands.items():
            share = amount * (w / total_w)
            out.by_endpoint[ep] = out.by_endpoint.get(ep, 0.0) + share
            if sel == "all" or ep == sel:
                key = resolved_provider(mid) or UNKNOWN_PROVIDER
                out.by_provider[key] = out.by_provider.get(key, 0.0) + share

        # Selected portion, then split across the selected models. The share is
        # taken out of `total_w`, the weight of EVERY model eligible for this
        # charge, so a provider or endpoint selection takes its own part of the
        # charge and never the whole of it.
        if whole_scope:
            sel_w = total_w
            sel_cands = cands
        else:
            sel_cands = {} if provider_invalid else {
                k: w for k, w in cands.items()
                if (sel == "all" or k[0] == sel) and model_in_provider(k[1], provider)}
            sel_w = sum(sel_cands.values())
        if sel_w <= 0:
            continue
        sel_amount = amount * (sel_w / total_w)
        out.selected_total += sel_amount
        out.by_date[d] = out.by_date.get(d, 0.0) + sel_amount
        out.by_account[acct] = out.by_account.get(acct, 0.0) + sel_amount
        out.selected_accounts.add(acct)
        out.selected_services.add(service)
        for (_ep, mid), w in sel_cands.items():
            part = sel_amount * (w / sel_w)
            out.selected_cells[(d, acct, _ep, mid)] = \
                out.selected_cells.get((d, acct, _ep, mid), 0.0) + part
            out.by_model[mid] = out.by_model.get(mid, 0.0) + part
            out.by_date_model[(d, mid)] = out.by_date_model.get((d, mid), 0.0) + part
            out.by_account_model[(acct, mid)] = \
                out.by_account_model.get((acct, mid), 0.0) + part

    return out


# ---------------------------------------------------------------------------
# Custom-attribute view of a selection
# ---------------------------------------------------------------------------
ATTRIBUTE_BASIS = "selection_share_per_account_day_endpoint_model_priced_tokens"
_DEFAULT_PRICE = {"input": 0.50, "output": 1.50}
_NO_ACCOUNT = "__none__"


def precise_model_key(model: str | None) -> str:
    """A model id without the routing prefix or inference-profile geography:
    the same billed model, same version, however it was addressed.

        bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0
        arn:aws:bedrock:...:inference-profile/us.anthropic.claude-sonnet-4-5-20250929-v1:0
                                    -> anthropic.claude-sonnet-4-5-20250929-v1:0
    """
    name = (model or "").strip().lower()
    return _GEO_PREFIX.sub("", name.rsplit("/", 1)[-1])


_REVISION = re.compile(r"(?::[0-9a-z]+)+$")
_VERSION = re.compile(r"-v(\d+)$")
_BARE_VERSION = re.compile(r"-(\d{1,2})$")
_DATE = re.compile(r"-(\d{8}|2\d(?:0[1-9]|1[0-2]))$")        # 20241022, or 2402 for a year and month


def model_parts(model: str | None) -> tuple[str, str | None, str | None]:
    """(name, date, version) of a model however its id is written.

        us.anthropic.claude-3-5-sonnet-20241022-v2:0 -> (claude-3-5-sonnet, 20241022, 2)
        claude-3-5-sonnet-20241022                   -> (claude-3-5-sonnet, 20241022, None)
        claude-3.5-sonnet                            -> (claude-3-5-sonnet, None, None)
        amazon.titan-embed-text-v1:2:8k              -> (titan-embed-text, None, 1)
        mistral.mistral-large-2402-v1:0              -> (mistral-large, 2402, 1)
        openai.gpt-oss-120b-1:0                      -> (gpt-oss-120b, None, 1)
        arn:...:application-inference-profile/abc123 -> (abc123, None, None)

    The routing prefix, the inference-profile geography, the provider segment and
    the revision after a colon are dropped. The date and version are returned
    separately because they tell two models of one name apart."""
    tail = precise_model_key(model)
    if "." in tail:
        segment, rest = tail.split(".", 1)
        if _PROVIDER_SEGMENT.match(segment) and rest:
            tail = rest
    revised = _REVISION.search(tail) is not None
    tail = _REVISION.sub("", tail)
    if tail.endswith("-latest"):
        tail = tail[:-len("-latest")]
    version = date = None
    # "-v1" is a version anywhere. A bare "-1" is one only straight before a
    # revision and after a word ("gpt-oss-120b-1:0"). After a digit or a "-v3" it
    # is part of the model's own name: "claude-opus-4-1", "rerank-v3-5:0".
    m = _VERSION.search(tail)
    if m is None and revised:
        bare = _BARE_VERSION.search(tail)
        if bare and re.search(r"[a-z]$", tail[:bare.start()]) \
                and not re.search(r"-v\d+$", tail[:bare.start()]):
            m = bare
    if m and tail[:m.start()]:
        version, tail = m.group(1), tail[:m.start()]
    m = _DATE.search(tail)
    if m and tail[:m.start()]:
        date, tail = m.group(1), tail[:m.start()]
    return tail.replace(".", "-").replace("_", "-"), date, version


def model_key(model: str | None) -> str:
    """The model's own name, without date or version (see model_parts)."""
    return model_parts(model)[0]


def _refers_to(name: str, mid: str) -> bool:
    """Whether a reported model name can mean the billed id `mid`: the same
    model name, and nothing the reported name states (provider, date, version)
    that the id contradicts. What the name leaves out is not held against it."""
    base, date, version = model_parts(name)
    mid_base, mid_date, mid_version = model_parts(mid)
    if base != mid_base:
        return False
    if date is not None and date != mid_date:
        return False
    if version is not None and version != mid_version:
        return False
    stated = canonical_provider(usage_provider(name))
    return stated is None or canonical_provider(usage_provider(mid)) in (None, stated)


def _candidates(name: str, mids: list[str]) -> list[str]:
    """The billed model ids, among those used in one account, day and endpoint,
    that a reported model name refers to.

    The id itself, when the name is exactly one of them. Otherwise every id the
    name can mean (`_refers_to`): "claude-3-5-sonnet-20241022" is the October
    model and never the June one, and an id for version 1 is never placed on
    version 2. A name that fits several ids (a model called both directly and
    through a profile; "claude-3-5-sonnet" when two releases were used) is
    divided among them in proportion to their own usage."""
    plain = name.strip().lower()
    exact = sorted(m for m in mids if m.strip().lower() == plain)
    return exact or sorted(m for m in mids if _refers_to(name, m))


def _attribute_rows(rows) -> dict[tuple, dict[str, list[int]]]:
    """(date, account or None, endpoint) -> {model name: [in, out]} for usage
    rows that carry an attribute. Only AWS-billed endpoints can take a share of
    the AWS bill. Account None means the caller reported none."""
    out: dict[tuple, dict[str, list[int]]] = defaultdict(dict)
    for r in rows:
        endpoint = r.get("endpoint")
        if endpoint not in ("runtime", "mantle"):
            continue
        in_tok, out_tok = int(r.get("in_tok") or 0), int(r.get("out_tok") or 0)
        if in_tok <= 0 and out_tok <= 0:
            continue
        name = r.get("modelid") or r.get("modelId") or ""
        acct = r.get("accountid") or r.get("accountId")
        acct = acct if acct and acct != _NO_ACCOUNT else None
        cur = out[(r["event_date"], acct, endpoint)].setdefault(name, [0, 0])
        cur[0] += in_tok
        cur[1] += out_tok
    return out


def _price_of(provider: str | None) -> dict:
    return BEDROCK_PRICING.get(provider, _DEFAULT_PRICE)


def _weigh(tokens, price: dict) -> float:
    return (tokens[0] / 1_000_000) * price["input"] + (tokens[1] / 1_000_000) * price["output"]


@dataclass
class AttributeShare:
    """A selection's dollars divided among one custom attribute's values."""
    basis: str = ATTRIBUTE_BASIS
    currency: str = "USD"
    # What the tab shows for the same selection without the attribute.
    selection_total: float = 0.0
    # The chosen values' part of it (and of the chosen Region, when one is set).
    total: float = 0.0
    # The part every value of the attribute accounts for, in every Region.
    attributable: float = 0.0
    # The rest of the selection: dollars with no usage of that model in that
    # account and day carrying the attribute, and the share of a model's dollars
    # that belongs to usage without the attribute. Negative when it is a credit.
    not_attributable: float = 0.0
    not_attributable_by_provider: dict = field(default_factory=dict)
    by_date: dict = field(default_factory=dict)
    by_model: dict = field(default_factory=dict)
    by_date_model: dict = field(default_factory=dict)
    by_endpoint: dict = field(default_factory=lambda: {"runtime": 0.0, "mantle": 0.0,
                                                       "unknown": 0.0})
    by_provider: dict = field(default_factory=dict)
    # Accounts whose dollars the slice drew on through account-identified usage,
    # and whether any of it came through usage that reported no account.
    accounts: set = field(default_factory=set)
    anonymous_usage: bool = False
    # Usage carrying the attribute whose model name is not a model used in this
    # scope on any day of the window: name -> tokens. It explains a
    # not-attributable amount.
    unmatched_models: dict = field(default_factory=dict)

    def check_reconciles(self, tol: float = 0.01) -> None:
        assert abs(self.attributable + self.not_attributable - self.selection_total) <= tol, (
            f"attributable {self.attributable} + not attributable {self.not_attributable} "
            f"!= selection total {self.selection_total}")
        for name in ("by_date", "by_model", "by_date_model", "by_endpoint", "by_provider"):
            part = sum(getattr(self, name).values())
            assert abs(part - self.total) <= tol, f"{name} {part} != slice total {self.total}"


def _assign(usage: dict, natives: dict, identified: set):
    """Place attribute usage on the billed model ids it refers to.

    `usage` is _attribute_rows(); `natives` is (date, endpoint) -> {account:
    {model id: tokens}} for every model used in the scope. Returns
    (date, account, endpoint, model id) -> {(name, anonymous): weight}.

    Usage that names its account is placed only in that account. Usage that
    reports no account is placed across the accounts that have no
    account-identified usage of that model id that day, on any endpoint
    (`identified` holds (date, account, model id)), in proportion to their own
    usage of it.
    Weights use the price of the id they are placed on, the price the pool's own
    usage is weighed at."""
    placed: dict[tuple, dict] = defaultdict(dict)
    for (d, acct, endpoint), names in sorted(usage.items(), key=lambda kv: (
            kv[0][0], kv[0][1] or "", kv[0][2])):
        by_account = natives.get((d, endpoint), {})
        for name in sorted(names):
            tokens = names[name]
            targets: list[tuple[str, str, tuple]] = []        # (account, model id, own tokens)
            if acct is not None:
                mids = by_account.get(acct, {})
                targets = [(acct, m, mids[m]) for m in _candidates(name, list(mids))]
            else:
                for other in sorted(by_account):
                    mids = by_account[other]
                    for m in _candidates(name, list(mids)):
                        if (d, other, m) not in identified:
                            targets.append((other, m, mids[m]))
            if not targets:
                continue
            # Input tokens follow the ids' own input usage and output tokens their
            # own output usage, so usage that accounts for every token of a model
            # accounts for each of its ids exactly, whatever their mix.
            own_in = sum(t[2][0] for t in targets)
            own_out = sum(t[2][1] for t in targets)
            own_all = own_in + own_out
            if own_all <= 0:
                continue
            for account, mid, (tok_in, tok_out) in targets:
                fallback = (tok_in + tok_out) / own_all
                part = (tokens[0] * (tok_in / own_in if own_in else fallback),
                        tokens[1] * (tok_out / own_out if own_out else fallback))
                weight = _weigh(part, _price_of(canonical_provider(usage_provider(mid))))
                if weight <= 0:
                    continue
                cell = placed[(d, account, endpoint, mid)]
                key = (name, acct is None)
                cell[key] = cell.get(key, 0.0) + weight
    return placed


def share_by_attribute(alloc: CostAllocation, all_rows, slice_rows) -> AttributeShare:
    """Divide an allocated selection among a custom attribute's values.

    `all_rows` is the usage that carries the attribute KEY, `slice_rows` the part
    of it with the chosen VALUES (and Region). Both are rows of event_date,
    accountId, endpoint, modelId, in_tok, out_tok for the window and accounts of
    `alloc`.

    Each pool of dollars is one model id in one account, day and endpoint,
    exactly as the allocation made it. It is divided over

        max(the id's own usage there, the usage carrying the attribute placed on it)

    so a value is shown the part of the model's spend its tokens account for. A
    caller that tags 1% of the traffic gets 1% of the dollars, not all of them,
    and the rest is not attributable. Which id a reported name refers to is
    decided by `_candidates` from the models USED in the scope, not from the
    selection, so narrowing the selection never moves usage between models.
    Only dollars the allocation put on a model are divided: what the native tab
    shows as unattributed is not attributable here either.
    """
    all_u, slice_u = _attribute_rows(all_rows), _attribute_rows(slice_rows)
    share = AttributeShare(currency=alloc.currency, selection_total=alloc.selected_total)

    natives: dict[tuple, dict] = defaultdict(lambda: defaultdict(dict))
    for (d, acct, endpoint, mid), tokens in alloc.usage_tokens.items():
        natives[(d, endpoint)][acct][mid] = tokens
    # (date, account, model id) with account-identified usage carrying the key.
    # By id, not by model name: an account that names itself on one release of a
    # model says nothing about usage of another release that names no account.
    identified: set = set()
    for (d, acct, endpoint), names in all_u.items():
        if acct is None:
            continue
        mids = list(natives.get((d, endpoint), {}).get(acct, {}))
        for name in names:
            for mid in _candidates(name, mids):
                identified.add((d, acct, mid))

    placed_all = _assign(all_u, natives, identified)
    placed_slice = _assign(slice_u, natives, identified)

    def lost(amount, label):
        share.not_attributable += amount
        share.not_attributable_by_provider[label] = \
            share.not_attributable_by_provider.get(label, 0.0) + amount

    # Dollars allocated to a model id.
    for cell in sorted(alloc.selected_cells, key=lambda c: (c[0], c[1] or "", c[2], c[3])):
        d, acct, endpoint, mid = cell
        amount = alloc.selected_cells[cell]
        label = resolved_provider(mid) or UNKNOWN_PROVIDER
        every = sum(placed_all.get(cell, {}).values())
        if every <= 0:
            lost(amount, label)
            continue
        own = _weigh(alloc.usage_tokens.get(cell, (0, 0)),
                     _price_of(canonical_provider(usage_provider(mid))))
        denom = max(own, every)
        accounted = amount * (every / denom)
        share.attributable += accounted
        if amount - accounted != 0:
            lost(amount - accounted, label)
        chosen = placed_slice.get(cell, {})
        total_chosen = sum(chosen.values())
        if total_chosen <= 0:
            continue
        part = amount * (min(total_chosen, every) / denom)
        share.total += part
        share.by_date[d] = share.by_date.get(d, 0.0) + part
        share.by_endpoint[endpoint] = share.by_endpoint.get(endpoint, 0.0) + part
        share.by_provider[label] = share.by_provider.get(label, 0.0) + part
        for (name, anonymous), w in chosen.items():
            piece = part * (w / total_chosen)
            share.by_model[name] = share.by_model.get(name, 0.0) + piece
            share.by_date_model[(d, name)] = share.by_date_model.get((d, name), 0.0) + piece
            if anonymous:
                share.anonymous_usage = True
            else:
                share.accounts.add(acct)

    # Billed dollars the native tab could not attribute to a model stay
    # unattributed here too. Usage carrying the attribute says who called a
    # model; it does not say how much of an unexplained charge that usage is.
    for (d, acct, service, hint), amount in alloc.selected_unattributed_cells.items():
        lost(amount, hint or UNKNOWN_PROVIDER)

    # Names that are not a model used in this scope on any day, in any account or
    # on either endpoint. A model that was used, and whose tagged usage happens to
    # fall on a day or in an account with no usage of it, is not "no model".
    used = sorted({mid for by_account in natives.values() for mids in by_account.values() for mid in mids})
    known: dict[str, bool] = {}
    for names in all_u.values():
        for name, (i, o) in names.items():
            if name not in known:
                known[name] = bool(_candidates(name, used))
            if not known[name]:
                share.unmatched_models[name] = share.unmatched_models.get(name, 0) + i + o
    return share
