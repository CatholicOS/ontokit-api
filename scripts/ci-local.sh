#!/usr/bin/env bash
# Run the same lint, format, mypy, and pyright commands as the `lint` and `pyright`
# jobs in .github/workflows/release.yml. Keep this file in step with that workflow.
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"

# CI runs `ruff check` and `ruff format --check` on ontokit/ only; tests/ is checked too
# here because the local pre-merge bar has always included it.
uv sync --python 3.11 --locked --group dev
uv run --python 3.11 --locked ruff check ontokit/ tests/
uv run --python 3.11 --locked ruff format --check ontokit/
bash scripts/typecheck.sh
uv run pyright ontokit/
