export const DASHBOARD_DATASET_VERSION = 1 as const;
export const DASHBOARD_LAYOUT_VERSION = 1 as const;
export const DASHBOARD_GRID_COLUMNS = 12 as const;
export const DASHBOARD_GRID_ROWS = 64 as const;
export const MAX_DASHBOARD_WIDGETS = 32 as const;
export const MAX_DASHBOARD_LAYOUT_BYTES = 64 * 1024;

export const DASHBOARD_WIDGET_REGISTRY = {
  "headline-metrics": { minWidth: 12, maxWidth: 12, minHeight: 1, maxHeight: 2 },
  activity: { minWidth: 3, maxWidth: 12, minHeight: 1, maxHeight: 4 },
  tools: { minWidth: 3, maxWidth: 12, minHeight: 1, maxHeight: 4 },
  models: { minWidth: 3, maxWidth: 12, minHeight: 1, maxHeight: 4 },
  "turn-performance": { minWidth: 3, maxWidth: 12, minHeight: 1, maxHeight: 4 },
  "workflow-complexity": { minWidth: 3, maxWidth: 12, minHeight: 1, maxHeight: 4 },
  "turn-outcomes": { minWidth: 3, maxWidth: 12, minHeight: 1, maxHeight: 4 },
  "context-pressure": { minWidth: 3, maxWidth: 12, minHeight: 1, maxHeight: 4 },
  "technical-work-items": { minWidth: 3, maxWidth: 12, minHeight: 1, maxHeight: 4 },
  cohorts: { minWidth: 6, maxWidth: 12, minHeight: 1, maxHeight: 6 },
  "data-quality": { minWidth: 3, maxWidth: 12, minHeight: 1, maxHeight: 4 },
  "usage-insights": { minWidth: 6, maxWidth: 12, minHeight: 1, maxHeight: 6 },
  "conversation-explorer": {
    minWidth: 12,
    maxWidth: 12,
    minHeight: 2,
    maxHeight: 8,
  },
  "quota-windows": { minWidth: 6, maxWidth: 12, minHeight: 1, maxHeight: 4 },
} as const;

export type DashboardWidgetType = keyof typeof DASHBOARD_WIDGET_REGISTRY;

export interface DashboardWidgetV1 {
  id: string;
  type: DashboardWidgetType;
  position: { x: number; y: number };
  size: { width: number; height: number };
  config: Record<string, never>;
}

export interface DashboardLayoutV1 {
  version: typeof DASHBOARD_LAYOUT_VERSION;
  columns: typeof DASHBOARD_GRID_COLUMNS;
  widgets: DashboardWidgetV1[];
}

const DEFAULT_WIDGET_TYPES: readonly DashboardWidgetType[] = [
  "headline-metrics",
  "activity",
  "tools",
  "models",
  "turn-performance",
  "workflow-complexity",
  "turn-outcomes",
  "context-pressure",
  "technical-work-items",
  "cohorts",
  "data-quality",
  "usage-insights",
  "conversation-explorer",
  "quota-windows",
];

const FULL_WIDTH_DEFAULTS: ReadonlySet<DashboardWidgetType> = new Set([
  "headline-metrics",
  "activity",
  "cohorts",
  "usage-insights",
  "conversation-explorer",
  "quota-windows",
]);
const DEFAULT_HEIGHTS: Partial<Record<DashboardWidgetType, number>> = {
  "usage-insights": 2,
  "conversation-explorer": 2,
};

/** Pair half-width widgets left to right; full-width widgets take a new row. */
function defaultWidgets(): DashboardWidgetV1[] {
  const widgets: DashboardWidgetV1[] = [];
  let row = 0;
  let leftTaken = false;
  for (const type of DEFAULT_WIDGET_TYPES) {
    const height = DEFAULT_HEIGHTS[type] ?? 1;
    let x = 0;
    let y = row;
    let width = 6;
    if (FULL_WIDTH_DEFAULTS.has(type)) {
      if (leftTaken) {
        // A half-width widget left alone takes the whole row instead of leaving a gap.
        widenLast(widgets);
        row += 1;
        leftTaken = false;
      }
      y = row;
      width = 12;
      row += height;
    } else if (leftTaken) {
      x = 6;
      row += 1;
      leftTaken = false;
    } else {
      leftTaken = true;
    }
    widgets.push({
      id: type,
      type,
      position: { x, y },
      size: { width, height },
      config: {},
    });
  }
  if (leftTaken) widenLast(widgets);
  return widgets;
}

