#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
case "${1:-}" in
  "") uv run --locked ruff check backend scripts ;;
  --no-lint) ;;
  *) echo "usage: bash scripts/test.sh [--no-lint]" >&2; exit 2 ;;
esac
uv run --locked pytest -q
