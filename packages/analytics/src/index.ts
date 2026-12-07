import {
  type ActivityDay,
  type ActivityMetric,
  assertDashboardDatasetV1,
  type CacheInsightRow,
  type DashboardChartCatalog,
  type DashboardCompaction,
  type DashboardContextSample,
  type DashboardConversation,
  type DashboardDatasetV1,
  type DashboardModelCall,
  type DashboardPricing,
  type DashboardSubagent,
  type DashboardToolCall,
  type DashboardTurn,
  type DashboardTurnSetting,
  type DashboardWorkItem,
  INSIGHT_FREQUENT_COMPACTIONS,
  INSIGHT_HIGH_PRESSURE,
  INSIGHT_LOW_CACHE_MIN_INPUT_TOKENS,
  INSIGHT_LOW_CACHE_RATE,
  INSIGHT_REPEATED_TOOL_RUN,
  INSIGHT_TREND_WEEKS,
  type InsightCoverage,
  type InsightSignalName,
  MAX_INSIGHT_ROWS,
  MAX_TOKEN_SERIES_LABEL_BUCKETS,
  type TokenBreakdownDimension,
  type TokenSeriesBucket,
  USAGE_SIGNAL_NAMES,
  type UsageInsights,
} from "@cli-consumption/contracts";
import { simulateRouting } from "./routing";

export {
  type CacheInsightRow,
  INSIGHT_FREQUENT_COMPACTIONS,
  INSIGHT_HIGH_PRESSURE,
  INSIGHT_LOW_CACHE_MIN_INPUT_TOKENS,
  INSIGHT_LOW_CACHE_RATE,
  INSIGHT_REPEATED_TOOL_RUN,
  INSIGHT_TREND_WEEKS,
  type InsightCoverage,
  MAX_INSIGHT_ROWS,
  type UsageInsights,
} from "@cli-consumption/contracts";

export interface DashboardRange {
  start: Date | null;
  end: Date;
  previous: { start: Date; end: Date } | null;
  /** End of the latest activity day before the range is clipped to the export. */
  activityDayEnd?: Date;
  allHistory?: boolean;
  /**
   * The chosen period does not overlap the exported data: `start` is after `end`,
   * so the range selects nothing and has no previous period.
   */
  outside?: boolean;
}

type CacheCoverage = { coverage: number | null; partial: boolean };
type CacheRow = CacheInsightRow & CacheCoverage;

export interface DashboardFilters {
  provider: string;
  machine: string;
  project: string;
  model: string;
  range: DashboardRange | null;
}

export interface DashboardSlice {
  conversations: DashboardConversation[];
  turns: DashboardTurn[];
  calls: DashboardModelCall[];
  tools: DashboardToolCall[];
  work: DashboardWorkItem[];
  contexts: DashboardContextSample[];
  settings: DashboardTurnSetting[];
  compactions: DashboardCompaction[];
  subagents: DashboardSubagent[];
}

export const ACTIVITY_CALENDAR_DAYS = 364;
export const MAX_COST_BREAKDOWN_ROWS = 10;

/**
 * Estimated cost of a set of calls at public API list prices (ADR 0008). `amount`
 * sums the priced calls only and is null when none could be priced: an unpriced
 * call is never a zero cost. `partial` marks a sum that leaves unpriced calls out.
 */
export interface CostSummary {
  amount: number | null;
  pricedCalls: number;
  unpricedCalls: number;
  partial: boolean;
}

export type CostDimension = "provider" | "project" | "model";

export interface CostBreakdownRow extends CostSummary {
  label: string;
  kind: "label" | "remainder";
}

const COST_REMAINDER_LABELS: Record<CostDimension, string> = {
  provider: "Other providers",
  project: "Other projects",
  model: "Other models",
};

/** Compare strings by UTF-16 code units, independent of host locale and ICU data. */
function compareCodeUnits(left: string, right: string): number {
  return left < right ? -1 : left > right ? 1 : 0;
}

/** Sub-millisecond digits discarded by Date.parse, from a report timestamp. */
function timestampRemainder(value: string | null | undefined): number {
  const digits = /\.\d{3}(\d{1,3})(?:Z|[+-]\d{2}:\d{2})$/i.exec(value ?? "")?.[1];
  return digits ? Number(digits.padEnd(3, "0")) : 0;
}

type ComparisonPreference = "higher" | "lower" | "neutral";
type CohortDimension =
  | "project"
  | "model"
  | "effort"
  | "mode"
  | "delegation"
  | "compaction";

/**
 * Build the pure calculation contract used by the self-contained dashboard.
 * The input is the already-minimized dashboard payload; no I/O is performed.
 */
