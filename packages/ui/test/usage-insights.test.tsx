// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import type { ComponentProps } from "react";
import { createElement } from "react";
import { afterEach, describe, expect, it } from "vitest";
import { formatInsightRatio, INSIGHTS_LABEL, SIGNAL_RULE } from "../src/index";
import {
  coversPoint,
  UsageInsightsPanel,
  weekLayout,
  writtenValues,
} from "../src/react";

afterEach(cleanup);

function coverage(providers: string[], unavailableProviders: string[]) {
  return { providers, unavailableProviders };
}

const unavailable: ComponentProps<typeof UsageInsightsPanel>["insights"] = {
  cache: {
    ...coverage([], ["cursor"]),
    inputTokens: 0,
    cacheReadTokens: 0,
    rate: null,
    coverage: null,
    partial: false,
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
    const { container } = render(
      createElement(UsageInsightsPanel, { insights: unavailable }),
    );
    expect(screen.getByText(INSIGHTS_LABEL)).toBeInTheDocument();
    expect(INSIGHTS_LABEL).toContain(
      "not a measure of quality, productivity, or billing",
    );
    // One line per measure: label and value, the full sentence in its title.
    const readouts = container.querySelector(".insight-readouts") as HTMLElement;
    const card = (label: string) =>
      within(readouts).getByText(label).closest("article");
    expect(card("Cache read rate")).toHaveTextContent(/^Cache read raten\/a$/);
    expect(card("Cache read rate")?.getAttribute("title")).toBe(
      "n/a for cursor: adapter does not report cache reads.",
    );
    expect(card("Low-cache sessions")).toHaveTextContent("n/a");
    expect(card("High context pressure")?.getAttribute("title")).toBe(
      "n/a for cursor: adapter does not report context samples.",
    );
    expect(card("Repeated tool runs")?.getAttribute("title")).toContain(
      "n/a in share-safe output",
    );
    // The repeated "n/a for …" notes are factored into one folded note per provider set.
    const notes = container.querySelector(".insight-notes") as HTMLElement;
    expect(notes.tagName).toBe("DETAILS");
    expect(
      [...notes.querySelectorAll(":scope > p")].map((node) => node.textContent),
    ).toEqual([
      SIGNAL_RULE,
      expect.stringMatching(
        /^n\/a for cursor: adapter does not report .*cache reads.*\.$/,
      ),
    ]);
    // A declared signal with no event is a measured zero; only undeclared ones read n/a.
    expect(SIGNAL_RULE).toBe(
      "A signal the adapter reports counts 0 when none occurred; n/a means it is not reported, or a rate has nothing to divide.",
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
      const definition = within(notes).getByText(label).nextElementSibling;
      expect(definition).toHaveTextContent(/^n\/a/);
      expect(definition).not.toHaveTextContent(/\d+ of \d+|\d+ compactions|over \d+/);
      expect(card(label)?.getAttribute("title")).not.toMatch(
        /\d+ of \d+|\d+ compactions|over \d+/,
      );
    }
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("shows known zero coverage alongside an unavailable cache rate", () => {
    const cache = { ...unavailable.cache, coverage: 0 };
    render(
      createElement(UsageInsightsPanel, {
        insights: {
          ...unavailable,
          cache: {
            ...cache,
            byModel: [
              {
                label: "mixed-model",
                kind: "label",
                cacheReadTokens: 0,
                inputTokens: 0,
                rate: null,
                coverage: 0,
                partial: false,
              },
            ],
          },
        },
      }),
    );
    const values = screen.getAllByText("n/a · 0.0% covered", { exact: true });
    expect(values).toHaveLength(2);
    expect(values[0]?.closest("article")).toHaveAttribute("data-unavailable", "true");
  });

  it("renders bounded cache breakdowns and the weekly compaction trend", () => {
    render(
      createElement(UsageInsightsPanel, {
        insights: {
          ...unavailable,
          cache: {
            ...unavailable.cache,
            ...coverage(["codex"], ["aider"]),
            inputTokens: 1_000,
            cacheReadTokens: 900,
            rate: 0.9,
            coverage: 0.5,
            partial: true,
            byModel: [
              {
                label: "gpt-5",
                kind: "label",
                inputTokens: 1_000,
                cacheReadTokens: 900,
                rate: 0.9,
                coverage: 0.5,
                partial: true,
              },
            ],
          },
          compaction: {
            ...unavailable.compaction,
            ...coverage(["claude"], []),
            events: 5,
            turns: 30,
            trend: [
              { week: "2026-08-03", events: 2, turns: 0, per100Turns: null },
              { week: "2026-08-10", events: 1, turns: 10, per100Turns: 10 },
              { week: "2026-08-17", events: 2, turns: 20, per100Turns: 10 },
            ],
          },
        },
      }),
    );
    const rate = screen
      .getAllByText("Cache read rate", { exact: true })[0]
      ?.closest("article");
    expect(rate).toHaveTextContent("90.0% · partial");
    expect(rate).toHaveAttribute(
      "title",
      expect.stringContaining("50.0% of reported input tokens"),
    );
    const cache = screen.getByRole("table", { name: "Cache read rate by model" });
    expect(cache).toHaveTextContent("90.0% · partial, 50.0% covered");
    // Short headers keep every column inside the panel; their titles say more.
    expect(
      [...cache.querySelectorAll("thead th")].map((node) => [
        node.textContent,
        node.getAttribute("title"),
      ]),
    ).toEqual([
      ["Label", null],
      ["Hit rate", "Cache read rate: cache reads / input tokens"],
      ["Reads", "Cache read tokens"],
      ["Input", "Input tokens with cache measurements"],
    ]);
    // The weekly rate is a line with its value written at each point; a week
    // without turns has no point and breaks the line.
    const line = screen.getByRole("img", { name: /^Compactions per 100 turns/ });
    expect(line).toHaveAccessibleName(
      "Compactions per 100 turns by UTC week: week of 2026-08-03 n/a, week of 2026-08-10 10.0, week of 2026-08-17 10.0.",
    );
    expect(
      [...line.querySelectorAll(".point-value")].map((node) => node.textContent),
    ).toEqual(["n/a", "10.0", "10.0"]);
    expect(line.querySelectorAll(".trend-dot")).toHaveLength(2);
    expect(
      [...line.querySelectorAll("polyline")].map((node) => node.getAttribute("points")),
    ).toEqual(["1.5,0 2.5,0"]);
    // The counts stay available in a table under a disclosure.
    const summary = screen.getByText("Weekly compaction table");
    expect(summary.closest("details")).not.toHaveAttribute("open");
    expect(
      screen.getByRole("table", { name: "Weekly compaction trend (UTC weeks)" }),
    ).toHaveTextContent("2026-08-0320n/a");
  });

  it("keeps an empty week between two measured weeks as a gap in the line", () => {
    const reported = [
      { week: "2026-08-03", events: 1, turns: 10, per100Turns: 10 },
      { week: "2026-08-17", events: 2, turns: 10, per100Turns: 20 },
    ];
    expect(weekLayout(reported)).toEqual({
      columns: ["2026-08-03", "2026-08-10", "2026-08-17"],
      positions: [0, 2],
      joined: true,
    });
    render(
      createElement(UsageInsightsPanel, {
        insights: {
          ...unavailable,
          compaction: {
            ...unavailable.compaction,
            ...coverage(["claude"], []),
            events: 3,
            turns: 20,
            trend: reported,
          },
        },
      }),
    );
    const line = screen.getByRole("img", { name: /^Compactions per 100 turns/ });
    // Two points, at their real distance, with nothing written for the empty week.
    const values = [...line.querySelectorAll<HTMLElement>(".point-value")];
    expect(values.map((node) => node.textContent)).toEqual(["10.0", "20.0"]);
    expect(values.map((node) => node.style.left)).toEqual([
      `${100 / 6}%`,
      `${500 / 6}%`,
    ]);
    // No segment joins 3 Aug to 17 Aug across the empty week.
    expect(
      [...line.querySelectorAll("polyline")].map((node) => node.getAttribute("points")),
    ).toEqual(["0.5,50", "2.5,0"]);
    expect(
      screen
        .getByRole("table", { name: "Weekly compaction trend (UTC weeks)" })
        .querySelectorAll("tbody tr"),
    ).toHaveLength(2);
  });

  it("draws input that is not a weekly grid as reported and never joins it", () => {
    const week = (date: string, value: number) => ({
      week: date,
      events: 1,
      turns: 10,
      per100Turns: value,
    });
    const odd = [
      [week("2026-08-03", 10), week("not-a-week", 10), week("2026-08-17", 10)],
      [week("2026-08-17", 10), week("2026-08-10", 10)],
      [week("2026-08-03", 10), week("2026-08-05", 10)],
      [week("2016-08-01", 10), week("2026-08-03", 10)],
    ];
    for (const trend of odd)
      expect(weekLayout(trend)).toEqual({
        columns: trend.map((item) => item.week),
        positions: trend.map((_item, index) => index),
        joined: false,
      });
    expect(weekLayout([week("2026-08-03", 10)])).toEqual({
      columns: ["2026-08-03"],
      positions: [0],
      joined: true,
    });
    expect(weekLayout([]).columns).toEqual([]);
    render(
      createElement(UsageInsightsPanel, {
        insights: {
          ...unavailable,
          compaction: {
            ...unavailable.compaction,
            ...coverage(["claude"], []),
            events: 2,
            turns: 20,
            trend: odd[3] ?? [],
          },
        },
      }),
    );
    const line = screen.getByRole("img", { name: /^Compactions per 100 turns/ });
    // Ten years apart: two points, no segment between them.
    expect(line.querySelectorAll(".trend-dot")).toHaveLength(2);
    expect(
      [...line.querySelectorAll("polyline")].map((node) => node.getAttribute("points")),
    ).toEqual(["0.5,0", "1.5,0"]);
  });

  it("writes a zero or a low point's value under it, clear of the line", () => {
    const reported = [
      { week: "2026-06-01", events: 3, turns: 10, per100Turns: 30 },
      { week: "2026-06-08", events: 1, turns: 2500, per100Turns: 0.04 },
      { week: "2026-06-15", events: 3, turns: 10, per100Turns: 30 },
      { week: "2026-06-22", events: 0, turns: 10, per100Turns: 0 },
      { week: "2026-06-29", events: 2, turns: 10, per100Turns: 20 },
      // Written 0.0 beside a lower neighbour: still under its point.
      { week: "2026-07-06", events: 1, turns: 2500, per100Turns: 0.04 },
      { week: "2026-07-13", events: 0, turns: 10, per100Turns: 0 },
    ];
    render(
      createElement(UsageInsightsPanel, {
        insights: {
          ...unavailable,
          compaction: {
            ...unavailable.compaction,
            ...coverage(["claude"], []),
            events: 10,
            turns: 5050,
            trend: reported,
          },
        },
      }),
    );
    const line = screen.getByRole("img", { name: /^Compactions per 100 turns/ });
    expect(
      [...line.querySelectorAll(".point-value")].map((node) =>
        node.hasAttribute("data-below"),
      ),
    ).toEqual([false, true, false, true, false, true, true]);
  });

  it("writes only the highest and latest values once weeks lack room", () => {
    const reported = [
      { week: "2026-06-01", events: 9, turns: 10, per100Turns: 90 },
      { week: "2026-06-08", events: 1, turns: 10, per100Turns: 10 },
      { week: "2026-08-17", events: 2, turns: 10, per100Turns: 20 },
    ];
    render(
      createElement(UsageInsightsPanel, {
        insights: {
          ...unavailable,
          compaction: {
            ...unavailable.compaction,
            ...coverage(["claude"], []),
            events: 12,
            turns: 30,
            trend: reported,
          },
        },
      }),
    );
    const line = screen.getByRole("img", { name: /^Compactions per 100 turns/ });
    expect(line.querySelectorAll(".point-value")).toHaveLength(3);
    expect(line.querySelectorAll(".trend-dot")).toHaveLength(3);
    // At 280px only the peak and the latest are written; the 10.0 between them
    // waits for a plot of 640px or more.
    expect(
      [...line.querySelectorAll('.point-value b[data-tiers~="0"]')].map(
        (node) => node.textContent,
      ),
    ).toEqual(["90.0", "20.0"]);
    expect(line.querySelector('.point-value b:not([data-tiers~="0"])')).toHaveAttribute(
      "data-tiers",
      "2 3",
    );
    // Every value stays in the accessible name and the table.
    expect(line).toHaveAccessibleName(/week of 2026-06-08 10\.0/);
  });

  it("writes only the values that clear each other on the narrowest plot", () => {
    // Eight 1000.0 weeks are 35px apart at 320px and each value is 42px wide: the
    // latest, the peak, then every other one from the latest.
    const wide = Array.from({ length: 8 }, () => "1000.0");
    expect([...writtenValues(wide, [0, 1, 2, 3, 4, 5, 6, 7], 8, 0)].sort()).toEqual([
      0, 3, 5, 7,
    ]);
    // Fifty weeks: a peak two weeks before the latest value is not written; the
    // first week, far from both, is.
    expect(
      [...writtenValues(["9.0", "90.0", "80.0"], [0, 47, 49], 50, 1)].sort(),
    ).toEqual([0, 2]);
    // Short lines keep every value.
    expect([...writtenValues(["n/a", "10.0", "10.0"], [0, 1, 2], 3, 1)].sort()).toEqual(
      [0, 1, 2],
    );
  });

  it("never writes a value whose plate would cover another point", () => {
    // 52 weeks at 320px: the latest 80.0 sits under its point, between the 60.0
    // two weeks before and the 100.0 just before, so either side would cover a
    // point; it waits for a 960px plot, where under its point is clear and the
    // 60.0 above its own point clears it too.
    const reported = [
      { week: "2025-08-04", events: 0, turns: 10, per100Turns: 0 },
      { week: "2026-07-13", events: 6, turns: 10, per100Turns: 60 },
      { week: "2026-07-20", events: 10, turns: 10, per100Turns: 100 },
      { week: "2026-07-27", events: 8, turns: 10, per100Turns: 80 },
    ];
    render(
      createElement(UsageInsightsPanel, {
        insights: {
          ...unavailable,
          compaction: {
            ...unavailable.compaction,
            ...coverage(["claude"], []),
            events: 24,
            turns: 40,
            trend: reported,
          },
        },
      }),
    );
    const line = screen.getByRole("img", { name: /^Compactions per 100 turns/ });
    expect(line).toHaveStyle({ "--trend-count": "52" });
    expect(
      [...line.querySelectorAll(".point-value b")].map((node) => [
        node.textContent,
        node.getAttribute("data-tiers"),
      ]),
    ).toEqual([
      ["0.0", "0 1 2 3"],
      ["60.0", "3"],
      ["100.0", "0 1 2"],
      ["80.0", "3"],
    ]);
    const labels = ["0.0", "60.0", "100.0", "80.0"];
    const columns = [0, 49, 50, 51];
    const heights = [0, 0.6, 1, 0.8];
    // Under its point, 80.0 covers the 60.0 point; above it, the 100.0 point.
    expect(coversPoint(3, true, labels, columns, 52, heights)).toBe(true);
    expect(coversPoint(3, false, labels, columns, 52, heights)).toBe(true);
    expect(coversPoint(3, true, labels, columns, 52, heights, 960)).toBe(false);
    // The peak's value above its point covers nothing.
    expect(coversPoint(2, false, labels, columns, 52, heights)).toBe(false);
    expect(line).toHaveAccessibleName(/week of 2026-07-27 80\.0/);
  });

  it("drops the peak's value when it would collide with the latest one", () => {
    // 107 weeks: the peak and the latest week sit two columns apart, around an
    // empty week, so the peak's value is not written; the first week's is.
    const reported = [
      { week: "2024-08-05", events: 1, turns: 10, per100Turns: 10 },
      { week: "2026-08-03", events: 10, turns: 10, per100Turns: 100 },
      { week: "2026-08-17", events: 10, turns: 10, per100Turns: 100 },
    ];
    render(
      createElement(UsageInsightsPanel, {
        insights: {
          ...unavailable,
          compaction: {
            ...unavailable.compaction,
            ...coverage(["claude"], []),
            events: 21,
            turns: 30,
            trend: reported,
          },
        },
      }),
    );
    const line = screen.getByRole("img", { name: /^Compactions per 100 turns/ });
    expect(line).toHaveStyle({ "--trend-count": "107" });
    expect(
      [...line.querySelectorAll(".point-value b")].map((node) => node.textContent),
    ).toEqual(["10.0", "100.0"]);
    expect(
      [...line.querySelectorAll("polyline")].map((node) => node.getAttribute("points")),
    ).toEqual(["0.5,90", "104.5,0", "106.5,0"]);
    expect(line).toHaveAccessibleName(/week of 2026-08-03 100\.0/);
  });
});
