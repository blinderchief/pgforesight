# Foresight

**Predict what your Postgres migration does — before you run it.**

Paste a `.sql` migration. it tells you:

- which **lock mode** each statement takes,
- whether **reads or writes** will be blocked,
- how long the lock is held, given the **actual size** of the live table,
- which **services** are currently sending traffic to the affected tables,
- whether the operation is **reversible**,
- and a concrete **safer rewrite** for every well-known footgun.

It runs locally as a CLI, in CI as a gate, or in a browser as a one-page web app.

---

## What problem this solves

Schema migrations are the largest single source of self-inflicted production incidents at most SaaS companies. The SQL is short:

```sql
ALTER TABLE orders ALTER COLUMN status SET NOT NULL;
```

…but the consequence is not. That one line takes an `ACCESS EXCLUSIVE` lock, holds it while it scans every row of `orders`, and during that window every read and write against the table queues up. On a 100M-row table you've just stalled the site for minutes.

This knowledge currently lives in tribal lore, blog posts, and senior engineers' heads. Foresight encodes it as a knowledge base + live introspection, so the dangerous SQL gets caught in the editor, in the CLI, or in CI — not in pager-duty.

## What it looks like

CLI (no DB needed):

```
$ foresight plan migrations/0042_add_index.sql
⚠ Overall risk: HIGH    (static analysis — no DB connection)

#1  ⚠ HIGH   set_not_null  on  orders
    Lock mode  ACCESS EXCLUSIVE
       Blocks  ✗ reads    ✗ writes
   Reversible  yes
    → Use the CHECK + VALIDATE pattern
      VALIDATE CONSTRAINT takes only SHARE UPDATE EXCLUSIVE — does not block
      reads or writes. The final SET NOT NULL is then a brief metadata flip
      because the check has already proved no NULLs exist.

      ALTER TABLE orders ADD CONSTRAINT orders_status_not_null
        CHECK (status IS NOT NULL) NOT VALID;
      ALTER TABLE orders VALIDATE CONSTRAINT orders_status_not_null;
      ALTER TABLE orders ALTER COLUMN status SET NOT NULL;
```

Web UI: paste SQL on the left, see a structured plan on the right with severity badges, lock-mode pills, suggested rewrites, and (optionally) a Claude-grounded plain-English review.

---

## How it works

Foresight is built around a **structural world model** of Postgres DDL. The pipeline:

```
   migration.sql
        │
        ▼
   ┌────────────────────────┐
   │ 1. Parser              │   sqlglot AST → typed `MigrationOp`
   │   (foresight/parser)   │   (CREATE_INDEX, ADD_COLUMN_NOT_NULL, …)
   └─────────────┬──────────┘
                 │
                 ▼
   ┌────────────────────────┐    ┌──────────────────────────────┐
   │ 2. Live introspection  │ ←─▶│ Postgres (read-only):        │
   │   (connectors/postgres)│    │  pg_class, pg_indexes,       │
   │                        │    │  pg_stat_statements,         │
   │   + Data graph build   │    │  pg_stat_activity            │
   │   (state/data_graph)   │    └──────────────────────────────┘
   └─────────────┬──────────┘
                 │   table → queries → application_name
                 ▼
   ┌────────────────────────┐
   │ 3. World model         │   The novel piece.
   │   (world_model)        │   Three knowledge sources:
   │                        │
   │   a. Lock matrix       │     PG conflict matrix encoded as data.
   │   b. Op profiles       │     For each MigrationOp kind: lock mode,
   │                        │     scans-table?, rewrites-table?,
   │                        │     reversible?, plain-English notes.
   │   c. Duration model    │     Linear estimators in table size,
   │                        │     calibrated to commodity hardware.
   │                        │
   │   → Prediction         │     severity, blocks_reads/writes,
   │                        │     p50/p95 lock seconds, blast radius,
   │                        │     warnings, rewrite suggestions
   └─────────────┬──────────┘
                 │
                 ▼
   ┌────────────────────────┐
   │ 4. Planner             │   Rolls up per-op predictions →
   │   (planner)            │   single MigrationPlan with overall
   │                        │   severity. Stateless function.
   └─────────────┬──────────┘
                 │
        ┌────────┴────────┐
        ▼                 ▼
  ┌──────────┐      ┌─────────────────┐
  │ Renderer │      │ LLM explainer   │   Claude Haiku 4.5 by default,
  │ (Rich /  │      │ (explainer)     │   with strict no-invent-numbers
  │  JSON)   │      │                 │   prompt. Falls back to a
  └─────┬────┘      └────────┬────────┘   deterministic template if no
        │                    │            ANTHROPIC_API_KEY is set.
        │                    │
        ▼                    ▼
   CLI / API response / Web UI
```

