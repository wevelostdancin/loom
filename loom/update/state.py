"""Shared update state file: what the updater is doing, readable by the API.

The updater writes one small JSON document on the shared data volume; the API
and the SPA read it after the containers are recreated. The file is written
atomically (temporary file + ``os.replace``) so a reader never sees half a
document, and a corrupt or missing file reads as ``idle`` instead of failing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Literal

__all__ = ["EMPTY_STATE", "UpdatePhase", "empty_state", "read_state", "write_state"]

#: Phases the updater reports, in order. ``idle`` is the absence of a run.
UpdatePhase = Literal[
    "idle",
    "pulling",
    "restarting",
    "verifying",
    "done",
    "failed",
    "rolled_back",
]

#: The only keys the state file may carry (extra keys are dropped).
_KEYS = (
    "state",
    "started_at",
    "finished_at",
    "updated_at",
    "detail",
    "target_digest",
    "previous_digest",
)

_PHASES = frozenset({"idle", "pulling", "restarting", "verifying", "done", "failed", "rolled_back"})


def empty_state() -> dict[str, Any]:
    """A fresh ``idle`` document (a copy, never a shared mutable default)."""
    return {"state": "idle", **{key: None for key in _KEYS if key != "state"}}


#: Read-only default used by callers that do not want to build one.
EMPTY_STATE: dict[str, Any] = empty_state()


def read_state(path: str | Path) -> dict[str, Any]:
    """Read the state file; a missing, unreadable or malformed file is ``idle``.

    The updater is the only writer, but the API must stay useful after a
    crash: a half-written file is a report of "nothing known", never a 500.
    """
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return empty_state()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return empty_state()
    if not isinstance(payload, dict):
        return empty_state()
    state = str(payload.get("state") or "idle")
    if state not in _PHASES:
        state = "idle"
    document: dict[str, Any] = {"state": state}
    for key in _KEYS:
        if key == "state":
            continue
        value = payload.get(key)
        document[key] = value if isinstance(value, str) else None
    return document


def write_state(path: str | Path, state: dict[str, Any]) -> None:
    """Atomically replace the state file with ``state``.

    Raises:
        OSError: when the target directory is not writable. The caller decides
            whether that is fatal (the updater logs it; the run continues).
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    document = {key: state.get(key) for key in _KEYS}
    document["state"] = str(state.get("state") or "idle")
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, target)
