"""Durable session store — sqlite with WAL (tech-spec §11, T0.11).

Plain ``sqlite3`` (no ORM) with parameterized queries only — never
f-strings/format in SQL. Schema follows §11 exactly: ``sessions``,
``queue``, ``hitl_pending``, ``verdicts``, ``artifacts``, ``costs``,
plus the WP3 ``events`` table (monotonic per-session ``seq`` for SSE
replay, §8).

Threading and connection model: one shared connection per store, created
with ``check_same_thread=False`` and guarded by one ``threading.RLock``
(reads and writes included; reentrant so PlanStore/RunLedger can compose
writes through :meth:`SessionStore.write_transaction`). A transaction is
opened with ``BEGIN IMMEDIATE`` and nested blocks use SAVEPOINTs, so a
failed write is always rolled back and never poisons the next one. Writers
on separate connections/processes serialize on SQLite's write lock (WAL
allows concurrent readers); a caught IntegrityError or SQLITE_BUSY does not
leave an implicit transaction behind that a later write could silently ride
on.

Store-level concurrent writers are supported this way, but EXECUTION is not
multi-process: exactly one execution driver per session is enforced by the
``execution_leases`` table, not by this lock. Scale-out still needs one
connection per process and the lease protocol.

``":memory:"`` is supported for tests; WAL does not apply to in-memory
databases (sqlite keeps ``journal_mode=memory`` there, without error).
"""

from __future__ import annotations

import contextlib
import functools
import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar

__all__ = [
    "AGENT_MODES",
    "AGENT_MODE_ALIASES",
    "FACT_KINDS",
    "HITL_PROFILE_FACT",
    "MODE_HITL_PROFILES",
    "SCHEMA_VERSION",
    "SESSION_RUNTIMES",
    "SESSION_STATUSES",
    "SequenceTable",
    "SessionStore",
]

# Allowed session lifecycle statuses (§11 sessions.status)
SESSION_STATUSES = frozenset(
    {
        "pending",
        "running",
        "waiting_hitl",
        # Operator pause (spec §1.2): the drive stopped at a step boundary and
        # resumes from the same LoopState.
        "paused",
        "done",
        "failed",
        "cancelled",
        "refused",
    }
)

#: Runtime marker of a session (spec §4.2). It is written once, before a drive:
#: recovery routes on it instead of guessing from the presence of a plan.
#: The one runtime a session can declare.
SESSION_RUNTIMES = frozenset({"agent"})

#: Attempts for the WAL switch, which SQLite does not retry on its own.
_WAL_ATTEMPTS = 50

#: Run states that still represent a possible side effect. Mirrors
#: loom.execution.models.OPEN_RUN_STATES; duplicated here as literals so the
#: store stays importable without the execution package (no import cycle).
#: test_store_sequences.py::test_stored_open_run_states_mirror_the_execution_contract
#: keeps the two definitions honest.
_OPEN_RUN_STATE_VALUES = (
    "prelaunch",
    "running",
    "interrupted",
    "verified_without_exit_code",
)


class SequenceTable(StrEnum):
    """Allowlisted journal tables that own a per-session monotonic sequence.

    The enum is the only way to name a table in SessionStore.next_session_seq;
    no caller-supplied identifier ever reaches the SQL text.
    """

    EVENTS = "events"
    DECISIONS = "decisions"
    AGENT_MESSAGES = "agent_messages"


_SEQUENCE_TABLES: dict[SequenceTable, str] = {
    SequenceTable.EVENTS: "events",
    SequenceTable.DECISIONS: "decisions",
    SequenceTable.AGENT_MESSAGES: "agent_messages",
}

#: Current shape of the durable store. Bump it when adding a migration below.
SCHEMA_VERSION = 6

#: Upper bound on read-only connections kept open (one per thread that reads).
_MAX_READERS = 8

#: Run modes the operator can pick for a session (docs/agent-auto.md §4, §10):
#: auto walks the whole task, explore is the research path. The old "manual"
#: mode is no longer a mode: it is Auto plus the manual HITL preset (spec §3.2).
AGENT_MODES = frozenset({"auto", "explore"})

#: Legacy mode values and the mode they now read as. A row that still carries
#: one is never rewritten: reading it through :func:`_agent_mode_of` aliases it.
AGENT_MODE_ALIASES = {"manual": "auto"}

#: Session fact kind carrying the HITL preset of a run (spec §3.2, §5.4). The
#: operator's toggle writes it mid-session; a drive reads it at every step.
HITL_PROFILE_FACT = "hitl_profile"

#: The HITL preset each run mode selects (spec §5.4). ``auto`` is the smart
#: default, ``manual`` the legacy per-step mode, ``explore`` runs free.
MODE_HITL_PROFILES = {"auto": "smart", "manual": "manual", "explore": "free"}

#: Memory kinds (spec §1.3 + scientific memory): what the agent keeps between sessions.
MEMORY_KINDS = frozenset(
    {
        "fact",
        "preference",
        "skill_hint",
        "user_preference",
        "domain_insight",
        "dataset_lesson",
        # A remembered pipeline failure and what fixed it (loom.healing.patterns).
        "failure_pattern",
    }
)

#: Inbox notification kinds (Task 6a): what may ping the pilot Inbox.
NOTIFICATION_KINDS = frozenset({"job_done", "schedule_fired"})

#: Fact kinds of the pilot's append-only session log (docs/pilot.md §6.3).
#: Approval grants the operator gave for this session ("На сессию" on a gate):
#: tool + arguments -> the decision. Not a fact about the data, but it is a
#: durable operator decision, and the resumed drive reads it like one.
FACT_KINDS = frozenset(
    {
        "snapshot",
        "data_profile",
        "agent_state",
        # The operator's approve/reject of a tool effect (agent hardening).
        "effect_approval",
        # The "session" choice of that approval: exact call signatures that no
        # longer ask until the session ends (policy.grants reads it).
        "approval_grants",
        # The operator's answer to an ask_user question (agent conversation).
        "agent_answer",
        # Queued operator messages delivered at the next step boundary (steer).
        "steer_queue",
        "profile_report",
        "sequence_compatibility",
        "decision",
        "reference",
        "plan",
        "chain",
        "verification",
        "results_digest",
        "claims",
        "attestation",
        # Task 9: the execution environment of the runs (profile, versions) —
        # provenance records it in the crate instead of guessing at finalize.
        "environment",
        # Task 6a: the goal round-driver state and the todo card (spec §2.4).
        "goal_state",
        "todo_state",
        # The deterministic driver's durable state (phase, plans, run result).
        "planned_state",
        # A skill draft proposed at the end of a session that taught a lesson;
        # it is a suggestion, never a file written without a human/agent decision.
        "skill_suggestion",
        # Task 1: one corpus attachment (claim/algorithm/experiment note) with
        # its entity id and provenance, written in the same transaction.
        "corpus_attach",
        # Task 4: a durable research insight distilled at session end, and a
        # reference to one corpus entity that session attached ({"entity_id",
        # "kind"}), so the next session can follow an insight to its evidence.
        "domain_insight",
        "corpus_ref",
        # Task 2: the research topic a session belongs to (spec §4.1). Append-
        # only, so moving a session keeps the previous link readable.
        "topic_id",
        # Task 9: the HITL preset of the run (spec §3.2). The old "manual" run
        # mode is stored here, so the mode column stays auto.
        "hitl_profile",
        # The last attachment summary a session recorded (spec §8.4): a stop
        # re-reads it to keep an unchanged summary from being written twice.
        "corpus_summary",
        # Runs whose intermediate work dirs were archived by `loom gc`: the
        # frozen hashes stay the evidence, so a later projection reports the
        # recorded outcome instead of invalidating a deliberate cleanup.
        "workdir_pruned",
        # A hypothesis moved to supported/refuted with the evidence that
        # decided it (loom.corpus.service.update_hypothesis).
        "corpus_hypothesis",
    }
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  session_id TEXT,
  seq INTEGER,          -- monotonic per session (WP3 SSE id / Last-Event-ID)
  kind TEXT,
  payload TEXT,         -- JSON
  created_at TEXT,
  PRIMARY KEY (session_id, seq)
);

CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT PRIMARY KEY,
  batch_id TEXT,
  source TEXT,
  task_text TEXT,
  analysis_yaml TEXT,
  manifest_dir TEXT,    -- anchor for file-backed analysis.yaml expected_results
  status TEXT,
  created_at TEXT,
  updated_at TEXT,
  -- active immutable plan revision a recovery loads without replanning (§4.3)
  active_plan_id TEXT,
  active_plan_revision INTEGER,
  -- The runtime marker of the agent era; every new session is 'agent'
  -- (spec §4.2). NULL is representable on purpose: the drive fails closed on a
  -- row whose creator never declared a runtime instead of guessing one.
  runtime TEXT DEFAULT 'agent'
);

CREATE INDEX IF NOT EXISTS idx_sessions_batch ON sessions (batch_id);

CREATE TABLE IF NOT EXISTS queue (
  session_id TEXT PRIMARY KEY,
  priority INTEGER,
  enqueued_at TEXT
);

