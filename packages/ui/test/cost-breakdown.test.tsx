// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import type { DashboardChartCatalog } from "@cli-consumption/contracts";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, describe, expect, it } from "vitest";
import { ActivityCatalog, CostBreakdown, type CostRow } from "../src/react";

afterEach(cleanup);

const rows: Record<"provider" | "model", CostRow[]> = {
  provider: [
    {
      label: "codex",
      kind: "label",
      amount: 1.5,
      pricedCalls: 2,
      unpricedCalls: 1,
      partial: true,
    },
    {
      label: "copilot",
      kind: "label",
      amount: null,
      pricedCalls: 0,
      unpricedCalls: 4,
      partial: false,
    },
  ],
  model: [],
};

describe("cost breakdown", () => {
  it("labels the estimate, flags partial rows and shows unpriced rows as n/a", () => {
    render(
      createElement(CostBreakdown, {
        currency: "USD",
        dimensions: ["provider", "model"],
        rowsFor: (dimension) => rows[dimension as "provider" | "model"],
      }),
    );
    expect(
      screen.getByText("Estimate at public API list prices · not an invoice"),
    ).toBeInTheDocument();
    const codex = screen.getByRole("row", { name: /codex/ });
    expect(within(codex).getByText("$1.50 (partial)")).toBeInTheDocument();
    const copilot = screen.getByRole("row", { name: /copilot/ });
    expect(within(copilot).getByText("n/a")).toBeInTheDocument();
    expect(within(copilot).queryByText("$0.00")).toBeNull();

    fireEvent.change(screen.getByLabelText("Cost breakdown dimension"), {
      target: { value: "model" },
    });
    expect(screen.getByText("No model calls in this selection.")).toBeInTheDocument();
  });

  it("hides the dimension selector for a single dimension", () => {
    render(
      createElement(CostBreakdown, {
        currency: "USD",
        dimensions: ["provider"],
        rowsFor: () => rows.provider,
      }),
    );
    expect(screen.queryByLabelText("Cost breakdown dimension")).toBeNull();
    expect(screen.getByText("Estimated cost by provider")).toBeInTheDocument();
  });
});

describe("activity cost metric", () => {
  const days = Array.from({ length: 7 }, (_, index) => ({
    date: `2026-08-0${index + 1}`,
    observed: index >= 4,
    values: {},
  })) as DashboardChartCatalog["days"];
  days[4] = { ...days[4], values: { tokens: 10, cost: 0.25 } } as (typeof days)[number];
  days[5] = {
    ...days[5],
    values: { tokens: 5 },
    unpricedCalls: 2,
  } as (typeof days)[number];
  days[6] = {
    ...days[6],
    values: { tokens: 5, cost: 0.5 },
    unpricedCalls: 1,
  } as (typeof days)[number];
  const catalog: DashboardChartCatalog = {
    days,
    availableMetrics: ["cost"],
    currentStreak: 0,
    longestStreak: 0,
    dailyPeakTokens: 10,
    tokenComposition: [],
    tokenSeries: [],
    availableBreakdowns: [],
    rankings: { models: [], providers: [], projects: [], tools: [] },
  };

  it("marks an all-unpriced day as missing, never as a zero cost", () => {
    const { container } = render(
      createElement(ActivityCatalog, { catalog, currency: "USD" }),
    );
    const unpriced = container.querySelector<HTMLElement>(
      '.activity-cell[aria-label^="2026-08-06"]',
    );
    expect(unpriced).toHaveAttribute("data-level", "-1");
    expect(unpriced?.getAttribute("aria-label")).toBe(
      "2026-08-06: cost n/a (2 unpriced calls; not a zero cost)",
    );
    const priced = container.querySelector<HTMLElement>(
      '.activity-cell[aria-label^="2026-08-05"]',
    );
    expect(priced?.getAttribute("aria-label")).toBe(
      "2026-08-05: $0.25 estimated cost · level 2 of 4",
    );
    expect(priced).toHaveAttribute("data-level", "2");
    expect(
      container
        .querySelector<HTMLElement>('.activity-cell[aria-label^="2026-08-07"]')
        ?.getAttribute("aria-label"),
    ).toBe(
      "2026-08-07: $0.50 estimated cost (partial; 1 unpriced call excluded) · level 4 of 4",
    );
  });
});
