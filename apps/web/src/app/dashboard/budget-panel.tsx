"use client";

import { useEffect, useState } from "react";

import {
  type BudgetStatus,
  type BudgetSummary,
  isBudgetStatus,
} from "../../lib/budget-summary";

const REFRESH_MS = 60_000;
const UNAVAILABLE: BudgetSummary = { calendar: "unavailable", quota: "unavailable" };
const LABELS: Record<BudgetStatus, string> = {
  disabled: "Disabled",
  unavailable: "n/a",
  ok: "Within budget",
  warning: "Warning",
  exceeded: "Exceeded",
};

function Status({ label, status }: { label: string; status: BudgetStatus }) {
  return (
    <div>
      <dt>{label}</dt>
      <dd
        className={
          status === "warning" || status === "exceeded" ? "budget-alert" : undefined
        }
      >
        {LABELS[status]}
      </dd>
    </div>
  );
}

export function BudgetPanel({ onSessionExpired }: { onSessionExpired: () => void }) {
  const [summary, setSummary] = useState<BudgetSummary | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let timer: ReturnType<typeof setTimeout>;

    async function refresh() {
      try {
        const response = await fetch("/api/reporting/budgets", {
          cache: "no-store",
          method: "POST",
          signal,
        });
        if (signal.aborted) return;
        if (response.status === 401) {
          onSessionExpired();
          return;
        }
        if (
          response.status === 503 &&
          (await response.json())?.detail === "reporting_busy"
        ) {
          if (!signal.aborted) setSummary((previous) => previous ?? UNAVAILABLE);
        } else {
          if (!response.ok) throw new Error("Budget status unavailable");
          const { calendar, quota } = (await response.json()) as Partial<BudgetSummary>;
          if (!isBudgetStatus(calendar) || !isBudgetStatus(quota)) {
            throw new Error("Budget status unavailable");
          }
          if (!signal.aborted) setSummary({ calendar, quota });
        }
      } catch {
        if (!signal.aborted) setSummary(UNAVAILABLE);
      }
      if (!signal.aborted) timer = setTimeout(() => void refresh(), REFRESH_MS);
    }

    void refresh();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [onSessionExpired]);

  return (
    <section className="panel budget-panel" aria-labelledby="budget-title">
      <div className="panel-head">
        <h2 id="budget-title">Budgets</h2>
        <p>Current collector status</p>
      </div>
      <div role="status">
        {summary ? (
          <dl className="budget-statuses">
            <Status label="Calendar usage" status={summary.calendar} />
            <Status label="Observed quota" status={summary.quota} />
          </dl>
        ) : (
          <p>Loading budget status…</p>
        )}
      </div>
      <footer>
        Dashboard dates and filters do not affect these statuses. Calendar budgets use
        recorded usage and estimated USD at public API list prices. Observed quota can
        include activity outside the collector. These figures cannot establish a bill,
        payment, balance or plan limit.
      </footer>
    </section>
  );
}
