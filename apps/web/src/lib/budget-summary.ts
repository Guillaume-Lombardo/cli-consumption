// The persistent dashboard keeps this contract separate from reporting datasets.
export type BudgetStatus = "disabled" | "unavailable" | "ok" | "warning" | "exceeded";

export interface BudgetSummary {
  calendar: BudgetStatus;
  quota: BudgetStatus;
}

export function isBudgetStatus(value: unknown): value is BudgetStatus {
  return (
    value === "disabled" ||
    value === "unavailable" ||
    value === "ok" ||
    value === "warning" ||
    value === "exceeded"
  );
}
