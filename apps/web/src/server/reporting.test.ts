import { afterEach, describe, expect, it, vi } from "vitest";

import { createSessionToken } from "./session";
import {
  proxyBudgetSummary,
  proxyLayoutRequest,
  proxyReportingRequest,
  safeUpstreamCode,
} from "./reporting";

const CANARY = "CANARY_DO_NOT_EXPOSE_7d9f";
const ORIGIN = "https://dashboard.example";
const SESSION_SECRET = "session-secret-with-at-least-thirty-two-bytes";
const ETAG = '"AAAAAAAAAABSAEZnRrzWfw"';

function configure() {
  process.env.CLI_CONSUMPTION_API_URL = "https://collector.example";
  process.env.CLI_CONSUMPTION_DASHBOARD_ORIGIN = ORIGIN;
  process.env.CLI_CONSUMPTION_DASHBOARD_PASSWORD = "dashboard password value";
  process.env.CLI_CONSUMPTION_READ_TOKEN = CANARY;
  process.env.CLI_CONSUMPTION_LAYOUT_TOKEN = "layout-token";
  process.env.CLI_CONSUMPTION_SESSION_SECRET = SESSION_SECRET;
}

function request(body = '{"version":1}') {
  return new Request(`${ORIGIN}/api/reporting/dashboard`, {
    body,
    headers: { "Content-Type": "application/json", Origin: ORIGIN },
    method: "POST",
  });
}

afterEach(() => {
  vi.restoreAllMocks();
  for (const name of [
    "CLI_CONSUMPTION_API_URL",
    "CLI_CONSUMPTION_DASHBOARD_ORIGIN",
    "CLI_CONSUMPTION_DASHBOARD_PASSWORD",
    "CLI_CONSUMPTION_READ_TOKEN",
    "CLI_CONSUMPTION_LAYOUT_TOKEN",
    "CLI_CONSUMPTION_SESSION_SECRET",
  ]) {
    delete process.env[name];
  }
});

