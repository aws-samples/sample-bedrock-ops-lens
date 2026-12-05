# Understand the dashboard and its data

[Home](../README.md) · [Screenshots](screenshots.md) · [Workloads setup](workloads.md)

## Dashboard tabs

| Tab | Answer |
|---|---|
| Overview | Total requests, accounts, tokens, error rate, spend in the window |
| Quotas | Applied versus default quotas, peak usage, severity-coded utilisation |
| Cost Insights | Real Cost Explorer dollars, daily trend, by-account and by-model breakdowns. An endpoint tab or the provider filter shows that selection's allocated share |
| Health and Errors | Errors by model, by account, daily and hourly trends |
| Latency | p50, p90, p99 by model |
| Capacity and Adoption | CRIS adoption, throttle rates, prompt caching opportunities, Claude 4 burndown risk |
| Model Insights | Per-model deep dive: requests, tokens, cache hit rate, errors, accounts |
| Model Lifecycle | Live ListFoundationModels joined with usage, timeline of legacy and EOL bands |
| Workloads | Per-workload / per-user usage, throttle, and latency - **requires a GenAI proxy or client telemetry** (see the [setup guide](workloads.md)). Includes direct **anthropic-api / openai-api** traffic and a "Usage by provider" rollup across all paths. Also per-IAM-principal callers (from invocation logs) and per-project Mantle chargeback |
| By User | Per-caller attribution from invocation-log identity: by app/group (role), user (session), or full principal |
| Agents & MCP | AgentCore runtimes and MCP gateway tools: invocations, sessions, errors, latency, real billed cost |
| Compliance | Guardrails interventions by policy type, guardrail, and daily trend |
| Governance | Declarative registry (`db/registry.yaml`) reconciled against observed usage: compliant, drift, undeclared (shadow AI) |
| Ops Review | An AI agent reviews the fleet's findings and writes an executive brief covering the top 3 issues |
| Settings | Auth identity, ingestion freshness, region and account scope, pinned tag keys |

Two notes on the By User tab. The "user" axis is the `sts:AssumeRole` session name, which the caller chooses - it is audit-grade only if you enforce it (IAM condition on `sts:RoleSessionName`, or IAM Identity Center federation, which pins it to the login); the "group" axis (the role itself) cannot be faked. And since it shows person-level usage to every signed-in user, check your organization's privacy requirements before enabling broad access.

Views populate from the sources you configure and can access. Caller and
request-tag attribution require invocation logs; proxy/client views require the
[Workloads setup](workloads.md). Governance also uses `db/registry.yaml`, and
Ops Review requires access to the selected Bedrock model.

## How quota consumption is measured

Output tokens do not always burn one quota token each. On some models one output
token consumes 10 or 15, so a dashboard that counts raw tokens can report a
workload at 8% of its limit when it is actually at 160%. Bedrock Ops Lens picks
its number per hour, in this order:

1. **AWS's own `EstimatedTPMQuotaUsage`**, when CloudWatch published a datapoint
   for that hour. AWS computes it with the current policy — cache-write tokens
   and the output multiplier already included — so nothing is applied on top.
   Reported as `aws_estimate`.
2. **Reconstruction**, when there is no datapoint:
   `uncached input + cache-write + output × burndown rate`. Cache *reads* never
   count. Reported as `reconstructed`.
3. **Nothing.** If neither is available the hour is excluded and the coverage gap
   is stated rather than folded into a total that looks complete.

Every response carries the source it used, and a series that mixes both says
`mixed` — one AWS-measured hour does not let a mostly-reconstructed chart claim
to be measured. Per-workload attribution from proxy telemetry always
reconstructs, because a model-level CloudWatch aggregate has no workload
dimension.

Hourly data means these are hourly-average per-minute rates, not measured
minute peaks. The API says so in `rate_basis`; the UI repeats it.

