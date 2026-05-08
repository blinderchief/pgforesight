"""HTTP API for Foresight.

Single endpoint surface — POST /api/plan — that wraps the planner so the
frontend (or any other client) can paste SQL and get back the structured
prediction. Designed to be safe to expose:

  - Read-only. Never opens write transactions.
  - DSN, when supplied, is used per-request and never persisted.
  - SQL is parsed locally; nothing executed against the connected DB.

Run with: `uv run foresight-api` (or `uvicorn foresight.api:app --reload`).
"""

from __future__ import annotations

import os
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from foresight.explainer import explain_plan
from foresight.planner import plan_migration
from foresight.world_model.structural import Confidence, Severity

app = FastAPI(
    title="Foresight",
    version="0.1.0",
    description="Consequence-aware planner for Postgres migrations.",
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
)

# CORS for local frontend dev (Vite default port). Tight in prod via env.
_allowed = os.environ.get("FORESIGHT_CORS_ORIGINS", "http://localhost:5173").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in _allowed if o.strip()],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


# --- request / response models -------------------------------------------


class PlanRequest(BaseModel):
    sql: str = Field(..., min_length=1, description="Migration SQL text.")
    dsn: Optional[str] = Field(
        None,
        description="Optional Postgres DSN. Used read-only, per-request, never persisted.",
    )
    explain: bool = Field(
        True,
        description="Include a plain-English explanation. Falls back to template if no API key.",
    )


class SuggestionDTO(BaseModel):
    headline: str
    rationale: str
    rewritten_sql: Optional[str] = None


class PredictionDTO(BaseModel):
    kind: str
    table: Optional[str]
    raw_sql: str
    severity: str
    confidence: str
    lock_mode: str
    blocks_reads: bool
    blocks_writes: bool
    estimated_lock_seconds_p50: float
    estimated_lock_seconds_p95: float
    rewrites_table: bool
    reversible: bool
    table_size_bytes: int
    estimated_rows: int
    affected_services: list[str]
    warnings: list[str]
    suggestions: list[SuggestionDTO]
    notes: str


class PlanResponse(BaseModel):
    overall_severity: str
    db_connected: bool
    services_in_blast_radius: list[str]
    operations: list[PredictionDTO]
    explanation: Optional[str] = None


class HealthResponse(BaseModel):
    status: str
    version: str


# --- routes --------------------------------------------------------------


@app.get("/api/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse(status="ok", version="0.1.0")


@app.post("/api/plan", response_model=PlanResponse)
def plan(req: PlanRequest) -> PlanResponse:
    try:
        plan = plan_migration(req.sql, dsn=req.dsn)
    except Exception as e:
        # Parser or connector errors → 400, never 500. The CLI is
        # forgiving by design and so should the API be.
        raise HTTPException(status_code=400, detail=f"plan failed: {e}") from e

    explanation = explain_plan(plan) if req.explain else None

    return PlanResponse(
        overall_severity=plan.overall_severity.value,
        db_connected=plan.db_connected,
        services_in_blast_radius=plan.services_in_blast_radius,
        operations=[
            PredictionDTO(
                kind=p.op.kind.value,
                table=p.op.table,
                raw_sql=p.op.raw_sql,
                severity=p.severity.value,
                confidence=p.confidence.value,
                lock_mode=p.lock_display,
                blocks_reads=p.blocks_reads,
                blocks_writes=p.blocks_writes,
                estimated_lock_seconds_p50=p.estimated_lock_seconds[0],
                estimated_lock_seconds_p95=p.estimated_lock_seconds[1],
                rewrites_table=p.profile.rewrites_table,
                reversible=p.reversible,
                table_size_bytes=p.table_size_bytes,
                estimated_rows=p.estimated_rows,
                affected_services=p.affected_services,
                warnings=p.warnings,
                suggestions=[
                    SuggestionDTO(
                        headline=s.headline,
                        rationale=s.rationale,
                        rewritten_sql=s.rewritten_sql,
                    )
                    for s in p.suggestions
                ],
                notes=p.notes,
            )
            for p in plan.predictions
        ],
        explanation=explanation,
    )


@app.get("/api/severities")
def severities() -> dict:
    """Enumerate severity / confidence values so the frontend doesn't hardcode them."""
    return {
        "severities": [s.value for s in Severity],
        "confidences": [c.value for c in Confidence],
    }


def run() -> None:  # pragma: no cover
    import uvicorn

    uvicorn.run(
        "foresight.api:app",
        host=os.environ.get("FORESIGHT_HOST", "127.0.0.1"),
        port=int(os.environ.get("FORESIGHT_PORT", "8787")),
        reload=bool(os.environ.get("FORESIGHT_RELOAD")),
    )


if __name__ == "__main__":  # pragma: no cover
    run()
