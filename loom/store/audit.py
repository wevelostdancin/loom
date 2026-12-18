"""Tamper-evident audit journal: the HMAC key, the row payload and the verdict.

The audit table is plain SQLite rows, so a writer who owns the database file can
rewrite history. Every row therefore carries the HMAC-SHA256 of its own fields
and the hash of the row before it, keyed by a per-install secret that lives next
to the database instead of in it. This module owns that format; SessionStore
writes and verifies it.

What the chain proves: a row rewritten, reordered, inserted or deleted while the
key file stays out of reach breaks the chain at the first affected row. What it
does not prove: an attacker who also rewrites or deletes the key file can
recompute or strip the chain (protect the key file like the database), and
deleting the newest rows leaves a shorter chain that still verifies. Detecting
either needs an external anchor (a published head hash or a copy of the journal
elsewhere). It is tamper-evident, not tamper-proof.

The verifier never mints trust: opening a database does not seal anything, and a
journal whose hashes were stripped is indistinguishable from one written before
the chain existed. Only an explicit operator command (``loom audit seal``) may
accept pre-chain rows as the record.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "GENESIS_HASH",
    "AuditChainError",
    "AuditChainStatus",
    "AuditJournalError",
    "AuditJournalUnsealed",
    "AuditKeyError",
    "chain_row",
    "default_key_path",
    "ephemeral_key",
    "load_or_create_key",
    "read_key",
    "row_matches",
    "seal_unhashed_rows",
]

#: The previous-hash of the first row of a journal: 32 zero bytes as hex.
GENESIS_HASH = "0" * 64

#: Domain tag of the row payload: a chain in another format can never be read
#: as this one.
_PAYLOAD_TAG = b"loom-audit-v1"

#: Length of the HMAC key in bytes (SHA-256 block-independent size).
KEY_BYTES = 32

#: How often (and how long) to re-read a key file another process just created.
#: O_EXCL publishes the file before its hex lands, so a loser of the creation
#: race can legitimately observe an empty file for a moment.
_KEY_RACE_ATTEMPTS = 5
_KEY_RACE_SLEEP_S = 0.01


class AuditJournalError(RuntimeError):
    """The journal cannot attest integrity, so an audited write must not happen.

    The server maps this to 503: an action that cannot be recorded is
    unavailable, not a bug in the request.
    """


class AuditKeyError(AuditJournalError):
    """The audit key is missing, unreadable or corrupt, so the chain is closed."""


class AuditChainError(AuditJournalError):
    """Existing audit rows do not verify, so a repair pass must not write."""


class AuditJournalUnsealed(AuditJournalError):
    """The newest audit row carries no hash, so a new row cannot join the chain.

    Raised instead of chaining onto it: that row was written by something that
    bypassed the store (an older release, a stripped journal, or a direct
    writer), and covering it would hide the hole. ``loom audit seal`` is the
    explicit way to accept pre-chain rows.
    """


@dataclass(frozen=True)
class AuditChainStatus:
    """The verdict of one verification pass over the audit journal.

    Attributes:
        ok: True only when the key was available and every row verified.
        checked: Rows that verified before the walk stopped.
        broken_at: id of the first row that did not verify, else None.
        reason: Human-readable explanation of the verdict.
        key_present: Whether the install key could be read. False on a store
            that has not written an audit row yet (the key is created lazily).
    """

    ok: bool
    checked: int
    broken_at: int | None
    reason: str
    key_present: bool
    #: True when the journal has no rows at all: a fresh install has nothing
    #: to verify and no key yet (the first audited write creates it), which is
    #: a different state from "this journal cannot be verified".
    empty: bool = False


def default_key_path(db_path: str | Path) -> Path:
    """The key file of a database: its path plus the .audit-key suffix.

    Deriving the path from the database keeps a test, a dev server and a
    deployment isolated, and lets an operator move or back up the pair together.
    """
    return Path(f"{db_path}.audit-key")


def ephemeral_key() -> bytes:
    """A per-process key for an in-memory store; nothing is persisted.

    An in-memory database has no file to sit next to, so its chain only needs
    to survive for the life of the process that owns it.
    """
    return secrets.token_bytes(KEY_BYTES)


def read_key(path: Path) -> bytes | None:
    """Read the key file; None when it does not exist.

    Raises:
        AuditKeyError: The file exists but cannot be read or does not hold 32
            bytes of hex. A truncated key must fail closed, not verify nothing.

    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AuditKeyError(f"cannot read the audit key {path}: {exc}") from exc
    try:
        key = bytes.fromhex(raw.decode("ascii").strip())
    except (UnicodeDecodeError, ValueError) as exc:
        raise AuditKeyError(f"the audit key {path} is corrupt: expected 64 hex characters") from exc
    if len(key) != KEY_BYTES:
        raise AuditKeyError(
            f"the audit key {path} is corrupt: expected {KEY_BYTES} bytes, got {len(key)}"
        )
    return key