CREATE TABLE IF NOT EXISTS hitl_pending (
  session_id TEXT,
  type TEXT,
  content TEXT,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS verdicts (
  session_id TEXT,
  verdict TEXT,
  thresholds TEXT,
  interventions_count INTEGER,
  category TEXT DEFAULT 'reproducibility',
  -- Per-metric evidence (JSON list of MetricResult): the inspector draws a
  -- bullet chart per row, so the operator sees why a verdict was reached
  -- without opening the full Markdown report.
  metrics TEXT,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS artifacts (
  session_id TEXT,
  kind TEXT,
  minio_key TEXT
);

CREATE TABLE IF NOT EXISTS costs (
  session_id TEXT,
  llm_provider TEXT,
  input_tokens INTEGER,
  output_tokens INTEGER,
  compute_seconds REAL
);

-- Pilot collaboration: a read-only, expiring link to one report. Only the
-- SHA-256 of the bearer token is stored, so a database leak does not leak links.
CREATE TABLE IF NOT EXISTS share_links (
  token_hash TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  actor TEXT,
  created_at TEXT,
  expires_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_share_session ON share_links (session_id);

-- Pilot audit trail: one row per human action, attributed to the configured
-- actor. Single-user today, but the structure is the RBAC-ready audit record.
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor TEXT,
  action TEXT,
  session_id TEXT,
  detail TEXT,
  created_at TEXT
);

-- On-demand assistant outputs: experiment design and biological
-- interpretation. session_id is NULL for a standalone design draft.
CREATE TABLE IF NOT EXISTS assistant_outputs (
  id TEXT PRIMARY KEY,
  session_id TEXT,
  kind TEXT,
  content TEXT,
  actor TEXT,
  created_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_assistant_session ON assistant_outputs (session_id);

-- Explore facts: one JSON payload per (session, kind). Kinds are data_profile,
-- decision, reference, chain, verification, results_digest (docs/pilot.md §5).
-- A table instead of columns keeps the session schema stable while the explore
-- layer evolves.
CREATE TABLE IF NOT EXISTS session_facts (
  session_id TEXT NOT NULL,
  kind TEXT NOT NULL,          -- one of FACT_KINDS (docs/pilot.md §6.3)
  revision INTEGER NOT NULL,   -- append-only: (session_id, kind, revision)
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (session_id, kind, revision)
);

-- Validated (pipeline, organism pack, data kind) combinations. A pipeline has
-- a global tier/status in the registry; "validated" for one combination is
-- what routing trusts (docs/pilot.md D5).
-- Agent journal (docs/agent-auto.md §8): append-only, one row per decision.
-- seq is monotonic per session; the same journal feeds the "why" view, loop
-- detection and the aggregates.
CREATE TABLE IF NOT EXISTS decisions (
  session_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  kind TEXT NOT NULL,            -- plan | step | tool_call | human | stop
  tool TEXT,
  action TEXT NOT NULL,
  inputs_hash TEXT,              -- content hash: cache key and loop signal
  rationale TEXT,
  cost_usd REAL NOT NULL DEFAULT 0,
  outcome TEXT NOT NULL,         -- ok | error | cache_hit | skipped
  artifacts TEXT,                -- JSON list of relative artifact paths
  skill TEXT,                    -- knowledge entry that led to the action
  PRIMARY KEY (session_id, seq)
);

-- Durable provider-visible transcript (spec section 4, Task 7): one row per
-- system/user/assistant/tool message. seq is the per-session order the provider
-- history is rebuilt from, so a restart sends the model the same conversation
-- instead of replaying observations. The assistant turn carries every tool call
-- it declared (tool_calls_json), and each call gets exactly one tool row.
CREATE TABLE IF NOT EXISTS agent_messages (
  session_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  role TEXT NOT NULL,            -- system | user | assistant | tool
  content TEXT NOT NULL DEFAULT '',
  tool_call_id TEXT,             -- tool role: the call this row answers
  tool_calls_json TEXT,          -- assistant role: JSON list of {id, name, args}
  created_at TEXT NOT NULL,
  PRIMARY KEY (session_id, seq)
);

-- Agent memory (spec §1.3): durable cross-session facts and preferences,
-- extracted after a session ends and injected into later prompts. kind is one
-- of fact|preference|skill_hint; session_id is the source session.
CREATE TABLE IF NOT EXISTS memories (
  id INTEGER PRIMARY KEY,
  session_id TEXT,
  run_id TEXT,
  kind TEXT NOT NULL,
  text TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
  text,
  content='memories',
  content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
  INSERT INTO memories_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
  INSERT INTO memories_fts(memories_fts, rowid, text) VALUES('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
  INSERT INTO memories_fts(memories_fts, rowid, text) VALUES('delete', old.id, old.text);
  INSERT INTO memories_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS agent_messages_fts USING fts5(
  session_id UNINDEXED,
  seq UNINDEXED,
  content
);

CREATE TRIGGER IF NOT EXISTS agent_messages_ai AFTER INSERT ON agent_messages BEGIN
  INSERT INTO agent_messages_fts(rowid, session_id, seq, content)
  VALUES (new.rowid, new.session_id, new.seq, new.content);
END;
CREATE TRIGGER IF NOT EXISTS agent_messages_ad AFTER DELETE ON agent_messages BEGIN
  DELETE FROM agent_messages_fts WHERE rowid = old.rowid;
END;
CREATE TRIGGER IF NOT EXISTS agent_messages_au AFTER UPDATE ON agent_messages BEGIN
  DELETE FROM agent_messages_fts WHERE rowid = old.rowid;
  INSERT INTO agent_messages_fts(rowid, session_id, seq, content)
  VALUES (new.rowid, new.session_id, new.seq, new.content);
END;

CREATE TABLE IF NOT EXISTS pipeline_validations (
  pipeline TEXT NOT NULL,
  organism_pack TEXT NOT NULL,
  data_kind TEXT NOT NULL,
  status TEXT NOT NULL,
  evidence_session_id TEXT,
  actor TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (pipeline, organism_pack, data_kind)
);

-- Serialized schema upgrades: the row is written under BEGIN IMMEDIATE so two
-- processes initializing the same old database cannot race an ADD COLUMN.
CREATE TABLE IF NOT EXISTS schema_version (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  version INTEGER NOT NULL
);

-- Immutable plan revisions (spec §4.3). plan_id is deterministic per logic, so
-- (plan_id, revision) is the identity of a stored body; old revisions are never
-- rewritten. sessions.active_plan_id/revision point at the executable one.
CREATE TABLE IF NOT EXISTS plans (
  plan_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  revision INTEGER NOT NULL CHECK (revision >= 1),
  plan_hash TEXT NOT NULL,
  body_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (plan_id, revision)
);

CREATE INDEX IF NOT EXISTS idx_plans_session ON plans (session_id, revision DESC);

-- Write-ahead RunRecord (spec §4.5): one row exists before the side effect.
-- UNIQUE(idempotency_key) prevents a duplicate side effect, while
-- UNIQUE(plan_id, revision, step_id, attempt) prevents two records for one
-- retry slot even when a caller passes a different key.
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  plan_id TEXT NOT NULL,
  revision INTEGER NOT NULL CHECK (revision >= 1),
  step_id TEXT NOT NULL,
  attempt INTEGER NOT NULL CHECK (attempt >= 1),
  tool_call_id TEXT,
  idempotency_key TEXT NOT NULL UNIQUE,
  owner_instance_id TEXT,
  boot_id TEXT,
  heartbeat_at TEXT,
  state TEXT NOT NULL,
  verification_state TEXT NOT NULL,
  request_json TEXT,
  result_json TEXT,
  work_dir TEXT NOT NULL,
  launch_lock TEXT,
  pid INTEGER,
  exit_code INTEGER,
  inputs_hash TEXT,
  input_manifest TEXT,
  outputs_json TEXT,
  output_hashes_frozen INTEGER NOT NULL DEFAULT 0 CHECK (output_hashes_frozen IN (0, 1)),
  started_at TEXT,
  finished_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  error TEXT,
  UNIQUE (plan_id, revision, step_id, attempt)
);

CREATE INDEX IF NOT EXISTS idx_runs_session ON runs (session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_runs_state ON runs (session_id, state);

-- One execution driver per session (spec §4.2). The lease is the cross-process
-- mutex; a stale owner is reclaimed only after expires_at has passed.
CREATE TABLE IF NOT EXISTS execution_leases (
  session_id TEXT PRIMARY KEY,
  owner_instance_id TEXT NOT NULL,
  boot_id TEXT NOT NULL,
  heartbeat_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);

-- Scheduled tasks (Task 6a, spec §2.4): one-shot 'at' and fixed-rate
-- 'every' rows the queue worker's tick turns into sessions.
CREATE TABLE IF NOT EXISTS scheduled_tasks (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,           -- at | every
  at TEXT,                      -- ISO datetime, kind=at
  every_minutes INTEGER,        -- interval minutes, kind=every
  task_text TEXT NOT NULL,
  next_run_at TEXT NOT NULL,    -- ISO datetime of the next fire
  created_at TEXT NOT NULL
);

-- Inbox notifications (Task 6a): a finished background job or a fired
-- schedule pings the pilot Inbox. Content is a JSON payload; a row is
-- visible through list_hitl_inbox while its session row exists.
CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  kind TEXT NOT NULL,           -- job_done | schedule_fired
  content TEXT NOT NULL,        -- JSON
  created_at TEXT NOT NULL
);

-- Typed research corpus (spec §8.2): metadata rows only. The payload is a
-- small typed JSON body; bulk data (notebooks, PDFs, downloads) is an
-- artifact on disk and only its path + sha256 enters the corpus.
CREATE TABLE IF NOT EXISTS corpus_entities (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  topic_id TEXT,
  session_id TEXT,
  step_id TEXT,
  created_at TEXT NOT NULL,
  payload TEXT NOT NULL         -- JSON, ≤ 4 KiB (loom.corpus.models)
);
CREATE INDEX IF NOT EXISTS idx_corpus_entities_topic ON corpus_entities (topic_id);
CREATE INDEX IF NOT EXISTS idx_corpus_entities_session ON corpus_entities (session_id);
CREATE INDEX IF NOT EXISTS idx_corpus_entities_kind ON corpus_entities (kind);

-- Directed relations between entities: claim→paper, hypothesis→claim, ...
CREATE TABLE IF NOT EXISTS corpus_links (
  src_id TEXT NOT NULL,
  dst_id TEXT NOT NULL,
  rel TEXT NOT NULL,
  PRIMARY KEY (src_id, dst_id, rel)
);

CREATE TABLE IF NOT EXISTS corpus_topics (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  question TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  -- The last attachment summary of a session in this topic (spec §8.4): the
  -- topic keeps what its sessions fixed instead of only their entity counts.
  summary TEXT NOT NULL DEFAULT ''
);

-- Promotion proposals (spec §11): the agent proposes an algorithm promotion,
-- a human approves it, and only then does the target file appear. A pending
-- row never touches the filesystem, and the algorithm stays in
-- corpus_entities either way (nothing is deleted by a promotion).
CREATE TABLE IF NOT EXISTS corpus_promotions (
  id TEXT PRIMARY KEY,
  algorithm_id TEXT NOT NULL,
  session_id TEXT,
  target TEXT NOT NULL,           -- skill | pipeline | chain_step
  status TEXT NOT NULL,           -- pending | approved
  slug TEXT NOT NULL,
  payload TEXT NOT NULL,          -- JSON proposal (target_path, sha256, ...)
  created_at TEXT NOT NULL,
  approved_at TEXT,
  approved_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_corpus_promotions_algorithm ON corpus_promotions (algorithm_id);
"""


def _migrate_costs_drop_cost_usd(conn: sqlite3.Connection) -> None:
    """Drop the legacy ``costs.cost_usd`` column from pre-existing databases.

    New databases are created without the column (see ``_SCHEMA``). Databases
    created before the tokens-only change still carry it; it is nullable and
    unused, so leaving it in place is harmless, but dropping it keeps old and
    new schemas identical. ``ALTER TABLE ... DROP COLUMN`` needs SQLite ≥ 3.35;
    on older versions the leftover column is simply ignored.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(costs)")}
    if "cost_usd" not in columns:
        return
    with contextlib.suppress(sqlite3.OperationalError):
        # Older SQLite cannot drop columns; the nullable, unused column is
        # harmless and inserts/selects that omit it keep working.
        conn.execute("ALTER TABLE costs DROP COLUMN cost_usd")


def _migrate_sessions_add_manifest_dir(conn: sqlite3.Connection) -> None:
    """Add sessions.manifest_dir to databases created before it existed.

    CREATE TABLE IF NOT EXISTS leaves an existing table untouched, so a
    database from an earlier release needs the explicit column migration.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    if "manifest_dir" not in columns:
        conn.execute("ALTER TABLE sessions ADD COLUMN manifest_dir TEXT")


#: Columns added by the pilot release. ``mode`` defaults to ``explore`` for
#: pre-existing rows: nothing that already ran can claim a reproduce verdict.
_PILOT_COLUMNS: dict[str, str] = {
    "mode": "TEXT NOT NULL DEFAULT 'explore'",
    "data_dir": "TEXT",
    "actor": "TEXT",
    "pipeline_name": "TEXT",
    "legal_hold": "INTEGER NOT NULL DEFAULT 0",
    # docs/agent-auto.md §4: how the agent runs this session — auto (runs to
    # the end), manual (pauses after every step) or explore (no agent loop:
    # the human confirms the selector's pipeline before compute).
    "agent_mode": "TEXT NOT NULL DEFAULT 'auto'",
}


def _migrate_verdicts_add_category(conn: sqlite3.Connection) -> None:
    """Add verdicts.category to databases created before QC verdicts."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(verdicts)")}
    if "category" not in columns:
        conn.execute("ALTER TABLE verdicts ADD COLUMN category TEXT DEFAULT 'reproducibility'")


def _migrate_session_facts_append_only(conn: sqlite3.Connection) -> None:
    """Give session_facts a revision, so history survives (docs/pilot.md §6.3).

    Older databases store one mutable row per (session_id, kind). The table is
    rebuilt because SQLite cannot change a primary key in place; the existing
    rows become revision 1 of their kind. Statements are executed one by one
    (not executescript, which would commit the surrounding migration lock).
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(session_facts)")}
    if "revision" in columns:
        return
    for statement in (
        """
        CREATE TABLE session_facts_append_only (
          session_id TEXT NOT NULL,
          kind TEXT NOT NULL,
          revision INTEGER NOT NULL,
          payload TEXT NOT NULL,
          created_at TEXT NOT NULL,
          PRIMARY KEY (session_id, kind, revision)
        )
        """,
        """
        INSERT INTO session_facts_append_only (session_id, kind, revision, payload, created_at)
          SELECT session_id, kind, 1, payload, created_at FROM session_facts
        """,
        "DROP TABLE session_facts",
        "ALTER TABLE session_facts_append_only RENAME TO session_facts",
    ):
        conn.execute(statement)


def _migrate_sessions_add_pilot_columns(conn: sqlite3.Connection) -> None:
    """Add the pilot columns to a database created by an earlier release."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    for name, declaration in _PILOT_COLUMNS.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE sessions ADD COLUMN {name} {declaration}")


#: Columns of the durable execution core (spec §4.2/§4.3).
_EXECUTION_COLUMNS: dict[str, str] = {
    "active_plan_id": "TEXT",
    "active_plan_revision": "INTEGER",
    # The column stays nullable so a creator that never declared a runtime
    # leaves a row the drive refuses to guess about.
    "runtime": "TEXT DEFAULT 'agent'",
}


def _migrate_sessions_add_execution_columns(conn: sqlite3.Connection) -> None:
    """Add the plan pointer and runtime marker to an existing sessions table."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    for name, declaration in _EXECUTION_COLUMNS.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE sessions ADD COLUMN {name} {declaration}")


def _migrate_memories_add_run_id(conn: sqlite3.Connection) -> None:
    """Add memories.run_id for evidence-backed domain memories."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(memories)")}
    if "run_id" not in columns:
        conn.execute("ALTER TABLE memories ADD COLUMN run_id TEXT")


