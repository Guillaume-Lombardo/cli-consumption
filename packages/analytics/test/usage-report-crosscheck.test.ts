import type { DashboardDatasetV1 } from "@cli-consumption/contracts";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { type CostDimension, createDashboardCalculations } from "../src/index";
import { simulateRouting } from "../src/routing";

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
  routing?: {
    source_model: string;
    target_model: string;
    share: number;
    calls: number;
    priced_calls: number;
    unpriced_calls: number;
    current_cost: number | null;
    simulated_cost: number | null;
    estimated_difference: number | null;
  }[];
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
    cacheCoverage: number | null;
    partialCache: boolean;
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

const routingCases = [
  "priced-all",
  "priced-window-provider",
  "priced-model-filter",
  "midnight-after",
];

describe("terminal usage report cross-check", () => {
  it.each(routingCases)("matches report insights routing for %s", (name) => {
    const { dataset, dashboardFilter, routing } = caseNamed(name);
    const calculations = createDashboardCalculations(dataset);
    const slice = calculations.selectSlice({
      ...dashboardFilter,
      range: calculations.rangeFor("all"),
    });
    const scenario = calculations.routingScenario(slice);
    expect(scenario).not.toBeNull();
    expect(routing?.length).toBeGreaterThan(0);
    for (const result of routing ?? []) {
      if (result.calls > 0) {
        expect(scenario?.sourceModels).toContain(result.source_model);
      }
      expect(scenario?.targetModels).toContain(result.target_model);
      expect(
        scenario?.estimate(
          result.source_model,
          result.target_model,
          Math.round(result.share * 100),
        ),
      ).toEqual({
        pricedCalls: result.priced_calls,
        unpricedCalls: result.unpriced_calls,
        currentCost: result.current_cost,
        simulatedCost: result.simulated_cost,
        estimatedDifference: result.estimated_difference,
      });
    }
  });

  it.each(["", "claude-sonnet-4-5"])(
    "adds the two days of a cross-midnight turn with model filter %j",
    (model) => {
      const { dataset, dashboardFilter } = caseNamed("midnight");
      const calculations = createDashboardCalculations(dataset);
      const select = (from: string, to: string) => {
        const range = calculations.rangeFor("custom", { from, to });
        return calculations.selectSlice({ ...dashboardFilter, model, range });
      };
      const firstDay = "2026-08-03";
      const secondDay = "2026-08-04";
      const before = select(firstDay, firstDay);
      const after = select(secondDay, secondDay);
      const whole = select(firstDay, secondDay);

      expect(before.turns).toHaveLength(1);
      expect(after.turns).toHaveLength(0);
      expect(before.calls).toHaveLength(2);
      expect(after.calls).toHaveLength(2);
      expect(whole.calls).toHaveLength(before.calls.length + after.calls.length);
      expect(calculations.metrics(before).tokens).toBe(130);
      expect(calculations.metrics(after).tokens).toBe(240);
      expect(calculations.metrics(whole).tokens).toBe(370);
      const cost = (slice: typeof whole) =>
        calculations.costSummary(slice.calls).amount;
      expect(cost(before)).toBeGreaterThan(0);
      expect(cost(after)).toBeGreaterThan(0);
      expect(cost(whole)).toBeCloseTo((cost(before) ?? 0) + (cost(after) ?? 0), 12);
      const chart = calculations.chartCatalog(
        whole,
        calculations.rangeFor("custom", { from: firstDay, to: secondDay }),
      );
      expect(chart.tokenSeries.map((point) => point.total)).toEqual([130, 240]);
      const [first, second] = chart.days.filter((day) => day.observed);
      expect(first?.values.cost).toBeCloseTo(cost(before) ?? 0, 12);
      expect(second?.values.cost).toBeCloseTo(cost(after) ?? 0, 12);
    },
  );

  it("counts routing calls at exact sub-millisecond export boundaries", () => {
    const example = caseNamed("priced-all");
    const data = example.dataset as DashboardDatasetV1;
    const call = data.modelCalls.find(
      (row) => row.model === "gpt-5" && row.estimatedCost != null,
    );
    if (!call) throw new Error("missing priced call");
    const calculations = createDashboardCalculations({
      ...data,
      meta: {
        ...data.meta,
        exportWindow: {
          since: "2026-08-03T10:00:00.000500+00:00",
          until: "2026-08-03T10:00:00.000900+00:00",
        },
      },
      modelCalls: ["000100", "000500", "000850", "000900", "001000"].map((offset) => ({
        ...call,
        turnKey: null,
        timestamp: `2026-08-03T10:00:00.${offset}+00:00`,
      })),
    });
    const slice = calculations.selectSlice({
      ...example.dashboardFilter,
      range: calculations.rangeFor("all"),
    });
    expect(slice.calls.map((row) => row.timestamp)).toEqual([
      "2026-08-03T10:00:00.000500+00:00",
      "2026-08-03T10:00:00.000850+00:00",
    ]);
    expect(
      calculations.routingScenario(slice)?.estimate("gpt-5", "gpt-5-mini", 50),
    ).toMatchObject({ pricedCalls: 2, unpricedCalls: 0, currentCost: 0.0135 });
  });

  it("ignores a malformed export timestamp before reading its fractional digits", () => {
    const data = caseNamed("priced-all").dataset as DashboardDatasetV1;
    const calculations = createDashboardCalculations({
      ...data,
      meta: {
        ...data.meta,
        exportWindow: { since: { toString: null }, until: { toString: null } },
      },
    });
    expect(calculations.rangeFor("all")?.allHistory).toBe(true);
  });

  it("rounds the sum of repeated fractional amounts at a half-even boundary", () => {
    const { dataset, dashboardFilter } = caseNamed("priced-all");
    const calculations = createDashboardCalculations(dataset);
    const slice = calculations.selectSlice({
      ...dashboardFilter,
      range: calculations.rangeFor("all"),
    });
    const sample = slice.calls.find(
      (call) => call.model === "gpt-5" && call.estimatedCost != null,
    );
    if (!sample) throw new Error("missing priced call");
    const scenario = calculations.routingScenario({
      ...slice,
      calls: Array(9_999).fill({
        ...sample,
        input_tokens: 1,
        uncached_input_tokens: 1,
        cached_input_tokens: 0,
        output_tokens: 0,
        visible_output_tokens: 0,
        reasoning_output_tokens: 0,
        total_tokens: 1,
        estimatedCost: 0.00000125,
      }),
    });
    expect(scenario?.estimate("gpt-5", "gpt-5-mini", 50)).toEqual({
      currentCost: 0.012499,
      simulatedCost: 0.007499,
      estimatedDifference: -0.005,
      pricedCalls: 9_999,
      unpricedCalls: 0,
    });

    const override = {
      longContext: null,
      rates: {
        input: "0.07142857142857142857142857143",
        output: "0",
        cache_read: null,
        cache_write: null,
        cache_write_1h: null,
        reasoning: null,
      },
    };
    const call = {
      ...sample,
      input_tokens: 7,
      uncached_input_tokens: 7,
      cached_input_tokens: 0,
      output_tokens: 0,
      visible_output_tokens: 0,
      reasoning_output_tokens: 0,
      total_tokens: 7,
      estimatedCost: 0.0000005,
    };
    // Decimal multiplication rounds to exactly half a micro-unit.
    expect(simulateRouting([call], call.model, override, override, 100)).toEqual({
      currentCost: 0,
      simulatedCost: 0,
      estimatedDifference: 0,
      pricedCalls: 1,
      unpricedCalls: 0,
    });

    override.rates.input = "0.055555555555555555555555555564";
    const nineTokens = {
      ...call,
      input_tokens: 9,
      uncached_input_tokens: 9,
      total_tokens: 9,
    };
    expect(
      simulateRouting([nineTokens], call.model, override, override, 100).currentCost,
    ).toBe(0.000001);
    const unsafeCacheWrites = {
      ...call,
      cache_write_input_tokens: Number.MAX_SAFE_INTEGER + 2,
      routingCacheWrite1h: Number.MAX_SAFE_INTEGER,
    };
    const cachePrice = {
      ...override,
      rates: { ...override.rates, cache_write: "1", cache_write_1h: "0" },
    };
    expect(
      simulateRouting([unsafeCacheWrites], call.model, cachePrice, cachePrice, 100),
    ).toMatchObject({ currentCost: null, pricedCalls: 0, unpricedCalls: 1 });
  });

  it("rejects routing inputs in a share-safe dataset", () => {
    const dataset = caseNamed("priced-all").dataset as {
      meta: Record<string, unknown>;
    };
    expect(() =>
      createDashboardCalculations({
        ...dataset,
        meta: { ...dataset.meta, shareSafe: true },
      }),
    ).toThrow("invalid_dashboard_dataset");
  });

  it("uses bounded arithmetic for long override rates and enforces the exact rate limit", () => {
    const example = caseNamed("priced-all");
    const dataset = example.dataset as {
      meta: Record<string, unknown>;
    };
    const calculation = createDashboardCalculations(dataset);
    const slice = calculation.selectSlice({ ...example.dashboardFilter, range: null });
    const call = slice.calls.find(
      (row) => row.model === "gpt-5" && row.estimatedCost != null,
    );
    if (!call) throw new Error("missing priced call");

    const price = {
      longContext: null,
      rates: {
        input: `1.${"2".repeat(200_000)}`,
        output: "10",
        cache_read: "0.125",
        cache_write: null,
        cache_write_1h: null,
        reasoning: null,
      },
    };
    expect(
      simulateRouting(Array(100).fill(call), call.model, price, price, 100),
    ).toEqual({
      currentCost: 0.672222,
      simulatedCost: 0.672222,
      estimatedDifference: 0,
      pricedCalls: 100,
      unpricedCalls: 0,
    });

    price.rates.input = `0.5${"0".repeat(27)}5${"0".repeat(200_000)}1`;
    const singleToken = {
      ...call,
      uncached_input_tokens: 1,
      input_tokens: 1,
      output_tokens: 0,
      cached_input_tokens: 0,
      visible_output_tokens: 0,
      reasoning_output_tokens: 0,
      total_tokens: 1,
    };
    expect(
      simulateRouting([singleToken], call.model, price, price, 100).currentCost,
    ).toBe(0.000001);

    price.rates.input = "100000.000000000001";
    expect(() =>
      createDashboardCalculations({
        ...dataset,
        meta: { ...dataset.meta, routingPrices: { [call.model]: price } },
      }),
    ).toThrow("invalid_dashboard_dataset");
  });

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
      "cache-partial",
      "cache-unmeasured",
      "cache-zero",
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
      "midnight",
      "midnight-after",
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
      if (expected.cacheRatePercent === null) expect(metrics.cacheRate).toBeNull();
      else expect(metrics.cacheRate).toBeCloseTo(expected.cacheRatePercent, 4);
      expect(metrics.cacheCoverage).toBe(expected.cacheCoverage);
      expect(metrics.partialCache).toBe(expected.partialCache);
    },
  );

  it.each([
    ["cache-unmeasured", null, 0, false],
    ["cache-partial", 0.125, 0.5, true],
    ["cache-zero", 0, 1, false],
  ] as const)(
    "exposes cache measurement and coverage in %s",
    (name, rate, coverage, partial) => {
      const { dataset, dashboardFilter } = caseNamed(name);
      const calculations = createDashboardCalculations(dataset);
      const slice = calculations.selectSlice({
        ...dashboardFilter,
        range: calculations.rangeFor("all"),
      });
      const cache = calculations.usageInsights(slice).cache;
      expect(cache).toMatchObject({
        rate,
        coverage,
        partial,
      });
      for (const rows of [cache.byModel, cache.byProject]) {
        expect(rows).toHaveLength(rate === null ? 0 : 1);
        if (rate !== null) expect(rows[0]).toMatchObject({ rate, coverage, partial });
      }
    },
  );
});
