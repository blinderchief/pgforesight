"""Smoke tests for the FastAPI surface."""

from fastapi.testclient import TestClient

from foresight.api import app

client = TestClient(app)


def test_health():
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "version": "0.1.0"}


def test_severities_enum():
    r = client.get("/api/severities")
    assert r.status_code == 200
    body = r.json()
    assert "critical" in body["severities"]
    assert "high" in body["confidences"]


def test_plan_drop_column_critical():
    r = client.post(
        "/api/plan",
        json={"sql": "ALTER TABLE orders DROP COLUMN status;", "explain": False},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["overall_severity"] == "critical"
    assert body["operations"][0]["kind"] == "drop_column"
    assert body["operations"][0]["reversible"] is False


def test_plan_safe_concurrent_index():
    r = client.post(
        "/api/plan",
        json={
            "sql": "CREATE INDEX CONCURRENTLY foo_idx ON orders(status);",
            "explain": False,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["overall_severity"] in ("safe", "low")
    op = body["operations"][0]
    assert op["blocks_reads"] is False
    assert op["blocks_writes"] is False


def test_plan_set_not_null_suggests_safer_pattern():
    r = client.post(
        "/api/plan",
        json={
            "sql": "ALTER TABLE orders ALTER COLUMN status SET NOT NULL;",
            "explain": False,
        },
    )
    assert r.status_code == 200
    op = r.json()["operations"][0]
    assert op["kind"] == "set_not_null"
    assert any("VALIDATE" in (s.get("rewritten_sql") or "") for s in op["suggestions"])


def test_plan_empty_sql_rejected():
    r = client.post("/api/plan", json={"sql": "", "explain": False})
    assert r.status_code == 422  # pydantic min_length=1
