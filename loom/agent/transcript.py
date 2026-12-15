# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""The durable provider-visible transcript of one agent session (spec section 4).

The transcript is the ONLY history a provider sees. The loop observations are a
runtime detail: a restart rebuilds the conversation from these rows instead of
replaying them, so the model never receives a 20k dump twice.

Every provider-visible message is written before the next provider call, and the
assistant turn is written together with the synthetic answers of the calls it
declares but will not execute (one transaction). A crash between the assistant
write and the tool result therefore leaves a transcript with exactly one
unanswered call, which reconcile() answers from the RunLedger -- the ledger
record precedes the side effect, so a recorded call is reported, never executed
again -- or refuses to continue when a write outcome is unknown.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loom.agent.tools.base import ToolEffect
from loom.execution.ledger import RunRecord
from loom.store import SequenceTable, SessionStore

__all__ = [
    "ASSISTANT",
    "CORPUS_SUMMARY_PREFIX",
    "INVALID_TRANSCRIPT",
    "ROLES",
    "SYSTEM",
    "TOOL",
    "USER",
    "MessageSink",
    "PendingCall",
    "TranscriptEntry",
    "TranscriptInvalid",
    "TranscriptStore",
    "pending_calls",
    "reconcile",
    "rewind_keep_seq",
    "validate",
]

#: Roles the provider history is built from.
SYSTEM = "system"
USER = "user"
ASSISTANT = "assistant"
TOOL = "tool"
ROLES = frozenset({SYSTEM, USER, ASSISTANT, TOOL})

#: Error code of a session that cannot continue without duplicating a side effect.
INVALID_TRANSCRIPT = "transcript_invalid"

#: Prefix of the synthetic user row carrying the closing attachment summary of
#: a session (spec §8.4). It is a note, not a turn: like a compaction marker it
#: is never a rewind boundary, so a rewind cuts at the operator's message.
CORPUS_SUMMARY_PREFIX = "[[corpus-summary]] "

#: Persist a group of entries atomically: one SQLite transaction per call.
#: A single message is a group of one, so the sink has exactly one shape.
MessageSink = Callable[[Sequence["TranscriptEntry"]], None]


class TranscriptInvalid(RuntimeError):
    """The transcript cannot become a history a provider accepts.

    The code is the session-level error code: a transcript that would have to
    guess whether a write happened must fail closed instead.
    """

    code = INVALID_TRANSCRIPT

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = INVALID_TRANSCRIPT


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _call_id(call: Mapping[str, Any]) -> str:
    """The id a tool answer is correlated with.

    A call without one can never be answered, and a provider rejects a history
    with an id it does not know, so the transcript refuses to store it.
    """
    value = call.get("id")
    if not isinstance(value, str) or not value:
        raise TranscriptInvalid("a tool call without an id cannot be correlated with its answer")
    return value


@dataclass(frozen=True)
class TranscriptEntry:
    """One provider-visible message, exactly as the provider will read it."""

    role: str
    content: str = ""
    tool_call_id: str | None = None
    tool_calls: tuple[Mapping[str, Any], ...] = ()
    seq: int = 0

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise ValueError(
                f"unknown transcript role {self.role!r}: expected one of {sorted(ROLES)}"
            )
        if self.role == TOOL and not self.tool_call_id:
            raise ValueError("a tool message needs the tool_call_id it answers")


@dataclass(frozen=True)
class PendingCall:
    """A tool call the transcript declares without an answer."""

    call_id: str
    name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)


