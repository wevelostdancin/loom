"""Tamper-evident audit journal: the HMAC chain, sealing and verification.

The audit table is the evidence surface of the platform, so whoever can write
the database file must not be able to rewrite history silently. These tests pin
the chain contract: every row carries the HMAC-SHA256 of its own fields and the
previous row's hash, and verification names the row that broke the chain.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
from collections.abc import Generator
from itertools import pairwise
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from loom.cli.main import app as cli_app
from loom.core.config import LoomConfig
from loom.execution.ledger import (
    InputManifest,
    RunLedger,
    RunRecord,
    RunState,
    VerificationState,
)
from loom.execution.models import ExecutionPlan, PlanLimits, PlanStep, seal_plan
from loom.execution.plan_store import PlanStore
from loom.server.api import create_app
from loom.store import SCHEMA_VERSION, SessionStore
from loom.store.audit import AuditChainError, AuditKeyError, load_or_create_key

#: The fixed first link of a journal: 64 hex characters of zero. The value is a
#: published part of the chain format, not an implementation detail.
GENESIS = "0" * 64


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    """Path of the sqlite database the tests tamper with."""
    return tmp_path / "loom.db"


@pytest.fixture()
def store(db_path: Path) -> Generator[SessionStore, None, None]:
    """File-backed store; the audit key file lands next to the database."""
    session_store = SessionStore(str(db_path))
    yield session_store
    session_store.close()


def _key_file(db_path: Path) -> Path:
    """Default key path derived from the database path."""
    return db_path.with_name(db_path.name + ".audit-key")


def _raw(db_path: Path, sql: str, params: tuple = ()) -> None:
    """Write to the database the way an attacker (or an old release) would."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _scalar(db_path: Path, sql: str) -> object:
    """Read one value from the database on a separate connection."""
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(sql).fetchone()
    finally:
        conn.close()
    return None if row is None else row[0]


def _fill(store: SessionStore, count: int = 3) -> None:
    """Append count attributed actions with distinct content."""
    for index in range(count):
        store.add_audit("pilot", f"action{index}", "s1", f"detail {index}")


def _plan(goal: str, session_id: str) -> ExecutionPlan:
    """One sealed plan with a single step, enough to prepare a run."""
    step = PlanStep(
        id="step1",
        pipeline="demo",
        params={"min_quality": 20},
        pipeline_content_hash="0" * 64,
    )
    return seal_plan(session_id=session_id, goal=goal, steps=(step,), limits=PlanLimits())


def _prepare(
    store: SessionStore, ledger: RunLedger, work_dir: Path, goal: str, session_id: str
) -> RunRecord:
    """Write the pre-launch RunRecord the ledger tests start from."""
    plan = _plan(goal, session_id)
    PlanStore(store).save(plan)
    return ledger.prepare(
        plan,
        plan.steps[0],
        1,
        str(work_dir),
        InputManifest.empty(),
        None,
        None,
    )


def test_the_chain_grows_and_verifies(store: SessionStore) -> None:
    """Each append links to the previous row; a clean journal verifies."""
    _fill(store)

    status = store.verify_audit_chain()
    assert status.ok is True, status
    assert status.checked == 3
    assert status.broken_at is None
    assert status.key_present is True

    rows = sorted(store.list_audit(), key=lambda row: row["id"])
    assert rows[0]["prev_hash"] == GENESIS
    for previous, row in pairwise(rows):
        assert row["prev_hash"] == previous["row_hash"]
    assert all(len(row["row_hash"]) == 64 for row in rows)


@pytest.mark.parametrize("column", ["actor", "action", "detail", "created_at"])
def test_a_tampered_field_is_detected_at_that_row(
    store: SessionStore, db_path: Path, column: str
) -> None:
    """Changing a hashed field without the key breaks row 2."""
    _fill(store)
    # The column name comes from the parametrize list above, never from input.
    _raw(db_path, f"UPDATE audit SET {column} = 'forged' WHERE id = 2")

    status = store.verify_audit_chain()
    assert status.ok is False
    assert status.broken_at == 2
    assert status.checked == 1
    assert "2" in status.reason


