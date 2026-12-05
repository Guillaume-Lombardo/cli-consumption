// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { BudgetPanel } from "./budget-panel";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("retains both statuses while the collector is busy and updates on the next poll", async () => {
  vi.useFakeTimers();
  const fetchMock = vi
    .spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json({ calendar: "exceeded", quota: "warning" }))
    .mockResolvedValueOnce(Response.json({ detail: "reporting_busy" }, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ calendar: "ok", quota: "disabled" }));
  const onSessionExpired = vi.fn();

  await act(async () => {
    render(<BudgetPanel onSessionExpired={onSessionExpired} />);
  });
  expect(screen.getByRole("status")).toHaveTextContent("Calendar usageExceeded");
  expect(screen.getByRole("status")).toHaveTextContent("Observed quotaWarning");

  await act(() => vi.advanceTimersByTimeAsync(60_000));
  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("status")).toHaveTextContent("Calendar usageExceeded");
  expect(screen.getByRole("status")).toHaveTextContent("Observed quotaWarning");
  expect(onSessionExpired).not.toHaveBeenCalled();

  await act(() => vi.advanceTimersByTimeAsync(60_000));
  expect(screen.getByRole("status")).toHaveTextContent("Calendar usageWithin budget");
  expect(screen.getByRole("status")).toHaveTextContent("Observed quotaDisabled");
});
