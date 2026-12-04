// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import type { UsageInsights } from "@cli-consumption/contracts";
import { cleanup, render, screen } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, describe, expect, it } from "vitest";
import { formatInsightRatio, INSIGHTS_LABEL } from "../src/index";
import { UsageInsightsPanel } from "../src/react";

afterEach(cleanup);

function coverage(providers: string[], unavailableProviders: string[]) {
  return { providers, unavailableProviders };
}

const unavailable: UsageInsights = {
  cache: {
    ...coverage([], ["cursor"]),
    inputTokens: 0,
    cacheReadTokens: 0,
    rate: null,
    byModel: [],
    byProject: [],
    eligibleSessions: 0,
    lowCacheSessions: 0,
  },
  compaction: {
    ...coverage([], ["cursor"]),
    events: 0,
    turns: 0,
    per100Turns: null,
    compactedSessions: 0,
    frequentSessions: 0,
    trend: [],
  },
  pressure: {
    ...coverage([], ["cursor"]),
    sampledSessions: 0,
    highPressureSessions: 0,
    share: null,
  },
  aborts: { ...coverage([], ["cursor"]), closedTurns: 0, abortedTurns: 0, rate: null },
  workItems: { ...coverage([], ["cursor"]), finished: 0, failed: 0, rate: null },
  toolRepeats: {
    ...coverage([], ["cursor"]),
    available: false,
    toolTurns: null,
    turnsWithRuns: null,
    runs: null,
    share: null,
  },
  delegation: {
    ...coverage([], ["cursor"]),
    totalTokens: 0,
    delegatedTokens: 0,
    share: null,
    delegatedSessions: 0,
  },
};

describe("usage insights panel", () => {
  it("formats ratios as percentages and unavailable values as n/a, never zero", () => {
    expect(formatInsightRatio(0)).toBe("0.0%");
    expect(formatInsightRatio(0.6111)).toBe("61.1%");
    expect(formatInsightRatio(null)).toBe("n/a");
    expect(formatInsightRatio(undefined)).toBe("n/a");
    expect(formatInsightRatio(Number.NaN)).toBe("n/a");
  });

  it("labels the indicators and names providers without the signal", () => {
    render(createElement(UsageInsightsPanel, { insights: unavailable }));
    expect(screen.getByText(INSIGHTS_LABEL)).toBeInTheDocument();
    expect(INSIGHTS_LABEL).toContain(
      "not a measure of quality, productivity, or billing",
    );
    const cacheCard = screen.getByText("Cache read rate").closest("article");
    expect(cacheCard).toHaveTextContent("n/a");
    expect(cacheCard).toHaveTextContent("n/a for cursor: no cache reads recorded.");
    expect(screen.getByText("Low-cache sessions").closest("article")).toHaveTextContent(
      "n/a",
    );
    expect(
      screen.getByText("High context pressure").closest("article"),
    ).toHaveTextContent("n/a for cursor: no context samples recorded.");
    expect(screen.getByText("Repeated tool runs").closest("article")).toHaveTextContent(
      "n/a in share-safe output",
    );
    // Without a covered provider the counts are not measurements: none is shown.
    for (const label of [
      "Cache read rate",
      "Compactions / 100 turns",
      "High context pressure",
      "Aborted turns",
      "Failed work items",
      "Subagent token share",
    ]) {
      const card = screen.getByText(label).closest("article");
      expect(card).not.toHaveTextContent(/\d+ of \d+|\d+ compactions|over \d+/);
    }
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("renders bounded cache breakdowns and the weekly compaction trend", () => {
    render(
      createElement(UsageInsightsPanel, {
        insights: {
          ...unavailable,
          cache: {
            ...unavailable.cache,
            ...coverage(["codex"], []),
            inputTokens: 1_000,
            cacheReadTokens: 900,
            rate: 0.9,
            byModel: [
              {
                label: "gpt-5",
                kind: "label",
                inputTokens: 1_000,
                cacheReadTokens: 900,
                rate: 0.9,
              },
            ],
          },
          compaction: {
            ...unavailable.compaction,
            ...coverage(["claude"], []),
            events: 2,
            turns: 0,
            trend: [{ week: "2026-08-03", events: 2, turns: 0, per100Turns: null }],
          },
        },
      }),
    );
    expect(
      screen.getByRole("table", { name: "Cache read rate by model" }),
    ).toHaveTextContent("gpt-590.0%9001,000");
    const trend = screen.getByRole("table", {
      name: "Weekly compaction trend (UTC weeks)",
    });
    expect(trend).toHaveTextContent("2026-08-0320n/a");
  });
});
