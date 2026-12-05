// Cost tab — dedicated view for Bedrock spend.
//
// Spend is sourced from AWS Cost Explorer (ce:GetCostAndUsage), refreshed
// daily, and lags 24-48h. When CE returns a consolidated "Amazon Bedrock"
// line item (most non-EDP customers), per-model spend is derived by
// allocating the daily total proportionally to each model's token volume
// from CloudWatch — this is disclosed wherever the derived numbers appear.
//
// Sections:
//   1. KPI ribbon: Total spend · WoW Δ · Active services · Active accounts
//   2. Daily spend stacked-area (top 7 models + Other)
//   3. Spend by account table (with WoW Δ column, severity-coded)
//   4. Spend by model table ($/1M tokens, $/request)
//   5. Cost concentration: top-N (account, model) by spend with WoW

import { useMemo, useState } from 'react';
import {
  Container, Header, SpaceBetween, Box, Grid, BarChart, Alert, StatusIndicator, Link,
} from '@cloudscape-design/components';
import { useApi, fmt, fmtPct, accountName, useAccountNames, isAttributionActive } from '../api.js';
import { ChartLoading, KpiCard, SectionHeader, CHART_I18N } from '../components/Common.jsx';
import PaginatedTable from '../components/PaginatedTable.jsx';
import EndpointSubTabs from '../components/EndpointSubTabs.jsx';
import { utcDayFromString, fmtDayUTC } from '../dates';

