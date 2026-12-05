import { cookies } from "next/headers";

import { proxyBudgetSummary } from "../../../../server/reporting";
import { sessionCookieName } from "../../../../server/session";

export async function POST(request: Request) {
  const store = await cookies();
  return proxyBudgetSummary(request, store.get(sessionCookieName())?.value);
}
