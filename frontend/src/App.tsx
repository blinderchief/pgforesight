import { useState } from "react";
import { planMigration } from "./api";
import type { PlanResponse, Prediction, Severity } from "./types";

const SAMPLE = `-- Try it: classic foot-gun
ALTER TABLE orders ALTER COLUMN status SET NOT NULL;`;

const SEVERITY_STYLES: Record<Severity, { bg: string; text: string; ring: string; label: string }> = {
  safe: { bg: "bg-emerald-500/10", text: "text-emerald-300", ring: "ring-emerald-500/30", label: "SAFE" },
  low: { bg: "bg-emerald-500/10", text: "text-emerald-300", ring: "ring-emerald-500/30", label: "LOW" },
  medium: { bg: "bg-amber-500/10", text: "text-amber-300", ring: "ring-amber-500/30", label: "MEDIUM" },
  high: { bg: "bg-orange-500/10", text: "text-orange-300", ring: "ring-orange-500/40", label: "HIGH" },
  critical: { bg: "bg-rose-500/10", text: "text-rose-300", ring: "ring-rose-500/40", label: "CRITICAL" },
};

function fmtSeconds(s: number): string {
  if (s < 1) return `${Math.round(s * 1000)}ms`;
  if (s < 60) return `${s.toFixed(1)}s`;
  if (s < 3600) return `${(s / 60).toFixed(1)}m`;
  return `${(s / 3600).toFixed(1)}h`;
}