### The four moving parts of the world model

The interesting pieces all live under [`backend/foresight/world_model/`](backend/foresight/world_model/):

1. **Lock matrix** ([`lock_matrix.py`](backend/foresight/world_model/lock_matrix.py)) — Postgres has 8 table-level lock modes and a precise compatibility matrix saying which conflict with which. We encode the matrix as a `dict[LockMode, frozenset[LockMode]]` so `blocks(mode) → (blocks_reads, blocks_writes)` is one lookup.
2. **Operation profiles** (same file, `_PROFILES`) — for each of the 22 supported operation kinds, a hand-curated `OpProfile`: which lock it acquires, whether it scans the table, whether it rewrites the table, whether it's reversible, plus a one-line note. Sourced from PostgreSQL 12–16 docs and the `tablecmds.c` source. Adding a new op = one entry here.
3. **Duration estimators** ([`structural.py`](backend/foresight/world_model/structural.py)) — order-of-magnitude linear models in table bytes: `~50 MB/s` for table rewrite, `~150 MB/s` for table scan, `~30 MB/s` for index build. p95 = 3× p50 to account for IO contention. Deliberately pessimistic.
4. **Severity rules** (same file, `_severity()`) — combines (op shape, lock impact, duration, destructiveness) into one of `safe / low / medium / high / critical`. Some ops have a baseline severity that doesn't depend on stats (e.g. `ADD COLUMN ... NOT NULL` is always at least `CRITICAL` on a non-empty table because it cannot succeed without a default).

### Why the data-graph step matters

If you give Foresight a DSN, it queries `pg_stat_activity.application_name` to find out which services are sending queries to the affected tables, and `pg_stat_statements` to find the top queries against them. That turns a generic "this will block writes" warning into:

> Blocks writes on `orders`. `checkout-svc` and `inventory-svc` are currently sending ~340 queries/min to this table.

That blast-radius mapping is a real differentiator — the static-analysis competitors can't see it because they don't talk to a live DB.

### What's the path to the *learned* world model?

The MVP shipped here is the **structural** layer. The PRD describes a learned layer on top: a JEPA-style predictor trained on (state, action, next-state) tuples mined from a customer's git history + telemetry, predicting calibrated probabilities of latency / error-rate / blast-radius shift. The structural layer is exactly the foundation that learned model will sit on.

For now: rule-based, transparent, fully unit-tested.

---

## Competitive landscape

Be honest: this category exists. Here's how Foresight compares to what's already shipping.