def test_deleting_a_middle_row_breaks_the_link(store: SessionStore, db_path: Path) -> None:
    """Row 3 still points at the hash of the deleted row 2."""
    _fill(store)
    _raw(db_path, "DELETE FROM audit WHERE id = 2")

    status = store.verify_audit_chain()
    assert status.ok is False
    assert status.broken_at == 3
    assert status.checked == 1
    assert "link" in status.reason.lower()


def test_an_unsealed_row_is_reported_as_broken(store: SessionStore, db_path: Path) -> None:
    """A row whose hash was stripped cannot pass for a sealed one."""
    _fill(store, 1)
    _raw(db_path, "UPDATE audit SET row_hash = NULL WHERE id = 1")

    status = store.verify_audit_chain()
    assert status.ok is False
    assert status.broken_at == 1
    assert "not sealed" in status.reason


def test_a_forged_row_without_the_key_is_detected(store: SessionStore, db_path: Path) -> None:
    """A writer without the key cannot append a row that verifies."""
    store.add_audit("pilot", "real", "s1", "one")
    head = store.list_audit()[0]
    _raw(
        db_path,
        "INSERT INTO audit"
        " (actor, action, session_id, detail, created_at, prev_hash, row_hash)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "pilot",
            "forged",
            "s1",
            "not mine",
            "2026-01-01T00:00:00+00:00",
            head["row_hash"],
            "0" * 64,
        ),
    )

    status = store.verify_audit_chain()
    assert status.ok is False
    assert status.broken_at == 2
    assert status.checked == 1


def test_a_legacy_journal_is_sealed_only_by_the_explicit_operator_step(
    tmp_path: Path,
) -> None:
    """A v6 database is not sealed on open; the operator accepts it once, on purpose.

    Opening cannot tell a pre-chain journal from one whose hashes were stripped
    (whoever owns the file can roll schema_version back), so the verifier
    reports the unsealed rows instead of inventing trust.
    """
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            "CREATE TABLE audit ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT, action TEXT,"
            " session_id TEXT, detail TEXT, created_at TEXT);"
            "CREATE TABLE schema_version ("
            " id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL);"
            "INSERT INTO schema_version (id, version) VALUES (1, 6);"
        )
        for index in range(3):
            conn.execute(
                "INSERT INTO audit (actor, action, session_id, detail, created_at)"
                " VALUES ('pilot', ?, 's1', ?, '2026-01-01T00:00:00+00:00')",
                (f"legacy{index}", f"detail {index}"),
            )
        conn.commit()
    finally:
        conn.close()

    store = SessionStore(str(db_path))
    try:
        assert SCHEMA_VERSION >= 7
        assert _scalar(db_path, "SELECT version FROM schema_version") == SCHEMA_VERSION
        # The migration added the columns; nothing was sealed and no key exists yet.
        assert _scalar(db_path, "SELECT COUNT(*) FROM audit WHERE row_hash IS NULL") == 3
        status = store.verify_audit_chain()
        assert status.ok is False
        assert status.key_present is False

        # The explicit step is the operator's acceptance of the pre-chain rows.
        assert store.seal_audit_journal() == 3
        status = store.verify_audit_chain()
        assert status.ok is True, status
        assert status.checked == 3
        assert store.seal_audit_journal() == 0

        rows = sorted(store.list_audit(), key=lambda row: row["id"])
        assert all(row["row_hash"] for row in rows)
        assert rows[0]["prev_hash"] == GENESIS
        for previous, row in pairwise(rows):
            assert row["prev_hash"] == previous["row_hash"]
    finally:
        store.close()

    # Sealing is idempotent: reopening keeps the hashes it already wrote.
    reopened = SessionStore(str(db_path))
    try:
        assert sorted(reopened.list_audit(), key=lambda row: row["id"]) == rows
        assert reopened.verify_audit_chain().ok is True
    finally:
        reopened.close()


