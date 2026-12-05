import { readFileSync } from "node:fs";
import { createServer } from "node:http";

// `MOCK_COLLECTOR_DATASET=demo` serves the synthetic public demo (docs/demo) for
// screenshots; the default single-conversation fixture backs the e2e assertions.
const demoMode = process.env.MOCK_COLLECTOR_DATASET === "demo";
const quotaDemo = demoMode
  ? JSON.parse(
      readFileSync(
        new URL(
          "../../../tests/fixtures/dashboard_quota_snapshot.json",
          import.meta.url,
        ),
        "utf8",
      ),
    )
  : undefined;
const port = Number(process.env.MOCK_COLLECTOR_PORT ?? 4311);

// Screenshots show the product's default layout; e2e assertions use a custom one.
const defaultLayout = JSON.parse(
  readFileSync(
    new URL(
      "../../../tests/fixtures/dashboard_layout_v1_contract.json",
      import.meta.url,
    ),
    "utf8",
  ),
).default;
const layout = demoMode
  ? defaultLayout
  : JSON.parse(
      readFileSync(
        new URL(
          "../../../tests/fixtures/dashboard_layout_v1_custom.json",
          import.meta.url,
        ),
        "utf8",
      ),
    );
let savedLayout = structuredClone(layout);
let layoutRevision = 0;
let failNextLayoutMutation = false;
// Screenshot runs scale the synthetic token counters to stress wide figures.
let tokenScale = 1;
// Grain checks answer for the requested window instead of the fixed 30 days.
let echoWindow = false;
let budgetStatuses = demoMode
  ? { calendar: "warning", quota: "unavailable" }
  : { calendar: "disabled", quota: "disabled" };

function layoutEtag() {
  const value = Buffer.alloc(16);
  value.writeBigUInt64BE(BigInt(layoutRevision));
  return `"${value.toString("base64url")}"`;
}

const TOKENS = {
  input_tokens: 100,
  cached_input_tokens: 25,
  cache_write_input_tokens: 0,
  uncached_input_tokens: 75,
  output_tokens: 40,
  reasoning_output_tokens: 10,
  visible_output_tokens: 30,
  unattributed_tokens: 0,
  total_tokens: 140,
};
const conversation = {
  key: 1,
  provider: "codex",
  tokenSemantics: "additive",
  machine: "machine-a",
  project: "project-a",
  startedAt: "2026-08-31T01:00:00Z",
  endedAt: "2026-08-31T02:00:00Z",
  durationSeconds: 3600,
  models: ["model-a"],
  turns: 1,
  modelCalls: 1,
  toolCalls: 1,
  compactions: 0,
  estimatedCost: 0.0123,
  pricedCalls: 1,
  unpricedCalls: 0,
  ...TOKENS,
};
const turn = {
  key: 10,
  conversationKey: 1,
  startedAt: "2026-08-31T01:00:00Z",
  endedAt: "2026-08-31T02:00:00Z",
  status: "completed",
  durationMs: 3600000,
  ttftMs: 200,
  modelCalls: 1,
  toolCalls: 1,
  ...TOKENS,
};
const call = {
  conversationKey: 1,
  turnKey: 10,
  timestamp: "2026-08-31T01:05:00Z",
  model: "model-a",
  estimatedCost: 0.0123,
  ...TOKENS,
};
const tool = {
  conversationKey: 1,
  turnKey: 10,
  sequence: 1,
  timestamp: "2026-08-31T01:10:00Z",
  tool: "Files and workspace",
};
const dataset = {
  contractVersion: 1,
  meta: {
    shareSafe: false,
    pricing: {
      currency: "USD",
      version: "2026.12.04",
      effectiveDate: "2026-12-04",
      overrideVersion: null,
    },
    exportWindow: { since: "2026-08-03T00:00:00Z", until: "2026-09-02T00:00:00Z" },
  },
  conversations: [conversation],
  turns: [turn],
  modelCalls: [call],
  toolCalls: [tool],
  workItems: [
    { kind: "command", durationMs: 120_000_000 },
    { kind: "reasoning", durationMs: 3_000_000 },
    { kind: "file-change", durationMs: 1 },
  ].map((item) => ({
    ...item,
    conversationKey: 1,
    turnKey: 10,
    tool: null,
    startedAtMs: Date.parse(turn.startedAt),
    status: "completed",
  })),
  contextSamples: [
    {
      conversationKey: 1,
      turnKey: 10,
      timestamp: "2026-08-31T01:05:00Z",
      inputTokens: 100,
      contextWindowTokens: 200,
    },
  ],
  turnSettings: [
    {
      conversationKey: 1,
      turnKey: 10,
      model: "model-a",
      effort: "medium",
      mode: "default",
      tier: null,
      contextWindowTokens: 200,
    },
  ],
  compactions: [],
  subagents: [],
  ingestionRuns: [],
  window: { since: "2026-08-03T00:00:00Z", until: "2026-09-02T00:00:00Z" },
  profile: "detailed",
  filters: {
    providers: ["codex"],
    machines: ["machine-a"],
    projects: ["project-a"],
    models: ["model-a"],
  },
};