function widenLast(widgets: DashboardWidgetV1[]) {
  const last = widgets.at(-1);
  if (last) last.size = { ...last.size, width: DASHBOARD_GRID_COLUMNS };
}

/** Canonical replacement for the pre-layout dashboard composition. */
export const DEFAULT_DASHBOARD_LAYOUT_V1: DashboardLayoutV1 = {
  version: DASHBOARD_LAYOUT_VERSION,
  columns: DASHBOARD_GRID_COLUMNS,
  widgets: defaultWidgets(),
};

const INSTANCE_SUFFIXES = new Set(
  Array.from({ length: MAX_DASHBOARD_WIDGETS }, (_, index) => String(index + 1)),
);
const LAYOUT_KEYS = ["version", "columns", "widgets"];
const WIDGET_KEYS = ["id", "type", "position", "size", "config"];

function exactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const actual = Object.keys(value).sort();
  return (
    actual.length === keys.length &&
    [...keys].sort().every((key, i) => key === actual[i])
  );
}

function object(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Strictly validate layouts accepted for persistence. */
export function assertDashboardLayoutV1(
  value: unknown,
): asserts value is DashboardLayoutV1 {
  if (!object(value) || !exactKeys(value, LAYOUT_KEYS))
    throw new TypeError("invalid_dashboard_layout");
  if (
    value.version !== DASHBOARD_LAYOUT_VERSION ||
    value.columns !== DASHBOARD_GRID_COLUMNS ||
    !Array.isArray(value.widgets) ||
    value.widgets.length < 1 ||
    value.widgets.length > MAX_DASHBOARD_WIDGETS
  )
    throw new TypeError("invalid_dashboard_layout");
  const ids = new Set<string>();
  for (const candidate of value.widgets) {
    if (!object(candidate) || !exactKeys(candidate, WIDGET_KEYS))
      throw new TypeError("invalid_dashboard_layout");
    const type = candidate.type;
    const limits =
      typeof type === "string" && Object.hasOwn(DASHBOARD_WIDGET_REGISTRY, type)
        ? DASHBOARD_WIDGET_REGISTRY[type as DashboardWidgetType]
        : undefined;
    if (typeof candidate.id !== "string" || ids.has(candidate.id) || !limits)
      throw new TypeError("invalid_dashboard_layout");
    const prefix = `${type}-`;
    if (
      candidate.id !== type &&
      (!candidate.id.startsWith(prefix) ||
        !INSTANCE_SUFFIXES.has(candidate.id.slice(prefix.length)))
    )
      throw new TypeError("invalid_dashboard_layout");
    ids.add(candidate.id);
    if (
      !object(candidate.position) ||
      !exactKeys(candidate.position, ["x", "y"]) ||
      !object(candidate.size) ||
      !exactKeys(candidate.size, ["width", "height"]) ||
      !object(candidate.config) ||
      Object.keys(candidate.config).length !== 0
    )
      throw new TypeError("invalid_dashboard_layout");
    const { x, y } = candidate.position;
    const { width, height } = candidate.size;
    if (
      typeof x !== "number" ||
      typeof y !== "number" ||
      typeof width !== "number" ||
      typeof height !== "number" ||
      ![x, y, width, height].every(Number.isSafeInteger) ||
      x < 0 ||
      y < 0 ||
      width < limits.minWidth ||
      width > limits.maxWidth ||
      height < limits.minHeight ||
      height > limits.maxHeight ||
      x + width > DASHBOARD_GRID_COLUMNS ||
      y + height > DASHBOARD_GRID_ROWS
    )
      throw new TypeError("invalid_dashboard_layout");
  }
  for (let left = 0; left < value.widgets.length; left += 1) {
    for (let right = left + 1; right < value.widgets.length; right += 1) {
      const a = value.widgets[left];
      const b = value.widgets[right];
      if (
        a.position.x < b.position.x + b.size.width &&
        a.position.x + a.size.width > b.position.x &&
        a.position.y < b.position.y + b.size.height &&
        a.position.y + a.size.height > b.position.y
      )
        throw new TypeError("invalid_dashboard_layout");
    }
  }
}

/** Resolve stored layouts after a widget retirement, preserving deterministic order. */
export function resolveDashboardLayoutV1(value: unknown): DashboardLayoutV1 {
  if (
    !object(value) ||
    value.version !== 1 ||
    value.columns !== 12 ||
    !Array.isArray(value.widgets)
  )
    return structuredClone(DEFAULT_DASHBOARD_LAYOUT_V1);
  const known = value.widgets.filter(
    (widget) =>
      object(widget) &&
      typeof widget.type === "string" &&
      Object.hasOwn(DASHBOARD_WIDGET_REGISTRY, widget.type),
  );
  try {
    const candidate = { ...value, widgets: known };
    assertDashboardLayoutV1(candidate);
    return structuredClone(candidate);
  } catch {
    return structuredClone(DEFAULT_DASHBOARD_LAYOUT_V1);
  }
}

/** Return the canonical logical/rendering order implied by grid coordinates. */
export function dashboardLayoutComposition(value: unknown): DashboardWidgetV1[] {
  return [...resolveDashboardLayoutV1(value).widgets].sort(
    (left, right) =>
      left.position.y - right.position.y ||
      left.position.x - right.position.x ||
      left.id.localeCompare(right.id),
  );
}

export type NullableTimestamp = string | null;
export type LocalKey = number;
export type TokenSemantics =
  | "additive"
  | "conversation-aggregate"
  | "context-snapshot"
  | "unavailable";

export interface TokenComposition {
  input_tokens: number;
  cached_input_tokens: number;
  cache_write_input_tokens: number;
  uncached_input_tokens: number;
  output_tokens: number;
  reasoning_output_tokens: number;
  visible_output_tokens: number;
  unattributed_tokens: number;
  total_tokens: number;
}

export const MAX_TOKEN_SERIES_LABEL_BUCKETS = 5 as const;

export type ActivityMetric = "tokens" | "cost" | "turns" | "conversations" | "duration";
export type TokenBreakdownDimension = "provider" | "model";
export type TokenSeriesBucketId =
  | `${TokenBreakdownDimension}:label:${number}`
  | `${TokenBreakdownDimension}:remainder`;

/**
 * One calendar day; unobserved cells distinguish missing coverage from a zero.
 * `values.cost` is absent when the day has calls but none could be priced, and
 * `unpricedCalls` counts the calls a present cost leaves out.
 */
export interface ActivityDay {
  date: string;
  values: Partial<Record<ActivityMetric, number>>;
  observed: boolean;
  unpricedCalls?: number;
}

/** A bounded category in one token-series day. IDs never reuse display labels. */
export interface TokenSeriesBucket {
  id: TokenSeriesBucketId;
  kind: "label" | "remainder";
  label: string;
  value: number;
}

/** Daily token total plus bounded provider and model category projections. */
export interface TokenSeriesPoint {
  date: string;
  total: number;
  providers: TokenSeriesBucket[];
  models: TokenSeriesBucket[];
}

/** Provider-neutral chart output consumed unchanged by online and offline renderers. */
export interface DashboardChartCatalog {
  days: ActivityDay[];
  availableMetrics: ActivityMetric[];
  currentStreak: number;
  longestStreak: number;
  dailyPeakTokens: number | null;
  tokenComposition: Array<[string, number]>;
  tokenSeries: TokenSeriesPoint[];
  availableBreakdowns: TokenBreakdownDimension[];
  rankings: {
    models: Array<[string, number]>;
    providers: Array<[string, number]>;
    projects: Array<[string, number]>;
    tools: Array<[string, number]>;
  };
}

/**
 * Usage insights (G1L-668): correlations and estimates derived only from approved
 * usage metadata. They are not a measure of quality, productivity, or billing.
 * Every threshold below is part of the documented definition (docs/usage.md) and is
 * mirrored by `cli_consumption.insights_report`; `usageInsights` in the
 * analytics package computes them.
 */
export const INSIGHT_LOW_CACHE_MIN_INPUT_TOKENS = 100_000;
/** A session is low-cache when cache reads are below half of its input tokens. */
export const INSIGHT_LOW_CACHE_RATE = 0.5;
export const INSIGHT_FREQUENT_COMPACTIONS = 3;
/** High context pressure: input at or above 4/5 of the context window. */
export const INSIGHT_HIGH_PRESSURE = { numerator: 4, denominator: 5 } as const;
export const INSIGHT_REPEATED_TOOL_RUN = 3;
export const INSIGHT_TREND_WEEKS = 8;
export const MAX_INSIGHT_ROWS = 10;

/** Providers that record one signal, split by presence in the selection. */
export interface InsightCoverage {
  providers: string[];
  unavailableProviders: string[];
}

export interface CacheInsightRow {
  label: string;
  kind: "label" | "remainder";
  inputTokens: number;
  cacheReadTokens: number;
  rate: number | null;
}

export interface CompactionTrendWeek {
  week: string;
  events: number;
  turns: number;
  per100Turns: number | null;
}

export interface UsageInsights {
  cache: InsightCoverage & {
    inputTokens: number;
    cacheReadTokens: number;
    rate: number | null;
    byModel: CacheInsightRow[];
    byProject: CacheInsightRow[];
    eligibleSessions: number;
    lowCacheSessions: number;
  };
  compaction: InsightCoverage & {
    events: number;
    turns: number;
    per100Turns: number | null;
    compactedSessions: number;
    frequentSessions: number;
    trend: CompactionTrendWeek[];
  };
  pressure: InsightCoverage & {
    sampledSessions: number;
    highPressureSessions: number;
    share: number | null;
  };
  aborts: InsightCoverage & {
    closedTurns: number;
    abortedTurns: number;
    rate: number | null;
  };
  workItems: InsightCoverage & {
    finished: number;
    failed: number;
    rate: number | null;
  };
  toolRepeats: InsightCoverage & {
    available: boolean;
    toolTurns: number | null;
    turnsWithRuns: number | null;
    runs: number | null;
    share: number | null;
  };
  delegation: InsightCoverage & {
    totalTokens: number;
    delegatedTokens: number;
    share: number | null;
    delegatedSessions: number;
  };
}

/** The prices behind every estimate of one dataset (ADR 0008). */
export interface DashboardPricing {
  currency: string;
  version: string;
  effectiveDate: string;
  overrideVersion: string | null;
}

const ROUTING_RATE_NAMES = [
  "input",
  "output",
  "cache_read",
  "cache_write",
  "cache_write_1h",
  "reasoning",
] as const;

type RoutingRates = Record<(typeof ROUTING_RATE_NAMES)[number], string | null>;

export interface DashboardRoutingPrice {
  rates: RoutingRates;
  longContext: {
    aboveInputTokens: number;
    rates: RoutingRates | null;
  } | null;
}

export interface RoutingEstimate {
  pricedCalls: number;
  unpricedCalls: number;
  currentCost: number | null;
  simulatedCost: number | null;
  estimatedDifference: number | null;
}

/**
 * Optional, additive cost fields of contract version 1. A `null` or absent estimate
 * means "unavailable" and is never a zero cost.
 */
export interface DashboardConversationCost {
  estimatedCost?: number | null;
  pricedCalls?: number;
  unpricedCalls?: number;
}

export interface DashboardConversation
  extends TokenComposition,
    DashboardConversationCost {
  key: LocalKey;
  provider: string;
  tokenSemantics: TokenSemantics;
  machine: string;
  project: string;
  startedAt: NullableTimestamp;
  endedAt: NullableTimestamp;
  durationSeconds: number | null;
  models: string[];
  turns: number;
  modelCalls: number;
  toolCalls: number;
  compactions: number;
}

export interface DashboardTurn extends TokenComposition {
  key: LocalKey;
  conversationKey: LocalKey;
  startedAt: NullableTimestamp;
  endedAt: NullableTimestamp;
  status: string;
  durationMs: number | null;
  ttftMs: number | null;
  modelCalls: number;
  toolCalls: number;
}

export interface DashboardModelCall extends TokenComposition {
  conversationKey: LocalKey;
  turnKey: LocalKey | null;
  timestamp: NullableTimestamp;
  model: string;
  /** Estimate at public API list prices in `meta.pricing.currency`; null = unpriced. */
  estimatedCost?: number | null;
  /** One-hour portion of cache writes, present only for detailed repricing. */
  routingCacheWrite1h?: number;
}

export interface DashboardToolCall {
  conversationKey: LocalKey;
  turnKey: LocalKey | null;
  sequence: number;
  timestamp: NullableTimestamp;
  tool: string | null;
}

export interface DashboardWorkItem {
  conversationKey: LocalKey;
  turnKey: LocalKey | null;
  kind: string;
  tool: string | null;
  startedAtMs: number | null;
  durationMs: number | null;
  status: string;
}

export interface DashboardContextSample {
  conversationKey: LocalKey;
  turnKey: LocalKey | null;
  timestamp: NullableTimestamp;
  inputTokens: number;
  contextWindowTokens: number;
}

export interface DashboardTurnSetting {
  conversationKey: LocalKey;
  turnKey: LocalKey | null;
  model: string | null;
  effort: string | null;
  mode: string | null;
  tier: string | null;
  contextWindowTokens: number | null;
}

export interface DashboardCompaction {
  conversationKey: LocalKey;
  turnKey: LocalKey | null;
  timestamp: NullableTimestamp;
}

export interface DashboardSubagent {
  conversationKey: LocalKey | null;
  childConversationKey: LocalKey | null;
  provider: string;
  machine: string;
  status: string;
  createdAtMs: number | null;
  updatedAtMs: number | null;
  role: string;
  tokens: number | null;
}

export interface DashboardIngestionRun {
  provider: string;
  ingestedAt: NullableTimestamp;
  received: number;
  written: number;
  skipped: number;
  malformed: number;
  duplicates: number;
}

export const USAGE_SIGNAL_NAMES = [
  "cache",
  "compaction",
  "aborts",
  "workItems",
  "delegation",
] as const;

export const INSIGHT_SIGNAL_NAMES = [
  ...USAGE_SIGNAL_NAMES,
  "pressure",
  "toolRuns",
] as const;

export type DashboardUsageSignalCapabilities = Record<
  (typeof USAGE_SIGNAL_NAMES)[number],
  string[]
>;
export type InsightSignalName = (typeof INSIGHT_SIGNAL_NAMES)[number];
export type DashboardInsightSignals = Record<InsightSignalName, string[]>;

export interface DashboardQuotaRow {
  provider: string;
  machine: string | null;
  kind: "observed" | "heuristic";
  window: "primary" | "secondary" | null;
  windowMinutes: number;
  startedAt: string;
  endsAt: string;
  usedPercent: number | null;
  tokensPerMinute: number | null;
  projectedExhaustionAt: string | null;
}

export interface DashboardQuotaSnapshot {
  asOf: string;
  truncated: boolean;
  rows: DashboardQuotaRow[];
  scanLimited?: true;
}

export interface DashboardDatasetV1 {
  contractVersion: typeof DASHBOARD_DATASET_VERSION;
  meta: {
    shareSafe: boolean;
    exportWindow?: { since: NullableTimestamp; until: NullableTimestamp };
    pricing?: DashboardPricing;
    /** Rates per million tokens for public targets and observed detailed labels. */
    routingPrices?: Record<string, DashboardRoutingPrice>;
    /** Model filter of the query that produced the dataset (aliases if share-safe). */
    selectedModels?: string[];
    /** Coverage for older v1 consumers. Pressure and tool runs use stored evidence. */
    insightSignals?: DashboardInsightSignals;
    /** Selected providers that declare support for each adapter usage signal. */
    usageSignalCapabilities?: DashboardUsageSignalCapabilities;
    /** A detailed-only snapshot at the report cutoff, with up to 100 active rows. */
    quotaSnapshot?: DashboardQuotaSnapshot;
  };
  conversations: DashboardConversation[];
  turns: DashboardTurn[];
  modelCalls: DashboardModelCall[];
  toolCalls: DashboardToolCall[];
  workItems: DashboardWorkItem[];
  contextSamples: DashboardContextSample[];
  turnSettings: DashboardTurnSetting[];
  compactions: DashboardCompaction[];
  subagents: DashboardSubagent[];
  ingestionRuns: DashboardIngestionRun[];
  window?: { since: NullableTimestamp; until: NullableTimestamp };
  profile?: "detailed" | "share-safe";
  filters?: {
    providers: string[];
    machines: string[];
    projects: string[];
    models: string[];
  };
}

const DATASET_SECTIONS = [
  "conversations",
  "turns",
  "modelCalls",
  "toolCalls",
  "workItems",
  "contextSamples",
  "turnSettings",
  "compactions",
  "subagents",
  "ingestionRuns",
] as const;

const PRICING_KEYS = ["currency", "version", "effectiveDate", "overrideVersion"];
const PRICING_VERSION = /^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$/;
// Local overrides are limited to 256 KiB before parsing. Scientific notation can
// add an exponent and decimal point when Python serializes an individual rate.
const MAX_ROUTING_RATE_LENGTH = 256 * 1024 + 32;

function validCost(value: unknown): boolean {
  return (
    value === undefined ||
    value === null ||
    (typeof value === "number" && Number.isFinite(value) && value >= 0)
  );
}

function validCount(value: unknown): boolean {
  return value === undefined || (Number.isSafeInteger(value) && Number(value) >= 0);
}

/** Validate optional pricing metadata; every rendered value is a closed format. */
function validSelectedModels(value: unknown): boolean {
  return (
    value === undefined ||
    (Array.isArray(value) && value.every((model) => typeof model === "string"))
  );
}

function validInsightSignals(value: unknown, names: readonly string[]): boolean {
  return (
    value === undefined ||
    (object(value) &&
      exactKeys(value, names) &&
      names.every((name) => {
        const providers = value[name];
        return (
          Array.isArray(providers) &&
          providers.every((provider) => typeof provider === "string")
        );
      }))
  );
}

function validPricing(value: unknown): boolean {
  if (value === undefined) return true;
  if (!object(value) || !exactKeys(value, PRICING_KEYS)) return false;
  return (
    typeof value.currency === "string" &&
    /^[A-Z]{3}$/.test(value.currency) &&
    typeof value.version === "string" &&
    PRICING_VERSION.test(value.version) &&
    typeof value.effectiveDate === "string" &&
    /^\d{4}-\d{2}-\d{2}$/.test(value.effectiveDate) &&
    (value.overrideVersion === null ||
      (typeof value.overrideVersion === "string" &&
        PRICING_VERSION.test(value.overrideVersion)))
  );
}

function validRoutingRates(value: unknown): boolean {
  return (
    object(value) &&
    exactKeys(value, ROUTING_RATE_NAMES) &&
    ROUTING_RATE_NAMES.every((key) => {
      const rate = value[key];
      return (
        (rate === null && key !== "input" && key !== "output") || validRoutingRate(rate)
      );
    })
  );
}

function validRoutingRate(value: unknown): boolean {
  if (typeof value !== "string" || value.length > MAX_ROUTING_RATE_LENGTH) return false;
  const match = /^(\d{1,6})(?:\.(\d+))?(?:E([+-]?\d{1,19}))?$/.exec(value);
  if (!match) return false;
  const [, whole = "", fraction = "", exponent = "0"] = match;
  const digits = (whole + fraction).replace(/^0+/, "");
  const magnitude = digits.length - fraction.length + Number(exponent);
  return !digits || magnitude < 6 || (magnitude === 6 && /^10*$/.test(digits));
}

function validRoutingPrices(value: unknown): boolean {
  return (
    value === undefined ||
    (object(value) &&
      Object.values(value).every(
        (price) =>
          object(price) &&
          exactKeys(price, ["rates", "longContext"]) &&
          validRoutingRates(price.rates) &&
          (price.longContext === null ||
            (object(price.longContext) &&
              exactKeys(price.longContext, ["aboveInputTokens", "rates"]) &&
              Number.isInteger(price.longContext.aboveInputTokens) &&
              Number(price.longContext.aboveInputTokens) > 0 &&
              Number(price.longContext.aboveInputTokens) <= 1_000_000_000 &&
              (price.longContext.rates === null ||
                validRoutingRates(price.longContext.rates)))),
      ))
  );
}

const QUOTA_ROW_KEYS = [
  "provider",
  "machine",
  "kind",
  "window",
  "windowMinutes",
  "startedAt",
  "endsAt",
  "usedPercent",
  "tokensPerMinute",
  "projectedExhaustionAt",
];
const QUOTA_TIMESTAMP = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}\+00:00$/;

