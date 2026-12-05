"use client";

import { formatExactCount, formatInsightRatio } from "@cli-consumption/ui";
import { Metric, ScrollRegion } from "@cli-consumption/ui/react";
import { useEffect, useState } from "react";

import { type DashboardQueryV1, postReporting } from "../../lib/reporting";
import type { ToolOutcomes } from "../../lib/tool-outcomes";

export function ToolOutcomesReadout({ query }: { query: DashboardQueryV1 }) {
  const [received, setReceived] = useState<ToolOutcomes | null>();
  // The collector counts every tool call in matching conversations. A model
  // filter narrows the dashboard tools further, to the selected model's turns.
  const modelFiltered = query.filters.models.length > 0;
  const outcomes = modelFiltered ? null : received;

  useEffect(() => {
    if (modelFiltered) return;
    const controller = new AbortController();
    void postReporting<{ tool_outcomes: ToolOutcomes }>(
      "tool-outcomes",
      query,
      controller.signal,
    )
      .then(({ tool_outcomes }) => {
        if (!controller.signal.aborted) setReceived(tool_outcomes ?? null);
      })
      .catch(() => {
        if (!controller.signal.aborted) setReceived(null);
      });
    return () => controller.abort();
  }, [modelFiltered, query]);

  return (
    <div className="tool-outcomes">
      <Metric
        label="Technical tool failure rate"
        value={outcomes === undefined ? "…" : formatInsightRatio(outcomes?.rate)}
        variant="readout"
      />
      {outcomes ? (
        <>
          <p className="cost-label">
            {formatExactCount(outcomes.failed)} failed /{" "}
            {formatExactCount(outcomes.known)} known terminal outcomes
            {outcomes.known && outcomes.unknown ? " · measured subset" : ""}
          </p>
          {outcomes.coverage.length > 0 ? (
            <ScrollRegion label="Scrollable tool outcome coverage">
              <table>
                <caption>Tool outcome coverage</caption>
                <thead>
                  <tr>
                    <th scope="col">Source</th>
                    <th scope="col">Completed</th>
                    <th scope="col">Failed</th>
                    <th scope="col">Unknown</th>
                  </tr>
                </thead>
                <tbody>
                  {outcomes.coverage.map((row) => (
                    <tr key={row.source}>
                      <th scope="row">{row.source}</th>
                      <td>{formatExactCount(row.completed)}</td>
                      <td>{formatExactCount(row.failed)}</td>
                      <td>{formatExactCount(row.unknown)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </ScrollRegion>
          ) : null}
          <p className="cost-label">
            OpenCode failures can include interruptions or denials.
          </p>
        </>
      ) : (
        <p className="cost-label" role="status">
          {modelFiltered
            ? "Clear the model filter to see conversation-level tool outcomes."
            : outcomes === undefined
              ? "Loading tool outcomes…"
              : "Tool outcomes unavailable."}
        </p>
      )}
    </div>
  );
}