def test_a_tampered_row_with_a_stripped_hash_is_not_resealed(tmp_path: Path) -> None:
    """The laundering path: strip a hash and reopen - opening must seal nothing."""
    db_path = tmp_path / "launder.db"
    store = SessionStore(str(db_path))
    try:
        _fill(store)
    finally:
        store.close()
    _raw(db_path, "UPDATE audit SET detail = 'forged', row_hash = NULL WHERE id = 2")

    reopened = SessionStore(str(db_path))
    try:
        rows = {row["id"]: row for row in reopened.list_audit()}
        # The repair refused: the stripped row is still unsealed, and the row
        # after it keeps the hash it already had.
        assert rows[2]["row_hash"] is None
        assert rows[3]["row_hash"] is not None
        # Verification reports the break instead of a freshly blessed chain.
        status = reopened.verify_audit_chain()
        assert status.ok is False
        assert status.broken_at == 2
        assert "not sealed" in status.reason
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("sql", "params", "broken_at"),
    [
        ("UPDATE audit SET detail = 'forged' WHERE id = 1", (), 1),
        ("UPDATE audit SET prev_hash = ? WHERE id = 2", (GENESIS,), 2),
    ],
)
def test_a_tampered_sealed_prefix_blocks_the_tail_repair(
    tmp_path: Path, sql: str, params: tuple, broken_at: int
) -> None:
    """A broken sealed prefix is reported, not completed into a valid chain."""
    db_path = tmp_path / "prefix.db"
    store = SessionStore(str(db_path))
    try:
        _fill(store)
    finally:
        store.close()
    _raw(db_path, sql, params)
    _raw(db_path, "UPDATE audit SET row_hash = NULL WHERE id = 3")

    reopened = SessionStore(str(db_path))
    try:
        # Opening repairs nothing ...
        assert {row["id"]: row for row in reopened.list_audit()}[3]["row_hash"] is None
        # ... the explicit seal refuses to complete a broken prefix ...
        with pytest.raises(AuditChainError):
            reopened.seal_audit_journal()
        # ... and verification names the tampered row.
        status = reopened.verify_audit_chain()
        assert status.ok is False
        assert status.broken_at == broken_at
    finally:
        reopened.close()


def test_a_deleted_key_is_not_recreated_for_a_stripped_tail(tmp_path: Path) -> None:
    """A missing key plus an unsealed tail is reported, never repaired with a new key."""
    db_path = tmp_path / "tail.db"
    store = SessionStore(str(db_path))
    try:
        _fill(store)
    finally:
        store.close()
    _key_file(db_path).unlink()
    _raw(db_path, "UPDATE audit SET row_hash = NULL WHERE id = 3")

    reopened = SessionStore(str(db_path))
    try:
        assert not _key_file(db_path).exists()
        assert {row["id"]: row for row in reopened.list_audit()}[3]["row_hash"] is None
        status = reopened.verify_audit_chain()
        assert status.ok is False
        assert status.key_present is False
        assert "key" in status.reason.lower()
    finally:
        reopened.close()


def test_a_fully_stripped_journal_is_not_resealed_with_a_new_key(tmp_path: Path) -> None:
    """NULL every hash and delete the key: reopening must not bless the rows."""
    db_path = tmp_path / "wiped.db"
    store = SessionStore(str(db_path))
    try:
        _fill(store)
    finally:
        store.close()
    _key_file(db_path).unlink()
    _raw(db_path, "UPDATE audit SET prev_hash = NULL, row_hash = NULL")

    reopened = SessionStore(str(db_path))
    try:
        assert not _key_file(db_path).exists()
        assert all(row["row_hash"] is None for row in reopened.list_audit())
        status = reopened.verify_audit_chain()
        assert status.ok is False
        assert status.key_present is False
    finally:
        reopened.close()


def test_the_key_file_is_private_and_never_leaks_into_reads(
    store: SessionStore, db_path: Path
) -> None:
    """The install key is 0600, 32 random bytes as hex, and never read back."""
    store.add_audit("pilot", "export", "s1", "bytes=1")

    key_file = _key_file(db_path)
    assert key_file.is_file()
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    secret = key_file.read_text(encoding="utf-8").strip()
    assert len(secret) == 64
    assert all(char in "0123456789abcdef" for char in secret)

    # Neither the audit reads nor the verification status may carry the key.
    assert secret not in str(store.list_audit())
    assert secret not in str(store.verify_audit_chain())


