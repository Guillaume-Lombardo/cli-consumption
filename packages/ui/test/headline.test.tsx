// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import type { DashboardChartCatalog } from "@cli-consumption/contracts";
import { cleanup, render, screen, within } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, describe, expect, it } from "vitest";
import {
  formatDay,
  formatPeriod,
  formatTimestamp,
  isUnavailable,
  periodChange,
} from "../src/index";
import {
  HeadlineMetrics,
  type HeadlineValues,
  TrendColumns,
  tokenTrend,
} from "../src/react";

afterEach(cleanup);

const values: HeadlineValues = {
  activeDays: 4,
  activeMs: 90 * 60_000,
  closedTurns: 12,
  conversations: 3,
  cost: { amount: 0.5, partial: true, unpricedCalls: 1 },
  dailyPeakTokens: 47_100,
  durationP50: 42 * 60_000,
  modelCalls: 9,
  pressureP95: 61.25,
  throughput: 1.44,
  tokens: 162_200,
  tokensPerTurn: 32_200,
  ttftP50: 855,
};

describe("period change", () => {
  it("is neutral, signed and rounded", () => {
    expect(periodChange(150, 100)).toEqual({ direction: "up", text: "+50%" });
    expect(periodChange(95, 100)).toEqual({ direction: "down", text: "−5.0%" });
    expect(periodChange(100, 100)).toEqual({ direction: "flat", text: "±0%" });
    expect(periodChange(100.01, 100)).toEqual({ direction: "flat", text: "±0%" });
    expect(periodChange(0, 0)).toEqual({ direction: "flat", text: "±0%" });
    expect(periodChange(3, 0)).toEqual({ direction: "new", text: "new" });
  });

  it("refuses values that cannot be compared", () => {
    for (const [current, previous] of [
      [null, 1],
      [1, undefined],
      [Number.NaN, 1],
      [1, Number.POSITIVE_INFINITY],
      [-1, 1],
      [1, -1],
    ] as const) {
      expect(periodChange(current, previous)).toBeNull();
    }
  });
});

describe("period and day labels", () => {
  it("names the UTC span and its length", () => {
    expect(
      formatPeriod(new Date("2026-08-03T00:00:00Z"), new Date("2026-08-23T23:59:59Z")),
    ).toBe("3 Aug – 23 Aug 2026 · 21 d");
    expect(
      formatPeriod(new Date("2026-08-03T00:00:00Z"), new Date("2026-08-03T12:00:00Z")),
    ).toContain("3 Aug 2026");
    expect(formatPeriod(null, new Date())).toBe("All history");
    expect(formatPeriod(new Date("invalid"), new Date())).toBe("All history");
    expect(formatDay("2026-08-08")).toBe("8 Aug");
    expect(formatDay("not-a-day")).toBe("not-a-day");
  });

  it("formats conversation starts in UTC and keeps unknown input visible", () => {
    expect(formatTimestamp("2026-08-06T09:00:00.000000+00:00")).toBe(
      "2026-08-06 09:00 UTC",
    );
    expect(formatTimestamp("2026-08-06T11:30:00+02:00")).toBe("2026-08-06 09:30 UTC");
    expect(formatTimestamp(null)).toBe("Unknown");
    expect(formatTimestamp("garbage")).toBe("garbage");
    expect(isUnavailable("n/a")).toBe(true);
    expect(isUnavailable("—")).toBe(true);
    expect(isUnavailable("0")).toBe(false);
  });
});

