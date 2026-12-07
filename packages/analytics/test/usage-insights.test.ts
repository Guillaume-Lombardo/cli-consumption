import {
  assertDashboardDatasetV1,
  type DashboardConversation,
  type DashboardDatasetV1,
  type DashboardModelCall,
  type TokenComposition,
} from "@cli-consumption/contracts";
import { describe, expect, it } from "vitest";
import {
  createDashboardCalculations,
  INSIGHT_TREND_WEEKS,
  MAX_INSIGHT_ROWS,
} from "../src/index";

function tokens(input: number, cached: number): TokenComposition {
  return {
    input_tokens: input,
    cached_input_tokens: cached,
    cache_write_input_tokens: 0,
    uncached_input_tokens: input - cached,
    output_tokens: 0,
    reasoning_output_tokens: 0,
    visible_output_tokens: 0,
    unattributed_tokens: 0,
    total_tokens: input,
  };
}

function conversation(
  key: number,
  provider: string,
  semantics: DashboardConversation["tokenSemantics"] = "additive",
): DashboardConversation {
  return {
    key,
    provider,
    tokenSemantics: semantics,
    machine: "machine-a",
    project: `project-${key}`,
    models: [],
    startedAt: "2026-08-02T01:00:00Z",
    endedAt: "2026-08-02T02:00:00Z",
    durationSeconds: null,
    ...tokens(0, 0),
    turns: 0,
    modelCalls: 0,
    toolCalls: 0,
    compactions: 0,
  };
}

function call(
  conversationKey: number,
  model: string,
  input: number,
  cached: number,
): DashboardModelCall {
  return {
    conversationKey,
    turnKey: null,
    timestamp: "2026-08-02T01:05:00Z",
    model,
    ...tokens(input, cached),
  };
}

function dataset(overrides: Partial<DashboardDatasetV1> = {}): DashboardDatasetV1 {
  return {
    contractVersion: 1,
    meta: { shareSafe: false },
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
    ...overrides,
  };
}

