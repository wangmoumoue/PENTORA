#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [ ! -f config.json ]; then
  cp config.example.json config.json
  echo "created config.json from config.example.json; add your DeepSeek key to enable LLM mode"
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "docker is required" >&2
  exit 1
fi

docker compose up -d --wait

if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
.venv/bin/python -m pip install -q -r requirements.txt

if [ ! -f frontend/dist/index.html ]; then
  if command -v pnpm >/dev/null 2>&1; then
    (cd frontend && pnpm install && pnpm build)
  else
    echo "frontend/dist is missing; install Node/pnpm and run: (cd frontend && pnpm install && pnpm build)" >&2
    exit 1
  fi
fi

echo "PENTORA starting at http://127.0.0.1:8787"
echo "UI:  http://127.0.0.1:8787/ui/"
echo "API: http://127.0.0.1:8787/docs"
exec .venv/bin/python -m pentora
