/** Presentation-only formatters shared by web and offline renderers. */
export function formatDuration(milliseconds: number | null): string {
  if (milliseconds === null || !Number.isFinite(milliseconds)) return "—";
  if (milliseconds < 1_000) return `${Math.round(milliseconds)} ms`;
  if (milliseconds < 60_000) return `${(milliseconds / 1_000).toFixed(1)} s`;
  return `${(milliseconds / 60_000).toFixed(1)} min`;
}

export function formatPercent(value: number | null): string {
  return value === null || !Number.isFinite(value) ? "n/a" : `${value.toFixed(1)}%`;
}

/** The cost label shown beside every estimate (ADR 0008). */
export const COST_ESTIMATE_LABEL = "Estimate at public API list prices";
export const COST_UNAVAILABLE = "n/a";

/**
 * Format an estimated cost. `null` is an unavailable estimate and never a zero; a
 * positive amount below one cent stays visible as "<$0.01".
 */
export function formatCost(
  amount: number | null | undefined,
  currency: string | null | undefined,
  roundingMode: Intl.NumberFormatOptions["roundingMode"] = "halfExpand",
): string {
  if (
    amount === null ||
    amount === undefined ||
    !Number.isFinite(amount) ||
    amount < 0 ||
    !currency
  )
    return COST_UNAVAILABLE;
  let format: (value: number) => string;
  try {
    const formatter = Intl.NumberFormat("en", {
      style: "currency",
      currency,
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
      roundingMode,
    });
    format = (value) => formatter.format(value);
  } catch {
    format = (value) => `${value.toFixed(2)} ${currency}`;
  }
  return amount > 0 && amount < 0.01 ? `<${format(0.01)}` : format(amount);
}

/** Format a summed estimate, flagging a sum that leaves unpriced calls out. */
export function formatCostSummary(
  summary: { amount: number | null; partial: boolean },
  currency: string | null | undefined,
): string {
  const value = formatCost(summary.amount, currency);
  return summary.partial && value !== COST_UNAVAILABLE ? `${value} (partial)` : value;
}

/** Describe the prices behind an estimate without any label or path. */
export function costBasis(
  pricing:
    | { currency: string; version: string; overrideVersion: string | null }
    | null
    | undefined,
): string {
  if (!pricing) return `${COST_ESTIMATE_LABEL}; no pricing in this dataset.`;
  const override = pricing.overrideVersion
    ? ` with local override ${pricing.overrideVersion}`
    : "";
  return `${COST_ESTIMATE_LABEL} (${pricing.currency}, pricing ${pricing.version}${override}): an estimate, not an invoice.`;
}

/** Format a conversation's estimate from its optional, additive cost fields. */
export function formatConversationCost(
  conversation: {
    estimatedCost?: number | null;
    pricedCalls?: number;
    unpricedCalls?: number;
  },
  currency: string | null | undefined,
): string {
  return formatCostSummary(
    {
      amount: conversation.estimatedCost ?? null,
      partial:
        (conversation.pricedCalls ?? 0) > 0 && (conversation.unpricedCalls ?? 0) > 0,
    },
    currency,
  );
}

/** Explain a summed estimate in one sentence; unpriced calls are never zeros. */
export function costHelp(summary: { unpricedCalls: number }): string {
  const unpriced = summary.unpricedCalls;
  return unpriced
    ? `${COST_ESTIMATE_LABEL}, not an invoice. ${unpriced.toLocaleString("en")} unpriced call${unpriced === 1 ? "" : "s"} excluded, not counted as zero.`
    : `${COST_ESTIMATE_LABEL}, not an invoice.`;
}

/** The label shown beside every usage insight (G1L-668). */
export const INSIGHTS_LABEL =
  "Correlations from content-free metadata · not a measure of quality, productivity, or billing";

/** How an insight signal reads: a measured zero when the adapter reports it, else n/a. */
export const SIGNAL_RULE =
  "A signal the adapter reports counts 0 when none occurred; n/a means it is not reported, or a rate has nothing to divide.";

const TOKEN_UNITS = ["", "k", "M", "B", "T"] as const;

/**
 * A token count in three significant digits and a unit: 950, 1.23k, 124k, 4.56M,
 * 3.41B. The value itself is rounded once, so a median of 999,499.5 reads 999k,
 * and a value that rounds up to 1000 of a unit moves to the next one (999,950
 * reads 1.00M, not 1000k). Past 999T it reads in powers of ten (1.00e15).
 * Missing or non-finite values read "—".
 */
export function formatTokenCount(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  const sign = value < 0 ? "-" : "";
  const size = Math.abs(value);
  if (size < 999.5) return `${sign}${Math.round(size)}`;
  let exponent = Math.floor(Math.log10(size));
  if (10 ** exponent > size) exponent -= 1;
  else if (10 ** (exponent + 1) <= size) exponent += 1;
  // Three significant digits of the value; rounding may reach the next power.
  const rounded = Math.round(size / 10 ** (exponent - 2));
  if (rounded >= 1000) exponent += 1;
  const unit = Math.floor(exponent / 3);
  if (unit >= TOKEN_UNITS.length) {
    const [mantissa, power] = size.toExponential(2).split("e+");
    return `${sign}${mantissa}e${power}`;
  }
  const digits = 2 - (exponent - 3 * unit);
  const scaled =
    (rounded >= 1000 ? rounded / 10 : rounded) * 10 ** (exponent - 2 - 3 * unit);
  return `${sign}${scaled.toFixed(digits)}${TOKEN_UNITS[unit]}`;
}

