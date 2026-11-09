#!/usr/bin/env bash
# Thin restart wrapper (spec §2.2.5): the server exits after an update and the
# loop starts the new code. Nothing here updates or merges anything.
#
# Usage: scripts/loom-serve.sh [loom serve options...]
#
# systemd equivalent (README, Task 7):
#   [Service]
#   ExecStart=/path/to/loom/.venv/bin/loom serve --host 0.0.0.0
#   Restart=always
set -uo pipefail

while true; do
  loom serve "$@" || true
done
