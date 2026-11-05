"""Runtime LLM provider settings saved from the settings dialog.

The deployment default lives in the environment (.env). A single-user pilot also
needs to point Loom at another provider — a custom OpenAI-compatible URL and its
key — without editing files or restarting the server, so the dialog writes one
small JSON file beside the sqlite database (same persistent volume) and
:func:`loom.llm.factory.get_llm` prefers it over the environment.

Explicit call arguments still win: a caller that names a model or a key is not
silently redirected.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from loom.core.config import LoomConfig

__all__ = [
    "SETTINGS_FILE",
    "LlmSettings",
    "llm_settings_path",
    "load_llm_settings",
    "mask_key",
    "save_llm_settings",
]

#: File name on the data volume; next to `loom.db`, so it survives a rebuild.
SETTINGS_FILE = "llm_settings.json"


@dataclass(frozen=True)
class LlmSettings:
    """Provider fields the operator can change from the browser."""

    source: str | None = None
    model: str | None = None
    base_url: str | None = None
    #: Secret. Never returned by the API — only `mask_key` is.
    api_key: str | None = None


def llm_settings_path(config: LoomConfig) -> Path:
    """Where the override lives: beside the database, on the mounted volume."""
    return Path(config.db_path).resolve().parent / SETTINGS_FILE


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def load_llm_settings(config: LoomConfig) -> LlmSettings | None:
    """Read the saved override; a missing or corrupt file is `None`, not an error."""
    try:
        raw = json.loads(llm_settings_path(config).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    settings = LlmSettings(
        source=_text(raw.get("source")),
        model=_text(raw.get("model")),
        base_url=_text(raw.get("base_url")),
        api_key=_text(raw.get("api_key")),
    )
    return settings if any(asdict(settings).values()) else None


def save_llm_settings(config: LoomConfig, settings: LlmSettings) -> None:
    """Write the override atomically, readable only by the service user."""
    path = llm_settings_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(asdict(settings), ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def mask_key(value: str | None) -> str:
    """A hint the dialog can show without carrying the secret to the browser."""
    if not value:
        return ""
    tail = value[-4:]
    return f"…{tail}" if len(value) > 4 else "…"
