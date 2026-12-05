import {
  createDashboardCalculations,
  type DashboardSlice,
} from "@cli-consumption/analytics";
import {
  assertDashboardDatasetV1,
  type DashboardDatasetV1,
  type DashboardWidgetType,
  dashboardLayoutComposition,
} from "@cli-consumption/contracts";
import {
  COMPARISON_TITLE,
  comparableWindow,
  costBasis,
  costHelp,
  formatConversationCost,
  formatDuration,
  formatPercent,
  formatBounds,
  formatOutsideExport,
  selectionBounds,
  formatPeriod,
  formatTimestamp,
  plottedSpan,
  formatTokenCount,
} from "@cli-consumption/ui";
import {
  ActivityCatalog,
  CompletionGauge,
  Bars,
  ConversationCards,
  CostBreakdown,
  DashboardLayoutGrid,
  HeadlineMetrics,
  Metric,
  PressureGauge,
  QuotaDefinitions,
  QuotaWindows,
  RoutingSimulation,
  ScrollRegion,
  Section,
  ThemeGlyph,
  tokenTrend,
  TokenCount,
  tokensExact,
  UsageInsightsPanel,
} from "@cli-consumption/ui/react";
import { type ReactNode, useEffect, useMemo, useState } from "react";
import { createRoot } from "react-dom/client";

declare global {
  var __CLI_CONSUMPTION_DATASET__: unknown;
  var __CLI_CONSUMPTION_LAYOUT__: unknown;
  var __CLI_CONSUMPTION_THEME__: unknown;
}
type FilterKey = "provider" | "machine" | "project" | "model";
type Filters = Record<FilterKey, string>;
type CohortDimension =
  | "project"
  | "model"
  | "effort"
  | "mode"
  | "delegation"
  | "compaction";

const dataset = globalThis.__CLI_CONSUMPTION_DATASET__;
assertDashboardDatasetV1(dataset);
const layout = dashboardLayoutComposition(globalThis.__CLI_CONSUMPTION_LAYOUT__);
const number = (value: number | null | undefined) =>
  value === null || value === undefined || !Number.isFinite(value)
    ? "—"
    : Intl.NumberFormat("en").format(Math.round(value));

function group<T>(
  rows: readonly T[],
  label: (row: T) => string,
  value: (row: T) => number = () => 1,
) {
  const grouped = new Map<string, number>();
  for (const row of rows) {
    const key = label(row) || "unknown";
    grouped.set(key, (grouped.get(key) ?? 0) + value(row));
  }
  return [...grouped].sort((left, right) => right[1] - left[1]);
}

function options(data: DashboardDatasetV1, key: FilterKey) {
  const values =
    key === "model"
      ? data.conversations.flatMap((conversation) => conversation.models)
      : data.conversations.map((conversation) => conversation[key]);
  const quotaValues =
    key === "provider" || key === "machine"
      ? (data.meta.quotaSnapshot?.rows.map((row) => row[key]) ?? [])
      : [];
  return [...new Set([...values, ...quotaValues])]
    .filter((value): value is string => Boolean(value))
    .sort();
}

function Cohorts({
  calculations,
  slice,
}: {
  calculations: ReturnType<typeof createDashboardCalculations>;
  slice: DashboardSlice;
}) {
  const [dimension, setDimension] = useState<CohortDimension>("project");
  const rows = calculations.cohortComparison(slice, dimension);
  return (
    <Section title="Cohort comparison" note="correlation, not causality">
      <label className="inline-control">
        Break down by
        <select
          value={dimension}
          onChange={(event) => setDimension(event.target.value as CohortDimension)}
        >
          <option value="project">Project</option>
          <option value="model">Model</option>
          <option value="effort">Reasoning effort</option>
          <option value="mode">Collaboration mode</option>
          <option value="delegation">Delegation</option>
          <option value="compaction">Compaction</option>
        </select>
      </label>
      {rows.length ? (
        <ScrollRegion label="Scrollable cohort comparison">
          <table>
            <thead>
              <tr>
                <th>Cohort</th>
                <th>Closed turns</th>
                <th>Median duration</th>
                <th>Median tokens</th>
                <th>Tools / turn</th>
                <th>Context p95</th>
                <th>Abort rate</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.label}>
                  <td>{row.label}</td>
                  <td>{number(row.turns)}</td>
                  <td>{formatDuration(row.durationP50)}</td>
                  <td>
                    <TokenCount value={row.tokensP50} />
                  </td>
                  <td>{row.toolsPerTurn.toFixed(1)}</td>
                  <td>{formatPercent(row.pressureP95)}</td>
                  <td>{formatPercent(row.abortRate)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </ScrollRegion>
      ) : (
        <p className="empty">No cohort has enough data for this selection.</p>
      )}
    </Section>
  );
}

