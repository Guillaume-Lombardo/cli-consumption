// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import type { DashboardChartCatalog } from "@cli-consumption/contracts";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, describe, expect, it } from "vitest";
import {
  ActivityCatalog,
  CompletionGauge,
  ConversationCards,
  PressureGauge,
  wholePercentages,
} from "../src/react";

afterEach(cleanup);

const days = Array.from({ length: 364 }, (_, index) => ({
  date: new Date(Date.UTC(2025, 7, 31 + index)).toISOString().slice(0, 10),
  observed: index >= 356,
  values: index >= 356 ? { tokens: [0, 1, 3, 6, 9, 12, 0, 0][index - 356] ?? 0 } : {},
}));

const catalog: DashboardChartCatalog = {
  availableBreakdowns: ["provider"],
  availableMetrics: ["tokens"],
  currentStreak: 0,
  dailyPeakTokens: 12,
  days,
  longestStreak: 5,
  rankings: { models: [], projects: [], providers: [], tools: [] },
  // Mutually exclusive counters (ADR 0006): reasoning is not part of output.
  tokenComposition: [
    ["Input", 47_000],
    ["Cache", 93_000],
    ["Output", 17_300],
    ["Reasoning", 4_900],
  ],
  tokenSeries: ["2026-08-24", "2026-08-25", "2026-08-26"].map((date, index) => ({
    date,
    models: [],
    providers: [
      {
        id: "provider:label:0" as const,
        kind: "label" as const,
        label: "codex",
        value: [5, 0, 12][index] ?? 0,
      },
    ],
    total: [5, 0, 12][index] ?? 0,
  })),
};

describe("token mix ring", () => {
  it("prints the total of its four parts at the centre and shares adding up to 100%", () => {
    const { container } = render(createElement(ActivityCatalog, { catalog }));
    const ring = screen.getByRole("img", {
      name: /Provider-reported token composition/,
    });
    // 47,000 + 93,000 + 17,300 + 4,900: no part is counted twice.
    // The parts are read once, from the legend, not again in the ring's name.
    expect(ring).toHaveAccessibleName(
      "Provider-reported token composition, 162,200 tokens",
    );
    expect(ring.querySelector("p")).toHaveTextContent("162ktokens");
    expect(ring.querySelector("p")).toHaveAttribute("title", "162,200 tokens");
    expect(ring.querySelectorAll("path.mix-sector")).toHaveLength(4);
    const shares = [...container.querySelectorAll(".token-legend .token-share")].map(
      (node) => Number.parseInt(node.textContent ?? "", 10),
    );
    expect(shares.reduce((sum, value) => sum + value, 0)).toBe(100);
    // Counts read compactly; the exact count is the title and the accessible text.
    const legend = [...container.querySelectorAll(".token-legend li")];
    expect(
      legend.map(
        (node) =>
          `${node.querySelector(".token-label")?.textContent} ${node.querySelector("b [aria-hidden]")?.textContent} ${node.querySelector(".token-share")?.textContent}`,
      ),
    ).toEqual([
      "Input 47.0k 29%",
      "Cache 93.0k 57%",
      "Output 17.3k 11%",
      "Reasoning 4.90k 3%",
    ]);
    expect(legend[1]?.querySelector("b [aria-hidden]")).toHaveAttribute(
      "title",
      "93,000 tokens",
    );
    expect(legend[1]?.querySelector("b .sr-only")).toHaveTextContent("93,000 tokens");
  });

  it("draws no sector for an empty part and keeps every count in the legend", () => {
    const { container } = render(
      createElement(ActivityCatalog, {
        catalog: {
          ...catalog,
          tokenComposition: [
            ["Input", 10],
            ["Cache", 0],
            ["Output", 0],
            ["Reasoning", 0],
          ],
        },
      }),
    );
    expect(container.querySelectorAll("path.mix-sector")).toHaveLength(1);
    expect(container.querySelectorAll(".token-legend li")).toHaveLength(4);
  });

  it("never writes a non-zero count as 0% or a partial one as 100%", () => {
    const { container } = render(
      createElement(ActivityCatalog, {
        catalog: {
          ...catalog,
          tokenComposition: [
            ["Input", 999],
            ["Cache", 1],
            ["Output", 0],
            ["Reasoning", 0],
          ],
        },
      }),
    );
    expect(
      [...container.querySelectorAll(".token-legend .token-share")].map(
        (node) => node.textContent,
      ),
    ).toEqual([">99%", "<1%", "0%", "0%"]);
  });

  it("splits whole percentages by largest remainder", () => {
    expect(wholePercentages([1, 1, 1])).toEqual([34, 33, 33]);
    expect(wholePercentages([47_000, 93_000, 17_300, 4_900])).toEqual([29, 57, 11, 3]);
    expect(wholePercentages([0, 0])).toEqual([0, 0]);
    expect(wholePercentages([1, 999_999]).reduce((sum, value) => sum + value)).toBe(
      100,
    );
  });
});

