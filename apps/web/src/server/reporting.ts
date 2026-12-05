import "server-only";

import { isBudgetStatus } from "../lib/budget-summary";
import { projectToolOutcomes } from "../lib/tool-outcomes";
import { dashboardServerConfig, type DashboardServerConfig } from "./config";
import { readBoundedBytes, readBoundedJsonObject } from "./body";
import { sameOrigin, verifySessionToken } from "./session";

const REQUEST_BYTES = 64 * 1024;
const LAYOUT_RESPONSE_BYTES = 64 * 1024;
const LAYOUT_ETAG = /^"[A-Za-z0-9_-]{22}"$/;
const ROUTES = {
  conversation: { path: "conversation", responseBytes: 16 * 1024 * 1024 },
  conversations: { path: "conversations", responseBytes: 4 * 1024 * 1024 },
  dashboard: { path: "dashboard", responseBytes: 32 * 1024 * 1024 },
  filters: { path: "filters", responseBytes: 2 * 1024 * 1024 },
  "tool-outcomes": { path: "tool-outcomes", responseBytes: 4096 },
} as const;

export type ReportingResource = keyof typeof ROUTES;

const SAFE_UPSTREAM_CODES = new Set([
  "conversation_not_found",
  "dashboard_response_limit_exceeded",
  "invalid_reporting_request",
  "pagination_expired",
  "reporting_busy",
  "reporting_limit_exceeded",
  "reporting_response_too_large",
  "reporting_timeout",
]);

export function isReportingResource(value: string): value is ReportingResource {
  return Object.hasOwn(ROUTES, value);
}

function json(detail: string, status: number): Response {
  return Response.json(
    { detail },
    { status, headers: { "Cache-Control": "no-store" } },
  );
}

export function safeUpstreamCode(value: unknown): string {
  if (typeof value !== "object" || value === null) return "reporting_unavailable";
  const detail = (value as Record<string, unknown>).detail;
  return typeof detail === "string" && SAFE_UPSTREAM_CODES.has(detail)
    ? detail
    : "reporting_unavailable";
}

export async function proxyBudgetSummary(
  request: Request,
  sessionToken: string | undefined,
): Promise<Response> {
  let config: DashboardServerConfig;
  try {
    config = dashboardServerConfig();
  } catch {
    return json("reporting_unavailable", 503);
  }
  if (
    !sameOrigin(request, config.dashboardOrigin) ||
    !verifySessionToken(sessionToken, config.sessionSecret)
  ) {
    return json("session_expired", 401);
  }
  if (
    new URL(request.url).search ||
    (request.body && (await readBoundedBytes(request.body, 0)).status !== "ok")
  ) {
    return json("invalid_reporting_request", 400);
  }
  try {
    const upstream = await fetch(new URL("/api/v1/reporting/budgets", config.apiUrl), {
      cache: "no-store",
      headers: {
        Accept: "application/json",
        Authorization: `Bearer ${config.readToken}`,
      },
      redirect: "error",
      signal: AbortSignal.timeout(20_000),
    });
    if (
      (upstream.status === 200 || upstream.status === 503) &&
      upstream.headers.get("content-type")?.startsWith("application/json")
    ) {
      const parsed = await readBoundedJsonObject(upstream, 1024);
      if (parsed.status === "ok") {
        const { schema, schema_version, calendar, quota } = parsed.body;
        if (upstream.status === 503 && parsed.body.detail === "reporting_busy") {
          return json("reporting_busy", 503);
        }
        if (
          upstream.status === 200 &&
          schema === "cli-consumption/budget-summary" &&
          schema_version === 2 &&
          isBudgetStatus(calendar) &&
          isBudgetStatus(quota)
        ) {
          return Response.json(
            { calendar, quota },
            { headers: { "Cache-Control": "no-store" } },
          );
        }
      }
    }
    if (upstream.body && !upstream.body.locked) await upstream.body.cancel();
  } catch {
    // Transport errors and rejected upstream content do not reach the browser.
  }
  return json("reporting_unavailable", 502);
}