function Dashboard({ data }: { data: DashboardDatasetV1 }) {
  const calculations = useMemo(() => createDashboardCalculations(data), [data]);
  const [period, setPeriod] = useState("all");
  const [custom, setCustom] = useState({ from: "", to: "" });
  const [filters, setFilters] = useState<Filters>(() => {
    // An export of a single-model query opens on that model, as it was shown.
    const selected = data.meta.selectedModels ?? [];
    return {
      machine: "",
      model: selected.length === 1 ? (selected[0] ?? "") : "",
      project: "",
      provider: "",
    };
  });
  // A theme embedded by the export, or picked here, is explicit; otherwise the
  // stylesheet and the toggle label follow the system preference as it changes.
  const [themeChoice, setThemeChoice] = useState<"dark" | "light" | null>(() => {
    const embedded = globalThis.__CLI_CONSUMPTION_THEME__;
    return embedded === "dark" || embedded === "light" ? embedded : null;
  });
  const [systemScheme, setSystemScheme] = useState<"dark" | "light">(() =>
    window.matchMedia?.("(prefers-color-scheme: light)").matches ? "light" : "dark",
  );
  const theme = themeChoice ?? systemScheme;
  useEffect(() => {
    const media = window.matchMedia?.("(prefers-color-scheme: light)");
    const follow = () => setSystemScheme(media?.matches ? "light" : "dark");
    media?.addEventListener?.("change", follow);
    return () => media?.removeEventListener?.("change", follow);
  }, []);
  const [selectedConversation, setSelectedConversation] = useState<number | null>(null);
  useEffect(() => {
    if (themeChoice) document.documentElement.dataset.theme = themeChoice;
    else delete document.documentElement.dataset.theme;
  }, [themeChoice]);

  const range = calculations.rangeFor(period, custom);
  // A bounded export knows only its own window; an unbounded one, all history.
  const coverage = useMemo(() => {
    const at = (value: string | null | undefined) =>
      value && Number.isFinite(Date.parse(value)) ? new Date(value) : null;
    return {
      since: at(data.meta.exportWindow?.since),
      until: at(data.meta.exportWindow?.until),
    };
  }, [data]);
  const slice = calculations.selectSlice({ ...filters, range });
  const metrics = calculations.metrics(slice);
  const calls = calculations.semanticTokenCalls(slice);
  const catalog = calculations.chartCatalog(slice, range);
  const cost = calculations.costSummary(slice.calls);
  const currency = data.meta.pricing?.currency;
  // A selection without a chosen end ("all", or a custom range without "To")
  // runs to the export's end or to the latest data: it has no length to compare,
  // as in the persistent dashboard, so no previous period is shown.
  const openEnd = period === "all" || (period === "custom" && !custom.to);
  const previousRange = openEnd ? null : range?.previous;
  // The previous period of equal length, under the rule shared with the persistent
  // dashboard: no conversation there, or a period outside the export window, means
  // no baseline, so no change is shown rather than "new".
  const candidateSlice = previousRange
    ? calculations.selectSlice({
        ...filters,
        range: { ...previousRange, previous: null },
      })
    : null;
  const comparable = comparableWindow(previousRange, {
    conversations: candidateSlice?.conversations.length ?? 0,
    coverage,
  });
  const previousSlice = comparable ? candidateSlice : null;
  const previousMetrics = previousSlice ? calculations.metrics(previousSlice) : null;
  const trend = tokenTrend(catalog, !range?.start);
  // The total covers the whole period; only the chart is bounded (52 UTC weeks),
  // so the plotted span is named on the chart, never on the total.
  const trendNote = plottedSpan(trend, range?.start ?? null);
  const periodDays = range?.start
    ? Math.round(
        (Date.UTC(
          range.end.getUTCFullYear(),
          range.end.getUTCMonth(),
          range.end.getUTCDate(),
        ) -
          Date.UTC(
            range.start.getUTCFullYear(),
            range.start.getUTCMonth(),
            range.start.getUTCDate(),
          )) /
          86_400_000,
      ) + 1
    : 0;
  // The bounds that apply: a rolling period, a chosen date or the export window.
  // Without a chosen end, the end is the export's own, else none.
  const bounds = selectionBounds(range, { openEnd, exportUntil: coverage.until });
  const capturedQuota = data.meta.quotaSnapshot;
  const quotaAt = capturedQuota ? Date.parse(capturedQuota.asOf) : NaN;
  // The captured instant is already inside the export. Check the original
  // calendar cutoff before the analytics range was clipped to millisecond precision.
  const quotaEnd =
    period === "custom" && custom.to
      ? Date.parse(`${custom.to}T23:59:59.999Z`)
      : openEnd
        ? null
        : (range?.activityDayEnd?.getTime() ?? null);
  const quota =
    capturedQuota &&
    !filters.project &&
    !filters.model &&
    (!bounds.since || quotaAt >= bounds.since.getTime()) &&
    (quotaEnd === null || quotaAt <= quotaEnd)
      ? {
          ...capturedQuota,
          rows: capturedQuota.rows.filter(
            (row) =>
              (!filters.provider || row.provider === filters.provider) &&
              (!filters.machine || row.machine === filters.machine),
          ),
        }
      : undefined;
  // A chosen period with no overlap keeps the dates entered and names the export.
  const periodLabel = range?.outside
    ? formatOutsideExport(custom, {
        exportSince: coverage.since,
        exportUntil: coverage.until,
      })
    : formatBounds(bounds.since, bounds.until);
  const outcomes = group(slice.turns, (turn) => turn.status);
  const work = group(
    slice.work,
    (item) => item.kind,
    (item) => item.durationMs ?? 0,
  );
  // The explorer lists the latest conversations first, as the persistent one does.
  const explored = useMemo(
    () =>
      [...slice.conversations].sort((left, right) =>
        String(right.startedAt ?? "").localeCompare(String(left.startedAt ?? "")),
      ),
    [slice.conversations],
  );
  const selected = slice.conversations.find(
    (conversation) => conversation.key === selectedConversation,
  );
  const malformed = data.ingestionRuns
    .filter(
      (run) =>
        (!filters.provider || run.provider === filters.provider) &&
        calculations.inRange(run.ingestedAt, range),
    )
    .reduce((sum, run) => sum + run.malformed, 0);
  const durationCoverage = calculations.ratio(
    slice.turns.filter((turn) => turn.durationMs !== null).length,
    slice.turns.length,
  );
  const ttftCoverage = calculations.ratio(
    slice.turns.filter((turn) => turn.ttftMs !== null).length,
    slice.turns.length,
  );
  const pressures = slice.contexts
    .map((sample) => (100 * sample.inputTokens) / sample.contextWindowTokens)
    .filter(Number.isFinite);
  const compacted = new Set(slice.compactions.map((item) => item.conversationKey)).size;
  const delegated = new Set(slice.subagents.map((item) => item.conversationKey)).size;

  // Share-safe timestamps are rounded to the UTC day: show the day, not 00:00.
  const started = (value: string | null) =>
    value ? (
      <time dateTime={value}>
        {formatTimestamp(value, { dateOnly: data.meta.shareSafe })}
      </time>
    ) : (
      "Unknown"
    );

  function updateFilter(key: FilterKey, value: string) {
    setFilters((current) => ({ ...current, [key]: value }));
    setSelectedConversation(null);
  }

  const widgetContent: Record<DashboardWidgetType, ReactNode> = {
    "headline-metrics": (
      <HeadlineMetrics
        activeTimeLabel={data.meta.shareSafe ? "Summed turn time" : "Active time"}
        comparison={
          previousSlice && comparable
            ? {
                label: `vs prior ${periodDays} d`,
                span: formatPeriod(comparable.start, comparable.end),
                title: COMPARISON_TITLE,
              }
            : null
        }
        currency={currency}
        id="cards"
        period={periodLabel}
        previous={
          previousSlice && previousMetrics
            ? {
                activeDays: previousMetrics.activeDays,
                closedTurns: previousMetrics.completed + previousMetrics.aborted,
                conversations: previousSlice.conversations.length,
                cost: calculations.costSummary(previousSlice.calls),
                tokens: previousMetrics.tokens,
              }
            : null
        }
        tokensHelp="Local provider counters · not billing data"
        trend={trend}
        trendNote={trendNote}
        values={{
          activeDays: metrics.activeDays,
          activeMs: metrics.activeMs,
          closedTurns: metrics.completed + metrics.aborted,
          conversations: slice.conversations.length,
          cost,
          dailyPeakTokens: catalog.dailyPeakTokens,
          durationP50: metrics.durationP50,
          modelCalls: slice.calls.length,
          pressureP95: metrics.pressureP95,
          throughput: metrics.throughput,
          tokens: metrics.tokens,
          tokensPerTurn: metrics.tokensPerTurn,
          ttftP50: metrics.ttftP50,
        }}
      />
    ),
    activity: (
      <Section title="Activity" note="52 UTC weeks · missing ≠ zero">
        <ActivityCatalog
          catalog={catalog}
          currency={currency}
          trimLeadingDays={!range?.start}
        />
        <CostBreakdown
          currency={currency}
          dimensions={["provider", "project", "model"]}
          rowsFor={(dimension) => calculations.costBreakdown(slice, dimension)}
        />
      </Section>
    ),
    tools: (
      <Section title="Tools" note="calls · names only">
        <Bars rows={catalog.rankings.tools} />
      </Section>
    ),
    models: (
      <Section title="Models" note="tokens · est. cost">
        <Bars
          rows={catalog.rankings.models}
          value={formatTokenCount}
          exact={tokensExact}
        />
        <CostBreakdown
          currency={currency}
          dimensions={["model"]}
          rowsFor={(dimension) => calculations.costBreakdown(slice, dimension)}
        />
      </Section>
    ),
    "turn-performance": (
      <Section title="Turn performance" note="p50 / p95">
        <div className="mini-grid">
          <Metric label="Duration p50" value={formatDuration(metrics.durationP50)} />
          <Metric label="Duration p95" value={formatDuration(metrics.durationP95)} />
          <Metric label="TTFT p50" value={formatDuration(metrics.ttftP50)} />
          <Metric label="TTFT p95" value={formatDuration(metrics.ttftP95)} />
        </div>
      </Section>
    ),
    "workflow-complexity": (
      <Section title="Workflow complexity">
        <div className="mini-grid">
          <Metric
            label="Turns using tools"
            value={formatPercent(
              calculations.ratio(
                slice.turns.filter((turn) => turn.toolCalls > 0).length,
                slice.turns.length,
              ),
            )}
          />
          <Metric
            label="Compacted conversations"
            value={formatPercent(
              calculations.ratio(compacted, slice.conversations.length),
            )}
          />
          <Metric
            label="Delegating conversations"
            value={formatPercent(
              calculations.ratio(delegated, slice.conversations.length),
            )}
          />
          <Metric
            label="Peak concurrent turns"
            value={number(calculations.maxConcurrent(slice.turns))}
          />
        </div>
      </Section>
    ),
    "turn-outcomes": (
      <Section title="Turn outcomes" note="technical status · not quality">
        <CompletionGauge rows={outcomes} />
      </Section>
    ),
    "context-pressure": (
      <Section title="Context pressure" note="input / context window">
        <PressureGauge
          median={calculations.percentile(pressures, 0.5)}
          p95={calculations.percentile(pressures, 0.95)}
        />
        <div className="mini-grid">
          <Metric label="Context samples" value={number(slice.contexts.length)} />
          <Metric label="Turn configurations" value={number(slice.settings.length)} />
        </div>
      </Section>
    ),
    "technical-work-items": (
      <Section title="Technical work items" note="time by kind">
        <Bars rows={work} value={formatDuration} />
      </Section>
    ),
    cohorts: <Cohorts calculations={calculations} slice={slice} />,
    "data-quality": (
      <Section title="Data quality" note="coverage · ingestion">
        <div className="mini-grid">
          <Metric label="Duration coverage" value={formatPercent(durationCoverage)} />
          <Metric label="Malformed records" value={number(malformed)} />
          <Metric label="TTFT coverage" value={formatPercent(ttftCoverage)} />
          <Metric
            label="Unattributed token share"
            value={formatPercent(
              calculations.ratio(
                calculations.total(calls, "unattributed_tokens"),
                calculations.total(calls, "total_tokens"),
              ),
            )}
          />
        </div>
      </Section>
    ),
    "usage-insights": (
      <Section title="Usage insights">
        <UsageInsightsPanel insights={calculations.usageInsights(slice)}>
          <RoutingSimulation
            scenario={calculations.routingScenario(slice)}
            shareSafe={data.meta.shareSafe}
          />
        </UsageInsightsPanel>
      </Section>
    ),
    "quota-windows": <QuotaWindows snapshot={quota} shareSafe={data.meta.shareSafe} />,
    "conversation-explorer": (
      <Section title="Conversation explorer">
        <span className="muted" id="conversationCount">
          {slice.conversations.length} conversations
        </span>
        <ScrollRegion className="conversation-table" label="Scrollable conversations">
          <table id="table">
            <thead>
              <tr>
                <th>Started</th>
                <th>Provider</th>
                <th>Machine</th>
                <th>Project</th>
                <th>Models</th>
                <th className="num">Turns</th>
                <th className="num">Tokens</th>
                <th className="num">Est. cost</th>
                <th>Action</th>
              </tr>
            </thead>
            <tbody>
              {explored.map((conversation) => (
                <tr
                  aria-current={
                    conversation.key === selectedConversation ? "true" : undefined
                  }
                  key={conversation.key}
                >
                  <td>{started(conversation.startedAt)}</td>
                  <td>{conversation.provider}</td>
                  <td>{conversation.machine}</td>
                  <td>{conversation.project}</td>
                  <td>{conversation.models.join(", ") || "Unknown"}</td>
                  <td className="num">{number(conversation.turns)}</td>
                  <td className="num">
                    <TokenCount value={conversation.total_tokens} />
                  </td>
                  <td className="num">
                    {formatConversationCost(conversation, currency)}
                  </td>
                  <td>
                    <button
                      className="secondary inspect"
                      type="button"
                      onClick={() => setSelectedConversation(conversation.key)}
                    >
                      Inspect
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </ScrollRegion>
        <ConversationCards
          items={explored.map((conversation) => ({
            cost: formatConversationCost(conversation, currency),
            id: String(conversation.key),
            machine: conversation.machine,
            models: conversation.models.join(", ") || "Unknown model",
            project: conversation.project,
            provider: conversation.provider,
            selected: conversation.key === selectedConversation,
            started: started(conversation.startedAt),
            tokens: conversation.total_tokens,
            turns: number(conversation.turns),
          }))}
          onInspect={(id) => setSelectedConversation(Number(id))}
        />
        {selected ? (
          <section className="detail-card" aria-label="Conversation detail">
            <h3>{selected.project}</h3>
            <p>
              {selected.provider} · {selected.machine} ·{" "}
              {selected.models.join(", ") || "Unknown model"}
            </p>
            <div className="mini-grid">
              <Metric label="Turns" value={number(selected.turns)} />
              <Metric label="Model calls" value={number(selected.modelCalls)} />
              <Metric label="Tool calls" value={number(selected.toolCalls)} />
              <Metric label="Compactions" value={number(selected.compactions)} />
              <Metric
                label="Est. cost"
                value={formatConversationCost(selected, currency)}
                help={costHelp({ unpricedCalls: selected.unpricedCalls ?? 0 })}
              />
            </div>
          </section>
        ) : null}
      </Section>
    ),
  };

  return (
    <main className="dashboard-shell">
      <header className="hero">
        <div className="hero-intro">
          <h1>CLI Consumption</h1>
          <div className="hero-copy">
            <p className="eyebrow">
              Offline snapshot · metadata only, no prompts or responses
            </p>
            {data.meta.shareSafe ? (
              <strong
                className="privacy-badge"
                id="privacyBadge"
                title="Share-safe dashboard: pseudonymized labels, grouped tools, rounded timestamps"
              >
                Share-safe
              </strong>
            ) : null}
          </div>
        </div>
        <button
          aria-label={theme === "dark" ? "Light theme" : "Dark theme"}
          className="secondary"
          id="themeToggle"
          type="button"
          onClick={() => setThemeChoice(theme === "dark" ? "light" : "dark")}
        >
          <ThemeGlyph to={theme === "dark" ? "light" : "dark"} />
          <span className="theme-word">
            {theme === "dark" ? "Light theme" : "Dark theme"}
          </span>
        </button>
      </header>
      <section className="filter-panel" aria-label="Dashboard filters">
        <label>
          Period
          <select
            id="period"
            value={period}
            onChange={(event) => setPeriod(event.target.value)}
          >
            <option value="7">Latest 7 days</option>
            <option value="30">Latest 30 days</option>
            <option value="90">Latest 90 days</option>
            <option value="all">All history</option>
            <option value="custom">Custom range</option>
          </select>
        </label>
        {(["provider", "machine", "project", "model"] as const).map((key) => (
          <label key={key}>
            {key.slice(0, 1).toUpperCase() + key.slice(1)}
            <select
              id={key}
              value={filters[key]}
              onChange={(event) => updateFilter(key, event.target.value)}
            >
              <option value="">All</option>
              {options(data, key).map((item) => (
                <option key={item} value={item}>
                  {item}
                </option>
              ))}
            </select>
          </label>
        ))}
      </section>
      <section
        className={`custom-dates ${period === "custom" ? "visible" : ""}`}
        id="customDates"
      >
        <label>
          From
          <input
            type="date"
            value={custom.from}
            onChange={(event) => setCustom({ ...custom, from: event.target.value })}
          />
        </label>
        <label>
          To
          <input
            type="date"
            value={custom.to}
            onChange={(event) => setCustom({ ...custom, to: event.target.value })}
          />
        </label>
      </section>
      <DashboardLayoutGrid
        widgets={layout}
        renderWidget={(type) => widgetContent[type as DashboardWidgetType]}
      />
      <footer>
        <details>
          <summary>Definitions and privacy notes</summary>
          <p>
            Token events are local usage metadata, not billing data. Detailed reports
            contain operational labels and timestamps. Share-safe reports pseudonymize
            labels, group tools, and round timestamps.
          </p>
          <p id="costNotice">
            {costBasis(data.meta.pricing)} Subscription usage is shown as its
            API-equivalent value. Calls without a list price (unknown model,
            non-additive token semantics, missing or unattributed tokens) show n/a and
            are never counted as zero; a sum that leaves them out is marked partial.
          </p>
          {layout.some((widget) => widget.type === "quota-windows") ? (
            <QuotaDefinitions />
          ) : null}
        </details>
        <p>Self-contained file · no network requests.</p>
      </footer>
    </main>
  );
}

const root = document.getElementById("root");
if (!root) throw new Error("offline_dashboard_root_missing");
createRoot(root).render(<Dashboard data={dataset} />);