class TranscriptStore:
    """Read and append the transcript of one session (agent_messages).

    seq is the session monotonic message order, allocated through
    SessionStore.next_session_seq inside the same write transaction, so two
    writers can never observe the same value and a failed group leaves no
    half-written turn behind.
    """

    def __init__(self, store: SessionStore) -> None:
        self._store = store

    def append(self, session_id: str, entry: TranscriptEntry) -> int:
        """Append one entry and return its seq."""
        self._check(entry)
        with self._store.write_transaction() as conn:
            seq = self._store.next_session_seq(session_id, SequenceTable.AGENT_MESSAGES)
            self._insert(conn, session_id, seq, entry)
        self._stamp(entry, seq)
        return seq

    def append_many(self, session_id: str, entries: Sequence[TranscriptEntry]) -> list[int]:
        """Append a group of entries in ONE transaction; return their seqs.

        The assistant turn and the synthetic answers of the calls it declares but
        will not execute are one group: a crash can never persist half a turn,
        which would be a provider-invalid history. The seqs are returned so the
        drive records the transcript cursor without a second read.
        """
        group = list(entries)
        for entry in group:
            self._check(entry)
        if not group:
            return []
        seqs: list[int] = []
        with self._store.write_transaction() as conn:
            for entry in group:
                seq = self._store.next_session_seq(session_id, SequenceTable.AGENT_MESSAGES)
                self._insert(conn, session_id, seq, entry)
                seqs.append(seq)
        for entry, seq in zip(group, seqs, strict=True):
            self._stamp(entry, seq)
        return seqs

    def truncate(self, session_id: str, keep_through_seq: int) -> int:
        """Drop every entry after ``keep_through_seq``; return how many went.

        Rewind (spec §1.2) only cuts at a user-turn boundary the caller picked,
        so a kept tool call keeps its answers and the remaining history stays
        provider-valid. Side effects are not rolled back -- the durable
        transcript is the conversation, the run ledger is the execution truth.
        """
        with self._store.write_transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM agent_messages WHERE session_id = ? AND seq > ?",
                (session_id, keep_through_seq),
            )
        return int(cursor.rowcount or 0)

    def load(self, session_id: str) -> list[TranscriptEntry]:
        """Every stored entry of the session, oldest first (empty when none)."""
        with self._store.locked() as conn:
            rows = conn.execute(
                "SELECT seq, role, content, tool_call_id, tool_calls_json"
                " FROM agent_messages WHERE session_id = ? ORDER BY seq",
                (session_id,),
            ).fetchall()
        return [
            TranscriptEntry(
                role=str(row["role"]),
                content=str(row["content"] or ""),
                tool_call_id=row["tool_call_id"],
                tool_calls=tuple(json.loads(row["tool_calls_json"] or "[]")),
                seq=int(row["seq"]),
            )
            for row in rows
        ]

    @staticmethod
    def _check(entry: TranscriptEntry) -> None:
        if not isinstance(entry, TranscriptEntry):
            raise TypeError(f"expected a TranscriptEntry, got {type(entry).__name__}")
        if entry.role == ASSISTANT:
            for call in entry.tool_calls:
                _call_id(call)

    @staticmethod
    def _stamp(entry: TranscriptEntry, seq: int) -> None:
        """Backfill the allocated seq into the recorded object.

        The sink shares these objects with the live view, and compaction
        refuses a covered range it cannot name (seq <= 0): the durable order
        must be visible on the object, not only in the table.
        """
        if not entry.seq:
            object.__setattr__(entry, "seq", seq)

    @staticmethod
    def _insert(conn: Any, session_id: str, seq: int, entry: TranscriptEntry) -> None:
        tool_calls = [dict(call) for call in entry.tool_calls]
        conn.execute(
            "INSERT INTO agent_messages"
            " (session_id, seq, role, content, tool_call_id, tool_calls_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                seq,
                entry.role,
                entry.content,
                entry.tool_call_id,
                json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None,
                _now(),
            ),
        )


def rewind_keep_seq(entries: Sequence[TranscriptEntry]) -> int:
    """The seq a rewind cuts after: the last REAL user turn (spec §1.2).

    Synthetic user rows are not turn boundaries: a compaction marker, a loop
    recovery prompt or the closing corpus summary is an appended row, and
    rewinding to one would drop the operator's actual message. Their prefixes
    live in compaction and loop (both build on this module), so they are
    imported lazily.
    """
    from loom.agent.compaction import COMPACTION_PREFIX
    from loom.agent.loop import PROMPT_PREFIX

    synthetic = (COMPACTION_PREFIX, PROMPT_PREFIX, CORPUS_SUMMARY_PREFIX)
    return max(
        (
            entry.seq
            for entry in entries
            if entry.role == USER and not entry.content.startswith(synthetic)
        ),
        default=0,
    )


def pending_calls(entries: Sequence[TranscriptEntry]) -> list[PendingCall]:
    """Tool calls of the last assistant turn that still have no answer.

    A call answered by a synthetic stub is not pending: the loop writes the
    answers of the calls it refuses to execute before it returns.
    """
    open_calls: dict[str, PendingCall] = {}
    for entry in entries:
        if entry.role == ASSISTANT:
            open_calls = {
                _call_id(call): PendingCall(
                    call_id=_call_id(call),
                    name=str(call.get("name") or ""),
                    arguments=dict(call.get("args") or {}),
                )
                for call in entry.tool_calls
            }
        elif entry.role == TOOL and entry.tool_call_id in open_calls:
            open_calls.pop(str(entry.tool_call_id))
    return list(open_calls.values())