function demoDataset() {
  const html = readFileSync(
    new URL("../../../docs/demo/dashboard.html", import.meta.url),
    "utf8",
  );
  const start = "globalThis.__CLI_CONSUMPTION_DATASET__=";
  const end = ";globalThis.__CLI_CONSUMPTION_LAYOUT__=";
  const from = html.indexOf(start);
  const to = html.indexOf(end, from);
  if (from < 0 || to < 0) throw new Error("demo_dataset_missing");
  const embedded = JSON.parse(html.slice(from + start.length, to));
  const labels = (values) => [...new Set(values.filter(Boolean))].sort();
  return {
    ...embedded,
    window: embedded.meta.exportWindow ?? { since: null, until: null },
    profile: embedded.meta.shareSafe ? "share-safe" : "detailed",
    filters: {
      providers: labels(embedded.conversations.map((item) => item.provider)),
      machines: labels(embedded.conversations.map((item) => item.machine)),
      projects: labels(embedded.conversations.map((item) => item.project)),
      models: labels(embedded.conversations.flatMap((item) => item.models)),
    },
  };
}

const served = demoMode ? demoDataset() : dataset;

/** The demo selection for one query: whole conversations started inside the window. */
/** Multiply every token counter (and its estimated cost) of synthetic rows. */
function scaleTokens(rows) {
  if (tokenScale === 1) return rows;
  return rows.map((row) =>
    Object.fromEntries(
      Object.entries(row).map(([key, value]) => [
        key,
        typeof value === "number" && (/_tokens$/.test(key) || key === "estimatedCost")
          ? value * tokenScale
          : value,
      ]),
    ),
  );
}

function demoSelection(query) {
  const since = query?.window?.since ? Date.parse(query.window.since) : -Infinity;
  const until = query?.window?.until ? Date.parse(query.window.until) : Infinity;
  const wanted = (values, value) => !values?.length || values.includes(value);
  const kept = new Set(
    served.conversations
      .filter((item) => {
        const started = Date.parse(item.startedAt);
        return (
          started >= since &&
          started < until &&
          wanted(query?.filters?.providers, item.provider) &&
          wanted(query?.filters?.machines, item.machine) &&
          wanted(query?.filters?.projects, item.project) &&
          (!query?.filters?.models?.length ||
            item.models.some((model) => query.filters.models.includes(model)))
        );
      })
      .map((item) => item.key),
  );
  const related = (rows) => rows.filter((row) => kept.has(row.conversationKey));
  const quotaAt = Date.parse(quotaDemo?.asOf);
  const window = query?.window ?? served.window;
  const quotaRows = quotaDemo?.rows.filter(
    (row) =>
      wanted(query?.filters?.providers, row.provider) &&
      wanted(query?.filters?.machines, row.machine),
  );
  const quotaSnapshot =
    query?.profile !== "share-safe" &&
    !query?.filters?.models?.length &&
    !query?.filters?.projects?.length &&
    (!window.since || quotaAt >= Date.parse(window.since)) &&
    (!window.until || quotaAt < Date.parse(window.until)) &&
    quotaRows?.length
      ? { ...quotaDemo, rows: quotaRows }
      : undefined;
  return {
    ...served,
    meta: { ...served.meta, quotaSnapshot },
    window,
    conversations: scaleTokens(
      served.conversations.filter((item) => kept.has(item.key)),
    ),
    turns: scaleTokens(related(served.turns)),
    modelCalls: scaleTokens(related(served.modelCalls)),
    toolCalls: related(served.toolCalls),
    workItems: related(served.workItems),
    contextSamples: related(served.contextSamples),
    turnSettings: related(served.turnSettings),
    compactions: related(served.compactions),
  };
}
const conversationRef = (key) => key.toString(16).padStart(32, "a");