/**
 * The exact count behind a compact one, for its title and accessible text: whole
 * counts as they are, a median with its fraction (999,499.5).
 */
export function formatExactCount(value: number | null | undefined): string {
  return value === null || value === undefined || !Number.isFinite(value)
    ? "—"
    : Intl.NumberFormat("en", { maximumFractionDigits: 1 }).format(value);
}

/** Format an insight fraction as a percentage; null is unavailable, never zero. */
export function formatInsightRatio(value: number | null | undefined): string {
  return value === null || value === undefined || !Number.isFinite(value)
    ? COST_UNAVAILABLE
    : `${(100 * value).toFixed(1)}%`;
}

/** A period-over-period change, or null when no comparable previous value exists. */
export interface PeriodChange {
  direction: "up" | "down" | "flat";
  text: string;
}

/**
 * Describe a change against the previous period of equal length, with the same
 * semantics as analytics `compareMetric`: a missing or zero previous value has no
 * comparable baseline, so no change is shown (never "new" or "+∞"). Direction is
 * neutral: more usage is neither good nor bad.
 */
export function periodChange(
  current: number | null | undefined,
  previous: number | null | undefined,
): PeriodChange | null {
  if (
    current === null ||
    current === undefined ||
    previous === null ||
    previous === undefined ||
    !Number.isFinite(current) ||
    !Number.isFinite(previous) ||
    previous <= 0 ||
    current < 0
  )
    return null;
  const change = (100 * (current - previous)) / previous;
  const magnitude = Math.abs(change);
  const rounded =
    magnitude < 10 ? magnitude.toFixed(1) : Math.round(magnitude).toString();
  if (Number(rounded) === 0) return { direction: "flat", text: "±0%" };
  return change > 0
    ? { direction: "up", text: `+${rounded}%` }
    : { direction: "down", text: `−${rounded}%` };
}

/** What a headline change compares, in the same words in both renderers. */
export const COMPARISON_TITLE =
  "Against the previous period of equal length, measured with the same rule as this period's totals: a conversation active in both periods can count in each.";

/**
 * The previous period a change is computed against, or null. Both renderers use
 * this one rule: the period must hold conversations and lie entirely inside the
 * data the dashboard knows, the export window of a bounded offline file and any
 * time otherwise. The first conversation is not an observation bound, so it never
 * limits the comparison.
 */
export function comparableWindow<T extends { start: Date; end: Date }>(
  previous: T | null | undefined,
  {
    conversations,
    coverage,
  }: {
    conversations: number;
    /** Known data, with an exclusive end; null bounds are open. */
    coverage?: { since: Date | null; until: Date | null } | null;
  },
): T | null {
  if (!previous || !(conversations > 0)) return null;
  const start = previous.start.getTime();
  const end = previous.end.getTime();
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return null;
  if (coverage?.since && start < coverage.since.getTime()) return null;
  if (coverage?.until && end >= coverage.until.getTime()) return null;
  return previous;
}

/**
 * The chart note naming its plotted span when that span is not the whole period:
 * always without a start ("All history"), else when the plot begins later.
 */
export function plottedSpan(
  trend: ReadonlyArray<{ date: string }>,
  start: Date | null,
): string | undefined {
  const first = trend[0]?.date;
  if (!first) return undefined;
  if (start && start.toISOString().slice(0, 10) >= first) return undefined;
  return `from ${formatDay(first)} ${first.slice(0, 4)}`;
}

const DAY_MS = 86_400_000;

/** Fixed three-letter months, so every axis reads "Sep" whatever the ICU version. */
export const MONTH_ABBREVIATIONS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
] as const;

function utcDay(value: Date): string {
  return `${value.getUTCDate()} ${MONTH_ABBREVIATIONS[value.getUTCMonth()]}`;
}

/** Format an inclusive UTC period such as "3 Aug – 23 Aug 2026 · 21 d". */
export function formatPeriod(start: Date | null, end: Date | null): string {
  if (!start || !end || Number.isNaN(start.getTime()) || Number.isNaN(end.getTime()))
    return "All history";
  const startDay = Date.UTC(
    start.getUTCFullYear(),
    start.getUTCMonth(),
    start.getUTCDate(),
  );
  const endDay = Date.UTC(end.getUTCFullYear(), end.getUTCMonth(), end.getUTCDate());
  const days = Math.max(1, Math.round((endDay - startDay) / DAY_MS) + 1);
  const year = end.getUTCFullYear();
  const startLabel =
    start.getUTCFullYear() === year
      ? utcDay(start)
      : `${utcDay(start)} ${start.getUTCFullYear()}`;
  return days === 1
    ? `${utcDay(end)} ${year} · 1 d`
    : `${startLabel} – ${utcDay(end)} ${year} · ${days} d`;
}