function quotaTimestamp(value: unknown): value is string {
  return (
    typeof value === "string" &&
    QUOTA_TIMESTAMP.test(value) &&
    Number.isFinite(Date.parse(value)) &&
    new Date(value).toISOString().slice(0, 23) === value.slice(0, 23)
  );
}

function validQuotaSnapshot(value: unknown, shareSafe: boolean): boolean {
  if (value === undefined) return true;
  if (
    shareSafe ||
    !object(value) ||
    !quotaTimestamp(value.asOf) ||
    typeof value.truncated !== "boolean" ||
    !Array.isArray(value.rows)
  ) {
    return false;
  }
  if (value.scanLimited === true) {
    return (
      exactKeys(value, ["asOf", "truncated", "rows", "scanLimited"]) &&
      !value.truncated &&
      value.rows.length === 0
    );
  }
  if (
    !exactKeys(value, ["asOf", "truncated", "rows"]) ||
    value.rows.length < 1 ||
    value.rows.length > 100
  ) {
    return false;
  }
  const asOf = value.asOf;
  return value.rows.every((row: unknown) => {
    if (
      !object(row) ||
      !exactKeys(row, QUOTA_ROW_KEYS) ||
      typeof row.provider !== "string" ||
      (row.machine !== null && typeof row.machine !== "string") ||
      !quotaTimestamp(row.startedAt) ||
      !quotaTimestamp(row.endsAt) ||
      row.startedAt > asOf ||
      row.endsAt <= asOf ||
      typeof row.windowMinutes !== "number" ||
      !Number.isInteger(row.windowMinutes) ||
      row.windowMinutes < 1 ||
      row.windowMinutes > 527_040 ||
      (row.tokensPerMinute !== null &&
        (typeof row.tokensPerMinute !== "number" ||
          !Number.isFinite(row.tokensPerMinute) ||
          row.tokensPerMinute < 0))
    ) {
      return false;
    }
    if (row.kind === "heuristic") {
      return (
        row.windowMinutes === 300 &&
        row.window === null &&
        row.usedPercent === null &&
        row.projectedExhaustionAt === null
      );
    }
    return (
      row.kind === "observed" &&
      (row.window === "primary" || row.window === "secondary") &&
      typeof row.usedPercent === "number" &&
      Number.isFinite(row.usedPercent) &&
      row.usedPercent >= 0 &&
      row.usedPercent <= 100 &&
      (row.projectedExhaustionAt === null ||
        (quotaTimestamp(row.projectedExhaustionAt) &&
          row.projectedExhaustionAt >= row.startedAt &&
          row.projectedExhaustionAt < row.endsAt))
    );
  });
}