| Tool | What it does | What it doesn't | License |
|---|---|---|---|
| **[squawk](https://github.com/sbdchd/squawk)** | The OG. Rust-based PG migration linter. Rule-based, fast, well-known. VS Code extension, GitHub bot, pre-commit hook. | Static only. No live DB introspection. No blast-radius mapping. No table-size-aware estimates. | MIT |
| **[pgfence](https://pgfence.com/)** | Closest direct competitor (2025). Lock-mode mapping, ORM transpilation (Prisma/TypeORM/Knex/Drizzle/Sequelize), 4 risk levels, VS Code extension, GitHub Action. Has DB-size-aware risk via stats-snapshot file. Verifies predictions in a Docker postgres. | Snapshot-based, not live introspection. No service-blast-radius mapping (`application_name` join). No long-running-transaction warning. Closed-source governance layer (paid). | Free CLI / paid governance |
| **[doctolib/safe-pg-migrations](https://github.com/doctolib/safe-pg-migrations)** | Rails-only. Patches the migration runner at runtime to enforce safe patterns (e.g. forces `CONCURRENTLY`, sets lock_timeout). | Rails-only. Doesn't predict — enforces. Doesn't tell you the risk; just refuses. | MIT |
| **[fatkodima/online_migrations](https://github.com/fatkodima/online_migrations)** | Rails-only. Code helpers for the safe expand-contract patterns (renames, type changes, backfills). | Rails-only. Authoring helper, not a predictor. | MIT |
| **[pganalyze](https://pganalyze.com/)** | Postgres observability. Index advisor, slow query analysis. Has some migration-related guidance. | Doesn't predict consequences of a proposed migration before it runs. Different product category. | Commercial |
| **Foresight (this repo)** | Live DB introspection. Service-blast-radius via `application_name` × `pg_stat_statements`. Long-running-transaction warning ("this will queue behind a 300s txn"). FastAPI + web UI in addition to CLI/CI. Architected for a learned world-model layer next. | MVP. Postgres-only. No ORM transpilation yet. No VS Code extension yet. No PR-bot integration yet. Naming clashes with foresight.ai (rename before shipping). | Apache-2.0 |

**Honest take:** the static-analysis problem is well-trodden. The wedge that hasn't been won yet is **live, service-aware blast-radius prediction** — which is what we lean into. The longer-term wedge is the **learned model** layer (none of the above are doing it).

---

## Repo layout

```
foresight/
├── backend/                  Python 3.11+, managed with uv
│   ├── foresight/
│   │   ├── parser/           SQL → typed ops (sqlglot)
│   │   ├── connectors/       Read-only Postgres introspection (psycopg)
│   │   ├── state/            Data graph (table → queries → services)
│   │   ├── world_model/      Lock matrix + structural predictor
│   │   ├── planner/          Per-op prediction + rollup
│   │   ├── explainer/        Claude-grounded review (template fallback)
│   │   ├── render/           Rich terminal + JSON
│   │   ├── api.py            FastAPI server (POST /api/plan)
│   │   └── cli.py            Typer entry point
│   ├── tests/                48 tests
│   ├── docker/               seed.sql for the demo Postgres
│   ├── docker-compose.yml
│   ├── examples/migrations/  one .sql per common pattern
│   └── pyproject.toml        uv-managed
└── frontend/                 Vite + React 19 + TypeScript + Tailwind v4
    ├── src/
    │   ├── App.tsx           single-page UI
    │   ├── api.ts            calls /api/plan
    │   ├── types.ts          mirrors backend response models
    │   └── styles.css
    └── package.json
```

---

## Setup

### Prerequisites

- Python 3.11+ (3.14 tested)
- [uv](https://docs.astral.sh/uv/) for the backend (`brew install uv` or `pipx install uv`)
- Node 20+ and pnpm for the frontend (`brew install node pnpm`)
- (Optional) Docker, for the live-DB demo

> **Path warning.** Vite cannot serve from a directory whose path contains `#`. If your repo lives at e.g. `/Users/you/Building#1/foresight`, the Vite dev server and `vite build` will fail. **Move the project to a path with no `#`** before running the frontend.

### Backend — install + test + run

```sh
cd backend
uv sync                                  # install deps + create venv
uv run python -m pytest -q               # 48 tests
uv run foresight plan examples/migrations/03_set_not_null.sql
uv run foresight-api                     # http://127.0.0.1:8787
```

API docs land at <http://127.0.0.1:8787/api/docs> (FastAPI's auto-generated Swagger UI).

### Frontend — install + dev

```sh
cd frontend
pnpm install
pnpm dev                                 # http://127.0.0.1:5173
```

The dev server proxies `/api/*` to the backend at `127.0.0.1:8787`. Run both processes side by side.

### One-liner: live demo against a real Postgres

```sh
cd backend
docker compose up -d                     # PG16 + pg_stat_statements + 3-service synthetic load
uv run foresight plan examples/migrations/03_set_not_null.sql \
  --dsn postgresql://foresight:foresight@localhost:55432/shop
```

With a live DB you'll see real lock-duration estimates based on actual table size, plus the list of `application_name`s currently hitting `orders`.

---

## Use it in CI

The CLI exits non-zero when severity hits a threshold:

```yaml
# .github/workflows/migrations.yml
- run: |
    pip install uv
    cd backend && uv sync
    for f in $(git diff --name-only origin/main -- '*.sql'); do
      uv run foresight plan "$f" \
        --dsn $STAGING_DSN \
        --fail-on high \
        --json > "$f.foresight.json"
    done
```

`--json` output is also what the API and the web UI consume — same shape everywhere.

---

## Tooling choices (and why)

A short tour of why each tool is in the stack and what alternatives we considered:

| Layer | Choice | Why over alternatives |
|---|---|---|
| Python deps + venv | **uv** | 10–100× faster than pip; lockfile by default; replaces pip + pip-tools + pyenv. The current default for new Python projects in 2026. |
| SQL parsing | **sqlglot** | Pure Python, no C deps, multi-dialect, very active. Handles 90%+ of Postgres DDL and falls back gracefully on the rest. **Alternative:** [pglast](https://github.com/lelit/pglast) wraps `libpg_query` (PG's actual parser) — strictly more accurate, but C extension and PG-version-specific. Worth swapping in once we want 100% PG fidelity. |
| HTTP API | **FastAPI + uvicorn** | Pydantic-typed request/response, auto OpenAPI docs, async-ready. **Alternative:** Litestar (similar, smaller community). |
| DB driver | **psycopg 3** | Modern async-capable Postgres driver. Replaces psycopg2. |
| LLM explainer | **Anthropic Claude Haiku 4.5** | Cheap + fast for short structured-input → short prose tasks. Easy to override via `FORESIGHT_MODEL` env. |
| Frontend bundler | **Vite 6** | Sub-second cold start, ESM-native, best React DX in 2026. |
| Frontend framework | **React 19** | Stable concurrent mode, server components if/when we want them. |
| CSS | **Tailwind v4** (`@tailwindcss/vite`) | New v4 engine is built in Rust, no PostCSS plugin chain, ~10× faster than v3. |
| Type checking | **TypeScript strict** | Standard. |
| CLI | **Typer + Rich** | Typer for argparse-by-types, Rich for the boxed/colored terminal output. |
| Testing | **pytest** + **fastapi.testclient** | 48 tests, all in-process, full run in 0.3s. |

**Things we deliberately did *not* add:**

- ORM. The backend talks to one read-only connection with hand-written SQL. ORMs hurt more than they help here.
- Redis / queues. Single-shot stateless requests. No need.
- Auth on the API. MVP runs locally. CORS is restricted to `localhost:5173` by default; before exposing publicly, add an auth middleware and tighten origins.
- Frontend state library (Zustand/Redux/etc). Local component state is enough for one page.

---

## Roadmap (next 90 days, in order)

1. **pglast option.** Wrap libpg_query as a parser backend behind the same `MigrationOp` interface. Use it where available, fall back to sqlglot.
2. **PR-bot integration.** GitHub Action that posts the plan as a PR comment, blocks merge above a configurable severity.
3. **Live verification mode.** After predicting, optionally run the migration against an ephemeral Docker Postgres seeded from a stats snapshot — confirm the prediction was right, build a calibration curve.
4. **VS Code extension.** Inline diagnostics on `.sql` files. Same engine.
5. **Begin the learned model.** Per-customer fine-tune of a small predictor on top of (s, a, s') tuples mined from their git history + telemetry. The architecture for this is sketched in the original PRD.

---

## License

Apache-2.0.