export function createDashboardCalculations(input: unknown) {
  assertDashboardDatasetV1(input);
  const data: DashboardDatasetV1 = input;
  const conversationByKey: Record<number, DashboardConversation> = Object.fromEntries(
    data.conversations.map((conversation) => [conversation.key, conversation]),
  );
  const turnStartByKey = new Map(data.turns.map((turn) => [turn.key, turn.startedAt]));
  const settingByTurn: Record<number, DashboardTurnSetting> = Object.fromEntries(
    data.turnSettings
      .filter((setting) => setting.turnKey !== null)
      .map((setting) => [setting.turnKey, setting]),
  );

  const validDate = (value: string | null | undefined): value is string =>
    typeof value === "string" && value.length > 0 && Number.isFinite(Date.parse(value));
  const callTimestamp = (call: DashboardModelCall) =>
    call.timestamp ?? (call.turnKey === null ? null : turnStartByKey.get(call.turnKey));
  const exportSince = data.meta.exportWindow?.since;
  const exportUntil = data.meta.exportWindow?.until;
  const exportStart = validDate(exportSince) ? new Date(exportSince) : null;
  const exclusiveEnd = validDate(exportUntil) ? new Date(exportUntil) : null;
  const sinceRemainder = exportStart ? timestampRemainder(exportSince) : 0;
  const untilRemainder = exclusiveEnd ? timestampRemainder(exportUntil) : 0;
  const exportEnd = exclusiveEnd
    ? new Date(exclusiveEnd.getTime() - (untilRemainder ? 0 : 1))
    : null;
  const day = (value: string | null | undefined) =>
    validDate(value) ? new Date(value).toISOString().slice(0, 10) : "unknown";
  const total = (rows: readonly object[], key: string) =>
    rows.reduce(
      (sum, row) =>
        sum + (Number((row as unknown as Record<string, unknown>)[key]) || 0),
      0,
    );
  const ratio = (numerator: number, denominator: number) =>
    denominator ? (100 * numerator) / denominator : null;
  /** Split token counters into the ring's mutually exclusive parts (ADR 0006). */
  const tokenParts = (rows: readonly object[]): Array<[string, number]> => {
    const parts: Array<[string, number]> = [
      [
        "Input",
        total(rows, "uncached_input_tokens") + total(rows, "cache_write_input_tokens"),
      ],
      ["Cache", total(rows, "cached_input_tokens")],
      ["Visible output", total(rows, "visible_output_tokens")],
      ["Reasoning", total(rows, "reasoning_output_tokens")],
    ];
    const unattributed = total(rows, "unattributed_tokens");
    return unattributed > 0 ? [...parts, ["Unattributed", unattributed]] : parts;
  };
  const pricing: DashboardPricing | null = data.meta.pricing ?? null;
  const routingPrices = data.meta.routingPrices;

  function routingScenario(slice: DashboardSlice) {
    if (!routingPrices || !pricing) return null;
    return {
      currency: pricing.currency,
      sourceModels: [...new Set(slice.calls.map((call) => call.model))].sort(
        compareCodeUnits,
      ),
      targetModels: Object.keys(routingPrices).sort(compareCodeUnits),
      estimate(source: string, target: string, percentage: number) {
        return simulateRouting(
          slice.calls,
          source,
          Object.hasOwn(routingPrices, source) ? routingPrices[source] : undefined,
          Object.hasOwn(routingPrices, target) ? routingPrices[target] : undefined,
          percentage,
        );
      },
    };
  }

  /** Return one call's estimate, or null when it is unpriced or has no pricing. */
  function callCost(call: DashboardModelCall): number | null {
    const value = call.estimatedCost;
    return pricing !== null &&
      typeof value === "number" &&
      Number.isFinite(value) &&
      value >= 0
      ? value
      : null;
  }

  /** Sum priced calls; unpriced calls are counted and flag the sum as partial. */
  function costSummary(calls: readonly DashboardModelCall[]): CostSummary {
    let amount = 0;
    let pricedCalls = 0;
    let unpricedCalls = 0;
    for (const call of calls) {
      const cost = callCost(call);
      if (cost === null) unpricedCalls += 1;
      else {
        amount += cost;
        pricedCalls += 1;
      }
    }
    return {
      amount: pricedCalls ? amount : null,
      pricedCalls,
      unpricedCalls,
      partial: pricedCalls > 0 && unpricedCalls > 0,
    };
  }

  /** Label one call by provider, project, or model, as the terminal report does. */
  function costLabel(call: DashboardModelCall, dimension: CostDimension) {
    if (dimension === "model") return call.model || "unknown";
    const conversation = conversationByKey[call.conversationKey];
    return (
      (dimension === "provider" ? conversation?.provider : conversation?.project) ||
      "unknown"
    );
  }

  /**
   * Break the slice's estimated cost down by one dimension. Rows are ordered by
   * priced amount, unpriced-only rows last, and bounded with a remainder row.
   */
  function costBreakdown(
    slice: DashboardSlice,
    dimension: CostDimension,
    limit: number = MAX_COST_BREAKDOWN_ROWS,
  ): CostBreakdownRow[] {
    const groups = new Map<string, DashboardModelCall[]>();
    for (const call of slice.calls) {
      const label = costLabel(call, dimension);
      const calls = groups.get(label) ?? [];
      calls.push(call);
      groups.set(label, calls);
    }
    const rows = [...groups].map(
      ([label, calls]): CostBreakdownRow => ({
        label,
        kind: "label",
        ...costSummary(calls),
      }),
    );
    rows.sort(
      (left, right) =>
        (right.amount ?? -1) - (left.amount ?? -1) ||
        right.unpricedCalls - left.unpricedCalls ||
        compareCodeUnits(left.label, right.label),
    );
    if (rows.length <= limit) return rows;
    const kept = rows.slice(0, Math.max(0, limit - 1));
    const rest = new Set(rows.slice(kept.length).map((row) => row.label));
    return [
      ...kept,
      {
        label: COST_REMAINDER_LABELS[dimension],
        kind: "remainder",
        ...costSummary(
          slice.calls.filter((call) => rest.has(costLabel(call, dimension))),
        ),
      },
    ];
  }

  /** Return a linearly interpolated percentile, or null without measurements. */
  function percentile(values: readonly unknown[], probability: number) {
    const sorted = values
      .map(Number)
      .filter(Number.isFinite)
      .sort((left, right) => left - right);
    if (!sorted.length) return null;
    const index = (sorted.length - 1) * probability;
    const lower = Math.floor(index);
    const upper = Math.ceil(index);
    const lowerValue = sorted[lower];
    const upperValue = sorted[upper];
    if (lowerValue === undefined || upperValue === undefined) return null;
    return lowerValue + (upperValue - lowerValue) * (index - lower);
  }

  /**
   * Resolve an inclusive UTC display range and an equally sized previous range.
   * Custom dates are YYYY-MM-DD strings; the export window remains authoritative.
   */
  function rangeFor(
    period: string,
    custom: { from?: string; to?: string } = {},
  ): DashboardRange | null {
    const timestampValues = [
      ...data.conversations.map((conversation) => conversation.startedAt),
      ...data.conversations.map((conversation) => conversation.endedAt),
      ...data.turns.map((turn) => turn.startedAt),
      ...data.turns.map((turn) => turn.endedAt),
      ...data.modelCalls.map((call) => call.timestamp),
      ...data.toolCalls.map((call) => call.timestamp),
      ...data.contextSamples.map((sample) => sample.timestamp),
      ...data.compactions.map((compaction) => compaction.timestamp),
      ...data.ingestionRuns.map((run) => run.ingestedAt),
    ];
    const dates = timestampValues.filter(validDate).map(Date.parse);
    const addEpoch = (value: number | null | undefined) => {
      if (value === null || value === undefined) return;
      const epoch = Number(value);
      if (Number.isFinite(epoch)) dates.push(epoch);
    };
    data.workItems.forEach((item) => {
      addEpoch(item.startedAtMs);
    });
    data.subagents.forEach((subagent) => {
      addEpoch(subagent.createdAtMs);
    });
    if (!dates.length && period !== "all" && period !== "custom") return null;

    const customStart =
      period === "custom" && custom.from ? new Date(`${custom.from}T00:00:00Z`) : null;
    const customEnd =
      period === "custom" && custom.to ? new Date(`${custom.to}T23:59:59.999Z`) : null;
    const latest = dates.length
      ? dates.reduce((maximum, value) => Math.max(maximum, value), -Infinity)
      : (customEnd ?? exportEnd ?? customStart ?? exportStart)?.getTime();
    if (latest === undefined) return null;
    const activityDayEnd = new Date(latest);
    activityDayEnd.setUTCHours(23, 59, 59, 999);
    let maximum = activityDayEnd;
    if (exportEnd && exportEnd < maximum) maximum = exportEnd;
    if (exportStart && maximum < exportStart) maximum = exportStart;

    let start = period === "all" ? exportStart : null;
    let end = maximum;
    if (period === "custom") {
      start = customStart ?? exportStart;
      // An open end runs to the export's declared end, which the export covers
      // even after its latest activity, and to the latest activity otherwise.
      end = customEnd ?? exportEnd ?? maximum;
    } else if (period !== "all") {
      start = new Date(maximum);
      start.setUTCDate(start.getUTCDate() - Number(period) + 1);
      start.setUTCHours(0, 0, 0, 0);
    }
    if (exportStart && (!start || start < exportStart)) start = exportStart;
    if (exportEnd && end > exportEnd) end = exportEnd;
    const selection = { start, end, activityDayEnd };
    if (!start) {
      return {
        ...selection,
        previous: null,
        allHistory: period === "all" && !exportEnd,
      };
    }

    // A chosen period wholly outside the export clamps to an inverted range: it
    // selects nothing, and is never shown as a one-day period.
    if (start > end) return { ...selection, previous: null, outside: true };
    const width = end.getTime() - start.getTime();
    const previous = {
      start: new Date(start.getTime() - width - 1),
      end: new Date(start.getTime() - 1),
    };
    return {
      ...selection,
      previous: exportStart && previous.start < exportStart ? null : previous,
    };
  }

  /** Test an ISO timestamp against the inclusive analytical range. */
  function inRange(value: string | null | undefined, range: DashboardRange | null) {
    if (range?.outside) return false;
    if (!range || !validDate(value)) return !range?.start;
    const time = Date.parse(value);
    // The range uses millisecond display dates. Resolve equal milliseconds at
    // an export boundary against the exact inclusive start and exclusive end.
    if (time === exportStart?.getTime() && timestampRemainder(value) < sinceRemainder) {
      return false;
    }
    if (
      time === exclusiveEnd?.getTime() &&
      timestampRemainder(value) >= untilRemainder
    ) {
      return false;
    }
    return (
      (!range.start || time >= range.start.getTime()) && time <= range.end.getTime()
    );
  }

  /** Test an epoch-millisecond timestamp against the inclusive analytical range. */
  function inEpochRange(
    value: number | null | undefined,
    range: DashboardRange | null,
  ) {
    if (range?.outside) return false;
    if (value === null || value === undefined) return !range?.start;
    const time = Number(value);
    return (
      (!range?.start || time >= range.start.getTime()) &&
      (!range || time <= range.end.getTime())
    );
  }

  /** Retain conversations whose known interval intersects the requested range. */
  function conversationInRange(
    conversation: DashboardConversation,
    range: DashboardRange | null,
  ) {
    if (!range) return true;
    // A period outside the export selects nothing, not even an open conversation.
    if (range.outside) return false;
    if (!validDate(conversation.startedAt) && !validDate(conversation.endedAt)) {
      return false;
    }
    const start = validDate(conversation.startedAt)
      ? Date.parse(conversation.startedAt)
      : -Infinity;
    const end = validDate(conversation.endedAt)
      ? Date.parse(conversation.endedAt)
      : Infinity;
    return (
      (!range.start || end >= range.start.getTime()) && start <= range.end.getTime()
    );
  }

  /** Select the complete, related dashboard rows matching filters and range. */
  function selectSlice(
    filters: DashboardFilters,
    range: DashboardRange | null = filters.range,
  ): DashboardSlice {
    const base = data.conversations.filter(
      (conversation) =>
        (!filters.provider || conversation.provider === filters.provider) &&
        (!filters.machine || conversation.machine === filters.machine) &&
        (!filters.project || conversation.project === filters.project) &&
        (!filters.model || conversation.models.includes(filters.model)),
    );
    const keys = new Set(base.map((conversation) => conversation.key));
    const allHistory = !range || range.allHistory;
    const callInRange = (call: DashboardModelCall, timestamp = callTimestamp(call)) => {
      const conversation = conversationByKey[call.conversationKey];
      const semantics = conversation?.tokenSemantics;
      if (semantics === "conversation-aggregate" || semantics === "context-snapshot") {
        return conversation !== undefined && conversationInRange(conversation, range);
      }
      return validDate(timestamp) && inRange(timestamp, range);
    };
    const calls = data.modelCalls.filter((call) => {
      if (
        !keys.has(call.conversationKey) ||
        (filters.model && call.model !== filters.model)
      ) {
        return false;
      }
      return allHistory || callInRange(call);
    });
    const modelTurns = filters.model
      ? new Set(
          calls
            .filter((call) => callInRange(call, call.timestamp))
            .map((call) => call.turnKey)
            .filter((key) => key !== null),
        )
      : null;
    const turns = data.turns.filter(
      (turn) =>
        keys.has(turn.conversationKey) &&
        inRange(turn.startedAt, range) &&
        (!modelTurns || modelTurns.has(turn.key)),
    );
    const allowedTurns = new Set(turns.map((turn) => turn.key));
    const tools = data.toolCalls.filter(
      (tool) =>
        keys.has(tool.conversationKey) &&
        inRange(tool.timestamp, range) &&
        (!filters.model || (tool.turnKey !== null && allowedTurns.has(tool.turnKey))),
    );
    const work = data.workItems.filter(
      (item) =>
        keys.has(item.conversationKey) &&
        (!filters.model || (item.turnKey !== null && allowedTurns.has(item.turnKey))) &&
        inEpochRange(item.startedAtMs, range),
    );
    const contexts = data.contextSamples.filter(
      (sample) =>
        keys.has(sample.conversationKey) &&
        inRange(sample.timestamp, range) &&
        (!filters.model ||
          (sample.turnKey !== null && allowedTurns.has(sample.turnKey))),
    );
    const settings = data.turnSettings.filter(
      (setting) =>
        keys.has(setting.conversationKey) &&
        setting.turnKey !== null &&
        allowedTurns.has(setting.turnKey),
    );
    const compactions = data.compactions.filter(
      (compaction) =>
        keys.has(compaction.conversationKey) &&
        inRange(compaction.timestamp, range) &&
        (!filters.model ||
          (compaction.turnKey !== null && allowedTurns.has(compaction.turnKey))),
    );
    const activeConversationKeys = new Set([
      ...turns.map((turn) => turn.conversationKey),
      ...calls.map((call) => call.conversationKey),
      ...tools.map((tool) => tool.conversationKey),
    ]);
    const callConversationKeys = new Set(calls.map((call) => call.conversationKey));
    const conversations = base.filter(
      (conversation) =>
        (conversationInRange(conversation, range) ||
          activeConversationKeys.has(conversation.key)) &&
        (!filters.model || callConversationKeys.has(conversation.key)),
    );
    const activeKeys = new Set(conversations.map((conversation) => conversation.key));
    const subagents = data.subagents.filter(
      (subagent) =>
        subagent.conversationKey !== null &&
        activeKeys.has(subagent.conversationKey) &&
        inEpochRange(subagent.createdAtMs, range),
    );
    return {
      conversations,
      turns,
      calls,
      tools,
      work,
      contexts,
      settings,
      compactions,
      subagents,
    };
  }

  /** Merge overlapping per-machine turn intervals into honest active time. */
  function activeTime(turns: readonly DashboardTurn[]) {
    if (data.meta.shareSafe) {
      return {
        milliseconds: total(turns, "durationMs"),
        timedTurns: turns.filter((turn) => turn.durationMs !== null).length,
      };
    }
    const groups: Record<string, Array<[number, number]>> = {};
    let timedTurns = 0;
    turns.forEach((turn) => {
      const conversation = conversationByKey[turn.conversationKey];
      if (!conversation || !validDate(turn.startedAt) || !validDate(turn.endedAt)) {
        return;
      }
      const start = Date.parse(turn.startedAt);
      const end = Date.parse(turn.endedAt);
      if (end < start) return;
      const intervals = groups[conversation.machine] ?? [];
      intervals.push([start, end]);
      timedTurns++;
      groups[conversation.machine] = intervals;
    });
    let sum = 0;
    Object.values(groups).forEach((intervals) => {
      intervals.sort((left, right) => left[0] - right[0]);
      let current: [number, number] | null = null;
      intervals.forEach(([start, end]) => {
        if (!current) current = [start, end];
        else if (start <= current[1]) current[1] = Math.max(current[1], end);
        else {
          sum += current[1] - current[0];
          current = [start, end];
        }
      });
      if (current) sum += current[1] - current[0];
    });
    return { milliseconds: sum, timedTurns };
  }

  /** Return peak per-machine turn concurrency when detailed timing is allowed. */
  function maxConcurrent(turns: readonly DashboardTurn[]) {
    if (data.meta.shareSafe) return null;
    const byMachine: Record<string, Array<[number, number]>> = {};
    turns.forEach((turn) => {
      const conversation = conversationByKey[turn.conversationKey];
      if (!conversation || !validDate(turn.startedAt) || !validDate(turn.endedAt)) {
        return;
      }
      const points = byMachine[conversation.machine] ?? [];
      points.push([Date.parse(turn.startedAt), 1], [Date.parse(turn.endedAt), -1]);
      byMachine[conversation.machine] = points;
    });
    let peak = 0;
    Object.values(byMachine).forEach((points) => {
      points.sort((left, right) => left[0] - right[0] || left[1] - right[1]);
      let active = 0;
      points.forEach(([, change]) => {
        active += change;
        peak = Math.max(peak, active);
      });
    });
    return peak;
  }

  /** Select measured tokens from the calls in the slice, including open turns. */
  function semanticTokenCalls(slice: DashboardSlice) {
    return slice.calls.filter((call) => measuredSemantics(call.conversationKey));
  }

  /** Select a stable global bucket plan once for the complete visible series. */
  function tokenBucketPlan(
    dimension: TokenBreakdownDimension,
    totals: ReadonlyMap<string, number>,
  ): Array<Omit<TokenSeriesBucket, "value">> {
    const leaders = [...totals]
      .sort((left, right) => right[1] - left[1] || compareCodeUnits(left[0], right[0]))
      .slice(0, MAX_TOKEN_SERIES_LABEL_BUCKETS)
      .map(([label]) => label);
    const buckets: Array<Omit<TokenSeriesBucket, "value">> = leaders.map(
      (label, index) => ({
        id: `${dimension}:label:${index}`,
        kind: "label",
        label,
      }),
    );
    if (totals.size > MAX_TOKEN_SERIES_LABEL_BUCKETS)
      buckets.push({
        id: `${dimension}:remainder`,
        kind: "remainder",
        label: dimension === "provider" ? "Other providers" : "Other models",
      });
    return buckets;
  }

  /** Populate one day's values using a precomputed bounded global bucket plan. */
  function materializeTokenBuckets(
    plan: ReadonlyArray<Omit<TokenSeriesBucket, "value">>,
    daily: ReadonlyMap<string, number>,
  ): TokenSeriesBucket[] {
    const leaders = new Set(
      plan.filter((bucket) => bucket.kind === "label").map((bucket) => bucket.label),
    );
    return plan.map((bucket) => ({
      ...bucket,
      value:
        bucket.kind === "label"
          ? (daily.get(bucket.label) ?? 0)
          : [...daily].reduce(
              (sum, [label, value]) => sum + (leaders.has(label) ? 0 : value),
              0,
            ),
    }));
  }

  /**
   * Build the bounded, provider-neutral chart data shared by online and offline UIs.
   * Calendar boundaries and bucketing are UTC. Aggregate/context-snapshot token
   * counters deliberately do not enter a time series because they have no honest
   * per-day attribution.
   */
  function chartCatalog(
    slice: DashboardSlice,
    range: DashboardRange | null,
  ): DashboardChartCatalog {
    const selectedEnd =
      range?.end ??
      (() => {
        // A reduce, not Math.max(...array): large selections exceed the argument limit.
        const latest = slice.turns.reduce(
          (best, turn) =>
            validDate(turn.startedAt)
              ? Math.max(best, Date.parse(turn.startedAt))
              : best,
          Number.NEGATIVE_INFINITY,
        );
        return Number.isFinite(latest) ? new Date(latest) : new Date(0);
      })();
    const endDay = new Date(selectedEnd);
    endDay.setUTCHours(0, 0, 0, 0);
    // Stable Sunday-to-Saturday columns, independent of locale and wall-clock time.
    endDay.setUTCDate(endDay.getUTCDate() + (6 - endDay.getUTCDay()));
    const startDay = new Date(endDay);
    startDay.setUTCDate(startDay.getUTCDate() - ACTIVITY_CALENDAR_DAYS + 1);
    const observedStart = range?.start
      ? new Date(
          Date.UTC(
            range.start.getUTCFullYear(),
            range.start.getUTCMonth(),
            range.start.getUTCDate(),
          ),
        )
      : startDay;
    const observedEnd = range
      ? new Date(
          Date.UTC(
            range.end.getUTCFullYear(),
            range.end.getUTCMonth(),
            range.end.getUTCDate(),
          ),
        )
      : endDay;
    const byDate = new Map<string, ActivityDay>();
    for (let offset = 0; offset < ACTIVITY_CALENDAR_DAYS; offset += 1) {
      const current = new Date(startDay);
      current.setUTCDate(current.getUTCDate() + offset);
      const date = current.toISOString().slice(0, 10);
      const observed = current >= observedStart && current <= observedEnd;
      const row: ActivityDay = { date, observed, values: {} };
      if (observed) row.values = { conversations: 0, duration: 0, tokens: 0, turns: 0 };
      byDate.set(date, row);
    }
    const add = (timestamp: string | null, metric: ActivityMetric, value: number) => {
      if (!validDate(timestamp)) return;
      const row = byDate.get(new Date(timestamp).toISOString().slice(0, 10));
      if (!row?.observed || !Number.isFinite(value)) return;
      row.values[metric] = (row.values[metric] ?? 0) + value;
    };
    const visibleConversations = slice.conversations.filter(
      (conversation) =>
        validDate(conversation.startedAt) &&
        byDate.get(new Date(conversation.startedAt).toISOString().slice(0, 10))
          ?.observed,
    );
    visibleConversations.forEach((conversation) => {
      add(conversation.startedAt, "conversations", 1);
    });
    const visibleTurns = slice.turns.filter(
      (turn) =>
        validDate(turn.startedAt) &&
        byDate.get(new Date(turn.startedAt).toISOString().slice(0, 10))?.observed,
    );
    visibleTurns.forEach((turn) => {
      add(turn.startedAt, "turns", 1);
      if (turn.durationMs !== null) add(turn.startedAt, "duration", turn.durationMs);
    });
    const timedTokenCalls = semanticTokenCalls(slice).flatMap((call) => {
      const semantics = conversationByKey[call.conversationKey]?.tokenSemantics;
      const timestamp = callTimestamp(call);
      return semantics === "additive" &&
        validDate(timestamp) &&
        byDate.get(day(timestamp))?.observed
        ? [{ call, timestamp }]
        : [];
    });
    timedTokenCalls.forEach(({ call, timestamp }) => {
      add(timestamp, "tokens", call.total_tokens);
    });
    // A day's cost sums its priced calls; a day whose calls are all unpriced has
    // no cost value at all, so it renders as unavailable rather than as zero.
    // Every timed call counts, including non-additive ones, which stay unpriced.
    const timedCalls = slice.calls.flatMap((call) => {
      const timestamp =
        conversationByKey[call.conversationKey]?.tokenSemantics === "additive"
          ? callTimestamp(call)
          : call.timestamp;
      const date = day(timestamp);
      return byDate.get(date)?.observed ? [{ call, date }] : [];
    });
    if (pricing !== null) {
      const pricedByDate = new Map<string, number>();
      byDate.forEach((row) => {
        if (row.observed) row.values.cost = 0;
      });
      for (const { call, date } of timedCalls) {
        const row = byDate.get(date);
        if (!row?.observed) continue;
        const cost = callCost(call);
        if (cost === null) row.unpricedCalls = (row.unpricedCalls ?? 0) + 1;
        else {
          row.values.cost = (row.values.cost ?? 0) + cost;
          pricedByDate.set(date, (pricedByDate.get(date) ?? 0) + 1);
        }
      }
      byDate.forEach((row, date) => {
        if (row.unpricedCalls && !pricedByDate.get(date)) delete row.values.cost;
      });
    }
    const tokenSeriesValues = (timedTokenCalls.length ? [...byDate.values()] : [])
      .filter((row) => row.observed)
      .map((row) => ({
        date: row.date,
        total: row.values.tokens ?? 0,
        providers: new Map<string, number>(),
        models: new Map<string, number>(),
      }));
    const seriesByDate = new Map(tokenSeriesValues.map((row) => [row.date, row]));
    const providerTotals = new Map<string, number>();
    const modelTotals = new Map<string, number>();
    for (const { call, timestamp } of timedTokenCalls) {
      const point = seriesByDate.get(day(timestamp));
      if (!point) continue;
      const provider = conversationByKey[call.conversationKey]?.provider || "unknown";
      const model = call.model || "unknown";
      point.providers.set(
        provider,
        (point.providers.get(provider) ?? 0) + call.total_tokens,
      );
      point.models.set(model, (point.models.get(model) ?? 0) + call.total_tokens);
      providerTotals.set(
        provider,
        (providerTotals.get(provider) ?? 0) + call.total_tokens,
      );
      modelTotals.set(model, (modelTotals.get(model) ?? 0) + call.total_tokens);
    }
    const providerBucketPlan = tokenBucketPlan("provider", providerTotals);
    const modelBucketPlan = tokenBucketPlan("model", modelTotals);
    const tokenSeries = tokenSeriesValues.map((point) => ({
      date: point.date,
      total: point.total,
      providers: materializeTokenBuckets(providerBucketPlan, point.providers),
      models: materializeTokenBuckets(modelBucketPlan, point.models),
    }));
    const availableBreakdowns: TokenBreakdownDimension[] = [];
    if (
      timedTokenCalls.length &&
      timedTokenCalls.every(
        ({ call }) =>
          (conversationByKey[call.conversationKey]?.provider || "unknown") !==
          "unknown",
      )
    )
      availableBreakdowns.push("provider");
    if (
      timedTokenCalls.length &&
      timedTokenCalls.every(
        ({ call }) => Boolean(call.model) && call.model !== "unknown",
      )
    )
      availableBreakdowns.push("model");
    const availableMetrics: ActivityMetric[] = [];
    if (timedTokenCalls.length) availableMetrics.push("tokens");
    // Offered even when every call is unpriced: the calendar then shows n/a days.
    if (pricing !== null && timedCalls.length) availableMetrics.push("cost");
    if (visibleTurns.length) availableMetrics.push("turns");
    if (visibleConversations.length) availableMetrics.push("conversations");
    if (visibleTurns.some((turn) => turn.durationMs !== null))
      availableMetrics.push("duration");
    const activity = [...byDate.values()].map(
      (row) =>
        row.observed &&
        ((row.values.turns ?? 0) > 0 || (row.values.conversations ?? 0) > 0),
    );
    let longestStreak = 0;
    let running = 0;
    for (const active of activity) {
      running = active ? running + 1 : 0;
      longestStreak = Math.max(longestStreak, running);
    }
    let currentStreak = 0;
    let finalObserved = [...byDate.values()].findLastIndex((row) => row.observed);
    for (; finalObserved >= 0 && activity[finalObserved]; finalObserved -= 1)
      currentStreak += 1;
    const tokenCalls = semanticTokenCalls(slice);
    const rank = (rows: Array<[string, number]>) => {
      const grouped = new Map<string, number>();
      for (const [rawLabel, value] of rows) {
        const label = rawLabel || "unknown";
        grouped.set(label, (grouped.get(label) ?? 0) + value);
      }
      return [...grouped]
        .sort(
          (left, right) => right[1] - left[1] || compareCodeUnits(left[0], right[0]),
        )
        .slice(0, 10);
    };
    return {
      days: [...byDate.values()],
      availableMetrics,
      currentStreak,
      longestStreak,
      dailyPeakTokens: timedTokenCalls.length
        ? Math.max(...[...byDate.values()].map((row) => row.values.tokens ?? 0))
        : null,
      // The parts partition `total_tokens` (input + output + unattributed), so the
      // ring adds up to the headline total; tokens a provider reports without a
      // category get their own part, and only when there are any.
      tokenComposition: tokenParts(tokenCalls),
      tokenSeries,
      availableBreakdowns,
      rankings: {
        models: rank(
          tokenCalls.map((call) => [call.model || "unknown", call.total_tokens]),
        ),
        providers: rank(
          tokenCalls.map((call) => [
            conversationByKey[call.conversationKey]?.provider || "unknown",
            call.total_tokens,
          ]),
        ),
        projects: rank(
          tokenCalls.map((call) => [
            conversationByKey[call.conversationKey]?.project || "unknown",
            call.total_tokens,
          ]),
        ),
        tools: rank(slice.tools.map((call) => [call.tool || "unknown", 1])),
      },
    };
  }

  /** Aggregate the exact metric values displayed by dashboard cards and tables. */
  function metrics(slice: DashboardSlice) {
    const closed = slice.turns.filter(
      (turn) => turn.status === "completed" || turn.status === "aborted",
    );
    const tokenCalls = semanticTokenCalls(slice);
    const durations = closed
      .map((turn) => turn.durationMs)
      .filter((value) => value !== null);
    const ttfts = closed.map((turn) => turn.ttftMs).filter((value) => value !== null);
    const additiveTurns = closed.filter(
      (turn) => conversationByKey[turn.conversationKey]?.tokenSemantics === "additive",
    );
    const turnTokens = additiveTurns.map((turn) => turn.total_tokens);
    const turnTools = closed.map((turn) => turn.toolCalls);
    const cacheCalls = tokenCalls.filter(reportsCacheReads);
    const cacheInput = total(cacheCalls, "input_tokens");
    const output = total(tokenCalls, "output_tokens");
    const active = activeTime(closed);
    const pressures = slice.contexts
      .map(
        (sample) =>
          (100 * Number(sample.inputTokens)) / Number(sample.contextWindowTokens),
      )
      .filter(Number.isFinite);
    const activeDays = new Set(
      slice.turns
        .map((turn) => day(turn.startedAt))
        .filter((value) => value !== "unknown"),
    ).size;
    return {
      turns: slice.turns.length,
      completed: slice.turns.filter((turn) => turn.status === "completed").length,
      aborted: slice.turns.filter((turn) => turn.status === "aborted").length,
      tokens: total(tokenCalls, "total_tokens"),
      tokensPerTurn: percentile(turnTokens, 0.5),
      toolsPerTurn: percentile(turnTools, 0.5),
      cacheRate: ratio(total(cacheCalls, "cached_input_tokens"), cacheInput),
      cacheCoverage: share(cacheInput, total(tokenCalls, "input_tokens")),
      partialCache: cacheInput > 0 && cacheCalls.length < slice.calls.length,
      durationP50: percentile(durations, 0.5),
      durationP75: percentile(durations, 0.75),
      durationP95: percentile(durations, 0.95),
      ttftP50: percentile(ttfts, 0.5),
      ttftP75: percentile(ttfts, 0.75),
      ttftP95: percentile(ttfts, 0.95),
      tokenP75: percentile(turnTokens, 0.75),
      tokenP95: percentile(turnTokens, 0.95),
      toolP75: percentile(turnTools, 0.75),
      toolP95: percentile(turnTools, 0.95),
      abortRate: ratio(
        slice.turns.filter((turn) => turn.status === "aborted").length,
        closed.length,
      ),
      reasoningShare: ratio(total(tokenCalls, "reasoning_output_tokens"), output),
      activeMs: active.milliseconds,
      throughput: {
        perHour: share(3_600_000 * active.timedTurns, active.milliseconds),
        coverage: share(active.timedTurns, closed.length),
      },
      pressureP50: percentile(pressures, 0.5),
      pressureP95: percentile(pressures, 0.95),
      activeDays,
    };
  }

  /** Compare a metric with a non-zero previous value for display. */
  function compareMetric(
    current: number,
    previous: number | null | undefined,
    preference: ComparisonPreference = "neutral",
  ) {
    if (
      previous === null ||
      previous === undefined ||
      !Number.isFinite(previous) ||
      previous === 0
    ) {
      return null;
    }
    const change = (100 * (current - previous)) / Math.abs(previous);
    const better =
      preference === "higher" ? change > 0 : preference === "lower" ? change < 0 : null;
    return {
      change,
      style: better === null ? "neutral" : better ? "better" : "worse",
    };
  }

  /** Resolve one provider-neutral cohort label from already-approved metadata. */
  function cohortLabel(
    turn: DashboardTurn,
    dimension: CohortDimension,
    slice: DashboardSlice,
  ) {
    const conversation = conversationByKey[turn.conversationKey];
    const setting = settingByTurn[turn.key];
    if (dimension === "project") return conversation?.project || "unknown";
    if (dimension === "model") {
      return setting?.model || conversation?.models?.join(", ") || "unknown";
    }
    if (dimension === "effort") return setting?.effort || "unknown";
    if (dimension === "mode") return setting?.mode || "unknown";
    if (dimension === "delegation") {
      return slice.subagents.some(
        (subagent) => subagent.conversationKey === turn.conversationKey,
      )
        ? "delegated"
        : "not delegated";
    }
    if (dimension === "compaction") {
      return slice.compactions.some(
        (compaction) => compaction.conversationKey === turn.conversationKey,
      )
        ? "compacted"
        : "not compacted";
    }
    return "unknown";
  }

  /** Return the exact cohort comparison values rendered by the dashboard. */
  function cohortComparison(slice: DashboardSlice, dimension: CohortDimension) {
    const rows: Record<
      string,
      {
        turns: DashboardTurn[];
        durations: number[];
        tokens: number[];
        tools: number[];
        pressures: number[];
        aborted: number;
      }
    > = {};
    const pressureByTurn: Record<number, number[]> = {};
    slice.contexts.forEach((sample) => {
      if (sample.turnKey === null) return;
      const pressures = pressureByTurn[sample.turnKey] ?? [];
      pressures.push(
        (100 * Number(sample.inputTokens)) / Number(sample.contextWindowTokens),
      );
      pressureByTurn[sample.turnKey] = pressures;
    });
    slice.turns
      .filter((turn) => turn.status === "completed" || turn.status === "aborted")
      .forEach((turn) => {
        const label = cohortLabel(turn, dimension, slice);
        let row = rows[label];
        if (row === undefined) {
          row = {
            turns: [],
            durations: [],
            tokens: [],
            tools: [],
            pressures: [],
            aborted: 0,
          };
          rows[label] = row;
        }
        row.turns.push(turn);
        if (turn.durationMs !== null) row.durations.push(turn.durationMs);
        row.tokens.push(turn.total_tokens);
        row.tools.push(turn.toolCalls);
        for (const pressure of pressureByTurn[turn.key] || []) {
          row.pressures.push(pressure);
        }
        if (turn.status === "aborted") row.aborted += 1;
      });
    return Object.entries(rows)
      .filter(([, row]) => !data.meta.shareSafe || row.turns.length >= 5)
      .sort((left, right) => right[1].turns.length - left[1].turns.length)
      .map(([label, row]) => ({
        label,
        turns: row.turns.length,
        durationP50: percentile(row.durations, 0.5),
        tokensP50: percentile(row.tokens, 0.5),
        toolsPerTurn:
          total(
            row.tools.map((value) => ({ value })),
            "value",
          ) / row.turns.length,
        pressureP95: percentile(row.pressures, 0.95),
        abortRate: ratio(row.aborted, row.turns.length),
      }));
  }

  /** Return the provider of a record's conversation, or "unknown". */
  function providerOf(conversationKey: number | null) {
    return (
      (conversationKey === null ? undefined : conversationByKey[conversationKey])
        ?.provider || "unknown"
    );
  }

  const measuredSemantics = (conversationKey: number) => {
    const semantics = conversationByKey[conversationKey]?.tokenSemantics;
    return (
      semantics === "additive" ||
      semantics === "conversation-aggregate" ||
      semantics === "context-snapshot"
    );
  };

  // Legacy datasets may predate the declarations or all coverage metadata.
  const storedSignals = data.meta.insightSignals;
  const insightSignals: Record<InsightSignalName, ReadonlySet<string>> = storedSignals
    ? {
        cache: new Set(storedSignals.cache),
        compaction: new Set(storedSignals.compaction),
        aborts: new Set(storedSignals.aborts),
        workItems: new Set(storedSignals.workItems),
        delegation: new Set(storedSignals.delegation),
        pressure: new Set(storedSignals.pressure),
        toolRuns: new Set(storedSignals.toolRuns),
      }
    : {
        cache: new Set(
          data.modelCalls
            .filter(
              (call) =>
                measuredSemantics(call.conversationKey) && call.cached_input_tokens > 0,
            )
            .map((call) => providerOf(call.conversationKey)),
        ),
        compaction: new Set(
          data.compactions.map((compaction) => providerOf(compaction.conversationKey)),
        ),
        aborts: new Set(
          data.turns
            .filter((turn) => turn.status === "aborted")
            .map((turn) => providerOf(turn.conversationKey)),
        ),
        workItems: new Set(
          data.workItems
            .filter((item) => item.status === "failed")
            .map((item) => providerOf(item.conversationKey)),
        ),
        delegation: new Set(data.subagents.map((subagent) => subagent.provider)),
        pressure: new Set(
          data.contextSamples.map((sample) => providerOf(sample.conversationKey)),
        ),
        toolRuns: new Set(
          data.toolCalls
            .filter((tool) => tool.turnKey !== null)
            .map((tool) => providerOf(tool.conversationKey)),
        ),
      };
  const declaredSignals = data.meta.usageSignalCapabilities;
  if (declaredSignals) {
    for (const signal of USAGE_SIGNAL_NAMES) {
      insightSignals[signal] = new Set(declaredSignals[signal]);
    }
  }
  const reportsCacheReads = (call: DashboardModelCall) =>
    insightSignals.cache.has(providerOf(call.conversationKey));
  const childConversationKeys = new Set(
    data.subagents
      .map((subagent) => subagent.childConversationKey)
      .filter((key) => key !== null),
  );

  const share = (numerator: number, denominator: number) =>
    denominator > 0 ? numerator / denominator : null;

  /** ISO week start (Monday, UTC) of a timestamp, or null when it is undated. */
  function utcWeek(value: string | null | undefined) {
    if (!validDate(value)) return null;
    const date = new Date(value);
    date.setUTCHours(0, 0, 0, 0);
    date.setUTCDate(date.getUTCDate() - ((date.getUTCDay() + 6) % 7));
    return date.toISOString().slice(0, 10);
  }

  /** Group cache counters, ordered by input tokens with a bounded remainder. */
  function cacheRows(
    calls: readonly DashboardModelCall[],
    label: (call: DashboardModelCall) => string,
    remainder: string,
  ): CacheRow[] {
    type Group = {
      input: number;
      reads: number | null;
      reportedInput: number;
      uncovered: boolean;
    };
    const groups = new Map<string, Group>();
    for (const call of calls) {
      const key = label(call) || "unknown";
      const entry = groups.get(key) ?? {
        input: 0,
        reads: null,
        reportedInput: 0,
        uncovered: false,
      };
      const hasTokens = measuredSemantics(call.conversationKey);
      if (hasTokens) entry.reportedInput += call.input_tokens;
      if (hasTokens && reportsCacheReads(call)) {
        entry.input += call.input_tokens;
        entry.reads = (entry.reads ?? 0) + call.cached_input_tokens;
      } else {
        entry.uncovered = true;
      }
      groups.set(key, entry);
    }
    const toRow = (key: string, kind: CacheRow["kind"], group: Group): CacheRow => ({
      label: key,
      kind,
      inputTokens: group.input,
      cacheReadTokens: group.reads ?? 0,
      rate: share(group.reads ?? 0, group.input),
      coverage: share(group.input, group.reportedInput),
      partial: group.input > 0 && group.uncovered,
    });
    const ordered = [...groups]
      .filter(([, group]) => group.reads !== null)
      .sort(
        ([left, a], [right, b]) => b.input - a.input || compareCodeUnits(left, right),
      );
    if (ordered.length <= MAX_INSIGHT_ROWS)
      return ordered.map(([key, group]) => toRow(key, "label", group));
    const limit = MAX_INSIGHT_ROWS - 1;
    const kept = ordered
      .slice(0, limit)
      .map(([key, group]) => toRow(key, "label", group));
    const combined: Group = { input: 0, reads: 0, reportedInput: 0, uncovered: false };
    for (const [, group] of ordered.slice(limit)) {
      combined.input += group.input;
      combined.reads = (combined.reads ?? 0) + (group.reads ?? 0);
      combined.reportedInput += group.reportedInput;
      combined.uncovered ||= group.uncovered;
    }
    return [...kept, toRow(remainder, "remainder", combined)];
  }

  /**
   * Compute the usage insight indicators of one slice from content-free metadata.
   * Definitions are documented in docs/usage.md; values are correlations, not a
   * measure of quality, productivity, or billing, and unavailable values are null.
   */
  function usageInsights(slice: DashboardSlice): UsageInsights & {
    cache: CacheCoverage & { byModel: CacheRow[]; byProject: CacheRow[] };
  } {
    const present = [
      ...new Set(slice.conversations.map((conversation) => conversation.provider)),
    ].sort(compareCodeUnits);
    const coverage = (covered: ReadonlySet<string>): InsightCoverage => ({
      providers: present.filter((provider) => covered.has(provider)),
      unavailableProviders: present.filter((provider) => !covered.has(provider)),
    });

    const tokenCalls = semanticTokenCalls(slice);
    const cacheCalls = tokenCalls.filter(reportsCacheReads);
    const inputTokens = total(cacheCalls, "input_tokens");
    const cacheReadTokens = total(cacheCalls, "cached_input_tokens");
    const sessions = new Map<number, [number, number]>();
    for (const call of cacheCalls) {
      const entry = sessions.get(call.conversationKey) ?? [0, 0];
      entry[0] += call.input_tokens;
      entry[1] += call.cached_input_tokens;
      sessions.set(call.conversationKey, entry);
    }
    const eligible = [...sessions.values()].filter(
      ([input]) => input >= INSIGHT_LOW_CACHE_MIN_INPUT_TOKENS,
    );

    const compactions = slice.compactions.filter((compaction) =>
      insightSignals.compaction.has(providerOf(compaction.conversationKey)),
    );
    const compactionTurns = slice.turns.filter((turn) =>
      insightSignals.compaction.has(providerOf(turn.conversationKey)),
    );
    const perSession = new Map<number, number>();
    for (const compaction of compactions) {
      perSession.set(
        compaction.conversationKey,
        (perSession.get(compaction.conversationKey) ?? 0) + 1,
      );
    }
    const weeks = new Map<string, [number, number]>();
    for (const compaction of compactions) {
      const week = utcWeek(compaction.timestamp);
      if (week === null) continue;
      const entry = weeks.get(week) ?? [0, 0];
      entry[0] += 1;
      weeks.set(week, entry);
    }
    for (const turn of compactionTurns) {
      const week = utcWeek(turn.startedAt);
      if (week === null) continue;
      const entry = weeks.get(week) ?? [0, 0];
      entry[1] += 1;
      weeks.set(week, entry);
    }
    const trend = [...weeks]
      .sort((left, right) => compareCodeUnits(left[0], right[0]))
      .slice(-INSIGHT_TREND_WEEKS)
      .map(([week, [events, turns]]) => ({
        week,
        events,
        turns,
        per100Turns: turns > 0 ? (100 * events) / turns : null,
      }));

    const peaks = new Map<number, boolean>();
    for (const sample of slice.contexts) {
      const high =
        INSIGHT_HIGH_PRESSURE.denominator * sample.inputTokens >=
        INSIGHT_HIGH_PRESSURE.numerator * sample.contextWindowTokens;
      peaks.set(
        sample.conversationKey,
        (peaks.get(sample.conversationKey) ?? false) || high,
      );
    }
    const highPressureSessions = [...peaks.values()].filter(Boolean).length;

    const closed = slice.turns.filter(
      (turn) =>
        insightSignals.aborts.has(providerOf(turn.conversationKey)) &&
        (turn.status === "completed" || turn.status === "aborted"),
    );
    const aborted = closed.filter((turn) => turn.status === "aborted").length;

    const finished = slice.work.filter(
      (item) =>
        insightSignals.workItems.has(providerOf(item.conversationKey)) &&
        (item.status === "completed" || item.status === "failed"),
    );
    const failed = finished.filter((item) => item.status === "failed").length;

    let toolRepeats: UsageInsights["toolRepeats"] = {
      ...coverage(insightSignals.toolRuns),
      available: false,
      toolTurns: null,
      turnsWithRuns: null,
      runs: null,
      share: null,
    };
    if (!data.meta.shareSafe) {
      const byTurn = new Map<number, DashboardToolCall[]>();
      for (const tool of slice.tools) {
        if (tool.turnKey === null) continue;
        const tools = byTurn.get(tool.turnKey) ?? [];
        tools.push(tool);
        byTurn.set(tool.turnKey, tools);
      }
      let runs = 0;
      let turnsWithRuns = 0;
      for (const tools of byTurn.values()) {
        const ordered = [...tools].sort(
          (left, right) => left.sequence - right.sequence,
        );
        let turnRuns = 0;
        let length = 0;
        let previous: string | null = null;
        for (const tool of ordered) {
          length = tool.tool !== null && tool.tool === previous ? length + 1 : 1;
          previous = tool.tool;
          if (tool.tool !== null && length === INSIGHT_REPEATED_TOOL_RUN) turnRuns += 1;
        }
        runs += turnRuns;
        if (turnRuns) turnsWithRuns += 1;
      }
      toolRepeats = {
        ...coverage(insightSignals.toolRuns),
        available: true,
        toolTurns: byTurn.size,
        turnsWithRuns,
        runs,
        share: share(turnsWithRuns, byTurn.size),
      };
    }

    const delegationCalls = slice.calls.filter(
      (call) =>
        measuredSemantics(call.conversationKey) &&
        insightSignals.delegation.has(providerOf(call.conversationKey)),
    );
    const delegatedCalls = delegationCalls.filter((call) =>
      childConversationKeys.has(call.conversationKey),
    );
    const totalTokens = total(delegationCalls, "total_tokens");
    const delegatedTokens = total(delegatedCalls, "total_tokens");

    return {
      cache: {
        ...coverage(insightSignals.cache),
        inputTokens,
        cacheReadTokens,
        rate: share(cacheReadTokens, inputTokens),
        coverage: share(inputTokens, total(tokenCalls, "input_tokens")),
        partial: inputTokens > 0 && cacheCalls.length < slice.calls.length,
        byModel: cacheRows(slice.calls, (call) => call.model, "Other models"),
        byProject: cacheRows(
          slice.calls,
          (call) => conversationByKey[call.conversationKey]?.project ?? "unknown",
          "Other projects",
        ),
        eligibleSessions: eligible.length,
        lowCacheSessions: eligible.filter(
          ([input, cached]) => cached < INSIGHT_LOW_CACHE_RATE * input,
        ).length,
      },
      compaction: {
        ...coverage(insightSignals.compaction),
        events: compactions.length,
        turns: compactionTurns.length,
        per100Turns: compactionTurns.length
          ? (100 * compactions.length) / compactionTurns.length
          : null,
        compactedSessions: perSession.size,
        frequentSessions: [...perSession.values()].filter(
          (count) => count >= INSIGHT_FREQUENT_COMPACTIONS,
        ).length,
        trend,
      },
      pressure: {
        ...coverage(insightSignals.pressure),
        sampledSessions: peaks.size,
        highPressureSessions,
        share: share(highPressureSessions, peaks.size),
      },
      aborts: {
        ...coverage(insightSignals.aborts),
        closedTurns: closed.length,
        abortedTurns: aborted,
        rate: share(aborted, closed.length),
      },
      workItems: {
        ...coverage(insightSignals.workItems),
        finished: finished.length,
        failed,
        rate: share(failed, finished.length),
      },
      toolRepeats,
      delegation: {
        ...coverage(insightSignals.delegation),
        totalTokens,
        delegatedTokens,
        share: share(delegatedTokens, totalTokens),
        delegatedSessions: new Set(delegatedCalls.map((call) => call.conversationKey))
          .size,
      },
    };
  }

  return Object.freeze({
    activeMs: (turns: readonly DashboardTurn[]) => activeTime(turns).milliseconds,
    chartCatalog,
    callCost,
    cohortComparison,
    compareMetric,
    conversationByKey,
    costBreakdown,
    costSummary,
    day,
    inRange,
    maxConcurrent,
    metrics,
    percentile,
    pricing,
    rangeFor,
    ratio,
    routingScenario,
    selectSlice,
    semanticTokenCalls,
    total,
    usageInsights,
    validDate,
  });
}
