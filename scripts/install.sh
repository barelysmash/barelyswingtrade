#!/usr/bin/env bash
# BarelySwingTrade installer - idempotent, safe to re-run.
#
# Run from the project root:
#     bash backend/scripts/install.sh
#
# What this does:
#   1. Verifies Python 3.12+ is available
#   2. Creates backend/.venv/ if missing, installs requirements
#   3. Creates backend/data/ and backend/logs/ if missing
#   4. Copies .env.example to .env if no .env exists (NEVER overwrites)
#   5. Runs the test suite
#
# What this does NOT do:
#   - Touch .env if it already exists
#   - Touch data/ if it already exists (preserves DB history)
#   - Install or enable systemd units (that's a separate, explicit step)
#   - Run as root (intentionally)

set -euo pipefail

# Resolve project root regardless of where the script is invoked from.
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
BACKEND_DIR="$( cd "${SCRIPT_DIR}/.." && pwd )"
PROJECT_ROOT="$( cd "${BACKEND_DIR}/.." && pwd )"

echo "==> BarelySwingTrade installer"
echo "    Project root: ${PROJECT_ROOT}"
echo "    Backend dir:  ${BACKEND_DIR}"
echo

# --- 1. Python version check ---
if ! command -v python3 >/dev/null; then
    echo "ERROR: python3 not found in PATH" >&2
    exit 1
fi

PY_VERSION=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
PY_MAJOR=$(python3 -c 'import sys; print(sys.version_info.major)')
PY_MINOR=$(python3 -c 'import sys; print(sys.version_info.minor)')

if [ "$PY_MAJOR" -lt 3 ] || ([ "$PY_MAJOR" -eq 3 ] && [ "$PY_MINOR" -lt 12 ]); then
    echo "ERROR: Python 3.12+ required (found ${PY_VERSION})" >&2
    exit 1
fi
echo "==> Python ${PY_VERSION} OK"

# --- 2. Virtualenv + requirements ---
VENV_DIR="${BACKEND_DIR}/.venv"
if [ ! -d "${VENV_DIR}" ]; then
    echo "==> Creating virtualenv at ${VENV_DIR}"
    python3 -m venv "${VENV_DIR}"
fi

# shellcheck source=/dev/null
source "${VENV_DIR}/bin/activate"

echo "==> Upgrading pip"
pip install --quiet --upgrade pip

echo "==> Installing requirements"
pip install --quiet -r "${BACKEND_DIR}/requirements.txt"

# --- 3. Runtime directories ---
mkdir -p "${BACKEND_DIR}/data"
mkdir -p "${BACKEND_DIR}/logs"
echo "==> Runtime dirs verified (data/, logs/)"

# --- 4. .env file ---
ENV_FILE="${BACKEND_DIR}/.env"
ENV_TEMPLATE="${BACKEND_DIR}/.env.example"

if [ -f "${ENV_FILE}" ]; then
    echo "==> .env already exists, leaving it alone"
else
    if [ ! -f "${ENV_TEMPLATE}" ]; then
        echo "ERROR: .env.example missing - bad install?" >&2
        exit 1
    fi
    cp "${ENV_TEMPLATE}" "${ENV_FILE}"
    echo "==> Created .env from .env.example"
    echo "    *** EDIT ${ENV_FILE} TO ADD YOUR ALPACA KEYS BEFORE RUNNING ***"
fi

# --- 5. Test suite ---
echo "==> Running test suite"
cd "${BACKEND_DIR}"
if ! python -m pytest tests/ -q; then
    echo
    echo "ERROR: tests failed. Install completed but the code may be broken." >&2
    echo "Investigate before enabling any timers." >&2
    exit 1
fi

echo
echo "==> Install complete."
echo
echo "Next steps:"
echo "  1. Edit ${ENV_FILE} with your Alpaca API keys"
echo "  2. (Phase 1+) Install systemd timers - see DEPLOY.md"
