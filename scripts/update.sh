#!/usr/bin/env bash
# Managed update pipeline (spec §2.2): preflight -> backup -> drain -> pull -> sync.
#
# Fail-closed: every step refuses with an instruction instead of guessing, and
# nothing is touched before the preflight passes. Restarting is the caller's job
# (scripts/loom-serve.sh or systemd); this script never merges or reboots.
#
# Usage: scripts/update.sh [--skip-drain]
#   --skip-drain  the caller already drained (POST /system/update does that)
#
# Environment: LOOM_DB_PATH (required: the live database — the script never
# guesses one), LOOM_BACKUPS_DIR (default <artifact_root>/backups),
# LOOM_ARTIFACT_ROOT, LOOM_URL (default http://127.0.0.1:8000) and LOOM_PYTHON
# (interpreter for the inline helpers; the checkout's .venv is preferred).
# `loom update` and POST /system/update pass LOOM_DB_PATH/LOOM_BACKUPS_DIR
# themselves, absolute, from the configuration they run with.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

LOOM_URL="${LOOM_URL:-http://127.0.0.1:8000}"
LOOM_ARTIFACT_ROOT="${LOOM_ARTIFACT_ROOT:-./runs}"
LOOM_BACKUPS_DIR="${LOOM_BACKUPS_DIR:-$LOOM_ARTIFACT_ROOT/backups}"

SKIP_DRAIN=0
for argument in "$@"; do
  case "$argument" in
    --skip-drain) SKIP_DRAIN=1 ;;
    *)
      echo "unknown option: $argument (usage: $0 [--skip-drain])" >&2
      exit 2
      ;;
  esac
done

# Fail closed before anything runs: without the path there is no database to
# snapshot, and falling back to a default file would back up the wrong one.
if [ -z "${LOOM_DB_PATH:-}" ]; then
  echo "LOOM_DB_PATH is not set: point it at the live database, or run \`loom update\` (it passes the configured path)" >&2
  exit 2
fi

if [ -n "${LOOM_PYTHON:-}" ]; then
  PYTHON_BIN="$LOOM_PYTHON"
elif [ -x "$ROOT/.venv/bin/python" ]; then
  PYTHON_BIN="$ROOT/.venv/bin/python"
else
  PYTHON_BIN="python3"
fi

step() { printf '::step %s\n' "$1"; }
step_ok() { printf '::step-ok %s\n' "$1"; }
fail() {  # fail <step> <message>
  printf '::step-fail %s %s\n' "$1" "$(printf '%s' "$2" | tr '\n' ' ')"
  exit 1
}

# The pipeline helpers live in loom.server.update — one implementation, covered
# by pytest. The inline snippets only run them and print the verdict for the
# step markers (the server parses those markers into its response).
run_python() {  # run_python <code> [args...]
  local code="$1"
  shift
  PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -c "$code" "$@"
}

# -- preflight: a clean checkout that can fast-forward -----------------------
step preflight
preflight_out="$(run_python '
from pathlib import Path

from loom.server.update import UpdateError, preflight

try:
    preflight(Path("."))
except UpdateError as exc:
    print(exc)
    raise SystemExit(1)
print("the checkout is clean and fast-forwardable")
' 2>&1)" || fail preflight "$preflight_out"
printf '%s\n' "$preflight_out"
step_ok preflight

# -- backup: consistent SQLite snapshot, rotation keeps the last 5 -----------
step backup
backup_out="$(run_python '
import sys
from pathlib import Path

from loom.server.update import UpdateError, backup_sqlite

db = Path(sys.argv[1])
try:
    target = backup_sqlite(db, Path(sys.argv[2]))
except UpdateError as exc:
    print(exc)
    raise SystemExit(1)
print(f"backup: {target}")
' "$LOOM_DB_PATH" "$LOOM_BACKUPS_DIR" 2>&1)" || fail backup "$backup_out"
printf '%s\n' "$backup_out"
step_ok backup

# -- drain: ask the server to stop accepting sessions and finish the runs ----
step drain
if [ "$SKIP_DRAIN" -eq 1 ]; then
  printf 'drain skipped (--skip-drain): the caller already drained\n'
else
  if ! drain_out="$(curl --fail --silent --show-error --max-time 900 \
    --request POST "$LOOM_URL/system/drain" 2>&1)"; then
    fail drain "POST $LOOM_URL/system/drain failed: $drain_out (is the server running? re-run with --skip-drain)"
  fi
  printf '%s\n' "$drain_out"
fi
step_ok drain

# -- pull: fast-forward only, never a merge ---------------------------------
step pull
pull_before="$(git rev-parse HEAD)"
if ! pull_out="$(git pull --ff-only 2>&1)"; then
  fail pull "git pull --ff-only failed: $pull_out (update manually)"
fi
printf '%s\n' "$pull_out"
printf 'HEAD %s -> %s\n' "$pull_before" "$(git rev-parse HEAD)"
step_ok pull

# -- sync: the locked dependency set of the new code ------------------------
step sync
if ! command -v uv >/dev/null 2>&1; then
  fail sync "uv is not installed: install it from https://docs.astral.sh/uv/ and re-run"
fi
if ! sync_out="$(uv sync --frozen 2>&1)"; then
  fail sync "uv sync --frozen failed: $sync_out"
fi
printf '%s\n' "$sync_out"
step_ok sync

printf 'update complete: restart the server (scripts/loom-serve.sh or systemd)\n'
