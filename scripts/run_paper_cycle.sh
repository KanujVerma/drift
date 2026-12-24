#!/usr/bin/env bash
set -euo pipefail

MODE="--dry-run"
if [[ "${1:-}" == "--execute" ]]; then
  MODE="--execute"
elif [[ "${1:-}" == "--dry-run" || -z "${1:-}" ]]; then
  MODE="--dry-run"
else
  echo "Usage: $0 [--dry-run|--execute]" >&2
  exit 2
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

echo "[1/5] Collecting research packet..."
uv run python -m drift_v2.brokers.cli collect-research

echo "[2/5] Reconciling Alpaca Paper account vs SQLite WAL ledger..."
uv run python -m drift_v2.brokers.cli reconcile

echo "[3/5] Running 3-way paper cycle (${MODE})..."
uv run python -m drift_v2.brokers.cli paper-cycle "$MODE"

echo "[4/5] Updating 3-way paper scoreboard..."
uv run python -m drift_v2.brokers.cli scoreboard

echo "[5/5] Updating learning & attribution state..."
uv run python -m drift_v2.brokers.cli learning-review