describe("token rankings", () => {
  it("writes token rankings compactly and keeps the exact count accessible", () => {
    const { container } = render(
      createElement(ActivityCatalog, {
        catalog: {
          ...catalog,
          rankings: {
            ...catalog.rankings,
            providers: [
              ["codex", 4_560_000],
              ["claude", 950],
            ],
          },
        },
      }),
    );
    const bars = [...container.querySelectorAll(".catalog-rankings .bar")];
    // The eye reads the compact value; assistive technology reads the exact one,
    // once: the row has no separate name.
    expect(
      bars.map((bar) => bar.querySelector("b [aria-hidden]")?.textContent),
    ).toEqual(["4.56M", "950"]);
    expect(bars[0]).not.toHaveAttribute("aria-label");
    expect(bars[0]?.querySelector("b [aria-hidden]")).toHaveAttribute(
      "title",
      "4,560,000 tokens",
    );
    expect(bars[0]?.querySelector("b .sr-only")).toHaveTextContent("4,560,000 tokens");
    expect(bars[0]?.querySelector("b")?.querySelectorAll("[title]")).toHaveLength(1);
  });
});

describe("conversation cards", () => {
  it("write a conversation's tokens compactly and keep the exact count", () => {
    const { container } = render(
      createElement(ConversationCards, {
        items: [
          {
            cost: "$0.01",
            id: "c1",
            machine: "laptop",
            models: "gpt-5.4",
            project: "demo-api",
            provider: "codex",
            started: "13 Aug 2026",
            tokens: 21_600,
            turns: "3",
          },
        ],
        onInspect: () => undefined,
      }),
    );
    const tokens = container.querySelectorAll(".conversation-card dd")[1];
    expect(tokens?.querySelector("[aria-hidden]")).toHaveTextContent("21.6k");
    expect(tokens?.querySelector("[aria-hidden]")).toHaveAttribute(
      "title",
      "21,600 tokens",
    );
    expect(tokens?.querySelector(".sr-only")).toHaveTextContent("21,600 tokens");
  });
});

describe("token series", () => {
  it("draws the overall total as a line on the headline buckets and keeps breakdowns as columns", () => {
    const { container } = render(
      createElement(ActivityCatalog, { catalog, trimLeadingDays: false }),
    );
    const panel = () => container.querySelector(".token-series-panel");
    // The breakdown opened by default stays stacked columns with a legend.
    expect(panel()?.querySelectorAll(".trend-col")).toHaveLength(3);
    expect(panel()?.querySelector(".trend-path")).toBeNull();
    expect(panel()?.querySelector(".activity-legend")).toHaveTextContent("codex");
    fireEvent.change(screen.getByLabelText("Token series breakdown"), {
      target: { value: "overall" },
    });
    expect(panel()?.querySelector(".trend")).toHaveAttribute("data-shape", "line");
    expect(panel()?.querySelectorAll(".trend-col")).toHaveLength(0);
    expect(panel()?.querySelector("polyline")?.getAttribute("points")).toBe(
      "0.5,58.33333333333333 1.5,100 2.5,0",
    );
    const dots = panel()?.querySelectorAll<HTMLElement>(".trend-dot") ?? [];
    expect(dots).toHaveLength(3);
    expect(dots[1]).toHaveAttribute("title", "2026-08-25: 0");
    expect(dots[2]).toHaveAttribute("data-peak", "true");
    // The same peak label and axis as the columns; one series needs no legend.
    expect(panel()?.querySelector(".trend-peak")).toHaveTextContent("1226 Aug");
    // The compact peak keeps its exact value on hover.
    expect(panel()?.querySelector(".trend-peak")).toHaveAttribute(
      "title",
      "2026-08-26: 12",
    );
    expect(panel()?.querySelector(".trend-axis")).toHaveTextContent("24 Aug26 Aug");
    expect(panel()?.querySelector(".activity-legend")).toBeNull();
    expect(panel()?.querySelector(".trend-plot")?.getAttribute("aria-label")).toContain(
      "peak 12 on 2026-08-26",
    );
  });
});

