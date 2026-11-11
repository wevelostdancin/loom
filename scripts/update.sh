#!/usr/bin/env bash
# Managed update pipeline (spec §2.2): preflight -> backup -> drain -> pull ->
# sync -> webapp build. Fail-closed: every step refuses with an instruction
# instead of guessing, and nothing is touched before the preflight passes.
# Restarting is the caller's job (scripts/loom-serve.sh or systemd); this script
# never merges or reboots.
#
# Usage: scripts/update.sh [--skip-drain]
#   --skip-drain  the server is not running (or was already drained)
#
# Environment: LOOM_DB_PATH (required: the live database — the script never
# guesses one), LOOM_BACKUPS_DIR (default <artifact_root>/backups),
# LOOM_ARTIFACT_ROOT, LOOM_URL (default http://127.0.0.1:8000) and LOOM_PYTHON
# (interpreter for the inline backup helper; the checkout's .venv is preferred).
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
  echo "LOOM_DB_PATH is not set: point it at the live database (the server's configured LOOM_DB_PATH)" >&2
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

run_python() {  # run_python <code> [args...]
  local code="$1"
  shift
  "$PYTHON_BIN" -c "$code" "$@"
}

# -- preflight: a clean checkout that can fast-forward -----------------------
step preflight
preflight() {
  local status local_head remote_head merge_base
  if ! git rev-parse --git-dir >/dev/null 2>&1; then
    echo "$ROOT is not a git checkout: update manually (clone again)"
    return 1
  fi
  if ! git remote get-url origin >/dev/null 2>&1; then
    echo "$ROOT has no 'origin' remote: add it or update manually"
    return 1
  fi
  if ! git symbolic-ref -q HEAD >/dev/null 2>&1; then
    echo "HEAD is detached: check out a branch, then update manually"
    return 1
  fi
  if ! status="$(git status --porcelain)"; then
    echo "cannot read the working tree status: update manually"
    return 1
  fi
  if [ -n "$status" ]; then
    echo "the working tree has uncommitted changes: commit or stash them, then update manually (nothing was touched)"
    return 1
  fi
  if ! git fetch --quiet --no-tags origin main >/dev/null 2>&1; then
    echo "cannot fetch origin/main (network, credentials or a missing branch): update manually"
    return 1
  fi
  local_head="$(git rev-parse HEAD)"
  remote_head="$(git rev-parse FETCH_HEAD)"
  if [ -z "$local_head" ] || [ -z "$remote_head" ]; then
    echo "cannot resolve HEAD or origin/main: update manually"
    return 1
  fi
  if [ "$local_head" = "$remote_head" ]; then
    return 0
  fi
  merge_base="$(git merge-base HEAD FETCH_HEAD)" || merge_base=""
  if [ "$merge_base" != "$local_head" ] && [ "$merge_base" != "$remote_head" ]; then
    echo "the local branch and origin/main have diverged: update manually (this pipeline never merges or rebases)"
    return 1
  fi
  return 0
}
preflight_out="$(preflight 2>&1)" || fail preflight "$preflight_out"
printf '%s\n' "$preflight_out"
step_ok preflight

# -- backup: consistent SQLite snapshot, rotation keeps the last 5 -----------
step backup
backup_out="$(run_python '
import json
import os
import shutil
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

db = Path(sys.argv[1])
backups_dir = Path(sys.argv[2])
keep = 5

if not db.is_file():
    print(
        f"no database at {db.resolve()}: point the update pipeline at the "
        "database the server uses (LOOM_DB_PATH); nothing was updated"
    )
    raise SystemExit(1)

stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
candidate = backups_dir / f"loom-{stamp}.db"
index = 1
while candidate.exists() or candidate.with_suffix(".meta").exists():
    candidate = backups_dir / f"loom-{stamp}_{index}.db"
    index += 1
backups_dir.mkdir(parents=True, exist_ok=True)
try:
    source = sqlite3.connect(db, timeout=30.0)
    try:
        destination = sqlite3.connect(candidate)
        try:
            source.backup(destination)
            destination.commit()
            try:
                row = destination.execute(
                    "SELECT version FROM schema_version WHERE id = 1"
                ).fetchone()
            except sqlite3.Error:
                row = None
        finally:
            destination.close()
    finally:
        source.close()
except sqlite3.Error as exc:
    print(f"cannot back up {db}: {exc}")
    raise SystemExit(1)
# The audit journal is only verifiable with its HMAC key, which lives next to the
# database: a snapshot that leaves it behind restores as an unverifiable journal.
key = Path(f"{db}.audit-key")
snapshot_key = candidate.with_suffix(".audit-key")
if key.is_file():
    try:
        shutil.copyfile(key, snapshot_key)
        os.chmod(snapshot_key, 0o600)
    except OSError as exc:
        print(f"cannot back up the audit key {key}: {exc}")
        raise SystemExit(1) from exc
meta = {
    "schema_version": int(row[0]) if row is not None else None,
    "database": str(db),
    "audit_key": snapshot_key.name if key.is_file() else None,
}
candidate.with_suffix(".meta").write_text(json.dumps(meta, indent=2) + "\n")
ordered = sorted(backups_dir.glob("loom-*.db"), key=lambda path: (path == candidate, path.name))
for old in ordered[:-keep]:
    old.unlink(missing_ok=True)
    old.with_suffix(".meta").unlink(missing_ok=True)
    old.with_suffix(".audit-key").unlink(missing_ok=True)
print(f"backup: {candidate}")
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

# -- webapp: the SPA the server serves is built from the new code -----------
step webapp
if [ ! -f webapp/package.json ]; then
  fail webapp "webapp/package.json is missing: this checkout has no SPA to build"
fi
if ! command -v npm >/dev/null 2>&1; then
  fail webapp "npm is not installed: install Node.js and re-run"
fi
if ! webapp_out="$(cd webapp && { npm ci --no-audit --no-fund && npm run build; } 2>&1)"; then
  fail webapp "the webapp build failed: $webapp_out"
fi
printf '%s\n' "$webapp_out"
step_ok webapp

# -- verify: the server has a built SPA to serve ---------------------------
step webapp-dist
if [ ! -f webapp/dist/index.html ]; then
  fail webapp-dist "webapp/dist/index.html is missing after the build: the server would serve no UI"
fi
printf 'webapp/dist is present\n'
step_ok webapp-dist

printf 'update complete: restart the server (scripts/loom-serve.sh or systemd)\n'
