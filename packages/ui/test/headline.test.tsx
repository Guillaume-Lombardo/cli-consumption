// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import type { DashboardChartCatalog } from "@cli-consumption/contracts";
import { act, cleanup, render, screen } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  COMPARISON_TITLE,
  comparableWindow,
  formatDay,
  formatBounds,
  formatOutsideExport,
  selectionBounds,
  formatPeriod,
  formatTimestamp,
  isUnavailable,
  periodChange,
  plottedSpan,
} from "../src/index";
import {
  bucketTrend,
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
  throughput: { perHour: 1.44, coverage: 1 },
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
  });

  it("has no baseline when the previous period is empty", () => {
    // Same rule as compareMetric: a change from zero is not a percentage.
    expect(periodChange(0, 0)).toBeNull();
    expect(periodChange(3, 0)).toBeNull();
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

describe("comparison rule shared by both renderers", () => {
  const previous = {
    start: new Date("2026-08-01T00:00:00Z"),
    end: new Date("2026-08-07T23:59:59.999Z"),
  };

  it("compares only with a non-empty period inside the known data", () => {
    expect(comparableWindow(previous, { conversations: 3 })).toBe(previous);
    expect(comparableWindow(previous, { conversations: 0 })).toBeNull();
    expect(comparableWindow(null, { conversations: 3 })).toBeNull();
    // A bounded export covers the period, or the change is not shown.
    const covered = {
      since: new Date("2026-08-01T00:00:00Z"),
      until: new Date("2026-09-01T00:00:00Z"),
    };
    expect(comparableWindow(previous, { conversations: 3, coverage: covered })).toBe(
      previous,
    );
    expect(
      comparableWindow(previous, {
        conversations: 3,
        coverage: { since: new Date("2026-08-02T00:00:00Z"), until: null },
      }),
    ).toBeNull();
    expect(
      comparableWindow(previous, {
        conversations: 3,
        coverage: { since: null, until: new Date("2026-08-07T00:00:00Z") },
      }),
    ).toBeNull();
    // An open coverage is any time: the first conversation is not a bound.
    expect(
      comparableWindow(previous, {
        conversations: 1,
        coverage: { since: null, until: null },
      }),
    ).toBe(previous);
    expect(
      comparableWindow(
        { start: new Date(Number.NaN), end: previous.end },
        { conversations: 1 },
      ),
    ).toBeNull();
    expect(COMPARISON_TITLE).toContain("can count in each");
  });

  it("names the plotted span only when the chart starts after the period", () => {
    const trend = [{ date: "2025-08-31" }, { date: "2025-09-01" }];
    expect(plottedSpan(trend, null)).toBe("from 31 Aug 2025");
    expect(plottedSpan(trend, new Date("2025-08-01T00:00:00Z"))).toBe(
      "from 31 Aug 2025",
    );
    expect(plottedSpan(trend, new Date("2025-08-31T00:00:00Z"))).toBeUndefined();
    expect(plottedSpan([], null)).toBeUndefined();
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
    // A single bound is named, never labelled as all history.
    expect(formatBounds(new Date("2026-08-03T00:00:00Z"), null)).toBe(
      "from 3 Aug 2026",
    );
    expect(formatBounds(null, new Date("2026-08-16T23:59:59.999Z"))).toBe(
      "until 16 Aug 2026",
    );
    expect(formatBounds(null, null)).toBe("All history");
    // A chosen period outside the export keeps the dates entered.
    const exported = {
      exportSince: new Date("2026-08-01T00:00:00Z"),
      exportUntil: new Date("2026-08-31T00:00:00Z"),
    };
    expect(formatOutsideExport({ from: "2026-09-10", to: "" }, exported)).toBe(
      "from 10 Sep 2026, outside the export (1 Aug – 30 Aug 2026)",
    );
    expect(formatOutsideExport({ from: "", to: "2026-07-10" }, exported)).toBe(
      "until 10 Jul 2026, outside the export (1 Aug – 30 Aug 2026)",
    );
    expect(
      formatOutsideExport({ from: "2025-12-20", to: "2025-12-31" }, exported),
    ).toBe("20 Dec – 31 Dec 2025, outside the export (1 Aug – 30 Aug 2026)");
    // A start after the end is named as such, both dates kept.
    expect(
      formatOutsideExport({ from: "2026-08-24", to: "2026-08-20" }, exported),
    ).toBe("from 24 Aug 2026 to 20 Aug 2026: the start is after the end");
    expect(
      formatOutsideExport(
        { from: "2026-09-10", to: null },
        { exportSince: null, exportUntil: null },
      ),
    ).toBe("from 10 Sep 2026, outside the exported data");
    expect(formatBounds(new Date("invalid"), new Date("invalid"))).toBe("All history");
    expect(
      formatBounds(new Date("2026-08-03T00:00:00Z"), new Date("2026-08-23T12:00:00Z")),
    ).toBe("3 Aug – 23 Aug 2026 · 21 d");
    expect(formatPeriod(null, new Date())).toBe("All history");
    // Without a chosen end, an export's own end bounds the selection, not the
    // latest activity (7 Aug) inside it.
    const lastActivity = { start: null, end: new Date("2026-08-07T23:59:59.999Z") };
    const exportUntil = new Date("2026-08-17T00:00:00Z");
    const label = (
      range: { start: Date | null; end: Date },
      openEnd: boolean,
      until: Date | null,
    ) => {
      const bounds = selectionBounds(range, { openEnd, exportUntil: until });
      return formatBounds(bounds.since, bounds.until);
    };
    expect(label(lastActivity, true, exportUntil)).toBe("until 16 Aug 2026");
    expect(label(lastActivity, true, null)).toBe("All history");
    // A chosen end stays the end; a start is kept with either.
    expect(label(lastActivity, false, exportUntil)).toBe("until 7 Aug 2026");
    expect(
      label(
        { ...lastActivity, start: new Date("2026-08-03T00:00:00Z") },
        true,
        exportUntil,
      ),
    ).toBe("3 Aug – 16 Aug 2026 · 14 d");
    expect(
      label({ ...lastActivity, start: new Date("2026-08-03T00:00:00Z") }, true, null),
    ).toBe("from 3 Aug 2026");
    expect(formatPeriod(new Date("invalid"), new Date())).toBe("All history");
    expect(formatDay("2026-08-08")).toBe("8 Aug");
    // Fixed abbreviations: never the "Sept" some ICU versions print for en-GB.
    expect(formatDay("2026-09-01")).toBe("1 Sep");
    expect(formatDay("not-a-day")).toBe("not-a-day");
  });

  it("formats conversation starts with their zone and keeps unknown input visible", () => {
    expect(
      formatTimestamp("2026-08-06T09:00:00.000000+00:00", { timeZone: "UTC" }),
    ).toBe("2026-08-06 09:00 UTC");
    expect(formatTimestamp("2026-08-06T11:30:00+02:00", { timeZone: "UTC" })).toBe(
      "2026-08-06 09:30 UTC",
    );
    expect(formatTimestamp("2026-08-06T09:00:00Z", { timeZone: "Europe/Paris" })).toBe(
      "2026-08-06 11:00 CEST",
    );
    expect(formatTimestamp("2026-08-06T00:00:00+00:00", { dateOnly: true })).toBe(
      "2026-08-06",
    );
    expect(formatTimestamp(null)).toBe("Unknown");
    expect(formatTimestamp("garbage")).toBe("garbage");
    expect(isUnavailable("n/a")).toBe(true);
    expect(isUnavailable("—")).toBe(true);
    expect(isUnavailable("0")).toBe(false);
  });
});

describe("headline metrics", () => {
  it("keeps only the period length together when a note follows it", () => {
    render(
      createElement(HeadlineMetrics, {
        comparison: null,
        currency: "USD",
        period: "1 Jul – 10 Jul 2026 · 10 d, outside the export (1 Aug – 30 Aug 2026)",
        previous: null,
        tokensHelp: "Local provider counters · not billing data",
        trend: [],
        values,
      }),
    );
    const period = screen
      .getByRole("region", { name: "Headline metrics" })
      .querySelector(".headline-period b");
    expect(period).toHaveTextContent(
      "1 Jul – 10 Jul 2026 · 10 d, outside the export (1 Aug – 30 Aug 2026)",
    );
    expect(
      [...(period?.querySelectorAll(".period-length") ?? [])].map(
        (node) => node.textContent,
      ),
    ).toEqual(["· 10 d"]);
  });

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
    const period = band.querySelector(".headline-period");
    expect(period?.querySelector("b")).toHaveTextContent("3 Aug – 23 Aug 2026 · 21 d");
    expect(period?.querySelector("b + span")).toHaveTextContent(
      "compared with 13 Jul – 2 Aug 2026 · 21 d",
    );
    // The length never wraps away from the date it qualifies.
    expect(
      [...(period?.querySelectorAll(".period-length") ?? [])].map(
        (node) => node.textContent,
      ),
    ).toEqual(["· 21 d", "· 21 d"]);
    const hero = container.querySelector(".metric-hero");
    // The figure reads compactly; its exact value is its title and accessible text.
    expect(hero?.querySelector("strong [aria-hidden]")).toHaveTextContent(/^162k$/);
    expect(hero?.querySelector("strong [aria-hidden]")).toHaveAttribute(
      "title",
      "162,200 tokens",
    );
    expect(hero?.querySelector("strong")).not.toHaveAttribute("title");
    expect(hero?.querySelector("strong .sr-only")).toHaveTextContent("162,200 tokens");
    expect(hero).toHaveTextContent("−19% vs prior 21 d");
    expect(hero).toHaveTextContent("not billing data");
    const cost = container.querySelector(".metric-key");
    expect(cost?.querySelector("strong")).toHaveTextContent(/^\$0\.50$/);
    expect(cost).toHaveTextContent("partial · 1 unpriced");
    expect(cost?.getAttribute("title")).toContain(
      "1 unpriced call excluded, not counted as zero",
    );
    // Partial pricing is not comparable with a fully priced period: no cost change.
    expect(cost?.querySelector(".metric-delta")).toBeNull();
    const directions = [...container.querySelectorAll(".metric-delta")].map((node) =>
      node.getAttribute("data-direction"),
    );
    // No conversation in the previous period: that change is hidden, never "new".
    expect(directions).toEqual(["down", "up", "flat"]);
    expect(container.textContent).not.toContain("new");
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
          throughput: { perHour: null, coverage: 0 },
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
    expect(screen.getByText("Turn rate").nextSibling).toHaveTextContent("n/a");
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
        label: "Tokens",
        points: [
          { date: "2026-08-03", value: 10 },
          { date: "2026-08-04", value: 0 },
          { date: "2026-08-05", value: 40 },
        ],
      }),
    );
    const plot = screen.getByRole("img");
    expect(plot.getAttribute("aria-label")).toContain("peak 40 on 2026-08-05");
    expect(
      screen.getByText("Tokens per UTC day", { selector: "p" }),
    ).toBeInTheDocument();
    const columns = container.querySelectorAll(".trend-col");
    expect(columns).toHaveLength(3);
    // A measured day keeps a visible column however small it is.
    expect(columns[0]?.getAttribute("style")).toContain("max(3px, 25%)");
    expect(columns[1]).toHaveAttribute("data-zero", "true");
    expect(columns[2]).toHaveAttribute("data-peak", "true");
    expect(container.querySelectorAll("table tbody tr")).toHaveLength(3);
    expect(container.querySelectorAll(".trend-variant")).toHaveLength(1);
  });

  it("dates each bucket by its first plotted day and keeps partial edges", () => {
    const points = ["2025-08-31", "2025-09-01", "2025-09-02"].map((date) => ({
      date,
      value: 1,
    }));
    // 31 Aug 2025 is a Sunday: its week is cut, and it is not labelled 25 Aug.
    expect(bucketTrend(points, "week")).toEqual([
      { date: "2025-08-31", days: 1, span: 7, value: 1 },
      { date: "2025-09-01", days: 2, span: 7, value: 2 },
    ]);
    expect(bucketTrend(points, "month")).toEqual([
      { date: "2025-08-31", days: 1, span: 31, value: 1 },
      { date: "2025-09-01", days: 2, span: 30, value: 2 },
    ]);
  });

  it("buckets a long period by week or month and names the plotted span", () => {
    const start = Date.parse("2025-08-25T00:00:00Z");
    const points = Array.from({ length: 365 }, (_, index) => ({
      date: new Date(start + index * 86_400_000).toISOString().slice(0, 10),
      value: index % 7 === 0 ? 0 : index + 1,
    }));
    const { container } = render(
      createElement(TrendColumns, {
        emptyText: "empty",
        format: (value: number) => `${value}`,
        label: "Tokens",
        note: "from 25 Aug 2025",
        points,
      }),
    );
    const variants = [...container.querySelectorAll(".trend-variant")];
    expect(variants.map((node) => node.getAttribute("data-grain"))).toEqual([
      "week",
      "month",
    ]);
    expect(
      screen.getByText("Tokens per UTC week · from 25 Aug 2025"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Tokens per UTC month · from 25 Aug 2025"),
    ).toBeInTheDocument();
    const weeks = variants[0]?.querySelectorAll(".trend-col") ?? [];
    expect(weeks.length).toBeLessThanOrEqual(120);
    expect(weeks.length).toBeGreaterThan(36);
    // Every bucket and every daily value stays available as text.
    expect(container.querySelectorAll("table tbody tr")).toHaveLength(365);
    expect(variants[0]?.querySelector(".trend-axis-middle")).not.toBeNull();
    // The announced end is the last plotted day, not the start of the last bucket.
    expect(
      variants[0]?.querySelector('[role="img"]')?.getAttribute("aria-label"),
    ).toContain("to 2026-08-24;");
  });

  it("keeps the axis clear of the peak and names a weekly peak as a week", () => {
    const days = (count: number, peak: number) =>
      Array.from({ length: count }, (_, index) => ({
        date: new Date(Date.UTC(2026, 6, 1 + index)).toISOString().slice(0, 10),
        value: index === peak ? 100 : 1,
      }));
    // Nine columns: the middle label belongs to the fifth (index 4).
    for (const [peak, hidden] of [
      [3, true],
      [2, true],
      [1, false],
    ] as const) {
      const { container, unmount } = render(
        createElement(TrendColumns, {
          emptyText: "empty",
          format: (value: number) => `${value}`,
          label: "Tokens",
          points: days(9, peak),
        }),
      );
      const middle = container.querySelector(".trend-axis-middle");
      if (hidden) expect(middle, `peak at ${peak}`).toBeNull();
      else expect(middle, `peak at ${peak}`).not.toBeNull();
      unmount();
    }
    const weekly = render(
      createElement(TrendColumns, {
        emptyText: "empty",
        format: (value: number) => `${value}`,
        label: "Tokens",
        points: days(150, 40),
      }),
    );
    const fine = weekly.container.querySelector('[data-density="fine"]');
    expect(fine).toHaveAttribute("data-grain", "week");
    expect(fine?.querySelector(".trend-peak small")?.textContent).toMatch(
      /^wk \d+ \w{3}$/,
    );
    expect(fine?.querySelector(".trend-axis-middle")).not.toBeNull();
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

describe("one grain for every trend", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("lets the narrowest trend pick the grain of all of them", () => {
    const resized: Array<() => void> = [];
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(callback: () => void) {
          resized.push(callback);
        }
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    const widths = new Map<string, number>([
      ["wide", 800],
      ["narrow", 200],
    ]);
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      function (this: HTMLElement) {
        const slot = this.closest<HTMLElement>("[data-slot]")?.dataset.slot ?? "";
        return { width: widths.get(slot) ?? 0 } as DOMRect;
      },
    );
    const points = Array.from({ length: 90 }, (_, index) => ({
      date: new Date(Date.UTC(2026, 5, 1 + index)).toISOString().slice(0, 10),
      value: index + 1,
    }));
    const trend = (slot: string) =>
      createElement(
        "div",
        { "data-slot": slot, key: slot },
        createElement(TrendColumns, {
          emptyText: "empty",
          format: (value: number) => `${value}`,
          label: "Tokens",
          points,
        }),
      );
    const { container } = render(
      createElement("div", null, [trend("wide"), trend("narrow")]),
    );
    const figures = () => [...container.querySelectorAll<HTMLElement>("figure.trend")];
    // A 200 px trend makes both weekly, including the 800 px one.
    expect(figures().map((figure) => figure.hasAttribute("data-coarse"))).toEqual([
      true,
      true,
    ]);

    // Once the narrow one widens past 30rem, both go back to days.
    widths.set("narrow", 600);
    act(() => {
      for (const callback of resized) callback();
    });
    expect(figures().map((figure) => figure.hasAttribute("data-coarse"))).toEqual([
      false,
      false,
    ]);
  });
});
