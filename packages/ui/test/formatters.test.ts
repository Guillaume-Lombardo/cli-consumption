import { describe, expect, it } from "vitest";
import {
  COST_UNAVAILABLE,
  costBasis,
  costHelp,
  formatConversationCost,
  formatCost,
  formatCostSummary,
  formatDuration,
  formatPercent,
} from "../src/index";

describe("shared presentation formatters", () => {
  it("renders missing and bounded numeric values deterministically", () => {
    expect(formatDuration(null)).toBe("—");
    expect(formatDuration(1_500)).toBe("1.5 s");
    expect(formatPercent(12.345)).toBe("12.3%");
    expect(formatPercent(null)).toBe("n/a");
  });

  it("never renders an unavailable estimate as zero", () => {
    for (const amount of [null, undefined, Number.NaN, Number.POSITIVE_INFINITY, -1]) {
      expect(formatCost(amount, "USD")).toBe(COST_UNAVAILABLE);
    }
    expect(formatCost(1.5, null)).toBe(COST_UNAVAILABLE);
    expect(formatCost(0, "USD")).toBe("$0.00");
    expect(formatCost(0.004, "USD")).toBe("<$0.01");
    expect(formatCost(1234.567, "USD")).toBe("$1,234.57");
    expect(formatCost(0.025, "USD", "halfEven")).toBe("$0.02");
    expect(formatCost(2, "ZZZ")).toContain("2.00");
  });

  it("flags a partial sum and keeps an unpriced sum unavailable", () => {
    expect(formatCostSummary({ amount: 1.25, partial: true }, "USD")).toBe(
      "$1.25 (partial)",
    );
    expect(formatCostSummary({ amount: 1.25, partial: false }, "USD")).toBe("$1.25");
    expect(formatCostSummary({ amount: null, partial: false }, "USD")).toBe("n/a");
    expect(formatConversationCost({}, "USD")).toBe("n/a");
    expect(
      formatConversationCost(
        { estimatedCost: 0.5, pricedCalls: 1, unpricedCalls: 2 },
        "USD",
      ),
    ).toBe("$0.50 (partial)");
  });

  it("describes the price basis and excluded calls without any label", () => {
    expect(costBasis(null)).toContain("no pricing");
    expect(
      costBasis({ currency: "USD", version: "2026.12.04", overrideVersion: null }),
    ).toBe(
      "Estimate at public API list prices (USD, pricing 2026.12.04): an estimate, not an invoice.",
    );
    expect(
      costBasis({ currency: "USD", version: "2026.12.04", overrideVersion: "local-1" }),
    ).toContain("local override local-1");
    expect(costHelp({ unpricedCalls: 0 })).not.toContain("unpriced");
    expect(costHelp({ unpricedCalls: 1 })).toContain("1 unpriced call excluded");
    expect(costHelp({ unpricedCalls: 3 })).toContain("not counted as zero");
  });
});