/**
 * Name the bounds a selection applies: both as a period, one alone ("from 3 Aug
 * 2026", "until 16 Aug 2026"), or none ("All history"). A total filtered by a
 * single bound is never labelled as all history.
 */
export function formatBounds(since: Date | null, until: Date | null): string {
  const valid = (value: Date | null) =>
    value && !Number.isNaN(value.getTime()) ? value : null;
  const start = valid(since);
  const end = valid(until);
  if (start && end) return formatPeriod(start, end);
  if (start) return `from ${utcDay(start)} ${start.getUTCFullYear()}`;
  if (end) return `until ${utcDay(end)} ${end.getUTCFullYear()}`;
  return "All history";
}

/** A span of UTC days without its length: "1 Aug – 30 Aug 2026". */
function formatSpan(start: Date, end: Date): string {
  const year = end.getUTCFullYear();
  const startLabel =
    start.getUTCFullYear() === year
      ? utcDay(start)
      : `${utcDay(start)} ${start.getUTCFullYear()}`;
  return `${startLabel} – ${utcDay(end)} ${year}`;
}

/**
 * Name a chosen period that does not overlap the exported data: the bounds as
 * entered, without a length, then the export's own span ("from 10 Sep 2026,
 * outside the export (1 Aug – 30 Aug 2026)"). It is never shrunk to an invented
 * day. A start after the end is named as such. `exportUntil` is the export's
 * exclusive end.
 */
export function formatOutsideExport(
  entered: { from: string | null | undefined; to: string | null | undefined },
  { exportSince, exportUntil }: { exportSince: Date | null; exportUntil: Date | null },
): string {
  const day = (value: string | null | undefined) => {
    const parsed = value ? new Date(`${value}T00:00:00Z`) : null;
    return parsed && Number.isFinite(parsed.getTime()) ? parsed : null;
  };
  const full = (value: Date) => `${utcDay(value)} ${value.getUTCFullYear()}`;
  const from = day(entered.from);
  const to = day(entered.to);
  if (from && to && from > to)
    return `from ${full(from)} to ${full(to)}: the start is after the end`;
  const bounds =
    from && to
      ? formatSpan(from, to)
      : from
        ? `from ${full(from)}`
        : to
          ? `until ${full(to)}`
          : "All history";
  const last =
    exportUntil && Number.isFinite(exportUntil.getTime())
      ? new Date(exportUntil.getTime() - 1)
      : null;
  return exportSince &&
    Number.isFinite(exportSince.getTime()) &&
    last &&
    exportSince <= last
    ? `${bounds}, outside the export (${formatSpan(exportSince, last)})`
    : `${bounds}, outside the exported data`;
}

/**
 * The bounds an offline selection applies, for `formatBounds`. A selection with no
 * chosen end ("all", or a custom range without "To") ends at the export's own end
 * when the export has one, never at the latest activity, and is open otherwise.
 * `exportUntil` is the export's exclusive end.
 */
export function selectionBounds(
  range: { start: Date | null; end: Date } | null | undefined,
  { openEnd, exportUntil }: { openEnd: boolean; exportUntil: Date | null },
): { since: Date | null; until: Date | null } {
  const until = openEnd
    ? exportUntil && Number.isFinite(exportUntil.getTime())
      ? new Date(exportUntil.getTime() - 1)
      : null
    : (range?.end ?? null);
  return { since: range?.start ?? null, until };
}

/** Format a short UTC day label ("8 Aug") for chart axes. */
export function formatDay(date: string): string {
  const parsed = new Date(`${date}T00:00:00Z`);
  return Number.isNaN(parsed.getTime()) ? date : utcDay(parsed);
}

/**
 * A conversation start in the viewer's time zone, as "2026-08-06 11:00 CEST".
 * `dateOnly` shows the UTC day alone for share-safe data, whose timestamps are
 * rounded to UTC midnight, so no invented "00:00" is printed. Unparsable input is
 * shown as is.
 */
export function formatTimestamp(
  value: string | null | undefined,
  options: { dateOnly?: boolean; timeZone?: string } = {},
): string {
  if (!value) return "Unknown";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  if (options.dateOnly) return parsed.toISOString().slice(0, 10);
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-GB", {
      day: "2-digit",
      hour: "2-digit",
      hourCycle: "h23",
      minute: "2-digit",
      month: "2-digit",
      timeZone: options.timeZone,
      timeZoneName: "short",
      year: "numeric",
    })
      .formatToParts(parsed)
      .map((part) => [part.type, part.value]),
  );
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute} ${parts.timeZoneName}`;
}

/** True for the placeholders that mean "no measurement" rather than a value. */
export function isUnavailable(value: string): boolean {
  return (
    value === "—" ||
    value === COST_UNAVAILABLE ||
    value.startsWith(`${COST_UNAVAILABLE} · `)
  );
}
