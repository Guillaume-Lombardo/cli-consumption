const SOURCES = [
  "sqlite-v1",
  "sqlite-v2-inline",
  "sqlite-v2-part",
  "sqlite-v2-both",
  "sqlite-step-status",
  "unknown",
  "unsupported",
] as const;

interface OutcomeCounts {
  completed: number;
  failed: number;
  unknown: number;
}

interface OutcomeCoverage extends OutcomeCounts {
  source: (typeof SOURCES)[number];
}

export interface ToolOutcomes {
  known: number;
  failed: number;
  unknown: number;
  rate: number | null;
  coverage: OutcomeCoverage[];
}

function object(value: unknown): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new TypeError("invalid_tool_outcomes");
  }
  return value as Record<string, unknown>;
}

function count(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) {
    throw new TypeError("invalid_tool_outcomes");
  }
  return value;
}

/** Project the collector response onto the only fields the dashboard uses. */
export function projectToolOutcomes(payload: unknown): ToolOutcomes {
  const { known, failed, unknown, rate, coverage } = object(
    object(payload).tool_outcomes,
  );
  const denominator = count(known);
  const failures = count(failed);
  if (
    (rate !== null &&
      (typeof rate !== "number" || !Number.isFinite(rate) || rate < 0 || rate > 1)) ||
    failures > denominator ||
    (denominator === 0) !== (rate === null) ||
    !Array.isArray(coverage) ||
    coverage.length > SOURCES.length
  ) {
    throw new TypeError("invalid_tool_outcomes");
  }
  const rows = new Map<OutcomeCoverage["source"], OutcomeCoverage>();
  for (const value of coverage) {
    const row = object(value);
    const source = SOURCES.find((source) => source === row.source);
    if (!source || rows.has(source)) throw new TypeError("invalid_tool_outcomes");
    rows.set(source, {
      source,
      completed: count(row.completed),
      failed: count(row.failed),
      unknown: count(row.unknown),
    });
  }
  return {
    known: denominator,
    failed: failures,
    unknown: count(unknown),
    rate,
    coverage: [...rows.values()],
  };
}
