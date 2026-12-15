# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""Store layer: the durable SQLite session store and its schema.

This package is the kernel the server, the execution driver, the agent and the
provenance layer all depend on. It deliberately lives outside the HTTP package:
the store is imported by `loom.agent`, `loom.execution`, `loom.provenance` and
`loom.queue`, so keeping it under `loom.server` made the HTTP layer look like
the bottom of the dependency graph. This package imports nothing from
`loom.server`.

`loom.store.schema` is the leaf (tables, ordered migrations, constant sets,
payload helpers); `loom.store.store` holds the connection and the read/write
methods. Import from this package, not from the submodules.
"""

from __future__ import annotations

from loom.store.audit import (
    AuditChainError,
    AuditChainStatus,
    AuditJournalError,
    AuditJournalUnsealed,
    AuditKeyError,
)
from loom.store.schema import _OPEN_RUN_STATE_VALUES as _OPEN_RUN_STATE_VALUES
from loom.store.schema import (
    AGENT_MODE_ALIASES,
    AGENT_MODES,
    COMPUTE_PROVIDER,
    FACT_KINDS,
    HITL_PROFILE_FACT,
    MEMORY_KINDS,
    MODE_HITL_PROFILES,
    NOTIFICATION_KINDS,
    SCHEMA_VERSION,
    SESSION_RUNTIMES,
    SESSION_STATUSES,
    SequenceTable,
)
from loom.store.store import TERMINAL_STATUSES, SessionStore

__all__ = [
    "AGENT_MODES",
    "AGENT_MODE_ALIASES",
    "COMPUTE_PROVIDER",
    "FACT_KINDS",
    "HITL_PROFILE_FACT",
    "MEMORY_KINDS",
    "MODE_HITL_PROFILES",
    "NOTIFICATION_KINDS",
    "SCHEMA_VERSION",
    "SESSION_RUNTIMES",
    "SESSION_STATUSES",
    "TERMINAL_STATUSES",
    "AuditChainError",
    "AuditChainStatus",
    "AuditJournalError",
    "AuditJournalUnsealed",
    "AuditKeyError",
    "SequenceTable",
    "SessionStore",
]
