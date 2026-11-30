#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
PENTORA_TEST_PG_DSN="${PENTORA_TEST_PG_DSN:-postgresql://pentoraWang:123456@127.0.0.1:5432/pentora}" \
  .venv/bin/python -m pytest -q
