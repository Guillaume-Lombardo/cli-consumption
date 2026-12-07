import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import type { DashboardDatasetV1 } from "@cli-consumption/contracts";
import { describe, expect, it } from "vitest";
import { createDashboardCalculations } from "../src/index";

interface InsightsCase {
  name: string;
  dataset: DashboardDatasetV1;
  expected: unknown;
}

const fixture = JSON.parse(
  readFileSync(
    fileURLToPath(
      new URL(
        "../../../tests/fixtures/usage_insights_crosscheck.json",
        import.meta.url,
      ),
    ),
    "utf8",
  ),
) as { cases: InsightsCase[] };

const snake = (key: string) =>
  key
    .replace(/(\d+)/g, "_$1")
    .replace(/([A-Z])/g, "_$1")
    .toLowerCase();

/** Rename camelCase keys like the Python report contract (per100Turns → per_100_turns). */
function toSnake(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(toSnake);
  if (typeof value === "object" && value !== null) {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [snake(key), toSnake(item)]),
    );
  }
  return value;
}

/** Compare structures exactly, with floating ratios to 12 decimal places. */
function expectEquivalent(actual: unknown, expected: unknown, path = "$") {
  if (typeof expected === "number" && !Number.isInteger(expected)) {
    expect(typeof actual, path).toBe("number");
    expect(actual as number, path).toBeCloseTo(expected, 12);
    return;
  }
  if (Array.isArray(expected)) {
    expect(Array.isArray(actual), path).toBe(true);
    expect((actual as unknown[]).length, path).toBe(expected.length);
    expected.forEach((item, index) => {
      expectEquivalent((actual as unknown[])[index], item, `${path}[${index}]`);
    });
    return;
  }
  if (typeof expected === "object" && expected !== null) {
    expect(Object.keys(actual as object).sort(), path).toEqual(
      Object.keys(expected).sort(),
    );
    for (const [key, item] of Object.entries(expected)) {
      expectEquivalent(
        (actual as Record<string, unknown>)[key],
        item,
        `${path}.${key}`,
      );
    }
    return;
  }
  expect(actual, path).toBe(expected);
}

function allInsights(dataset: DashboardDatasetV1) {
  const calculations = createDashboardCalculations(dataset);
  return calculations.usageInsights(
    calculations.selectSlice({
      provider: "",
      machine: "",
      project: "",
      model: "",
      range: calculations.rangeFor("all"),
    }),
  );
}

describe("usage insights cross-check", () => {
  it("covers windows, filters, and share-safe datasets", () => {
    expect(fixture.cases.map((testCase) => testCase.name)).toEqual([
      "all",
      "window",
      "provider",
      "declared-without-events",
      "undeclared-with-event",
      "project",
      "share-safe",
    ]);
  });

  for (const testCase of fixture.cases) {
    it(`matches report insights for ${testCase.name}`, () => {
      expectEquivalent(toSnake(allInsights(testCase.dataset)), testCase.expected);
    });
  }

  it("uses the visible records when a legacy export has no signal metadata", () => {
    const window = fixture.cases.find((testCase) => testCase.name === "window");
    if (!window) throw new Error("Missing window fixture");
    const legacy = structuredClone(window.dataset);
    delete legacy.meta.insightSignals;
    delete legacy.meta.usageSignalCapabilities;

    const current = allInsights(window.dataset);
    const claudeOnly = { providers: ["claude"], unavailableProviders: ["codex"] };
    expect(allInsights(legacy)).toEqual({
      ...current,
      aborts: { ...claudeOnly, abortedTurns: 1, closedTurns: 5, rate: 1 / 5 },
      compaction: {
        ...current.compaction,
        ...claudeOnly,
        turns: 5,
        per100Turns: 40,
        trend: [{ week: "2026-08-03", events: 2, turns: 5, per100Turns: 40 }],
      },
      delegation: {
        ...current.delegation,
        ...claudeOnly,
        totalTokens: 183_000,
        share: 21_000 / 183_000,
      },
    });
  });
});