function fmtBytes(b: number): string {
  if (!b) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let v = b;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toFixed(1)} ${units[i]}`;
}

function SeverityBadge({ severity }: { severity: Severity }) {
  const s = SEVERITY_STYLES[severity];
  return (
    <span
      className={`inline-flex items-center px-2.5 py-0.5 rounded-md text-xs font-bold ring-1 ${s.bg} ${s.text} ${s.ring}`}
    >
      {s.label}
    </span>
  );
}

function BlocksPill({ label, blocked }: { label: string; blocked: boolean }) {
  return (
    <span
      className={`inline-flex items-center gap-1 text-xs px-2 py-0.5 rounded ${
        blocked ? "bg-rose-500/15 text-rose-300" : "bg-zinc-800 text-zinc-400"
      }`}
    >
      {blocked ? "✗" : "✓"} {label} {blocked ? "blocked" : "ok"}
    </span>
  );
}

function PredictionCard({ p, idx }: { p: Prediction; idx: number }) {
  const s = SEVERITY_STYLES[p.severity];
  return (
    <div className={`rounded-lg ring-1 ${s.ring} bg-zinc-900/60 overflow-hidden`}>
      <div className="px-4 py-3 flex items-center gap-3 border-b border-zinc-800">
        <span className="text-zinc-500 text-sm">#{idx + 1}</span>
        <SeverityBadge severity={p.severity} />
        <span className="font-mono text-sm text-zinc-200">{p.kind}</span>
        <span className="text-zinc-500 text-sm">on</span>
        <span className="font-mono text-sm text-cyan-300">{p.table ?? "—"}</span>
        <span className="ml-auto text-xs text-zinc-500">
          confidence: <span className={`font-medium ${p.confidence === "high" ? "text-emerald-300" : p.confidence === "medium" ? "text-amber-300" : "text-zinc-500"}`}>{p.confidence}</span>
        </span>
      </div>

      <div className="px-4 py-3 grid grid-cols-2 gap-x-6 gap-y-2 text-sm">
        <Field label="Lock mode" value={<span className="font-semibold">{p.lock_mode}</span>} />
        <Field
          label="Blocks"
          value={
            <div className="flex gap-1.5">
              <BlocksPill label="reads" blocked={p.blocks_reads} />
              <BlocksPill label="writes" blocked={p.blocks_writes} />
            </div>
          }
        />
        <Field
          label="Est. lock duration"
          value={
            <span>
              p50 <span className="font-semibold">{fmtSeconds(p.estimated_lock_seconds_p50)}</span>{" "}
              <span className="text-zinc-500 mx-1">·</span> p95{" "}
              <span className="font-semibold">{fmtSeconds(p.estimated_lock_seconds_p95)}</span>
            </span>
          }
        />
        <Field
          label="Reversible"
          value={p.reversible ? <span className="text-emerald-300">yes</span> : <span className="text-rose-300">no</span>}
        />
        <Field label="Rewrites table" value={p.rewrites_table ? <span className="text-rose-300">yes</span> : "no"} />
        {p.estimated_rows > 0 && (
          <Field
            label="Table"
            value={
              <span>
                ~{p.estimated_rows.toLocaleString()} rows · {fmtBytes(p.table_size_bytes)}
              </span>
            }
          />
        )}
        {p.affected_services.length > 0 && (
          <Field label="Services touching table" value={p.affected_services.join(", ")} />
        )}
      </div>

      {p.notes && (
        <div className="px-4 pb-3 text-sm text-zinc-400 italic">{p.notes}</div>
      )}

      {p.warnings.length > 0 && (
        <div className="px-4 pb-3 space-y-1">
          {p.warnings.map((w, i) => (
            <div key={i} className="text-sm text-amber-300 flex gap-2">
              <span>⚠</span>
              <span>{w}</span>
            </div>
          ))}
        </div>
      )}

      {p.suggestions.length > 0 && (
        <div className="border-t border-zinc-800 bg-zinc-950/40 px-4 py-3 space-y-3">
          {p.suggestions.map((sug, i) => (
            <div key={i}>
              <div className="text-sm font-bold text-emerald-300">→ {sug.headline}</div>
              <div className="text-sm text-zinc-300 mt-0.5">{sug.rationale}</div>
              {sug.rewritten_sql && (
                <pre className="mt-2 p-3 rounded bg-zinc-950 text-zinc-300 font-mono-tight overflow-x-auto whitespace-pre">
                  {sug.rewritten_sql}
                </pre>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function Field({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="flex gap-3">
      <div className="text-zinc-500 w-44 shrink-0">{label}</div>
      <div className="text-zinc-200">{value}</div>
    </div>
  );
}

function OverallBanner({ plan }: { plan: PlanResponse }) {
  const s = SEVERITY_STYLES[plan.overall_severity];
  return (
    <div className={`rounded-lg ring-1 ${s.ring} ${s.bg} px-4 py-3 flex items-center gap-3`}>
      <SeverityBadge severity={plan.overall_severity} />
      <span className="text-zinc-300 text-sm">
        Overall risk:{" "}
        <span className={`font-semibold ${s.text}`}>{plan.overall_severity.toUpperCase()}</span>
      </span>
      {!plan.db_connected && (
        <span className="text-xs text-zinc-500 italic">static analysis · no DB connection</span>
      )}
      {plan.services_in_blast_radius.length > 0 && (
        <span className="text-xs text-zinc-400 ml-auto">
          Blast radius: {plan.services_in_blast_radius.join(", ")}
        </span>
      )}
    </div>
  );
}

export default function App() {
  const [sql, setSql] = useState(SAMPLE);
  const [dsn, setDsn] = useState("");
  const [explain, setExplain] = useState(true);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [plan, setPlan] = useState<PlanResponse | null>(null);

  async function onPlan() {
    setError(null);
    setLoading(true);
    try {
      const result = await planMigration({
        sql,
        dsn: dsn.trim() || undefined,
        explain,
      });
      setPlan(result);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="min-h-screen bg-zinc-950">
      <header className="border-b border-zinc-800">
        <div className="max-w-6xl mx-auto px-6 py-4 flex items-center justify-between">
          <div>
            <div className="font-bold text-lg">Foresight</div>
            <div className="text-xs text-zinc-500">
              Predict what your Postgres migration does — before you run it.
            </div>
          </div>
          <a
            href="/api/docs"
            className="text-xs text-zinc-500 hover:text-zinc-300"
            target="_blank"
            rel="noreferrer"
          >
            API docs ↗
          </a>
        </div>
      </header>

      <main className="max-w-6xl mx-auto px-6 py-6 grid grid-cols-1 lg:grid-cols-2 gap-6">
        <section className="space-y-4">
          <div>
            <label className="text-xs uppercase tracking-wide text-zinc-500">Migration SQL</label>
            <textarea
              className="mt-1 w-full h-72 p-3 rounded-lg bg-zinc-900 ring-1 ring-zinc-800 focus:ring-cyan-500/40 focus:outline-none font-mono-tight"
              value={sql}
              onChange={(e) => setSql(e.target.value)}
              spellCheck={false}
            />
          </div>

          <div>
            <label className="text-xs uppercase tracking-wide text-zinc-500">
              Postgres DSN <span className="lowercase text-zinc-600">(optional, read-only, never persisted)</span>
            </label>
            <input
              className="mt-1 w-full p-2.5 rounded-lg bg-zinc-900 ring-1 ring-zinc-800 focus:ring-cyan-500/40 focus:outline-none font-mono-tight"
              placeholder="postgresql://user:pass@host:port/db"
              value={dsn}
              onChange={(e) => setDsn(e.target.value)}
              spellCheck={false}
            />
          </div>

          <div className="flex items-center gap-3">
            <label className="flex items-center gap-2 text-sm text-zinc-300">
              <input
                type="checkbox"
                checked={explain}
                onChange={(e) => setExplain(e.target.checked)}
                className="accent-cyan-500"
              />
              Plain-English review
            </label>
            <button
              className="ml-auto px-4 py-2 rounded-md bg-cyan-500 text-zinc-950 font-semibold disabled:opacity-50 hover:bg-cyan-400 transition"
              onClick={onPlan}
              disabled={loading || !sql.trim()}
            >
              {loading ? "Predicting…" : "Plan migration"}
            </button>
          </div>

          {error && (
            <div className="p-3 rounded-lg bg-rose-500/10 ring-1 ring-rose-500/30 text-rose-300 text-sm">
              {error}
            </div>
          )}

          <div className="text-xs text-zinc-500 leading-relaxed">
            Try one of: <button className="underline" onClick={() => setSql("CREATE INDEX orders_status_idx ON orders(status);")}>blocking CREATE INDEX</button>,{" "}
            <button className="underline" onClick={() => setSql("ALTER TABLE orders DROP COLUMN status;")}>DROP COLUMN</button>,{" "}
            <button className="underline" onClick={() => setSql("ALTER TABLE orders ADD COLUMN region text NOT NULL;")}>NOT NULL without default</button>.
          </div>
        </section>

        <section className="space-y-4">
          {!plan && !loading && (
            <div className="h-full min-h-72 flex items-center justify-center text-zinc-600 text-sm border border-dashed border-zinc-800 rounded-lg">
              Run a plan to see predicted lock mode, blast radius, and safer rewrites.
            </div>
          )}

          {plan && (
            <>
              <OverallBanner plan={plan} />
              {plan.operations.map((p, i) => (
                <PredictionCard key={i} p={p} idx={i} />
              ))}
              {plan.explanation && (
                <div className="rounded-lg ring-1 ring-cyan-500/30 bg-cyan-500/5 p-4">
                  <div className="text-xs uppercase tracking-wide text-cyan-300 mb-2">
                    Plain-English review
                  </div>
                  <div className="text-sm text-zinc-200 whitespace-pre-wrap">{plan.explanation}</div>
                </div>
              )}
            </>
          )}
        </section>
      </main>

      <footer className="border-t border-zinc-800 mt-8">
        <div className="max-w-6xl mx-auto px-6 py-4 text-xs text-zinc-500">
          Foresight · structural world-model for Postgres migrations · MVP
        </div>
      </footer>
    </div>
  );
}
