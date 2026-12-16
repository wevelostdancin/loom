#!/usr/bin/env bash
# Diff coverage: только изменённые строки должны быть покрыты тестами.
set -euo pipefail
export UV_CACHE_DIR="${UV_CACHE_DIR:-$PWD/.uv-cache}"
cd "$(dirname "${BASH_SOURCE[0]}")/.."
base="${1:-${DIFF_COVER_BASE:-}}"
if [ -z "$base" ] || [ "$base" = "0000000000000000000000000000000000000000" ]; then
  echo "diff-cover: base revision is not set (pass a git ref or set DIFF_COVER_BASE); skipping" >&2
  exit 0
fi
if [ ! -f coverage.xml ]; then
  echo "diff-cover: coverage.xml is missing — run make test first" >&2
  exit 2
fi
uv run --frozen diff-cover coverage.xml --compare-branch "$base" --fail-under "${DIFF_COVER_MIN:-80}"