def validate(entries: Sequence[TranscriptEntry], *, allow_pending: bool = False) -> None:
    """Refuse a history a provider would reject.

    Every tool call has exactly one answer before the next assistant turn; a tool
    message answers a declared call and nothing twice. allow_pending is only for
    the reconciliation input, which is the transcript a crash left behind.

    Raises:
        TranscriptInvalid: The history is not provider-valid.
    """
    open_calls: dict[str, str] = {}
    answered: set[str] = set()
    for index, entry in enumerate(entries):
        if entry.role == ASSISTANT:
            if open_calls:
                raise TranscriptInvalid(
                    f"assistant turn {index} starts while {sorted(open_calls)} are unanswered"
                )
            open_calls = {}
            for call in entry.tool_calls:
                call_id = _call_id(call)
                if call_id in open_calls:
                    raise TranscriptInvalid(f"assistant turn {index} declares {call_id!r} twice")
                open_calls[call_id] = str(call.get("name") or "")
            continue
        if entry.role != TOOL:
            continue
        call_id = str(entry.tool_call_id or "")
        if not call_id:
            raise TranscriptInvalid(f"tool answer {index} has no tool_call_id")
        if call_id in answered:
            raise TranscriptInvalid(f"tool call {call_id!r} is answered more than once")
        if call_id not in open_calls:
            raise TranscriptInvalid(f"tool answer {index} answers no declared call {call_id!r}")
        answered.add(call_id)
        open_calls.pop(call_id)
    if open_calls and not allow_pending:
        raise TranscriptInvalid(f"the transcript ends with unanswered calls {sorted(open_calls)}")


def reconcile(
    entries: Sequence[TranscriptEntry],
    *,
    effects: Mapping[str, ToolEffect],
    records_for: Callable[[str], Sequence[RunRecord]],
) -> list[TranscriptEntry]:
    """Synthesize the answers a crashed drive never wrote.

    The write-ahead RunRecord precedes the side effect, so a compute call with a
    record is reported from the ledger and never executed again; a compute call
    without one launched nothing. A read-only call is safe to retry. A write
    whose outcome is unknown must not continue at all: guessing would either
    duplicate the side effect or lose it.

    Args:
        entries: The stored transcript, oldest first.
        effects: Tool effect by name (the session registry).
        records_for: The RunRecords of one tool_call_id of this session.

    Returns:
        The tool answers to append, in transcript order.

    Raises:
        TranscriptInvalid: The stored history is corrupt, or a write outcome is
            unknown.
    """
    validate(entries, allow_pending=True)
    answers: list[TranscriptEntry] = []
    for call in pending_calls(entries):
        answers.append(
            TranscriptEntry(
                role=TOOL,
                content=_answer_for(call, effects=effects, records_for=records_for),
                tool_call_id=call.call_id,
            )
        )
    return answers


def _answer_for(
    call: PendingCall,
    *,
    effects: Mapping[str, ToolEffect],
    records_for: Callable[[str], Sequence[RunRecord]],
) -> str:
    records = tuple(records_for(call.call_id))
    if records:
        return f"{call.name}: {_records_summary(records)}"
    effect = effects.get(call.name)
    if effect is None or effect is ToolEffect.READ:
        # Nothing ran, and a read has no side effect to duplicate: the model may
        # simply call it again.
        return (
            f"{call.name}: not executed: the session restarted before the tool ran;"
            " retrying is safe"
        )
    if effect is ToolEffect.COMPUTE:
        return (
            f"{call.name}: not executed: no run record exists for this call, and the"
            " write-ahead record precedes the side effect, so nothing was launched"
        )
    raise TranscriptInvalid(
        f"{call.name} ({effect.value}) was interrupted with an unknown outcome:"
        " continuing could duplicate the side effect"
    )


def _records_summary(records: Sequence[RunRecord]) -> str:
    """State, exit code, outputs and error of the runs one call produced."""
    parts: list[str] = []
    for record in records:
        # The run id is what the model needs to call read_run next: the answer
        # must name the durable run, not only its step.
        text = (
            f"run {record.run_id} step {record.step_id}"
            f" attempt {record.attempt}: {record.state.value}"
        )
        if record.exit_code is not None:
            text += f", exit code {record.exit_code}"
        outputs = [
            str(Path(record.work_dir) / name) for name in sorted((record.outputs or {}).keys())
        ]
        if outputs:
            text += ", outputs: " + ", ".join(outputs)
        detail = record.result if isinstance(record.result, Mapping) else {}
        error = record.error or detail.get("error")
        if error:
            text += f", error: {error}"
        parts.append(text)
    return "reconciled from the run ledger after a restart (not re-executed): " + "; ".join(parts)
