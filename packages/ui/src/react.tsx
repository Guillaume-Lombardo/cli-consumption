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
  formatCost,
  formatCostSummary,
  formatInsightRatio,
  INSIGHTS_LABEL,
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
  const seriesPeak = Math.max(...catalog.tokenSeries.map((row) => row.total), 1);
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
            {catalog.tokenSeries.map((point) => {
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
      <div
        className="token-stack"
        role="img"
        aria-label="Provider-reported token composition"
      >
        {catalog.tokenComposition.map(([label, value], index) => (
          <div
            key={label}
            className={`token-segment token-segment-${index}`}
            style={{ flexGrow: value }}
            title={`${label}: ${value.toLocaleString("en")}`}
          >
            <span>{value ? label : ""}</span>
          </div>
        ))}
      </div>
      <div className="activity-legend">
        {catalog.tokenComposition.map(([label, value]) => (
          <span key={label}>
            <b>{label}</b> {value.toLocaleString("en")}
          </span>
        ))}
      </div>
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

/** Render one compact metric with an optional semantic caveat. */
export function Metric({
  help,
  label,
  value,
}: {
  help?: string;
  label: string;
  value: string;
}) {
  return (
    <article className="metric-card card">
      <span>{label}</span>
      <strong>{value}</strong>
      {help ? <p>{help}</p> : null}
    </article>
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