def _migrate_verdicts_add_metrics(conn: sqlite3.Connection) -> None:
    """Add verdicts.metrics (per-metric evidence) to older databases."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(verdicts)")}
    if "metrics" not in columns:
        conn.execute("ALTER TABLE verdicts ADD COLUMN metrics TEXT")


def _migrate_corpus_topics_add_summary(conn: sqlite3.Connection) -> None:
    """Add corpus_topics.summary (the closing attachment summary, spec §8.4)."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(corpus_topics)")}
    if "summary" not in columns:
        conn.execute("ALTER TABLE corpus_topics ADD COLUMN summary TEXT NOT NULL DEFAULT ''")


#: FTS5 index over the corpus payloads (spec §8.2). corpus_entities.id is a
#: TEXT uuid, while an external-content FTS5 table keys on an INTEGER rowid:
#: the index follows the implicit rowid of the table instead. The unicode61
#: tokenizer folds case for every script, which SQLite lower() does not.
_CORPUS_ENTITIES_FTS_DDL: tuple[str, ...] = (
    """CREATE VIRTUAL TABLE IF NOT EXISTS corpus_entities_fts USING fts5(
  payload,
  content='corpus_entities',
  content_rowid='rowid',
  tokenize="unicode61 remove_diacritics 2"
)""",
    """CREATE TRIGGER IF NOT EXISTS corpus_entities_ai AFTER INSERT ON corpus_entities BEGIN
  INSERT INTO corpus_entities_fts(rowid, payload) VALUES (new.rowid, new.payload);
END""",
    """CREATE TRIGGER IF NOT EXISTS corpus_entities_ad AFTER DELETE ON corpus_entities BEGIN
  INSERT INTO corpus_entities_fts(corpus_entities_fts, rowid, payload)
  VALUES('delete', old.rowid, old.payload);
END""",
    """CREATE TRIGGER IF NOT EXISTS corpus_entities_au AFTER UPDATE ON corpus_entities BEGIN
  INSERT INTO corpus_entities_fts(corpus_entities_fts, rowid, payload)
  VALUES('delete', old.rowid, old.payload);
  INSERT INTO corpus_entities_fts(rowid, payload) VALUES (new.rowid, new.payload);
END""",
)


def _migrate_corpus_entities_fts(conn: sqlite3.Connection) -> None:
    """Add the corpus FTS5 index and index the rows already stored.

    The index is external-content, so it starts empty on an older database:
    the rebuild belongs to the upgrade, otherwise search would keep falling
    back to the substring scan this index replaces.
    """
    for statement in _CORPUS_ENTITIES_FTS_DDL:
        conn.execute(statement)
    conn.execute("INSERT INTO corpus_entities_fts(corpus_entities_fts) VALUES('rebuild')")


#: Ordered, idempotent schema upgrades. A database without a schema_version row
#: is version 0 and runs them all; each function checks its own columns, so the
#: list is safe to re-run after a crash between the ALTER and the commit.
_MIGRATIONS: tuple[tuple[int, Callable[[sqlite3.Connection], None]], ...] = (
    (1, _migrate_sessions_add_manifest_dir),
    (1, _migrate_sessions_add_pilot_columns),
    (1, _migrate_sessions_add_execution_columns),
    (1, _migrate_session_facts_append_only),
    (1, _migrate_verdicts_add_category),
    (1, _migrate_costs_drop_cost_usd),
    # v2: evidence-backed memories. Existing v1 databases must run it too,
    # so it cannot share the v1 version number (migrations are version-gated).
    (2, _migrate_memories_add_run_id),
    # v4: per-metric verdict evidence, drawn as bullet charts in the inspector.
    (4, _migrate_verdicts_add_metrics),
    # v5: the topic keeps the closing attachment summary of its sessions (§8.4).
    (5, _migrate_corpus_topics_add_summary),
    # v6: corpus search folds non-ASCII case and ranks by bm25 (FTS5 index).
    (6, _migrate_corpus_entities_fts),
)


def _fts_query(query: str) -> str:
    """Sanitize a user query into an FTS5 OR expression over word tokens."""
    tokens = [tok for tok in re.findall(r"\w+", query.lower()) if tok]
    return " OR ".join(f'"{tok}"' for tok in tokens)


def _now() -> str:
    """Current time as an ISO-8601 UTC string."""
    return datetime.now(UTC).isoformat()


def _expires_at(ttl_seconds: float) -> str:
    """Lease expiry timestamp; a non-positive ttl would never exclude an owner."""
    if not ttl_seconds > 0:
        raise ValueError(f"lease ttl must be positive, got {ttl_seconds!r}")
    return (datetime.now(UTC) + timedelta(seconds=ttl_seconds)).isoformat()


def _fact_payload(text: str) -> dict:
    """Decode a stored fact payload; a corrupt payload never crashes a read.

    The raw text stays visible under "raw" so a hand-edited row can be
    diagnosed instead of taking the report down with it.
    """
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"raw": text}


#: Pseudo-provider label of the costs row that carries only the session's
#: wall-clock compute time (WP6 ``compute_seconds``, §11) — no tokens, no
#: cost. Excluded from ``get_cost_summary().by_provider`` (T11.2); the same
#: constant is used by the runner service when writing the row.
COMPUTE_PROVIDER = "compute"

_P = ParamSpec("_P")
_R = TypeVar("_R")


