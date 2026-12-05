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
  gaugeShares,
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
    ["Visible output", 17_300],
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
      "Visible output 17.3k 11%",
      "Reasoning 4.90k 3%",
    ]);
    expect(legend[1]?.querySelector("b [aria-hidden]")).toHaveAttribute(
      "title",
      "93,000 tokens",
    );
    expect(legend[1]?.querySelector("b .sr-only")).toHaveTextContent("93,000 tokens");
  });

  it("adds unattributed tokens as a hatched part so the ring adds up to the headline", () => {
    const { container } = render(
      createElement(ActivityCatalog, {
        catalog: {
          ...catalog,
          tokenComposition: [...catalog.tokenComposition, ["Unattributed", 20_000]],
        },
      }),
    );
    const ring = screen.getByRole("img", {
      name: /Provider-reported token composition/,
    });
    // 162,200 attributed + 20,000 unattributed: the hero's total_tokens.
    expect(ring).toHaveAccessibleName(
      "Provider-reported token composition, 182,200 tokens",
    );
    expect(ring.querySelector("p")).toHaveTextContent("182ktokens");
    const sectors = [...ring.querySelectorAll<SVGPathElement>("path.mix-sector")];
    expect(sectors).toHaveLength(5);
    const hatch = ring.querySelector("pattern")?.getAttribute("id");
    expect(hatch).toMatch(/^token-hatch-/);
    expect(sectors[4]).toHaveClass("token-segment-4");
    expect(sectors[4]).toHaveAttribute("fill", `url(#${hatch})`);
    const legend = [...container.querySelectorAll(".token-legend li")];
    expect(legend.at(-1)).toHaveTextContent("Unattributed");
    expect(legend.at(-1)?.querySelector("i rect")).toHaveAttribute(
      "fill",
      `url(#${hatch})`,
    );
    expect(legend.at(-1)?.querySelector(".token-share")).toHaveTextContent("11%");
    const shares = [...container.querySelectorAll(".token-legend .token-share")].map(
      (node) => Number.parseInt(node.textContent ?? "", 10),
    );
    expect(shares.reduce((sum, value) => sum + value, 0)).toBe(100);
  });

  it("draws no sector for an empty part and keeps every count in the legend", () => {
    const { container } = render(
      createElement(ActivityCatalog, {
        catalog: {
          ...catalog,
          tokenComposition: [
            ["Input", 10],
            ["Cache", 0],
            ["Visible output", 0],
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
            ["Visible output", 0],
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
    const track = container.querySelector("svg.gauge-track");
    expect(track).toHaveAttribute("role", "img");
    const segments = container.querySelectorAll("svg.gauge-track rect.gauge-segment");
    expect([...segments].map((node) => node.getAttribute("class"))).toEqual([
      "gauge-segment status-0",
      "gauge-segment status-1",
      "gauge-segment status-2",
    ]);
    // 6 / 8, 1 / 8, 1 / 8 of the track, the outlined tone inset by half its
    // stroke so the stroke stays inside.
    expect(segments[0]).toHaveAttribute("x", "0%");
    expect(segments[0]).toHaveAttribute("width", "75%");
    expect(segments[1]).toHaveAttribute("x", "75%");
    expect(segments[2]).toHaveAttribute("x", "87.5%");
    // The two 2px gaps come out of the track first; the shares split the rest.
    const box = (index: number) => segments[index]?.getAttribute("style") ?? "";
    expect(box(0)).toContain("width: calc(-0px + 0.75 * (100% - 4px))");
    expect(box(1)).toContain("x: calc(2px + 0.75 * (100% - 4px))");
    expect(box(1)).toContain("width: calc(-0px + 0.125 * (100% - 4px))");
    expect(box(2)).toContain("x: calc(4.5px + 0.875 * (100% - 4px))");
    expect(box(2)).toContain("width: calc(-1px + 0.125 * (100% - 4px))");
    expect(segments[2]?.querySelector("title")).toHaveTextContent("in progress: 1");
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
    expect(container.querySelector(".gauge-segment")).toHaveAttribute("width", "100%");
  });

  it("keeps a rare status visible and the track full", () => {
    expect(gaugeShares([997, 2, 1]).map((share) => Number(share.toFixed(6)))).toEqual([
      97, 1.5, 1.5,
    ]);
    expect(gaugeShares([3, 1]).reduce((sum, share) => sum + share, 0)).toBe(100);
    expect(gaugeShares([0, 0])).toEqual([0, 0]);
    // Scaling the others down never pushes one under the floor.
    const shares = gaugeShares([984, 15, 1]);
    expect(Math.min(...shares)).toBeGreaterThanOrEqual(1.5);
    expect(shares.reduce((sum, share) => sum + share, 0)).toBeCloseTo(100, 9);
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
    const median = container.querySelector(".pressure-median");
    expect(median).toHaveTextContent("median 43.8%");
    // Each label puts its own N% point on the N% mark, so it never leaves the track.
    expect(median).toHaveStyle({ left: "43.75%", transform: "translateX(-43.75%)" });
    expect(container.querySelector(".pressure-p95")).toHaveTextContent("p95 61.3%");
    expect(container.querySelector("svg.pressure-track")).toHaveAttribute(
      "aria-hidden",
      "true",
    );
    expect(container.querySelector(".pressure-tick-mark")).toHaveAttribute(
      "x1",
      "61.25%",
    );
    expect(container.querySelector(".pressure-fill")).toHaveAttribute(
      "width",
      "43.75%",
    );
    expect(container.querySelector(".pressure-saturated")).toBeNull();
    expect(container.querySelector(".pressure-axis")).toHaveTextContent("0%50%100%");
  });

  it("anchors a label near the end by its width and marks saturation", () => {
    const { container, rerender } = render(
      createElement(PressureGauge, { median: 87.9, p95: 140 }),
    );
    expect(container.querySelector(".pressure-median")).toHaveStyle({
      left: "87.9%",
      transform: "translateX(-87.9%)",
    });
    expect(container.querySelector(".pressure-p95")).toHaveTextContent("p95 140.0%");
    expect(container.querySelector(".pressure-p95")).toHaveStyle({
      left: "100%",
      transform: "translateX(-100%)",
    });
    expect(container.querySelector(".pressure-tick-mark")).toHaveAttribute(
      "x1",
      "100%",
    );
    expect(container.querySelector(".pressure-saturated")).not.toBeNull();
    expect(
      screen.getByRole("img", {
        name: "Context pressure: median 87.9%, p95 140.0% of the context window; values above 100% end the track.",
      }),
    ).toBeInTheDocument();
    rerender(createElement(PressureGauge, { median: 0, p95: null }));
    expect(container.querySelector(".pressure-median")).toHaveStyle({
      left: "0%",
      transform: "translateX(-0%)",
    });
    expect(container.querySelector(".pressure-tick")).toBeNull();
    rerender(createElement(PressureGauge, { median: null, p95: null }));
    expect(
      screen.getByText("No context samples in this selection."),
    ).toBeInTheDocument();
    expect(container.querySelector(".pressure-tick")).toBeNull();
  });
});
