"""LLM-grounded explanation of a migration plan.

Takes the structured `MigrationPlan` produced by the planner and asks a
Claude model to write a short, plain-English narrative that an SRE can
forward to the requesting engineer.

Design rules:
  - The LLM is forbidden from inventing numbers. We pass the prediction
    fields verbatim and instruct it to cite them.
  - If no API key is configured, fall back to a deterministic template
    explainer. The product must be useful offline / in CI without secrets.
  - We use Claude Haiku 4.5 by default — explanations are short, cost
    matters at CI scale, latency matters for CLI UX. Override via env.
"""

from __future__ import annotations

import json
import os
import textwrap

from foresight.planner import MigrationPlan
from foresight.world_model.structural import Prediction


def explain_plan(plan: MigrationPlan, *, force_template: bool = False) -> str:
    if force_template or not os.environ.get("ANTHROPIC_API_KEY"):
        return _template_explanation(plan)
    try:
        return _llm_explanation(plan)
    except Exception as exc:
        # Never block the CLI on LLM failure — fall back to template
        return _template_explanation(plan) + f"\n\n(LLM explanation unavailable: {exc})"


# --- LLM path -------------------------------------------------------------


_SYSTEM_PROMPT = textwrap.dedent(
    """
    You are an SRE assistant explaining a Postgres migration plan to an
    engineer. You will receive a structured analysis. Write a SHORT review:

      1. One-sentence headline: what will happen and how risky it is.
      2. The 1-3 specific concerns that matter most for THIS migration.
      3. The single recommended action.

    Hard rules:
      - Never invent numbers. Only use values present in the analysis.
      - Quote exact lock modes, durations, and service names from the data.
      - If the analysis says confidence is low, say so explicitly.
      - Keep the entire response under 200 words.
      - No marketing fluff, no "great question", no headers.
    """
).strip()


def _llm_explanation(plan: MigrationPlan) -> str:
    from anthropic import Anthropic

    model = os.environ.get("FORESIGHT_MODEL", "claude-haiku-4-5-20251001")
    client = Anthropic()
    payload = _serialize_plan(plan)
    msg = client.messages.create(
        model=model,
        max_tokens=600,
        system=_SYSTEM_PROMPT,
        messages=[
            {
                "role": "user",
                "content": f"Migration analysis:\n```json\n{json.dumps(payload, indent=2)}\n```",
            }
        ],
    )
    parts = [b.text for b in msg.content if getattr(b, "type", None) == "text"]
    return "\n".join(parts).strip()


def _serialize_plan(plan: MigrationPlan) -> dict:
    return {
        "source": plan.source,
        "overall_severity": plan.overall_severity.value,
        "db_connected": plan.db_connected,
        "services_in_blast_radius": plan.services_in_blast_radius,
        "operations": [_serialize_prediction(p) for p in plan.predictions],
    }


def _serialize_prediction(p: Prediction) -> dict:
    return {
        "kind": p.op.kind.value,
        "table": p.op.table,
        "raw_sql": p.op.raw_sql,
        "severity": p.severity.value,
        "confidence": p.confidence.value,
        "lock_mode": p.profile.lock.display,
        "blocks_reads": p.blocks_reads,
        "blocks_writes": p.blocks_writes,
        "estimated_lock_seconds_p50": round(p.estimated_lock_seconds[0], 3),
        "estimated_lock_seconds_p95": round(p.estimated_lock_seconds[1], 3),
        "rewrites_table": p.profile.rewrites_table,
        "reversible": p.reversible,
        "table_size_bytes": p.table_size_bytes,
        "estimated_rows": p.estimated_rows,
        "affected_services": p.affected_services,
        "warnings": p.warnings,
        "suggestions": [
            {"headline": s.headline, "rationale": s.rationale} for s in p.suggestions
        ],
        "notes": p.notes,
    }


# --- template fallback ----------------------------------------------------


def _template_explanation(plan: MigrationPlan) -> str:
    lines: list[str] = []
    headline = {
        "safe": "This migration looks safe.",
        "low": "This migration is low-risk.",
        "medium": "This migration has moderate risk — review the warnings below.",
        "high": "This migration is HIGH RISK. Do not run during peak traffic without mitigation.",
        "critical": "This migration is CRITICAL RISK. It is destructive or will block all queries on the target table.",
    }[plan.overall_severity.value]
    lines.append(headline)
    if not plan.db_connected:
        lines.append(
            "(Static analysis only — connect a DB with --dsn for size and blast-radius estimates.)"
        )
    for p in plan.predictions:
        lines.append("")
        lines.append(f"• {p.op.kind.value} on {p.op.table or '<n/a>'}: {p.profile.notes}")
        for w in p.warnings:
            lines.append(f"   ⚠ {w}")
        for s in p.suggestions[:1]:
            lines.append(f"   → {s.headline}: {s.rationale}")
    return "\n".join(lines)
