// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import {
  type DashboardLayoutV1,
  DEFAULT_DASHBOARD_LAYOUT_V1,
} from "@cli-consumption/contracts";
import { COMPARISON_TITLE } from "@cli-consumption/ui";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import quotaFixture from "../../../../../tests/fixtures/dashboard_quota_snapshot.json";
import {
  type DashboardDatasetResponse,
  type DashboardQueryV1,
  queryForRange,
} from "../../lib/reporting";
import { DashboardClient } from "./dashboard-client";

const PROJECT = "private-project-label";
const ETAG = '"AAAAAAAAAABSAEZnRrzWfw"';
const TOKENS = {
  cache_write_input_tokens: 0,
  cached_input_tokens: 25,
  input_tokens: 100,
  output_tokens: 40,
  reasoning_output_tokens: 10,
  total_tokens: 140,
  unattributed_tokens: 0,
  uncached_input_tokens: 75,
  visible_output_tokens: 30,
};

function dataset(): DashboardDatasetResponse {
  return {
    compactions: [],
    contextSamples: [
      {
        contextWindowTokens: 200,
        conversationKey: 1,
        inputTokens: 100,
        timestamp: "2026-08-02T01:05:00Z",
        turnKey: 10,
      },
    ],
    contractVersion: 1,
    conversations: [
      {
        ...TOKENS,
        compactions: 0,
        durationSeconds: 3_600,
        endedAt: "2026-08-02T02:00:00Z",
        key: 1,
        machine: "machine-a",
        modelCalls: 1,
        models: ["model-a"],
        project: PROJECT,
        provider: "codex",
        startedAt: "2026-08-02T01:00:00Z",
        tokenSemantics: "additive",
        toolCalls: 1,
        turns: 1,
      },
    ],
    filters: {
      machines: ["machine-a"],
      models: ["model-a"],
      projects: [PROJECT],
      providers: ["codex"],
    },
    ingestionRuns: [],
    meta: {
      exportWindow: {
        since: "2026-08-01T00:00:00Z",
        until: "2026-09-01T00:00:00Z",
      },
      shareSafe: false,
    },
    modelCalls: [
      {
        ...TOKENS,
        conversationKey: 1,
        model: "model-a",
        timestamp: "2026-08-02T01:05:00Z",
        turnKey: 10,
      },
    ],
    profile: "detailed",
    subagents: [],
    toolCalls: [
      {
        conversationKey: 1,
        sequence: 1,
        timestamp: "2026-08-02T01:10:00Z",
        tool: "Files and workspace",
        turnKey: 10,
      },
    ],
    turnSettings: [
      {
        contextWindowTokens: 200,
        conversationKey: 1,
        effort: "medium",
        mode: "default",
        model: "model-a",
        tier: null,
        turnKey: 10,
      },
    ],
    turns: [
      {
        ...TOKENS,
        conversationKey: 1,
        durationMs: 3_600_000,
        endedAt: "2026-08-02T02:00:00Z",
        key: 10,
        modelCalls: 1,
        startedAt: "2026-08-02T01:00:00Z",
        status: "completed",
        toolCalls: 1,
        ttftMs: 200,
      },
    ],
    window: { since: "2026-08-01T00:00:00Z", until: "2026-09-01T00:00:00Z" },
    workItems: [],
  };
}

/** The query a dashboard request carries. */
function requested(init?: RequestInit): DashboardQueryV1 {
  return JSON.parse(String(init?.body ?? "{}")) as DashboardQueryV1;
}

/** Whether a dashboard request asks for the window just before the default one. */
function isPrevious(init?: RequestInit): boolean {
  const current = queryForRange(
    "30",
    { machines: [], models: [], projects: [], providers: [] },
    { from: "", to: "" },
  );
  return requested(init).window.until === current.window.since;
}

/** The dataset answering a previous-window request, for that exact window. */
function previousDataset(init?: RequestInit): DashboardDatasetResponse {
  return { ...dataset(), window: requested(init).window };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
  window.localStorage.clear();
  delete document.documentElement.dataset.theme;
});

