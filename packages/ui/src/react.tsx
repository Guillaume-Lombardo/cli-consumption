import {
  type ActivityDay,
  type ActivityMetric,
  type CacheInsightRow,
  type DashboardChartCatalog,
  INSIGHT_FREQUENT_COMPACTIONS,
  INSIGHT_LOW_CACHE_MIN_INPUT_TOKENS,
  INSIGHT_LOW_CACHE_RATE,
  INSIGHT_REPEATED_TOOL_RUN,
  type InsightCoverage,
  type TokenBreakdownDimension,
  type TokenSeriesBucket,
  type UsageInsights,
} from "@cli-consumption/contracts";
import {
  type CSSProperties,
  type KeyboardEvent,
  type ReactNode,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import {
  COST_ESTIMATE_LABEL,
  costHelp,
  formatCost,
  formatCostSummary,
  formatDay,
  formatDuration,
  formatInsightRatio,
  formatPercent,
  INSIGHTS_LABEL,
  isUnavailable,
  MONTH_ABBREVIATIONS,
  type PeriodChange,
  periodChange,
  SIGNAL_RULE,
} from "./index";

const ACTIVITY_LABELS: Record<ActivityMetric, string> = {
  tokens: "Tokens",
  cost: "Est. cost",
  turns: "Turns",
  conversations: "Conversations",
  duration: "Turn duration",
};

/** Format an exact daily value with the unit exposed by the selected metric. */
function activityValue(
  metric: ActivityMetric,
  row: ActivityDay,
  currency: string | undefined,
) {
  const value = row.values[metric];
  if (metric === "cost") {
    const unpriced = row.unpricedCalls ?? 0;
    const calls = `${unpriced.toLocaleString("en")} unpriced call${unpriced === 1 ? "" : "s"}`;
    if (value === undefined) return `cost n/a (${calls}; not a zero cost)`;
    const amount = `${formatCost(value, currency)} estimated cost`;
    return unpriced ? `${amount} (partial; ${calls} excluded)` : amount;
  }
  const measured = value ?? 0;
  return metric === "duration"
    ? `${Math.round(measured / 60000).toLocaleString("en")} min`
    : `${measured.toLocaleString("en")} ${ACTIVITY_LABELS[metric].toLowerCase()}`;
}

/**
 * Mark a horizontally scrollable element with the edges that hide content
 * (`data-overflow-start`, `data-overflow-end`), so CSS can show where more is.
 */
export function useOverflowEdges<T extends HTMLElement>() {
  const ref = useRef<T>(null);
  useEffect(() => {
    const element = ref.current;
    if (!element) return;
    const update = () => {
      const start = element.scrollLeft > 1;
      const end = element.scrollLeft + element.clientWidth < element.scrollWidth - 1;
      element.toggleAttribute("data-overflow-start", start);
      element.toggleAttribute("data-overflow-end", end);
    };
    update();
    element.addEventListener("scroll", update, { passive: true });
    const observer =
      typeof ResizeObserver === "undefined" ? null : new ResizeObserver(update);
    observer?.observe(element);
    if (element.firstElementChild) observer?.observe(element.firstElementChild);
    return () => {
      element.removeEventListener("scroll", update);
      observer?.disconnect();
    };
  }, []);
  return ref;
}

/*
 * Every trend on the page shares one grain, chosen by the narrowest of them: a
 * trend 30rem wide or less switches all of them to the coarse rendering, so the
 * headline trend and the token series never show days beside weeks.
 */
const trendFigures = new Set<HTMLElement>();
const trendListeners = new Set<() => void>();
let trendObserver: ResizeObserver | null = null;
let trendsCoarse = false;

function updateTrendDensity() {
  let narrowest = Number.POSITIVE_INFINITY;
  for (const figure of trendFigures) {
    const width = figure.getBoundingClientRect().width;
    // A hidden widget has no width and no say.
    if (width > 0) narrowest = Math.min(narrowest, width);
  }
  const rem =
    Number.parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
  const coarse = narrowest <= 30 * rem;
  if (coarse === trendsCoarse) return;
  trendsCoarse = coarse;
  for (const listener of trendListeners) listener();
}

/** Callback ref registering a trend figure; React calls the cleanup on detach. */
function trackTrend(figure: HTMLElement | null) {
  if (!figure) return;
  trendFigures.add(figure);
  if (!trendObserver && typeof ResizeObserver !== "undefined")
    trendObserver = new ResizeObserver(updateTrendDensity);
  trendObserver?.observe(figure);
  updateTrendDensity();
  return () => {
    trendObserver?.unobserve(figure);
    trendFigures.delete(figure);
    updateTrendDensity();
  };
}

function subscribeTrendDensity(listener: () => void) {
  trendListeners.add(listener);
  return () => {
    trendListeners.delete(listener);
  };
}

/**
 * A keyboard-reachable horizontal scroll region for a table: cells keep one line,
 * the first column stays visible on narrow screens, and a hidden edge is shaded.
 */
export function ScrollRegion({
  children,
  className,
  label,
}: {
  children: ReactNode;
  className?: string;
  label: string;
}) {
  const ref = useOverflowEdges<HTMLElement>();
  return (
    <section
      aria-label={label}
      className={`table-scroll${className ? ` ${className}` : ""}`}
      ref={ref}
      // biome-ignore lint/a11y/noNoninteractiveTabindex: overflow regions need keyboard access in Safari.
      tabIndex={0}
    >
      {children}
    </section>
  );
}

/**
 * First, middle and last labels under a run of equal columns. The middle label is
 * dropped when it would sit under the labelled peak, which already names its date.
 */
function ColumnAxis({
  labels,
  peakIndex,
}: {
  labels: readonly string[];
  peakIndex?: number;
}) {
  const first = labels[0];
  const last = labels.at(-1);
  if (first === undefined || last === undefined) return null;
  const middleIndex = Math.floor((labels.length - 1) / 2);
  const nearPeak = peakIndex !== undefined && Math.abs(middleIndex - peakIndex) <= 2;
  const middle = labels.length >= 5 && !nearPeak ? labels[middleIndex] : undefined;
  return (
    <div className="trend-axis" aria-hidden="true">
      <span>{first}</span>
      {middle !== undefined ? (
        <span
          className="trend-axis-middle"
          style={{ left: `${(100 * (middleIndex + 0.5)) / labels.length}%` }}
        >
          {middle}
        </span>
      ) : null}
      {labels.length > 1 ? <span>{last}</span> : null}
    </div>
  );
}

/** Short day labels; the first carries its year when the run crosses a year. */
function dayLabels(dates: readonly string[]): string[] {
  const firstYear = dates[0]?.slice(0, 4);
  const lastYear = dates.at(-1)?.slice(0, 4);
  return dates.map((date, index) =>
    index === 0 && firstYear !== lastYear
      ? `${formatDay(date)} ${firstYear}`
      : formatDay(date),
  );
}

/** Shared chart catalog renderer: the same data and semantics are used online/offline. */
export function ActivityCatalog({
  catalog,
  currency,
  trimLeadingDays = true,
}: {
  catalog: DashboardChartCatalog;
  currency?: string;
  /** Drop days before the first measured token, as the headline trend does. */
  trimLeadingDays?: boolean;
}) {
  const [selected, setSelected] = useState<ActivityMetric>(
    catalog.availableMetrics[0] ?? "turns",
  );
  const lastObservedIndex = Math.max(
    0,
    catalog.days.findLastIndex((row) => row.observed),
  );
  const [focusIndex, setFocusIndex] = useState(lastObservedIndex);
  // The headline already draws the overall daily total, so the series opens on
  // its first available breakdown.
  const [breakdown, setBreakdown] = useState<
    "auto" | "overall" | TokenBreakdownDimension
  >("auto");
  const metric = catalog.availableMetrics.includes(selected)
    ? selected
    : catalog.availableMetrics[0];
  const effectiveBreakdown: "overall" | TokenBreakdownDimension =
    breakdown === "overall"
      ? "overall"
      : breakdown !== "auto" && catalog.availableBreakdowns.includes(breakdown)
        ? breakdown
        : (catalog.availableBreakdowns[0] ?? "overall");
  useEffect(() => setFocusIndex(lastObservedIndex), [lastObservedIndex]);
  // Narrow screens scroll the 52-week calendar: open it on the latest weeks.
  const calendarRef = useOverflowEdges<HTMLElement>();
  const calendarEnd = catalog.days.at(-1)?.date;
  useEffect(() => {
    const element = calendarRef.current;
    if (element && calendarEnd) element.scrollLeft = element.scrollWidth;
  }, [calendarRef, calendarEnd]);
  // Costs are fractional amounts; counts and durations keep a floor of one unit.
  const maximum = metric
    ? Math.max(
        ...catalog.days.map((row) => row.values[metric] ?? 0),
        metric === "cost" ? Number.MIN_VALUE : 1,
      )
    : 1;
  const breakdownBuckets: Array<
    TokenSeriesBucket | { id: "overall"; label: "Overall"; kind: "overall" }
  > =
    effectiveBreakdown === "overall"
      ? [{ id: "overall", label: "Overall", kind: "overall" }]
      : (catalog.tokenSeries[0]?.[`${effectiveBreakdown}s`] ?? []);
  // The drawn series starts where the headline trend starts and shares its grain,
  // so both charts put the same dates under the same columns; the table below
  // keeps every day.
  const seriesPoints = catalog.tokenSeries.slice(
    firstPlottedIndex(catalog, trimLeadingDays),
  );
  const tokenSum = catalog.tokenComposition.reduce(
    (sum, [, value]) => sum + Math.max(value, 0),
    0,
  );
  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    const delta =
      event.key === "ArrowRight"
        ? 7
        : event.key === "ArrowLeft"
          ? -7
          : event.key === "ArrowDown"
            ? 1
            : event.key === "ArrowUp"
              ? -1
              : 0;
    if (!delta) return;
    event.preventDefault();
    const next = index + delta;
    const target =
      event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>("button")[
        next
      ];
    if (target) setFocusIndex(next);
    target?.focus();
  };
  return (
    <div className="chart-catalog">
      <div className="catalog-calendar">
        <div className="activity-summary">
          <label>
            Calendar metric{" "}
            <select
              aria-label="Calendar metric"
              disabled={!metric}
              value={metric ?? ""}
              onChange={(event) => setSelected(event.target.value as ActivityMetric)}
            >
              {catalog.availableMetrics.map((option) => (
                <option key={option} value={option}>
                  {ACTIVITY_LABELS[option]}
                </option>
              ))}
            </select>
          </label>
          <span>
            <b>{catalog.currentStreak}</b> current streak
          </span>
          <span>
            <b>{catalog.longestStreak}</b> longest streak
          </span>
        </div>
        <section
          className="calendar-scroll"
          aria-label="Scrollable 52-week UTC activity calendar"
          ref={calendarRef}
        >
          <div className="activity-months" aria-hidden="true">
            {catalog.days
              .filter((row) => row.date.endsWith("-01"))
              .map((row) => (
                <span
                  key={row.date}
                  style={{
                    gridColumn:
                      Math.floor(
                        catalog.days.findIndex((day) => day.date === row.date) / 7,
                      ) + 1,
                  }}
                >
                  {MONTH_ABBREVIATIONS[new Date(`${row.date}T00:00:00Z`).getUTCMonth()]}
                </span>
              ))}
          </div>
          <div className="calendar-body">
            <div className="activity-axis" aria-hidden="true">
              <span style={{ gridRow: 1 }}>Sun</span>
              <span style={{ gridRow: 3 }}>Tue</span>
              <span style={{ gridRow: 5 }}>Thu</span>
              <span style={{ gridRow: 7 }}>Sat</span>
            </div>
            {!metric ? (
              <p className="empty">
                No attributable daily measurements in this selection. Aggregate totals
                remain available below.
              </p>
            ) : (
              <fieldset className="activity-calendar">
                <legend className="sr-only">{`${ACTIVITY_LABELS[metric]} activity, 52 UTC weeks`}</legend>
                {catalog.days.map((row, index) => {
                  const measured = row.values[metric];
                  // An unpriced day has no cost value: it is missing, not zero.
                  const missing = metric === "cost" && measured === undefined;
                  const value = measured ?? 0;
                  const level =
                    row.observed && !missing
                      ? Math.min(4, Math.ceil((4 * value) / maximum))
                      : -1;
                  const description = row.observed
                    ? activityValue(metric, row, currency)
                    : "not in selected range";
                  return (
                    <button
                      aria-label={`${row.date}: ${description}`}
                      className="activity-cell"
                      data-level={level}
                      data-tooltip-edge={
                        index < 7
                          ? "start"
                          : index >= catalog.days.length - 7
                            ? "end"
                            : "middle"
                      }
                      data-tooltip-row-edge={index % 7 === 6 ? "end" : "middle"}
                      data-tooltip={`${row.date}: ${description}`}
                      key={row.date}
                      onKeyDown={(event) => onKeyDown(event, index)}
                      onFocus={() => setFocusIndex(index)}
                      tabIndex={index === focusIndex ? 0 : -1}
                      title={`${row.date}: ${description}`}
                      type="button"
                    />
                  );
                })}
              </fieldset>
            )}
          </div>
        </section>
        <p className="calendar-hint">Latest weeks shown · scroll left for earlier</p>
        <div className="activity-legend">
          <span className="sr-only">Calendar scale</span>
          <span>Missing</span>
          <i data-level="-1" />
          <span>Zero</span>
          <i data-level="0" />
          <span>Low</span>
          <i data-level="2" />
          <span>High</span>
          <i data-level="4" />
        </div>
        <details>
          <summary>Daily values table</summary>
          <div className="table-scroll">
            <table>
              <thead>
                <tr>
                  <th scope="col">UTC date</th>
                  <th scope="col">
                    {metric ? ACTIVITY_LABELS[metric] : "Unavailable"}
                  </th>
                </tr>
              </thead>
              <tbody>
                {metric
                  ? catalog.days
                      .filter((row) => row.observed)
                      .map((row) => (
                        <tr key={row.date}>
                          <th scope="row">{row.date}</th>
                          <td>{activityValue(metric, row, currency)}</td>
                        </tr>
                      ))
                  : null}
              </tbody>
            </table>
          </div>
        </details>
        {/* Rankings sit under the calendar, beside the taller series column. */}
        <div className="catalog-rankings">
          <div>
            <h3>Provider ranking</h3>
            <Bars rows={catalog.rankings.providers} />
          </div>
          <div>
            <h3>Project ranking</h3>
            <Bars rows={catalog.rankings.projects} />
          </div>
        </div>
      </div>
      <div className="catalog-series">
        {catalog.tokenSeries.length ? (
          <div className="token-series-panel">
            <label>
              Token series{" "}
              <select
                aria-label="Token series breakdown"
                value={effectiveBreakdown}
                onChange={(event) =>
                  setBreakdown(
                    event.target.value as "overall" | TokenBreakdownDimension,
                  )
                }
              >
                <option value="overall">Overall</option>
                {catalog.availableBreakdowns.map((option) => (
                  <option key={option} value={option}>
                    By {option}
                  </option>
                ))}
              </select>
            </label>
            <TrendColumns
              emptyText="No timestamped token calls in this selection."
              format={compactCount}
              label={
                effectiveBreakdown === "overall"
                  ? "Tokens"
                  : `Tokens by ${effectiveBreakdown}`
              }
              parts={breakdownBuckets}
              points={seriesPoints.map((point) => {
                const source =
                  effectiveBreakdown === "provider" ? point.providers : point.models;
                return {
                  date: point.date,
                  parts: breakdownBuckets.map((bucket) =>
                    bucket.kind === "overall"
                      ? point.total
                      : (source.find((item) => item.id === bucket.id)?.value ?? 0),
                  ),
                  value: point.total,
                };
              })}
              table={false}
            />
            <div className="activity-legend">
              {breakdownBuckets.map((bucket, index) => (
                <span key={bucket.id}>
                  <i className={`series-color-${index % 6}`} />
                  {bucket.label}
                </span>
              ))}
            </div>
            <details>
              <summary>Token series table</summary>
              <div className="table-scroll">
                <table>
                  <thead>
                    <tr>
                      <th scope="col">UTC date</th>
                      {breakdownBuckets.map((bucket) => (
                        <th key={bucket.id} scope="col">
                          {bucket.label} tokens
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {catalog.tokenSeries.map((point) => {
                      const source =
                        effectiveBreakdown === "provider"
                          ? point.providers
                          : point.models;
                      return (
                        <tr key={point.date}>
                          <th scope="row">{point.date}</th>
                          {breakdownBuckets.map((bucket) => (
                            <td key={bucket.id}>
                              {(bucket.kind === "overall"
                                ? point.total
                                : (source.find((item) => item.id === bucket.id)
                                    ?.value ?? 0)
                              ).toLocaleString("en")}
                            </td>
                          ))}
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </details>
          </div>
        ) : null}
        <TokenComposition rows={catalog.tokenComposition} sum={tokenSum} />
      </div>
    </div>
  );
}

/**
 * One whole split into its four mutually exclusive token counters: a tall segmented
 * bar with the share printed where it fits, and a legend carrying every exact count.
 */
function TokenComposition({
  rows,
  sum,
}: {
  rows: ReadonlyArray<readonly [string, number]>;
  sum: number;
}) {
  const share = (value: number) => (sum > 0 ? (100 * value) / sum : 0);
  const percent = (value: number) => {
    const exact = share(value);
    return exact > 0 && exact < 1 ? "<1%" : `${Math.round(exact)}%`;
  };
  return (
    <div className="token-composition">
      <h3>Token mix</h3>
      {sum > 0 ? (
        <div
          className="token-stack"
          role="img"
          aria-label={`Provider-reported token composition: ${rows
            .map(
              ([label, value]) =>
                `${label} ${value.toLocaleString("en")} (${percent(value)})`,
            )
            .join(", ")}`}
        >
          {rows.map(([label, value], index) =>
            value > 0 ? (
              <div
                key={label}
                className={`token-segment token-segment-${index}`}
                style={{ flexGrow: value }}
                title={`${label}: ${value.toLocaleString("en")} (${percent(value)})`}
              >
                {share(value) >= 12 ? <span>{percent(value)}</span> : null}
              </div>
            ) : null,
          )}
        </div>
      ) : (
        <p className="empty">No token counters in this selection.</p>
      )}
      <ul className="activity-legend token-legend">
        {rows.map(([label, value], index) => (
          <li key={label}>
            <i className={`token-segment-${index}`} aria-hidden="true" />
            {label} <b>{value.toLocaleString("en")}</b>
            {sum > 0 ? <span className="token-share">· {percent(value)}</span> : null}
          </li>
        ))}
      </ul>
    </div>
  );
}

export interface LayoutWidget {
  id: string;
  type: string;
  position: { x: number; y: number };
  size: { width: number; height: number };
}

export function DashboardLayoutGrid({
  editing = false,
  renderEditor,
  renderWidget,
  widgets,
}: {
  editing?: boolean;
  renderEditor?: (widget: LayoutWidget) => ReactNode;
  renderWidget: (type: string) => ReactNode;
  widgets: readonly LayoutWidget[];
}) {
  return (
    <div
      className={`dashboard-layout-grid${editing ? " dashboard-layout-editing" : ""}`}
      data-layout-widget-count={widgets.length}
    >
      {widgets.map((widget) => (
        <div
          className="dashboard-layout-widget"
          data-position-x={widget.position.x}
          data-position-y={widget.position.y}
          data-size-height={widget.size.height}
          data-size-width={widget.size.width}
          data-widget-id={widget.id}
          data-widget-type={widget.type}
          key={widget.id}
          style={
            {
              "--layout-column": widget.position.x + 1,
              "--layout-row": widget.position.y + 1,
              "--layout-width": widget.size.width,
              "--layout-height": widget.size.height,
            } as CSSProperties
          }
        >
          {editing && renderEditor ? renderEditor(widget) : null}
          <div className="dashboard-widget-content">{renderWidget(widget.type)}</div>
        </div>
      ))}
    </div>
  );
}

export interface CostRow {
  label: string;
  kind: "label" | "remainder";
  amount: number | null;
  pricedCalls: number;
  unpricedCalls: number;
  partial: boolean;
}

export type CostBreakdownDimension = "provider" | "project" | "model";

const COST_DIMENSION_LABELS: Record<CostBreakdownDimension, string> = {
  provider: "Provider",
  project: "Project",
  model: "Model",
};

/**
 * Render an estimated-cost breakdown. Unpriced rows read "n/a", partial sums are
 * marked, and the estimate label is always visible next to the values.
 */
export function CostBreakdown({
  basis,
  currency,
  dimensions,
  rowsFor,
}: {
  basis?: string;
  currency: string | undefined;
  dimensions: readonly CostBreakdownDimension[];
  rowsFor: (dimension: CostBreakdownDimension) => CostRow[];
}) {
  const [selected, setSelected] = useState<CostBreakdownDimension>(
    dimensions[0] ?? "provider",
  );
  const dimension = dimensions.includes(selected) ? selected : dimensions[0];
  if (!dimension) return null;
  const rows = rowsFor(dimension);
  const caption = `Estimated cost by ${COST_DIMENSION_LABELS[dimension].toLowerCase()}`;
  return (
    <div className="cost-breakdown">
      <div className="cost-breakdown-head">
        <h3>{caption}</h3>
        {dimensions.length > 1 ? (
          <label>
            Break down by{" "}
            <select
              aria-label="Cost breakdown dimension"
              value={dimension}
              onChange={(event) =>
                setSelected(event.target.value as CostBreakdownDimension)
              }
            >
              {dimensions.map((option) => (
                <option key={option} value={option}>
                  {COST_DIMENSION_LABELS[option]}
                </option>
              ))}
            </select>
          </label>
        ) : null}
      </div>
      <p className="cost-label" title={basis}>
        {COST_ESTIMATE_LABEL} · not an invoice
      </p>
      {rows.length ? (
        <ScrollRegion label={`Scrollable ${caption.toLowerCase()}`}>
          <table>
            <thead>
              <tr>
                <th scope="col">{COST_DIMENSION_LABELS[dimension]}</th>
                <th scope="col">Est. cost</th>
                <th scope="col">Priced calls</th>
                <th scope="col" title="Calls without a list price">
                  Unpriced
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={`${row.kind}:${row.label}`}>
                  <th scope="row" title={row.label}>
                    {row.label}
                  </th>
                  <td>{formatCostSummary(row, currency)}</td>
                  <td>{row.pricedCalls.toLocaleString("en")}</td>
                  <td>{row.unpricedCalls.toLocaleString("en")}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </ScrollRegion>
      ) : (
        <p className="empty">No model calls in this selection.</p>
      )}
    </div>
  );
}

const DELTA_GLYPHS: Record<PeriodChange["direction"], string> = {
  up: "▲",
  down: "▼",
  flat: "■",
};

/** A neutral period-over-period change: direction only, never good or bad. */
export function Delta({ change, label }: { change: PeriodChange; label?: string }) {
  return (
    <small className="metric-delta" data-direction={change.direction}>
      <b aria-hidden="true">{DELTA_GLYPHS[change.direction]}</b>
      {change.text}
      {label ? <span> {label}</span> : null}
    </small>
  );
}

/**
 * Render one metric with an optional semantic caveat. `hero` is the single figure a
 * view leads with, `key` a secondary headline, `readout` one line of a dense list.
 * `title` carries a definition too long to print beside the value.
 */
export function Metric({
  delta,
  deltaLabel,
  help,
  label,
  title,
  value,
  variant,
}: {
  delta?: PeriodChange | null;
  deltaLabel?: string;
  help?: string;
  label: string;
  title?: string;
  value: string;
  variant?: "hero" | "key" | "readout";
}) {
  return (
    <article
      className={`metric-card card${variant ? ` metric-${variant}` : ""}`}
      data-unavailable={isUnavailable(value) ? "true" : undefined}
      title={title}
    >
      <span>{label}</span>
      <strong>{value}</strong>
      {delta ? <Delta change={delta} label={deltaLabel} /> : null}
      {help ? <p>{help}</p> : null}
    </article>
  );
}

/** Keep a trailing " · 11 d" length on the line of the date it qualifies. */
function keepLength(text: string): ReactNode {
  const cut = text.lastIndexOf(" · ");
  if (cut < 0) return text;
  return (
    <>
      {text.slice(0, cut)} <span className="period-length">{text.slice(cut + 1)}</span>
    </>
  );
}

/**
 * Lay out the headline band: the period, one hero figure beside its daily trend,
 * a row of key figures, and a dense readout of secondary measurements.
 */
export function HeadlineBand({
  comparison,
  comparisonTitle,
  hero,
  id,
  keys,
  period,
  readouts,
  trend,
}: {
  comparison?: string | null;
  comparisonTitle?: string;
  hero: ReactNode;
  id?: string;
  keys: ReactNode;
  period: string;
  readouts: ReactNode;
  trend: ReactNode;
}) {
  return (
    <section className="headline" id={id} aria-label="Headline metrics">
      <p className="headline-period">
        <b>{keepLength(period)}</b>
        {comparison ? (
          <span title={comparisonTitle}>{keepLength(comparison)}</span>
        ) : null}
      </p>
      <div className="headline-main">
        {hero}
        {trend}
      </div>
      <div className="headline-keys">{keys}</div>
      <div className="headline-readouts">{readouts}</div>
    </section>
  );
}

const exactCount = (value: number | null | undefined) =>
  value === null || value === undefined || !Number.isFinite(value)
    ? "—"
    : Intl.NumberFormat("en").format(Math.round(value));
const compactCount = (value: number | null | undefined) =>
  value === null || value === undefined || !Number.isFinite(value)
    ? "—"
    : Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 }).format(
        value,
      );

/**
 * Where the drawn token charts start. Without a selected start the catalog spans
 * 52 weeks, so days before the first measured token are dropped; a selected period
 * is drawn whole. The headline trend and the token series share this rule.
 */
function firstPlottedIndex(catalog: DashboardChartCatalog, trim: boolean): number {
  if (!trim) return 0;
  const first = catalog.tokenSeries.findIndex((point) => point.total > 0);
  return first < 0 ? catalog.tokenSeries.length : first;
}

/** The daily token trend of a chart catalog, from its first plotted day. */
export function tokenTrend(
  catalog: DashboardChartCatalog,
  trimLeadingZeros: boolean,
): Array<{ date: string; value: number }> {
  return catalog.tokenSeries
    .slice(firstPlottedIndex(catalog, trimLeadingZeros))
    .map((point) => ({ date: point.date, value: point.total }));
}

/** The headline measurements of one selection, already computed by analytics. */
export interface HeadlineValues {
  activeDays: number;
  activeMs: number;
  closedTurns: number;
  conversations: number;
  cost: { amount: number | null; partial: boolean; unpricedCalls: number };
  dailyPeakTokens: number | null;
  durationP50: number | null;
  modelCalls: number;
  pressureP95: number | null;
  throughput: number;
  tokens: number;
  tokensPerTurn: number | null;
  ttftP50: number | null;
}

/** One short status under the cost figure; the full sentence stays in its title. */
function costMarker(cost: HeadlineValues["cost"]): string {
  const unpriced = cost.unpricedCalls.toLocaleString("en");
  if (cost.amount === null)
    return cost.unpricedCalls ? `${unpriced} unpriced · not zero` : "no list price";
  return cost.partial ? `partial · ${unpriced} unpriced` : "list-price estimate";
}

/**
 * The shared headline band: total tokens lead, beside their daily trend; cost,
 * closed turns, active days and conversations follow with a neutral change against
 * the previous period of equal length when the data covers it; eight secondary
 * measurements close the band as a readout. Every value is computed upstream.
 */
export function HeadlineMetrics({
  activeTimeLabel = "Active time",
  comparison,
  currency,
  id,
  period,
  previous,
  tokensHelp,
  tokensPerTurnTitle,
  trend,
  trendNote,
  values,
}: {
  activeTimeLabel?: string;
  comparison: { label: string; span: string; title?: string } | null;
  currency: string | null | undefined;
  id?: string;
  period: string;
  previous: Pick<
    HeadlineValues,
    "activeDays" | "closedTurns" | "conversations" | "cost" | "tokens"
  > | null;
  tokensHelp: string;
  tokensPerTurnTitle?: string;
  trend: ReadonlyArray<{ date: string; value: number }>;
  trendNote?: string;
  values: HeadlineValues;
}) {
  const change = (current: number | null, before: number | null | undefined) =>
    previous ? periodChange(current, before) : null;
  const deltaLabel = comparison?.label;
  // Costs compare only when every call of both periods has a list price: two
  // partial sums cover different calls and their ratio would mislead.
  const costComparable =
    previous !== null &&
    values.cost.amount !== null &&
    values.cost.unpricedCalls === 0 &&
    previous.cost.unpricedCalls === 0;
  return (
    <HeadlineBand
      comparison={comparison ? `compared with ${comparison.span}` : null}
      comparisonTitle={comparison?.title}
      hero={
        <Metric
          delta={change(values.tokens, previous?.tokens)}
          deltaLabel={deltaLabel}
          help={tokensHelp}
          label="Total tokens"
          value={exactCount(values.tokens)}
          variant="hero"
        />
      }
      id={id}
      keys={
        <>
          <Metric
            delta={
              costComparable ? change(values.cost.amount, previous?.cost.amount) : null
            }
            deltaLabel={deltaLabel}
            help={costMarker(values.cost)}
            label="Est. cost"
            title={costHelp(values.cost)}
            value={formatCost(values.cost.amount, currency)}
            variant="key"
          />
          <Metric
            delta={change(values.closedTurns, previous?.closedTurns)}
            deltaLabel={deltaLabel}
            label="Closed turns"
            value={exactCount(values.closedTurns)}
            variant="key"
          />
          <Metric
            delta={change(values.activeDays, previous?.activeDays)}
            deltaLabel={deltaLabel}
            label="Active days"
            value={exactCount(values.activeDays)}
            variant="key"
          />
          <Metric
            delta={change(values.conversations, previous?.conversations)}
            deltaLabel={deltaLabel}
            label="Conversations"
            value={exactCount(values.conversations)}
            variant="key"
          />
        </>
      }
      period={period}
      readouts={
        <>
          <Metric
            label="Median tokens / turn"
            title={tokensPerTurnTitle}
            value={compactCount(values.tokensPerTurn)}
            variant="readout"
          />
          <Metric
            label="Median TTFT"
            value={formatDuration(values.ttftP50)}
            variant="readout"
          />
          <Metric
            label="Median duration"
            value={formatDuration(values.durationP50)}
            variant="readout"
          />
          <Metric
            label={activeTimeLabel}
            value={formatDuration(values.activeMs)}
            variant="readout"
          />
          <Metric
            label="Daily token peak"
            value={compactCount(values.dailyPeakTokens)}
            variant="readout"
          />
          <Metric
            label="Turn rate"
            value={`${values.throughput.toFixed(1)}/h`}
            variant="readout"
          />
          <Metric
            label="Context pressure p95"
            value={formatPercent(values.pressureP95)}
            variant="readout"
          />
          <Metric
            label="Model calls"
            value={exactCount(values.modelCalls)}
            variant="readout"
          />
        </>
      }
      trend={
        <TrendColumns
          emptyText="No timestamped token calls in this selection; totals only."
          format={compactCount}
          label="Tokens"
          note={trendNote}
          points={trend}
        />
      }
    />
  );
}

const DAY_MS = 86_400_000;

type TrendGrain = "day" | "week" | "month";

interface TrendPoint {
  date: string;
  value: number;
  /** Stacked parts of the value, in the order of the series legend. */
  parts?: readonly number[];
}

interface TrendBucket {
  date: string;
  days: number;
  span: number;
  value: number;
  parts?: number[];
}

interface TrendPart {
  id: string;
  label: string;
}

/** A column per day while it fits, else per UTC week (Monday) or calendar month. */
function trendGrain(days: number, maximumColumns: number): TrendGrain {
  if (days <= maximumColumns) return "day";
  if (Math.ceil(days / 7) + 1 <= maximumColumns) return "week";
  return "month";
}

/**
 * Sum contiguous daily points into UTC weeks (Monday) or months; partial edges are
 * kept and each bucket is dated by its first plotted day, so the axis never names a
 * day outside the period.
 */
export function bucketTrend(
  points: readonly TrendPoint[],
  grain: TrendGrain,
): TrendBucket[] {
  if (grain === "day")
    return points.map((point) => ({
      date: point.date,
      days: 1,
      span: 1,
      value: point.value,
      ...(point.parts ? { parts: [...point.parts] } : {}),
    }));
  const buckets = new Map<string, TrendBucket>();
  for (const point of points) {
    const day = new Date(`${point.date}T00:00:00Z`);
    if (Number.isNaN(day.getTime())) continue;
    const start =
      grain === "week"
        ? new Date(day.getTime() - ((day.getUTCDay() + 6) % 7) * DAY_MS)
        : new Date(Date.UTC(day.getUTCFullYear(), day.getUTCMonth(), 1));
    const span =
      grain === "week"
        ? 7
        : new Date(
            Date.UTC(day.getUTCFullYear(), day.getUTCMonth() + 1, 0),
          ).getUTCDate();
    const key = start.toISOString().slice(0, 10);
    const bucket: TrendBucket = buckets.get(key) ?? {
      date: point.date,
      days: 0,
      span,
      value: 0,
      ...(point.parts ? { parts: point.parts.map(() => 0) } : {}),
    };
    bucket.days += 1;
    bucket.value += point.value;
    point.parts?.forEach((part, index) => {
      if (bucket.parts) bucket.parts[index] = (bucket.parts[index] ?? 0) + part;
    });
    buckets.set(key, bucket);
  }
  return [...buckets.values()];
}

function monthLabel(date: string): string {
  const parsed = new Date(`${date}T00:00:00Z`);
  return Number.isNaN(parsed.getTime())
    ? date
    : `${MONTH_ABBREVIATIONS[parsed.getUTCMonth()]} ${parsed.getUTCFullYear()}`;
}

function bucketTitle(bucket: TrendBucket, grain: TrendGrain): string {
  const value = bucket.value.toLocaleString("en");
  if (grain === "day") return `${bucket.date}: ${value}`;
  const partial =
    bucket.days < bucket.span ? ` (${bucket.days} of ${bucket.span} days)` : "";
  return grain === "week"
    ? `Week from ${bucket.date}: ${value}${partial}`
    : `${monthLabel(bucket.date)}: ${value}${partial}`;
}

/** One rendering of a trend at one grain: columns, peak, reference rule and axis. */
function TrendPlot({
  buckets,
  density,
  format,
  grain,
  label,
  note,
  parts,
}: {
  buckets: readonly TrendBucket[];
  density: "fine" | "coarse";
  format: (value: number) => string;
  grain: TrendGrain;
  label: string;
  note?: string;
  parts?: readonly TrendPart[];
}) {
  const peakIndex = buckets.reduce(
    (best, bucket, index) =>
      bucket.value > (buckets[best]?.value ?? 0) ? index : best,
    0,
  );
  const peak = buckets[peakIndex];
  const first = buckets[0];
  const last = buckets.at(-1);
  if (!peak || !first || !last) return null;
  // A bucket holds contiguous plotted days from its date: announce the real last day.
  const lastDay = new Date(
    Date.parse(`${last.date}T00:00:00Z`) + (last.days - 1) * DAY_MS,
  )
    .toISOString()
    .slice(0, 10);
  const caption = `${label} per UTC ${grain}${note ? ` · ${note}` : ""}`;
  const position = (peakIndex + 0.5) / buckets.length;
  const labels =
    grain === "month"
      ? buckets.map((bucket) => monthLabel(bucket.date))
      : dayLabels(buckets.map((bucket) => bucket.date));
  return (
    <div className="trend-variant" data-density={density} data-grain={grain}>
      <p className="trend-caption">{caption}</p>
      <div
        className="trend-plot"
        role="img"
        aria-label={`${caption}: ${buckets.length} ${grain}s from ${first.date} to ${lastDay}; peak ${format(peak.value)} ${grain === "day" ? "on" : `in the ${grain} from`} ${peak.date}.`}
        style={{ "--trend-count": buckets.length } as CSSProperties}
      >
        {buckets.map((bucket, index) => {
          const share = bucket.value / peak.value;
          return (
            <span
              className="trend-col"
              // Separators only where a column is tall enough to keep every part.
              data-compact={parts && share < 0.2 ? "true" : undefined}
              data-peak={index === peakIndex ? "true" : undefined}
              data-stack={parts ? "true" : undefined}
              data-zero={bucket.value <= 0 ? "true" : undefined}
              key={bucket.date}
              style={
                bucket.value > 0
                  ? // A measured bucket always keeps a visible column.
                    { height: `max(3px, ${100 * share}%)` }
                  : undefined
              }
              title={bucketTitle(bucket, grain)}
            >
              {parts && bucket.value > 0
                ? parts.map((part, partIndex) => {
                    const value = bucket.parts?.[partIndex] ?? 0;
                    // A part without tokens takes no room and no separator.
                    return value > 0 ? (
                      <i
                        className={`series-color-${partIndex % 6}`}
                        key={part.id}
                        style={{ flexGrow: value }}
                        title={`${part.label}: ${value.toLocaleString("en")}`}
                      />
                    ) : null;
                  })
                : null}
            </span>
          );
        })}
        <span
          aria-hidden="true"
          className="trend-peak"
          data-edge={position < 0.12 ? "start" : position > 0.88 ? "end" : undefined}
          style={{ left: `${100 * position}%` }}
        >
          {format(peak.value)}
          <small>
            {grain === "month"
              ? monthLabel(peak.date)
              : grain === "week"
                ? `wk ${formatDay(peak.date)}`
                : formatDay(peak.date)}
          </small>
        </span>
      </div>
      <ColumnAxis labels={labels} peakIndex={peakIndex} />
    </div>
  );
}

/**
 * Columns for one measure: per day while they stay readable, else per UTC week or
 * month, with a coarser rendering for narrow containers. The peak is labelled and
 * ruled, the axis names the first, middle and last buckets, every column has its
 * exact value on hover, and a table carries every daily value for assistive tech.
 */
export function TrendColumns({
  emptyText,
  format,
  label,
  note,
  parts,
  points,
  table = true,
}: {
  emptyText: string;
  format: (value: number) => string;
  label: string;
  note?: string;
  /** Stacked parts drawn in each column, in legend order. */
  parts?: readonly TrendPart[];
  points: readonly TrendPoint[];
  /** A hidden daily table; off when the caller already shows one. */
  table?: boolean;
}) {
  const coarseShown = useSyncExternalStore(
    subscribeTrendDensity,
    () => trendsCoarse,
    () => false,
  );
  if (!points.some((point) => point.value > 0)) {
    return (
      <figure className="trend trend-empty">
        <figcaption>{`${label} per UTC day`}</figcaption>
        <p className="empty">{emptyText}</p>
      </figure>
    );
  }
  const fine = trendGrain(points.length, 120);
  const coarse = trendGrain(points.length, 36);
  return (
    <figure
      className="trend"
      data-coarse={coarseShown ? "true" : undefined}
      data-stack={parts ? "true" : undefined}
      ref={trackTrend}
    >
      <figcaption className="sr-only">{`${label}, ${points.length} UTC days`}</figcaption>
      <TrendPlot
        buckets={bucketTrend(points, fine)}
        density="fine"
        format={format}
        grain={fine}
        label={label}
        note={note}
        parts={parts}
      />
      {coarse !== fine ? (
        <TrendPlot
          buckets={bucketTrend(points, coarse)}
          density="coarse"
          format={format}
          grain={coarse}
          label={label}
          note={note}
          parts={parts}
        />
      ) : null}
      {/* Tables ignore a clipped height, so the hidden table sits in a clipped box. */}
      {table ? (
        <div className="sr-only">
          <table>
            <caption>{`${label} per UTC day`}</caption>
            <thead>
              <tr>
                <th scope="col">UTC date</th>
                <th scope="col">Value</th>
              </tr>
            </thead>
            <tbody>
              {points.map((point) => (
                <tr key={point.date}>
                  <th scope="row">{point.date}</th>
                  <td>{point.value.toLocaleString("en")}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </figure>
  );
}

/** Render a bounded ranking with an exact textual value for every bar. */
export function Bars({
  rows,
  value = (count) => Intl.NumberFormat("en").format(count),
}: {
  rows: Array<[string, number]>;
  value?: (count: number) => string;
}) {
  const maximum = Math.max(...rows.map((row) => row[1]), 1);
  if (!rows.length) return <p className="empty">No matching measurements.</p>;
  return (
    <ul className="bars">
      {rows.slice(0, 10).map(([label, count]) => (
        <li className="bar" key={label} aria-label={`${label}: ${value(count)}`}>
          <span title={label}>{label}</span>
          <div className="track" aria-hidden="true">
            <div className="fill" style={{ width: `${(100 * count) / maximum}%` }} />
          </div>
          <b>{value(count)}</b>
        </li>
      ))}
    </ul>
  );
}

/** Wrap dashboard content in a consistently labelled panel. */
export function Section({
  children,
  note,
  title,
}: {
  children: ReactNode;
  note?: string;
  title: string;
}) {
  return (
    <section className="panel">
      <div className="panel-head">
        <h2>{title}</h2>
        {note ? <span>{note}</span> : null}
      </div>
      {children}
    </section>
  );
}

/** One usage insight: its value, definition, and the providers that cannot report it. */
interface InsightRow {
  /** The coverage behind the value; absent when the definition alone applies. */
  coverage?: InsightCoverage;
  definition: string;
  label: string;
  signal: string;
  value: string;
}

/**
 * Explain which providers cannot report a signal; their value is n/a, not zero.
 * Without any covered provider the counts are not measurements, so none is shown.
 */
function coverageHelp(coverage: InsightCoverage, signal: string, definition: string) {
  const missing = coverage.unavailableProviders;
  if (!coverage.providers.length) {
    return missing.length
      ? `n/a for ${missing.join(", ")}: adapter does not report ${signal}.`
      : `n/a: no adapter reports ${signal}.`;
  }
  return missing.length
    ? `${definition} n/a for ${missing.join(", ")}: adapter does not report ${signal}.`
    : definition;
}

function count(value: number) {
  return value.toLocaleString("en");
}

/** The full sentence for one insight, including the providers that cannot report it. */
function insightHelp(row: InsightRow): string {
  return row.coverage
    ? coverageHelp(row.coverage, row.signal, row.definition)
    : row.definition;
}

/** The definition alone; counts without any covered provider are not measurements. */
function insightDefinition(row: InsightRow): string {
  return row.coverage && !row.coverage.providers.length
    ? `n/a: no adapter reports ${row.signal}.`
    : row.definition;
}

/** Group the signals each set of providers cannot record into one line per set. */
function coverageNotes(rows: readonly InsightRow[]): string[] {
  const bySet = new Map<string, string[]>();
  for (const row of rows) {
    const missing = row.coverage?.unavailableProviders ?? [];
    if (!missing.length) continue;
    const key = [...missing].sort().join(", ");
    const signals = bySet.get(key) ?? [];
    if (!signals.includes(row.signal)) signals.push(row.signal);
    bySet.set(key, signals);
  }
  return [...bySet].map(
    ([providers, signals]) =>
      `n/a for ${providers}: adapter does not report ${signals.join(", ")}.`,
  );
}

function CacheTable({ caption, rows }: { caption: string; rows: CacheInsightRow[] }) {
  if (!rows.length) return null;
  return (
    <ScrollRegion label={`Scrollable ${caption.toLowerCase()}`}>
      <table>
        <caption>{caption}</caption>
        <thead>
          <tr>
            <th scope="col">Label</th>
            <th scope="col">Cache read rate</th>
            <th scope="col">Cache reads</th>
            <th scope="col">Input tokens</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={`${row.kind}:${row.label}`}>
              <th scope="row" title={row.label}>
                {row.label}
              </th>
              <td>{formatInsightRatio(row.rate)}</td>
              <td>{count(row.cacheReadTokens)}</td>
              <td>{count(row.inputTokens)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </ScrollRegion>
  );
}

/**
 * Render the usage insight indicators. Every value is a correlation from
 * content-free metadata; unavailable values read "n/a" and are never zero.
 */
export function UsageInsightsPanel({ insights }: { insights: UsageInsights }) {
  const { aborts, cache, compaction, delegation, pressure, toolRepeats, workItems } =
    insights;
  const lowCacheRate = `${Math.round(100 * INSIGHT_LOW_CACHE_RATE)}%`;
  const rows: InsightRow[] = [
    {
      definition: `Cache reads / input tokens (${count(cache.cacheReadTokens)} of ${count(cache.inputTokens)}).`,
      label: "Cache read rate",
      coverage: cache,
      signal: "cache reads",
      value: formatInsightRatio(cache.rate),
    },
    {
      definition: `Sessions with at least ${count(INSIGHT_LOW_CACHE_MIN_INPUT_TOKENS)} input tokens and under ${lowCacheRate} cache reads.`,
      label: "Low-cache sessions",
      signal: "cache reads",
      value: cache.providers.length
        ? `${count(cache.lowCacheSessions)} of ${count(cache.eligibleSessions)}`
        : "n/a",
    },
    {
      definition: `${count(compaction.events)} compactions over ${count(compaction.turns)} turns; ${count(compaction.frequentSessions)} of ${count(compaction.compactedSessions)} compacted sessions had ${INSIGHT_FREQUENT_COMPACTIONS} or more.`,
      label: "Compactions / 100 turns",
      coverage: compaction,
      signal: "compaction events",
      value:
        compaction.per100Turns === null ? "n/a" : compaction.per100Turns.toFixed(1),
    },
    {
      definition: `${count(pressure.highPressureSessions)} of ${count(pressure.sampledSessions)} sampled sessions reached 80% of the context window.`,
      label: "High context pressure",
      coverage: pressure,
      signal: "context samples",
      value: formatInsightRatio(pressure.share),
    },
    {
      definition: `${count(aborts.abortedTurns)} of ${count(aborts.closedTurns)} closed turns; a technical status, not task quality.`,
      label: "Aborted turns",
      coverage: aborts,
      signal: "aborted turns",
      value: formatInsightRatio(aborts.rate),
    },
    {
      definition: `${count(workItems.failed)} of ${count(workItems.finished)} finished work items.`,
      label: "Failed work items",
      coverage: workItems,
      signal: "failed work items",
      value: formatInsightRatio(workItems.rate),
    },
    {
      definition: toolRepeats.available
        ? `${count(toolRepeats.turnsWithRuns ?? 0)} of ${count(toolRepeats.toolTurns ?? 0)} turns with tools had ${INSIGHT_REPEATED_TOOL_RUN} or more identical consecutive tool calls.`
        : "n/a in share-safe output: tool names are replaced by categories.",
      label: "Repeated tool runs",
      coverage: toolRepeats.available ? toolRepeats : undefined,
      signal: "tool calls attached to turns",
      value: formatInsightRatio(toolRepeats.share),
    },
    {
      definition: `${count(delegation.delegatedTokens)} of ${count(delegation.totalTokens)} measured tokens in ${count(delegation.delegatedSessions)} subagent sessions.`,
      label: "Subagent token share",
      coverage: delegation,
      signal: "subagent relationships",
      value: formatInsightRatio(delegation.share),
    },
  ];
  const notes = coverageNotes(rows);
  return (
    <div className="usage-insights">
      <p className="cost-label">{INSIGHTS_LABEL}</p>
      <div className="mini-grid insight-readouts">
        {rows.map((row) => (
          <Metric
            key={row.label}
            label={row.label}
            title={insightHelp(row)}
            value={row.value}
            variant="readout"
          />
        ))}
      </div>
      <details className="insight-notes">
        <summary>Definitions and coverage</summary>
        <p>{SIGNAL_RULE}</p>
        <dl>
          {rows.map((row) => (
            <div key={row.label}>
              <dt>{row.label}</dt>
              <dd>{insightDefinition(row)}</dd>
            </div>
          ))}
        </dl>
        {notes.map((note) => (
          <p key={note}>{note}</p>
        ))}
      </details>
      <div className="cost-breakdown">
        <CacheTable caption="Cache read rate by model" rows={cache.byModel} />
        <CacheTable caption="Cache read rate by project" rows={cache.byProject} />
        {compaction.trend.length ? (
          <ScrollRegion label="Scrollable weekly compaction trend">
            <table>
              <caption>Weekly compaction trend (UTC weeks)</caption>
              <thead>
                <tr>
                  <th scope="col">Week of</th>
                  <th scope="col">Compactions</th>
                  <th scope="col">Turns</th>
                  <th scope="col">Per 100 turns</th>
                </tr>
              </thead>
              <tbody>
                {compaction.trend.map((week) => (
                  <tr key={week.week}>
                    <th scope="row">{week.week}</th>
                    <td>{count(week.events)}</td>
                    <td>{count(week.turns)}</td>
                    <td>
                      {week.per100Turns === null ? "n/a" : week.per100Turns.toFixed(1)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </ScrollRegion>
        ) : null}
      </div>
    </div>
  );
}

/** One conversation of an explorer page, already formatted for display. */
export interface ConversationCardItem {
  cost: string;
  id: string;
  machine: string;
  models: string;
  project: string;
  provider: string;
  selected?: boolean;
  started: ReactNode;
  tokens: string;
  turns: string;
}

/**
 * The explorer on narrow screens: one card per conversation instead of a table
 * whose nine columns would be cut character by character.
 */
export function ConversationCards({
  disabled = false,
  items,
  onInspect,
}: {
  disabled?: boolean;
  items: readonly ConversationCardItem[];
  onInspect: (id: string) => void;
}) {
  return (
    <div className="conversation-cards">
      {items.map((item) => (
        <article
          aria-current={item.selected ? "true" : undefined}
          className="conversation-card"
          key={item.id}
        >
          <div>
            <strong>{item.project}</strong>
            <span>
              {item.provider} · {item.machine}
            </span>
            <span>{item.models}</span>
            <span>{item.started}</span>
          </div>
          <dl>
            <div>
              <dt>Turns</dt>
              <dd>{item.turns}</dd>
            </div>
            <div>
              <dt>Tokens</dt>
              <dd>{item.tokens}</dd>
            </div>
            <div>
              <dt>Est. cost</dt>
              <dd>{item.cost}</dd>
            </div>
          </dl>
          <button
            className="secondary"
            disabled={disabled}
            type="button"
            onClick={() => onInspect(item.id)}
          >
            Inspect
          </button>
        </article>
      ))}
    </div>
  );
}