/** Fail closed before analytics consume an unknown or incomplete contract. */
export function assertDashboardDatasetV1(
  value: unknown,
): asserts value is DashboardDatasetV1 {
  if (typeof value !== "object" || value === null) {
    throw new TypeError("invalid_dashboard_dataset");
  }
  const candidate = value as Record<string, unknown>;
  const meta = candidate.meta;
  if (
    candidate.contractVersion !== DASHBOARD_DATASET_VERSION ||
    !object(meta) ||
    typeof meta.shareSafe !== "boolean" ||
    !validRoutingPrices(meta.routingPrices) ||
    (meta.shareSafe && meta.routingPrices !== undefined) ||
    !validQuotaSnapshot(meta.quotaSnapshot, meta.shareSafe) ||
    !validPricing(meta.pricing) ||
    !validSelectedModels(meta.selectedModels) ||
    !validInsightSignals(meta.insightSignals, INSIGHT_SIGNAL_NAMES) ||
    !validInsightSignals(meta.usageSignalCapabilities, USAGE_SIGNAL_NAMES) ||
    DATASET_SECTIONS.some((section) => !Array.isArray(candidate[section]))
  ) {
    throw new TypeError("invalid_dashboard_dataset");
  }
  const invalidCall = (candidate.modelCalls as unknown[]).some(
    (call) =>
      !object(call) ||
      !validCost(call.estimatedCost) ||
      (call.routingCacheWrite1h !== undefined &&
        (meta.routingPrices === undefined ||
          !Number.isInteger(call.routingCacheWrite1h) ||
          Number(call.routingCacheWrite1h) < 0 ||
          typeof call.cache_write_input_tokens !== "number" ||
          Number(call.routingCacheWrite1h) > call.cache_write_input_tokens)),
  );
  const invalidConversation = (candidate.conversations as unknown[]).some(
    (conversation) =>
      !object(conversation) ||
      !validCost(conversation.estimatedCost) ||
      !validCount(conversation.pricedCalls) ||
      !validCount(conversation.unpricedCalls),
  );
  if (invalidCall || invalidConversation) {
    throw new TypeError("invalid_dashboard_dataset");
  }
}
