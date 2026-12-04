import { describe, expect, it } from "vitest";
import { formatExactCount, formatTokenCount } from "../src/index";

describe("formatTokenCount", () => {
  it("keeps three significant digits and a unit", () => {
    expect(formatTokenCount(0)).toBe("0");
    expect(formatTokenCount(950)).toBe("950");
    expect(formatTokenCount(999)).toBe("999");
    expect(formatTokenCount(1_000)).toBe("1.00k");
    expect(formatTokenCount(1_234)).toBe("1.23k");
    expect(formatTokenCount(47_000)).toBe("47.0k");
    expect(formatTokenCount(124_300)).toBe("124k");
    expect(formatTokenCount(4_560_000)).toBe("4.56M");
    expect(formatTokenCount(45_600_000)).toBe("45.6M");
    expect(formatTokenCount(3_412_000_000)).toBe("3.41B");
    expect(formatTokenCount(7_250_000_000_000)).toBe("7.25T");
  });

  it("moves to the next unit when rounding reaches a thousand", () => {
    expect(formatTokenCount(999.4)).toBe("999");
    expect(formatTokenCount(999.6)).toBe("1.00k");
    expect(formatTokenCount(9_994)).toBe("9.99k");
    expect(formatTokenCount(9_995)).toBe("10.0k");
    expect(formatTokenCount(99_949)).toBe("99.9k");
    expect(formatTokenCount(99_950)).toBe("100k");
    expect(formatTokenCount(999_499)).toBe("999k");
    expect(formatTokenCount(999_500)).toBe("1.00M");
    expect(formatTokenCount(999_950)).toBe("1.00M");
    expect(formatTokenCount(999_499_999)).toBe("999M");
    expect(formatTokenCount(999_500_000)).toBe("1.00B");
  });

  it("rounds a median once, from its own value", () => {
    // The median of 999,499 and 999,500 tokens.
    expect(formatTokenCount(999_499.5)).toBe("999k");
    expect(formatExactCount(999_499.5)).toBe("999,499.5");
  });

  it("reads past 999T in powers of ten", () => {
    expect(formatTokenCount(999_499_999_999_999)).toBe("999T");
    expect(formatTokenCount(999_500_000_000_000)).toBe("1.00e15");
    expect(formatTokenCount(Number.MAX_VALUE)).toBe("1.80e308");
  });

  it("keeps a sign and reads missing values as unavailable", () => {
    expect(formatTokenCount(-4_560_000)).toBe("-4.56M");
    expect(formatTokenCount(null)).toBe("—");
    expect(formatTokenCount(undefined)).toBe("—");
    expect(formatTokenCount(Number.NaN)).toBe("—");
    expect(formatTokenCount(Number.POSITIVE_INFINITY)).toBe("—");
  });

  it("gives the exact count behind it", () => {
    expect(formatExactCount(4_560_000)).toBe("4,560,000");
    expect(formatExactCount(null)).toBe("—");
  });
});