def test_an_explicit_key_path_overrides_the_derived_one(tmp_path: Path) -> None:
    """Tests (and a split deployment) can point the key somewhere else."""
    db_path = tmp_path / "custom.db"
    key_path = tmp_path / "keys" / "audit.key"
    key_path.parent.mkdir()
    store = SessionStore(str(db_path), audit_key_path=key_path)
    try:
        store.add_audit("pilot", "one", "s1", "detail")
        assert key_path.is_file()
        assert not _key_file(db_path).exists()
        assert store.verify_audit_chain().ok is True
    finally:
        store.close()


def test_a_missing_key_is_not_reported_as_ok(store: SessionStore, db_path: Path) -> None:
    """Without the key the chain cannot be checked: that is not a clean bill."""
    _fill(store)
    _key_file(db_path).unlink()

    status = store.verify_audit_chain()
    assert status.ok is False
    assert status.key_present is False
    assert status.broken_at is None
    assert "key" in status.reason.lower()
    # The rows stay readable: a lost key is not a crash and not corruption.
    assert len(store.list_audit()) == 3


def test_an_uncreatable_key_fails_closed(tmp_path: Path) -> None:
    """add_audit raises instead of writing a row the chain cannot cover."""
    blocked = tmp_path / "key-is-a-directory"
    blocked.mkdir()
    store = SessionStore(str(tmp_path / "closed.db"), audit_key_path=blocked)
    try:
        with pytest.raises(RuntimeError, match="key"):
            store.add_audit("pilot", "one", "s1", "detail")
        assert store.list_audit() == []
    finally:
        store.close()


@pytest.mark.parametrize("contents", ["not-a-key", "00" * 16])
def test_a_corrupt_key_fails_closed(store: SessionStore, db_path: Path, contents: str) -> None:
    """A garbled or truncated key is an error, never a silently empty chain."""
    store.add_audit("pilot", "one", "s1", "detail")
    _key_file(db_path).write_text(contents, encoding="utf-8")

    status = store.verify_audit_chain()
    assert status.ok is False
    assert status.key_present is False
    assert "corrupt" in status.reason.lower()
    with pytest.raises(RuntimeError, match="corrupt"):
        store.add_audit("pilot", "two", "s1", "detail")


def test_a_key_in_a_missing_directory_fails_closed(tmp_path: Path) -> None:
    """The key is never written into a directory that does not exist."""
    store = SessionStore(
        str(tmp_path / "nested.db"), audit_key_path=tmp_path / "missing" / "audit.key"
    )
    try:
        with pytest.raises(RuntimeError, match="cannot create the audit key"):
            store.add_audit("pilot", "one", "s1", "detail")
        assert store.list_audit() == []
    finally:
        store.close()


def test_a_racing_first_write_uses_the_existing_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two processes creating the key at once agree on the file one of them won."""
    key_file = tmp_path / "race.audit-key"
    expected = bytes.fromhex("ab" * 32)
    reads = iter([None, expected])

    def racing_read(path: Path) -> bytes | None:
        return next(reads)

    def lose_the_race(*args: object, **kwargs: object) -> int:
        raise FileExistsError

    monkeypatch.setattr("loom.store.audit.read_key", racing_read)
    monkeypatch.setattr("loom.store.audit.os.open", lose_the_race)
    assert load_or_create_key(key_file) == expected


def test_a_key_that_disappears_during_creation_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Losing the race to a key that is then gone is an error, not a fresh key."""
    key_file = tmp_path / "vanished.audit-key"
    monkeypatch.setattr("loom.store.audit.read_key", lambda path: None)

    def lose_the_race(*args: object, **kwargs: object) -> int:
        raise FileExistsError

    monkeypatch.setattr("loom.store.audit.os.open", lose_the_race)
    with pytest.raises(RuntimeError, match="disappeared"):
        load_or_create_key(key_file)


