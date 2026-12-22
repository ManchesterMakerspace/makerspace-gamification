#!/usr/bin/env bash
# Run with the host's Ledger virtual environment, outside any container we stop.
set -euo pipefail
repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd -- "$repo_root"
python_bin="${LEDGER_BENCHMARK_PYTHON:-python3}"
if [[ -z "${LEDGER_BENCHMARK_PYTHON:-}" && -x .venv/bin/python ]]; then
    python_bin=.venv/bin/python
fi
exec "$python_bin" -m ledger.benchmark "$@"