function insights(data: DashboardDatasetV1) {
  const calculations = createDashboardCalculations(data);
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

describe("usage insights", () => {
  it("reports every indicator as unavailable on an empty dataset", () => {
    const result = insights(dataset());
    expect(result.cache.rate).toBeNull();
    expect(result.compaction.per100Turns).toBeNull();
    expect(result.compaction.trend).toEqual([]);
    expect(result.pressure.share).toBeNull();
    expect(result.aborts.rate).toBeNull();
    expect(result.workItems.rate).toBeNull();
    expect(result.toolRepeats).toMatchObject({ available: true, share: null });
    expect(result.delegation.share).toBeNull();
  });

  it("never presents a provider without the signal as a measured zero", () => {
    const result = insights(
      dataset({
        conversations: [
          conversation(1, "with-cache"),
          conversation(2, "no-cache"),
          conversation(3, "no-tokens", "unavailable"),
        ],
        modelCalls: [
          call(1, "model-a", 1_000, 900),
          call(2, "model-b", 1_000, 0),
          call(3, "model-c", 1_000, 1_000),
        ],
      }),
    );
    expect(result.cache.providers).toEqual(["with-cache"]);
    expect(result.cache.unavailableProviders).toEqual(["no-cache", "no-tokens"]);
    expect(result.cache.rate).toBe(0.9);
    expect(result.cache.byModel.map((row) => row.label)).toEqual(["model-a"]);
    // No provider records compactions, aborts, failures, or subagents.
    for (const section of [
      result.compaction,
      result.pressure,
      result.aborts,
      result.workItems,
      result.toolRepeats,
      result.delegation,
    ]) {
      expect(section.providers).toEqual([]);
      expect(section.unavailableProviders).toEqual([
        "no-cache",
        "no-tokens",
        "with-cache",
      ]);
    }
    expect(result.delegation.share).toBeNull();
  });

  it("prefers whole-store evidence so a range without the signal is a measured zero", () => {
    const evidence = {
      cache: ["claude"],
      compaction: ["claude"],
      aborts: [],
      workItems: [],
      delegation: [],
      pressure: [],
      toolRuns: [],
    };
    const result = insights(
      dataset({
        meta: { shareSafe: false, insightSignals: evidence },
        conversations: [conversation(1, "claude")],
        modelCalls: [call(1, "model-a", 1_000, 0)],
      }),
    );
    expect(result.cache).toMatchObject({
      providers: ["claude"],
      unavailableProviders: [],
      rate: 0,
    });
    expect(result.compaction.providers).toEqual(["claude"]);
    expect(result.aborts.unavailableProviders).toEqual(["claude"]);
    expect(() =>
      assertDashboardDatasetV1(
        dataset({ meta: { shareSafe: false, insightSignals: evidence } }),
      ),
    ).not.toThrow();
    for (const insightSignals of [
      { ...evidence, extra: [] },
      { ...evidence, cache: undefined },
      { ...evidence, cache: [1] },
      { ...evidence, cache: "claude" },
      [],
    ]) {
      expect(() =>
        assertDashboardDatasetV1({
          ...dataset(),
          meta: { shareSafe: false, insightSignals },
        }),
      ).toThrow("invalid_dashboard_dataset");
    }
    // Without stored evidence, the dataset's own records decide.
    expect(
      insights(
        dataset({
          conversations: [conversation(1, "claude")],
          modelCalls: [call(1, "model-a", 1_000, 0)],
        }),
      ).cache.rate,
    ).toBeNull();
  });

  it("uses declarations even when observations disagree", () => {
    const usageSignalCapabilities = {
      cache: ["codex"],
      compaction: ["codex"],
      aborts: ["codex"],
      workItems: ["codex"],
      delegation: ["codex"],
    };
    const result = insights(
      dataset({
        meta: {
          shareSafe: false,
          usageSignalCapabilities,
          insightSignals: {
            cache: ["unsupported"],
            compaction: [],
            aborts: [],
            workItems: [],
            delegation: [],
            pressure: [],
            toolRuns: [],
          },
        },
        conversations: [conversation(1, "codex"), conversation(2, "unsupported")],
        modelCalls: [call(1, "model-a", 1_000, 0), call(2, "model-b", 1_000, 1_000)],
      }),
    );
    expect(result.cache).toMatchObject({
      providers: ["codex"],
      unavailableProviders: ["unsupported"],
      rate: 0,
    });
    expect(result.delegation.share).toBe(0);
    for (const invalid of [
      { ...usageSignalCapabilities, pressure: [] },
      { ...usageSignalCapabilities, delegation: undefined },
      { ...usageSignalCapabilities, cache: [{ provider: "codex" }] },
    ]) {
      expect(() =>
        assertDashboardDatasetV1({
          ...dataset(),
          meta: { shareSafe: false, usageSignalCapabilities: invalid },
        }),
      ).toThrow("invalid_dashboard_dataset");
    }
  });

  it("bounds cache breakdowns with an exact remainder row", () => {
    const conversations = [conversation(1, "codex"), conversation(2, "aider")];
    const calls = Array.from({ length: MAX_INSIGHT_ROWS + 3 }, (_, index) =>
      call(1, `model-${String(index).padStart(2, "0")}`, 1_000 + index, index),
    );
    calls.push(call(2, "model-00", 2_000, 0), call(2, "aider-only", 3_000, 0));
    const result = insights(dataset({ conversations, modelCalls: calls }));
    const rows = result.cache.byModel;
    expect(rows).toHaveLength(MAX_INSIGHT_ROWS);
    expect(rows.at(-1)).toMatchObject({
      kind: "remainder",
      label: "Other models",
      coverage: 4_006 / 6_006,
      partial: true,
    });
    const input = rows.reduce((sum, row) => sum + row.inputTokens, 0);
    expect(input).toBe(result.cache.inputTokens);
    expect(rows[0]?.label).toBe("model-12");
    expect(rows[0]?.coverage).toBe(1);
  });

  it("marks only the aggregated row as a remainder", () => {
    const conversations = [conversation(1, "codex")];
    const exact = Array.from({ length: MAX_INSIGHT_ROWS }, (_, index) =>
      call(1, `model-${String(index).padStart(2, "0")}`, 1_000 + index, 1),
    );
    const rows = insights(dataset({ conversations, modelCalls: exact })).cache.byModel;
    expect(rows).toHaveLength(MAX_INSIGHT_ROWS);
    expect(rows.every((row) => row.kind === "label")).toBe(true);
  });

  it("classifies low-cache sessions at the documented thresholds", () => {
    const result = insights(
      dataset({
        conversations: [
          conversation(1, "codex"),
          conversation(2, "codex"),
          conversation(3, "codex"),
        ],
        modelCalls: [
          call(1, "m", 100_000, 49_999),
          call(2, "m", 100_000, 50_000),
          call(3, "m", 99_999, 0),
        ],
      }),
    );
    expect(result.cache.eligibleSessions).toBe(2);
    expect(result.cache.lowCacheSessions).toBe(1);
  });

  it("counts identical consecutive tool runs once per maximal run", () => {
    const tool = (
      sequence: number,
      name: string | null,
      turnKey: number | null = 1,
    ) => ({
      conversationKey: 1,
      turnKey,
      sequence,
      timestamp: "2026-08-02T01:10:00Z",
      tool: name,
    });
    const result = insights(
      dataset({
        conversations: [conversation(1, "codex")],
        turns: [
          {
            key: 1,
            conversationKey: 1,
            startedAt: "2026-08-02T01:00:00Z",
            endedAt: "2026-08-02T01:30:00Z",
            status: "completed",
            durationMs: null,
            ttftMs: null,
            modelCalls: 0,
            toolCalls: 7,
            ...tokens(0, 0),
          },
        ],
        // Out of order on purpose; nulls never form a run; unattached calls are ignored.
        toolCalls: [
          tool(5, "read"),
          tool(1, "read"),
          tool(2, "read"),
          tool(3, "read"),
          tool(4, "read"),
          tool(6, null),
          tool(7, null),
          tool(8, null),
          tool(9, "edit", null),
          tool(10, "edit", null),
          tool(11, "edit", null),
        ],
      }),
    );
    expect(result.toolRepeats).toEqual({
      providers: ["codex"],
      unavailableProviders: [],
      available: true,
      toolTurns: 1,
      turnsWithRuns: 1,
      runs: 1,
      share: 1,
    });
  });

  it("hides tool runs in share-safe datasets, where names are categories", () => {
    const result = insights(dataset({ meta: { shareSafe: true } }));
    expect(result.toolRepeats).toEqual({
      providers: [],
      unavailableProviders: [],
      available: false,
      toolTurns: null,
      turnsWithRuns: null,
      runs: null,
      share: null,
    });
  });

  it("keeps only the most recent weeks in the compaction trend", () => {
    const weeks = INSIGHT_TREND_WEEKS + 2;
    const compactions = Array.from({ length: weeks }, (_, index) => ({
      conversationKey: 1,
      turnKey: null,
      timestamp: new Date(Date.UTC(2026, 0, 5 + 7 * index, 12)).toISOString(),
    }));
    const result = insights(
      dataset({
        conversations: [
          {
            ...conversation(1, "claude"),
            startedAt: "2026-01-05T00:00:00Z",
            endedAt: "2026-04-01T00:00:00Z",
          },
        ],
        compactions,
      }),
    );
    expect(result.compaction.trend).toHaveLength(INSIGHT_TREND_WEEKS);
    expect(result.compaction.trend[0]?.week).toBe("2026-01-19");
    expect(result.compaction.trend.every((week) => week.per100Turns === null)).toBe(
      true,
    );
    expect(result.compaction.per100Turns).toBeNull();
    expect(result.compaction.frequentSessions).toBe(1);
  });

  it("measures high context pressure with exact integer thresholds", () => {
    const sample = (conversationKey: number, input: number) => ({
      conversationKey,
      turnKey: null,
      timestamp: "2026-08-02T01:20:00Z",
      inputTokens: input,
      contextWindowTokens: 5,
    });
    const result = insights(
      dataset({
        conversations: [conversation(1, "codex"), conversation(2, "codex")],
        contextSamples: [sample(1, 4), sample(2, 3), sample(2, 1)],
      }),
    );
    expect(result.pressure).toEqual({
      providers: ["codex"],
      unavailableProviders: [],
      sampledSessions: 2,
      highPressureSessions: 1,
      share: 0.5,
    });
  });
});
