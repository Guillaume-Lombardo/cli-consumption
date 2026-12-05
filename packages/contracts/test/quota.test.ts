import { describe, expect, it } from "vitest";
import quotaSnapshot from "../../../tests/fixtures/dashboard_quota_snapshot.json";
import { assertDashboardDatasetV1 } from "../src/index";

function dataset(snapshot?: unknown, shareSafe = false) {
  return {
    contractVersion: 1,
    meta: { shareSafe, quotaSnapshot: snapshot },
    conversations: [],
    turns: [],
    modelCalls: [],
    toolCalls: [],
    workItems: [],
    contextSamples: [],
    turnSettings: [],
    compactions: [],
    subagents: [],
    ingestionRuns: [],
  };
}

describe("optional dashboard quota snapshot", () => {
  it("accepts a legacy dataset or a detailed snapshot", () => {
    expect(() => assertDashboardDatasetV1(dataset())).not.toThrow();
    expect(() => assertDashboardDatasetV1(dataset(quotaSnapshot))).not.toThrow();
  });

  it("rejects quota metadata in a share-safe dataset", () => {
    expect(() => assertDashboardDatasetV1(dataset(quotaSnapshot, true))).toThrow(
      "invalid_dashboard_dataset",
    );
  });

  it("accepts a content-free quota scan limit state", () => {
    const limited = { ...quotaSnapshot, rows: [], scanLimited: true };
    expect(() => assertDashboardDatasetV1(dataset(limited))).not.toThrow();
    expect(() => assertDashboardDatasetV1(dataset(limited, true))).toThrow();
    expect(() =>
      assertDashboardDatasetV1(dataset({ ...quotaSnapshot, scanLimited: true })),
    ).toThrow();
  });

  it.each([
    { endsAt: quotaSnapshot.asOf },
    { startedAt: "2026-08-24T14:00:00.000000+00:00" },
    { startedAt: "2026-02-31T12:00:00.000000+00:00" },
    { usedPercent: 105 },
    { tokensPerMinute: Number.POSITIVE_INFINITY },
    { projectedExhaustionAt: "2026-08-24T17:00:00.000000+00:00" },
    { account: "PRIVATE_CANARY" },
    { window: "5h" },
    { window: "7d" },
    { kind: "heuristic" },
  ])("rejects malformed or extra row data", (patch) => {
    const snapshot = {
      ...quotaSnapshot,
      rows: [{ ...quotaSnapshot.rows[0], ...patch }],
    };
    expect(() => assertDashboardDatasetV1(dataset(snapshot))).toThrow(
      "invalid_dashboard_dataset",
    );
  });
});
