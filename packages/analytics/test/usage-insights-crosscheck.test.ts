import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { createDashboardCalculations } from "../src/index";

interface InsightsCase {
  name: string;
  dataset: unknown;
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

describe("usage insights cross-check", () => {
  it("covers windows, filters, share-safe, and legacy datasets", () => {
    expect(fixture.cases.map((testCase) => testCase.name)).toEqual([
      "all",
      "window",
      "provider",
      "declared-without-events",
      "undeclared-with-event",
      "project",
      "share-safe",
      "window-without-stored-evidence",
    ]);
  });

  for (const testCase of fixture.cases) {
    it(`matches report insights for ${testCase.name}`, () => {
      const calculations = createDashboardCalculations(testCase.dataset);
      const slice = calculations.selectSlice({
        provider: "",
        machine: "",
        project: "",
        model: "",
        range: calculations.rangeFor("all"),
      });
      expectEquivalent(toSnake(calculations.usageInsights(slice)), testCase.expected);
    });
  }
});