def test_an_unwritable_key_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A key that cannot be written is an error, never a silently unsealed row."""
    key_file = tmp_path / "unwritable.audit-key"

    def refuse_write(*args: object, **kwargs: object) -> int:
        raise OSError("disk full")

    monkeypatch.setattr("loom.store.audit.os.write", refuse_write)
    with pytest.raises(RuntimeError, match="cannot write the audit key"):
        load_or_create_key(key_file)


def test_an_unsealed_newest_row_blocks_the_next_append(store: SessionStore, db_path: Path) -> None:
    """A row written without the chain is repaired, not chained onto."""
    store.add_audit("pilot", "one", "s1", "detail")
    _raw(db_path, "UPDATE audit SET prev_hash = NULL, row_hash = NULL WHERE id = 1")

    with pytest.raises(RuntimeError, match="unsealed"):
        store.add_audit("pilot", "two", "s1", "detail")


def test_sealing_resumes_after_a_partial_pass(tmp_path: Path) -> None:
    """A crash between sealing rows is repaired by re-running the explicit step."""
    db_path = tmp_path / "partial.db"
    store = SessionStore(str(db_path))
    try:
        _fill(store)
    finally:
        store.close()
    # Simulate the crash: the first row is sealed, the rest are not.
    _raw(db_path, "UPDATE audit SET prev_hash = NULL, row_hash = NULL WHERE id > 1")

    reopened = SessionStore(str(db_path))
    try:
        # Opening repairs nothing ...
        assert reopened.verify_audit_chain().ok is False
        # ... the explicit step resumes the interrupted seal.
        assert reopened.seal_audit_journal() == 2
        status = reopened.verify_audit_chain()
        assert status.ok is True, status
        assert status.checked == 3
    finally:
        reopened.close()


def test_an_empty_journal_verifies() -> None:
    """An in-memory journal has its ephemeral key and nothing to check."""
    store = SessionStore(":memory:")
    try:
        status = store.verify_audit_chain()
        assert status.ok is True
        assert status.checked == 0
        assert status.key_present is True
    finally:
        store.close()


def test_a_fresh_file_store_without_a_key_is_not_ok(tmp_path: Path) -> None:
    """The key is created lazily: before any write there is nothing to verify with."""
    store = SessionStore(str(tmp_path / "fresh.db"))
    try:
        status = store.verify_audit_chain()
        assert status.ok is False
        assert status.key_present is False
        assert status.checked == 0
    finally:
        store.close()


def test_an_in_memory_store_keeps_an_ephemeral_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An in-memory store never writes a key file next to the process."""
    monkeypatch.chdir(tmp_path)
    store = SessionStore(":memory:")
    try:
        store.add_audit("pilot", "one", "s1", "detail")
        status = store.verify_audit_chain()
        assert status.ok is True
        assert status.checked == 1
        assert status.key_present is True
        assert list(tmp_path.iterdir()) == []
    finally:
        store.close()


def test_the_ledger_audit_events_join_the_chain(store: SessionStore, tmp_path: Path) -> None:
    """The three RunLedger transitions write chained rows, not raw ones.

    mark_verification(invalid), accept_without_exit_code and cancel used to
    INSERT INTO audit directly, which left the journal unverifiable.
    """
    for session_id in ("s1", "s2", "s3"):
        store.create_session(session_id, source="interactive")
    ledger = RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a")

    cancelled = _prepare(store, ledger, tmp_path / "cancelled", "cancel me", "s1")
    ledger.cancel(cancelled.run_id, "operator-1")

    accepted = _prepare(store, ledger, tmp_path / "accepted", "accept me", "s2")
    ledger.mark_launch_lock(accepted.run_id, str(tmp_path / "accepted" / "launch.lock"))
    ledger.mark_running(accepted.run_id, 1234)
    ledger.freeze_outputs(accepted.run_id, {"summary": {"sha256": "a" * 64, "size": 5}})
    ledger.mark_verification(accepted.run_id, VerificationState.VERIFIED)
    ledger.finish(accepted.run_id, RunState.VERIFIED_WITHOUT_EXIT_CODE, {"outputs": []}, None)
    RunLedger(store).accept_without_exit_code(accepted.run_id, "operator-1")

    finished = _prepare(store, ledger, tmp_path / "finished", "invalidate me", "s3")
    ledger.mark_launch_lock(finished.run_id, str(tmp_path / "finished" / "launch.lock"))
    ledger.mark_running(finished.run_id, 1234)
    ledger.freeze_outputs(finished.run_id, {"summary": {"sha256": "b" * 64, "size": 5}})
    ledger.mark_verification(finished.run_id, VerificationState.VERIFIED)
    ledger.finish(finished.run_id, RunState.SUCCEEDED, {"steps": ["step1"]}, 0)
    RunLedger(store).mark_verification(
        finished.run_id, VerificationState.INVALID, actor="recovery-1"
    )

    actions = {row["action"] for row in store.list_audit()}
    assert actions == {"cancel_run", "accept_without_exit_code", "verification_invalidated"}
    status = store.verify_audit_chain()
    assert status.ok is True, status
    assert status.checked == 3


