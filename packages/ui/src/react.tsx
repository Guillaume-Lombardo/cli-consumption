import {
  type ActivityDay,
  type ActivityMetric,
  type CacheInsightRow,
  type DashboardChartCatalog,
  type DashboardQuotaSnapshot,
  INSIGHT_FREQUENT_COMPACTIONS,
  INSIGHT_LOW_CACHE_MIN_INPUT_TOKENS,
  INSIGHT_LOW_CACHE_RATE,
  INSIGHT_REPEATED_TOOL_RUN,
  type InsightCoverage,
  type RoutingEstimate,
  type TokenBreakdownDimension,
  type TokenSeriesBucket,
  type UsageInsights,
} from "@cli-consumption/contracts";
import {
  type CSSProperties,
  type KeyboardEvent,
  type ReactNode,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  COST_ESTIMATE_LABEL,
  costHelp,
  formatCost,
  formatCostSummary,
  formatDay,
  formatDuration,
  formatExactCount,
  formatInsightRatio,
  formatPercent,
  formatTimestamp,
  formatTokenCount,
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
let trendObserver: ResizeObserver | null = null;

/*
 * The attribute is set on the DOM, not through React state, so a trend mounted
 * in a narrow slot is coarse from its first frame: React attaches refs during
 * the commit, before the browser paints.
 */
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
  for (const figure of trendFigures) figure.toggleAttribute("data-coarse", coarse);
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
                  // The label, native title and tooltip also spell out the scale level,
                  // so it never rests on the tone alone. The tooltip puts it on a second
                  // line, which keeps it as narrow as the date and value.
                  const scale = level > 0 ? `level ${level} of 4` : "";
                  const labelled = `${row.date}: ${description}${scale ? ` · ${scale}` : ""}`;
                  return (
                    <button
                      aria-label={labelled}
                      className="activity-cell"
                      data-level={level}
                      // In the first and last eight weeks a centred tooltip would overflow the
                      // scrolling calendar at 320 px, so it opens from the cell edge instead.
                      data-tooltip-edge={
                        index < 56
                          ? "start"
                          : index >= catalog.days.length - 56
                            ? "end"
                            : "middle"
                      }
                      // The two-line tooltip opens upward from Wednesday down, inside the
                      // scrolling calendar.
                      data-tooltip-row-edge={index % 7 >= 3 ? "end" : "middle"}
                      data-tooltip={`${row.date}: ${description}${scale ? `\n${scale}` : ""}`}
                      key={row.date}
                      onKeyDown={(event) => onKeyDown(event, index)}
                      onFocus={() => setFocusIndex(index)}
                      tabIndex={index === focusIndex ? 0 : -1}
                      title={labelled}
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
          {/* A sequential scale: each level is further from the page tone. */}
          <span>Low</span>
          <i data-level="1" />
          <i data-level="2" />
          <i data-level="3" />
          <i data-level="4" />
          <span>High</span>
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
            <Bars
              rows={catalog.rankings.providers}
              value={formatTokenCount}
              exact={tokensExact}
            />
          </div>
          <div>
            <h3>Project ranking</h3>
            <Bars
              rows={catalog.rankings.projects}
              value={formatTokenCount}
              exact={tokensExact}
            />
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
              format={formatTokenCount}
              label={
                effectiveBreakdown === "overall"
                  ? "Tokens"
                  : `Tokens by ${effectiveBreakdown}`
              }
              // The overall total is one series: a line on the headline's buckets
              // and axis. A breakdown keeps its stacked columns.
              parts={effectiveBreakdown === "overall" ? undefined : breakdownBuckets}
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
              shape={effectiveBreakdown === "overall" ? "line" : "columns"}
              table={false}
            />
            {effectiveBreakdown === "overall" ? null : (
              <div className="activity-legend">
                {breakdownBuckets.map((bucket, index) => (
                  <span key={bucket.id}>
                    <i className={`series-color-${index % 6}`} />
                    {bucket.label}
                  </span>
                ))}
              </div>
            )}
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
 * Integer percentages of a whole that add up to exactly 100 (largest remainder),
 * so a printed legend never sums to 99 or 101.
 */
export function wholePercentages(values: readonly number[]): number[] {
  const sum = values.reduce((total, value) => total + Math.max(value, 0), 0);
  if (!(sum > 0)) return values.map(() => 0);
  const exact = values.map((value) => (100 * Math.max(value, 0)) / sum);
  const floors = exact.map(Math.floor);
  let missing = 100 - floors.reduce((total, value) => total + value, 0);
  const order = exact
    .map((value, index) => ({ index, rest: value - Math.floor(value) }))
    .sort((left, right) => right.rest - left.rest || left.index - right.index);
  for (const { index } of order) {
    if (missing <= 0) break;
    floors[index] = (floors[index] ?? 0) + 1;
    missing -= 1;
  }
  return floors;
}

/** An annular sector from one angle to another, in a 100 x 100 box. */
function ringSector(from: number, to: number, outer = 48, inner = 31): string {
  const point = (radius: number, angle: number) => {
    const radians = ((angle - 90) * Math.PI) / 180;
    return `${(50 + radius * Math.cos(radians)).toFixed(3)} ${(50 + radius * Math.sin(radians)).toFixed(3)}`;
  };
  const large = to - from > 180 ? 1 : 0;
  return [
    `M ${point(outer, from)}`,
    `A ${outer} ${outer} 0 ${large} 1 ${point(outer, to)}`,
    `L ${point(inner, to)}`,
    `A ${inner} ${inner} 0 ${large} 0 ${point(inner, from)}`,
    "Z",
  ].join(" ");
}

/** The tone of the unattributed part: a neutral hatch with its own outline. */
const UNATTRIBUTED_TONE = 4;

/**
 * One whole split into its mutually exclusive token counters (ADR 0006): input,
 * cache reads, visible output, reasoning output and, when a provider reports
 * tokens without a category, unattributed tokens. They never overlap, so the ring
 * adds up to the headline total printed at its centre. A legend carries every
 * exact count and its share. The shares add up to 100%; a share under 1% reads
 * "<1%" and its neighbour ">99%" rather than 0% and 100%.
 */
function TokenComposition({
  rows,
  sum,
}: {
  rows: ReadonlyArray<readonly [string, number]>;
  sum: number;
}) {
  const shares = wholePercentages(rows.map(([, value]) => value));
  // A count is never shown as 0% or as the whole: a non-zero share that rounds
  // to 0 reads "<1%", and the share beside it that rounds to 100 reads ">99%".
  const percent = (value: number, index: number) => {
    const rounded = shares[index] ?? 0;
    if (value > 0 && rounded === 0) return "<1%";
    if (rounded === 100 && value < sum) return ">99%";
    return `${rounded}%`;
  };
  const drawn = rows.filter(([, value]) => value > 0).length;
  // A gap between sectors, never wider than a small sector itself.
  const gap = drawn > 1 ? 1.6 : 0;
  // One hatch per ring, shared by its sector and its legend swatch.
  const hatch = `token-hatch-${useId().replace(/[^A-Za-z0-9_-]/g, "")}`;
  const tone = (label: string, index: number) =>
    label === "Unattributed" ? UNATTRIBUTED_TONE : index;
  const swatch = (label: string, index: number) => (
    <i aria-hidden="true" className={`token-segment-${tone(label, index)}`}>
      {tone(label, index) === UNATTRIBUTED_TONE ? (
        <svg aria-hidden="true" focusable="false" viewBox="0 0 9 11">
          <rect fill={`url(#${hatch})`} height="11" width="9" />
        </svg>
      ) : null}
    </i>
  );
  let angle = 0;
  const sectors = rows.map(([label, value], index) => {
    const sweep = sum > 0 ? (360 * Math.max(value, 0)) / sum : 0;
    const from = angle;
    angle += sweep;
    if (!(value > 0)) return null;
    const visible = Math.max(sweep - gap, Math.min(sweep, 0.8));
    const to = from + Math.min(visible, 359.99);
    return (
      <path
        className={`mix-sector token-segment-${tone(label, index)}`}
        d={ringSector(from + (sweep - (to - from)) / 2, to + (sweep - (to - from)) / 2)}
        fill={tone(label, index) === UNATTRIBUTED_TONE ? `url(#${hatch})` : undefined}
        key={label}
      >
        <title>{`${label}: ${value.toLocaleString("en")} (${percent(value, index)})`}</title>
      </path>
    );
  });
  return (
    <div className="token-composition">
      <h3>Token mix</h3>
      {sum > 0 ? (
        <div className="token-mix">
          <div
            className="token-ring"
            role="img"
            // The parts are read once, from the legend below.
            aria-label={`Provider-reported token composition, ${sum.toLocaleString("en")} tokens`}
          >
            <svg aria-hidden="true" focusable="false" viewBox="0 0 100 100">
              <defs>
                <pattern
                  height="3"
                  id={hatch}
                  patternTransform="rotate(45)"
                  patternUnits="userSpaceOnUse"
                  width="3"
                >
                  <rect className="mix-hatch-ground" height="3" width="3" />
                  <line className="mix-hatch-line" x1="0.6" x2="0.6" y1="0" y2="3" />
                </pattern>
              </defs>
              {sectors}
            </svg>
            <p aria-hidden="true" title={`${sum.toLocaleString("en")} tokens`}>
              <b>{formatTokenCount(sum)}</b>
              <span>tokens</span>
            </p>
          </div>
          <ul className="activity-legend token-legend">
            {rows.map(([label, value], index) => (
              <li key={label}>
                {swatch(label, index)}
                <span className="token-label">{label}</span>
                <b>
                  <TokenCount value={value} />
                </b>
                <span className="token-share">{percent(value, index)}</span>
              </li>
            ))}
          </ul>
        </div>
      ) : (
        <>
          <p className="empty">No token counters in this selection.</p>
          <ul className="activity-legend token-legend">
            {rows.map(([label, value], index) => (
              <li key={label}>
                {swatch(label, index)}
                <span className="token-label">{label}</span>
                <b>
                  <TokenCount value={value} />
                </b>
              </li>
            ))}
          </ul>
        </>
      )}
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
  exact,
  help,
  label,
  reserveDelta = false,
  title,
  value,
  variant,
}: {
  delta?: PeriodChange | null;
  deltaLabel?: string;
  help?: string;
  label: string;
  /** Keep the change line's room while a comparison is still expected. */
  reserveDelta?: boolean;
  title?: string;
  value: string;
  /** The full value behind a compact one: the figure's title and accessible text. */
  exact?: string;
  variant?: "hero" | "key" | "readout";
}) {
  return (
    <article
      className={`metric-card card${variant ? ` metric-${variant}` : ""}`}
      data-unavailable={isUnavailable(value) ? "true" : undefined}
      title={title}
    >
      <span>{label}</span>
      <strong>{exact ? <ExactValue exact={exact} value={value} /> : value}</strong>
      {/* A key figure's caveat ("partial · 1 unpriced") stays under its figure;
          the change, or the room kept for it, comes after. */}
      {variant === "key" && help ? <p>{help}</p> : null}
      {delta ? (
        <Delta change={delta} label={deltaLabel} />
      ) : reserveDelta ? (
        <small aria-hidden="true" className="metric-reserve">
          &nbsp;
        </small>
      ) : null}
      {variant !== "key" && help ? <p>{help}</p> : null}
    </article>
  );
}

/**
 * Keep a " · 11 d" length on the line of the date it qualifies; any note after it
 * ("…, outside the export (…)") wraps freely.
 */
function keepLength(text: string): ReactNode {
  const match = /^(.*) (· \d+ d)(.*)$/.exec(text);
  if (!match) return text;
  return (
    <>
      {match[1]} <span className="period-length">{match[2]}</span>
      {match[3]}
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
  pendingComparison,
  period,
  readouts,
  trend,
}: {
  comparison?: string | null;
  comparisonTitle?: string;
  /** Room kept on phones for a comparison line still on its way. */
  pendingComparison?: string | null;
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
        ) : pendingComparison ? (
          <span aria-hidden="true" className="period-reserve">
            {keepLength(pendingComparison)}
          </span>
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
/** An exact token count with its unit, for titles and accessible names. */
export const tokensExact = (count: number) => `${formatExactCount(count)} tokens`;
const maybeTokensExact = (count: number | null | undefined) =>
  count === null || count === undefined || !Number.isFinite(count)
    ? undefined
    : tokensExact(count);

/**
 * A token count written compactly (4.56M) with its exact value as its title and
 * accessible text, so a reader and a screen reader both get the full number.
 */
export function TokenCount({ value }: { value: number | null | undefined }) {
  const exact = maybeTokensExact(value);
  if (!exact) return <>{formatTokenCount(value)}</>;
  return <ExactValue exact={exact} value={formatTokenCount(value)} />;
}

/**
 * A compact value shown to the eye with its exact value as the only accessible
 * text: the title sits on the hidden compact text, so it is never read twice. The
 * wrapper anchors the hidden text, so it never escapes a scrolling table or card.
 */
function ExactValue({ exact, value }: { exact: string; value: string }) {
  if (exact === value) return <>{value}</>;
  return (
    <span className="exact-value">
      <span aria-hidden="true" title={exact}>
        {value}
      </span>
      <span className="sr-only">{exact}</span>
    </span>
  );
}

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
  throughput: { perHour: number | null; coverage: number | null };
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
  pendingComparison = null,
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
  /**
   * The previous period of a comparison still on its way: its line and the
   * change lines keep their room on phones, so nothing moves when it lands. A
   * shown comparison keeps the change lines' room for figures without a change.
   */
  pendingComparison?: string | null;
  tokensHelp: string;
  tokensPerTurnTitle?: string;
  trend: ReadonlyArray<{ date: string; value: number }>;
  trendNote?: string;
  values: HeadlineValues;
}) {
  const change = (current: number | null, before: number | null | undefined) =>
    previous ? periodChange(current, before) : null;
  const deltaLabel = comparison?.label;
  // On phones every key figure keeps a change line while a comparison is shown or
  // on its way, so a figure without a computable change does not move the rest.
  const reserveChanges = Boolean(comparison) || Boolean(pendingComparison);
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
      pendingComparison={
        !comparison && pendingComparison ? `compared with ${pendingComparison}` : null
      }
      hero={
        <Metric
          delta={change(values.tokens, previous?.tokens)}
          deltaLabel={deltaLabel}
          help={tokensHelp}
          reserveDelta={reserveChanges}
          label="Total tokens"
          exact={maybeTokensExact(values.tokens)}
          value={formatTokenCount(values.tokens)}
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
            reserveDelta={reserveChanges}
            help={costMarker(values.cost)}
            label="Est. cost"
            title={costHelp(values.cost)}
            value={formatCost(values.cost.amount, currency)}
            variant="key"
          />
          <Metric
            delta={change(values.closedTurns, previous?.closedTurns)}
            deltaLabel={deltaLabel}
            reserveDelta={reserveChanges}
            label="Closed turns"
            value={exactCount(values.closedTurns)}
            variant="key"
          />
          <Metric
            delta={change(values.activeDays, previous?.activeDays)}
            deltaLabel={deltaLabel}
            reserveDelta={reserveChanges}
            label="Active days"
            value={exactCount(values.activeDays)}
            variant="key"
          />
          <Metric
            delta={change(values.conversations, previous?.conversations)}
            deltaLabel={deltaLabel}
            reserveDelta={reserveChanges}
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
            exact={maybeTokensExact(values.tokensPerTurn)}
            value={formatTokenCount(values.tokensPerTurn)}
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
            exact={maybeTokensExact(values.dailyPeakTokens)}
            value={formatTokenCount(values.dailyPeakTokens)}
            variant="readout"
          />
          <Metric
            label="Turn rate"
            value={
              values.throughput.perHour === null
                ? "n/a"
                : `${values.throughput.perHour.toFixed(1)}/h${values.throughput.coverage === 1 ? "" : " · partial"}`
            }
            title={
              values.throughput.coverage === null
                ? undefined
                : `Timing covers ${formatInsightRatio(values.throughput.coverage)} of closed turns.`
            }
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
          format={formatTokenCount}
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

/** Above this many buckets a line keeps only its peak and last points marked. */
const LINE_DOT_LIMIT = 40;

/**
 * The same buckets as the columns, drawn as a line through each bucket centre, so
 * the axis and the peak label stay where the columns would put them. Points are
 * marked while they stay apart; each keeps its exact value on hover.
 */
function TrendLine({
  buckets,
  grain,
  peak,
  peakIndex,
}: {
  buckets: readonly TrendBucket[];
  grain: TrendGrain;
  peak: number;
  peakIndex: number;
}) {
  const count = buckets.length;
  const height = (value: number) => (peak > 0 ? Math.max(0, value) / peak : 0);
  const marked = (index: number) =>
    count <= LINE_DOT_LIMIT || index === peakIndex || index === count - 1;
  return (
    <span className="trend-area">
      <svg
        aria-hidden="true"
        className="trend-path"
        focusable="false"
        preserveAspectRatio="none"
        viewBox={`0 0 ${count} 100`}
      >
        <polyline
          points={buckets
            .map(
              (bucket, index) => `${index + 0.5},${100 - 100 * height(bucket.value)}`,
            )
            .join(" ")}
          vectorEffect="non-scaling-stroke"
        />
      </svg>
      {buckets.map((bucket, index) =>
        marked(index) ? (
          <span
            className="trend-dot"
            data-peak={index === peakIndex ? "true" : undefined}
            // A day without tokens keeps a small hollow point, so active days stand out.
            data-zero={bucket.value > 0 ? undefined : "true"}
            key={bucket.date}
            style={{
              bottom: `${100 * height(bucket.value)}%`,
              left: `${(100 * (index + 0.5)) / count}%`,
            }}
            title={bucketTitle(bucket, grain)}
          />
        ) : null,
      )}
    </span>
  );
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
  shape = "columns",
}: {
  buckets: readonly TrendBucket[];
  density: "fine" | "coarse";
  format: (value: number) => string;
  grain: TrendGrain;
  label: string;
  note?: string;
  parts?: readonly TrendPart[];
  shape?: "columns" | "line";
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
    <div
      className="trend-variant"
      data-density={density}
      data-grain={grain}
      data-shape={shape}
    >
      <p className="trend-caption">{caption}</p>
      <div
        className="trend-plot"
        role="img"
        aria-label={`${caption}: ${buckets.length} ${grain}s from ${first.date} to ${lastDay}; peak ${formatExactCount(peak.value)} ${grain === "day" ? "on" : `in the ${grain} from`} ${peak.date}.`}
        style={{ "--trend-count": buckets.length } as CSSProperties}
      >
        {shape === "line" ? (
          <TrendLine
            buckets={buckets}
            grain={grain}
            peak={peak.value}
            peakIndex={peakIndex}
          />
        ) : null}
        {shape === "line"
          ? null
          : buckets.map((bucket, index) => {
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
          title={bucketTitle(peak, grain)}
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
  shape = "columns",
  table = true,
}: {
  emptyText: string;
  format: (value: number) => string;
  label: string;
  note?: string;
  /** Stacked parts drawn in each column, in legend order. */
  parts?: readonly TrendPart[];
  points: readonly TrendPoint[];
  /** A single series may be drawn as a line on the same buckets and axis. */
  shape?: "columns" | "line";
  /** A hidden daily table; off when the caller already shows one. */
  table?: boolean;
}) {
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
      data-shape={shape}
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
        shape={shape}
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
          shape={shape}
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
  exact = value,
}: {
  rows: Array<[string, number]>;
  value?: (count: number) => string;
  /** The full value behind a compact one: each bar's title and accessible name. */
  exact?: (count: number) => string;
}) {
  const maximum = Math.max(...rows.map((row) => row[1]), 1);
  if (!rows.length) return <p className="empty">No matching measurements.</p>;
  return (
    <ul className="bars">
      {rows.slice(0, 10).map(([label, count]) => (
        <li className="bar" key={label}>
          <span title={label}>{label}</span>
          <div className="track" aria-hidden="true">
            <div className="fill" style={{ width: `${(100 * count) / maximum}%` }} />
          </div>
          <b>
            <ExactValue exact={exact(count)} value={value(count)} />
          </b>
        </li>
      ))}
    </ul>
  );
}

const statusLabel = (status: string) => status.replaceAll("_", " ");

/** The smallest share of a gauge track a non-zero status keeps, so it stays visible. */
const GAUGE_MIN_SHARE = 1.5;

/**
 * Gauge segment widths in percent of the track: proportional to their counts, with
 * a non-zero count kept at GAUGE_MIN_SHARE at least and the rest scaled to fit.
 */
export function gaugeShares(values: readonly number[]): number[] {
  const total = values.reduce((sum, value) => sum + value, 0);
  if (!(total > 0)) return values.map(() => 0);
  const exact = values.map((value) => (100 * value) / total);
  // Scaling the others down can push one of them under the floor: repeat until
  // every non-zero share is at the floor or above it.
  const floored = exact.map(() => false);
  for (;;) {
    const reserved = floored.filter(Boolean).length * GAUGE_MIN_SHARE;
    const rest = exact.reduce(
      (sum, share, index) => sum + (floored[index] ? 0 : share),
      0,
    );
    const shares = exact.map((share, index) =>
      floored[index]
        ? GAUGE_MIN_SHARE
        : rest > 0
          ? (share * (100 - reserved)) / rest
          : 0,
    );
    const under = shares.findIndex(
      (share, index) => !floored[index] && share > 0 && share < GAUGE_MIN_SHARE,
    );
    if (under < 0) return shares;
    floored[under] = true;
  }
}

/**
 * A gauge rectangle's box: the percentage attributes place it without CSS, and the
 * CSS geometry properties first take the 2px gaps out of the track, then share
 * what remains, so a status at the 1.5% floor keeps that share of the usable
 * width. An outlined tone is inset by half its stroke, so the stroke stays inside.
 */
function gaugeBox(
  start: number,
  width: number,
  index: number,
  count: number,
  inset: number,
) {
  const gaps = 2 * (count - 1);
  const fraction = (share: number) => Number((share / 100).toFixed(6));
  return {
    height: "100%",
    style: {
      height: `calc(100% - ${2 * inset}px)`,
      width: `calc((100% - ${gaps}px) * ${fraction(width)} - ${2 * inset}px)`,
      x: `calc((100% - ${gaps}px) * ${fraction(start)} + ${2 * index + inset}px)`,
      y: `${inset}px`,
    } as CSSProperties,
    width: `${width}%`,
    x: `${start}%`,
  };
}

/**
 * Turn outcomes as one segmented gauge: the completed share leads ("6 / 8
 * completed"), every other status follows as a labelled segment, and each count
 * is printed under the track. The track is inline SVG; the numbers stay HTML. A
 * technical status, never a quality score.
 */
export function CompletionGauge({
  rows,
}: {
  rows: ReadonlyArray<readonly [string, number]>;
}) {
  const total = rows.reduce((sum, [, value]) => sum + Math.max(value, 0), 0);
  if (!(total > 0)) return <p className="empty">No matching measurements.</p>;
  const completed = rows.find(([status]) => status === "completed")?.[1] ?? 0;
  // Completed is the solid signal; the other statuses take the neutral, tint and
  // outline tones in descending count.
  const ordered: Array<readonly [string, number, number]> = [
    ...(completed > 0 ? [["completed", completed, 0] as const] : []),
    ...rows
      .filter(([status, value]) => status !== "completed" && value > 0)
      .map(
        ([status, value], index) => [status, value, Math.min(3, index + 1)] as const,
      ),
  ];
  const shares = gaugeShares(ordered.map(([, value]) => value));
  const starts = shares.map((_, index) =>
    shares.slice(0, index).reduce((sum, share) => sum + share, 0),
  );
  const share = formatPercent((100 * completed) / total);
  const summary = `${completed.toLocaleString("en")} / ${total.toLocaleString("en")} completed`;
  return (
    <div className="gauge completion-gauge">
      <p className="gauge-figure">
        <b>{summary}</b> <span>{share}</span>
      </p>
      <svg
        className="gauge-track gauge-svg"
        role="img"
        aria-label={`Turn outcomes: ${summary} (${share}); ${ordered
          .map(
            ([status, value]) => `${statusLabel(status)} ${value.toLocaleString("en")}`,
          )
          .join(", ")}.`}
      >
        {ordered.map(([status, value, tone], index) => (
          <rect
            className={`gauge-segment status-${tone}`}
            key={status}
            rx="2"
            {...gaugeBox(
              starts[index] ?? 0,
              shares[index] ?? 0,
              index,
              ordered.length,
              tone >= 2 ? 0.5 : 0,
            )}
          >
            <title>{`${statusLabel(status)}: ${value.toLocaleString("en")}`}</title>
          </rect>
        ))}
      </svg>
      <ul className="activity-legend gauge-legend">
        {ordered.map(([status, value, tone]) => (
          <li key={status}>
            <i aria-hidden="true" className={`status-${tone}`} />
            {statusLabel(status)} <b>{value.toLocaleString("en")}</b>
          </li>
        ))}
      </ul>
    </div>
  );
}

/**
 * A label's position on a 0–100% track: its own `position`% point sits on the
 * mark, so it starts at the mark near 0%, centres at 50% and ends at it near 100%,
 * and never leaves the track whatever its width.
 */
const trackAnchor = (position: number): CSSProperties => ({
  left: `${position}%`,
  transform: `translateX(-${position}%)`,
});

/**
 * Context pressure on one 0–100% track drawn as inline SVG: the median fills it,
 * the p95 is a tick, and both values are written at their marks in HTML.
 * Pressures are percentages of the context window; a value above 100% is drawn at
 * the end of the track, which then carries a saturation mark, and an unmeasured
 * value draws no mark.
 */
export function PressureGauge({
  median,
  p95,
}: {
  median: number | null;
  p95: number | null;
}) {
  const measured = (value: number | null): value is number =>
    value !== null && Number.isFinite(value);
  const clamp = (value: number | null) =>
    measured(value) ? Math.min(100, Math.max(0, value)) : null;
  const middle = clamp(median);
  const high = clamp(p95);
  if (middle === null && high === null)
    return <p className="empty">No context samples in this selection.</p>;
  const beyond = [median, p95].some((value) => measured(value) && value > 100);
  return (
    <div className="gauge pressure-gauge">
      <div
        className="pressure-plot"
        role="img"
        aria-label={`Context pressure: median ${formatPercent(median)}, p95 ${formatPercent(p95)} of the context window${beyond ? "; values above 100% end the track" : ""}.`}
      >
        {high !== null ? (
          <span className="pressure-mark pressure-p95" style={trackAnchor(high)}>
            p95 <b>{formatPercent(p95)}</b>
          </span>
        ) : null}
        <svg className="pressure-track gauge-svg" aria-hidden="true">
          <rect
            className="pressure-frame"
            height="14"
            style={{ width: "calc(100% - 1px)" } as CSSProperties}
            width="100%"
            x="0.5"
            y="5.5"
          />
          {middle !== null ? (
            <rect
              className="gauge-segment status-0 pressure-fill"
              height="15"
              width={`${middle}%`}
              y="5"
            />
          ) : null}
          {beyond ? (
            <svg
              aria-hidden="true"
              className="pressure-saturated"
              overflow="visible"
              x="100%"
            >
              <path d="M-12 6.5 L-5 12.5 L-12 18.5 Z" />
            </svg>
          ) : null}
          {high !== null ? (
            <g className="pressure-tick" data-position={high}>
              <line
                className="pressure-tick-halo"
                x1={`${high}%`}
                x2={`${high}%`}
                y1="0"
                y2="25"
              />
              <line
                className="pressure-tick-mark"
                x1={`${high}%`}
                x2={`${high}%`}
                y1="2"
                y2="23"
              />
            </g>
          ) : null}
        </svg>
        {middle !== null ? (
          <span className="pressure-mark pressure-median" style={trackAnchor(middle)}>
            median <b>{formatPercent(median)}</b>
          </span>
        ) : null}
      </div>
      <div className="trend-axis pressure-axis" aria-hidden="true">
        <span>0%</span>
        <span className="trend-axis-middle" style={{ left: "50%" }}>
          50%
        </span>
        <span>100%</span>
      </div>
    </div>
  );
}

type CompactionWeek = UsageInsights["compaction"]["trend"][number];

/**
 * Written values are chosen for a plot width, in px, where a digit of the
 * 0.6875rem label font is 7px wide: two values are both written only when they
 * stay 4px apart there, so they never overlap on a wider plot. The narrowest plot
 * is 280px, on a 320px screen; wider plots, measured by a container query, write
 * the values that clear each other at their own width.
 */
export const LABEL_PLOT_TIERS = [280, 440, 640, 960] as const;
const LABEL_PLOT_PX = LABEL_PLOT_TIERS[0];
const LABEL_CHAR_PX = 7;
const LABEL_GAP_PX = 4;
/** How far an edge value may reach past its point: the plot's side inset. */
const LABEL_EDGE_PX = 4;

/**
 * A value too wide to centre on its point within the narrowest plot is anchored
 * to the plot's edge instead: it starts, or ends, just past its point.
 */
export function labelEdge(
  label: string,
  column: number,
  count: number,
): "start" | "end" | undefined {
  const centre = ((column + 0.5) * LABEL_PLOT_PX) / Math.max(1, count);
  const half = (label.length * LABEL_CHAR_PX) / 2;
  if (centre < half) return "start";
  if (LABEL_PLOT_PX - centre < half) return "end";
  return undefined;
}

/** Where a written value sits, in px, on a plot `plotPx` wide. */
function labelSpan(
  label: string,
  column: number,
  count: number,
  plotPx: number,
): [number, number] {
  const centre = ((column + 0.5) * plotPx) / Math.max(1, count);
  const width = label.length * LABEL_CHAR_PX;
  const edge = labelEdge(label, column, count);
  if (edge === "start") return [centre - LABEL_EDGE_PX, centre - LABEL_EDGE_PX + width];
  if (edge === "end") return [centre + LABEL_EDGE_PX - width, centre + LABEL_EDGE_PX];
  return [centre - width / 2, centre + width / 2];
}

/**
 * The plot's drawing height, in px: 7.5rem less its 1.6rem top and 1.1rem foot.
 * A written value's plate is one 16.5px line (1.5 × 11px), 0.15rem wider on each side than its
 * digits, and sits 0.45rem above its point or 0.4rem under it; an `n/a` sits
 * 0.2rem above the zero line.
 */
const LABEL_PLOT_HEIGHT_PX = 76.8;
const LABEL_LINE_PX = 16.5;
const LABEL_PLATE_PX = 2.4;
const LABEL_ABOVE_PX = 7.2;
const LABEL_BELOW_PX = 6.4;
const LABEL_MISSING_PX = 3.2;

/** Each week's point and where its value is written. */
export interface PointMarks {
  /** The point's height as a share of the peak; null when the week has no point. */
  heights: readonly (number | null)[];
  /** Whether the value is written under its point. */
  below: readonly boolean[];
}

/**
 * Whether the plate of the value at `index`, written above or `below` its point,
 * would cover another week's point or its halo on a plot `plotPx` wide.
 */
export function coversPoint(
  index: number,
  below: boolean,
  labels: readonly string[],
  columns: readonly number[],
  count: number,
  heights: readonly (number | null)[],
  plotPx: number = LABEL_PLOT_PX,
): boolean {
  const week = plotPx / Math.max(1, count);
  const radius = Math.min(4, 0.3 * week) + Math.min(2, 0.2 * week);
  const [start, end] = labelSpan(
    labels[index] ?? "",
    columns[index] ?? index,
    count,
    plotPx,
  );
  const own = heights[index];
  const y = own === null || own === undefined ? 0 : own * LABEL_PLOT_HEIGHT_PX;
  const [bottom, top] =
    own === null || own === undefined
      ? [LABEL_MISSING_PX, LABEL_MISSING_PX + LABEL_LINE_PX]
      : below
        ? [y - LABEL_BELOW_PX - LABEL_LINE_PX, y - LABEL_BELOW_PX]
        : [y + LABEL_ABOVE_PX, y + LABEL_ABOVE_PX + LABEL_LINE_PX];
  return heights.some((height, other) => {
    if (other === index || height === null) return false;
    const x = ((columns[other] ?? other) + 0.5) * week;
    const pointY = height * LABEL_PLOT_HEIGHT_PX;
    return (
      x + radius > start - LABEL_PLATE_PX &&
      x - radius < end + LABEL_PLATE_PX &&
      pointY + radius > bottom &&
      pointY - radius < top
    );
  });
}

/**
 * The values to write on a line of `count` columns, `plotPx` wide: the latest
 * first, then the peak, then the others from latest to earliest, each kept only
 * when it clears every value already kept and, given the points, when its plate
 * covers no other point.
 */
export function writtenValues(
  labels: readonly string[],
  columns: readonly number[],
  count: number,
  peak: number,
  plotPx: number = LABEL_PLOT_PX,
  marks?: PointMarks,
): Set<number> {
  const span = (index: number) =>
    labelSpan(labels[index] ?? "", columns[index] ?? index, count, plotPx);
  const last = labels.length - 1;
  const order = [last, peak, ...labels.map((_label, index) => last - index)];
  const kept = new Set<number>();
  for (const index of order) {
    if (index < 0 || kept.has(index)) continue;
    const [start, end] = span(index);
    const clear = [...kept].every((other) => {
      const [otherStart, otherEnd] = span(other);
      return end + LABEL_GAP_PX <= otherStart || otherEnd + LABEL_GAP_PX <= start;
    });
    const covers =
      marks !== undefined &&
      coversPoint(
        index,
        marks.below[index] ?? false,
        labels,
        columns,
        count,
        marks.heights,
        plotPx,
      );
    if (clear && !covers) kept.add(index);
  }
  return kept;
}
/** A longer span of weeks is not laid out on a weekly grid. */
const WEEK_SPAN_LIMIT = 520;
const WEEK_MS = 7 * 86_400_000;

/** Where the reported weeks sit on the time axis. */
export interface WeekLayout {
  /** One axis column per UTC week from the first to the last reported week. */
  columns: string[];
  /** The column of each reported week, in order. */
  positions: number[];
  /**
   * Whether two reported weeks one column apart may be joined. False when the
   * weeks are not ascending Mondays-style dates one week apart: each is then
   * drawn on its own column and never joined.
   */
  joined: boolean;
}

/**
 * Lay the reported weeks out at their real distance: a week with no turn is not
 * reported, so it becomes an empty column and the line never crosses it. Input
 * that is not an ascending weekly grid is drawn as reported, without joins.
 */
export function weekLayout(trend: readonly CompactionWeek[]): WeekLayout {
  const times = trend.map((week) => Date.parse(`${week.week}T00:00:00Z`));
  const first = times[0] ?? Number.NaN;
  const last = times.at(-1) ?? Number.NaN;
  const gridded =
    times.length > 0 &&
    times.every(
      (time, index) =>
        Number.isFinite(time) &&
        new Date(time).toISOString().slice(0, 10) === trend[index]?.week &&
        (time - first) % WEEK_MS === 0 &&
        (index === 0 || time > (times[index - 1] ?? time)),
    ) &&
    (last - first) / WEEK_MS <= WEEK_SPAN_LIMIT;
  if (!gridded)
    return {
      columns: trend.map((week) => week.week),
      positions: trend.map((_week, index) => index),
      joined: false,
    };
  return {
    columns: Array.from({ length: (last - first) / WEEK_MS + 1 }, (_column, index) =>
      new Date(first + index * WEEK_MS).toISOString().slice(0, 10),
    ),
    positions: times.map((time) => (time - first) / WEEK_MS),
    joined: true,
  };
}

/**
 * The weekly compaction rate as a line with a point per reported UTC week; a week
 * without a rate, or with no turn at all, breaks the line. Values are written
 * above their points while they have room; the table under a disclosure keeps
 * every count.
 */
function CompactionTrend({ trend }: { trend: UsageInsights["compaction"]["trend"] }) {
  const { columns, positions, joined } = weekLayout(trend);
  const count = Math.max(1, columns.length);
  const peak = Math.max(0, ...trend.map((week) => week.per100Turns ?? 0));
  const height = (value: number) => (peak > 0 ? value / peak : 0);
  const column = (index: number) => positions[index] ?? index;
  const runs: string[] = [];
  let run: string[] = [];
  trend.forEach((week, index) => {
    const adjacent =
      joined &&
      index > 0 &&
      (trend[index - 1]?.per100Turns ?? null) !== null &&
      column(index) === column(index - 1) + 1;
    if (!adjacent && run.length) {
      runs.push(run.join(" "));
      run = [];
    }
    if (week.per100Turns !== null)
      run.push(`${column(index) + 0.5},${100 - 100 * height(week.per100Turns)}`);
  });
  if (run.length) runs.push(run.join(" "));
  const rate = (value: number | null) => (value === null ? "n/a" : value.toFixed(1));
  // Values that would overlap are left to the table and the accessible name.
  const peakIndex = trend.reduce(
    (best, week, index) =>
      (week.per100Turns ?? -1) > (trend[best]?.per100Turns ?? -1) ? index : best,
    0,
  );
  const labels = trend.map((week) => rate(week.per100Turns));
  const at = trend.map((_week, index) => column(index));
  const heights = trend.map((week) =>
    week.per100Turns === null ? null : height(week.per100Turns),
  );
  // A value written 0.0, or a point below each measured neighbour, is written
  // under it: it sits on the baseline or the lines rise from it, so a label
  // above would sit on them.
  const writtenBelow = (index: number) => {
    const value = trend[index]?.per100Turns;
    if (value === null || value === undefined) return false;
    if (rate(value) === "0.0") return true;
    const neighbours = [trend[index - 1], trend[index + 1]]
      .map((week) => week?.per100Turns)
      .filter((other): other is number => typeof other === "number");
    return neighbours.length > 0 && neighbours.every((other) => other > value);
  };
  // A value whose plate would cover another point on the narrowest plot moves to
  // the other side of its point when that side is clear.
  const below = trend.map((_week, index) => {
    const side = writtenBelow(index);
    const covers = (under: boolean) =>
      coversPoint(index, under, labels, at, count, heights);
    return covers(side) && !covers(!side) ? !side : side;
  });
  // The plot widths at which each value is written; CSS shows the set of the
  // widest tier the plot reaches. A value is never written over another point.
  const tiers = LABEL_PLOT_TIERS.map((plotPx) =>
    writtenValues(labels, at, count, peakIndex, plotPx, { heights, below }),
  );
  const writtenAt = (index: number) =>
    tiers.flatMap((kept, tier) => (kept.has(index) ? [String(tier)] : [])).join(" ");
  // The axis names the first and last weeks under their own points.
  const axisLabels = dayLabels(columns);
  const firstLabel = axisLabels[0] ?? "";
  const lastLabel = axisLabels.at(-1) ?? "";
  const axisAt = (label: string, fromEdge: number) =>
    `max(0px, calc(0.25rem + ${fromEdge} * (100% - 0.5rem) - ${label.length / 2}ch))`;
  return (
    <figure className="point-trend">
      <figcaption>Weekly compaction trend · per 100 turns</figcaption>
      <div
        className="point-plot"
        role="img"
        aria-label={`Compactions per 100 turns by UTC week: ${trend
          .map((week) => `week of ${week.week} ${rate(week.per100Turns)}`)
          .join(", ")}.`}
        style={{ "--trend-count": count } as CSSProperties}
      >
        <span className="trend-area">
          <svg
            aria-hidden="true"
            className="trend-path"
            focusable="false"
            preserveAspectRatio="none"
            viewBox={`0 0 ${count} 100`}
          >
            {runs.map((points) => (
              <polyline
                key={points}
                points={points}
                vectorEffect="non-scaling-stroke"
              />
            ))}
          </svg>
          {trend.map((week, index) => (
            <span
              className="point-value"
              // A zero or a low point is written under its point, clear of the
              // lines rising from it.
              data-below={below[index] ? "true" : undefined}
              data-missing={week.per100Turns === null ? "true" : undefined}
              key={`${week.week}@${column(index)}`}
              style={{
                bottom: `${100 * height(week.per100Turns ?? 0)}%`,
                left: `${(100 * (column(index) + 0.5)) / count}%`,
              }}
              title={`Week of ${week.week}: ${week.events.toLocaleString("en")} compactions over ${week.turns.toLocaleString("en")} turns`}
            >
              {week.per100Turns === null ? null : <i className="trend-dot" />}
              {writtenAt(index) ? (
                <b
                  data-edge={labelEdge(labels[index] ?? "", column(index), count)}
                  data-tiers={writtenAt(index)}
                >
                  {labels[index]}
                </b>
              ) : null}
            </span>
          ))}
        </span>
      </div>
      <div className="trend-axis point-axis" aria-hidden="true">
        <span style={{ left: axisAt(firstLabel, 0.5 / count) }}>{firstLabel}</span>
        {count > 1 ? (
          <span style={{ right: axisAt(lastLabel, 0.5 / count) }}>{lastLabel}</span>
        ) : null}
      </div>
    </figure>
  );
}

/**
 * A moon or a sun for the theme a toggle switches to. Phones show it in place of
 * the word; the button keeps its accessible name either way.
 */
export function ThemeGlyph({ to }: { to: "dark" | "light" }) {
  return (
    <svg
      aria-hidden="true"
      className="theme-glyph"
      focusable="false"
      viewBox="0 0 24 24"
    >
      {to === "dark" ? (
        <path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5Z" />
      ) : (
        <>
          <circle cx="12" cy="12" r="4" />
          <path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4" />
        </>
      )}
    </svg>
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

const QUOTA_WINDOW_NAMES = {
  primary: "Primary",
  secondary: "Secondary",
};

function QuotaTime({ value }: { value: string }) {
  return (
    <time dateTime={value}>{formatTimestamp(value, { timeZone: "Europe/Paris" })}</time>
  );
}

function quotaPercent(value: number | null): string {
  if (value === null) return "—";
  if (value > 0 && value < 0.005) return "<0.01%";
  if (value >= 99.995 && value < 100) return ">99.99%";
  return `${value.toLocaleString("en", { maximumFractionDigits: 2 })}%`;
}

export function QuotaWindows({
  snapshot,
  shareSafe,
}: {
  snapshot: DashboardQuotaSnapshot | undefined;
  shareSafe: boolean;
}) {
  return (
    <Section title="Quota windows" note="Active at snapshot">
      {shareSafe ? (
        <p className="muted">Quota windows are omitted from share-safe reports.</p>
      ) : snapshot?.scanLimited ? (
        <p className="muted">Quota scan limit reached.</p>
      ) : !snapshot?.rows.length ? (
        <p className="muted">No active window available for this selection.</p>
      ) : (
        <>
          <p className="muted">
            As of <QuotaTime value={snapshot.asOf} />
          </p>
          <div className="quota-rows">
            {snapshot.rows.map((row) => {
              const observed = row.kind === "observed";
              const rate = row.tokensPerMinute;
              const exactRate = rate?.toLocaleString("en", {
                maximumFractionDigits: 2,
              });
              return (
                <div
                  className="quota-row"
                  data-kind={row.kind}
                  key={JSON.stringify([row.provider, row.machine, row.window])}
                >
                  <h3 className="quota-source">
                    {row.provider}
                    {row.machine ? ` · ${row.machine}` : ""}
                  </h3>
                  <p className="quota-kind">
                    {row.window
                      ? `Observed · ${QUOTA_WINDOW_NAMES[row.window]} · ${row.windowMinutes.toLocaleString("en")} min`
                      : "Heuristic · 5-hour activity block"}
                  </p>
                  <dl className="quota-readouts">
                    <div>
                      <dt>Started</dt>
                      <dd>
                        <QuotaTime value={row.startedAt} />
                      </dd>
                    </div>
                    <div>
                      <dt>{observed ? "Resets" : "Block ends"}</dt>
                      <dd>
                        <QuotaTime value={row.endsAt} />
                      </dd>
                    </div>
                    {observed ? (
                      <div>
                        <dt>Quota used</dt>
                        <dd>{quotaPercent(row.usedPercent)}</dd>
                      </div>
                    ) : null}
                    <div>
                      <dt>Local tokens / min</dt>
                      <dd>
                        {rate === null || exactRate === undefined ? (
                          "—"
                        ) : (
                          <ExactValue
                            exact={exactRate}
                            value={rate >= 999.5 ? formatTokenCount(rate) : exactRate}
                          />
                        )}
                      </dd>
                    </div>
                    {row.projectedExhaustionAt ? (
                      <div>
                        <dt>Projected 100%</dt>
                        <dd>
                          <QuotaTime value={row.projectedExhaustionAt} />
                        </dd>
                      </div>
                    ) : null}
                  </dl>
                </div>
              );
            })}
          </div>
        </>
      )}
      {!shareSafe && snapshot?.truncated ? (
        <p className="muted">
          Only the first 100 windows are included in this snapshot.
        </p>
      ) : null}
    </Section>
  );
}

export function QuotaDefinitions() {
  return (
    <p>
      Quota windows are captured at the earlier of the report end and generation time.
      Provider percentages can include activity outside this dataset. Local rates use
      recorded calls across the window, and a projection extrapolates observed quota
      use. Five-hour activity blocks are heuristic. Share-safe reports omit the quota
      snapshot.
    </p>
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

type CacheCoverage = { coverage: number | null; partial: boolean };
type CacheRow = CacheInsightRow & CacheCoverage;

function cacheRateLabel(
  cache: CacheCoverage & { rate: number | null },
  showPartialCoverage = false,
) {
  const rate = formatInsightRatio(cache.rate);
  if (cache.coverage === 0)
    return `${rate} · ${formatInsightRatio(cache.coverage)} covered`;
  if (!cache.partial) return rate;
  return showPartialCoverage
    ? `${rate} · partial, ${formatInsightRatio(cache.coverage)} covered`
    : `${rate} · partial`;
}

function CacheTable({ caption, rows }: { caption: string; rows: CacheRow[] }) {
  if (!rows.length) return null;
  return (
    <ScrollRegion label={`Scrollable ${caption.toLowerCase()}`}>
      <table>
        <caption>{caption}</caption>
        <thead>
          <tr>
            <th scope="col">Label</th>
            <th scope="col" title="Cache read rate: cache reads / input tokens">
              Hit rate
            </th>
            <th scope="col" title="Cache read tokens">
              Reads
            </th>
            <th scope="col" title="Input tokens with cache measurements">
              Input
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={`${row.kind}:${row.label}`}>
              <th scope="row" title={row.label}>
                {row.label}
              </th>
              <td>{cacheRateLabel(row, true)}</td>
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
export function UsageInsightsPanel({
  insights,
  children,
}: {
  insights: UsageInsights & {
    cache: CacheCoverage & { byModel: CacheRow[]; byProject: CacheRow[] };
  };
  children?: ReactNode;
}) {
  const { aborts, cache, compaction, delegation, pressure, toolRepeats, workItems } =
    insights;
  const lowCacheRate = `${Math.round(100 * INSIGHT_LOW_CACHE_RATE)}%`;
  const rows: InsightRow[] = [
    {
      definition: `Cache reads / measured input tokens (${count(cache.cacheReadTokens)} of ${count(cache.inputTokens)}).${
        cache.partial
          ? ` Cache measurements cover ${formatInsightRatio(cache.coverage)} of reported input tokens.`
          : ""
      }`,
      label: "Cache read rate",
      coverage: cache,
      signal: "cache reads",
      value: cacheRateLabel(cache),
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
      {children}
      <div className="cost-breakdown">
        <CacheTable caption="Cache read rate by model" rows={cache.byModel} />
        <CacheTable caption="Cache read rate by project" rows={cache.byProject} />
        {compaction.trend.length ? (
          <div className="compaction-trend">
            <CompactionTrend trend={compaction.trend} />
            <details>
              <summary>Weekly compaction table</summary>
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
                          {week.per100Turns === null
                            ? "n/a"
                            : week.per100Turns.toFixed(1)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </ScrollRegion>
            </details>
          </div>
        ) : null}
      </div>
    </div>
  );
}

export function RoutingSimulation({
  scenario,
  shareSafe,
}: {
  scenario: {
    currency: string;
    sourceModels: string[];
    targetModels: string[];
    estimate(source: string, target: string, percentage: number): RoutingEstimate;
  } | null;
  shareSafe: boolean;
}) {
  const [source, setSource] = useState("");
  const [target, setTarget] = useState("");
  const [percent, setPercent] = useState(100);
  const result = useMemo(() => {
    if (
      !scenario?.sourceModels.includes(source) ||
      !scenario.targetModels.includes(target) ||
      !Number.isInteger(percent) ||
      percent < 1 ||
      percent > 100
    ) {
      return null;
    }
    return scenario.estimate(source, target, percent);
  }, [scenario, source, target, percent]);

  if (!scenario && !shareSafe) return null;
  return (
    <details className="insight-notes">
      <summary>Routing simulation</summary>
      {shareSafe ? (
        <p>Available in detailed reports. Rates can identify pseudonymized models.</p>
      ) : !scenario?.sourceModels.length || !scenario.targetModels.length ? (
        <p>Simulation needs calls and a priced target model in the report.</p>
      ) : (
        <>
          <div className="routing-controls">
            <label>
              Source model
              <select
                onChange={(event) => setSource(event.currentTarget.value)}
                value={scenario.sourceModels.includes(source) ? source : ""}
              >
                <option value="">Select source</option>
                {scenario.sourceModels.map((model) => (
                  <option key={model}>{model}</option>
                ))}
              </select>
            </label>
            <label>
              Target model
              <select
                onChange={(event) => setTarget(event.currentTarget.value)}
                value={scenario.targetModels.includes(target) ? target : ""}
              >
                <option value="">Select target</option>
                {scenario.targetModels.map((model) => (
                  <option key={model}>{model}</option>
                ))}
              </select>
            </label>
            <label>
              Share of calls (%)
              <input
                max={100}
                min={1}
                onChange={(event) => setPercent(event.currentTarget.valueAsNumber)}
                type="number"
                value={Number.isNaN(percent) ? "" : percent}
              />
            </label>
          </div>
          <p>
            Estimate at list prices with unchanged token counts. Neither an invoice nor
            a recommendation.
          </p>
          <div aria-live="polite">
            {result ? (
              <>
                <p>
                  {count(result.pricedCalls)} priced · {count(result.unpricedCalls)}{" "}
                  unpriced
                </p>
                <div className="mini-grid">
                  <Metric
                    label="Current estimate"
                    value={formatCost(
                      result.currentCost,
                      scenario.currency,
                      "halfEven",
                    )}
                  />
                  <Metric
                    label="Simulated estimate"
                    value={formatCost(
                      result.simulatedCost,
                      scenario.currency,
                      "halfEven",
                    )}
                  />
                  <Metric
                    label="Estimated change"
                    value={
                      result.estimatedDifference === null
                        ? formatCost(null, scenario.currency)
                        : `${result.estimatedDifference < 0 ? "−" : result.estimatedDifference > 0 ? "+" : ""}${formatCost(Math.abs(result.estimatedDifference), scenario.currency, "halfEven")}`
                    }
                  />
                </div>
              </>
            ) : null}
          </div>
        </>
      )}
    </details>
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
  tokens: number | null;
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
              <dd>
                <TokenCount value={item.tokens} />
              </dd>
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
