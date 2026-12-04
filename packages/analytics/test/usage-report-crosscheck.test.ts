import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { type CostDimension, createDashboardCalculations } from "../src/index";

interface ExpectedCost {
  amount: number | null;
  pricedCalls: number;
  unpricedCalls: number;
}

interface CrosscheckCase {
  name: string;
  dashboardFilter: {
    provider: string;
    machine: string;
    project: string;
    model: string;
  };
  dataset: unknown;
  expected: {
    conversations: number;
    turns: number;
    calls: number;
    inputTokens: number;
    cacheReadTokens: number;
    cacheWriteTokens: number;
    outputTokens: number;
    reasoningTokens: number;
    totalTokens: number;
    cacheRatePercent: number | null;
    cost: ExpectedCost;
    costBreakdown: Record<CostDimension, Record<string, ExpectedCost>>;
    pricingVersion: string;
  };
}

/** Compare a dashboard estimate with the exact decimal sum of the Python report. */
function expectCost(
  actual: ExpectedCost & { partial: boolean },
  expected: ExpectedCost,
) {
  expect(actual.pricedCalls).toBe(expected.pricedCalls);
  expect(actual.unpricedCalls).toBe(expected.unpricedCalls);
  expect(actual.partial).toBe(expected.pricedCalls > 0 && expected.unpricedCalls > 0);
  if (expected.amount === null) expect(actual.amount).toBeNull();
  else expect(actual.amount).toBeCloseTo(expected.amount, 12);
}

const fixture = JSON.parse(
  readFileSync(
    fileURLToPath(
      new URL("../../../tests/fixtures/usage_report_crosscheck.json", import.meta.url),
    ),
    "utf8",
  ),
) as { cases: CrosscheckCase[] };

function caseNamed(name: string): CrosscheckCase {
  const found = fixture.cases.find((testCase) => testCase.name === name);
  if (!found) throw new Error(`missing cross-check case ${name}`);
  return found;
}