def _rollback_on_error(
    method: Callable[Concatenate[SessionStore, _P], _R],
) -> Callable[Concatenate[SessionStore, _P], _R]:
    """Roll back a legacy write that raises, so the shared connection stays clean.

    Legacy methods execute and commit without an explicit transaction. Without
    this guard a caught IntegrityError/SQLITE_BUSY leaves an implicit
    transaction open on the shared connection; the next write_transaction would
    otherwise join it and never commit (a durability hole). The outer lock is
    reentrant, so it is still held when the body unwinds and the rollback runs
    without a window for another thread's transaction to be rolled back.
    """

    @functools.wraps(method)
    def wrapper(self: SessionStore, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        with self._lock:
            savepoint = self._enter_legacy_savepoint()
            try:
                result = method(self, *args, **kwargs)
            except BaseException:
                self._exit_legacy_savepoint(savepoint, rollback=True)
                raise
            else:
                self._exit_legacy_savepoint(savepoint, rollback=False)
                return result

    return wrapper


class SessionStore:
    """SQLite-backed session store (tech-spec §11).

    Args:
        db_path: Path to the sqlite database file, or ``":memory:"`` for
            an ephemeral in-memory database (tests).

    """

    def __init__(self, db_path: str) -> None:
        # Concurrent first opens (several workers, a migration already running)
        # contend on the schema write lock; SQLite's 5 s default busy timeout is
        # short enough to fail under load, so wait a deployment-sized interval.
        # Resolved once: a reader opened later must name the same file the
        # writer connected to, not whatever cwd happens to be then.
        self._path = ":memory:" if db_path == ":memory:" else str(Path(db_path).resolve())
        self._conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
        #: Set once WAL is confirmed: without it a read-only connection would
        #: take the same lock the writer holds and buy nothing.
        self._wal = False
        self._conn.row_factory = sqlite3.Row
        # Per-thread read-only connections: in WAL mode readers neither block
        # the writer nor each other, while every reader on the single writer
        # connection queued behind the lock.
        self._readers = threading.local()
        self._reader_pool: list[sqlite3.Connection] = []
        self._reader_lock = threading.Lock()
        # Reentrant: dependent stores (PlanStore/RunLedger) compose their writes
        # through write_transaction/locked, which re-enter the same lock.
        self._lock = threading.RLock()
        # Number of our own nested write_transaction blocks; 0 means any open
        # implicit transaction belongs to a legacy writer and is not ours.
        self._tx_depth = 0
        # Savepoints opened around legacy writes composed inside a transaction.
        self._savepoints: list[str] = []
        self._savepoint_seq = 0
        with self._lock:
            # WAL for file databases; silently a no-op ("memory") for :memory:.
            self._enable_wal()
            mode = self._conn.execute("PRAGMA journal_mode").fetchone()[0]
            # SQLite may silently keep "delete" (an unsupported filesystem),
            # so the premise of the reader pool is checked, not assumed.
            self._wal = str(mode).lower() == "wal"
            # CREATE TABLE IF NOT EXISTS is idempotent and must not run inside
            # the migration transaction: executescript commits implicitly.
            self._conn.executescript(_SCHEMA)
            self._migrate()
            with self.write_transaction():
                self._conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                self._conn.execute(
                    "INSERT INTO agent_messages_fts(rowid, session_id, seq, content)"
                    " SELECT rowid, session_id, seq, content FROM agent_messages"
                    " WHERE rowid NOT IN (SELECT rowid FROM agent_messages_fts)"
                )

    def _query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        """Run a read-only query on the thread reader, else under the lock.

        The two paths return the same rows; the reader one just never waits
        for a writer to finish.
        """
        # Inside an open write transaction the writer holds rows no other
        # connection can see yet: reading them from a reader would silently
        # change what a caller sees mid-transaction.
        reader = self.reader() if self._tx_depth == 0 else None
        if reader is not None:
            return reader.execute(sql, params).fetchall()
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def reader(self) -> sqlite3.Connection | None:
        """A read-only connection for this thread, or None when unavailable.

        The writer connection is serialized by a lock, so a journal replay or
        a UI poll used to wait for an in-flight transcript write. A read-only
        connection sees the last committed snapshot (WAL) and is never
        blocked by the writer. Callers fall back to the locked connection when
        the database cannot be opened read-only (an in-memory store, a
        platform without URI support), so the behaviour is unchanged there.
        """
        existing = getattr(self._readers, "conn", None)
        if existing is not None:
            return existing
        if self._path == ":memory:" or not self._wal:
            # Without WAL a reader takes the same lock the writer holds, so it
            # buys nothing and only adds a connection.
            return None
        try:
            uri = f"{Path(self._path).as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
        except (OSError, sqlite3.Error, ValueError):
            return None
        self._readers.conn = conn
        with self._reader_lock:
            self._reader_pool.append(conn)
            # Threads come and go (a StreamingResponse may run on a pooled
            # one): keep the newest few instead of one fd per thread ever seen.
            while len(self._reader_pool) > _MAX_READERS:
                stale = self._reader_pool.pop(0)
                with suppress(sqlite3.Error):
                    stale.close()
        return conn

    def close_readers(self) -> None:
        """Close every read-only connection this store opened (idempotent)."""
        # The calling thread caches its reader in thread-local storage: leaving
        # it there hands out a closed connection on the next _query.
        self._readers.conn = None
        with self._reader_lock:
            readers, self._reader_pool = self._reader_pool, []
        for conn in readers:
            with suppress(sqlite3.Error):
                conn.close()

    def _enable_wal(self) -> None:
        """Switch to WAL, waiting out a concurrent schema writer.

        Changing journal_mode takes an exclusive lock and SQLite does not run
        the busy handler for it, so another process migrating the same old
        database fails it immediately with "database is locked". Retry briefly
        instead of failing the whole open: the writer finishes in milliseconds.
        """
        for attempt in range(_WAL_ATTEMPTS):
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == _WAL_ATTEMPTS - 1:
                    raise
                time.sleep(min(0.02 * (attempt + 1), 0.25))

    def _migrate(self) -> None:
        """Apply pending schema upgrades under one cross-process write lock.

        Two processes initializing the same old database would otherwise both
        read "column missing" and both ALTER it (duplicate column). BEGIN
        IMMEDIATE serializes them; the schema_version row records the result.
        """
        with self.write_transaction():
            row = self._conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
            current = int(row["version"]) if row is not None else 0
            if current > SCHEMA_VERSION:
                raise RuntimeError(
                    f"database schema version {current} is newer than supported {SCHEMA_VERSION}"
                )
            for version, migration in _MIGRATIONS:
                if version > current:
                    migration(self._conn)
            self._conn.execute(
                "INSERT INTO schema_version (id, version) VALUES (1, ?)"
                " ON CONFLICT(id) DO UPDATE SET version = excluded.version",
                (SCHEMA_VERSION,),
            )

    # -- transactions and sequences ------------------------------------------

    @contextlib.contextmanager
    def locked(self) -> Iterator[sqlite3.Connection]:
        """Hold the store lock and yield the shared connection for reads."""
        with self._lock:
            yield self._conn

    @contextlib.contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Run one serialized write transaction on the shared connection.

        The outermost block takes BEGIN IMMEDIATE and commits (or rolls back)
        exactly once. A nested block uses a SAVEPOINT, so an inner failure can
        be rolled back and caught without discarding already-applied outer
        work; Task 4 composes freeze/verify/finish this way.

        If the connection carries an implicit transaction this store did not
        open (a legacy writer failed after an execute and its exception was
        caught), that transaction is rolled back first: it must never be
        committed by an unrelated later write.
        """
        with self._lock:
            if self._tx_depth > 0:
                self._tx_depth += 1
                savepoint = f"loom_sp_{self._tx_depth}"
                self._conn.execute(f"SAVEPOINT {savepoint}")
                try:
                    yield self._conn
                except BaseException:
                    with contextlib.suppress(sqlite3.Error):
                        self._conn.execute(f"ROLLBACK TO {savepoint}")
                        self._conn.execute(f"RELEASE {savepoint}")
                    self._tx_depth -= 1
                    raise
                else:
                    try:
                        self._conn.execute(f"RELEASE {savepoint}")
                    finally:
                        self._tx_depth -= 1
                return

            if self._conn.in_transaction:
                self._conn.rollback()
            self._conn.execute("BEGIN IMMEDIATE")
            self._tx_depth = 1
            try:
                yield self._conn
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
            finally:
                self._tx_depth = 0

    def _commit(self) -> None:
        """Commit a legacy write unless an enclosing write_transaction owns it.

        Legacy writers keep their execute+commit shape, but composing one inside
        write_transaction must not commit the outer block early.
        """
        if self._tx_depth > 0:
            return
        self._conn.commit()

    def _rollback(self) -> None:
        """Roll back the current unit of work, depth-aware.

        Outside write_transaction this is a full transaction rollback. Inside
        one it rolls back to the savepoint opened for the legacy call, so
        earlier outer writes survive a caught legacy failure.
        """
        if self._tx_depth > 0:
            if self._savepoints:
                savepoint = self._savepoints[-1]
                with contextlib.suppress(sqlite3.Error):
                    self._conn.execute(f"ROLLBACK TO {savepoint}")
            return
        self._conn.rollback()

    def _enter_legacy_savepoint(self) -> str | None:
        """Open a savepoint for a legacy write composed inside a transaction."""
        if self._tx_depth == 0:
            return None
        self._savepoint_seq += 1
        savepoint = f"loom_legacy_sp_{self._savepoint_seq}"
        self._conn.execute(f"SAVEPOINT {savepoint}")
        self._savepoints.append(savepoint)
        return savepoint

    def _exit_legacy_savepoint(self, savepoint: str | None, *, rollback: bool) -> None:
        """Release (or roll back and release) a legacy savepoint.

        The body may already have rolled back to it via _rollback(); all
        cleanup is idempotent and never touches an outer transaction.
        """
        if savepoint is None:
            if self._tx_depth == 0 and self._conn.in_transaction:
                self._conn.rollback()
            return
        with contextlib.suppress(sqlite3.Error):
            if rollback:
                self._conn.execute(f"ROLLBACK TO {savepoint}")
            self._conn.execute(f"RELEASE {savepoint}")
        if self._savepoints and self._savepoints[-1] == savepoint:
            self._savepoints.pop()
        elif savepoint in self._savepoints:
            self._savepoints.remove(savepoint)

    def next_session_seq(self, session_id: str, table: SequenceTable) -> int:
        """Allocate the next per-session seq for an allowlisted journal table.

        Must be called while the write transaction is open: the MAX read, the
        payload INSERT and the commit then form one serialized unit, so two
        connections cannot observe the same value. The table is chosen by enum,
        never by caller-supplied SQL text.

        Raises:
            TypeError: If table is not a :class:SequenceTable.
            RuntimeError: If no write transaction is open.

        """
        if not isinstance(table, SequenceTable):
            raise TypeError(f"table must be a SequenceTable, got {type(table).__name__}")
        if not self._conn.in_transaction:
            raise RuntimeError(
                "next_session_seq must be called inside SessionStore.write_transaction()"
            )
        table_name = _SEQUENCE_TABLES[table]
        row = self._conn.execute(
            f"SELECT COALESCE(MAX(seq), 0) + 1 FROM {table_name} WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row[0])

    # -- sessions -------------------------------------------------------------

    @_rollback_on_error
    def create_session(
        self,
        session_id: str,
        source: str,
        task_text: str | None = None,
        analysis_yaml: str | None = None,
        batch_id: str | None = None,
        manifest_dir: str | None = None,
        *,
        mode: str = "explore",
        data_dir: str | None = None,
        actor: str | None = None,
        pipeline_name: str | None = None,
        agent_mode: str = "auto",
        runtime: str | None = "agent",
    ) -> None:
        """Insert a new session row with ``status='pending'``.

        ``mode`` is the pilot's trust contract: ``reproduce`` runs an explicit
        manifest and may carry an authoritative verdict; ``explore`` runs are
        explicitly non-authoritative. ``agent_mode`` is the run mode the operator
        picked (docs/agent-auto.md §4); it stays fixed for the session's life.
        ``runtime`` is written with the row, so recovery routes on the recorded
        marker instead of guessing (spec §4.2). None records "the creator did not
        declare one": the drive then stops for a human instead of choosing a path.
        """
        if runtime is not None and runtime not in SESSION_RUNTIMES:
            raise ValueError(
                f"invalid runtime {runtime!r}: expected one of {sorted(SESSION_RUNTIMES)}"
            )
        run_mode = str(agent_mode or "").strip().lower()
        now = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO sessions (session_id, batch_id, source, task_text,"
                " analysis_yaml, manifest_dir, status, created_at, updated_at,"
                " mode, data_dir, actor, pipeline_name, agent_mode, runtime)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    batch_id,
                    source,
                    task_text,
                    analysis_yaml,
                    manifest_dir,
                    "pending",
                    now,
                    now,
                    mode,
                    data_dir,
                    actor,
                    pipeline_name,
                    run_mode,
                    runtime,
                ),
            )
            self._commit()

    def get_session(self, session_id: str) -> dict | None:
        """Return the session row as a dict, or ``None`` if unknown."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    @_rollback_on_error
    def update_task(
        self, session_id: str, task_text: str | None = None, analysis_yaml: str | None = None
    ) -> None:
        """Persist the submitted task on an existing session row (WP2).

        Only the provided fields are overwritten (``None`` keeps the old value).

        Raises:
            ValueError: Unknown session.

        """
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE sessions SET task_text = COALESCE(?, task_text),"
                " analysis_yaml = COALESCE(?, analysis_yaml), updated_at = ?"
                " WHERE session_id = ?",
                (task_text, analysis_yaml, _now(), session_id),
            )
            self._commit()
        if cursor.rowcount == 0:
            raise ValueError(f"unknown session: {session_id}")

    @_rollback_on_error
    def claim_task_and_enqueue(
        self,
        session_id: str,
        *,
        task_text: str | None = None,
        analysis_yaml: str | None = None,
        priority: int,
    ) -> bool:
        """Persist a submitted task and enqueue it, atomically (P2-11).

        The previous handler flow was read-status → check → update → enqueue,
        i.e. a TOCTOU race: two concurrent ``POST /sessions/{id}/task`` calls
        could both see ``pending`` and both enqueue the session (double
        dispatch, wasted Nextflow launch). The status check and the queue
        insert now happen in one transaction guarded by the store lock.

        The conditional UPDATE is the claim: it succeeds only while the
        session is ``pending``. A pending session may already be queued —
        that is the normal "waiting for a free slot" state — so a corrected
        re-submit updates the stored task in place instead of being refused.
        ``queue.session_id`` is the primary key and the insert is
        ``ON CONFLICT ... DO UPDATE``, so there is never more than one queue
        row per session. Once :meth:`dequeue` atomically claims the entry
        (deleting it and flipping the status to ``running``) the claim fails.

        Args:
            session_id: Session to dispatch.
            task_text: Natural-language task to store (``None`` keeps the old).
            analysis_yaml: analysis.yaml payload to store (``None`` keeps the old).
            priority: Queue priority (0 = interactive, 10 = batch).

        Returns:
            ``True`` when the session was ``pending`` and is now queued;
            ``False`` when it is unknown or was already dispatched.

        """
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE sessions SET task_text = COALESCE(?, task_text),"
                " analysis_yaml = COALESCE(?, analysis_yaml), updated_at = ?"
                " WHERE session_id = ? AND status = 'pending'",
                (task_text, analysis_yaml, _now(), session_id),
            )
            if cursor.rowcount == 0:
                self._rollback()
                return False
            self._conn.execute(
                "INSERT INTO queue (session_id, priority, enqueued_at) VALUES (?, ?, ?)"
                " ON CONFLICT(session_id) DO UPDATE SET priority = excluded.priority,"
                " enqueued_at = excluded.enqueued_at",
                (session_id, priority, _now()),
            )
            self._commit()
        return True

    @_rollback_on_error
    def create_batch_sessions(
        self,
        entries: list[tuple[str, str]],
        *,
        batch_id: str,
        priority: int,
        modes: list[str] | None = None,
        pipelines: list[str | None] | None = None,
        actor: str | None = None,
    ) -> None:
        """Insert N sessions and their queue rows in ONE transaction (§9.1).

        A failure halfway through a batch must not leave orphaned sessions in
        the queue: either the whole batch exists or none of it does. Every row
        records the one runtime there is, exactly like create_session.
        """
        now = _now()
        with self._lock:
            try:
                for index, (session_id, analysis_yaml) in enumerate(entries):
                    self._conn.execute(
                        "INSERT INTO sessions (session_id, batch_id, source, task_text,"
                        " analysis_yaml, status, created_at, updated_at, mode, actor,"
                        " pipeline_name, runtime) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            session_id,
                            batch_id,
                            "batch",
                            None,
                            analysis_yaml,
                            "pending",
                            now,
                            now,
                            (modes[index] if modes else "explore"),
                            actor,
                            pipelines[index] if pipelines else None,
                            "agent",
                        ),
                    )
                    self._conn.execute(
                        "INSERT INTO queue (session_id, priority, enqueued_at) VALUES (?, ?, ?)",
                        (session_id, priority, now),
                    )
                self._commit()
            except Exception:
                self._rollback()
                raise

    @_rollback_on_error
    def update_status(self, session_id: str, status: str) -> None:
        """Set ``sessions.status`` (one of SESSION_STATUSES) and bump updated_at.

        Raises:
            ValueError: If ``status`` is not an allowed lifecycle status.

        """
        if status not in SESSION_STATUSES:
            raise ValueError(
                f"invalid status {status!r}: expected one of {sorted(SESSION_STATUSES)}"
            )
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE sessions SET status = ?, updated_at = ? WHERE session_id = ?",
                (status, _now(), session_id),
            )
            self._commit()
        if cursor.rowcount == 0:
            raise ValueError(f"unknown session: {session_id}")

    @_rollback_on_error
    def cancel_if_active(self, session_id: str) -> str:
        """Move a session to ``cancelled`` unless it is already terminal.

        The conditional UPDATE is the claim: a session that reached
        ``done``/``failed``/``cancelled`` between the caller's status read and
        this write keeps its terminal status instead of being regressed to
        ``cancelled`` by a cancel that raced the finish.

        Returns:
            The resulting status: ``cancelled`` when applied, or the terminal
            status the row already had.

        Raises:
            ValueError: Unknown session.

        """
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET status = 'cancelled', updated_at = ?"
                " WHERE session_id = ? AND status NOT IN ('done', 'failed', 'cancelled')",
                (_now(), session_id),
            )
            self._commit()
            row = self._conn.execute(
                "SELECT status FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            raise ValueError(f"unknown session: {session_id}")
        return str(row["status"])

    def list_sessions(self, status: str | None = None) -> list[dict]:
        """List sessions, optionally filtered by status (newest first)."""
        query = "SELECT * FROM sessions"
        params: tuple = ()
        if status is not None:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY created_at DESC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    # -- scheduled tasks (Task 6a, spec §2.4) ---------------------------------

    @_rollback_on_error
    def create_schedule(
        self,
        schedule_id: str,
        *,
        kind: str,
        task_text: str,
        next_run_at: str,
        at: str | None = None,
        every_minutes: int | None = None,
    ) -> None:
        """Insert one scheduled task row (body validation is the scheduler's)."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO scheduled_tasks (id, kind, at, every_minutes, task_text,"
                " next_run_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (schedule_id, kind, at, every_minutes, task_text, next_run_at, _now()),
            )
            self._commit()

    def list_schedules(self) -> list[dict]:
        """Every scheduled task, soonest fire first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM scheduled_tasks ORDER BY next_run_at, id"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_schedule(self, schedule_id: str) -> dict | None:
        """One scheduled task row, or None when unknown/deleted."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM scheduled_tasks WHERE id = ?", (schedule_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    @_rollback_on_error
    def delete_schedule(self, schedule_id: str) -> bool:
        """Remove one scheduled task; False when it was already gone."""
        with self._lock:
            cursor = self._conn.execute("DELETE FROM scheduled_tasks WHERE id = ?", (schedule_id,))
            self._commit()
        return cursor.rowcount > 0

    @_rollback_on_error
    def reschedule(self, schedule_id: str, next_run_at: str) -> bool:
        """Move the next fire of a recurring task; False when unknown."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE scheduled_tasks SET next_run_at = ? WHERE id = ?",
                (next_run_at, schedule_id),
            )
            self._commit()
        return cursor.rowcount > 0

    @_rollback_on_error
    def claim_schedule_fire(
        self, schedule_id: str, expected_next_run_at: str, advance_to: str | None
    ) -> bool:
        """Atomically claim one due fire of a scheduled task (CAS on its row).

        The conditional UPDATE/DELETE applies only while the row still carries
        the ``next_run_at`` the tick read, so a second tick (or a parallel
        DELETE) either wins the fire or observes the winner's result — never
        both. ``advance_to=None`` consumes a one-shot ``at`` row.

        Composable: called inside :meth:`write_transaction` the claim commits
        together with the session the fire creates.

        Returns:
            True when the claim applied; False when the row moved or is gone.

        """
        with self._lock:
            if advance_to is None:
                cursor = self._conn.execute(
                    "DELETE FROM scheduled_tasks WHERE id = ? AND next_run_at = ?",
                    (schedule_id, expected_next_run_at),
                )
            else:
                cursor = self._conn.execute(
                    "UPDATE scheduled_tasks SET next_run_at = ? WHERE id = ? AND next_run_at = ?",
                    (advance_to, schedule_id, expected_next_run_at),
                )
            self._commit()
        return cursor.rowcount > 0

    # -- explore facts / validations (docs/pilot.md §5) -----------------------

    @_rollback_on_error
    def set_fact(self, session_id: str, kind: str, payload: Mapping[str, object] | str) -> int:
        """Append a new revision of one explore fact; return its revision.

        Facts are append-only (docs/pilot.md §6.3): a second write for the same
        kind keeps the previous value as an earlier revision. The current
        value is read with get_fact / get_facts; the audit trail of revisions
        with get_fact_history.

        The payload is stored as JSON text; a string is stored verbatim (the
        caller owns serialization). Facts are small (profile, decision,
        digest) — bulk data belongs in artifacts.

        Raises:
            ValueError: If kind is not one of FACT_KINDS.
        """
        if kind not in FACT_KINDS:
            raise ValueError(f"invalid fact kind {kind!r}: expected one of {sorted(FACT_KINDS)}")
        text = (
            payload
            if isinstance(payload, str)
            else json.dumps(payload, ensure_ascii=False, sort_keys=True)
        )
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO session_facts (session_id, kind, revision, payload, created_at)"
                " VALUES (?, ?, (SELECT COALESCE(MAX(revision), 0) + 1"
                "                 FROM session_facts WHERE session_id = ? AND kind = ?), ?, ?)",
                (session_id, kind, session_id, kind, text, _now()),
            )
            self._commit()
            return int(cursor.lastrowid or 0)

    def get_fact(self, session_id: str, kind: str) -> dict | None:
        """Return the latest revision of one fact, or None when never written."""
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM session_facts WHERE session_id = ? AND kind = ?"
                " ORDER BY revision DESC LIMIT 1",
                (session_id, kind),
            ).fetchone()
        return None if row is None else _fact_payload(row["payload"])

    def get_facts(self, session_id: str) -> dict[str, dict]:
        """Latest revision of every fact of a session, keyed by kind."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind, payload FROM session_facts AS fact"
                " WHERE fact.session_id = ?"
                "   AND fact.revision = (SELECT MAX(latest.revision)"
                "                        FROM session_facts AS latest"
                "                        WHERE latest.session_id = fact.session_id"
                "                          AND latest.kind = fact.kind)"
                " ORDER BY fact.kind",
                (session_id,),
            ).fetchall()
        return {row["kind"]: _fact_payload(row["payload"]) for row in rows}

    def get_fact_history(self, session_id: str, kind: str) -> list[dict]:
        """Every revision of one fact, oldest first (the audit trail)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT revision, payload, created_at FROM session_facts"
                " WHERE session_id = ? AND kind = ? ORDER BY revision",
                (session_id, kind),
            ).fetchall()
        return [
            {
                "revision": int(row["revision"]),
                "payload": _fact_payload(row["payload"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def append_steer_message(self, session_id: str, message: str) -> None:
        """Append one queued operator message (steer) in one transaction.

        The read-modify-write of the ``steer_queue`` fact is one serialized
        unit, so concurrent producers cannot lose a message to a stale write —
        not even across processes (a split api/worker deploy, C2).
        """
        with self.write_transaction():
            stored = self.get_fact(session_id, "steer_queue") or {}
            messages = [str(item) for item in (stored.get("messages") or [])]
            messages.append(message)
            self.set_fact(session_id, "steer_queue", {"messages": messages})

    def claim_steer_messages(self, session_id: str) -> list[str]:
        """The queued operator messages: the batch a drain commits to deliver.

        The claim is a snapshot, not a mutation: the queue is emptied by
        :meth:`confirm_steer_messages`, after the batch was persisted.
        """
        with self.write_transaction():
            stored = self.get_fact(session_id, "steer_queue") or {}
            return [str(item) for item in (stored.get("messages") or [])]

    def confirm_steer_messages(self, session_id: str, count: int) -> None:
        """Drop the first ``count`` queued messages once they were persisted.

        Prefix semantics (the queue only grows at its end): a message queued
        while the batch was in flight stays in the queue. Clearing after the
        persist means a crash in between re-delivers the batch instead of
        losing the operator's input (C2).
        """
        if count <= 0:
            return
        with self.write_transaction():
            stored = self.get_fact(session_id, "steer_queue") or {}
            messages = [str(item) for item in (stored.get("messages") or [])]
            self.set_fact(session_id, "steer_queue", {"messages": messages[count:]})

    def add_memory(
        self,
        text: str,
        kind: str,
        session_id: str | None = None,
        run_id: str | None = None,
    ) -> int:
        """Store one durable memory fact; return its id."""
        if kind not in MEMORY_KINDS:
            raise ValueError(
                f"unknown memory kind {kind!r}: expected one of {sorted(MEMORY_KINDS)}"
            )
        text = text.strip()
        if not text:
            raise ValueError("memory text is empty")
        with self.write_transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO memories (session_id, run_id, kind, text, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (session_id, run_id, kind, text, _now()),
            )
        return int(cursor.lastrowid or 0)

    def search_memories(
        self,
        query: str,
        limit: int = 5,
        *,
        kind: str | None = None,
        exclude_kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """Memories whose text mentions the query words, ranked by FTS5 BM25.

        kind/exclude_kind filter in SQL, before LIMIT. Filtering a page in
        Python dropped the wanted rows whenever other kinds ranked higher:
        twenty ordinary memories with the same tokens evicted every failure
        pattern from the window.
        """
        fts_q = _fts_query(query)
        if not fts_q:
            return []
        where = ["memories_fts MATCH ?"]
        params: list[Any] = [fts_q]
        if kind is not None:
            where.append("m.kind = ?")
            params.append(kind)
        if exclude_kind is not None:
            where.append("m.kind <> ?")
            params.append(exclude_kind)
        params.append(max(1, int(limit)))
        rows = self._query(
            f"""
            SELECT m.id, m.session_id, m.run_id, m.kind, m.text, m.created_at
            FROM memories_fts
            JOIN memories m ON m.id = memories_fts.rowid
            WHERE {" AND ".join(where)}
            ORDER BY bm25(memories_fts), m.id DESC
            LIMIT ?
            """,
            params,
        )
        return [dict(row) for row in rows]

    @_rollback_on_error
    def prune_memories(self, kind: str, keep: int) -> int:
        """Keep only the newest ``keep`` memories of one kind; return the count.

        A failure pattern is written per failed run, and a retried lineage
        writes several: without a cap the table grows for the life of the
        installation. The newest rows are the ones a recall can use.
        """
        if keep < 1:
            raise ValueError("keep must be at least 1")
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM memories WHERE kind = ? AND id NOT IN ("
                " SELECT id FROM memories WHERE kind = ? ORDER BY id DESC LIMIT ?)",
                (kind, kind, int(keep)),
            )
            self._commit()
            return int(cursor.rowcount or 0)

    def search_sessions(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        """Sessions whose task or transcript mentions the query words (FTS5 BM25 + snippet)."""
        fts_q = _fts_query(query)
        words = [f"%{word.lower()}%" for word in query.split() if word.strip()]
        if not fts_q or not words:
            return []
        match = " OR ".join("LOWER(COALESCE(s.task_text, '')) LIKE ?" for _ in words)
        with self._lock:
            fts_hits = self._conn.execute(
                """
                SELECT session_id,
                       snippet(agent_messages_fts, 2, '', '', '…', 32) AS snippet,
                       bm25(agent_messages_fts) AS score
                FROM agent_messages_fts
                WHERE agent_messages_fts MATCH ?
                ORDER BY bm25(agent_messages_fts), CAST(seq AS INTEGER)
                LIMIT ?
                """,
                (fts_q, max(1, int(limit)) * 5),
            ).fetchall()
            best_by_session: dict[str, tuple[float, str]] = {}
            for hit in fts_hits:
                sid = str(hit["session_id"])
                score = float(hit["score"])
                snip = str(hit["snippet"] or "")
                if sid not in best_by_session or score < best_by_session[sid][0]:
                    best_by_session[sid] = (score, snip)

            rows = self._conn.execute(
                f"SELECT s.session_id, s.task_text, s.status, s.created_at"
                f" FROM sessions s WHERE ({match})"
                f" ORDER BY s.created_at DESC LIMIT ?",
                (*words, max(1, int(limit)) * 5),
            ).fetchall()
            by_id: dict[str, dict[str, Any]] = {}
            for row in rows:
                item = dict(row)
                sid = str(item["session_id"])
                item["snippet"] = best_by_session.get(sid, (0.0, None))[1]
                by_id[sid] = item
            for sid, (_score, snip) in best_by_session.items():
                if sid not in by_id:
                    srow = self._conn.execute(
                        "SELECT session_id, task_text, status, created_at"
                        " FROM sessions WHERE session_id = ?",
                        (sid,),
                    ).fetchone()
                    if srow is not None:
                        item = dict(srow)
                        item["snippet"] = snip
                        by_id[sid] = item

        def _age(item: dict[str, Any]) -> float:
            try:
                return float(datetime.fromisoformat(str(item["created_at"])).timestamp())
            except (TypeError, ValueError):
                return 0.0

        ranked = sorted(
            by_id.items(),
            key=lambda pair: (
                best_by_session.get(str(pair[1]["session_id"]), (0.0, ""))[0],
                -_age(pair[1]),
            ),
        )
        ordered = [item for _sid, item in ranked]
        return ordered[: max(1, int(limit))]

    def record_decision(
        self,
        session_id: str,
        *,
        kind: str,
        action: str,
        tool: str | None = None,
        inputs_hash: str | None = None,
        rationale: str = "",
        cost_usd: float = 0.0,
        outcome: str = "ok",
        artifacts: Sequence[str] = (),
        skill: str | None = None,
    ) -> int:
        """Append one decision to the session journal; return its seq.

        Append-only: rows are never updated or deleted, so a restart can replay
        the session and later mining can ask where the agent went wrong.
        """
        with self.write_transaction() as conn:
            seq = self.next_session_seq(session_id, SequenceTable.DECISIONS)
            conn.execute(
                "INSERT INTO decisions (session_id, seq, created_at, kind, tool, action,"
                " inputs_hash, rationale, cost_usd, outcome, artifacts, skill)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    seq,
                    _now(),
                    kind,
                    tool,
                    action,
                    inputs_hash,
                    rationale,
                    float(cost_usd),
                    outcome,
                    json.dumps(list(artifacts), ensure_ascii=False),
                    skill,
                ),
            )
        return seq

    def decisions(self, session_id: str) -> list[dict[str, Any]]:
        """Return the journal of one session in seq order (empty when unknown)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, created_at, kind, tool, action, inputs_hash, rationale,"
                " cost_usd, outcome, artifacts, skill FROM decisions"
                " WHERE session_id = ? ORDER BY seq",
                (session_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            payload = dict(row)
            try:
                payload["artifacts"] = json.loads(payload.get("artifacts") or "[]")
            except json.JSONDecodeError:
                payload["artifacts"] = []
            result.append(payload)
        return result

    def decision_aggregates(self, session_id: str) -> dict[str, Any]:
        """Count the session journal in one pass (docs/agent-auto.md §8)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind, outcome, tool, skill, COUNT(*) AS n,"
                " COALESCE(SUM(cost_usd), 0) AS cost FROM decisions"
                " WHERE session_id = ? GROUP BY kind, outcome, tool, skill",
                (session_id,),
            ).fetchall()
        steps = tool_calls = cache_hits = errors = 0
        cost = 0.0
        by_tool: dict[str, int] = {}
        by_skill: dict[str, int] = {}
        for row in rows:
            count = int(row["n"])
            cost += float(row["cost"])
            if row["kind"] == "step":
                steps += count
            elif row["kind"] == "tool_call":
                tool_calls += count
            if row["outcome"] == "cache_hit":
                cache_hits += count
            if row["outcome"] == "error":
                errors += count
            if row["tool"]:
                by_tool[row["tool"]] = by_tool.get(row["tool"], 0) + count
            if row["skill"]:
                by_skill[row["skill"]] = by_skill.get(row["skill"], 0) + count
        return {
            "steps": steps,
            "tool_calls": tool_calls,
            "cache_hits": cache_hits,
            "errors": errors,
            "cost_usd": round(cost, 6),
            "by_tool": by_tool,
            "by_skill": by_skill,
        }

    @_rollback_on_error
    def upsert_validation(self, validation: Any) -> None:
        """Seed a (pipeline, pack, data kind) validation row — tests only.

        Deprecated as a trust path: manual "validated" writes are forbidden by
        the pilot (docs/pilot.md B3, acceptance F), so no request handler may
        call this. The table is the read model behind the read-only
        /support/matrix; real trust will come from immutable attestation files,
        not from rows written here. Callers today are tests that seed the
        matrix fixture.

        Accepts a loom.explore.models.PipelineValidation. The parameter is typed
        loosely so the store does not import the explore layer at module load.
        """
        pipeline = str(validation.pipeline)
        organism_pack = str(validation.organism_pack)
        data_kind = str(validation.data_kind)
        status = str(validation.status)
        if status not in {"experimental", "validated"}:
            raise ValueError(f"invalid validation status {status!r}")
        with self._lock:
            self._conn.execute(
                "INSERT INTO pipeline_validations"
                " (pipeline, organism_pack, data_kind, status, evidence_session_id, actor, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(pipeline, organism_pack, data_kind) DO UPDATE SET"
                " status = excluded.status,"
                " evidence_session_id = excluded.evidence_session_id,"
                " actor = excluded.actor,"
                " created_at = excluded.created_at",
                (
                    pipeline,
                    organism_pack,
                    data_kind,
                    status,
                    getattr(validation, "evidence_session_id", None),
                    str(getattr(validation, "actor", "pilot")),
                    _now(),
                ),
            )
            self._commit()

    def get_validation(self, pipeline: str, organism_pack: str, data_kind: str) -> dict | None:
        """One validation row, or None if the combination was never tested."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pipeline_validations"
                " WHERE pipeline = ? AND organism_pack = ? AND data_kind = ?",
                (pipeline, organism_pack, data_kind),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_validations(self, *, status: str | None = None) -> list[dict]:
        """All validation rows, optionally filtered by status (stable order)."""
        query = "SELECT * FROM pipeline_validations"
        params: tuple = ()
        if status is not None:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY pipeline, organism_pack, data_kind"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def list_sessions_page(
        self,
        *,
        status: str | None = None,
        query: str | None = None,
        limit: int = 30,
        offset: int = 0,
    ) -> tuple[list[dict], int]:
        """Paginated session list for the web UI (newest first).

        Unlike :meth:`list_sessions`, this does the filtering, the page slice
        and the total count in one place, and decorates every row with the
        fields a session browser needs: the pending HITL ``type`` (or ``NULL``)
        and whether a report artifact exists.

        Args:
            status: Optional lifecycle status filter (validated by the caller).
            query: Optional substring over ``task_text`` and (ASCII-only
                case-insensitive, SQLite ``LIKE`` semantics)
                ``session_id``; ``%``/``_`` are escaped, so user input is never
                treated as a LIKE pattern.
            limit: Page size (1..100 — validated by the caller).
            offset: Rows to skip.

        Returns:
            ``(rows, total)`` where ``total`` is the count before paging.

        """
        clauses: list[str] = []
        params: list[object] = []
        if status is not None:
            clauses.append("s.status = ?")
            params.append(status)
        if query:
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{escaped}%"
            clauses.append("(s.task_text LIKE ? ESCAPE '\\' OR s.session_id LIKE ? ESCAPE '\\')")
            params.extend((like, like))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        # The sub-selects keep the list a single query: the UI needs the gate
        # type and the report flag for every row, and per-row round trips would
        # scale with the page size.
        select = (
            "SELECT s.*,"
            " (SELECT p.type FROM hitl_pending p WHERE p.session_id = s.session_id)"
            "   AS pending_type,"
            " EXISTS(SELECT 1 FROM artifacts a WHERE a.session_id = s.session_id"
            "   AND a.kind = 'report') AS has_report"
            f" FROM sessions s{where}"
            " ORDER BY s.created_at DESC, s.session_id DESC LIMIT ? OFFSET ?"
        )
        with self._lock:
            rows = self._conn.execute(select, (*params, limit, offset)).fetchall()
            total = self._conn.execute(
                f"SELECT COUNT(*) AS n FROM sessions s{where}", tuple(params)
            ).fetchone()["n"]
        return [dict(row) for row in rows], int(total)

    # -- pilot: modes, sharing, retention, audit ---------------------------------

    @_rollback_on_error
    def set_manifest_dir(self, session_id: str, manifest_dir: str | None) -> None:
        """Persist the anchor for relative analysis paths (selected data folder)."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE sessions SET manifest_dir = ?, updated_at = ? WHERE session_id = ?",
                (manifest_dir, _now(), session_id),
            )
            self._commit()
        if cursor.rowcount == 0:
            raise ValueError(f"unknown session: {session_id}")

    @_rollback_on_error
    def set_data_dir(self, session_id: str, data_dir: str | None) -> None:
        """Persist the folder picked from a configured data root."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE sessions SET data_dir = ?, updated_at = ? WHERE session_id = ?",
                (data_dir, _now(), session_id),
            )
            self._commit()
        if cursor.rowcount == 0:
            raise ValueError(f"unknown session: {session_id}")

    @_rollback_on_error
    def set_agent_mode(self, session_id: str, agent_mode: str) -> None:
        """Fix the run mode of a still-pending session (docs/agent-auto.md §4).

        An explicit mode also refreshes the preset fact, so re-picking Auto
        after a manual run does not leave the per-step pause behind.
        """
        requested = str(agent_mode or "").strip().lower()
        if requested not in AGENT_MODES:
            raise ValueError(
                f"invalid agent mode {agent_mode!r}: expected one of {sorted(AGENT_MODES)}"
            )
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE sessions SET agent_mode = ?, updated_at = ? WHERE session_id = ?",
                (requested, _now(), session_id),
            )
            self._commit()
        if cursor.rowcount == 0:
            raise ValueError(f"unknown session: {session_id}")
        self.set_fact(session_id, HITL_PROFILE_FACT, {"profile": MODE_HITL_PROFILES[requested]})

    @_rollback_on_error
    def set_pipeline_name(self, session_id: str, pipeline_name: str) -> None:
        """Remember the pipeline a session runs (used by the estimate endpoint)."""
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET pipeline_name = ?, updated_at = ? WHERE session_id = ?",
                (pipeline_name, _now(), session_id),
            )
            self._commit()

    @_rollback_on_error
    def set_legal_hold(self, session_id: str, held: bool) -> None:
        """Pin a session against retention deletion.

        Deliberately does not bump updated_at: pinning a run is a policy
        action, not run activity, and must not reset its retention age.
        """
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE sessions SET legal_hold = ? WHERE session_id = ?",
                (1 if held else 0, session_id),
            )
            self._commit()
        if cursor.rowcount == 0:
            raise ValueError(f"unknown session: {session_id}")

    @_rollback_on_error
    def add_notification(
        self, session_id: str, kind: str, payload: Mapping[str, object] | str
    ) -> int:
        """Append one Inbox notification (job_done / schedule_fired).

        The payload is stored as JSON text (a string verbatim), like a fact.

        Raises:
            ValueError: If kind is not one of NOTIFICATION_KINDS.
        """
        if kind not in NOTIFICATION_KINDS:
            raise ValueError(
                f"invalid notification kind {kind!r}: expected one of {sorted(NOTIFICATION_KINDS)}"
            )
        text = (
            payload
            if isinstance(payload, str)
            else json.dumps(payload, ensure_ascii=False, sort_keys=True)
        )
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO notifications (session_id, kind, content, created_at)"
                " VALUES (?, ?, ?, ?)",
                (session_id, kind, text, _now()),
            )
            self._commit()
            return int(cursor.lastrowid or 0)

    def list_hitl_inbox(self) -> list[dict]:
        """Every run waiting for a human, oldest first (pilot HITL inbox).

        Notifications (Task 6a: a finished background job, a fired schedule)
        are appended after the waiting runs so they light up the same Inbox.
        A notification row carries waiting_since=None on purpose: it is not a
        decision that ages, so it never escalates and the HITL auto-cancel
        sweep (which keys on the age) never touches it. Notifications
        accumulate (ponytail: no dismiss surface yet; a pruning/dismiss
        endpoint comes with the UI that needs one).

        Returns:
            Session rows decorated with pending_type, pending_content
            (JSON string) and waiting_since.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT s.*, p.type AS pending_type, p.content AS pending_content,"
                " p.created_at AS waiting_since"
                " FROM sessions s JOIN hitl_pending p ON p.session_id = s.session_id"
                " WHERE s.status = 'waiting_hitl'"
                " ORDER BY p.created_at ASC, s.session_id ASC"
            ).fetchall()
            notices = self._conn.execute(
                "SELECT s.session_id, s.status, s.mode, s.task_text, s.actor,"
                " n.kind AS pending_type, n.content AS pending_content,"
                " NULL AS waiting_since"
                " FROM notifications n JOIN sessions s ON s.session_id = n.session_id"
                " ORDER BY n.created_at ASC, n.id ASC"
            ).fetchall()
        return [dict(row) for row in rows] + [dict(row) for row in notices]

    def estimate_for_pipeline(self, pipeline_name: str) -> list[float]:
        """Historical wall-clock seconds for finished runs of one pipeline.

        Only completed drives with a positive compute_seconds row count: a run
        that died before spending compute must not lower the estimate.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT s.session_id, SUM(c.compute_seconds) AS seconds"
                " FROM sessions s LEFT JOIN costs c ON c.session_id = s.session_id"
                " WHERE s.pipeline_name = ? AND s.status IN ('done', 'failed')"
                " GROUP BY s.session_id"
                " HAVING SUM(c.compute_seconds) > 0",
                (pipeline_name,),
            ).fetchall()
        return [float(row["seconds"]) for row in rows]

    @_rollback_on_error
    def create_share_link(
        self, session_id: str, token_hash: str, expires_at: str, actor: str | None
    ) -> None:
        """Persist a read-only share link (the token itself is never stored)."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO share_links (token_hash, session_id, actor, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (token_hash, session_id, actor, _now(), expires_at),
            )
            self._commit()

    def find_share_link(self, token_hash: str, *, now_iso: str) -> dict | None:
        """Active (unexpired) share link by token hash, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM share_links WHERE token_hash = ? AND expires_at > ?",
                (token_hash, now_iso),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_share_links(self, session_id: str) -> list[dict]:
        """Share links of one session, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM share_links WHERE session_id = ? ORDER BY created_at DESC",
                (session_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    @_rollback_on_error
    def revoke_share_links(self, session_id: str) -> int:
        """Drop every share link of a session; returns the deleted row count."""
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM share_links WHERE session_id = ?", (session_id,)
            )
            self._commit()
        return int(cursor.rowcount)

    @_rollback_on_error
    def add_audit(
        self,
        actor: str,
        action: str,
        session_id: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Append one attributed human action (pilot audit trail)."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit (actor, action, session_id, detail, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (actor, action, session_id, detail, _now()),
            )
            self._commit()

    @_rollback_on_error
    def add_assistant_output(
        self,
        output_id: str,
        kind: str,
        content_json: str,
        actor: str | None,
        session_id: str | None = None,
    ) -> None:
        """Persist an on-demand design/biological-interpretation result."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO assistant_outputs (id, session_id, kind, content, actor, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (output_id, session_id, kind, content_json, actor, _now()),
            )
            self._commit()

    def get_assistant_output(self, output_id: str) -> dict | None:
        """One assistant result by id."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assistant_outputs WHERE id = ?", (output_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def list_assistant_outputs(
        self,
        *,
        session_id: str | None = None,
        kind: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """Newest assistant results, optionally filtered by session/kind."""
        clauses: list[str] = []
        params: list[object] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM assistant_outputs{where} ORDER BY created_at DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_audit(self, *, limit: int = 100, session_id: str | None = None) -> list[dict]:
        """Newest audit rows, optionally for one session."""
        query = "SELECT * FROM audit"
        params: tuple = ()
        if session_id is not None:
            query += " WHERE session_id = ?"
            params = (session_id,)
        query += " ORDER BY id DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(query, (*params, limit)).fetchall()
        return [dict(row) for row in rows]

    def list_retention_candidates(self, *, before_iso: str, now_iso: str) -> list[dict]:
        """Terminal sessions whose last update is older than the cutoff.

        Each row carries active_shares: the retention service refuses to
        delete a run that someone can still open through a live link.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT s.*,"
                " (SELECT COUNT(*) FROM share_links l WHERE l.session_id = s.session_id"
                "   AND l.expires_at > ?) AS active_shares"
                " FROM sessions s"
                " WHERE s.status IN ('done', 'failed', 'cancelled')"
                "   AND s.updated_at < ?"
                " ORDER BY s.updated_at ASC",
                (now_iso, before_iso),
            ).fetchall()
        return [dict(row) for row in rows]

    @_rollback_on_error
    def delete_session(self, session_id: str, *, force: bool = False) -> bool:
        """Delete every row of a session (artifacts are removed by the caller).

        Audit rows are intentionally kept: deleting a run must not erase the
        record that it existed and who removed it.

        Deletion is refused while the session still has an open RunRecord or a
        live execution lease: silently removing those rows would orphan a
        running side effect. force=True is the explicit override for an
        operator who has already stopped/cancelled the work.
        """
        with self._lock:
            try:
                if not force:
                    self._assert_deletable(session_id)
                for table in (
                    "queue",
                    "hitl_pending",
                    "verdicts",
                    "artifacts",
                    "costs",
                    "events",
                    "decisions",
                    "share_links",
                    "assistant_outputs",
                    "session_facts",
                    "agent_messages",
                    "runs",
                    "plans",
                    "execution_leases",
                ):
                    self._conn.execute(f"DELETE FROM {table} WHERE session_id = ?", (session_id,))
                cursor = self._conn.execute(
                    "DELETE FROM sessions WHERE session_id = ?", (session_id,)
                )
                self._commit()
            except Exception:
                self._rollback()
                raise
        return cursor.rowcount > 0

    def deletion_blockers(self, session_id: str) -> list[str]:
        """Reasons delete_session would refuse this session right now.

        Codes, not prose, so retention can mark a session with a live side
        effect as protected in its dry-run manifest instead of advertising it
        as reclaimable and discovering the refusal only while deleting.
        """
        with self._lock:
            open_runs, live_lease = self._deletion_state(session_id)
        reasons: list[str] = []
        if open_runs > 0:
            reasons.append("open_runs")
        if live_lease:
            reasons.append("live_lease")
        return reasons

    def _deletion_state(self, session_id: str) -> tuple[int, bool]:
        """(open RunRecord count, live lease) — the two refusal conditions."""
        placeholders = ", ".join("?" for _ in _OPEN_RUN_STATE_VALUES)
        open_runs = self._conn.execute(
            f"SELECT COUNT(*) AS n FROM runs WHERE session_id = ? AND state IN ({placeholders})",
            (session_id, *_OPEN_RUN_STATE_VALUES),
        ).fetchone()["n"]
        lease = self._conn.execute(
            "SELECT expires_at FROM execution_leases WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(open_runs), lease is not None and lease["expires_at"] > _now()

    def _assert_deletable(self, session_id: str) -> None:
        """Refuse deletion while a side effect may still be running."""
        open_runs, live_lease = self._deletion_state(session_id)
        if open_runs > 0:
            raise ValueError(
                f"session {session_id} still has {open_runs} open RunRecord(s);"
                " cancel them or pass force=True"
            )
        if live_lease:
            raise ValueError(
                f"session {session_id} holds a live execution lease; release it or pass force=True"
            )

    # -- execution leases (spec §4.2) -------------------------------------------

    def sessions_with_open_runs(self, *, owner: str, boot_id: str) -> list[str]:
        """Sessions holding an open RunRecord owned by (owner, boot_id).

        Shutdown needs the durable answer, not the in-memory handles: a run a
        previous boot started is adopted by this one (so it is owned by this
        pair) before it can be stopped, and a run of a foreign live owner must
        never be touched. One query, so a large database does not cost a query
        per session at shutdown.
        """
        if not owner or not boot_id:
            raise ValueError("sessions_with_open_runs needs an owner and a boot id")
        placeholders = ", ".join("?" for _ in _OPEN_RUN_STATE_VALUES)
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT session_id FROM runs"
                f" WHERE state IN ({placeholders})"
                " AND owner_instance_id = ? AND boot_id = ?"
                " ORDER BY session_id",
                (*_OPEN_RUN_STATE_VALUES, owner, boot_id),
            ).fetchall()
        return [str(row["session_id"]) for row in rows]

    def claim_execution(
        self, session_id: str, owner: str, boot_id: str, ttl_seconds: float
    ) -> bool:
        """Claim (or renew) the exclusive execution lease of one session.

        One atomic upsert: the insert only succeeds for an existing session,
        and an existing lease is replaced only when it has expired or when the
        same owner/boot renews it. Two processes cannot both win.

        Returns:
            True when this owner now holds the lease, False when a live foreign
            owner does (or the session is unknown).

        """
        if not owner or not boot_id:
            raise ValueError("execution lease needs a non-empty owner and boot id")
        now = _now()
        expires = _expires_at(ttl_seconds)
        with self.write_transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO execution_leases (session_id, owner_instance_id, boot_id,"
                " heartbeat_at, expires_at)"
                " SELECT ?, ?, ?, ?, ? FROM sessions WHERE session_id = ?"
                " ON CONFLICT(session_id) DO UPDATE SET"
                " owner_instance_id = excluded.owner_instance_id,"
                " boot_id = excluded.boot_id,"
                " heartbeat_at = excluded.heartbeat_at,"
                " expires_at = excluded.expires_at"
                " WHERE execution_leases.expires_at <= excluded.heartbeat_at"
                "    OR (execution_leases.owner_instance_id = excluded.owner_instance_id"
                "        AND execution_leases.boot_id = excluded.boot_id)",
                (session_id, owner, boot_id, now, expires, session_id),
            )
            return cursor.rowcount > 0

    def heartbeat_execution(
        self, session_id: str, owner: str, boot_id: str, ttl_seconds: float
    ) -> bool:
        """Renew a held lease; a lapsed lease must be re-claimed instead."""
        now = _now()
        expires = _expires_at(ttl_seconds)
        with self.write_transaction() as conn:
            cursor = conn.execute(
                "UPDATE execution_leases SET heartbeat_at = ?, expires_at = ?"
                " WHERE session_id = ? AND owner_instance_id = ? AND boot_id = ?"
                "   AND expires_at > ?",
                (now, expires, session_id, owner, boot_id, now),
            )
            return cursor.rowcount > 0

    def release_execution(self, session_id: str, owner: str, boot_id: str) -> bool:
        """Drop a held lease; a foreign owner cannot release it."""
        with self.write_transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM execution_leases WHERE session_id = ?"
                " AND owner_instance_id = ? AND boot_id = ?",
                (session_id, owner, boot_id),
            )
            return cursor.rowcount > 0

    def list_batches(self, *, limit: int = 20) -> list[dict]:
        """Recent batches with per-status counts (web UI «Батч» view).

        Args:
            limit: Maximum number of batches, newest first.

        Returns:
            Rows ``batch_id, total, created_at, counts`` where ``counts`` maps
            lifecycle status to the number of sessions in it.

        """
        with self._lock:
            batches = self._conn.execute(
                "SELECT batch_id, COUNT(*) AS total, MIN(created_at) AS created_at"
                " FROM sessions WHERE batch_id IS NOT NULL"
                " GROUP BY batch_id ORDER BY created_at DESC, batch_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            counts = self._conn.execute(
                "SELECT batch_id, status, COUNT(*) AS n FROM sessions"
                " WHERE batch_id IS NOT NULL GROUP BY batch_id, status"
            ).fetchall()
        by_batch: dict[str, dict[str, int]] = {}
        for row in counts:
            by_batch.setdefault(row["batch_id"], {})[row["status"]] = row["n"]
        return [
            {
                "batch_id": row["batch_id"],
                "total": row["total"],
                "created_at": row["created_at"],
                "counts": by_batch.get(row["batch_id"], {}),
            }
            for row in batches
        ]

    def get_sessions_by_batch(self, batch_id: str) -> list[dict]:
        """All sessions of a batch, oldest first (indexed on ``batch_id``)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sessions WHERE batch_id = ? ORDER BY created_at ASC",
                (batch_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # -- queue ----------------------------------------------------------------

    @_rollback_on_error
    def enqueue(self, session_id: str, priority: int) -> None:
        """Add a session to the queue (0 = interactive, 10 = batch)."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO queue (session_id, priority, enqueued_at) VALUES (?, ?, ?)",
                (session_id, priority, _now()),
            )
            self._commit()

    def list_queue(self) -> list[dict]:
        """Queued sessions in dispatch order (priority, then FIFO).

        Read-only view used by tests and operators; ``dequeue`` is the only
        method that mutates the queue.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT session_id, priority, enqueued_at FROM queue"
                " ORDER BY priority ASC, enqueued_at ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    @_rollback_on_error
    def dequeue(self) -> str | None:
        """Atomically claim the next session: pop it and mark it ``running``.

        Lowest priority number first, then FIFO. One transaction (same lock,
        same connection, single commit): the queue row is deleted and the
        session row is flipped ``pending → running``. This closes the old
        "dequeued but still pending" window in which ``POST
        /sessions/{id}/task`` accepted a submission and the worker then
        dropped it as stale (or launched the session twice).

        A queue row whose session row was deleted is still removed; its id is
        returned so the caller (:func:`loom.queue.worker.run_once`) can log
        and drop the stale entry. The status flip only matches ``pending`` —
        a terminal session can never be resurrected by a leftover queue row.

        Returns:
            The session_id, or ``None`` when the queue is empty or another
            process claimed the same row first.

        """
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT session_id FROM queue ORDER BY priority ASC, enqueued_at ASC LIMIT 1"
                ).fetchone()
                if row is None:
                    return None
                session_id = str(row["session_id"])
                cursor = self._conn.execute("DELETE FROM queue WHERE session_id = ?", (session_id,))
                if cursor.rowcount == 0:
                    # A second process (e.g. the compose api+worker split)
                    # claimed the row between our SELECT and DELETE — nothing
                    # to claim.
                    self._rollback()
                    return None
                self._conn.execute(
                    "UPDATE sessions SET status = 'running', updated_at = ?"
                    " WHERE session_id = ? AND status = 'pending'",
                    (_now(), session_id),
                )
                self._commit()
            except Exception:
                # SQLITE_BUSY or any other failure: never leave a half-open
                # transaction on the process-wide connection (the next
                # unrelated commit would silently ride on it).
                self._rollback()
                raise
        return session_id

    @_rollback_on_error
    def remove(self, session_id: str) -> None:
        """Remove a session from the queue (no-op if not queued)."""
        with self._lock:
            self._conn.execute("DELETE FROM queue WHERE session_id = ?", (session_id,))
            self._commit()

    # -- hitl_pending -----------------------------------------------------------

    @_rollback_on_error
    def set_pending(self, session_id: str, type: str, content_json: str) -> None:
        """Record the pending HITL point, replacing any previous one.

        Args:
            session_id: Session identifier.
            type: HITL type (``pipeline_choice|plan|params|conclusion``).
            content_json: JSON-encoded content of what is being approved.

        """
        with self._lock:
            self._conn.execute("DELETE FROM hitl_pending WHERE session_id = ?", (session_id,))
            self._conn.execute(
                "INSERT INTO hitl_pending (session_id, type, content, created_at)"
                " VALUES (?, ?, ?, ?)",
                (session_id, type, content_json, _now()),
            )
            self._commit()

    def get_pending(self, session_id: str) -> dict | None:
        """Return ``{session_id, type, content, created_at}`` or ``None``."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM hitl_pending WHERE session_id = ?", (session_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    @_rollback_on_error
    def clear_pending(self, session_id: str) -> None:
        """Delete the pending HITL point (no-op if none)."""
        with self._lock:
            self._conn.execute("DELETE FROM hitl_pending WHERE session_id = ?", (session_id,))
            self._commit()

    # -- verdicts ----------------------------------------------------------------

    @_rollback_on_error
    def save_verdict(
        self,
        session_id: str,
        verdict: str,
        thresholds_json: str,
        interventions_count: int,
        category: str = "reproducibility",
        metrics_json: str | None = None,
    ) -> None:
        """Append a verdict row (audit trail, §11).

        metrics_json is the per-metric evidence (a JSON list of MetricResult).
        It is optional so a caller without calibration data writes no fake
        evidence: the inspector then shows the verdict without charts.
        """
        with self._lock:
            self._conn.execute(
                "INSERT INTO verdicts (session_id, verdict, thresholds,"
                " interventions_count, category, metrics, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    verdict,
                    thresholds_json,
                    interventions_count,
                    category,
                    metrics_json,
                    _now(),
                ),
            )
            self._commit()

    def get_latest_verdict(self, session_id: str) -> dict | None:
        """Return the most recent verdict row for a session, or ``None``.

        The ``thresholds`` cell stays JSON-encoded (the caller decodes it).

        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM verdicts WHERE session_id = ? ORDER BY created_at DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    # -- artifacts ----------------------------------------------------------------

    @_rollback_on_error
    def add_artifact(self, session_id: str, kind: str, minio_key: str) -> None:
        """Register an artifact reference (``kind``: report|ro_crate|trace|outputs)."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO artifacts (session_id, kind, minio_key) VALUES (?, ?, ?)",
                (session_id, kind, minio_key),
            )
            self._commit()

    def get_artifacts(self, session_id: str) -> list[dict]:
        """List artifact references for a session."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM artifacts WHERE session_id = ?", (session_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    # -- costs ---------------------------------------------------------------------

    @_rollback_on_error
    def add_cost(
        self,
        session_id: str,
        llm_provider: str,
        input_tokens: int,
        output_tokens: int,
        compute_seconds: float,
    ) -> None:
        """Append a token-usage accounting row (§11).

        Only tokens and compute time are stored — no USD is computed for any
        provider.
        """
        with self._lock:
            self._conn.execute(
                "INSERT INTO costs (session_id, llm_provider, input_tokens,"
                " output_tokens, compute_seconds) VALUES (?, ?, ?, ?, ?)",
                (session_id, llm_provider, input_tokens, output_tokens, compute_seconds),
            )
            self._commit()

    def get_costs(self, session_id: str) -> list[dict]:
        """List cost rows for a session."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM costs WHERE session_id = ?", (session_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def get_cost_summary(self, session_id: str) -> dict:
        """Aggregate the cost rows of a session (WP6, §11 ``costs`` table).

        Parameterized ``GROUP BY llm_provider`` query under the same
        ``threading.Lock`` as every other store access.

        Args:
            session_id: Session identifier.

        Returns:
            ``{"by_provider": {provider: {"input_tokens", "output_tokens",
            "calls"}}, "total_compute_seconds": float}``. A session without
            cost rows yields empty ``by_provider`` and zero totals (not an
            error). No USD is computed for any provider.

        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT llm_provider, SUM(input_tokens), SUM(output_tokens),"
                " COUNT(*), SUM(compute_seconds)"
                " FROM costs WHERE session_id = ? GROUP BY llm_provider",
                (session_id,),
            ).fetchall()
        by_provider: dict[str, dict[str, int]] = {}
        total_compute_seconds = 0.0
        for provider, input_sum, output_sum, calls, compute_sum in rows:
            if str(provider) == COMPUTE_PROVIDER:
                # T11.2: the compute pseudo-provider is not LLM usage — it
                # must not appear in ``by_provider``; its seconds still count
                # toward ``total_compute_seconds``.
                total_compute_seconds += float(compute_sum or 0.0)
                continue
            by_provider[str(provider)] = {
                "input_tokens": int(input_sum or 0),
                "output_tokens": int(output_sum or 0),
                "calls": int(calls),
            }
            total_compute_seconds += float(compute_sum or 0.0)
        return {
            "by_provider": by_provider,
            "total_compute_seconds": total_compute_seconds,
        }

    # -- events --------------------------------------------------------------------

    def append_event(self, session_id: str, kind: str, payload_json: str) -> int:
        """Append one session event and return its monotonic ``seq`` (WP3, §8).

        ``seq`` starts at 1 and increments per session; the (session_id, seq)
        pair is the primary key, so the seq doubles as the SSE ``id:`` field
        and the ``Last-Event-ID`` replay cursor.

        Args:
            session_id: Session identifier.
            kind: Event kind (``stage|agent_step|pipeline_progress|``
                ``hitl_pending|verdict|error|done``).
            payload_json: JSON-encoded event payload.

        Returns:
            The assigned ``seq``.

        """
        with self.write_transaction() as conn:
            seq = self.next_session_seq(session_id, SequenceTable.EVENTS)
            conn.execute(
                "INSERT INTO events (session_id, seq, kind, payload, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (session_id, seq, kind, payload_json, _now()),
            )
        return seq

    def get_events(self, session_id: str, after_seq: int = 0) -> list[dict]:
        """List session events with ``seq > after_seq`` in ascending order (WP3).

        Args:
            session_id: Session identifier.
            after_seq: Replay cursor — only events after this seq are returned
                (SSE ``Last-Event-ID`` semantics, §8).

        Returns:
            Event rows as dicts (``session_id, seq, kind, payload, created_at``).

        """
        rows = self._query(
            "SELECT * FROM events WHERE session_id = ? AND seq > ? ORDER BY seq ASC",
            (session_id, after_seq),
        )
        return [dict(row) for row in rows]

    def earliest_event_seq(self, session_id: str) -> int | None:
        """Lowest seq still stored for a session (None when there are none).

        The SSE stream compares it with the client's cursor: an earliest seq
        greater than cursor + 1 means the events right after the cursor are
        gone (retention/eviction), so the client must refetch a snapshot
        instead of silently continuing from a later event.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(seq) AS first_seq FROM events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        first = row["first_seq"] if row is not None else None
        return None if first is None else int(first)

    def get_events_page(
        self, session_id: str, *, after_seq: int = 0, limit: int = 500
    ) -> tuple[list[dict], bool]:
        """One bounded page of session events, oldest first.

        The web client replays the journal through this instead of the SSE
        stream (which is live-only after replay), so the page must stay bounded
        even for long runs.

        Args:
            session_id: Session identifier.
            after_seq: Return events with ``seq > after_seq``.
            limit: Maximum number of rows.

        Returns:
            ``(rows, has_more)`` — ``has_more`` is true when at least one more
            event exists after the page.

        """
        rows = self._query(
            "SELECT * FROM events WHERE session_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
            (session_id, after_seq, limit + 1),
        )
        has_more = len(rows) > limit
        return [dict(row) for row in rows[:limit]], has_more

    def get_event_stats(self, session_id: str) -> dict:
        """Event count and last ``seq`` for a session (cheap poll endpoint)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(MAX(seq), 0) AS last_seq"
                " FROM events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return {"event_count": int(row["n"]), "last_seq": int(row["last_seq"])}

    # -- lifecycle -------------------------------------------------------------------

    def metrics_snapshot(self) -> dict:
        """Aggregates for the ``/metrics`` endpoint (T15) — one read-only pass.

        Returns:
            dict with ``sessions`` (status → count), ``run_duration_seconds_sum``
            and ``run_duration_count`` (``costs`` rows with ``compute_seconds``
            > 0) and ``error_events`` (``events`` rows with ``kind='error'``).

        """
        with self._lock:
            status_counts = {
                row["status"]: row["n"]
                for row in self._conn.execute(
                    "SELECT status, COUNT(*) AS n FROM sessions GROUP BY status"
                )
            }
            duration = self._conn.execute(
                "SELECT COALESCE(SUM(compute_seconds), 0.0) AS total, COUNT(*) AS n "
                "FROM costs WHERE compute_seconds > 0"
            ).fetchone()
            errors = self._conn.execute(
                "SELECT COUNT(*) AS n FROM events WHERE kind = 'error'"
            ).fetchone()["n"]
        return {
            "sessions": status_counts,
            "run_duration_seconds_sum": float(duration["total"]),
            "run_duration_count": int(duration["n"]),
            "error_events": int(errors),
        }

    def close(self) -> None:
        """Close the writer connection and every reader this store opened."""
        self.close_readers()
        with self._lock:
            self._conn.close()
