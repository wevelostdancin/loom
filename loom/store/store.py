"""SessionStore - the durable SQLite session store (tech-spec §11).

Schema, migrations and shared helpers live in loom.store.schema; this module
holds the connection, the lock discipline and every read/write method. The
threading and connection model is documented on SessionStore.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar

from loom.store.audit import (
    GENESIS_HASH,
    AuditChainStatus,
    AuditJournalUnsealed,
    AuditKeyError,
    chain_row,
    default_key_path,
    ephemeral_key,
    load_or_create_key,
    read_key,
    row_matches,
    seal_unhashed_rows,
)
from loom.store.schema import (
    _MAX_READERS,
    _MIGRATIONS,
    _OPEN_RUN_STATE_VALUES,
    _SCHEMA,
    _SEQUENCE_TABLES,
    _WAL_ATTEMPTS,
    COMPUTE_PROVIDER,
    FACT_KINDS,
    MEMORY_KINDS,
    NOTIFICATION_KINDS,
    SCHEMA_VERSION,
    SESSION_RUNTIMES,
    SESSION_STATUSES,
    SequenceTable,
    _expires_at,
    _fact_payload,
    _fts_query,
    _now,
)

__all__ = ["ALLOWED_TRANSITIONS", "TERMINAL_STATUSES", "SessionStore"]

logger = logging.getLogger(__name__)

#: Lifecycle statuses a session never leaves: a cancel must not regress one of
#: them (the conditional UPDATE in SessionStore.cancel_if_active), and recovery
#: never re-drives one. One set, so the cancel paths, the queue and recovery
#: cannot drift apart: refused used to be missing here while gc and recovery
#: already treated it as terminal.
TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled", "refused"})

#: Legal outgoing transitions of a *live* session. A terminal status has no
#: outgoing edge here: ``update_status`` never writes over one (B1/B6), and a
#: follow-up/restart goes through ``restart_status`` instead so that an approve
#: racing a cancel cannot revive the row. ``pending`` is deliberately open —
#: callers (queue worker, tests, direct control) seed it into any live state.
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset(SESSION_STATUSES),
    "running": frozenset({"waiting_hitl", "paused", "done", "failed", "cancelled", "refused"}),
    "waiting_hitl": frozenset({"running", "paused", "done", "failed", "cancelled", "refused"}),
    "paused": frozenset({"running", "waiting_hitl", "done", "failed", "cancelled", "refused"}),
}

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
        audit_key_path: Where the per-install audit HMAC key lives. Defaults to
            ``<db_path>.audit-key``, so a test, a dev server and a deployment
            never share a key; an in-memory store keeps an ephemeral key instead.

    """

    def __init__(self, db_path: str, *, audit_key_path: str | Path | None = None) -> None:
        # Concurrent first opens (several workers, a migration already running)
        # contend on the schema write lock; SQLite's 5 s default busy timeout is
        # short enough to fail under load, so wait a deployment-sized interval.
        # Resolved once: a reader opened later must name the same file the
        # writer connected to, not whatever cwd happens to be then.
        self._path = ":memory:" if db_path == ":memory:" else str(Path(db_path).resolve())
        #: Where the audit HMAC key lives. Derived from the resolved database
        #: path (not from the caller's argument) so every process opening the
        #: same file finds the same key; None means an in-memory store.
        if audit_key_path is not None:
            self._audit_key_path: Path | None = Path(audit_key_path)
        elif db_path == ":memory:":
            self._audit_key_path = None
        else:
            self._audit_key_path = default_key_path(self._path)
        #: Ephemeral key of an in-memory store; a file-backed store reads the
        #: key from disk on demand, so a deleted or rotated key is never cached.
        self._audit_key: bytes | None = ephemeral_key() if db_path == ":memory:" else None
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
        #: Connections the pool no longer owns but a thread may still cache.
        #: Their owner closes them on the next reader() call: sqlite3 objects
        #: are thread-affine, so an evictor cannot do it safely.
        self._retired: set[sqlite3.Connection] = set()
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
            if self._wal:
                # The store commits once per event/append, and SQLite's default
                # (FULL) fsyncs the WAL on every commit. With WAL, NORMAL keeps
                # the database consistent after a crash and only risks the last
                # few committed transactions on a power loss / hard reboot - an
                # acceptable trade for an event-heavy single-user pilot. Gated on
                # WAL because with a rollback journal NORMAL can corrupt the
                # database on power loss. The read-only readers never write, so
                # they keep the default and are not touched here.
                self._conn.execute("PRAGMA synchronous=NORMAL")
            # CREATE TABLE IF NOT EXISTS is idempotent and must not run inside
            # the migration transaction: executescript commits implicitly.
            self._conn.executescript(_SCHEMA)
            self._migrate()
            # Nothing is sealed here on purpose. An unsealed row is either a
            # journal written before the chain (a genuine upgrade) or a stripped
            # one, and opening cannot tell them apart - whoever owns the file can
            # roll schema_version back. Sealing on open would therefore bless
            # forged rows; 'loom audit seal' is the explicit operator step.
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
            with self._reader_lock:
                dropped = existing in self._retired
                self._retired.discard(existing)
            if not dropped:
                return existing
            # The pool no longer owns this connection (evicted for a newer
            # thread, or closed at shutdown). sqlite3 objects are thread-affine
            # and closing one under a running query is not safe either, so the
            # owner closes it here and opens a fresh one.
            self._readers.conn = None
            with suppress(sqlite3.Error):
                existing.close()
        if self._path == ":memory:" or not self._wal:
            # Without WAL a reader takes the same lock the writer holds, so it
            # buys nothing and only adds a connection.
            return None
        try:
            uri = f"{Path(self._path).as_uri()}?mode=ro"
            # check_same_thread=False: close_readers() releases connections
            # from the shutting-down thread. Only the owning thread uses it
            # (the cache above is thread-local), and sqlite3 itself is built
            # serialized, so the shared close is the only cross-thread call.
            conn = sqlite3.connect(uri, uri=True, timeout=30.0, check_same_thread=False)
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
                # Retired, not closed: the evictor is another thread, and its
                # close() would raise ProgrammingError while the owner keeps
                # using (or caching) the connection.
                self._retired.add(self._reader_pool.pop(0))
        return conn

    def close_readers(self) -> None:
        """Close every read-only connection this store opened (idempotent)."""
        # The calling thread caches its reader in thread-local storage: leaving
        # it there hands out a closed connection on the next _query.
        self._readers.conn = None
        with self._reader_lock:
            readers, self._reader_pool = self._reader_pool, []
            # Retired rather than forgotten: another thread still caches its
            # connection and must reopen instead of using the closed one.
            self._retired.update(readers)
            doomed = list(self._retired)
        for conn in doomed:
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
            # The v7 upgrade adds the chain columns only. It deliberately does
            # NOT seal the existing rows: a journal whose hashes were stripped
            # looks exactly like one written before the chain existed (an
            # attacker who owns the file can roll schema_version back too), so
            # sealing here would bless whatever the rows now claim. Accepting
            # pre-chain rows is the operator's call: 'loom audit seal'.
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
        runtime: str | None = "agent",
    ) -> None:
        """Insert a new session row with ``status='pending'``.

        ``mode`` is the pilot's trust contract: ``reproduce`` runs an explicit
        manifest and may carry an authoritative verdict; ``explore`` runs are
        explicitly non-authoritative.
        ``runtime`` is written with the row, so recovery routes on the recorded
        marker instead of guessing (spec §4.2). None records "the creator did not
        declare one": the drive then stops for a human instead of choosing a path.
        """
        if runtime is not None and runtime not in SESSION_RUNTIMES:
            raise ValueError(
                f"invalid runtime {runtime!r}: expected one of {sorted(SESSION_RUNTIMES)}"
            )
        now = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO sessions (session_id, batch_id, source, task_text,"
                " analysis_yaml, manifest_dir, status, created_at, updated_at,"
                " mode, data_dir, actor, pipeline_name, runtime)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
        """Move ``sessions.status`` along :data:`ALLOWED_TRANSITIONS` (B1/B6).

        The write is a CAS on the status read under the store lock: a terminal
        status is sticky (it has no outgoing edge), an illegal transition is
        ignored, and a concurrent writer that changed the row in between wins.
        Silently ignoring a refused transition is deliberate — every caller
        (finish, fail, approve…) is one branch of a race and must not turn
        "another writer won" into an exception on its own thread. An explicit
        follow-up uses :meth:`restart_status` instead.

        Raises:
            ValueError: If ``status`` is not an allowed lifecycle status.
                Also for an unknown session, as before.

        """
        if status not in SESSION_STATUSES:
            raise ValueError(
                f"invalid status {status!r}: expected one of {sorted(SESSION_STATUSES)}"
            )
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown session: {session_id}")
            current = str(row["status"])
            if current == status:
                return
            if current in TERMINAL_STATUSES or status not in ALLOWED_TRANSITIONS.get(
                current, frozenset()
            ):
                logger.info("session %s: ignored transition %s -> %s", session_id, current, status)
                return
            self._conn.execute(
                "UPDATE sessions SET status = ?, updated_at = ?"
                " WHERE session_id = ? AND status = ?",
                (status, _now(), session_id, current),
            )
            self._commit()

    @_rollback_on_error
    def transition_status(self, session_id: str, status: str, *, expected: str) -> bool:
        """Compare-and-set ``expected -> status``; True only when this call won.

        This is the durable claim the control plane needs: approve/cancel/finish
        can read a status, do slow work, and only then try to move it. A second
        caller that raced the transition gets ``False`` and must not drive.
        Unlike :meth:`update_status` this does not consult the transition table
        (the caller names both ends explicitly), but it still refuses to write
        an invalid status and still uses the ``WHERE status = ?`` guard.
        """
        if status not in SESSION_STATUSES:
            raise ValueError(
                f"invalid status {status!r}: expected one of {sorted(SESSION_STATUSES)}"
            )
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE sessions SET status = ?, updated_at = ?"
                " WHERE session_id = ? AND status = ?",
                (status, _now(), session_id, expected),
            )
            self._commit()
        return cursor.rowcount > 0

    @_rollback_on_error
    def restart_status(self, session_id: str) -> str:
        """CAS a terminal session back to ``running`` for an explicit follow-up.

        ``update_status`` keeps terminal statuses sticky (B1/B6); a rewind or a
        user follow-up is a *new turn*, not a transition of the old one, so it
        goes through this method. It still fails against a concurrent writer:
        the ``WHERE status = ?`` predicate is the same CAS as everywhere else.

        Returns:
            ``"running"`` when applied, or the status that won the race.

        Raises:
            ValueError: Unknown session.

        """
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown session: {session_id}")
            current = str(row["status"])
            if current not in TERMINAL_STATUSES:
                return current
            cursor = self._conn.execute(
                "UPDATE sessions SET status = 'running', updated_at = ?"
                " WHERE session_id = ? AND status = ?",
                (_now(), session_id, current),
            )
            self._commit()
        return "running" if cursor.rowcount > 0 else current

    @_rollback_on_error
    def cancel_if_active(self, session_id: str) -> str:
        """Move a session to ``cancelled`` unless it is already terminal.

        The conditional UPDATE is the claim: a session that reached a terminal
        status (TERMINAL_STATUSES: ``done``/``failed``/``cancelled``/``refused``) between the caller's status
        read and this write keeps it instead of being regressed to ``cancelled`` by
        a cancel that raced the finish.

        Returns:
            The resulting status: ``cancelled`` when applied, or the terminal
            status the row already had.

        Raises:
            ValueError: Unknown session.

        """
        with self._lock:
            placeholders = ", ".join("?" for _ in TERMINAL_STATUSES)
            self._conn.execute(
                "UPDATE sessions SET status = 'cancelled', updated_at = ?"
                f" WHERE session_id = ? AND status NOT IN ({placeholders})",
                (_now(), session_id, *TERMINAL_STATUSES),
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

    # -- pilot: modes, sharing, audit -------------------------------------------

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
    def set_pipeline_name(self, session_id: str, pipeline_name: str) -> None:
        """Remember the pipeline a session runs (used by the estimate endpoint)."""
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET pipeline_name = ?, updated_at = ? WHERE session_id = ?",
                (pipeline_name, _now(), session_id),
            )
            self._commit()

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

    @_rollback_on_error
    def dismiss_notification(self, notification_id: int) -> str | None:
        """Remove one Inbox notice; return its session id, None when absent.

        The session id is what the audit row needs: a dismissal is attributed
        to the run whose notice it removed, not to no run at all. Read and
        delete share one lock, so the row cannot change in between.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT session_id FROM notifications WHERE id = ?", (int(notification_id),)
            ).fetchone()
            if row is None:
                return None
            self._conn.execute("DELETE FROM notifications WHERE id = ?", (int(notification_id),))
            self._commit()
        return str(row["session_id"])

    @_rollback_on_error
    def clear_notifications(self, session_id: str | None = None) -> int:
        """Drop every Inbox notice (or one session's); returns the row count."""
        with self._lock:
            if session_id is None:
                cursor = self._conn.execute("DELETE FROM notifications")
            else:
                cursor = self._conn.execute(
                    "DELETE FROM notifications WHERE session_id = ?", (session_id,)
                )
            self._commit()
        return int(cursor.rowcount or 0)

    def max_notification_id(self) -> int:
        """Highest Inbox-notice id (the global stream's notice cursor)."""
        with self._lock:
            row = self._conn.execute("SELECT MAX(id) AS last FROM notifications").fetchone()
        last = row["last"] if row is not None else None
        return int(last or 0)

    def notifications_after(self, notification_id: int, *, limit: int = 64) -> list[dict]:
        """Inbox notices inserted after ``notification_id``, oldest first.

        A notice is a row in its own table, not a journal event, so the global
        SSE stream needs this separate cursor to wake the badge when a job
        finishes in another process.
        """
        rows = self._query(
            "SELECT id, session_id, kind, created_at FROM notifications"
            " WHERE id > ? ORDER BY id ASC LIMIT ?",
            (int(notification_id), int(limit)),
        )
        return [dict(row) for row in rows]

    def list_hitl_inbox(self) -> list[dict]:
        """Every run waiting for a human, oldest first (pilot HITL inbox).

        Notifications (Task 6a: a finished background job, a fired schedule)
        are appended after the waiting runs so they light up the same Inbox.
        A notification row carries waiting_since=None on purpose: it is not a
        decision that ages, so it never escalates and the HITL auto-cancel
        sweep (which keys on the age) never touches it. Notices are dismissed
        explicitly (:meth:`dismiss_notification`, :meth:`clear_notifications`):
        opening the session or the Inbox's clear action is the acknowledgement.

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
                " n.id AS notification_id, n.kind AS pending_type, n.content AS pending_content,"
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
        """Append one attributed human action, chained to the previous row.

        The previous hash is read and the new row written inside one BEGIN
        IMMEDIATE transaction, so two writers cannot fork the chain. The
        per-install key is created on the first write; when it cannot be read or
        created this raises instead of writing a row no chain could cover.

        Raises:
            AuditKeyError: The key is missing, unreadable or cannot be created.
            RuntimeError: The newest row is unsealed (written by a path that
                bypassed this method); a new row would hide that hole.

        """
        key = self._audit_key_bytes()
        with self.write_transaction() as conn:
            previous = self._audit_head(conn)
            created_at = _now()
            row_hash = chain_row(key, previous, actor, action, session_id, detail, created_at)
            conn.execute(
                "INSERT INTO audit"
                " (actor, action, session_id, detail, created_at, prev_hash, row_hash)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (actor, action, session_id, detail, created_at, previous, row_hash),
            )

    def verify_audit_chain(self) -> AuditChainStatus:
        """Recompute the audit HMAC chain and report where it breaks.

        Rows are walked in id order: each row must name the previous row's hash
        and match the HMAC of its own fields. The key is read from disk on every
        pass, so a database copied without its key file is reported as
        unverifiable, never as clean.

        What this does NOT prove: an attacker who holds both the database and
        the key file can recompute the whole chain, and deleting the newest rows
        leaves a shorter chain that still verifies. Detecting either needs an
        external anchor (a published head hash or a copy of the journal); the
        chain is tamper-evident, not tamper-proof.
        """
        key, key_problem = self._audit_key_without_creating()
        if key is None:
            # A journal with no rows has nothing to attest and no key yet (the
            # first audited write creates it). That is a fresh install, not a
            # broken chain, so it is reported as such -- still ok=False: an
            # empty journal is not evidence of integrity either (a stripped
            # journal looks identical, which is why the answer never says
            # "clean").
            empty = int(self._query("SELECT COUNT(*) AS n FROM audit")[0]["n"]) == 0
            return AuditChainStatus(
                ok=False,
                checked=0,
                broken_at=None,
                reason=(
                    "the audit journal is empty; the key is created by the first audited write"
                    if empty
                    else (key_problem or "the audit key is not available")
                ),
                key_present=False,
                empty=empty,
            )
        rows = self._query(
            "SELECT id, actor, action, session_id, detail, created_at, prev_hash, row_hash"
            " FROM audit ORDER BY id"
        )
        previous = GENESIS_HASH
        checked = 0
        for row in rows:
            row_id = int(row["id"])
            if row["prev_hash"] != previous:
                return AuditChainStatus(
                    ok=False,
                    checked=checked,
                    broken_at=row_id,
                    reason=f"row {row_id} does not link to the previous row",
                    key_present=True,
                )
            stored = row["row_hash"]
            if stored is None:
                return AuditChainStatus(
                    ok=False,
                    checked=checked,
                    broken_at=row_id,
                    reason=f"row {row_id} is not sealed",
                    key_present=True,
                )
            if not row_matches(
                key,
                previous,
                row["actor"],
                row["action"],
                row["session_id"],
                row["detail"],
                row["created_at"],
                str(stored),
            ):
                return AuditChainStatus(
                    ok=False,
                    checked=checked,
                    broken_at=row_id,
                    reason=f"row {row_id} does not match its HMAC",
                    key_present=True,
                )
            previous = str(stored)
            checked += 1
        if not rows:
            if self._audit_key_path is None:
                # In-memory store: the ephemeral key exists from construction,
                # so an empty journal is the normal state, not a wipe.
                return AuditChainStatus(
                    ok=True,
                    checked=0,
                    broken_at=None,
                    reason="the in-memory audit journal is empty",
                    key_present=True,
                    empty=True,
                )
            # File-backed store: the key is created by the FIRST audited write,
            # so a key without rows means the rows were removed (or that write
            # failed after the key landed). Reporting this as clean would
            # launder a wiped journal -- exactly what the chain exists to make
            # visible (review of the fixes, 2026-11-12).
            return AuditChainStatus(
                ok=False,
                checked=0,
                broken_at=None,
                reason=(
                    "the audit journal is empty while its key exists: the rows were"
                    " removed (or the first write failed); remove the key file only"
                    " for a genuinely fresh install"
                ),
                key_present=True,
                empty=True,
            )
        return AuditChainStatus(
            ok=True,
            checked=checked,
            broken_at=None,
            reason=f"{checked} audit row(s) verified",
            key_present=True,
        )

    def seal_audit_journal(self) -> int:
        """Chain rows written before the audit chain existed (explicit operator act).

        Opening a database never seals anything: a journal whose hashes were
        stripped is indistinguishable from one written before the chain existed
        (whoever owns the file can roll ``schema_version`` back too), so sealing on
        open would turn a forged journal into a clean one. This method is the one
        place that accepts pre-chain rows as the record, and it runs only when a
        human asks for it (``loom audit seal``).

        A journal that is already partly sealed is repaired only when the sealed
        prefix verifies: the unsealed rows must be the tail, not a hole.

        Returns:
            The number of rows sealed; 0 when there is nothing to do.

        Raises:
            AuditKeyError: The journal is partly sealed but its key is gone.
            AuditChainError: The sealed prefix does not verify.
        """
        with self.write_transaction() as conn:
            total, hashed = self._audit_seal_counts(conn)
            if total == 0 or hashed == total:
                return 0
            if hashed == 0:
                return seal_unhashed_rows(conn, self._audit_key_bytes())
            key, reason = self._audit_key_without_creating()
            if key is None:
                raise AuditKeyError(reason or "the audit key is not available")
            return seal_unhashed_rows(conn, key)

    def _audit_key_bytes(self) -> bytes:
        """The key a write needs, created on first use; raises when unavailable."""
        if self._audit_key is not None:
            return self._audit_key
        path = self._audit_key_path
        if path is None:
            raise AuditKeyError("the audit key is not configured")
        return load_or_create_key(path)

    def _audit_key_without_creating(self) -> tuple[bytes | None, str | None]:
        """The key for a read-only pass, or (None, reason) when it is absent.

        Verification and repair must not create the key: a missing key is the
        answer, not something to fix silently.
        """
        if self._audit_key is not None:
            return self._audit_key, None
        path = self._audit_key_path
        if path is None:
            return None, "the audit key is not configured"
        try:
            key = read_key(path)
        except AuditKeyError as exc:
            return None, str(exc)
        if key is None:
            return None, f"the audit key {path} is missing: the journal cannot be verified"
        return key, None

    @staticmethod
    def _audit_head(conn: sqlite3.Connection) -> str:
        """Hash of the newest audit row (the genesis value on an empty journal).

        An unsealed newest row means something wrote the journal without the
        chain (an old release, or a writer bypassing this store). Refusing is
        the honest answer: chaining onto it would launder that row.
        """
        row = conn.execute("SELECT row_hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return GENESIS_HASH
        stored = row["row_hash"]
        if stored is None:
            raise AuditJournalUnsealed(
                "the newest audit row is unsealed: the journal was written without the"
                " HMAC chain (or its hashes were stripped). Run 'loom audit verify' and,"
                " for a journal that predates the chain, 'loom audit seal' once."
            )
        return str(stored)

    @staticmethod
    def _audit_seal_counts(conn: sqlite3.Connection) -> tuple[int, int]:
        """Total audit rows and how many already carry a hash."""
        row = conn.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(row_hash IS NOT NULL), 0) AS hashed FROM audit"
        ).fetchone()
        return int(row["total"]), int(row["hashed"])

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

    def list_audit(
        self,
        *,
        limit: int = 100,
        session_id: str | None = None,
        before_id: int | None = None,
    ) -> list[dict]:
        """Newest audit rows, optionally for one session.

        ``before_id`` pages backwards through the journal: pass the ``id`` of
        the last row of the previous page.
        """
        query = "SELECT * FROM audit"
        params: tuple = ()
        clauses: list[str] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params += (session_id,)
        if before_id is not None:
            clauses.append("id < ?")
            params += (int(before_id),)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY id DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(query, (*params, limit)).fetchall()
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
                    "notifications",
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

        Codes, not prose, so a caller can report why a session cannot be
        deleted before offering the deletion, instead of advertising it as
        reclaimable and discovering the refusal only while deleting.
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

    def sessions_with_lapsed_lease(self) -> list[str]:
        """Sessions still ``running`` whose execution lease is gone or expired.

        The periodic recovery sweep asks this. A process that dies between the
        lease claim and the terminal status leaves the session ``running`` with a
        lease that outlives it (EXECUTION_LEASE_TTL_S); the startup recovery runs
        once, while that lease is still live, so it cannot adopt the session and
        nothing would ever try again. A live lease of ANY owner is excluded here:
        the sweep must never steal a session somebody is still driving.

        Returns:
            Session ids, oldest first.

        """
        rows = self._query(
            "SELECT s.session_id FROM sessions AS s"
            " LEFT JOIN execution_leases AS l ON l.session_id = s.session_id"
            " WHERE s.status = 'running'"
            "   AND (l.session_id IS NULL OR l.expires_at <= ?)"
            " ORDER BY s.created_at ASC, s.session_id ASC",
            (_now(),),
        )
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
            type: HITL type (agent_question, effect_approval, admission, or a
                run-recovery type such as manual_review).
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

    def take_pending(self, session_id: str) -> dict | None:
        """Remove and return the pending HITL point in one transaction.

        ``get_pending`` followed by ``clear_pending`` is two transactions: a
        gate created in between would be deleted by the clear while the caller
        announced a decision for the gate it read. One write transaction means
        the row a caller announces is exactly the row it removed.

        Returns:
            ``{session_id, type, content, created_at}``, or ``None`` when
            nothing was pending.

        """
        with self.write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM hitl_pending WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM hitl_pending WHERE session_id = ?", (session_id,))
        return dict(row)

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

    def events_of_kinds(self, session_id: str, kinds: Sequence[str]) -> list[dict]:
        """List session events of the given kinds in ascending seq order.

        Finalisation and provenance need one or two kinds out of a journal that
        can hold thousands of rows. Filtering in SQL keeps the payloads of
        unrelated events out of Python; the (session_id, seq) primary key still
        narrows the scan to one session.

        Args:
            session_id: Session identifier.
            kinds: Event kinds to return; an empty sequence returns nothing.

        Returns:
            Event rows as dicts (session_id, seq, kind, payload, created_at).

        """
        if not kinds:
            return []
        placeholders = ",".join("?" for _ in kinds)
        rows = self._query(
            f"SELECT * FROM events WHERE session_id = ? AND kind IN ({placeholders})"
            " ORDER BY seq ASC",
            (session_id, *kinds),
        )
        return [dict(row) for row in rows]

    def max_event_rowid(self) -> int:
        """Highest insertion rowid of the events table (the global cursor).

        ``seq`` is per session, so the inbox stream needs a cross-session
        cursor; SQLite's implicit rowid is that cursor and survives restarts.
        A DELETE rewinds it (SQLite reuses the highest rowid), so the stream
        keeps :meth:`event_row_identity` next to it to notice the rewind.
        """
        with self._lock:
            row = self._conn.execute("SELECT MAX(rowid) AS last FROM events").fetchone()
        last = row["last"] if row is not None else None
        return int(last or 0)

    def event_row_identity(self, rowid: int) -> tuple[str, int] | None:
        """The event a cursor rowid points at, or None when that row is gone.

        ``(session_id, seq)`` identifies the row across a rowid reuse: after a
        tail delete the next insert takes the deleted rowid, and the cursor is
        stale even though ``rowid = ?`` still matches a row.
        """
        rows = self._query("SELECT session_id, seq FROM events WHERE rowid = ?", (int(rowid),))
        if not rows:
            return None
        return str(rows[0]["session_id"]), int(rows[0]["seq"])

    def events_after_rowid(self, rowid: int, *, limit: int = 256) -> list[dict]:
        """One bounded page of events inserted after ``rowid``, oldest first.

        The global SSE stream used to be in-process only, so an event published
        by the worker never woke the API's badge. This query is the shared
        cursor both processes see. The page is deliberately NOT filtered by
        kind: ``kind IN (...)`` over a rowid range has no index and rescans
        the whole tail on every poll, while the unfiltered page walks the rowid
        index and lets the caller's cursor advance past rows it ignores.
        """
        rows = self._query(
            "SELECT rowid AS event_rowid, session_id, seq, kind, payload, created_at"
            " FROM events WHERE rowid > ? ORDER BY rowid ASC LIMIT ?",
            (int(rowid), int(limit)),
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

    def max_event_seq(self, session_id: str) -> int:
        """Highest stored seq for a session (0 when it has no events).

        An ephemeral live frame (``answer_delta``) has no stored row of its
        own, so it reuses this seq as its SSE ``id:``: the client's cursor then
        never advances past an event a reload cannot replay.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(seq) AS last FROM events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        last = row["last"] if row is not None else None
        return int(last or 0)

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