describe("headline metrics", () => {
  it("leads with total tokens and labels every change with its comparison", () => {
    const { container } = render(
      createElement(HeadlineMetrics, {
        comparison: { label: "vs prior 21 d", span: "13 Jul – 2 Aug 2026 · 21 d" },
        currency: "USD",
        period: "3 Aug – 23 Aug 2026 · 21 d",
        previous: {
          activeDays: 4,
          closedTurns: 8,
          conversations: 0,
          cost: { amount: 1, partial: false, unpricedCalls: 0 },
          tokens: 200_000,
        },
        tokensHelp: "Local provider counters · not billing data",
        trend: [
          { date: "2026-08-03", value: 10 },
          { date: "2026-08-04", value: 0 },
          { date: "2026-08-05", value: 40 },
        ],
        values,
      }),
    );
    const band = screen.getByRole("region", { name: "Headline metrics" });
    expect(within(band).getByText("3 Aug – 23 Aug 2026 · 21 d")).toBeInTheDocument();
    expect(
      within(band).getByText("compared with 13 Jul – 2 Aug 2026 · 21 d"),
    ).toBeInTheDocument();
    const hero = container.querySelector(".metric-hero");
    expect(hero).toHaveTextContent("Total tokens162,200");
    expect(hero).toHaveTextContent("−19% vs prior 21 d");
    expect(hero).toHaveTextContent("not billing data");
    const cost = container.querySelector(".metric-key");
    expect(cost).toHaveTextContent("$0.50 (partial)");
    expect(cost).toHaveTextContent("−50% vs prior 21 d");
    expect(cost).toHaveTextContent("1 unpriced call excluded, not counted as zero");
    const directions = [...container.querySelectorAll(".metric-delta")].map((node) =>
      node.getAttribute("data-direction"),
    );
    expect(directions).toEqual(["down", "down", "up", "flat", "new"]);
    expect(container.querySelectorAll(".metric-readout")).toHaveLength(8);
    expect(screen.getByText("Turn rate").nextSibling).toHaveTextContent("1.4/h");
  });

  it("shows no change without a comparable period and keeps n/a explicit", () => {
    const { container } = render(
      createElement(HeadlineMetrics, {
        comparison: null,
        currency: "USD",
        period: "All history",
        previous: null,
        tokensHelp: "not billing data",
        trend: [],
        values: {
          ...values,
          cost: { amount: null, partial: false, unpricedCalls: 2 },
          ttftP50: null,
        },
      }),
    );
    expect(container.querySelector(".metric-delta")).toBeNull();
    expect(container.querySelector(".metric-key")).toHaveAttribute(
      "data-unavailable",
      "true",
    );
    expect(screen.getByText("Median TTFT").nextSibling).toHaveTextContent("—");
    expect(
      screen.getByText("No timestamped token calls in this selection; totals only."),
    ).toBeInTheDocument();
  });
});

describe("trend columns", () => {
  it("marks the peak and zero days and offers a table alternative", () => {
    const { container } = render(
      createElement(TrendColumns, {
        emptyText: "empty",
        format: (value: number) => `${value}`,
        label: "Tokens per UTC day",
        points: [
          { date: "2026-08-03", value: 10 },
          { date: "2026-08-04", value: 0 },
          { date: "2026-08-05", value: 40 },
        ],
      }),
    );
    const plot = screen.getByRole("img");
    expect(plot.getAttribute("aria-label")).toContain("peak 40 on 2026-08-05");
    const columns = container.querySelectorAll(".trend-col");
    expect(columns).toHaveLength(3);
    expect(columns[0]).toHaveStyle({ height: "25%" });
    expect(columns[1]).toHaveAttribute("data-zero", "true");
    expect(columns[2]).toHaveAttribute("data-peak", "true");
    expect(container.querySelectorAll("table tbody tr")).toHaveLength(3);
  });

  it("drops leading empty days only when no period start is selected", () => {
    const catalog = {
      tokenSeries: [
        { date: "2026-08-01", total: 0, providers: [], models: [] },
        { date: "2026-08-02", total: 5, providers: [], models: [] },
        { date: "2026-08-03", total: 0, providers: [], models: [] },
      ],
    } as unknown as DashboardChartCatalog;
    expect(tokenTrend(catalog, true).map((point) => point.date)).toEqual([
      "2026-08-02",
      "2026-08-03",
    ]);
    expect(tokenTrend(catalog, false)).toHaveLength(3);
    expect(
      tokenTrend({ tokenSeries: [] } as unknown as DashboardChartCatalog, true),
    ).toEqual([]);
  });
});