describe("activity calendar levels", () => {
  it("gives every active level its own filled height in the cells and the legend", () => {
    const { container } = render(createElement(ActivityCatalog, { catalog }));
    const levels = [...container.querySelectorAll(".activity-cell")]
      .slice(356, 362)
      .map((cell) => cell.getAttribute("data-level"));
    expect(levels).toEqual(["0", "1", "1", "2", "3", "4"]);
    expect(
      [...container.querySelectorAll(".activity-legend i")].map((node) =>
        node.getAttribute("data-level"),
      ),
    ).toEqual(expect.arrayContaining(["-1", "0", "1", "2", "3", "4"]));
  });
});

describe("turn outcomes gauge", () => {
  it("leads with the completed share and writes every status count", () => {
    const { container } = render(
      createElement(CompletionGauge, {
        rows: [
          ["completed", 6],
          ["aborted", 1],
          ["in_progress", 1],
        ],
      }),
    );
    expect(container.querySelector(".gauge-figure")).toHaveTextContent(
      "6 / 8 completed 75.0%",
    );
    expect(
      screen.getByRole("img", {
        name: "Turn outcomes: 6 / 8 completed (75.0%); completed 6, aborted 1, in progress 1.",
      }),
    ).toBeInTheDocument();
    const segments = container.querySelectorAll<HTMLElement>(".gauge-segment");
    expect([...segments].map((node) => node.className)).toEqual([
      "gauge-segment status-0",
      "gauge-segment status-1",
      "gauge-segment status-2",
    ]);
    expect(segments[0]?.style.flexGrow).toBe("6");
    expect(
      [...container.querySelectorAll(".gauge-legend li")].map(
        (node) => node.textContent,
      ),
    ).toEqual(["completed 6", "aborted 1", "in progress 1"]);
  });

  it("never paints another status as completed", () => {
    const { container } = render(
      createElement(CompletionGauge, { rows: [["aborted", 2]] }),
    );
    expect(container.querySelector(".gauge-figure")).toHaveTextContent(
      "0 / 2 completed 0.0%",
    );
    expect(container.querySelector(".gauge-segment")).toHaveClass("status-1");
  });

  it("states an empty selection", () => {
    render(createElement(CompletionGauge, { rows: [] }));
    expect(screen.getByText("No matching measurements.")).toBeInTheDocument();
  });
});

describe("context pressure gauge", () => {
  it("marks the median and the p95 on one 0–100% track with their values", () => {
    const { container } = render(
      createElement(PressureGauge, { median: 43.75, p95: 61.25 }),
    );
    expect(
      screen.getByRole("img", {
        name: "Context pressure: median 43.8%, p95 61.3% of the context window.",
      }),
    ).toBeInTheDocument();
    expect(container.querySelector(".pressure-median")).toHaveTextContent(
      "median 43.8%",
    );
    expect(container.querySelector(".pressure-median")).toHaveStyle({ left: "43.75%" });
    expect(container.querySelector(".pressure-p95")).toHaveTextContent("p95 61.3%");
    expect(container.querySelector(".pressure-tick")).toHaveStyle({ left: "61.25%" });
    expect(container.querySelector(".pressure-track .gauge-segment")).toHaveStyle({
      width: "43.75%",
    });
    expect(container.querySelector(".pressure-axis")).toHaveTextContent("0%50%100%");
  });

  it("keeps a mark inside the track and draws nothing unmeasured", () => {
    const { container, rerender } = render(
      createElement(PressureGauge, { median: 4, p95: 140 }),
    );
    expect(container.querySelector(".pressure-median")).toHaveAttribute(
      "data-edge",
      "start",
    );
    expect(container.querySelector(".pressure-p95")).toHaveAttribute(
      "data-edge",
      "end",
    );
    expect(container.querySelector(".pressure-tick")).toHaveStyle({ left: "100%" });
    rerender(createElement(PressureGauge, { median: null, p95: null }));
    expect(
      screen.getByText("No context samples in this selection."),
    ).toBeInTheDocument();
    expect(container.querySelector(".pressure-tick")).toBeNull();
  });
});