def load_or_create_key(path: Path) -> bytes:
    """The install key, created with mode 0600 on first use.

    The key never enters the database and is never logged. Creation is
    exclusive, so two processes racing on the first audit write agree on one
    key instead of overwriting each other's. Every failure raises: a caller must
    not write a row that no chain could cover.
    """
    key = secrets.token_bytes(KEY_BYTES)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # Another process won the race: its key is the install key.
        return _read_created_key(path)
    except OSError as exc:
        raise AuditKeyError(f"cannot create the audit key {path}: {exc}") from exc
    try:
        # The mode argument of os.open is filtered by the umask; fchmod pins the
        # exact permissions the key is allowed to have.
        os.fchmod(descriptor, 0o600)
        # os.write may accept fewer bytes than asked; a short key file would be
        # reported as corrupt on the next open, so write the whole payload.
        payload = key.hex().encode("ascii")
        written = 0
        while written < len(payload):
            written += os.write(descriptor, payload[written:])
    except OSError as exc:
        raise AuditKeyError(f"cannot write the audit key {path}: {exc}") from exc
    finally:
        os.close(descriptor)
    return key


def _read_created_key(path: Path) -> bytes:
    """Read the key another process just created, retrying while it is empty.

    O_EXCL publishes the file before the hex lands, so the loser of the creation
    race can legitimately see an empty file for a moment: api and worker are two
    processes writing one journal. A key that stays unreadable is reported with
    read_key's own diagnostic (it names the corruption) rather than as a
    mysterious timeout.
    """
    problem: AuditKeyError | None = None
    for _attempt in range(_KEY_RACE_ATTEMPTS):
        try:
            raced = read_key(path)
        except AuditKeyError as exc:
            problem = exc
        else:
            if raced is not None:
                return raced
            problem = AuditKeyError(f"the audit key {path} disappeared while it was being created")
        time.sleep(_KEY_RACE_SLEEP_S)
    raise problem or AuditKeyError(f"the audit key {path} is not readable")


def _canonical_payload(
    prev_hash: str,
    actor: str | None,
    action: str | None,
    session_id: str | None,
    detail: str | None,
    created_at: str | None,
) -> bytes:
    """The exact bytes one row's HMAC covers, with unambiguous field boundaries.

    Every field is length-prefixed, so no field content can imitate a boundary
    (the reason a plain separator is not enough: detail is free text). NULL and
    the empty string hash the same, which is intentional: the chain covers what
    the row means, not the storage encoding.
    """
    fields = (
        prev_hash,
        actor or "",
        action or "",
        session_id or "",
        detail or "",
        created_at or "",
    )
    encoded = [f"{len(_PAYLOAD_TAG)}:".encode("ascii") + _PAYLOAD_TAG]
    for field in fields:
        raw = field.encode("utf-8")
        encoded.append(f"{len(raw)}:".encode("ascii") + raw)
    return b"".join(encoded)


def chain_row(
    key: bytes,
    prev_hash: str,
    actor: str | None,
    action: str | None,
    session_id: str | None,
    detail: str | None,
    created_at: str | None,
) -> str:
    """The hash of one audit row, chained to the row before it."""
    payload = _canonical_payload(prev_hash, actor, action, session_id, detail, created_at)
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def row_matches(
    key: bytes,
    prev_hash: str,
    actor: str | None,
    action: str | None,
    session_id: str | None,
    detail: str | None,
    created_at: str | None,
    stored_hash: str,
) -> bool:
    """Whether a stored row hash still matches the row's content (constant time)."""
    expected = chain_row(key, prev_hash, actor, action, session_id, detail, created_at)
    return hmac.compare_digest(expected, stored_hash)


def seal_unhashed_rows(conn: sqlite3.Connection, key: bytes) -> int:
    """Chain the unhashed tail of a journal, after proving the sealed prefix.

    Rows are walked in id order. Every row that already carries a hash must
    match its HMAC and link to the row before it, and a sealed row must never
    follow an unsealed one: that is a hole in the middle, not a tail. Any
    mismatch raises AuditChainError before a single row is written, so a repair
    pass can never bless a tampered journal. A valid sealed prefix followed by
    an unsealed tail (a crash mid-seal) is completed, which keeps the upgrade
    resumable.

    The caller must hold the write lock, and the connection must use sqlite3.Row.
    """
    rows = conn.execute(
        "SELECT id, actor, action, session_id, detail, created_at, prev_hash, row_hash"
        " FROM audit ORDER BY id"
    ).fetchall()
    #: (id, prev_hash, row_hash) of the unsealed tail, written only once the
    #: sealed prefix has verified.
    pending: list[tuple[int, str, str]] = []
    previous = GENESIS_HASH
    for row in rows:
        row_id = int(row["id"])
        stored = row["row_hash"]
        if stored is None:
            row_hash = chain_row(
                key,
                previous,
                row["actor"],
                row["action"],
                row["session_id"],
                row["detail"],
                row["created_at"],
            )
            pending.append((row_id, previous, row_hash))
            previous = row_hash
            continue
        if pending:
            raise AuditChainError(
                f"audit row {row_id} is sealed after an unsealed row: the journal has a hole"
            )
        if row["prev_hash"] != previous:
            raise AuditChainError(f"audit row {row_id} does not link to the previous row")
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
            raise AuditChainError(f"audit row {row_id} does not match its HMAC")
        previous = str(stored)
    # The sealed prefix verified: only now write the tail.
    for row_id, prev_hash, row_hash in pending:
        conn.execute(
            "UPDATE audit SET prev_hash = ?, row_hash = ? WHERE id = ?",
            (prev_hash, row_hash, row_id),
        )
    return len(pending)
