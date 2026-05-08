# foresight-backend

Python backend for Foresight. Exposes:

- `foresight` CLI — predict the consequences of a Postgres migration.
- `foresight-api` — FastAPI server (`POST /api/plan`).

See the top-level [README](../README.md) for the full architecture and usage.

## Develop

```sh
uv sync
uv run pytest
uv run foresight-api          # http://127.0.0.1:8787
uv run foresight plan ../examples/migrations/03_set_not_null.sql
```