function conversationRows(key) {
  const related = (rows) =>
    rows
      .filter((row) => row.conversationKey === key)
      .map((row) => ({ ...row, conversationKey: 0 }));
  return {
    turns: related(served.turns),
    modelCalls: related(served.modelCalls),
    toolCalls: related(served.toolCalls),
    workItems: related(served.workItems),
    contextSamples: related(served.contextSamples),
    turnSettings: related(served.turnSettings),
    compactions: related(served.compactions),
  };
}

function send(response, status, payload, headers = {}) {
  const body = JSON.stringify(payload);
  response.writeHead(status, {
    "Cache-Control": "no-store",
    "Content-Length": Buffer.byteLength(body),
    "Content-Type": "application/json",
    ...headers,
  });
  response.end(body);
}

createServer((request, response) => {
  if (request.method === "POST" && request.url === "/__e2e/reset") {
    savedLayout = structuredClone(layout);
    layoutRevision = 0;
    failNextLayoutMutation = false;
    tokenScale = 1;
    echoWindow = false;
    budgetStatuses = { calendar: "disabled", quota: "disabled" };
    send(response, 200, { status: "reset" });
    return;
  }
  if (request.method === "POST" && request.url?.startsWith("/__e2e/token-scale/")) {
    const factor = Number(request.url.split("/").at(-1));
    tokenScale = Number.isSafeInteger(factor) && factor > 0 ? factor : 1;
    send(response, 200, { status: "scaled" });
    return;
  }
  if (request.method === "POST" && request.url === "/__e2e/echo-window") {
    echoWindow = true;
    send(response, 200, { status: "echoing" });
    return;
  }
  if (request.method === "POST" && request.url === "/__e2e/default-layout") {
    savedLayout = structuredClone(defaultLayout);
    layoutRevision += 1;
    send(response, 200, { status: "default" });
    return;
  }
  if (request.method === "POST" && request.url?.startsWith("/__e2e/activity-width/")) {
    const width = Number(request.url.split("/").at(-1));
    const activity = savedLayout.widgets.find((widget) => widget.type === "activity");
    if (activity && Number.isSafeInteger(width) && width >= 3 && width <= 12)
      activity.size.width = width;
    layoutRevision += 1;
    send(response, 200, { status: "resized" });
    return;
  }
  if (request.method === "POST" && request.url === "/__e2e/fail-next-layout") {
    failNextLayoutMutation = true;
    send(response, 200, { status: "armed" });
    return;
  }
  if (request.method === "POST" && request.url === "/__e2e/advance-layout") {
    layoutRevision += 1;
    send(response, 200, { status: "advanced" });
    return;
  }
  const isExport = request.url === "/api/v1/reporting/export";
  if (request.method === "POST" && request.url === "/__e2e/budget-alert") {
    budgetStatuses = { calendar: "exceeded", quota: "unavailable" };
    send(response, 200, { status: "updated" });
    return;
  }
  if (request.method === "GET" && request.url === "/api/v1/reporting/budgets") {
    if (request.headers.authorization !== "Bearer e2e-read-token") {
      send(response, 401, { detail: "authentication_required" });
      return;
    }
    send(response, 200, {
      schema: "cli-consumption/budget-summary",
      schema_version: 2,
      ...budgetStatuses,
      notice: "CANARY_PRIVATE_BUDGET_NOTICE",
    });
    return;
  }
  if (request.method === "GET" && request.url === "/api/v1/reporting/layout") {
    if (request.headers.authorization !== "Bearer e2e-read-token") {
      send(response, 401, { detail: "authentication_required" });
      return;
    }
    send(response, 200, savedLayout, { ETag: layoutEtag() });
    return;
  }
  if (
    ["PUT", "DELETE"].includes(request.method ?? "") &&
    request.url === "/api/v1/reporting/layout"
  ) {
    if (request.headers.authorization !== "Bearer e2e-layout-token") {
      send(response, 401, { detail: "authentication_required" });
      return;
    }
    if (request.headers["if-match"] !== layoutEtag()) {
      send(response, 412, { detail: "layout_conflict" });
      return;
    }
    let layoutBody = "";
    request.setEncoding("utf8");
    request.on("data", (chunk) => {
      layoutBody += chunk;
    });
    request.on("end", () => {
      try {
        if (failNextLayoutMutation) {
          failNextLayoutMutation = false;
          send(response, 503, { detail: "CANARY_PRIVATE_UPSTREAM_ERROR" });
          return;
        }
        savedLayout =
          request.method === "PUT" ? JSON.parse(layoutBody) : structuredClone(layout);
        layoutRevision += 1;
        send(response, 200, savedLayout, { ETag: layoutEtag() });
      } catch {
        send(response, 422, { detail: "invalid_reporting_request" });
      }
    });
    return;
  }
  if (
    request.method !== "POST" ||
    request.headers.authorization !==
      (isExport ? "Bearer e2e-export-token" : "Bearer e2e-read-token")
  ) {
    send(response, 401, { detail: "authentication_required" });
    return;
  }
  let body = "";
  request.setEncoding("utf8");
  request.on("data", (chunk) => {
    body += chunk;
  });
  request.on("end", () => {
    try {
      const parsed = JSON.parse(body);
      if (parsed.version !== 1 && parsed.query?.version !== 1)
        throw new Error("invalid");
    } catch {
      send(response, 400, { detail: "invalid_reporting_request" });
      return;
    }
    if (isExport) {
      const request = JSON.parse(body);
      const profile = request.query?.profile ?? request.profile;
      const theme = request.theme ?? "system";
      const widgetCount = request.layout?.widgets?.length ?? savedLayout.widgets.length;
      const html = `<!doctype html><meta charset="utf-8"><title>CLI Consumption offline</title><main data-profile="${profile}" data-theme="${theme}" data-widget-count="${widgetCount}">project-a offline export</main>`;
      response.writeHead(200, {
        "Cache-Control": "no-store",
        "Content-Length": Buffer.byteLength(html),
        "Content-Type": "text/html; charset=utf-8",
      });
      response.end(html);
    } else if (request.url === "/api/v1/reporting/dashboard") {
      const query = JSON.parse(body);
      send(
        response,
        200,
        demoMode
          ? demoSelection(query)
          : echoWindow
            ? { ...served, window: query.window ?? served.window }
            : served,
      );
    } else if (request.url === "/api/v1/reporting/tool-outcomes") {
      const { filters, profile } = JSON.parse(body);
      // Invented aggregate for the synthetic dashboards. An explicit project
      // narrows the fixture to calls whose outcome could not be measured.
      const measured = filters.projects.length === 0;
      send(
        response,
        200,
        profile === "share-safe"
          ? {}
          : {
              tool_outcomes: {
                known: measured ? 8 : 0,
                failed: measured ? 2 : 0,
                unknown: 3,
                rate: measured ? 0.25 : null,
                coverage: [
                  ...(measured
                    ? [
                        {
                          source: "sqlite-v2-both",
                          completed: 6,
                          failed: 2,
                          unknown: 0,
                        },
                      ]
                    : []),
                  { source: "unsupported", completed: 0, failed: 0, unknown: 3 },
                ],
              },
            },
      );
    } else if (demoMode && request.url === "/api/v1/reporting/conversations") {
      send(response, 200, {
        contractVersion: 1,
        // The explorer lists the same selection the dashboard draws.
        items: demoSelection(JSON.parse(body).query)
          .conversations.sort((left, right) =>
            String(right.startedAt).localeCompare(String(left.startedAt)),
          )
          .map(({ key, ...summary }) => ({
            ...summary,
            conversationRef: conversationRef(key),
          })),
        nextCursor: null,
      });
    } else if (demoMode && request.url === "/api/v1/reporting/conversation") {
      const ref = JSON.parse(body).conversationRef;
      const match = served.conversations.find(
        (item) => conversationRef(item.key) === ref,
      );
      if (!match) {
        send(response, 404, { detail: "reporting_not_found" });
        return;
      }
      send(response, 200, {
        contractVersion: 1,
        conversation: { ...match, key: 0 },
        ...conversationRows(match.key),
      });
    } else if (request.url === "/api/v1/reporting/conversations") {
      const { key: _key, ...summary } = conversation;
      send(response, 200, {
        contractVersion: 1,
        items: [{ ...summary, conversationRef: "a".repeat(32) }],
        nextCursor: null,
      });
    } else if (request.url === "/api/v1/reporting/conversation") {
      send(response, 200, {
        contractVersion: 1,
        conversation: { ...conversation, key: 0 },
        turns: [{ ...turn, key: 0, conversationKey: 0 }],
        modelCalls: [{ ...call, conversationKey: 0, turnKey: 0 }],
        toolCalls: [{ ...tool, conversationKey: 0, turnKey: 0 }],
        workItems: [],
        contextSamples: [
          {
            conversationKey: 0,
            turnKey: 0,
            timestamp: "2026-08-31T01:05:00Z",
            inputTokens: 100,
            contextWindowTokens: 200,
          },
        ],
        turnSettings: [],
        compactions: [],
      });
    } else {
      send(response, 404, { detail: "reporting_not_found" });
    }
  });
}).listen(port, "127.0.0.1");
