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
  useState,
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
  type PeriodChange,
  periodChange,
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

/** Shared chart catalog renderer: the same data and semantics are used online/offline. */
export function ActivityCatalog({
  catalog,
  currency,
}: {
  catalog: DashboardChartCatalog;
  currency?: string;
}) {
  const [selected, setSelected] = useState<ActivityMetric>(
    catalog.availableMetrics[0] ?? "turns",
  );
  const lastObservedIndex = Math.max(
    0,
    catalog.days.findLastIndex((row) => row.observed),
  );
  const [focusIndex, setFocusIndex] = useState(lastObservedIndex);
  const [breakdown, setBreakdown] = useState<"overall" | TokenBreakdownDimension>(
    "overall",
  );
  const metric = catalog.availableMetrics.includes(selected)
    ? selected
    : catalog.availableMetrics[0];
  const effectiveBreakdown =
    breakdown === "overall" || catalog.availableBreakdowns.includes(breakdown)
      ? breakdown
      : "overall";
  useEffect(() => setFocusIndex(lastObservedIndex), [lastObservedIndex]);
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
  // Days before the first token call carry no information in the drawn series
  // (the table below keeps every day), so the bars start at the first measurement.
  const firstSeriesDay = catalog.tokenSeries.findIndex((row) => row.total > 0);
  const seriesPoints =
    firstSeriesDay > 0
      ? catalog.tokenSeries.slice(firstSeriesDay)
      : catalog.tokenSeries;
  const seriesPeak = Math.max(...seriesPoints.map((row) => row.total), 1);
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
                {new Date(`${row.date}T00:00:00Z`).toLocaleString("en", {
                  month: "short",
                  timeZone: "UTC",
                })}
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
                <th scope="col">{metric ? ACTIVITY_LABELS[metric] : "Unavailable"}</th>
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
      {catalog.tokenSeries.length ? (
        <div className="token-series-panel">
          <label>
            Token series{" "}
            <select
              aria-label="Token series breakdown"
              value={effectiveBreakdown}
              onChange={(event) =>
                setBreakdown(event.target.value as "overall" | TokenBreakdownDimension)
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
          <div
            className="token-series"
            role="img"
            aria-label={`Daily provider-reported tokens, ${effectiveBreakdown}`}
          >
            {seriesPoints.map((point) => {
              const source =
                effectiveBreakdown === "provider" ? point.providers : point.models;
              const groups = breakdownBuckets.map(
                (bucket) =>
                  [
                    bucket,
                    bucket.kind === "overall"
                      ? point.total
                      : (source.find((item) => item.id === bucket.id)?.value ?? 0),
                  ] as const,
              );
              return (
                <div
                  className="token-series-day"
                  key={point.date}
                  title={`${point.date}: ${point.total.toLocaleString("en")} tokens`}
                  style={{ height: `${(100 * point.total) / seriesPeak}%` }}
                >
                  {point.total > 0
                    ? groups.map(([bucket, value], index) => (
                        <i
                          className={`series-color-${index % 6}`}
                          key={bucket.id}
                          style={{ flexGrow: value }}
                          title={`${bucket.label}: ${value.toLocaleString("en")}`}
                        />
                      ))
                    : null}
                </div>
              );
            })}
          </div>
          {seriesPoints.length ? (
            <div className="trend-axis" aria-hidden="true">
              <span>{formatDay(seriesPoints[0].date)}</span>
              <span>{formatDay(seriesPoints[seriesPoints.length - 1].date)}</span>
            </div>
          ) : null}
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
                              : (source.find((item) => item.id === bucket.id)?.value ??
                                0)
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
      <TokenComposition rows={catalog.tokenComposition} />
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
  );
}

/**
 * One whole split into its four mutually exclusive token counters: a tall segmented
 * bar with the share printed where it fits, and a legend carrying every exact count.
 */
function TokenComposition({
  rows,
}: {
  rows: ReadonlyArray<readonly [string, number]>;
}) {
  const sum = rows.reduce((total, [, value]) => total + Math.max(value, 0), 0);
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
  currency,
  dimensions,
  rowsFor,
}: {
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
      <p className="cost-label">{COST_ESTIMATE_LABEL} · not an invoice</p>
      {rows.length ? (
        <section
          className="table-scroll"
          aria-label={`Scrollable ${caption.toLowerCase()}`}
          // biome-ignore lint/a11y/noNoninteractiveTabindex: overflow regions need keyboard access in Safari.
          tabIndex={0}
        >
          <table>
            <thead>
              <tr>
                <th scope="col">{COST_DIMENSION_LABELS[dimension]}</th>
                <th scope="col">Est. cost</th>
                <th scope="col">Priced calls</th>
                <th scope="col">Unpriced calls</th>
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
        </section>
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
  new: "●",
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
 */
export function Metric({
  delta,
  deltaLabel,
  help,
  label,
  value,
  variant,
}: {
  delta?: PeriodChange | null;
  deltaLabel?: string;
  help?: string;
  label: string;
  value: string;
  variant?: "hero" | "key" | "readout";
}) {
  return (
    <article
      className={`metric-card card${variant ? ` metric-${variant}` : ""}`}
      data-unavailable={isUnavailable(value) ? "true" : undefined}
    >
      <span>{label}</span>
      <strong>{value}</strong>
      {delta ? <Delta change={delta} label={deltaLabel} /> : null}
      {help ? <p>{help}</p> : null}
    </article>
  );
}

/**
 * Lay out the headline band: the period, one hero figure beside its daily trend,
 * a row of key figures, and a dense readout of secondary measurements.
 */
export function HeadlineBand({
  comparison,
  hero,
  id,
  keys,
  period,
  readouts,
  trend,
}: {
  comparison?: string | null;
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
        <b>{period}</b>
        {comparison ? <span>{comparison}</span> : null}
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
 * The daily token trend of a chart catalog. Without a selected start the catalog
 * spans 52 weeks, so leading days before the first measured token are dropped.
 */
export function tokenTrend(
  catalog: DashboardChartCatalog,
  trimLeadingZeros: boolean,
): Array<{ date: string; value: number }> {
  const points = catalog.tokenSeries.map((point) => ({
    date: point.date,
    value: point.total,
  }));
  if (!trimLeadingZeros) return points;
  const first = points.findIndex((point) => point.value > 0);
  return first < 0 ? [] : points.slice(first);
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
  tokensPerTurnLabel = "Median tokens / turn",
  trend,
  values,
}: {
  activeTimeLabel?: string;
  comparison: { label: string; span: string } | null;
  currency: string | null | undefined;
  id?: string;
  period: string;
  previous: Pick<
    HeadlineValues,
    "activeDays" | "closedTurns" | "conversations" | "cost" | "tokens"
  > | null;
  tokensHelp: string;
  tokensPerTurnLabel?: string;
  trend: ReadonlyArray<{ date: string; value: number }>;
  values: HeadlineValues;
}) {
  const change = (current: number | null, before: number | null | undefined) =>
    previous ? periodChange(current, before) : null;
  const deltaLabel = comparison?.label;
  return (
    <HeadlineBand
      comparison={comparison ? `compared with ${comparison.span}` : null}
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
              values.cost.amount === null
                ? null
                : change(values.cost.amount, previous?.cost.amount)
            }
            deltaLabel={deltaLabel}
            help={costHelp(values.cost)}
            label="Est. cost"
            value={formatCostSummary(values.cost, currency)}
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
            label={tokensPerTurnLabel}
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
          label="Tokens per UTC day"
          points={trend}
        />
      }
    />
  );
}

/**
 * Daily columns for one measure, with the peak labelled, first and last day on the
 * axis, an exact value per column on hover, and a table for assistive technology.
 */
export function TrendColumns({
  emptyText,
  format,
  label,
  points,
}: {
  emptyText: string;
  format: (value: number) => string;
  label: string;
  points: ReadonlyArray<{ date: string; value: number }>;
}) {
  const peakIndex = points.reduce(
    (best, point, index) => (point.value > (points[best]?.value ?? 0) ? index : best),
    0,
  );
  const peak = points[peakIndex];
  const first = points[0];
  const last = points.at(-1);
  if (!peak || !first || !last || peak.value <= 0) {
    return (
      <figure className="trend trend-empty">
        <figcaption>{label}</figcaption>
        <p className="empty">{emptyText}</p>
      </figure>
    );
  }
  const position = (peakIndex + 0.5) / points.length;
  return (
    <figure className="trend">
      <figcaption>{label}</figcaption>
      <div
        className="trend-plot"
        role="img"
        aria-label={`${label}: ${points.length} days from ${first.date} to ${last.date}; peak ${format(peak.value)} on ${peak.date}.`}
        style={{ "--trend-count": points.length } as CSSProperties}
      >
        {points.map((point, index) => (
          <span
            className="trend-col"
            data-peak={index === peakIndex ? "true" : undefined}
            data-zero={point.value <= 0 ? "true" : undefined}
            key={point.date}
            style={
              point.value > 0
                ? { height: `${(100 * point.value) / peak.value}%` }
                : undefined
            }
            title={`${point.date}: ${point.value.toLocaleString("en")}`}
          />
        ))}
        <span
          aria-hidden="true"
          className="trend-peak"
          data-edge={position < 0.12 ? "start" : position > 0.88 ? "end" : undefined}
          style={{ left: `${100 * position}%` }}
        >
          {format(peak.value)}
          <small>{formatDay(peak.date)}</small>
        </span>
      </div>
      <div className="trend-axis" aria-hidden="true">
        <span>{formatDay(first.date)}</span>
        <span>{formatDay(last.date)}</span>
      </div>
      {/* Tables ignore a clipped height, so the hidden table sits in a clipped box. */}
      <div className="sr-only">
        <table>
          <caption>{label}</caption>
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

/**
 * Explain which providers cannot report a signal; their value is n/a, not zero.
 * Without any covered provider the counts are not measurements, so none is shown.
 */
function coverageHelp(coverage: InsightCoverage, signal: string, definition: string) {
  const missing = coverage.unavailableProviders;
  if (!coverage.providers.length) {
    return missing.length
      ? `n/a for ${missing.join(", ")}: no ${signal} recorded.`
      : `n/a: no ${signal} recorded.`;
  }
  return missing.length
    ? `${definition} n/a for ${missing.join(", ")}: no ${signal} recorded.`
    : definition;
}

function count(value: number) {
  return value.toLocaleString("en");
}

function CacheTable({ caption, rows }: { caption: string; rows: CacheInsightRow[] }) {
  if (!rows.length) return null;
  return (
    <section
      className="table-scroll"
      aria-label={`Scrollable ${caption.toLowerCase()}`}
      // biome-ignore lint/a11y/noNoninteractiveTabindex: overflow regions need keyboard access in Safari.
      tabIndex={0}
    >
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
    </section>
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
  return (
    <div className="usage-insights">
      <p className="cost-label">{INSIGHTS_LABEL}</p>
      <div className="mini-grid">
        <Metric
          label="Cache read rate"
          value={formatInsightRatio(cache.rate)}
          help={coverageHelp(
            cache,
            "cache reads",
            `Cache reads / input tokens (${count(cache.cacheReadTokens)} of ${count(cache.inputTokens)}).`,
          )}
        />
        <Metric
          label="Low-cache sessions"
          value={
            cache.providers.length
              ? `${count(cache.lowCacheSessions)} of ${count(cache.eligibleSessions)}`
              : "n/a"
          }
          help={`Sessions with at least ${count(INSIGHT_LOW_CACHE_MIN_INPUT_TOKENS)} input tokens and under ${lowCacheRate} cache reads.`}
        />
        <Metric
          label="Compactions / 100 turns"
          value={
            compaction.per100Turns === null ? "n/a" : compaction.per100Turns.toFixed(1)
          }
          help={coverageHelp(
            compaction,
            "compaction events",
            `${count(compaction.events)} compactions over ${count(compaction.turns)} turns; ${count(compaction.frequentSessions)} of ${count(compaction.compactedSessions)} compacted sessions had ${INSIGHT_FREQUENT_COMPACTIONS} or more.`,
          )}
        />
        <Metric
          label="High context pressure"
          value={formatInsightRatio(pressure.share)}
          help={coverageHelp(
            pressure,
            "context samples",
            `${count(pressure.highPressureSessions)} of ${count(pressure.sampledSessions)} sampled sessions reached 80% of the context window.`,
          )}
        />
        <Metric
          label="Aborted turns"
          value={formatInsightRatio(aborts.rate)}
          help={coverageHelp(
            aborts,
            "aborted turns",
            `${count(aborts.abortedTurns)} of ${count(aborts.closedTurns)} closed turns; a technical status, not task quality.`,
          )}
        />
        <Metric
          label="Failed work items"
          value={formatInsightRatio(workItems.rate)}
          help={coverageHelp(
            workItems,
            "failed work items",
            `${count(workItems.failed)} of ${count(workItems.finished)} finished work items.`,
          )}
        />
        <Metric
          label="Repeated tool runs"
          value={formatInsightRatio(toolRepeats.share)}
          help={
            toolRepeats.available
              ? coverageHelp(
                  toolRepeats,
                  "tool calls attached to turns",
                  `${count(toolRepeats.turnsWithRuns ?? 0)} of ${count(toolRepeats.toolTurns ?? 0)} turns with tools had ${INSIGHT_REPEATED_TOOL_RUN} or more identical consecutive tool calls.`,
                )
              : "n/a in share-safe output: tool names are replaced by categories."
          }
        />
        <Metric
          label="Subagent token share"
          value={formatInsightRatio(delegation.share)}
          help={coverageHelp(
            delegation,
            "subagent relationships",
            `${count(delegation.delegatedTokens)} of ${count(delegation.totalTokens)} measured tokens in ${count(delegation.delegatedSessions)} subagent sessions.`,
          )}
        />
      </div>
      <div className="cost-breakdown">
        <CacheTable caption="Cache read rate by model" rows={cache.byModel} />
        <CacheTable caption="Cache read rate by project" rows={cache.byProject} />
        {compaction.trend.length ? (
          <section
            className="table-scroll"
            aria-label="Scrollable weekly compaction trend"
            // biome-ignore lint/a11y/noNoninteractiveTabindex: overflow regions need keyboard access in Safari.
            tabIndex={0}
          >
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
          </section>
        ) : null}
      </div>
    </div>
  );
}