**Minute by minute, on demand.** Below the hourly charts, **Pull live data**
reads the selected account · model · Region from CloudWatch at one-minute
resolution for the last 1, 3, 6, 12 or 24 hours and plots quota TPM and RPM
against the same applied limits. It uses the same per-minute rules as the stored
busiest-minute peak: the native estimate where published, otherwise the
reconstruction, with direct calls and the application inference profiles that
resolve to the model summed minute by minute. A value marked `≥` is a lower
bound because some minutes reported only part of their metrics. Nothing is
stored. The pull runs under the ingester's role and reaches only accounts the
ingester is configured to monitor; it covers the bedrock-runtime endpoint.

**Editing the rates.** The multipliers are data, not code: **Settings → Quota
burndown rates**. An admin can add a SKU or change a rate and the backend and the
scheduled findings job pick it up within 60 seconds — no rebuild, no redeploy.
Entries carry an *effective from* date (so a change today does not silently
re-rate last month's charts) and a separate *doc verified* date. Models with
traffic but no verified entry are listed on that screen, which is how a newly
launched SKU gets noticed. Anything falling back to the bundled table is labelled
unverified rather than presented as confirmed AWS policy.

Rates are seeded from the
[AWS token-burndown documentation](https://docs.aws.amazon.com/bedrock/latest/userguide/quotas-token-burndown.html)
on first boot; "Restore AWS defaults" puts them back.

Note AWS's own caveat: `EstimatedTPMQuotaUsage` is an approximation and does not
reflect the reservation-based accounting that actually drives throttling
decisions. Use it alongside observed throttles, not instead of them.

## Prompt caching in Ops Review

Ops Review's prompt-caching section is built from a reviewed catalog of exact
model IDs (`backend/app/ops_review/prompt_caching_catalog.json`, taken from the
[AWS prompt-caching guide](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html)
and model cards) and this window's CloudWatch cache-read and cache-write token
counts. The AI agent does not write it; anything the agent says about caching is
removed before the section is inserted, so the UI, the downloaded report and the
MCP `ops_review` tool show the same rows.

- **Support** is stated only for listed models. A model that is not listed, or
  whose documentation does not describe prompt caching (for example
  `openai.gpt-oss-120b-1:0`), gets no enablement advice. Support is never
  inferred from the provider name.
- **Use** is measured, not assumed. Cache reads above zero mean caching is in
  use. Zero reads do not prove caching is off. bedrock-mantle publishes no cache
  metrics, so its usage is unknown. The cached share is shown only where the
  input-token count excludes cached tokens.
- **Advice** is at most "evaluate": check for a stable prefix above the model's
  checkpoint minimum before adding checkpoints. Savings are not guaranteed, and
  input-heavy request shape alone never triggers a caching recommendation.

When AWS documentation changes, update the catalog and its `catalog_version`;
report caches key on that version and on the policy version in
`backend/app/ops_review/caching.py`.

## Which attribution source when?

Bedrock Ops Lens has several ways to answer "who / what is driving usage" -
deliberately, because they differ in coverage and trust. Quick guide:

| You want to know… | Look at | Data source | Trust level | Needs |
|---|---|---|---|---|
| Which **team/person** called Bedrock (audit-friendly) | **By User** tab | Invocation-log `identity.arn` | AWS-witnessed | Invocation logging on |
| Usage by **workload / env / cost-center** (no proxy) | **Custom Attributes** tab (tags source) | Invocation-log `requestMetadata` | AWS-witnessed | Logging on + callers tag requests |
| Usage by any attribute **incl. throttle / latency / quota** | **Custom Attributes** tab (proxy source) | Proxy / client events | Client-reported | Gateway (e.g. LiteLLM callback) or OTEL emitter |
| Per-person **throttle, TTFT, retries, est. cost** | **Custom Attributes** tab, pivot by `user` | Proxy / client events | Client-reported | Emitter sends `user` dim |
| **Mantle** or **direct Anthropic/OpenAI API** traffic | **Custom Attributes** tab (+ By-Provider panel) | Client events only | Client-reported | Emitter (AWS-side sources can't see this) |
| Real **dollars** by account/service | **Cost Insights** tab | Cost Explorer | AWS-billed | Billing permissions and the appropriate account scope |

### How Cost Insights splits spend

Cost Explorer bills Bedrock per account, service and day. It has no model
provider or endpoint dimension, so anything narrower than the total is an
allocation: each day's charge is shared across the models that account used
that day, weighted by token cost. The headline, the daily chart and the tables
all read that one calculation, so they agree for the same selection.

- **All** with no provider filter shows the Cost Explorer dollars Lens ingested.
  Lens stores each account, service and day whose Cost Explorer amount is above
  zero. A day that a credit or refund brings to zero or below for a service is
  not stored, so a period with such days reads higher than the invoice.
- **An endpoint tab or a provider filter** shows that selection's share, and the
  headline notes the Cost Explorer total it was taken from. A selection with
  nothing in it says so; it is not a billing problem.
- **A charge that names a model**, such as a "(Amazon Bedrock Edition)"
  service, is allocated only to models whose own name has the words and the
  version numbers the service states, and only to the provider the name
  identifies. "Claude Opus 4" bills Claude Opus 4 and not Claude 3 Opus, whose
  release date happens to contain a 4; a Cohere Embed charge is never placed on
  an Amazon Titan Embed model because the names share words. A consolidated "Amazon Bedrock"
  charge is shared over the models that no named service billed that account
  and day. When every model in use is billed by a named service, the
  consolidated charge has no usage behind it and is unattributed.
- **Unattributed** is billed spend with no matching model usage on the same
  account and day: usage that was not collected, usage in a Region that is not
  monitored, or a charge that is not per-token model usage. It stays on the day
  it was billed and the banner lists the services it came from. When the
  service name identifies a provider, the amount still counts for that
  provider; it is never moved to another family's models.
- **Unknown provider** is usage whose model ID names no provider, for example an
  application inference profile that has not been resolved. It is in the total
  and in no provider's share.

Providers, the unknown-provider amount and the unattributed dollars no provider
can be named for add up to the Cost Explorer total.

**With a custom-attribute filter active**, the headline and the daily chart show
the same selection (window, accounts, endpoint and provider) divided among the
attribute's values, at the grain the spend was allocated. Each model's spend
for an account, day and endpoint goes to the usage of that model in that account
that carries the attribute, in proportion to the tokens that usage accounts for.
Nothing moves to another account, model or provider. What follows from that:

- A value is shown the spend its own tokens account for. If one application tags
  1% of a model's traffic, it is shown 1% of that model's spend, and the rest is
  reported as not assigned to any value.
- The values of an attribute plus the not-assigned amount add up to the figure
  shown without the attribute. The not-assigned amount is spend on models,
  accounts or days with no usage carrying the attribute, the share that belongs
  to usage without it, and spend the tab already shows as unattributed because
  no collected model usage matched it.
- Usage is matched to the billed model ID by name. The routing prefix and the
  inference profile geography are ignored, so
  `bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0` is the model ID itself.
  A name without a date or version, such as `claude-sonnet-4.5` or
  `claude-3-5-sonnet`, means every billed release of that model in use that day
  and is divided among them in proportion to their own usage. A name that states
  a date or version is matched only to that release. A gateway alias that is not
  a model name, such as `smart-model`, matches nothing; the tab lists such names.
  Emit the Bedrock model ID to have that usage costed exactly.
- Usage that reports its AWS account is matched only inside that account. Usage
  that reports no account is matched across the accounts in view that have no
  account-identified usage of that model, and is left out when the view is scoped
  to specific accounts.
- Request tags from invocation logs describe bedrock-runtime calls, so they can
  claim runtime spend only. Calls made directly to a provider take no share of
  the AWS bill.
- With a Region selected, the tab also reports what the selected values account
  for in other Regions.

The account, model and concentration tables are not filtered by attribute, and
the tab says so.

AWS-side metrics, logs, and bills provide evidence about the activity each
source observes. Request metadata and role-session names are caller-supplied;
interpret those labels according to your identity and tagging controls.
Client-reported telemetry covers only instrumented requests, including optional
direct-provider traffic, and is labelled separately in the UI.

Coverage varies by endpoint and source. See the
[Runtime/Mantle comparison](mantle-vs-runtime-telemetry.md) and
[Workloads setup](workloads.md) before comparing or combining views.

For implementation details of the quota drill-down, see the
[developer reference](quota-drilldown-implementation.md).
