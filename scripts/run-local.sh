#!/usr/bin/env bash
# Run AEUF locally with a seeded demo database and auth bypassed.
#
# FOR LOCAL EVALUATION ONLY. This sets AEUF_AUTH_BYPASS=1 + AEUF_LOCAL_DEV=1,
# which treats every request as an admin. The bypass refuses to engage in a
# deployed environment (Container Apps / App Service), but never set these in
# production yourself.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

PORT="${PORT:-3420}"
PY="${PYTHON:-.venv/bin/python}"

if [ ! -x "$PY" ]; then
  echo "No virtualenv at .venv. Create it first:" >&2
  echo "  python -m venv .venv && .venv/bin/pip install -e '.[dev]'" >&2
  exit 1
fi

# Seed the demo DB from synthetic data on first run.
if [ ! -f data/events.duckdb ]; then
  echo "▸ Seeding demo database from synthetic data…"
  "$PY" -m aeuf.tools.bulk_setup
fi

echo "▸ Serving on http://localhost:${PORT}  (auth bypassed — local dev only)"
AEUF_AUTH_BYPASS=1 AEUF_LOCAL_DEV=1 \
  exec "$PY" -m uvicorn design_app.server:app --host 0.0.0.0 --port "$PORT"