describe("persistent dashboard", () => {
  it.each([
    { quotaSnapshot: quotaFixture, label: "72.5%" },
    {
      quotaSnapshot: { ...quotaFixture, rows: [], scanLimited: true },
      label: "Quota scan limit reached.",
    },
  ])(
    "shows $label when the selected period has no conversations",
    async ({ quotaSnapshot, label }) => {
      const data = {
        ...dataset(),
        conversations: [],
        meta: { shareSafe: false, quotaSnapshot },
      };
      vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
        if (String(input).endsWith("/api/layout")) {
          return Response.json(DEFAULT_DASHBOARD_LAYOUT_V1, {
            headers: { ETag: ETAG },
          });
        }
        if (String(input).endsWith("/dashboard")) {
          return Response.json({ ...data, window: requested(init).window });
        }
        throw new Error("unexpected_test_request");
      });
      render(<DashboardClient />);
      expect(await screen.findByText(label, { exact: false })).toBeVisible();
      expect(
        screen.getByRole("heading", { name: "No activity in this selection" }),
      ).toBeVisible();
    },
  );

  it("broadcasts a fixed signal when an authenticated request loses its session", async () => {
    const postMessage = vi.fn();
    vi.stubGlobal(
      "BroadcastChannel",
      class {
        postMessage = postMessage;
        close() {}
      },
    );
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      if (String(input).endsWith("/api/reporting/budgets")) {
        return Response.json({ calendar: "exceeded", quota: "disabled" });
      }
      if (String(input).endsWith("/api/layout")) {
        return Response.json({ detail: "session_expired" }, { status: 401 });
      }
      throw new Error("unexpected_test_request");
    });

    render(<DashboardClient />);
    await waitFor(() =>
      expect(postMessage).toHaveBeenCalledExactlyOnceWith("session_expired"),
    );
    expect(screen.queryByRole("region", { name: "Budgets" })).toBeNull();
  });

  it("blocks editing until the initial layout baseline and ETag resolve", async () => {
    let resolveLayout: (response: Response) => void = () => undefined;
    const pendingLayout = new Promise<Response>((resolve) => {
      resolveLayout = resolve;
    });
    const savedLayout: DashboardLayoutV1 = {
      ...DEFAULT_DASHBOARD_LAYOUT_V1,
      widgets: DEFAULT_DASHBOARD_LAYOUT_V1.widgets.slice(0, 2),
    };
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/layout")) return pendingLayout;
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      if (url.endsWith("/conversations")) {
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      }
      throw new Error("unexpected_test_request");
    });
    const user = userEvent.setup();
    const { container } = render(<DashboardClient />);
    await screen.findByRole("heading", { name: "Activity" });
    const edit = screen.getByRole("button", { name: "Edit dashboard" });

    expect(edit).toBeDisabled();
    expect(edit).toHaveAttribute("aria-busy", "true");
    await user.click(edit);
    expect(
      screen.queryByRole("region", { name: "Dashboard layout editor" }),
    ).toBeNull();

    resolveLayout(Response.json(savedLayout, { headers: { ETag: ETAG } }));
    await waitFor(() => expect(edit).toBeEnabled());
    await user.click(edit);
    expect(container.querySelectorAll("[data-widget-type]")).toHaveLength(2);
    expect(container.querySelector('[data-widget-type="tools"]')).toBeNull();
  });

  it("announces a non-blocking default-layout fallback without reflecting upstream data", async () => {
    const canary = "PRIVATE_LAYOUT_UPSTREAM_CANARY";
    let layoutReads = 0;
    let layoutWrites = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/layout")) {
        if (init?.method === "PUT") {
          layoutWrites += 1;
          return Response.json(JSON.parse(String(init.body)), {
            headers: { ETag: '"AAAAAAAAAAEArQ90u4jjew"' },
          });
        }
        layoutReads += 1;
        return layoutReads === 1
          ? Response.json({ detail: canary }, { status: 503 })
          : Response.json(DEFAULT_DASHBOARD_LAYOUT_V1, {
              headers: { ETag: ETAG },
            });
      }
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      if (url.endsWith("/conversations")) {
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      }
      throw new Error("unexpected_test_request");
    });

    const user = userEvent.setup();
    const { container } = render(<DashboardClient />);
    const message = await screen.findByText(
      "The saved layout could not be loaded. The default layout is displayed.",
    );

    expect(message.closest("[role='status']")).toHaveTextContent(
      "Saved layout unavailable.",
    );
    expect(
      await screen.findByRole("heading", { name: "Activity" }),
    ).toBeInTheDocument();
    expect(container.querySelectorAll("[data-widget-type]")).toHaveLength(
      DEFAULT_DASHBOARD_LAYOUT_V1.widgets.length,
    );
    expect(document.body).not.toHaveTextContent(canary);
    expect(screen.getByRole("button", { name: "Reload saved layout" })).toBeEnabled();

    await user.click(screen.getByRole("button", { name: "Edit dashboard" }));
    await user.click(screen.getByRole("button", { name: "Remove Tools" }));
    await user.click(screen.getByRole("button", { name: "Save layout" }));
    expect(
      await screen.findByText(
        "Layout saving is unavailable. Reload the saved layout and retry.",
      ),
    ).toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: "Retry with latest revision" }),
    );
    await waitFor(() => expect(layoutWrites).toBe(1));
    expect(await screen.findByText("Layout saved.")).toBeInTheDocument();
    expect(container.querySelector('[data-widget-type="tools"]')).toBeNull();
  });

  it("uses the resolved layout for visibility, order, and relative geometry", async () => {
    const layout: DashboardLayoutV1 = {
      columns: 12,
      version: 1,
      widgets: [
        {
          config: {},
          id: "activity-2",
          position: { x: 6, y: 1 },
          size: { height: 2, width: 6 },
          type: "activity",
        },
        {
          config: {},
          id: "technical-work-items",
          position: { x: 0, y: 0 },
          size: { height: 1, width: 6 },
          type: "technical-work-items",
        },
      ],
    };
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/layout"))
        return Response.json(layout, { headers: { ETag: ETAG } });
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      if (url.endsWith("/conversations")) {
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      }
      throw new Error("unexpected_test_request");
    });

    const { container } = render(<DashboardClient />);
    await screen.findByRole("heading", { name: "Technical work items" });
    const widgets = [...container.querySelectorAll<HTMLElement>("[data-widget-type]")];

    expect(widgets.map((widget) => widget.dataset.widgetType)).toEqual([
      "technical-work-items",
      "activity",
    ]);
    expect(
      widgets.map((widget) => ({
        height: widget.dataset.sizeHeight,
        width: widget.dataset.sizeWidth,
        x: widget.dataset.positionX,
        y: widget.dataset.positionY,
      })),
    ).toEqual([
      { height: "1", width: "6", x: "0", y: "0" },
      { height: "2", width: "6", x: "6", y: "1" },
    ]);
    expect(screen.getByRole("heading", { name: "Activity" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Models" })).not.toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { name: "Conversation explorer" }),
    ).not.toBeInTheDocument();
  });

  it("renders every analytics area with accessible controls", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      if (url.endsWith("/conversations")) {
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      }
      throw new Error("unexpected_test_request");
    });
    render(<DashboardClient />);

    expect(
      await screen.findByRole("heading", { name: "Activity" }),
    ).toBeInTheDocument();
    for (const heading of [
      "Tools",
      "Models",
      "Turn performance",
      "Workflow complexity",
      "Turn outcomes",
      "Context pressure",
      "Technical work items",
      "Cohort comparison",
      "Data quality",
      "Conversation explorer",
    ]) {
      expect(screen.getByRole("heading", { name: heading })).toBeInTheDocument();
    }
    expect(screen.getByRole("combobox", { name: "Period" })).toHaveValue("30");
    expect(screen.getByRole("button", { name: "Light theme" })).toBeEnabled();
    expect(
      screen.queryByRole("region", { name: "Dashboard layout editor" }),
    ).toBeNull();
    expect(screen.queryByRole("complementary", { name: "Widget catalog" })).toBeNull();
  });

  it("compares only with a previous window that has conversations", async () => {
    let dashboardRequests = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/dashboard")) {
        dashboardRequests += 1;
        // The previous window answers for itself, but holds no conversation.
        if (!isPrevious(init)) return Response.json(dataset());
        return Response.json({
          ...previousDataset(init),
          contextSamples: [],
          conversations: [],
          modelCalls: [],
          toolCalls: [],
          turnSettings: [],
          turns: [],
        });
      }
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      throw new Error("unexpected_test_request");
    });
    const { container } = render(<DashboardClient />);
    await screen.findByRole("heading", { name: "Activity" });
    await waitFor(() => expect(dashboardRequests).toBe(2));
    expect(container.querySelector(".metric-delta")).toBeNull();
    // No comparison line is shown; at most its hidden room remains.
    expect(
      container.querySelector(".headline-period > span:not(.period-reserve)"),
    ).toBeNull();
    expect(container.textContent).not.toContain("new");
    // An answered comparison without a baseline keeps the room it reserved, so
    // nothing below moves when it settles.
    await waitFor(() => expect(container.querySelector(".metric-delta")).toBeNull());
    expect(container.querySelectorAll(".metric-reserve")).toHaveLength(5);
    expect(container.querySelector(".headline-period .period-reserve")).not.toBeNull();
  });

  it.each([
    ["an end date", "to=2026-08-17", "until 16 Aug 2026"],
    ["a start date", "from=2026-08-03", "from 3 Aug 2026"],
  ])(
    "names a period with only %s instead of All history",
    async (_case, bound, label) => {
      window.history.replaceState(null, "", `/dashboard?range=custom&${bound}`);
      const windows: DashboardQueryV1["window"][] = [];
      vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
        const url = String(input);
        if (url.endsWith("/dashboard")) {
          windows.push(requested(init).window);
          return Response.json(dataset());
        }
        if (url.endsWith("/conversations"))
          return Response.json({ contractVersion: 1, items: [], nextCursor: null });
        throw new Error("unexpected_test_request");
      });
      const { container } = render(<DashboardClient />);
      await screen.findByRole("heading", { name: "Activity" });
      expect(container.querySelector(".headline-period b")).toHaveTextContent(label);
      expect(container.querySelector(".headline-period")).not.toHaveTextContent(
        "All history",
      );
      // One open bound has no equally long previous period, so nothing is reserved.
      // The selected window is the last one asked for: no previous window follows.
      const selected = windows.findIndex((window) =>
        bound.startsWith("to=")
          ? window.since === null && window.until === "2026-08-17T00:00:00.000Z"
          : window.since === "2026-08-03T00:00:00.000Z" && window.until === null,
      );
      expect(selected).toBe(windows.length - 1);
      expect(container.querySelectorAll(".metric-reserve")).toHaveLength(0);
    },
  );

  it("renders the selection before its comparison and explains the attribution", async () => {
    let releasePrevious: (() => void) | undefined;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/dashboard")) {
        if (!isPrevious(init)) return Response.json(dataset());
        await new Promise<void>((resolve) => {
          releasePrevious = resolve;
        });
        return Response.json(previousDataset(init));
      }
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      throw new Error("unexpected_test_request");
    });
    const { container } = render(<DashboardClient />);
    // The current selection is on screen while the previous window is pending,
    // with room kept for the change lines of the hero and the four key figures.
    await screen.findByRole("heading", { name: "Activity" });
    expect(container.querySelector(".metric-delta")).toBeNull();
    expect(container.querySelectorAll(".metric-reserve")).toHaveLength(5);
    // The comparison line's room too, with the span the query already names.
    const pendingLine = container.querySelector(".headline-period .period-reserve");
    expect(pendingLine).toHaveAttribute("aria-hidden", "true");
    expect(pendingLine?.textContent).toMatch(/^compared with /);
    await waitFor(() => expect(releasePrevious).toBeDefined());
    releasePrevious?.();
    await waitFor(() =>
      expect(container.querySelectorAll(".metric-delta").length).toBeGreaterThan(0),
    );
    // Each of the five figures now has its change, or the room for one it lacks.
    await waitFor(() =>
      expect(
        container.querySelectorAll(
          ".metric-hero > .metric-delta, .metric-key > .metric-delta, .metric-reserve",
        ),
      ).toHaveLength(5),
    );
    expect(container.querySelector(".period-reserve")).toBeNull();
    // The reserved line named the span the comparison now shows.
    expect(screen.getByText(/^compared with/).textContent).toBe(
      pendingLine?.textContent,
    );
    // The same sentence as the offline file, from the shared rule.
    expect(screen.getByText(/^compared with/)).toHaveAttribute(
      "title",
      COMPARISON_TITLE,
    );
  });

  it.each([
    [
      "without a window",
      (init?: RequestInit) => {
        const { window: _window, ...rest } = previousDataset(init);
        return rest;
      },
    ],
    ["for another window", () => dataset()],
    ["as null", () => null],
  ])("hides only the deltas when the comparison answers %s", async (_case, answer) => {
    let previousAnswered = false;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/dashboard")) {
        if (!isPrevious(init)) return Response.json(dataset());
        previousAnswered = true;
        return Response.json(answer(init));
      }
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      throw new Error("unexpected_test_request");
    });
    const { container } = render(<DashboardClient />);
    await screen.findByRole("heading", { name: "Activity" });
    await waitFor(() => expect(previousAnswered).toBe(true));
    await act(async () => undefined);
    expect(screen.getByRole("heading", { name: "Activity" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(container.querySelector(".metric-delta")).toBeNull();
    // No comparison line is shown; at most its hidden room remains.
    expect(
      container.querySelector(".headline-period > span:not(.period-reserve)"),
    ).toBeNull();
  });

  it("never shows, explores or exports a selection the filters no longer match", async () => {
    let failProvider = true;
    const explored: DashboardQueryV1[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/layout"))
        return Response.json(DEFAULT_DASHBOARD_LAYOUT_V1, { headers: { ETag: ETAG } });
      if (url.endsWith("/dashboard")) {
        const query = requested(init);
        if (query.filters.providers.length && failProvider)
          return Response.json({ detail: "reporting_unavailable" }, { status: 503 });
        return Response.json(isPrevious(init) ? previousDataset(init) : dataset());
      }
      if (url.endsWith("/conversations")) {
        explored.push(
          (JSON.parse(String(init?.body)) as { query: DashboardQueryV1 }).query,
        );
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      }
      throw new Error("unexpected_test_request");
    });
    const user = userEvent.setup();
    render(<DashboardClient />);
    await screen.findByRole("heading", { name: "Activity" });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Export offline" })).toBeEnabled(),
    );
    const before = explored.length;
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Provider" }),
      "codex",
    );

    // The failed selection hides the previous figures instead of showing them
    // under the new filter, and nothing is explored or exported for either.
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Reporting could not load this selection.");
    expect(screen.queryByRole("heading", { name: "Activity" })).toBeNull();
    expect(screen.queryByText("Total tokens")).toBeNull();
    expect(screen.getByRole("button", { name: "Export offline" })).toBeDisabled();
    expect(explored).toHaveLength(before);

    // A retry loads the selected filters, and only then explores them.
    failProvider = false;
    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    await screen.findByRole("heading", { name: "Activity" });
    await waitFor(() => expect(explored.length).toBeGreaterThan(before));
    expect(explored.at(-1)?.filters.providers).toEqual(["codex"]);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Export offline" })).toBeEnabled(),
    );
    await user.click(screen.getByRole("button", { name: "Export offline" }));
    expect(
      screen.getByRole("dialog", { name: "Review offline snapshot" }),
    ).toHaveTextContent("1 active filters");
  });

  it("asks for the comparison only once the selection has loaded", async () => {
    // The collector has few reporting slots: the comparison must never take one
    // the selection is waiting for, nor follow a selection that failed.
    const order: string[] = [];
    const releaseCurrent: { current?: () => void } = {};
    const release = () => releaseCurrent.current?.();
    let fail = true;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/dashboard")) {
        if (isPrevious(init)) {
          order.push("previous");
          // The retry's comparison answers without a window: no delta at all.
          const { window: _window, ...rest } = previousDataset(init);
          return Response.json(rest);
        }
        order.push("current");
        await new Promise<void>((resolve) => {
          releaseCurrent.current = resolve;
        });
        if (fail)
          return Response.json({ detail: "reporting_unavailable" }, { status: 503 });
        return Response.json(dataset());
      }
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      throw new Error("unexpected_test_request");
    });
    const user = userEvent.setup();
    const { container } = render(<DashboardClient />);
    await waitFor(() => expect(releaseCurrent.current).toBeDefined());
    expect(order).toEqual(["current"]);
    release();
    const alert = await screen.findByRole("alert");
    // A failed selection asks for no comparison.
    expect(order).toEqual(["current"]);

    fail = false;
    releaseCurrent.current = undefined;
    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(releaseCurrent.current).toBeDefined());
    expect(order).toEqual(["current", "current"]);
    release();
    await screen.findByRole("heading", { name: "Activity" });
    await waitFor(() => expect(order).toEqual(["current", "current", "previous"]));
    await act(async () => undefined);
    expect(container.querySelector(".metric-delta")).toBeNull();
    // No comparison line is shown; at most its hidden room remains.
    expect(
      container.querySelector(".headline-period > span:not(.period-reserve)"),
    ).toBeNull();
  });

  it("disables Inspect while the next conversation page loads", async () => {
    let releasePage: (() => void) | undefined;
    const summary = {
      ...dataset().conversations[0],
      conversationRef: "a".repeat(32),
    };
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/dashboard"))
        return Response.json(isPrevious(init) ? previousDataset(init) : dataset());
      if (url.endsWith("/conversations")) {
        const { cursor } = JSON.parse(String(init?.body)) as { cursor: string | null };
        if (cursor) {
          await new Promise<void>((resolve) => {
            releasePage = resolve;
          });
          return Response.json({ contractVersion: 1, items: [], nextCursor: null });
        }
        return Response.json({
          contractVersion: 1,
          items: [summary],
          nextCursor: "next",
        });
      }
      throw new Error("unexpected_test_request");
    });
    const user = userEvent.setup();
    render(<DashboardClient />);
    const next = await screen.findByRole("button", { name: "Next page" });
    expect(screen.getAllByRole("button", { name: "Inspect" })[0]).toBeEnabled();
    await user.click(next);
    for (const inspect of screen.getAllByRole("button", { name: "Inspect" }))
      expect(inspect).toBeDisabled();
    await waitFor(() => expect(releasePage).toBeDefined());
    releasePage?.();
    await waitFor(() =>
      expect(screen.queryAllByRole("button", { name: "Inspect" })).toHaveLength(0),
    );
  });

  it("keeps the dashboard when the comparison response is malformed", async () => {
    let dashboardRequests = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/dashboard")) {
        dashboardRequests += 1;
        // A 200 for the exact previous window, with nothing else in it.
        return Response.json(
          isPrevious(init) ? { window: requested(init).window } : dataset(),
        );
      }
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      throw new Error("unexpected_test_request");
    });
    const { container } = render(<DashboardClient />);
    await screen.findByRole("heading", { name: "Activity" });
    await waitFor(() => expect(dashboardRequests).toBe(2));
    expect(screen.getByRole("heading", { name: "Activity" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(container.querySelector(".metric-delta")).toBeNull();
  });

  it("keeps a stored theme opposite to the system one from the first paint", async () => {
    // The root script has already applied the stored choice before hydration.
    window.localStorage.setItem("cli-consumption-theme", "dark");
    document.documentElement.dataset.theme = "dark";
    vi.stubGlobal(
      "matchMedia",
      vi.fn((query: string) => ({
        addEventListener: () => undefined,
        matches: query === "(prefers-color-scheme: light)",
        media: query,
        removeEventListener: () => undefined,
      })),
    );
    const seen: Array<string | undefined> = [];
    const observer = new MutationObserver(() =>
      seen.push(document.documentElement.dataset.theme),
    );
    observer.observe(document.documentElement, { attributeFilter: ["data-theme"] });
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/dashboard"))
        return Response.json(isPrevious(init) ? previousDataset(init) : dataset());
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      throw new Error("unexpected_test_request");
    });
    render(<DashboardClient />);
    await screen.findByRole("heading", { name: "Activity" });
    await act(async () => undefined);
    observer.disconnect();
    // The choice was never cleared on mount, not even for one render.
    expect(seen).not.toContain(undefined);
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(screen.getByRole("button", { name: "Light theme" })).toBeEnabled();
  });

  it("follows the system theme, live, until a theme is chosen", async () => {
    let light = true;
    const listeners = new Set<() => void>();
    vi.stubGlobal(
      "matchMedia",
      vi.fn((query: string) => ({
        addEventListener: (_type: string, listener: () => void) =>
          listeners.add(listener),
        get matches() {
          return query === "(prefers-color-scheme: light)" && light;
        },
        media: query,
        removeEventListener: (_type: string, listener: () => void) =>
          listeners.delete(listener),
      })),
    );
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      throw new Error("unexpected_test_request");
    });
    const user = userEvent.setup();
    render(<DashboardClient />);
    await screen.findByRole("heading", { name: "Activity" });
    // No choice yet: the stylesheet follows the system, so no data-theme is set.
    expect(document.documentElement.dataset.theme).toBeUndefined();
    expect(screen.getByRole("button", { name: "Dark theme" })).toBeEnabled();
    light = false;
    act(() => {
      for (const listener of listeners) listener();
    });
    expect(screen.getByRole("button", { name: "Light theme" })).toBeEnabled();
    expect(document.documentElement.dataset.theme).toBeUndefined();
    expect(window.localStorage.getItem("cli-consumption-theme")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Light theme" }));
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(window.localStorage.getItem("cli-consumption-theme")).toBe("light");
  });

  it("shows labelled cost estimates and never renders unpriced calls as zero", async () => {
    const priced = dataset();
    priced.meta.pricing = {
      currency: "USD",
      effectiveDate: "2026-12-04",
      overrideVersion: null,
      version: "2026.12.04",
    };
    const [call] = priced.modelCalls;
    if (!call) throw new Error("missing_fixture_call");
    priced.modelCalls = [
      { ...call, estimatedCost: 0.5 },
      { ...call, estimatedCost: null, timestamp: "2026-08-02T01:06:00Z" },
    ];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/dashboard")) return Response.json(priced);
      if (url.endsWith("/conversations")) {
        return Response.json({
          contractVersion: 1,
          items: [
            {
              compactions: 0,
              conversationRef: "a".repeat(32),
              durationSeconds: 3_600,
              endedAt: "2026-08-02T02:00:00Z",
              estimatedCost: null,
              machine: "machine-a",
              models: ["model-a"],
              pricedCalls: 0,
              project: PROJECT,
              provider: "codex",
              startedAt: "2026-08-02T01:00:00Z",
              tokenSemantics: "additive",
              total_tokens: 140,
              turns: 1,
              unpricedCalls: 2,
            },
          ],
          nextCursor: null,
        });
      }
      throw new Error("unexpected_test_request");
    });
    render(<DashboardClient />);

    const headline = (await screen.findAllByText("Est. cost"))
      .map((node) => node.closest(".metric-card"))
      .find(Boolean);
    // The figure stays a figure; its status is a short marker, the sentence a title.
    expect(headline?.querySelector("strong")).toHaveTextContent(/^\$0\.50$/);
    expect(headline).toHaveTextContent("partial · 1 unpriced");
    expect(headline?.getAttribute("title")).toContain(
      "1 unpriced call excluded, not counted as zero",
    );
    // One cost basis note, carried by the cost breakdown label.
    expect(
      screen.getAllByTitle(
        "Estimate at public API list prices (USD, pricing 2026.12.04): an estimate, not an invoice.",
      ).length,
    ).toBeGreaterThan(0);
    expect(screen.queryByText("Filters stay out of the URL.")).toBeNull();
    expect(
      screen.getAllByText("Estimate at public API list prices · not an invoice").length,
    ).toBeGreaterThan(0);
    const explorer = screen
      .getByRole("heading", { name: "Conversation explorer" })
      .closest("section") as HTMLElement;
    await waitFor(() =>
      expect(within(explorer).getAllByText("n/a").length).toBeGreaterThan(0),
    );
    expect(within(explorer).queryByText("$0.00")).toBeNull();
  });

  it("narrows calls to the selected model and hides conversation-level tool outcomes", async () => {
    const priced = dataset();
    priced.meta.pricing = {
      currency: "USD",
      effectiveDate: "2026-12-04",
      overrideVersion: null,
      version: "2026.12.04",
    };
    priced.filters.models = ["model-a", "model-b"];
    const [call] = priced.modelCalls;
    const [turn] = priced.turns;
    const [tool] = priced.toolCalls;
    if (!call || !turn || !tool) throw new Error("missing_fixture_call");
    priced.modelCalls = [
      { ...call, estimatedCost: 0.5 },
      { ...call, estimatedCost: 0.25, model: "model-b", turnKey: 11 },
    ];
    priced.turns.push({ ...turn, key: 11 });
    priced.toolCalls.push({ ...tool, turnKey: 11, sequence: 2 });
    const outcomeQueries: DashboardQueryV1[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/dashboard")) return Response.json(priced);
      if (url.endsWith("/tool-outcomes")) {
        outcomeQueries.push(requested(init));
        // The collector reports both calls: the model-a turn succeeded and
        // the model-b turn failed in the same conversation.
        return Response.json({
          tool_outcomes: {
            known: 2,
            failed: 1,
            unknown: 0,
            rate: 0.5,
            coverage: [
              { source: "sqlite-v2-both", completed: 1, failed: 1, unknown: 0 },
            ],
          },
        });
      }
      return Response.json({ contractVersion: 1, items: [], nextCursor: null });
    });
    const user = userEvent.setup();
    render(<DashboardClient />);
    const headline = async () =>
      (await screen.findAllByText("Est. cost"))
        .map((node) => node.closest(".metric-card"))
        .find(Boolean);

    expect(await headline()).toHaveTextContent("$0.75");
    expect(
      await screen.findByText("50.0%", { selector: ".tool-outcomes strong" }),
    ).toBeVisible();
    const model = await screen.findByRole("combobox", { name: "Model" });
    await user.selectOptions(model, "model-a");
    await waitFor(async () => expect(await headline()).toHaveTextContent("$0.50"));
    expect(
      await screen.findByText("n/a", { selector: ".tool-outcomes strong" }),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Clear the model filter to see conversation-level tool outcomes.",
      ),
    ).toBeVisible();
    expect(screen.queryByRole("table", { name: "Tool outcome coverage" })).toBeNull();
    expect(outcomeQueries.map((query) => query.filters.models)).toEqual([[]]);
  });

  it("keeps an undoable draft across filters and saves it with its baseline ETag", async () => {
    const requests: Array<{ body: DashboardLayoutV1; etag: string | null }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/layout")) {
        if (init?.method === "PUT") {
          requests.push({
            body: JSON.parse(String(init.body)) as DashboardLayoutV1,
            etag: new Headers(init.headers).get("If-Match"),
          });
          return Response.json(requests.at(-1)?.body, {
            headers: { ETag: '"AAAAAAAAAAEArQ90u4jjew"' },
          });
        }
        return Response.json(DEFAULT_DASHBOARD_LAYOUT_V1, {
          headers: { ETag: ETAG },
        });
      }
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      throw new Error("unexpected_test_request");
    });
    const user = userEvent.setup();
    const { container } = render(<DashboardClient />);
    await screen.findByRole("heading", { name: "Activity" });

    await user.click(screen.getByRole("button", { name: "Edit dashboard" }));
    expect(
      screen.getByRole("complementary", { name: "Widget catalog" }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Remove Tools" }));
    expect(container.querySelector('[data-widget-type="tools"]')).toBeNull();
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Project" }),
      PROJECT,
    );
    await waitFor(() =>
      expect(container.querySelector('[data-widget-type="tools"]')).toBeNull(),
    );
    await user.click(screen.getByRole("button", { name: "Undo" }));
    expect(container.querySelector('[data-widget-type="tools"]')).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Redo" }));
    expect(container.querySelector('[data-widget-type="tools"]')).toBeNull();
    for (const storage of [window.localStorage, window.sessionStorage]) {
      const serialized = JSON.stringify({ ...storage });
      expect(serialized).not.toContain("dashboard-layout");
      expect(serialized).not.toContain('"widgets"');
    }
    expect(window.location.href).not.toContain("headline-metrics");
    await user.click(screen.getByRole("button", { name: "Save layout" }));

    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0]?.etag).toBe(ETAG);
    expect(requests[0]?.body.widgets.some((widget) => widget.type === "tools")).toBe(
      false,
    );
    expect(await screen.findByText("Layout saved.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save layout" })).toBeNull();
  });

  it("preserves a conflicting draft and retries only after loading the latest ETag", async () => {
    let gets = 0;
    let puts = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/layout")) {
        if (init?.method === "PUT") {
          puts += 1;
          if (puts === 1)
            return Response.json({ detail: "layout_conflict" }, { status: 412 });
          expect(new Headers(init.headers).get("If-Match")).toBe(
            '"AAAAAAAAAAEArQ90u4jjew"',
          );
          return Response.json(JSON.parse(String(init.body)), {
            headers: { ETag: '"AAAAAAAAAAKceVEjTaNfPw"' },
          });
        }
        gets += 1;
        return Response.json(DEFAULT_DASHBOARD_LAYOUT_V1, {
          headers: {
            ETag: gets === 1 ? ETAG : '"AAAAAAAAAAEArQ90u4jjew"',
          },
        });
      }
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      throw new Error("unexpected_test_request");
    });
    const user = userEvent.setup();
    const { container } = render(<DashboardClient />);
    await screen.findByRole("heading", { name: "Activity" });
    await user.click(screen.getByRole("button", { name: "Edit dashboard" }));
    await user.click(screen.getByRole("button", { name: "Remove Tools" }));
    await user.click(screen.getByRole("button", { name: "Save layout" }));

    expect(
      await screen.findByText(
        "The saved layout changed elsewhere. Your draft is preserved.",
      ),
    ).toBeInTheDocument();
    expect(container.querySelector('[data-widget-type="tools"]')).toBeNull();
    await user.click(
      screen.getByRole("button", { name: "Retry with latest revision" }),
    );
    await waitFor(() => expect(puts).toBe(2));
    expect(await screen.findByText("Layout saved.")).toBeInTheDocument();
  });

  it("preserves the draft after a fixed network save failure", async () => {
    let puts = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/layout")) {
        if (init?.method === "PUT") {
          puts += 1;
          return puts === 1
            ? Response.json(
                { detail: "CANARY_PRIVATE_UPSTREAM_ERROR" },
                { status: 502 },
              )
            : Response.json(JSON.parse(String(init.body)), {
                headers: { ETag: '"AAAAAAAAAAEArQ90u4jjew"' },
              });
        }
        return Response.json(DEFAULT_DASHBOARD_LAYOUT_V1, {
          headers: { ETag: ETAG },
        });
      }
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      throw new Error("unexpected_test_request");
    });
    const user = userEvent.setup();
    const { container } = render(<DashboardClient />);
    await screen.findByRole("heading", { name: "Activity" });
    await user.click(screen.getByRole("button", { name: "Edit dashboard" }));
    await user.click(screen.getByRole("button", { name: "Remove Tools" }));
    await user.click(screen.getByRole("button", { name: "Save layout" }));

    const notice = await screen.findByText(
      "The layout could not be saved. Your draft is preserved.",
    );
    expect(notice).not.toHaveTextContent("CANARY_PRIVATE_UPSTREAM_ERROR");
    expect(container.querySelector('[data-widget-type="tools"]')).toBeNull();
    expect(screen.getByRole("button", { name: "Save layout" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Reload saved layout" })).toBeEnabled();
    await user.click(
      screen.getByRole("button", { name: "Retry with latest revision" }),
    );
    await waitFor(() => expect(puts).toBe(2));
    expect(await screen.findByText("Layout saved.")).toBeInTheDocument();
    expect(container.querySelector('[data-widget-type="tools"]')).toBeNull();
  });

  it("keeps private operational labels out of the shareable URL", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      return Response.json({ contractVersion: 1, items: [], nextCursor: null });
    });
    const user = userEvent.setup();
    render(<DashboardClient />);
    const project = await screen.findByRole("combobox", { name: "Project" });
    await user.selectOptions(project, PROJECT);

    await waitFor(() => expect(project).toHaveValue(PROJECT));
    expect(window.location.search).toBe("?range=30");
    expect(window.location.href).not.toContain(PROJECT);
  });

  it("shows a fixed error without reflecting an upstream canary", async () => {
    const canary = "CANARY_PRIVATE_DRIVER_VALUE";
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      Response.json({ detail: canary }, { status: 500 }),
    );
    render(<DashboardClient />);

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Reporting is temporarily unavailable.");
    expect(alert).not.toHaveTextContent(canary);
  });

  it("exports the exact visible query with the selected privacy profile", async () => {
    const requests: unknown[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/layout")) {
        return Response.json(DEFAULT_DASHBOARD_LAYOUT_V1, {
          headers: { ETag: ETAG },
        });
      }
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      if (url.endsWith("/conversations")) {
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      }
      if (url.endsWith("/export")) {
        requests.push(JSON.parse(String(init?.body)));
        return new Response("<!doctype html><title>Offline</title>", {
          headers: { "Content-Type": "text/html" },
        });
      }
      throw new Error("unexpected_test_request");
    });
    const createObjectURL = vi.fn(() => "blob:offline-export");
    const revokeObjectURL = vi.fn();
    vi.stubGlobal("URL", { createObjectURL, revokeObjectURL });
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);
    const user = userEvent.setup();
    render(<DashboardClient />);

    const project = await screen.findByRole("combobox", { name: "Project" });
    await user.selectOptions(project, PROJECT);
    await user.click(screen.getByRole("button", { name: "Edit dashboard" }));
    await user.click(screen.getByRole("button", { name: "Remove Tools" }));
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Offline export profile" }),
      "share-safe",
    );
    await user.click(screen.getByRole("button", { name: "Export offline" }));
    expect(requests).toHaveLength(0);
    const dialog = screen.getByRole("dialog", { name: "Review offline snapshot" });
    expect(dialog).toHaveTextContent("Share-safe");
    expect(dialog).toHaveTextContent("dark");
    expect(dialog).toHaveTextContent(
      `${DEFAULT_DASHBOARD_LAYOUT_V1.widgets.length - 1} visible widgets`,
    );
    expect(dialog).toHaveTextContent("1 active filters");
    expect(dialog).not.toHaveTextContent(PROJECT);
    await user.click(screen.getByRole("button", { name: "Download snapshot" }));

    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0]).toMatchObject({
      layout: {
        widgets: expect.not.arrayContaining([
          expect.objectContaining({ type: "tools" }),
        ]),
      },
      query: {
        filters: { machines: [], models: [], projects: [PROJECT], providers: [] },
        profile: "share-safe",
        version: 1,
      },
      theme: "dark",
      version: 1,
    });
    expect(window.location.href).not.toContain(PROJECT);
    expect(createObjectURL).toHaveBeenCalledOnce();
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:offline-export");
    expect(click).toHaveBeenCalledOnce();
  });

  it("cancels a frozen export preview without making an export request", async () => {
    let exports = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/layout"))
        return Response.json(DEFAULT_DASHBOARD_LAYOUT_V1, {
          headers: { ETag: ETAG },
        });
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      if (url.endsWith("/export")) {
        exports += 1;
        return new Response("offline");
      }
      throw new Error("unexpected_test_request");
    });
    const user = userEvent.setup();
    render(<DashboardClient />);
    const exportButton = await screen.findByRole("button", {
      name: "Export offline",
    });
    await waitFor(() => expect(exportButton).toBeEnabled());
    await user.click(exportButton);
    await user.keyboard("{Escape}");

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(exports).toBe(0);
    expect(exportButton).toHaveFocus();
  });

  it("aborts an in-flight download and closes its private preview", async () => {
    let exports = 0;
    let aborted = false;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/layout"))
        return Response.json(DEFAULT_DASHBOARD_LAYOUT_V1, {
          headers: { ETag: ETAG },
        });
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      if (url.endsWith("/export")) {
        exports += 1;
        return new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => {
            aborted = true;
            reject(new DOMException("aborted", "AbortError"));
          });
        });
      }
      throw new Error("unexpected_test_request");
    });
    const user = userEvent.setup();
    render(<DashboardClient />);
    const exportButton = await screen.findByRole("button", {
      name: "Export offline",
    });
    await waitFor(() => expect(exportButton).toBeEnabled());
    await user.click(exportButton);
    await user.click(screen.getByRole("button", { name: "Download snapshot" }));
    await waitFor(() => expect(exports).toBe(1));
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(aborted).toBe(true);
    expect(screen.queryByText("Offline export failed.")).toBeNull();
  });

  it("keeps a failed snapshot accessible and retries the identical envelope", async () => {
    const requests: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/layout"))
        return Response.json(DEFAULT_DASHBOARD_LAYOUT_V1, {
          headers: { ETag: ETAG },
        });
      if (url.endsWith("/dashboard")) return Response.json(dataset());
      if (url.endsWith("/conversations"))
        return Response.json({ contractVersion: 1, items: [], nextCursor: null });
      if (url.endsWith("/export")) {
        requests.push(String(init?.body));
        if (requests.length === 1) {
          return Response.json(
            { detail: "PRIVATE_UPSTREAM_EXPORT_CANARY" },
            { status: 503 },
          );
        }
        return new Response("<!doctype html><title>Offline</title>", {
          headers: { "Content-Type": "text/html" },
        });
      }
      throw new Error("unexpected_test_request");
    });
    vi.stubGlobal("URL", {
      createObjectURL: vi.fn(() => "blob:offline-export"),
      revokeObjectURL: vi.fn(),
    });
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    const user = userEvent.setup();
    render(<DashboardClient />);
    const exportButton = await screen.findByRole("button", {
      name: "Export offline",
    });
    await waitFor(() => expect(exportButton).toBeEnabled());
    await user.click(exportButton);
    await user.click(screen.getByRole("button", { name: "Download snapshot" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Reporting is temporarily unavailable.");
    expect(alert).not.toHaveTextContent("PRIVATE_UPSTREAM_EXPORT_CANARY");
    expect(alert).toHaveFocus();
    expect(screen.getByRole("dialog")).toContainElement(alert);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await user.click(exportButton);
    const reopened = screen.getByRole("dialog", {
      name: "Review offline snapshot",
    });
    expect(within(reopened).queryByRole("alert")).toBeNull();
    expect(
      within(reopened).getByRole("button", { name: "Download snapshot" }),
    ).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "Download snapshot" }));

    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[1]).toBe(requests[0]);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });
});
