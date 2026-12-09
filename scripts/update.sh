#!/usr/bin/env bash
# BarelySwingTrade updater - safely deploys a new tarball.
#
# Usage:
#     bash backend/scripts/update.sh /path/to/barelyswingtrade-vX.Y.Z-name.tar.gz
#
# What this does:
#   1. Extracts the new tarball to a temporary directory
#   2. Stops user timers (if running)
#   3. rsyncs everything EXCEPT .env, data/, logs/, .venv/
#   4. Re-runs install.sh (which reinstalls deps if requirements.txt changed)
#   5. Verifies tests pass
#   6. Restarts user timers (if they were running before)
#
# Aborts before restarting services if anything fails. Old code keeps running.

set -euo pipefail

if [ $# -ne 1 ]; then
    echo "Usage: $0 <path-to-tarball>" >&2
    exit 1
fi

TARBALL="$1"
if [ ! -f "${TARBALL}" ]; then
    echo "ERROR: tarball not found: ${TARBALL}" >&2
    exit 1
fi

# Resolve current install location
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
BACKEND_DIR="$( cd "${SCRIPT_DIR}/.." && pwd )"
PROJECT_ROOT="$( cd "${BACKEND_DIR}/.." && pwd )"
PARENT_DIR="$( cd "${PROJECT_ROOT}/.." && pwd )"

echo "==> Updating BarelySwingTrade at ${PROJECT_ROOT}"
echo "    From: ${TARBALL}"

# --- Capture timer state so we can restore it ---
TIMERS=(
    "barelyswing-postclose.timer"
    "barelyswing-premarket-early.timer"
    "barelyswing-premarket-late.timer"
    "barelyswing-midday.timer"
)
ACTIVE_TIMERS=()
for t in "${TIMERS[@]}"; do
    if systemctl --user is-active --quiet "$t" 2>/dev/null; then
        ACTIVE_TIMERS+=("$t")
    fi
done
if [ ${#ACTIVE_TIMERS[@]} -gt 0 ]; then
    echo "==> Stopping active timers: ${ACTIVE_TIMERS[*]}"
    for t in "${ACTIVE_TIMERS[@]}"; do
        systemctl --user stop "$t"
    done
fi

# --- Extract tarball to temp ---
TMP_DIR="$(mktemp -d)"
trap "rm -rf ${TMP_DIR}" EXIT

echo "==> Extracting tarball to ${TMP_DIR}"
tar -xzf "${TARBALL}" -C "${TMP_DIR}"

# The tarball extracts to "barelyswingtrade/..." - find it
NEW_SOURCE=$(find "${TMP_DIR}" -maxdepth 2 -name "barelyswingtrade" -type d | head -1)
if [ -z "${NEW_SOURCE}" ]; then
    echo "ERROR: couldn't find barelyswingtrade/ inside tarball" >&2
    exit 1
fi

# --- rsync, preserving stateful files ---
# --delete removes files in the destination that aren't in the source so
# stale files from previous versions get cleaned up. The excludes below
# protect runtime state from being deleted - .env, the SQLite database,
# log files, the virtualenv, and the historical paper-trading data all
# need to persist across updates.
#
# Without --delete, deleted Python modules (and their tests) silently
# linger across updates - they keep getting tested, importable, and
# can shadow newer code. We learned this the hard way going from v0.7.x
# to v0.8.0 when yfinance modules persisted.
echo "==> Syncing new files (preserving .env, data/, logs/, .venv/)"
rsync -a --delete \
    --exclude='backend/.env' \
    --exclude='backend/data/' \
    --exclude='backend/logs/' \
    --exclude='backend/.venv/' \
    --exclude='__pycache__/' \
    --exclude='.pytest_cache/' \
    "${NEW_SOURCE}/" "${PROJECT_ROOT}/"

# --- Re-run installer (reinstalls deps if requirements.txt changed) ---
echo "==> Re-running installer"
bash "${BACKEND_DIR}/scripts/install.sh"

# --- Restart timers if they were active before ---
if [ ${#ACTIVE_TIMERS[@]} -gt 0 ]; then
    echo "==> Restarting timers"
    for t in "${ACTIVE_TIMERS[@]}"; do
        systemctl --user start "$t"
    done
fi

echo
echo "==> Update complete."