// Currency formatter:
//   - For axis ticks where space is tight: pass `compact: true` for $1.2K.
//   - Default (table cells, KPI): full localized $1,016.67 — never K-abbreviate
//     currency on KPI tiles because it makes neighboring values that differ
//     by hundreds of dollars look identical (`$1.0K` in two windows that
//     are actually $784 vs $1016).
function fmtCurrency(amount, currency = 'USD', { compact = false } = {}) {
  if (amount == null) return '—';
  const v = Number(amount);
  if (Number.isNaN(v)) return '—';
  const sym = currency === 'USD' ? '$' : currency + ' ';
  if (compact && Math.abs(v) >= 10000) return `${sym}${(v / 1000).toFixed(1)}K`;
  return `${sym}${v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

// Label the API uses for billed spend that no collected model usage matched.
const UNATTRIBUTED = '__unattributed__';

function modelShort(id) {
  return (id || '').replace(/^us\./, '').replace(/^eu\./, '').replace(/^global\./, '')
    .replace(/^anthropic\./, '').replace(/^amazon\./, '').replace(/^meta\./, '')
    .replace(/^cohere\./, '').replace(/^mistral\./, '').replace(/^deepseek\./, '')
    .split(':')[0];
}

function deltaCell(cur, prev) {
  if (!prev) return <Box variant="span" color="text-body-secondary">new</Box>;
  const pct = (cur - prev) / prev * 100;
  const t = pct > 20 ? 'error' : pct > 0 ? 'warning' : pct < -20 ? 'success' : 'info';
  const sign = pct >= 0 ? '+' : '';
  return <StatusIndicator type={t}>{`${sign}${pct.toFixed(1)}%`}</StatusIndicator>;
}

export default function CostTab({ filters, onInfo }) {
  useAccountNames();   // resolve account names for the Account name cells
  // Cost Explorer bills Bedrock per account/service/region — it has NO
  // runtime-vs-mantle dimension. The 'all' view shows the CE dollars Lens ingested;
  // the runtime/mantle sub-tabs show that endpoint's ALLOCATED share (the real
  // CE total apportioned per model/account/day by token-cost weight). Labeled
  // as an allocation so it's never mistaken for a billed per-endpoint figure.
  const distinct = useApi('/distinct-filters', {}, []).data || {};
  const mantleAvailable = !!distinct.mantle_available?.volumetric;
  const [endpoint, setEndpoint] = useState(filters.endpoint || 'all');
  const filtersWithEp = useMemo(() => ({ ...filters, endpoint }), [filters, endpoint]);
  return (
    <EndpointSubTabs
      selected={endpoint}
      onChange={setEndpoint}
      allowAll
      runtimeCoverage="metric"
      mantleCoverage="metric"
      mantleAvailable={mantleAvailable}
    >
      {() => <CostBody filters={filtersWithEp} endpoint={endpoint} onInfo={onInfo} />}
    </EndpointSubTabs>
  );
}

function CostBody({ filters, endpoint, onInfo }) {
  const summary  = useApi('/cost-summary',           filters, [JSON.stringify(filters)]);
  const daily    = useApi('/cost-daily',             filters, [JSON.stringify(filters)]);
  const byAcct   = useApi('/cost-by-account',        filters, [JSON.stringify(filters)]);
  const byModel  = useApi('/cost-by-model-detailed', filters, [JSON.stringify(filters)]);
  const concen   = useApi('/cost-concentration',     filters, [JSON.stringify(filters)]);
  const byModelChart = useApi('/cost-by-model',      filters, [JSON.stringify(filters)]);

  const s = summary.data || {};
  const currency = s.currency || 'USD';
  const wowPct = s.previous_total_cost
    ? ((s.total_cost - s.previous_total_cost) / s.previous_total_cost * 100)
    : null;

  // Daily spend chart — stacked by model. Re-uses cost-by-model output
  // because that's already daily × model-shaped; the simpler /cost-daily
  // is only used for the KPI line.
  const spendStackedSeries = useMemo(() => {
    if (!byModelChart.data || byModelChart.data.length === 0) return [];
    const totals = new Map();
    for (const r of byModelChart.data) {
      totals.set(r.model_label, (totals.get(r.model_label) || 0) + Number(r.total_cost || 0));
    }
    const top = [...totals.entries()].sort((a, b) => b[1] - a[1]).slice(0, 7).map(([k]) => k);
    const topSet = new Set(top);
    // Fold non-top models into 'Other', summing per (category, date) so a day
    // never has two segments for the same category.
    const byCatDate = new Map();   // cat -> Map(dateStr -> cost)
    for (const r of byModelChart.data) {
      const cat = topSet.has(r.model_label) ? r.model_label : 'Other';
      if (!byCatDate.has(cat)) byCatDate.set(cat, new Map());
      const m = byCatDate.get(cat);
      m.set(r.event_date, (m.get(r.event_date) || 0) + Number(r.total_cost || 0));
    }
    return [...byCatDate.entries()].map(([cat, m]) => ({
      title: cat === UNATTRIBUTED ? 'Unattributed (no matching usage)' : modelShort(cat),
      type: 'bar',
      // Sort points chronologically — the API returns rows grouped by model,
      // so without this the categorical x-axis renders days out of order
      // (Jun 3, Jun 22, Jun 7, … Jul 3, Jun 5). Sort by real date ascending.
      data: [...m.entries()]
        .sort((a, b) => new Date(a[0]) - new Date(b[0]))
        .map(([d, cost]) => ({ x: utcDayFromString(d), y: cost })),
    }));
  }, [byModelChart.data]);

  // Explicit sorted x-domain so the categorical axis is chronological across
  // ALL series (per-series sort alone can still interleave when series
  // introduce different dates first). Union of every date, ascending.
  const spendXDomain = useMemo(() => {
    const ds = new Set();
    for (const r of (byModelChart.data || [])) ds.add(r.event_date);
    return [...ds].sort((a, b) => utcDayFromString(a) - utcDayFromString(b)).map(d => utcDayFromString(d));
  }, [byModelChart.data]);

  const isCostDerived = useMemo(
    () => (byModelChart.data || []).some(r => r.derived),
    [byModelChart.data],
  );

  // A selection narrows the view below the Cost Explorer total: an endpoint
  // sub-tab, the top-bar provider filter, or both. Cost Explorer has neither
  // dimension, so every figure on a selection is that selection's ALLOCATED
  // share (the API applies it to the headline, chart and tables alike).
  const onEndpoint = endpoint === 'runtime' || endpoint === 'mantle';
  const provider = filters.provider && filters.provider !== 'all' ? filters.provider : null;
  const isSelection = onEndpoint || !!provider;
  // Billed spend with no usage on the same account and day. It belongs to no
  // model, endpoint or provider, so say so instead of drawing an unexplained bar.
  const unattributed = Number(s.scope_unattributed_cost || 0);
  const scopeTotal = Number(s.scope_total_all_endpoints || 0);
  // "No usage at all" only when NOTHING was attributed. A fixed 99.5% threshold
  // said so even when some dollars did have a model allocation.
  const allUnattributed = scopeTotal > 0 && (scopeTotal - unattributed) < 0.005;
  const unattributedServices = Array.isArray(s.unattributed_by_service) ? s.unattributed_by_service : [];
  // Usage whose model id states no provider (an unresolved application inference
  // profile). It is in the total and under no provider selection.
  const unknownProvider = Number(s.unknown_provider_cost || 0);
  // An attribute filter is applied to the headline and the daily chart only.
  // Both show this selection's dollars divided among the attribute's values:
  // each model's spend for an account and day goes to the usage of that model
  // there that carries the attribute, in proportion to the tokens it accounts
  // for. The rest belongs to no value. The API reports it (negative when it is a
  // credit) and the tab says so instead of showing an unexplained gap.
  const attributeFilter = isAttributionActive()
    && Array.isArray(filters.tag_filter) && filters.tag_filter.length > 0;
  const notAttributable = attributeFilter ? Number(s.not_attributable_cost || 0) : 0;
  const otherRegions = attributeFilter ? Number(s.other_regions_cost || 0) : 0;
  const selectionTotal = Number(s.selection_total_cost || 0);
  const unmatchedModels = attributeFilter && Array.isArray(s.unmatched_usage_models)
    ? s.unmatched_usage_models : [];
  // A selection with nothing in it is not a billing problem.
  const emptySelection = isSelection && s.scope_has_billing && Number(s.total_cost || 0) === 0;

  return (
    <SpaceBetween size="l">
      {/* Provenance banner on a selection: these dollars are the real CE total
          apportioned by token-cost weight, not a billed per-endpoint or
          per-provider figure (AWS bills Bedrock with neither dimension). */}
      {isSelection && (
        <Alert type="info">
          Showing the allocated share of spend for{' '}
          {provider && <strong>{provider}</strong>}
          {provider && onEndpoint && ' on '}
          {onEndpoint && <strong>bedrock-{endpoint}</strong>} —
          the Cost Explorer spend Lens has ingested, apportioned per model/account/day
          by token-cost weight. AWS bills Bedrock without an endpoint or provider
          dimension, so this is an allocation, not a billed amount.
          {' '}Select <strong>All</strong>{provider ? ' and clear the provider filter' : ''} for
          the ingested Cost Explorer total.
        </Alert>
      )}
      {unattributed > 0.005 && (
        <Alert type="warning"
               header={allUnattributed
                 ? 'No collected model usage matched these charges, so spend cannot be split by model'
                 : 'Some spend is not attributed to a model'}>
          {fmtCurrency(unattributed, currency)} of billed spend has no matching model usage
          on the same account and day, so it is not attributed to any model.{' '}
          {allUnattributed
            ? 'No collected model usage matched these charges. '
            : 'Matching usage is missing for part of this period. '}
          A charge is matched to usage of the model its service names, on the same
          account and day; usage of other models does not count. Check that the
          monitored Regions include the Regions where you call Bedrock and that the
          latest ingestion run completed. This is also expected for days older than
          the usage history that has been ingested, and for charges that are not
          per-token model usage.
          {unattributedServices.length > 0 && (
            <ul>
              {unattributedServices.map(u => (
                <li key={u.service}>{u.service}: {fmtCurrency(u.total_cost, currency)}</li>
              ))}
            </ul>
          )}
        </Alert>
      )}
      {unknownProvider > 0.005 && (
        <Alert type="info" header="Some usage has no identifiable provider">
          {fmtCurrency(unknownProvider, currency)} is allocated to usage whose model ID does
          not name a provider, for example an application inference profile that has not
          been resolved to its model.{' '}
          {provider
            ? `It is part of the ${fmtCurrency(scopeTotal, currency)} Cost Explorer total for this window and is not in the ${provider} figure shown here.`
            : "It is included in the total shown here and in no provider's share."}
        </Alert>
      )}
      {attributeFilter && (
        <Alert type="info" header="The attribute filter applies to the headline and daily chart">
          Cost Explorer has no attribute dimension. Each model's spend for an account and
          day is divided among the usage of that model that carries the attribute, in
          proportion to the tokens that usage accounts for. The account, model and
          concentration tables below
          are not filtered by attribute.
          {notAttributable > 0.005 && (
            <>
              {' '}{fmtCurrency(notAttributable, currency)} of the{' '}
              {fmtCurrency(selectionTotal, currency)} for this selection is not assigned to
              any value: it is spend on models, accounts or days with no usage carrying the
              attribute, the share of a model's spend that belongs to usage without it, or
              spend with no model usage collected.
            </>
          )}
          {notAttributable < -0.005 && (
            <>
              {' '}A credit of {fmtCurrency(-notAttributable, currency)} in this selection
              falls on days with no usage carrying the attribute, so it is not deducted from
              any value. The values can therefore add up to more than the{' '}
              {fmtCurrency(selectionTotal, currency)} shown without the attribute.
            </>
          )}
          {Math.abs(otherRegions) > 0.005 && (
            <>
              {' '}The selected values account for a further{' '}
              {fmtCurrency(otherRegions, currency)} outside the selected Region.
            </>
          )}
          {unmatchedModels.length > 0 && (
            <>
              {' '}Usage carrying the attribute was reported under model names that match
              no model used here, so it takes no share: {unmatchedModels.join(', ')}.
            </>
          )}
        </Alert>
      )}
      {/* 1. KPI ribbon */}
      <Grid gridDefinition={[{ colspan: 3 }, { colspan: 3 }, { colspan: 3 }, { colspan: 3 }]}>
        {(() => {
          // CE gives the billed TOTAL Lens ingested but no runtime-vs-mantle
          // dimension. The endpoint sub-tabs above already pick the endpoint,
          // so the tile carries no toggle of its own: on an endpoint sub-tab
          // the headline is that endpoint's ALLOCATED slice (total split by
          // token-cost weight) and the caption carries the ingested CE total for
          // the same window and accounts (`scope_total_all_endpoints`; the
          // scoped response's `total_cost` is already the slice). On 'all' it
          // is the total plus the runtime·mantle split line.
          const be = s.by_endpoint;
          // `total_cost` is already the selection's allocated share (endpoint,
          // provider or both), so the headline is the same number the chart
          // and the tables add up to.
          const amount = Number(s.total_cost || 0);
          const combined = s.scope_total_all_endpoints;
          return (
            <KpiCard title={`Total spend (${s.window?.days || '—'}d)`}
                     value={s.total_cost != null ? fmtCurrency(amount, currency) : '—'}
                     // Endpoint split line only on the whole-scope view, and
                     // only when there's actual mantle spend to break out.
                     split={!isSelection && be && Number(be.mantle) > 0
                       ? { runtime: fmtCurrency(Number(be.runtime || 0), currency),
                           mantle: fmtCurrency(Number(be.mantle || 0), currency) }
                       : undefined}
                     note={!isSelection ? undefined
                       : combined != null
                         ? `token-cost share of ${fmtCurrency(Number(combined), currency)} (Cost Explorer total)`
                         : 'token-cost share'} />
          );
        })()}
        <KpiCard title="WoW change"
                 value={wowPct == null ? '—' : `${wowPct >= 0 ? '+' : ''}${wowPct.toFixed(1)}%`} />
        <KpiCard title="Active services"  value={fmt(s.unique_services)} />
        <KpiCard title="Active accounts"  value={fmt(s.unique_accounts)} />
      </Grid>

      {/* 2. Daily spend stacked */}
      <Container header={
        <SectionHeader
          title="Daily spend"
          sectionId="spend-by-model"
          onInfo={onInfo}
          description={isCostDerived
            ? 'Per-model spend allocated proportionally from a consolidated Cost Explorer line item.'
            : 'Per-model spend sourced directly from Cost Explorer service-level lines.'}
        />
      }>
        {byModelChart.loading ? <ChartLoading height={300} /> :
          spendStackedSeries.length === 0 && attributeFilter && s.scope_has_billing ? (
            <Alert type="info" header="No spend is attributed to this attribute selection">
              {fmtCurrency(selectionTotal, currency)} was billed for this selection, and none
              of it is for a model, account and day with usage carrying the selected
              attribute. Clear the attribute filter to see the spend by model.
            </Alert>
          ) :
          spendStackedSeries.length === 0 && emptySelection ? (
            <Alert type="info" header="No spend matches this selection">
              Nothing billed in this window is attributed to
              {provider ? ` ${provider}` : ''}{provider && onEndpoint ? ' on' : ''}
              {onEndpoint ? ` bedrock-${endpoint}` : ''}. The Cost Explorer total for the
              window is {fmtCurrency(scopeTotal, currency)}.
            </Alert>
          ) :
          spendStackedSeries.length === 0 ? (
            <Alert type="info" header="No Cost Explorer data in this window">
              <p>
                Cost data lags 24-48h. If you just deployed, the first refresh
                runs after the next ingestion cycle. Verify the runtime
                principal has <code>ce:GetCostAndUsage</code> on its IAM
                policy, then run <code>python -m ingestion.cost --days 30</code>.
              </p>
              <Link external href="https://docs.aws.amazon.com/cost-management/latest/userguide/ce-what-is.html">
                AWS Cost Explorer docs
              </Link>
            </Alert>
          ) :
          <BarChart
            series={spendStackedSeries}
            xScaleType="categorical"
            xDomain={spendXDomain}
            stackedBars
            hideFilter
            ariaLabel="Daily spend"
            i18nStrings={{
              ...CHART_I18N,
              xTickFormatter: d => fmtDayUTC(d),
              yTickFormatter: v => fmtCurrency(v, currency, { compact: true }),
            }}
            height={300}
            xTitle="Day" yTitle={currency}
          />
        }
      </Container>

      {/* 3. Spend by account */}
      <Container header={<SectionHeader title="Spend by account" sectionId="spend-by-model" onInfo={onInfo} />}>
        {byAcct.loading ? <ChartLoading height={200} /> :
          <PaginatedTable
            items={byAcct.data || []}
            columnDefinitions={[
              { id: 'a', header: 'Account ID', cell: r => r.accountId, exportValue: r => r.accountId },
              { id: 'an', header: 'Account name', cell: r => accountName(r.accountId) || '—', exportValue: r => accountName(r.accountId) },
              { id: 'cost', header: 'Spend',    cell: r => fmtCurrency(r.total_cost, r.currency) },
              { id: 'prev', header: 'Previous window', cell: r => fmtCurrency(r.previous_cost, r.currency) },
              { id: 'wow',  header: 'WoW change',  cell: r => deltaCell(r.total_cost, r.previous_cost) },
            ]}
            empty="No spend in this window"
          />
        }
      </Container>

      {/* 4. Spend by model — with $/1M tokens + $/request derived columns */}
      <Container header={
        <SectionHeader
          title="Spend by model"
          sectionId="spend-by-model"
          onInfo={onInfo}
          description={isCostDerived
            ? 'Spend is allocated per account and day by token-cost weight, the same basis as the headline and the daily chart.'
            : undefined}
        />
      }>
        {byModel.loading ? <ChartLoading height={200} /> :
          <PaginatedTable
            items={byModel.data || []}
            columnDefinitions={[
              { id: 'm',     header: 'Model',     cell: r => r.modelId },
              { id: 'cost',  header: 'Spend',     cell: r => fmtCurrency(r.total_cost, r.currency) },
              { id: 'reqs',  header: 'Requests',  cell: r => fmt(r.total_requests) },
              { id: 'tokin', header: 'Input tok', cell: r => fmt(r.input_tokens) },
              { id: 'tkout', header: 'Output tok',cell: r => fmt(r.output_tokens) },
              { id: 'cpr',   header: '$/request', cell: r => r.cost_per_request != null ? `$${r.cost_per_request.toFixed(4)}` : '—' },
              { id: 'cpm',   header: '$/1M tok',  cell: r => r.cost_per_million_tokens != null ? `$${r.cost_per_million_tokens.toFixed(2)}` : '—' },
            ]}
            empty="No spend / usage data"
          />
        }
      </Container>

      {/* 5. Cost concentration */}
      <Container header={<SectionHeader title="Top spend concentration" sectionId="spend-by-model" onInfo={onInfo} />}>
        {concen.loading ? <ChartLoading height={200} /> :
          <PaginatedTable
            items={concen.data || []}
            columnDefinitions={[
              { id: 'a', header: 'Account ID', cell: r => r.accountId, exportValue: r => r.accountId },
              { id: 'an', header: 'Account name', cell: r => accountName(r.accountId) || '—', exportValue: r => accountName(r.accountId) },
              { id: 'm',    header: 'Model',    cell: r => r.modelId },
              { id: 'cost', header: 'Spend',    cell: r => fmtCurrency(r.total_cost) },
              { id: 'prev', header: 'Previous', cell: r => fmtCurrency(r.previous_cost) },
              { id: 'wow',  header: 'WoW change', cell: r => deltaCell(r.total_cost, r.previous_cost) },
            ]}
            empty="No spend concentration data"
          />
        }
      </Container>
    </SpaceBetween>
  );
}