def test_the_verification_endpoint_reports_the_status(tmp_path: Path) -> None:
    """GET /audit/verify is the read-only surface of the same verdict."""
    db_path = tmp_path / "api.db"
    app = create_app(LoomConfig(db_path=str(db_path)))
    client = TestClient(app)
    store = app.state.store
    store.add_audit("pilot", "one", "s1", "detail")

    clean = client.get("/audit/verify")
    assert clean.status_code == 200
    body = clean.json()
    assert body["ok"] is True
    assert body["checked"] == 1
    assert body["broken_at"] is None
    assert body["key_present"] is True

    _raw(db_path, "UPDATE audit SET detail = 'changed' WHERE id = 1")
    broken = client.get("/audit/verify")
    assert broken.status_code == 200
    assert broken.json()["ok"] is False
    assert broken.json()["broken_at"] == 1


def test_the_cli_verify_command_exits_non_zero_when_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit verify command prints the verdict and fails on a broken chain."""
    db_path = tmp_path / "cli.db"
    monkeypatch.setenv("LOOM_DB_PATH", str(db_path))
    store = SessionStore(str(db_path))
    try:
        store.add_audit("pilot", "one", "s1", "detail")
    finally:
        store.close()

    runner = CliRunner()
    clean = runner.invoke(cli_app, ["audit", "verify"])
    assert clean.exit_code == 0, clean.output
    assert "ok" in clean.output.lower()

    _raw(db_path, "UPDATE audit SET actor = 'someone else' WHERE id = 1")
    broken = runner.invoke(cli_app, ["audit", "verify"])
    assert broken.exit_code == 1
    assert "1" in broken.output


def test_a_stripped_journal_cannot_be_laundered_by_a_schema_version_rollback(
    tmp_path: Path,
) -> None:
    """BUG-1: strip every hash and set schema_version=6 - reopening must not seal.

    A database-only attacker can edit schema_version, so an upgrade that sealed
    "rows without hashes" would re-bless a forged history. Opening must report
    the unsealed rows; only the explicit operator command may accept them.
    """
    db_path = tmp_path / "downgrade.db"
    store = SessionStore(str(db_path))
    try:
        _fill(store)
    finally:
        store.close()
    _raw(db_path, "UPDATE audit SET detail = 'totally innocent' WHERE id = 2")
    _raw(db_path, "UPDATE audit SET prev_hash = NULL, row_hash = NULL")
    _raw(db_path, "UPDATE schema_version SET version = 6")

    reopened = SessionStore(str(db_path))
    try:
        # Nothing was re-sealed ...
        assert _scalar(db_path, "SELECT COUNT(*) FROM audit WHERE row_hash IS NULL") == 3
        # ... and the forged row is reported, not blessed (the stripped prev_hash
        # breaks the link at row 1; a journal that keeps the links but loses the
        # hashes is reported as "not sealed" instead).
        status = reopened.verify_audit_chain()
        assert status.ok is False
        assert status.broken_at == 1
        assert "does not link" in status.reason or "not sealed" in status.reason
    finally:
        reopened.close()


def test_a_database_copy_without_its_key_cannot_be_laundered(tmp_path: Path) -> None:
    """A leaked copy plus stripped hashes must not mint a key and verify clean.

    This is the evidence-tampering case the chain exists for: without the
    key-minting guard the copy would seal its forged rows under a fresh key and
    report a pristine journal.
    """
    original = tmp_path / "original.db"
    store = SessionStore(str(original))
    try:
        _fill(store)
    finally:
        store.close()
    copied = tmp_path / "copy.db"
    shutil.copyfile(original, copied)  # the key file deliberately stays behind
    _raw(copied, "UPDATE audit SET detail = 'totally innocent' WHERE id = 2")
    _raw(copied, "UPDATE audit SET prev_hash = NULL, row_hash = NULL")
    _raw(copied, "UPDATE schema_version SET version = 6")

    reopened = SessionStore(str(copied))
    try:
        assert not _key_file(copied).exists()  # no key was minted for the copy
        assert _scalar(copied, "SELECT COUNT(*) FROM audit WHERE row_hash IS NULL") == 3
        status = reopened.verify_audit_chain()
        assert status.ok is False
        assert status.key_present is False
    finally:
        reopened.close()


def test_a_key_file_published_before_its_hex_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-2: the loser of the creation race can see the winner's empty file.

    O_EXCL publishes the file before the hex lands, and api + worker are two
    processes writing one journal: the loser must retry instead of reporting a
    live key as corrupt.
    """
    key_file = tmp_path / "race.audit-key"
    expected = bytes.fromhex("cd" * 32)
    reads = {"count": 0}

    def empty_then_written(path: Path) -> bytes | None:
        reads["count"] += 1
        if reads["count"] == 1:
            raise AuditKeyError(f"the audit key {path} is corrupt: expected 64 hex characters")
        return expected

    def lose_the_race(*args: object, **kwargs: object) -> int:
        raise FileExistsError

    monkeypatch.setattr("loom.store.audit.os.open", lose_the_race)
    monkeypatch.setattr("loom.store.audit.read_key", empty_then_written)

    assert load_or_create_key(key_file) == expected
    assert reads["count"] == 2