describe("reporting BFF", () => {
  it("authenticates budget requests before rejecting any client-supplied scope", async () => {
    configure();
    const fetchMock = vi.spyOn(globalThis, "fetch");
    const session = createSessionToken(SESSION_SECRET);
    const endpoint = `${ORIGIN}/api/reporting/budgets`;
    const headers = { Origin: ORIGIN };
    for (const [incoming, token, status] of [
      [new Request(endpoint, { headers, method: "POST" }), undefined, 401],
      [
        new Request(endpoint, { headers, method: "POST" }),
        createSessionToken(SESSION_SECRET, 0),
        401,
      ],
      [new Request(endpoint, { method: "POST" }), session, 401],
      [
        new Request(`${endpoint}?profile=share-safe`, { headers, method: "POST" }),
        session,
        400,
      ],
      [new Request(endpoint, { body: CANARY, headers, method: "POST" }), session, 400],
    ] as const) {
      const response = await proxyBudgetSummary(incoming, token);
      expect(response.status).toBe(status);
      expect(response.headers.get("Cache-Control")).toBe("no-store");
      expect(await response.text()).not.toContain(CANARY);
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("projects only known aggregate budget statuses from a bounded versioned response", async () => {
    configure();
    const session = createSessionToken(SESSION_SECRET);
    const incoming = new Request(`${ORIGIN}/api/reporting/budgets`, {
      headers: { Origin: ORIGIN },
      method: "POST",
    });
    const summary = {
      schema: "cli-consumption/budget-summary",
      schema_version: 2,
      calendar: "warning",
      quota: "unavailable",
      notice: CANARY,
      rule: CANARY,
    };
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(Response.json(summary));
    const response = await proxyBudgetSummary(incoming, session);
    expect(response.status).toBe(200);
    expect(response.headers.get("Cache-Control")).toBe("no-store");
    expect(await response.json()).toStrictEqual({
      calendar: "warning",
      quota: "unavailable",
    });
    expect(fetchMock).toHaveBeenCalledWith(
      new URL("https://collector.example/api/v1/reporting/budgets"),
      {
        cache: "no-store",
        headers: { Accept: "application/json", Authorization: `Bearer ${CANARY}` },
        redirect: "error",
        signal: expect.any(AbortSignal),
      },
    );
    for (const upstream of [
      Response.json({ ...summary, schema: CANARY }),
      Response.json({ ...summary, schema_version: 1 }),
      Response.json({ ...summary, calendar: CANARY }),
      Response.json({ ...summary, quota: null }),
      Response.json({ ...summary, notice: CANARY.repeat(100) }),
      Response.json({ detail: CANARY }, { status: 401 }),
      Response.json({ detail: CANARY }, { status: 503 }),
    ]) {
      fetchMock.mockResolvedValueOnce(upstream);
      const failure = await proxyBudgetSummary(incoming, session);
      expect(failure.status).toBe(502);
      expect(failure.headers.get("Cache-Control")).toBe("no-store");
      expect(await failure.json()).toStrictEqual({ detail: "reporting_unavailable" });
    }

    const cancel = vi.fn();
    fetchMock.mockResolvedValueOnce(
      new Response(new ReadableStream({ cancel }), {
        headers: { "Content-Type": "application/json", "Content-Length": "1025" },
      }),
    );
    expect((await proxyBudgetSummary(incoming, session)).status).toBe(502);
    expect(cancel).toHaveBeenCalledOnce();
  });

  it("returns a fixed busy response for a bounded collector 503", async () => {
    configure();
    const session = createSessionToken(SESSION_SECRET);
    const incoming = new Request(`${ORIGIN}/api/reporting/budgets`, {
      headers: { Origin: ORIGIN },
      method: "POST",
    });
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        Response.json({ detail: "reporting_busy", extra: CANARY }, { status: 503 }),
      );
    const busy = await proxyBudgetSummary(incoming, session);
    expect(busy.status).toBe(503);
    expect(busy.headers.get("Cache-Control")).toBe("no-store");
    expect(await busy.json()).toStrictEqual({ detail: "reporting_busy" });

    fetchMock.mockResolvedValueOnce(
      Response.json(
        { detail: "reporting_busy", extra: CANARY.repeat(100) },
        { status: 503 },
      ),
    );
    const oversized = await proxyBudgetSummary(incoming, session);
    expect(oversized.status).toBe(502);
    expect(await oversized.json()).toStrictEqual({ detail: "reporting_unavailable" });
  });

  it("requires a syntactically bounded If-Match before layout mutation", async () => {
    configure();
    const fetchMock = vi.spyOn(globalThis, "fetch");
    const token = createSessionToken(SESSION_SECRET);
    const body = JSON.stringify({ version: 1, columns: 12, widgets: [] });
    const missing = await proxyLayoutRequest(
      new Request(`${ORIGIN}/api/layout`, {
        body,
        headers: { "Content-Type": "application/json", Origin: ORIGIN },
        method: "PUT",
      }),
      token,
    );
    const malformed = await proxyLayoutRequest(
      new Request(`${ORIGIN}/api/layout`, {
        headers: { "If-Match": `"${CANARY}"`, Origin: ORIGIN },
        method: "DELETE",
      }),
      token,
    );
    const crossOrigin = await proxyLayoutRequest(
      new Request(`${ORIGIN}/api/layout`, {
        body,
        headers: {
          "Content-Type": "application/json",
          "If-Match": ETAG,
          Origin: "https://other.example",
        },
        method: "PUT",
      }),
      token,
    );

    expect(missing.status).toBe(428);
    expect(await missing.json()).toEqual({ detail: "layout_revision_required" });
    expect(malformed.status).toBe(400);
    expect(await malformed.json()).toEqual({ detail: "invalid_layout_revision" });
    expect(crossOrigin.status).toBe(401);
    expect(await crossOrigin.json()).toEqual({ detail: "session_expired" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("preserves only a valid upstream ETag and reduces stale errors", async () => {
    configure();
    const token = createSessionToken(SESSION_SECRET);
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      Response.json(
        { version: 1, columns: 12, widgets: [] },
        { headers: { ETag: ETAG } },
      ),
    );
    const read = await proxyLayoutRequest(new Request(`${ORIGIN}/api/layout`), token);
    expect(read.status).toBe(200);
    expect(read.headers.get("ETag")).toBe(ETAG);

    vi.mocked(fetch).mockResolvedValueOnce(
      Response.json({ detail: CANARY }, { status: 412 }),
    );
    const stale = await proxyLayoutRequest(
      new Request(`${ORIGIN}/api/layout`, {
        headers: { "If-Match": ETAG, Origin: ORIGIN },
        method: "DELETE",
      }),
      token,
    );
    expect(stale.status).toBe(412);
    const staleBody = await stale.text();
    expect(staleBody).toBe('{"detail":"layout_conflict"}');
    expect(staleBody).not.toContain(CANARY);

    vi.mocked(fetch).mockResolvedValueOnce(
      Response.json({ version: 1, columns: 12, widgets: [] }),
    );
    const missingEtag = await proxyLayoutRequest(
      new Request(`${ORIGIN}/api/layout`),
      token,
    );
    expect(missingEtag.status).toBe(502);
  });

  it("keeps layout mutation optional and uses its least-privilege credential", async () => {
    configure();
    const token = createSessionToken(SESSION_SECRET);
    const body = JSON.stringify({ version: 1, columns: 12, widgets: [] });
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation(async (_url, init) => {
        expect(new Headers(init?.headers).get("Authorization")).toBe(
          "Bearer layout-token",
        );
        expect(new Headers(init?.headers).get("If-Match")).toBe(ETAG);
        return Response.json(
          { version: 1, columns: 12, widgets: [] },
          { headers: { ETag: '"AAAAAAAAAAEArQ90u4jjew"' } },
        );
      });
    const request = new Request(`${ORIGIN}/api/layout`, {
      body,
      headers: {
        "Content-Type": "application/json",
        "If-Match": ETAG,
        Origin: ORIGIN,
      },
      method: "PUT",
    });
    expect((await proxyLayoutRequest(request, token)).status).toBe(200);
    expect(fetchMock).toHaveBeenCalledOnce();

    fetchMock.mockClear();
    delete process.env.CLI_CONSUMPTION_LAYOUT_TOKEN;
    const unavailable = await proxyLayoutRequest(
      new Request(`${ORIGIN}/api/layout`, {
        body,
        headers: {
          "Content-Type": "application/json",
          "If-Match": ETAG,
          Origin: ORIGIN,
        },
        method: "PUT",
      }),
      token,
    );
    expect(unavailable.status).toBe(503);
    expect(await unavailable.json()).toEqual({ detail: "layout_unavailable" });
    expect(fetchMock).not.toHaveBeenCalled();

    fetchMock.mockImplementation(async (_url, init) => {
      expect(new Headers(init?.headers).get("Authorization")).toBe(`Bearer ${CANARY}`);
      return Response.json({ contractVersion: 1 });
    });
    const read = await proxyReportingRequest(
      new Request(`${ORIGIN}/api/reporting/dashboard`, {
        body: "{}",
        headers: { "Content-Type": "application/json", Origin: ORIGIN },
        method: "POST",
      }),
      "dashboard",
      token,
    );
    expect(read.status).toBe(200);
  });

  it("keeps the upstream credential server-side and disables caching", async () => {
    configure();
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation(async (_url, init) => {
        expect(new Headers(init?.headers).get("Authorization")).toBe(
          `Bearer ${CANARY}`,
        );
        return Response.json({ contractVersion: 1, meta: { shareSafe: false } });
      });
    const response = await proxyReportingRequest(
      request(),
      "dashboard",
      createSessionToken(SESSION_SECRET),
    );

    expect(response.status).toBe(200);
    expect(response.headers.get("Cache-Control")).toBe("no-store");
    expect(await response.text()).not.toContain(CANARY);
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("only sends minimized detailed tool outcomes to the authenticated browser", async () => {
    configure();
    const outcome = {
      known: 8,
      failed: 2,
      unknown: 3,
      rate: 0.25,
    };
    const row = { source: "sqlite-step-status", completed: 6, failed: 2, unknown: 3 };
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation(async (url, init) => {
        expect(String(url)).toBe(
          "https://collector.example/api/v1/reporting/tool-outcomes",
        );
        expect(new Headers(init?.headers).get("Authorization")).toBe(
          `Bearer ${CANARY}`,
        );
        return Response.json({
          tool_outcomes: {
            ...outcome,
            label: CANARY,
            coverage: [{ ...row, arguments: CANARY, output: CANARY }],
          },
          raw: CANARY,
        });
      });
    const detailed = () => request('{"version":1,"profile":"detailed"}');
    const token = createSessionToken(SESSION_SECRET);

    expect(
      (await proxyReportingRequest(detailed(), "tool-outcomes", undefined)).status,
    ).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();

    const response = await proxyReportingRequest(detailed(), "tool-outcomes", token);
    expect(response.status).toBe(200);
    expect(response.headers.get("Cache-Control")).toBe("no-store");
    const body = await response.text();
    expect(body).not.toContain(CANARY);
    expect(JSON.parse(body)).toEqual({
      tool_outcomes: { ...outcome, coverage: [row] },
    });

    const shareSafe = await proxyReportingRequest(
      request('{"version":1,"profile":"share-safe"}'),
      "tool-outcomes",
      token,
    );
    expect(await shareSafe.json()).toEqual({});

    fetchMock.mockResolvedValueOnce(
      Response.json({
        tool_outcomes: { ...outcome, coverage: [{ ...row, source: CANARY }] },
      }),
    );
    const malformed = await proxyReportingRequest(detailed(), "tool-outcomes", token);
    expect(malformed.status).toBe(502);
    expect(await malformed.text()).toBe('{"detail":"reporting_unavailable"}');
  });

  it("reduces malformed upstream errors to fixed codes without logging secrets", async () => {
    configure();
    const log = vi.spyOn(console, "error").mockImplementation(() => undefined);
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      Response.json({ detail: `driver failed with ${CANARY}` }, { status: 500 }),
    );
    const response = await proxyReportingRequest(
      request(),
      "dashboard",
      createSessionToken(SESSION_SECRET),
    );
    const text = await response.text();

    expect(response.status).toBe(502);
    expect(text).toBe('{"detail":"reporting_unavailable"}');
    expect(text).not.toContain(CANARY);
    expect(log).not.toHaveBeenCalled();
  });

  it("rejects cross-origin, expired, oversized, and malformed bodies before fetch", async () => {
    configure();
    const fetchMock = vi.spyOn(globalThis, "fetch");
    const token = createSessionToken(SESSION_SECRET);
    const crossOrigin = new Request(request(), {
      headers: { Origin: "https://other.example" },
    });
    expect((await proxyReportingRequest(crossOrigin, "dashboard", token)).status).toBe(
      401,
    );
    expect(
      (await proxyReportingRequest(request(), "dashboard", "invalid")).status,
    ).toBe(401);
    expect(
      (await proxyReportingRequest(request("not-json"), "dashboard", token)).status,
    ).toBe(400);
    expect(
      (
        await proxyReportingRequest(
          request(`{"value":"${"x".repeat(65_536)}"}`),
          "dashboard",
          token,
        )
      ).status,
    ).toBe(413);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("allowlists only documented upstream error codes", () => {
    expect(safeUpstreamCode({ detail: "pagination_expired" })).toBe(
      "pagination_expired",
    );
    expect(safeUpstreamCode({ detail: CANARY })).toBe("reporting_unavailable");
    expect(safeUpstreamCode(CANARY)).toBe("reporting_unavailable");
  });

  it("stops an unbounded chunked upstream response before buffering it", async () => {
    configure();
    const chunk = new Uint8Array(3 * 1024 * 1024);
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        new ReadableStream({
          start(controller) {
            controller.enqueue(chunk);
            controller.close();
          },
        }),
        { headers: { "Content-Type": "application/json" } },
      ),
    );

    const response = await proxyReportingRequest(
      request(),
      "filters",
      createSessionToken(SESSION_SECRET),
    );
    expect(response.status).toBe(502);
    expect(await response.json()).toEqual({ detail: "reporting_unavailable" });
  });
});