describe("terminal usage report cross-check", () => {
  it("keeps dateless calls out of an explicit date range", () => {
    const example = caseNamed("all-dateless");
    const calculations = createDashboardCalculations(example.dataset);
    for (const dates of [{ from: "2026-08-03" }, { to: "2026-08-04" }]) {
      const range = calculations.rangeFor("custom", dates);
      const slice = calculations.selectSlice({ ...example.dashboardFilter, range });

      expect(range).not.toBeNull();
      expect(slice.calls).toHaveLength(0);
      expect(calculations.metrics(slice).tokens).toBe(0);
    }
  });

  it("counts dateless calls without adding turns to model latency metrics", () => {
    const example = caseNamed("total-parity");
    const calculations = createDashboardCalculations(example.dataset);
    const slice = calculations.selectSlice({
      ...example.dashboardFilter,
      model: "claude-a",
      range: calculations.rangeFor("all"),
    });

    expect(slice.calls).toHaveLength(example.expected.calls);
    expect(calculations.metrics(slice)).toMatchObject({
      durationP50: 1000,
      tokens: example.expected.totalTokens,
      turns: 2,
    });
  });

  it("covers every token semantic and filter shape", () => {
    expect(fixture.cases.map((testCase) => testCase.name)).toEqual([
      "all-activity",
      "total-parity",
      "utc-window",
      "intraday-window-provider",
      "until-only-window",
      "model-filter",
      "project-machine-filter",
      "share-safe",
      "share-safe-intraday-window-provider",
      "dateless-untimed",
      "dateless-untimed-provider",
      "dateless-untimed-share-safe",
      "all-dateless",
      "all-dateless-model-filter",
      "intraday-detailed",
      "intraday-share-safe",
      "millisecond-since-inclusive",
      "millisecond-since-exclusive",
      "millisecond-until-inclusive",
      "millisecond-until-exclusive",
      "millisecond-until-near-second",
      "priced-all",
      "priced-share-safe",
      "priced-window-provider",
      "priced-model-filter",
    ]);
  });

  it("prices calls only where the report does and never as zero", () => {
    const priced = caseNamed("priced-all");
    expect(priced.expected.cost.pricedCalls).toBeGreaterThan(0);
    expect(priced.expected.cost.unpricedCalls).toBeGreaterThan(0);
    const unpriced = caseNamed("all-activity");
    const calculations = createDashboardCalculations(unpriced.dataset);
    const slice = calculations.selectSlice({
      ...unpriced.dashboardFilter,
      range: calculations.rangeFor("all"),
    });
    expect(calculations.costSummary(slice.calls)).toEqual({
      amount: null,
      pricedCalls: 0,
      unpricedCalls: slice.calls.length,
      partial: false,
    });
  });

  it("prices every timed call per calendar day, non-additive ones as unpriced", () => {
    const example = caseNamed("priced-all");
    const calculations = createDashboardCalculations(example.dataset);
    const range = calculations.rangeFor("all");
    const slice = calculations.selectSlice({ ...example.dashboardFilter, range });
    const catalog = calculations.chartCatalog(slice, range);
    const timed = slice.calls.filter((call) => call.timestamp !== null);
    const timedCost = calculations.costSummary(timed);
    const days = catalog.days.filter((day) => day.observed);

    expect(catalog.availableMetrics).toContain("cost");
    expect(days.reduce((sum, day) => sum + (day.unpricedCalls ?? 0), 0)).toBe(
      timedCost.unpricedCalls,
    );
    expect(days.reduce((sum, day) => sum + (day.values.cost ?? 0), 0)).toBeCloseTo(
      timedCost.amount ?? 0,
      12,
    );
    // Some day mixes priced and unpriced calls, so it is flagged as partial.
    expect(
      days.some((day) => day.values.cost !== undefined && (day.unpricedCalls ?? 0) > 0),
    ).toBe(true);

    const unpriced = caseNamed("all-activity");
    const unpricedCalculations = createDashboardCalculations(unpriced.dataset);
    const unpricedRange = unpricedCalculations.rangeFor("all");
    const unpricedCatalog = unpricedCalculations.chartCatalog(
      unpricedCalculations.selectSlice({
        ...unpriced.dashboardFilter,
        range: unpricedRange,
      }),
      unpricedRange,
    );
    expect(unpricedCatalog.availableMetrics).toContain("cost");
    expect(
      unpricedCatalog.days.some(
        (day) =>
          day.observed && (day.unpricedCalls ?? 0) > 0 && day.values.cost === undefined,
      ),
    ).toBe(true);
  });

  it.each(fixture.cases.map((testCase) => [testCase.name, testCase] as const))(
    "matches report estimated costs for %s",
    (_, testCase) => {
      const calculations = createDashboardCalculations(testCase.dataset);
      const range = calculations.rangeFor("all");
      const slice = calculations.selectSlice({ ...testCase.dashboardFilter, range });
      expect(calculations.pricing?.version).toBe(testCase.expected.pricingVersion);
      expectCost(calculations.costSummary(slice.calls), testCase.expected.cost);
      for (const dimension of ["provider", "project", "model"] as const) {
        const rows = calculations.costBreakdown(slice, dimension, Infinity);
        const expected = testCase.expected.costBreakdown[dimension];
        expect(rows.map((row) => row.label).sort()).toEqual(
          Object.keys(expected).sort(),
        );
        for (const row of rows) {
          const expectedRow = expected[row.label];
          expect(expectedRow).toBeDefined();
          if (expectedRow) expectCost(row, expectedRow);
        }
      }
    },
  );

  it.each(fixture.cases.map((testCase) => [testCase.name, testCase] as const))(
    "matches dashboard aggregates for %s",
    (_, testCase) => {
      const calculations = createDashboardCalculations(testCase.dataset);
      const range = calculations.rangeFor("all");
      const slice = calculations.selectSlice({ ...testCase.dashboardFilter, range });
      const metrics = calculations.metrics(slice);
      const tokenCalls = calculations.semanticTokenCalls(slice);
      const { expected } = testCase;

      expect(slice.conversations).toHaveLength(expected.conversations);
      expect(metrics.turns).toBe(expected.turns);
      expect(slice.calls).toHaveLength(expected.calls);
      expect(metrics.tokens).toBe(expected.totalTokens);
      expect(calculations.total(tokenCalls, "input_tokens")).toBe(expected.inputTokens);
      expect(calculations.total(tokenCalls, "cached_input_tokens")).toBe(
        expected.cacheReadTokens,
      );
      expect(calculations.total(tokenCalls, "cache_write_input_tokens")).toBe(
        expected.cacheWriteTokens,
      );
      expect(calculations.total(tokenCalls, "output_tokens")).toBe(
        expected.outputTokens,
      );
      expect(calculations.total(tokenCalls, "reasoning_output_tokens")).toBe(
        expected.reasoningTokens,
      );
      // The dashboard shows 0% for an empty denominator; the report shows n/a.
      expect(metrics.cacheRate).toBeCloseTo(expected.cacheRatePercent ?? 0, 4);
    },
  );
});
