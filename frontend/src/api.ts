import type { PlanRequest, PlanResponse } from "./types";

export async function planMigration(req: PlanRequest): Promise<PlanResponse> {
  const r = await fetch("/api/plan", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(req),
  });
  if (!r.ok) {
    const detail = await r.text().catch(() => r.statusText);
    throw new Error(detail || `HTTP ${r.status}`);
  }
  return r.json();
}