export async function proxyReportingRequest(
  request: Request,
  resource: ReportingResource,
  sessionToken: string | undefined,
): Promise<Response> {
  let config: DashboardServerConfig;
  try {
    config = dashboardServerConfig();
  } catch {
    return json("reporting_unavailable", 503);
  }
  if (
    !sameOrigin(request, config.dashboardOrigin) ||
    !verifySessionToken(sessionToken, config.sessionSecret)
  ) {
    return json("session_expired", 401);
  }
  const parsed = await readBoundedJsonObject(request, REQUEST_BYTES);
  if (parsed.status === "too_large") return json("invalid_reporting_request", 413);
  if (parsed.status === "invalid") return json("invalid_reporting_request", 400);
  const route = ROUTES[resource];
  const endpoint = new URL(`/api/v1/reporting/${route.path}`, config.apiUrl);
  let upstream: Response;
  try {
    upstream = await fetch(endpoint, {
      body: parsed.bytes,
      cache: "no-store",
      headers: {
        Accept: "application/json",
        Authorization: `Bearer ${config.readToken}`,
        "Content-Type": "application/json",
      },
      method: "POST",
      signal: AbortSignal.timeout(20_000),
    });
  } catch {
    return json("reporting_unavailable", 502);
  }
  const contentLength = upstream.headers.get("content-length");
  if (contentLength !== null) {
    if (!/^\d+$/.test(contentLength)) return json("reporting_unavailable", 502);
    const declaredResponse = Number(contentLength);
    if (
      !Number.isSafeInteger(declaredResponse) ||
      declaredResponse > route.responseBytes
    ) {
      return json("reporting_unavailable", 502);
    }
  }
  const response = await readBoundedBytes(upstream.body, route.responseBytes);
  if (response.status !== "ok") return json("reporting_unavailable", 502);
  const responseBody = response.bytes;
  if (!upstream.ok) {
    let error: unknown;
    try {
      error = JSON.parse(Buffer.from(responseBody).toString("utf8"));
    } catch {
      error = null;
    }
    const status =
      upstream.status >= 400 && upstream.status < 500 ? upstream.status : 502;
    return json(safeUpstreamCode(error), status);
  }
  if (!upstream.headers.get("content-type")?.startsWith("application/json")) {
    return json("reporting_unavailable", 502);
  }
  if (resource === "tool-outcomes") {
    try {
      const payload =
        parsed.body.profile === "share-safe"
          ? {}
          : {
              tool_outcomes: projectToolOutcomes(
                JSON.parse(Buffer.from(responseBody).toString("utf8")),
              ),
            };
      return Response.json(payload, { headers: { "Cache-Control": "no-store" } });
    } catch {
      return json("reporting_unavailable", 502);
    }
  }
  return new Response(responseBody, {
    headers: { "Cache-Control": "no-store", "Content-Type": "application/json" },
    status: 200,
  });
}

export async function proxyLayoutRequest(
  request: Request,
  sessionToken: string | undefined,
): Promise<Response> {
  let config: DashboardServerConfig;
  try {
    config = dashboardServerConfig();
  } catch {
    return json("reporting_unavailable", 503);
  }
  if (
    !verifySessionToken(sessionToken, config.sessionSecret) ||
    (request.method !== "GET" && !sameOrigin(request, config.dashboardOrigin))
  )
    return json("session_expired", 401);
  if (request.method !== "GET" && config.layoutToken === null)
    return json("layout_unavailable", 503);
  const ifMatch = request.headers.get("If-Match");
  if (request.method !== "GET" && ifMatch === null)
    return json("layout_revision_required", 428);
  if (request.method !== "GET" && !LAYOUT_ETAG.test(ifMatch ?? ""))
    return json("invalid_layout_revision", 400);
  let body: string | undefined;
  if (request.method === "PUT") {
    const parsed = await readBoundedJsonObject(request, REQUEST_BYTES);
    if (parsed.status !== "ok") return json("invalid_dashboard_layout", 400);
    body = JSON.stringify(parsed.body);
  }
  const endpoint = new URL("/api/v1/reporting/layout", config.apiUrl);
  let upstream: Response;
  try {
    upstream = await fetch(endpoint, {
      body,
      cache: "no-store",
      headers: {
        Accept: "application/json",
        Authorization: `Bearer ${request.method === "GET" ? config.readToken : config.layoutToken}`,
        ...(ifMatch ? { "If-Match": ifMatch } : {}),
        ...(body ? { "Content-Type": "application/json" } : {}),
      },
      method: request.method,
      signal: AbortSignal.timeout(20_000),
    });
  } catch {
    return json("reporting_unavailable", 502);
  }
  const response = await readBoundedBytes(upstream.body, LAYOUT_RESPONSE_BYTES);
  if (response.status !== "ok") return json("reporting_unavailable", 502);
  if (!upstream.ok) {
    const status =
      upstream.status >= 400 && upstream.status < 500 ? upstream.status : 502;
    if (upstream.status === 412) return json("layout_conflict", 412);
    if (upstream.status === 428) return json("layout_revision_required", 428);
    return json(
      upstream.status === 422 ? "invalid_dashboard_layout" : "reporting_unavailable",
      status,
    );
  }
  if (!upstream.headers.get("content-type")?.startsWith("application/json"))
    return json("reporting_unavailable", 502);
  const etag = upstream.headers.get("ETag");
  if (etag === null || !LAYOUT_ETAG.test(etag))
    return json("reporting_unavailable", 502);
  return new Response(response.bytes, {
    headers: {
      "Cache-Control": "no-store",
      "Content-Type": "application/json",
      ETag: etag,
    },
  });
}
