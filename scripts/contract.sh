#!/usr/bin/env bash
# Runs the contract tests and the derived-value vectors on Python 3.12.3 (the server's), in WSL or on Linux.
# The virtual environment lives outside the repo (on /mnt/c a venv is slow and Unix sockets don't work).
#
#   scripts/contract.sh [pytest args...]        e.g. -x -k bridge, or -m "not slow"
#
# Point a process at another build with AMPI_CT_BRIDGE, AMPI_CT_TOOLS, AMPI_CT_DASH, AMPI_CT_ADB_SERVICE.
set -euo pipefail

cd "$(dirname "$0")/.."
export UV_PROJECT_ENVIRONMENT="${UV_PROJECT_ENVIRONMENT:-$HOME/.venvs/ampi-contract}"
export UV_LINK_MODE=copy

uv sync --python 3.12.3 --quiet
exec uv run --python 3.12.3 pytest -p no:cacheprovider tests/contract tests/vectors "$@"