def test_a_short_key_write_is_completed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """os.write may accept fewer bytes; a truncated key file would read as corrupt."""
    key_file = tmp_path / "short-write.audit-key"
    real_write = os.write

    def write_one_byte_at_a_time(descriptor: int, data: bytes) -> int:
        return real_write(descriptor, data[:1])

    monkeypatch.setattr("loom.store.audit.os.write", write_one_byte_at_a_time)

    key = load_or_create_key(key_file)

    assert bytes.fromhex(key_file.read_text(encoding="ascii")) == key


def test_an_unsealed_journal_turns_an_audited_action_into_503(tmp_path: Path) -> None:
    """A write that cannot be attested is unavailable with a hint, not a bare 500."""
    config = LoomConfig(db_path=str(tmp_path / "api.db"))
    app = create_app(config)
    store = app.state.store
    try:
        store.add_audit("pilot", "one", "s1", "detail")
        # A stripped journal: the newest row no longer carries a hash.
        store._conn.execute("UPDATE audit SET prev_hash = NULL, row_hash = NULL")
        store._conn.commit()

        def audited_action() -> dict[str, str]:
            store.add_audit("pilot", "two", "s1", "detail")
            return {"ok": "recorded"}

        app.add_api_route("/_test/audited", audited_action, methods=["POST"])
        with TestClient(app) as client:
            response = client.post("/_test/audited")
        assert response.status_code == 503
        detail = response.json()["detail"]
        assert "unsealed" in detail
        assert "audit seal" in detail
    finally:
        store.close()


def test_a_wiped_file_journal_is_not_reported_as_clean(tmp_path: Path) -> None:
    """Rows removed while the key stays must not verify: that is the whole point.

    The key is created by the first audited write, so a file-backed store whose
    key exists but whose journal has no rows had rows deleted (or the first
    write failed after the key landed). Reporting ok=True there laundered a
    wiped journal (review of the fixes, 2026-11-12).
    """
    db_path = tmp_path / "loom.db"
    store = SessionStore(str(db_path))
    try:
        store.add_audit("pilot", "test.action", None, "detail")
        assert store.verify_audit_chain().ok is True
    finally:
        store.close()

    _raw(db_path, "DELETE FROM audit")

    reopened = SessionStore(str(db_path))
    try:
        status = reopened.verify_audit_chain()
        assert status.ok is False
        assert status.empty is True
        assert status.key_present is True
        assert "key exists" in status.reason
    finally:
        reopened.close()
