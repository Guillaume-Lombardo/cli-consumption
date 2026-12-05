"use client";

import {
  createDashboardCalculations,
  type DashboardSlice,
} from "@cli-consumption/analytics";
import {
  assertDashboardDatasetV1,
  type DashboardLayoutV1,
  type DashboardWidgetType,
  type DashboardWidgetV1,
  DEFAULT_DASHBOARD_LAYOUT_V1,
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
import {
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
} from "react";

import {
  type ConversationDetail,
  type ConversationPage,
  type ConversationSummary,
  type DashboardDatasetResponse,
  type DashboardExportRequestV1,
  type DashboardQueryV1,
  fetchDashboardLayout,
  fetchOfflineExport,
  postReporting,
  queryForRange,
  type RangeChoice,
  saveDashboardLayout,
} from "../../lib/reporting";
import { BudgetPanel } from "./budget-panel";
import {
  addWidget,
  createLayoutHistory,
  layoutHistoryReducer,
  removeWidget,
  updateWidget,
} from "./layout-editor";
import {
  LayoutEditorToolbar,
  WidgetEditorControls,
  WidgetPalette,
} from "./layout-editor-view";
import { ToolOutcomesReadout } from "./tool-outcomes";

type FilterDimension = keyof DashboardQueryV1["filters"];
type CohortDimension =
  | "project"
  | "model"
  | "effort"
  | "mode"
  | "delegation"
  | "compaction";

const EMPTY_FILTERS: DashboardQueryV1["filters"] = {
  machines: [],
  models: [],
  projects: [],
  providers: [],
};

const ERROR_MESSAGES: Record<string, string> = {
  dashboard_response_limit_exceeded:
    "This selection is too large. Narrow the date range or filters.",
  pagination_expired: "The conversation page expired. Start again from the first page.",
  reporting_busy: "Reporting is busy. Try again in a moment.",
  export_unavailable: "Offline export is not configured for this dashboard.",
  reporting_limit_exceeded:
    "This selection exceeds the reporting limit. Narrow it and retry.",
  reporting_response_too_large:
    "The offline file is too large. Narrow the date range or filters and retry.",
  reporting_timeout: "Reporting timed out. Narrow the selection and retry.",
  reporting_unavailable: "Reporting is temporarily unavailable.",
};

function messageFor(error: unknown): string {
  const code = error instanceof Error ? error.message : "reporting_unavailable";
  return ERROR_MESSAGES[code] ?? ERROR_MESSAGES.reporting_unavailable;
}

function number(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  return Intl.NumberFormat("en").format(value);
}

function groupCount<T>(
  rows: readonly T[],
  label: (row: T) => string,
): Array<[string, number]> {
  const grouped = new Map<string, number>();
  for (const row of rows) {
    const key = label(row) || "unknown";
    grouped.set(key, (grouped.get(key) ?? 0) + 1);
  }
  return [...grouped].sort((left, right) => right[1] - left[1]);
}

function groupSum<T>(
  rows: readonly T[],
  label: (row: T) => string,
  value: (row: T) => number,
): Array<[string, number]> {
  const grouped = new Map<string, number>();
  for (const row of rows) {
    const key = label(row) || "unknown";
    grouped.set(key, (grouped.get(key) ?? 0) + value(row));
  }
  return [...grouped].sort((left, right) => right[1] - left[1]);
}

const DAY_MS = 86_400_000;
const THEME_STORAGE_KEY = "cli-consumption-theme";

type Theme = "dark" | "light";
const LIGHT_SCHEME = "(prefers-color-scheme: light)";

/** The explicitly stored theme choice, if any. */
function storedTheme(): Theme | null {
  try {
    const stored = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (stored === "dark" || stored === "light") return stored;
  } catch {
    // Unavailable storage falls back to the system preference.
  }
  return null;
}

/** The system preference right now. */
function systemTheme(): Theme {
  return window.matchMedia?.(LIGHT_SCHEME).matches ? "light" : "dark";
}

/** The equally long window just before a bounded query window, or null. */
function previousWindow(query: DashboardQueryV1): DashboardQueryV1 | null {
  const since = query.window.since ? Date.parse(query.window.since) : Number.NaN;
  const until = query.window.until ? Date.parse(query.window.until) : Number.NaN;
  if (!Number.isFinite(since) || !Number.isFinite(until) || until <= since) return null;
  return {
    ...query,
    window: {
      since: new Date(since - (until - since)).toISOString(),
      until: new Date(since).toISOString(),
    },
  };
}

/** Inclusive display bounds of an exclusive-end query window. */
function windowBounds(window: DashboardQueryV1["window"] | null | undefined) {
  const since = window?.since ? new Date(window.since) : null;
  const until = window?.until ? new Date(Date.parse(window.until) - 1) : null;
  return {
    since: since && !Number.isNaN(since.getTime()) ? since : null,
    until: until && !Number.isNaN(until.getTime()) ? until : null,
  };
}

/** Whether a response describes exactly the window that was requested. */
function sameWindow(
  answered: DashboardQueryV1["window"] | null | undefined,
  requested: DashboardQueryV1["window"],
) {
  const instant = (value: string | null | undefined) =>
    value ? Date.parse(value) : null;
  if (!answered || typeof answered !== "object") return false;
  const since = instant(answered.since);
  const until = instant(answered.until);
  return (
    since === instant(requested.since) &&
    until === instant(requested.until) &&
    !Number.isNaN(since) &&
    !Number.isNaN(until)
  );
}

/** One loaded selection: the request and its validated response travel together. */
interface LoadedSelection {
  data: DashboardDatasetResponse;
  query: DashboardQueryV1;
  /** The load that produced it: a comparison only pairs with its own load. */
  request: number;
  slice: DashboardSlice;
}

/** Select the rendered slice exactly as the dashboard does for its main dataset. */
function selectRenderedSlice(data: DashboardDatasetResponse, model: string) {
  const calculations = createDashboardCalculations(data);
  // The collector selects whole conversations; the model filter also narrows
  // their calls, as `report` does, so tokens and costs count only that model.
  return calculations.selectSlice({
    machine: "",
    model,
    project: "",
    provider: "",
    range: calculations.rangeFor("all"),
  });
}

function Filters({
  custom,
  filters,
  options,
  range,
  setCustom,
  setFilter,
  setRange,
}: {
  custom: { from: string; to: string };
  filters: DashboardQueryV1["filters"];
  options: DashboardDatasetResponse["filters"];
  range: RangeChoice;
  setCustom: (value: { from: string; to: string }) => void;
  setFilter: (dimension: FilterDimension, value: string) => void;
  setRange: (value: RangeChoice) => void;
}) {
  return (
    <section className="filter-panel" aria-label="Dashboard filters">
      <label>
        Period
        <select
          value={range}
          onChange={(event) => setRange(event.target.value as RangeChoice)}
        >
          <option value="7">Latest 7 days</option>
          <option value="30">Latest 30 days</option>
          <option value="90">Latest 90 days</option>
          <option value="all">All history</option>
          <option value="custom">Custom range</option>
        </select>
      </label>
      {(["providers", "machines", "projects", "models"] as const).map((dimension) => (
        <label key={dimension}>
          {dimension.slice(0, 1).toUpperCase() + dimension.slice(1, -1)}
          <select
            value={filters[dimension][0] ?? ""}
            onChange={(event) => setFilter(dimension, event.target.value)}
          >
            <option value="">All</option>
            {options[dimension].map((option) => (
              <option key={option} value={option}>
                {option}
              </option>
            ))}
          </select>
        </label>
      ))}
      {range === "custom" ? (
        <div className="custom-range">
          <label>
            From
            <input
              type="date"
              value={custom.from}
              onChange={(event) => setCustom({ ...custom, from: event.target.value })}
            />
          </label>
          <label>
            Until (exclusive)
            <input
              type="date"
              value={custom.to}
              onChange={(event) => setCustom({ ...custom, to: event.target.value })}
            />
          </label>
        </div>
      ) : null}
    </section>
  );
}

function MetricsView({
  comparing = false,
  data,
  editing,
  layout,
  onSessionExpired,
  onWidgetChange,
  onWidgetRemove,
  previous,
  query,
  request,
  slice,
}: {
  /** The previous period is still being fetched for this selection. */
  comparing?: boolean;
  data: DashboardDatasetResponse;
  editing: boolean;
  previous: { data: DashboardDatasetResponse; slice: DashboardSlice } | null;
  layout: DashboardLayoutV1;
  onSessionExpired: () => void;
  onWidgetChange: (
    id: string,
    delta: { height?: number; width?: number; x?: number; y?: number },
  ) => void;
  onWidgetRemove: (id: string) => void;
  query: DashboardQueryV1;
  request: number;
  slice: DashboardSlice;
}) {
  const calculations = useMemo(() => createDashboardCalculations(data), [data]);
  const semanticCalls = calculations.semanticTokenCalls(slice);
  const metrics = calculations.metrics({ ...slice, calls: semanticCalls });
  const closed = slice.turns.filter(
    (turn) => turn.status === "completed" || turn.status === "aborted",
  );
  // The rendered selection: its request and response were loaded together.
  const bounds = windowBounds(query.window);
  // Charts observe the window the collector applied, so no day after its end is drawn.
  const scope = useMemo(
    () => windowBounds(data.window ?? query.window),
    [data.window, query.window],
  );
  const catalog = useMemo(() => {
    const all = calculations.rangeFor("all");
    const end = scope.until ?? all?.end;
    return calculations.chartCatalog(
      slice,
      end ? { start: scope.since, end, previous: null } : all,
    );
  }, [scope, calculations, slice]);
  const cost = calculations.costSummary(slice.calls);
  const currency = data.meta.pricing?.currency;
  const trend = tokenTrend(catalog, !scope.since);
  // The total covers the whole period; only the chart is bounded (52 UTC weeks),
  // so the plotted span is named on the chart, never on the total.
  const trendNote = plottedSpan(trend, scope.since);
  // One bound alone is named as such; "All history" means no bound at all.
  const periodLabel = formatBounds(bounds.since, bounds.until);
  const previousBounds = previous ? windowBounds(previous.data.window) : null;
  // The rule shared with the offline file: the previous period must hold
  // conversations. The collector's coverage is open, so no other bound applies.
  const previousPeriod =
    previousBounds?.since && previousBounds.until
      ? comparableWindow(
          { end: previousBounds.until, start: previousBounds.since },
          { conversations: previous?.slice.conversations.length ?? 0 },
        )
      : null;
  const hasBaseline = previousPeriod !== null;
  const previousValues = useMemo(() => {
    if (!previous || !hasBaseline) return null;
    const previousCalculations = createDashboardCalculations(previous.data);
    const previousMetrics = previousCalculations.metrics({
      ...previous.slice,
      calls: previousCalculations.semanticTokenCalls(previous.slice),
    });
    return {
      activeDays: previousMetrics.activeDays,
      closedTurns: previousMetrics.completed + previousMetrics.aborted,
      conversations: previous.slice.conversations.length,
      cost: previousCalculations.costSummary(previous.slice.calls),
      tokens: previousMetrics.tokens,
    };
  }, [previous, hasBaseline]);
  const comparison =
    previousValues && previousPeriod && bounds.since && bounds.until
      ? {
          label: `vs prior ${Math.round(
            (bounds.until.getTime() + 1 - bounds.since.getTime()) / DAY_MS,
          )} d`,
          span: formatPeriod(previousPeriod.start, previousPeriod.end),
          title: COMPARISON_TITLE,
        }
      : null;
  // While the previous period loads, its span is already known from the query. The
  // room stays for this selection when the comparison comes back empty or fails,
  // so nothing below moves once it is settled.
  const pendingWindow = comparing || comparison === null ? previousWindow(query) : null;
  const pendingBounds = pendingWindow ? windowBounds(pendingWindow.window) : null;
  const pendingComparison =
    pendingBounds?.since && pendingBounds.until
      ? formatPeriod(pendingBounds.since, pendingBounds.until)
      : null;
  const outcomes = groupCount(slice.turns, (turn) => turn.status);
  const workKinds = groupSum(
    slice.work,
    (item) => item.kind,
    (item) => item.durationMs ?? 0,
  );
  const contextPressures = slice.contexts
    .map((sample) => (100 * sample.inputTokens) / sample.contextWindowTokens)
    .filter(Number.isFinite);
  const compacted = new Set(slice.compactions.map((item) => item.conversationKey)).size;
  const delegated = new Set(slice.subagents.map((item) => item.conversationKey)).size;
  const durationCoverage = calculations.ratio(
    slice.turns.filter((turn) => turn.durationMs !== null).length,
    slice.turns.length,
  );
  const ttftCoverage = calculations.ratio(
    slice.turns.filter((turn) => turn.ttftMs !== null).length,
    slice.turns.length,
  );
  const unknownModels = calculations.ratio(
    semanticCalls.filter((call) => !call.model || call.model === "unknown").length,
    semanticCalls.length,
  );

  const widgets: Record<DashboardWidgetType, ReactNode> = {
    "headline-metrics": (
      <HeadlineMetrics
        comparison={comparison}
        currency={currency}
        period={periodLabel}
        previous={previousValues}
        pendingComparison={pendingComparison}
        tokensHelp="Provider counters · not billing data"
        tokensPerTurnTitle="Median of additive token counters per closed turn"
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
          trimLeadingDays={!scope.since}
        />
        <CostBreakdown
          basis={costBasis(data.meta.pricing)}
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
            value={number(calculations.maxConcurrent(closed))}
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
          median={calculations.percentile(contextPressures, 0.5)}
          p95={calculations.percentile(contextPressures, 0.95)}
        />
        <div className="mini-grid">
          <Metric label="Context samples" value={number(slice.contexts.length)} />
          <Metric label="Turn configurations" value={number(slice.settings.length)} />
        </div>
      </Section>
    ),
    "technical-work-items": (
      <Section title="Technical work items" note="time by kind">
        <Bars rows={workKinds} value={formatDuration} />
      </Section>
    ),
    cohorts: <Cohorts calculations={calculations} slice={slice} />,
    "data-quality": (
      <Section title="Data quality" note="coverage · ingestion">
        <div className="mini-grid">
          <Metric
            label="Turn duration coverage"
            value={formatPercent(durationCoverage)}
          />
          <Metric label="TTFT coverage" value={formatPercent(ttftCoverage)} />
          <Metric label="Unknown model events" value={formatPercent(unknownModels)} />
          <Metric
            label="Malformed records"
            value={number(
              slice.conversations.length
                ? data.ingestionRuns.reduce((sum, run) => sum + run.malformed, 0)
                : 0,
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
        {query.profile === "detailed" &&
        data.profile === "detailed" &&
        !data.meta.shareSafe ? (
          <ToolOutcomesReadout key={request} query={query} />
        ) : null}
      </Section>
    ),
    "conversation-explorer": (
      <ConversationExplorer
        currency={currency}
        onSessionExpired={onSessionExpired}
        query={query}
      />
    ),
    "quota-windows": (
      <QuotaWindows
        snapshot={data.meta.quotaSnapshot}
        shareSafe={data.meta.shareSafe}
      />
    ),
  };
  return (
    <DashboardLayoutGrid
      editing={editing}
      widgets={dashboardLayoutComposition(layout)}
      renderEditor={(widget) => (
        <WidgetEditorControls
          onChange={onWidgetChange}
          onRemove={onWidgetRemove}
          widget={widget as DashboardWidgetV1}
        />
      )}
      renderWidget={(type) => widgets[type as DashboardWidgetType]}
    />
  );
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
            <caption className="sr-only">Cohort metric comparison</caption>
            <thead>
              <tr>
                <th>Cohort</th>
                <th>Closed turns</th>
                <th>Median duration</th>
                <th>Median tokens</th>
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

function ConversationExplorer({
  currency,
  onSessionExpired,
  query,
}: {
  currency: string | undefined;
  onSessionExpired: () => void;
  query: DashboardQueryV1;
}) {
  const [page, setPage] = useState<ConversationPage | null>(null);
  const [cursor, setCursor] = useState<string | null>(null);
  const [detail, setDetail] = useState<ConversationDetail | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const detailRequest = useRef(0);
  const pageRequest = useRef(0);
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  // While a page loads, its rows are about to change: Inspect waits for them.
  const [pageLoading, setPageLoading] = useState(false);

  const loadPage = useCallback(
    async (nextCursor: string | null) => {
      const request = ++pageRequest.current;
      setPending(true);
      setPageLoading(true);
      setError("");
      // A new page drops the detail and any detail request still in flight.
      detailRequest.current += 1;
      setDetail(null);
      setSelected(null);
      try {
        const result = await postReporting<ConversationPage>("conversations", {
          cursor: nextCursor,
          direction: "desc",
          pageSize: 25,
          query,
          sort: "startedAt",
        });
        if (request !== pageRequest.current) return;
        setPage(result);
        setCursor(nextCursor);
      } catch (caught) {
        if (request !== pageRequest.current) return;
        if (caught instanceof Error && caught.message === "session_expired") {
          onSessionExpired();
          return;
        }
        setError(messageFor(caught));
        if (caught instanceof Error && caught.message === "pagination_expired")
          setCursor(null);
      } finally {
        if (request === pageRequest.current) {
          setPending(false);
          setPageLoading(false);
        }
      }
    },
    [onSessionExpired, query],
  );

  useEffect(() => {
    void loadPage(null);
  }, [loadPage]);

  async function showDetail(conversation: ConversationSummary) {
    const request = ++detailRequest.current;
    setPending(true);
    setError("");
    try {
      const loaded = await postReporting<ConversationDetail>("conversation", {
        conversationRef: conversation.conversationRef,
        query,
      });
      // Only the latest click wins; the marked row and the detail change together.
      if (request !== detailRequest.current) return;
      setSelected(conversation.conversationRef);
      setDetail(loaded);
    } catch (caught) {
      if (request !== detailRequest.current) return;
      if (caught instanceof Error && caught.message === "session_expired") {
        onSessionExpired();
        return;
      }
      setError(messageFor(caught));
    } finally {
      if (request === detailRequest.current) setPending(false);
    }
  }

  return (
    <section className="panel explorer" aria-busy={pending}>
      <div className="panel-head">
        <h2>Conversation explorer</h2>
        <span>25 per page</span>
      </div>
      {error ? (
        <p className="callout error" role="alert">
          {error}
        </p>
      ) : null}
      {page?.items.length ? (
        <>
          <ScrollRegion
            className="conversation-table"
            label="Scrollable conversation page"
          >
            <table>
              <caption className="sr-only">Conversation page</caption>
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
                  <th>
                    <span className="sr-only">Action</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {page.items.map((conversation) => (
                  <tr
                    aria-current={
                      selected === conversation.conversationRef ? "true" : undefined
                    }
                    key={conversation.conversationRef}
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
                        className="secondary"
                        disabled={pageLoading}
                        type="button"
                        onClick={() => void showDetail(conversation)}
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
            disabled={pageLoading}
            items={page.items.map((conversation) => ({
              cost: formatConversationCost(conversation, currency),
              id: conversation.conversationRef,
              machine: conversation.machine,
              models: conversation.models.join(", ") || "Unknown model",
              project: conversation.project,
              provider: conversation.provider,
              selected: selected === conversation.conversationRef,
              started: started(conversation.startedAt),
              tokens: conversation.total_tokens,
              turns: number(conversation.turns),
            }))}
            onInspect={(id) => {
              const conversation = page.items.find(
                (item) => item.conversationRef === id,
              );
              if (conversation) void showDetail(conversation);
            }}
          />
        </>
      ) : pending ? (
        <p className="empty">Loading conversations…</p>
      ) : (
        <p className="empty">No conversations match this selection.</p>
      )}
      <div className="pagination">
        {cursor ? (
          <button
            className="secondary"
            type="button"
            onClick={() => void loadPage(null)}
            disabled={pending}
          >
            First page
          </button>
        ) : null}
        {page?.nextCursor ? (
          <button
            type="button"
            onClick={() => void loadPage(page.nextCursor)}
            disabled={pending}
          >
            Next page
          </button>
        ) : null}
      </div>
      {detail ? <ConversationDetailView currency={currency} detail={detail} /> : null}
    </section>
  );
}

function started(value: string | null | undefined) {
  return value ? <time dateTime={value}>{formatTimestamp(value)}</time> : "Unknown";
}

function ConversationDetailView({
  currency,
  detail,
}: {
  currency: string | undefined;
  detail: ConversationDetail;
}) {
  const pressures = detail.contextSamples
    .map((sample) => (100 * sample.inputTokens) / sample.contextWindowTokens)
    .filter(Number.isFinite)
    .sort((left, right) => left - right);
  const p95 = pressures[Math.floor((pressures.length - 1) * 0.95)] ?? null;
  return (
    <section className="detail-card" aria-label="Conversation detail">
      <div className="panel-head">
        <h3>{detail.conversation.project}</h3>
        <span>{detail.conversation.provider}</span>
      </div>
      <div className="mini-grid">
        <Metric label="Turns" value={number(detail.turns.length)} />
        <Metric label="Model calls" value={number(detail.modelCalls.length)} />
        <Metric label="Tool calls" value={number(detail.toolCalls.length)} />
        <Metric label="Context p95" value={p95 === null ? "n/a" : formatPercent(p95)} />
        <Metric
          label="Est. cost"
          value={formatConversationCost(detail.conversation, currency)}
          help={costHelp({ unpricedCalls: detail.conversation.unpricedCalls ?? 0 })}
        />
      </div>
      <h4>Tools in this conversation</h4>
      <Bars rows={groupCount(detail.toolCalls, (call) => call.tool ?? "unknown")} />
    </section>
  );
}

export function DashboardClient() {
  const [sessionEnding, setSessionEnding] = useState(false);
  const sessionChannel = useRef<BroadcastChannel>(null);
  const sessionRedirecting = useRef(false);
  const leaveDashboard = useCallback(
    (reason: "signed_out" | "session_expired", notifyPeers = true) => {
      if (sessionRedirecting.current) return;
      sessionRedirecting.current = true;
      setSessionEnding(true);
      if (notifyPeers) sessionChannel.current?.postMessage(reason);
      window.location.replace(
        reason === "signed_out" ? "/login" : "/login?reason=session",
      );
    },
    [],
  );
  const onSessionExpired = useCallback(() => {
    leaveDashboard("session_expired");
  }, [leaveDashboard]);

  useEffect(() => {
    if (typeof BroadcastChannel === "undefined") return;
    const channel = new BroadcastChannel("cli-consumption-session");
    sessionChannel.current = channel;
    channel.onmessage = (event) => {
      if (event.data === "signed_out" || event.data === "session_expired") {
        leaveDashboard("session_expired", false);
      }
    };
    return () => {
      sessionChannel.current = null;
      channel.close();
    };
  }, [leaveDashboard]);

  const [range, setRange] = useState<RangeChoice>("30");
  const [custom, setCustom] = useState({ from: "", to: "" });
  const [filters, setFilters] = useState(EMPTY_FILTERS);
  // The last successful selection. It is shown only while it still answers the
  // selected query, so the figures, the explorer and the export never mix two.
  const [loaded, setLoaded] = useState<LoadedSelection | null>(null);
  const [previous, setPrevious] = useState<LoadedSelection | null>(null);
  // The load whose comparison has answered, failed or been refused: until then a
  // bounded period keeps room for its change lines.
  const [compared, setCompared] = useState(0);
  const loadRequest = useRef(0);
  const [attempt, setAttempt] = useState(0);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  // Undefined until the stored choice is read on mount; null when there is none.
  // Only an explicit choice sets data-theme; without one the stylesheet and this
  // state follow the system preference as it changes.
  const [themeChoice, setThemeChoice] = useState<Theme | null | undefined>(undefined);
  const [systemScheme, setSystemScheme] = useState<Theme | null>(null);
  const theme = themeChoice ?? systemScheme;
  const [exportProfile, setExportProfile] = useState<"detailed" | "share-safe">(
    "detailed",
  );
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState("");
  const [exportSnapshot, setExportSnapshot] = useState<DashboardExportRequestV1 | null>(
    null,
  );
  const [layoutError, setLayoutError] = useState("");
  const [layoutLoading, setLayoutLoading] = useState(true);
  const [layoutNotice, setLayoutNotice] = useState("");
  const [layoutRecoveryNeeded, setLayoutRecoveryNeeded] = useState(false);
  const [layoutEtag, setLayoutEtag] = useState<string | null>(null);
  const [layoutBaseline, setLayoutBaseline] = useState<DashboardLayoutV1>(
    DEFAULT_DASHBOARD_LAYOUT_V1,
  );
  const [layoutHistory, dispatchLayout] = useReducer(
    layoutHistoryReducer,
    DEFAULT_DASHBOARD_LAYOUT_V1,
    createLayoutHistory,
  );
  const [editingLayout, setEditingLayout] = useState(false);
  const [savingLayout, setSavingLayout] = useState(false);
  const exportButtonRef = useRef<HTMLButtonElement>(null);
  const exportAbortRef = useRef<AbortController>(null);
  const exportConfirmRef = useRef<HTMLButtonElement>(null);
  const exportDialogRef = useRef<HTMLDialogElement>(null);
  const exportErrorRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const parameters = new URLSearchParams(window.location.search);
    const requested = parameters.get("range");
    if (["7", "30", "90", "all", "custom"].includes(requested ?? "")) {
      setRange(requested as RangeChoice);
    }
    if (requested === "custom") {
      setCustom({ from: parameters.get("from") ?? "", to: parameters.get("to") ?? "" });
    }
    setThemeChoice(storedTheme());
    setSystemScheme(systemTheme());
    const media = window.matchMedia?.(LIGHT_SCHEME);
    const follow = () => setSystemScheme(systemTheme());
    media?.addEventListener?.("change", follow);
    return () => media?.removeEventListener?.("change", follow);
  }, []);

  useEffect(() => {
    void fetchDashboardLayout()
      .then((saved) => {
        setLayoutBaseline(saved.layout);
        setLayoutEtag(saved.etag);
        dispatchLayout({ layout: saved.layout, type: "replace" });
        setLayoutError("");
        setLayoutRecoveryNeeded(false);
      })
      .catch((caught) => {
        if (caught instanceof Error && caught.message === "session_expired") {
          onSessionExpired();
          return;
        }
        setLayoutError(
          "The saved layout could not be loaded. The default layout is displayed.",
        );
        setLayoutRecoveryNeeded(true);
      })
      .finally(() => setLayoutLoading(false));
  }, [onSessionExpired]);

  const layoutDirty = useMemo(
    () => JSON.stringify(layoutHistory.present) !== JSON.stringify(layoutBaseline),
    [layoutBaseline, layoutHistory.present],
  );

  function commitLayout(layout: DashboardLayoutV1 | null, message: string) {
    if (!layout) {
      setLayoutNotice("That change is blocked by the grid bounds or another widget.");
      return;
    }
    dispatchLayout({ layout, type: "commit" });
    setLayoutNotice(message);
  }

  function changeWidget(
    id: string,
    delta: { height?: number; width?: number; x?: number; y?: number },
  ) {
    const widget = layoutHistory.present.widgets.find((item) => item.id === id);
    if (!widget) return;
    commitLayout(
      updateWidget(layoutHistory.present, id, {
        position:
          delta.x || delta.y
            ? {
                x: widget.position.x + (delta.x ?? 0),
                y: widget.position.y + (delta.y ?? 0),
              }
            : widget.position,
        size:
          delta.width || delta.height
            ? {
                height: widget.size.height + (delta.height ?? 0),
                width: widget.size.width + (delta.width ?? 0),
              }
            : widget.size,
      }),
      "Draft updated.",
    );
  }

  async function persistLayout(etag = layoutEtag) {
    if (!etag) {
      setLayoutNotice(
        "Layout saving is unavailable. Reload the saved layout and retry.",
      );
      setLayoutRecoveryNeeded(true);
      return;
    }
    setSavingLayout(true);
    try {
      const saved = await saveDashboardLayout(layoutHistory.present, etag);
      setLayoutBaseline(saved.layout);
      setLayoutEtag(saved.etag);
      dispatchLayout({ layout: saved.layout, type: "replace" });
      setLayoutNotice("Layout saved.");
      setLayoutRecoveryNeeded(false);
      setEditingLayout(false);
    } catch (caught) {
      if (caught instanceof Error && caught.message === "session_expired") {
        onSessionExpired();
        return;
      }
      const conflict = caught instanceof Error && caught.message === "layout_conflict";
      setLayoutRecoveryNeeded(true);
      setLayoutNotice(
        conflict
          ? "The saved layout changed elsewhere. Your draft is preserved."
          : "The layout could not be saved. Your draft is preserved.",
      );
    } finally {
      setSavingLayout(false);
    }
  }

  async function reloadSavedLayout(preserveDraft: boolean) {
    try {
      const saved = await fetchDashboardLayout();
      setLayoutBaseline(saved.layout);
      setLayoutEtag(saved.etag);
      if (!preserveDraft) dispatchLayout({ layout: saved.layout, type: "replace" });
      setLayoutError("");
      setLayoutRecoveryNeeded(false);
      setLayoutNotice(
        preserveDraft
          ? "Latest revision loaded. Your draft is ready to retry."
          : "Saved layout reloaded.",
      );
      return saved.etag;
    } catch (caught) {
      if (caught instanceof Error && caught.message === "session_expired") {
        onSessionExpired();
        return null;
      }
      setLayoutNotice(
        "The saved layout could not be reloaded. Your draft is preserved.",
      );
      setLayoutRecoveryNeeded(true);
      return null;
    }
  }

  async function retryLayoutSave() {
    const latest = await reloadSavedLayout(true);
    if (latest) await persistLayout(latest);
  }

  useEffect(() => {
    // Before the stored choice is read, keep what the root script applied before
    // paint: clearing it here would flash the system theme.
    if (themeChoice === undefined) return;
    if (themeChoice) document.documentElement.dataset.theme = themeChoice;
    else delete document.documentElement.dataset.theme;
  }, [themeChoice]);

  function toggleTheme() {
    const next = theme === "light" ? "dark" : "light";
    setThemeChoice(next);
    try {
      // Only an explicit choice is stored; otherwise the system preference applies.
      window.localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch {
      // Storage can be unavailable (private mode); the choice lasts for this page.
    }
  }

  useEffect(() => {
    const parameters = new URLSearchParams();
    parameters.set("range", range);
    if (range === "custom") {
      if (custom.from) parameters.set("from", custom.from);
      if (custom.to) parameters.set("to", custom.to);
    }
    window.history.replaceState(null, "", `/dashboard?${parameters.toString()}`);
  }, [custom, range]);

  const query = useMemo(
    () => queryForRange(range, filters, custom),
    [custom, filters, range],
  );

  useEffect(() => {
    // A retry reruns the same query.
    void attempt;
    loadRequest.current += 1;
    const request = loadRequest.current;
    const controller = new AbortController();
    const model = query.filters.models[0] ?? "";
    setLoading(true);
    setError("");
    const prior = previousWindow(query);
    // The equally long previous window only feeds the headline deltas. It is
    // requested once the current selection has loaded, on the same signal, so it
    // never takes a collector reporting slot the selection needs; it is published
    // only once its response is validated against the request that asked for it:
    // a failed, mismatched or malformed comparison hides the deltas, never the
    // dashboard.
    const compare = () => {
      if (!prior) return;
      void postReporting<DashboardDatasetResponse>(
        "dashboard",
        prior,
        controller.signal,
      )
        .then((previousPayload) => {
          if (controller.signal.aborted) return;
          if (!sameWindow(previousPayload?.window, prior.window)) return;
          assertDashboardDatasetV1(previousPayload);
          setPrevious({
            data: previousPayload,
            query,
            request,
            slice: selectRenderedSlice(previousPayload, model),
          });
        })
        .catch((caught) => {
          if (
            !controller.signal.aborted &&
            caught instanceof Error &&
            caught.message === "session_expired"
          ) {
            onSessionExpired();
          }
        })
        .finally(() => {
          if (!controller.signal.aborted) setCompared(request);
        });
    };
    void postReporting<DashboardDatasetResponse>("dashboard", query, controller.signal)
      .then((payload) => {
        // A response that resolved just before a new query must not replace it.
        if (controller.signal.aborted) return;
        assertDashboardDatasetV1(payload);
        setLoaded({
          data: payload,
          query,
          request,
          slice: selectRenderedSlice(payload, model),
        });
        compare();
      })
      .catch((caught) => {
        if (controller.signal.aborted) return;
        if (caught instanceof Error && caught.message === "session_expired") {
          onSessionExpired();
          return;
        }
        setError(messageFor(caught));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [attempt, onSessionExpired, query]);

  // After a failure the last selection is not shown under filters it no longer
  // matches: the error says so and offers a retry instead.
  const current = loaded?.query === query ? loaded : null;
  const showsQuota = (
    editingLayout ? layoutHistory.present : layoutBaseline
  ).widgets.some((widget) => widget.type === "quota-windows");
  // A comparison answered for a failed attempt never pairs with a later retry.
  const comparison = current && previous?.request === current.request ? previous : null;
  const comparing =
    current !== null &&
    previousWindow(current.query) !== null &&
    compared !== current.request;

  function setFilter(dimension: FilterDimension, value: string) {
    setFilters((current) => ({ ...current, [dimension]: value ? [value] : [] }));
  }

  async function signOut() {
    setSessionEnding(true);
    try {
      const response = await fetch("/api/session", { method: "DELETE" });
      if (response.ok) {
        leaveDashboard("signed_out");
        return;
      }
      if (response.status === 401) {
        onSessionExpired();
        return;
      }
    } catch {
      // The fixed message below intentionally omits transport details.
    }
    if (!sessionRedirecting.current) {
      setSessionEnding(false);
      setError("Sign-out failed. Check the connection and try again.");
    }
  }

  function prepareOfflineExport() {
    if (!current || !layoutEtag || loading) return;
    setExportError("");
    setExportSnapshot({
      layout: structuredClone(editingLayout ? layoutHistory.present : layoutBaseline),
      query: { ...structuredClone(current.query), profile: exportProfile },
      theme: theme ?? "dark",
      version: 1,
    });
  }

  function cancelOfflineExport() {
    exportAbortRef.current?.abort();
    const dialog = exportDialogRef.current;
    if (dialog && typeof dialog.close === "function") dialog.close();
    setExportSnapshot(null);
    queueMicrotask(() => exportButtonRef.current?.focus());
  }

  useEffect(() => {
    if (!exportSnapshot) return;
    const dialog = exportDialogRef.current;
    if (dialog && !dialog.open) {
      if (typeof dialog.showModal === "function") dialog.showModal();
      else dialog.setAttribute("open", "");
    }
    exportConfirmRef.current?.focus();
  }, [exportSnapshot]);

  useEffect(() => {
    if (exportSnapshot && exportError) exportErrorRef.current?.focus();
  }, [exportError, exportSnapshot]);

  async function exportOffline() {
    if (!exportSnapshot) return;
    const controller = new AbortController();
    exportAbortRef.current = controller;
    setExporting(true);
    setExportError("");
    try {
      const blob = await fetchOfflineExport(exportSnapshot, controller.signal);
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = "cli-consumption-dashboard.html";
      anchor.click();
      URL.revokeObjectURL(url);
      cancelOfflineExport();
    } catch (caught) {
      if (controller.signal.aborted) return;
      if (caught instanceof Error && caught.message === "session_expired") {
        onSessionExpired();
        return;
      }
      setExportError(messageFor(caught));
    } finally {
      if (exportAbortRef.current === controller) exportAbortRef.current = null;
      setExporting(false);
    }
  }

  return (
    <main className="dashboard-shell">
      <header className="hero">
        <div className="hero-intro">
          <h1>CLI Consumption</h1>
          <div className="hero-copy">
            <p className="eyebrow">Local collector · metadata only</p>
          </div>
        </div>
        <div className="hero-actions">
          {!editingLayout ? (
            <button
              aria-busy={layoutLoading}
              aria-label="Edit dashboard"
              className="secondary"
              disabled={layoutLoading}
              type="button"
              onClick={() => {
                dispatchLayout({ layout: layoutBaseline, type: "replace" });
                setEditingLayout(true);
              }}
            >
              Edit<span className="wide-only"> dashboard</span>
            </button>
          ) : null}
          <label className="inline-control">
            <span>Profile</span>
            <select
              aria-label="Offline export profile"
              value={exportProfile}
              onChange={(event) =>
                setExportProfile(event.target.value as "detailed" | "share-safe")
              }
            >
              <option value="detailed">Detailed</option>
              <option value="share-safe">Share-safe</option>
            </select>
          </label>
          <button
            ref={exportButtonRef}
            aria-label={exporting ? undefined : "Export offline"}
            className="secondary"
            disabled={exporting || layoutLoading || loading || !layoutEtag || !current}
            type="button"
            onClick={prepareOfflineExport}
          >
            {exporting ? (
              "Exporting…"
            ) : (
              <>
                Export<span className="wide-only"> offline</span>
              </>
            )}
          </button>
          <button
            aria-label={theme === "light" ? "Dark theme" : "Light theme"}
            className="secondary"
            type="button"
            onClick={toggleTheme}
          >
            <ThemeGlyph to={theme === "light" ? "dark" : "light"} />
            <span className="theme-word">
              {theme === "light" ? "Dark" : "Light"}
              <span className="wide-only"> theme</span>
            </span>
          </button>
          <button
            className="secondary"
            disabled={sessionEnding}
            type="button"
            onClick={() => void signOut()}
          >
            Sign out
          </button>
        </div>
      </header>
      {exportSnapshot ? (
        <dialog
          aria-labelledby="export-summary-title"
          className="export-dialog"
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.preventDefault();
              cancelOfflineExport();
            }
          }}
          onCancel={(event) => {
            event.preventDefault();
            cancelOfflineExport();
          }}
          ref={exportDialogRef}
        >
          <h2 id="export-summary-title">Review offline snapshot</h2>
          <dl className="export-summary">
            <div>
              <dt>Profile</dt>
              <dd>
                {exportSnapshot.query.profile === "share-safe"
                  ? "Share-safe"
                  : "Detailed"}
              </dd>
            </div>
            <div>
              <dt>Theme</dt>
              <dd>{exportSnapshot.theme}</dd>
            </div>
            <div>
              <dt>Window</dt>
              <dd>
                {exportSnapshot.query.window.since ?? "first observation"} to{" "}
                {exportSnapshot.query.window.until ?? "latest observation"}
              </dd>
            </div>
            <div>
              <dt>Composition</dt>
              <dd>{exportSnapshot.layout.widgets.length} visible widgets</dd>
            </div>
            <div>
              <dt>Selection</dt>
              <dd>
                {Object.values(exportSnapshot.query.filters).reduce(
                  (count, values) => count + values.length,
                  0,
                )}{" "}
                active filters
              </dd>
            </div>
          </dl>
          <p>
            The bounded selection, visible widget order and geometry are copied into one
            autonomous file. Offline filters only refine that copied subset. Unsupported
            saved widgets are omitted deterministically; an incompatible layout resolves
            to the safe default before this review.
          </p>
          {exportError ? (
            <div
              className="callout error"
              ref={exportErrorRef}
              role="alert"
              tabIndex={-1}
            >
              <strong>Offline export failed.</strong>
              <span>{exportError}</span>
            </div>
          ) : null}
          <div className="dialog-actions">
            <button className="secondary" type="button" onClick={cancelOfflineExport}>
              Cancel
            </button>
            <button
              disabled={exporting}
              ref={exportConfirmRef}
              type="button"
              onClick={() => void exportOffline()}
            >
              {exporting ? "Exporting…" : "Download snapshot"}
            </button>
          </div>
        </dialog>
      ) : null}
      {exportError && !exportSnapshot ? (
        <section className="callout error" role="alert">
          <strong>Offline export failed.</strong>
          <span>{exportError}</span>
        </section>
      ) : null}
      {layoutError ? (
        <section className="callout" role="status" aria-live="polite">
          <strong>Saved layout unavailable.</strong>
          <span>{layoutError}</span>
          {layoutRecoveryNeeded && !layoutNotice ? (
            <span className="layout-conflict-actions">
              <button
                className="secondary"
                type="button"
                onClick={() => void reloadSavedLayout(false)}
              >
                Reload saved layout
              </button>
              <button type="button" onClick={() => void retryLayoutSave()}>
                Retry with latest revision
              </button>
            </span>
          ) : null}
        </section>
      ) : null}
      {editingLayout ? (
        <LayoutEditorToolbar
          canRedo={layoutHistory.future.length > 0}
          canUndo={layoutHistory.past.length > 0}
          dirty={layoutDirty}
          onCancel={() => {
            dispatchLayout({ layout: layoutBaseline, type: "replace" });
            setEditingLayout(false);
            setLayoutNotice("Layout changes discarded.");
          }}
          onRedo={() => dispatchLayout({ type: "redo" })}
          onReset={() => {
            dispatchLayout({ type: "reset" });
            setLayoutNotice("Default layout applied to the draft. You can undo it.");
          }}
          onSave={() => void persistLayout()}
          onUndo={() => dispatchLayout({ type: "undo" })}
          saving={savingLayout}
        />
      ) : null}
      {layoutNotice ? (
        <section className="callout" role="status" aria-live="polite">
          <span>{layoutNotice}</span>
          {layoutRecoveryNeeded ? (
            <span className="layout-conflict-actions">
              <button
                className="secondary"
                type="button"
                onClick={() => void reloadSavedLayout(false)}
              >
                Reload saved layout
              </button>
              <button type="button" onClick={() => void retryLayoutSave()}>
                Retry with latest revision
              </button>
            </span>
          ) : null}
        </section>
      ) : null}
      {editingLayout ? (
        <WidgetPalette
          layout={layoutHistory.present}
          onAdd={(type) =>
            commitLayout(
              addWidget(layoutHistory.present, type),
              "Widget added to the draft.",
            )
          }
        />
      ) : null}
      {!sessionEnding ? <BudgetPanel onSessionExpired={onSessionExpired} /> : null}
      <Filters
        custom={custom}
        filters={filters}
        options={loaded?.data.filters ?? EMPTY_FILTERS}
        range={range}
        setCustom={setCustom}
        setFilter={setFilter}
        setRange={setRange}
      />
      {error ? (
        <section className="callout error" role="alert">
          <strong>Reporting could not load this selection.</strong>
          <span>{error}</span>
          <span className="layout-conflict-actions">
            <button
              className="secondary"
              type="button"
              onClick={() => setAttempt((value) => value + 1)}
            >
              Retry
            </button>
          </span>
        </section>
      ) : null}
      {loading ? (
        <div className="dashboard-skeleton" role="status">
          <span className="sr-only">Loading the bounded selection…</span>
          <div aria-hidden="true" className="skeleton skeleton-band" />
          <div aria-hidden="true" className="skeleton skeleton-panel" />
          <div aria-hidden="true" className="skeleton skeleton-panel" />
        </div>
      ) : null}
      {!loading && current ? (
        current.slice.conversations.length ? (
          <MetricsView
            data={current.data}
            editing={editingLayout}
            layout={editingLayout ? layoutHistory.present : layoutBaseline}
            onSessionExpired={onSessionExpired}
            onWidgetChange={changeWidget}
            onWidgetRemove={(id) =>
              commitLayout(
                removeWidget(layoutHistory.present, id),
                "Widget removed from the draft.",
              )
            }
            comparing={comparing}
            previous={comparison}
            query={current.query}
            request={current.request}
            slice={current.slice}
          />
        ) : (
          <>
            <section className="empty-state">
              <h2>No activity in this selection</h2>
              <p>Choose a wider period or clear one of the operational filters.</p>
            </section>
            {showsQuota && current.data.meta.quotaSnapshot ? (
              <QuotaWindows
                snapshot={current.data.meta.quotaSnapshot}
                shareSafe={current.data.meta.shareSafe}
              />
            ) : null}
          </>
        )
      ) : null}
      {!loading && current && showsQuota ? (
        <footer>
          <details>
            <summary>Quota definitions and privacy</summary>
            <QuotaDefinitions />
          </details>
        </footer>
      ) : null}
    </main>
  );
}
