# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""Store schema: tables, ordered migrations and shared helpers (tech-spec §11).

This module is the leaf of the store package: it imports nothing from loom, so
the session store and anything that only needs the schema (migrations, the
constant sets, the fact payload decoder) can depend on it without a cycle.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum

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
    "SequenceTable",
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
SCHEMA_VERSION = 7

#: Schema version that introduced the audit HMAC chain (S2). The store seals the
#: rows that predate it inside that migration's transaction, which is the only
#: path allowed to create the audit key.
AUDIT_CHAIN_VERSION = 7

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
        # Wake turns parked by a background job that finished while the session
        # was still driving (loom.server.runner_service._on_job_finished).
        "job_wake",
        # The research-state block injected into the prompt each turn, with the
        # fingerprint that keeps the system prompt byte-identical while nothing
        # scientific changed (loom.agent.research_state).
        "research_state",
        # The verdict of the last cold-context critic review (delegate mode
        # "critic"); closing an investigation requires one.
        "critic_review",
        # The per-session skill overrides ("on"/"off" names) written by the
        # project toggles in the skills catalog (docs/skills-uploads-spec.md §A).
        "skills_policy",
        # The saved transcripts of delegated children (loom.agent.subagent),
        # so delegate(continue_id=...) can resume one. Bounded in subagent.py:
        # three transcripts, each capped by entry count and serialized size.
        "delegate_histories",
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
-- prev_hash/row_hash are the tamper-evident HMAC chain (S2): row_hash covers
-- this row's fields plus prev_hash, and prev_hash names the row before it.
-- NULL is representable because a database written before the chain existed
-- has unhashed rows; SessionStore seals those on open and verification reports
-- any row that is still unsealed.
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor TEXT,
  action TEXT,
  session_id TEXT,
  detail TEXT,
  created_at TEXT,
  prev_hash TEXT,
  row_hash TEXT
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
  target TEXT NOT NULL,           -- skill | pipeline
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


#: Columns of the tamper-evident audit chain (S2).
_AUDIT_CHAIN_COLUMNS: dict[str, str] = {
    "prev_hash": "TEXT",
    "row_hash": "TEXT",
}


def _migrate_audit_add_chain_columns(conn: sqlite3.Connection) -> None:
    """Add the HMAC chain columns to a database whose audit rows are unhashed.

    The rows themselves are NOT sealed here, and not on open either: the key
    lives outside the database, and a journal whose hashes were stripped is
    indistinguishable from one written before the chain existed. Sealing is the
    explicit ``loom audit seal`` step an operator runs once after upgrading.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(audit)")}
    for name, declaration in _AUDIT_CHAIN_COLUMNS.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE audit ADD COLUMN {name} {declaration}")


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
    # v7: the audit journal carries an HMAC chain (S2). The migration only adds
    # the columns; SessionStore seals the existing rows in the same transaction
    # (it is the only place that can create the key).
    (AUDIT_CHAIN_VERSION, _migrate_audit_add_chain_columns),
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
