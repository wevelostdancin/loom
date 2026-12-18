"""Durable transcript: the only provider history, and a valid manual resume.

Task 7 (spec section 4). Every provider-visible message is persisted before the
next provider call, so a restart rebuilds a history the provider accepts; an
unanswered call is reconciled from the RunLedger instead of being executed a
second time, and an unanswered write with an unknown outcome fails closed.
"""

from __future__ import annotations

import dataclasses
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

from loom.agent.budget import Budget
from loom.agent.loop import AgentStop, LoopState, ModelDecision, run_loop
from loom.agent.model import ChatModelDecider
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.transcript import (
    TranscriptEntry,
    TranscriptInvalid,
    TranscriptStore,
    reconcile,
    validate,
)
from loom.execution.ledger import RunRecord
from loom.execution.models import RunState, VerificationState
from loom.store import SessionStore

SESSION = "s1"


# --- fixtures and helpers ---------------------------------------------------


def make_store(tmp_path: Path) -> SessionStore:
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session(SESSION, source="test", task_text="посчитай QC", runtime="agent")
    return store


class Transcript:
    """The live view one drive shares between the decider and the loop.

    The production sink is the same shape: persist the group atomically and
    make it visible to the decider (the same list object is passed as its
    transcript).
    """

    def __init__(self, store: SessionStore, session_id: str = SESSION) -> None:
        self.store = TranscriptStore(store)
        self.session_id = session_id
        self.entries: list[TranscriptEntry] = self.store.load(session_id)
        self.written: list[list[TranscriptEntry]] = []

    def __call__(self, group: Sequence[TranscriptEntry]) -> None:
        entries = list(group)
        self.store.append_many(self.session_id, entries)
        self.written.append(entries)
        self.entries.extend(entries)

    def load(self) -> list[TranscriptEntry]:
        return self.store.load(self.session_id)


class FakeModel:
    """A chat model answering a scripted list, recording every history it saw."""

    def __init__(self, responses: list[AIMessage], *, on_invoke: Any = None) -> None:
        if not responses:
            raise ValueError("FakeModel needs at least one response")
        self.responses = list(responses)
        self.seen: list[list[Any]] = []
        self._on_invoke = on_invoke

    def bind_tools(self, tools: list[dict[str, Any]]) -> FakeModel:
        return self

    def invoke(self, messages: list[Any]) -> AIMessage:
        self.seen.append(list(messages))
        if self._on_invoke is not None:
            self._on_invoke(messages)
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


def assistant(content: str, calls: Sequence[tuple[str, str]] = ()) -> AIMessage:
    return AIMessage(
        content=content,
        tool_calls=[{"name": name, "args": {}, "id": call_id} for call_id, name in calls],
    )


class StreamModel:
    """The stream surface of a chat model: it answers in pieces, never at once."""

    def __init__(self, chunks: list[str]) -> None:
        self.chunks = chunks

    def stream(self, messages: list[Any]):
        for chunk in self.chunks:
            yield AIMessageChunk(content=chunk)


def assert_provider_valid(messages: Sequence[Any]) -> None:
    """The invariant every provider enforces: one answer per tool call."""
    open_ids: set[str] = set()
    for message in messages:
        calls = getattr(message, "tool_calls", None) or []
        if calls:
            assert not open_ids, f"a new assistant turn while {sorted(open_ids)} are unanswered"
            open_ids = {str(call["id"]) for call in calls}
            continue
        if isinstance(message, ToolMessage):
            assert message.tool_call_id in open_ids, (
                f"tool answer for {message.tool_call_id} has no open call"
            )
            open_ids.discard(str(message.tool_call_id))
    assert not open_ids, f"the provider history ends with unanswered calls {sorted(open_ids)}"


def echo_tool(
    name: str = "look", effect: ToolEffect = ToolEffect.READ, **overrides: Any
) -> ToolSpec:
    def run(arguments: dict[str, Any]) -> ToolResult:
        return overrides.pop("result", ToolResult(ok=True, output="ran", summary="looked"))

    return ToolSpec(
        name=name,
        description="look",
        effect=effect,
        args_model=ToolArgs,
        run=run,
    )


def registry_with(*specs: ToolSpec) -> ToolRegistry:
    registry = ToolRegistry()
    for spec in specs:
        registry.register(spec)
    return registry


def make_record(**overrides: Any) -> RunRecord:
    fields: dict[str, Any] = {
        "run_id": "run-1",
        "session_id": SESSION,
        "plan_id": "plan-1",
        "revision": 1,
        "step_id": "step-a",
        "attempt": 1,
        "idempotency_key": "key-1",
        "state": RunState.SUCCEEDED,
        "verification_state": VerificationState.VERIFIED,
        "work_dir": "/runs/step-a/attempt-1",
        "created_at": "2026-11-06T00:00:00+00:00",
        "updated_at": "2026-11-06T00:00:01+00:00",
    }
    fields.update(overrides)
    return RunRecord(**fields)


def pending_run_plan() -> list[TranscriptEntry]:
    """A transcript that died between the assistant write and the tool result."""
    return [
        TranscriptEntry(role="system", content="system"),
        TranscriptEntry(role="user", content="посчитай QC"),
        TranscriptEntry(
            role="assistant",
            content="запускаю QC",
            tool_calls=({"id": "call_1", "name": "run_plan", "args": {}},),
        ),
    ]


# --- the table and its store ------------------------------------------------


def test_the_transcript_round_trips_in_seq_order(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    transcript = TranscriptStore(store)

    first = transcript.append(SESSION, TranscriptEntry(role="user", content="привет"))
    second = transcript.append(
        SESSION,
        TranscriptEntry(
            role="assistant",
            content="",
            tool_calls=({"id": "call_1", "name": "look", "args": {"path": "."}},),
        ),
    )
    third = transcript.append(
        SESSION, TranscriptEntry(role="tool", content="look: ok", tool_call_id="call_1")
    )

    assert (first, second, third) == (1, 2, 3)
    loaded = transcript.load(SESSION)
    assert [entry.role for entry in loaded] == ["user", "assistant", "tool"]
    assert loaded[1].tool_calls == ({"id": "call_1", "name": "look", "args": {"path": "."}},)
    assert loaded[2].tool_call_id == "call_1"
    assert [entry.seq for entry in loaded] == [1, 2, 3]


def test_a_streamed_answer_reloads_as_one_settled_turn(tmp_path: Path) -> None:
    """R2-A1: the chunks are a live view; the durable transcript holds the joined turn."""
    store = make_store(tmp_path)
    transcript = Transcript(store)
    deltas: list[str] = []
    decider = ChatModelDecider(
        StreamModel(["раз", " два"]),
        task="t",
        transcript=transcript.entries,
        on_message=transcript,
        on_delta=deltas.append,
    )

    decision = decider.decide([])

    assert deltas == ["раз", " два"]
    assert decision.final == "раз два"
    assert [(entry.role, entry.content) for entry in transcript.load()] == [
        ("user", "t"),
        ("assistant", "раз два"),
    ]


def test_append_many_writes_one_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The assistant turn and its synthetic stubs are never half written."""
    store = make_store(tmp_path)
    transcript = TranscriptStore(store)
    real = store._conn

    class Failing:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn
            self.inserts = 0

        def __getattr__(self, name: str) -> Any:
            return getattr(self._conn, name)

        def execute(self, sql: str, *params: Any) -> Any:
            if sql.lstrip().upper().startswith("INSERT INTO AGENT_MESSAGES"):
                self.inserts += 1
                if self.inserts == 2:
                    raise sqlite3.OperationalError("disk I/O error")
            return self._conn.execute(sql, *params)

    failing = Failing(real)
    monkeypatch.setattr(store, "_conn", failing)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        transcript.append_many(
            SESSION,
            [
                TranscriptEntry(role="assistant", content="", tool_calls=()),
                TranscriptEntry(role="tool", content="stub", tool_call_id="call_b"),
            ],
        )

    monkeypatch.setattr(store, "_conn", real)
    assert transcript.load(SESSION) == []


def test_an_unknown_role_is_refused(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    transcript = TranscriptStore(store)

    with pytest.raises(ValueError, match="role"):
        transcript.append(SESSION, TranscriptEntry(role="narrator", content="x"))


def test_delete_session_removes_the_transcript(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    transcript = TranscriptStore(store)
    transcript.append(SESSION, TranscriptEntry(role="user", content="привет"))
    assert transcript.load(SESSION)

    assert store.delete_session(SESSION) is True

    assert transcript.load(SESSION) == []


# --- the drive writes what the provider will see ----------------------------


def test_the_assistant_turn_is_written_before_the_tool_runs(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    transcript = Transcript(store)
    at_tool_time: list[list[TranscriptEntry]] = []

    def look(arguments: dict[str, Any]) -> ToolResult:
        at_tool_time.append(transcript.load())
        return ToolResult(ok=True, output="ran", summary="looked")

    registry = registry_with(
        ToolSpec(
            name="look", description="look", effect=ToolEffect.READ, args_model=ToolArgs, run=look
        )
    )
    model = FakeModel(
        [
            assistant("два вызова", [("call_a", "look"), ("call_b", "look")]),
            assistant("готово"),
        ]
    )
    decider = ChatModelDecider(
        model,
        task="t",
        tools=registry.specs(),
        system="system",
        transcript=transcript.entries,
        on_message=transcript,
    )

    run = run_loop(
        decide=decider.decide,
        registry=registry,
        budget=Budget(max_steps=5),
        on_message=transcript,
    )

    assert run.stop is AgentStop.FINAL
    # At the moment the first real tool ran, the assistant turn declaring every
    # call was already durable (batched tool calls: no stubs, both calls run).
    assert [(entry.role, entry.tool_call_id) for entry in at_tool_time[0]] == [
        ("system", None),
        ("user", None),
        ("assistant", None),
    ]
    assert at_tool_time[0][2].tool_calls == (
        {"id": "call_a", "name": "look", "args": {}},
        {"id": "call_b", "name": "look", "args": {}},
    )


def test_the_assistant_turn_is_one_transaction(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    transcript = Transcript(store)
    registry = registry_with(echo_tool())
    model = FakeModel(
        [
            assistant("два вызова", [("call_a", "look"), ("call_b", "look")]),
            assistant("готово"),
        ]
    )
    decider = ChatModelDecider(
        model,
        task="t",
        tools=registry.specs(),
        system="system",
        transcript=transcript.entries,
        on_message=transcript,
    )

    run_loop(
        decide=decider.decide,
        registry=registry,
        budget=Budget(max_steps=5),
        on_message=transcript,
    )

    group = next(group for group in transcript.written if group[0].role == "assistant")
    assert [(entry.role, entry.tool_call_id) for entry in group] == [
        ("assistant", None),
    ]
    assert [entry.role for entry in transcript.load()] == [
        "system",
        "user",
        "assistant",
        "tool",
        "tool",
        "assistant",
    ]


def test_the_tool_result_is_written_with_the_same_call_id_before_the_next_call(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    transcript = Transcript(store)
    at_invoke: list[list[TranscriptEntry]] = []
    model = FakeModel(
        [assistant("look", [("call_a", "look")]), assistant("готово")],
        on_invoke=lambda messages: at_invoke.append(transcript.load()),
    )
    decider = ChatModelDecider(
        model,
        task="t",
        system="system",
        tools=registry_with(echo_tool()).specs(),
        transcript=transcript.entries,
        on_message=transcript,
    )

    run_loop(
        decide=decider.decide,
        registry=registry_with(echo_tool()),
        budget=Budget(max_steps=5),
        on_message=transcript,
    )

    first, second = at_invoke
    assert [entry.role for entry in first] == ["system", "user"]
    answers = [entry for entry in second if entry.role == "tool"]
    assert [entry.tool_call_id for entry in answers] == ["call_a"]
    assert "ran" in answers[0].content


def test_a_pause_never_leaves_an_unanswered_call(tmp_path: Path) -> None:
    """A manual pause after a write step must be resumable, not invalid."""
    store = make_store(tmp_path)
    transcript = Transcript(store)
    registry = registry_with(echo_tool(effect=ToolEffect.WRITE))
    model = FakeModel([assistant("пишу", [("call_a", "look")])])
    decider = ChatModelDecider(
        model,
        task="t",
        tools=registry.specs(),
        system="system",
        transcript=transcript.entries,
        on_message=transcript,
    )

    run = run_loop(
        decide=decider.decide,
        registry=registry,
        budget=Budget(max_steps=5),
        pause_before=lambda state: state.steps > 0,
        on_message=transcript,
    )

    assert run.stop is AgentStop.PAUSED
    validate(transcript.load())


def test_the_loop_answers_a_call_it_refuses_to_run(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    transcript = Transcript(store)
    registry = registry_with(echo_tool())

    class Repeats:
        """A decider that persists its turn and asks for the same action again."""

        calls = 0

        def decide(self, observations: list[str]) -> ModelDecision:
            self.calls += 1
            call_id = f"call_{self.calls}"
            transcript(
                [
                    TranscriptEntry(
                        role="assistant",
                        content="again",
                        tool_calls=({"id": call_id, "name": "look", "args": {}},),
                    )
                ]
            )
            return ModelDecision(thought="again", tool="look", arguments={}, tool_call_id=call_id)

    run = run_loop(
        decide=Repeats().decide,
        registry=registry,
        budget=Budget(max_steps=20),
        max_repeats=2,
        on_message=transcript,
    )

    assert run.stop is AgentStop.LOOP
    # The loop answered every call it decided not to execute: the transcript is
    # still a history a provider accepts.
    validate(transcript.load())
    entries = [entry for entry in transcript.load() if entry.role == "tool"]
    assert [entry.tool_call_id for entry in entries] == ["call_1", "call_2", "call_3"]
    assert "not executed" in entries[-1].content


def test_an_unknown_tool_is_answered_in_the_transcript(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    transcript = Transcript(store)

    class Hallucinates:
        calls = 0

        def decide(self, observations: list[str]) -> ModelDecision:
            self.calls += 1
            if self.calls == 1:
                transcript(
                    [
                        TranscriptEntry(
                            role="assistant",
                            content="?",
                            tool_calls=({"id": "call_a", "name": "ghost", "args": {}},),
                        )
                    ]
                )
                return ModelDecision(thought="?", tool="ghost", arguments={}, tool_call_id="call_a")
            transcript([TranscriptEntry(role="assistant", content="ok")])
            return ModelDecision(thought="done", final="ok")

    run = run_loop(
        decide=Hallucinates().decide,
        registry=registry_with(),
        budget=Budget(max_steps=5),
        on_message=transcript,
    )

    assert run.stop is AgentStop.FINAL
    validate(transcript.load())
    answers = [entry for entry in transcript.load() if entry.role == "tool"]
    assert [entry.tool_call_id for entry in answers] == ["call_a"]
    assert "unknown tool" in answers[0].content


def test_a_provider_visible_observation_is_a_summary_with_a_reference(tmp_path: Path) -> None:
    """The transcript never carries a 20k body: the reference does."""
    body = "x" * 20_000
    store = make_store(tmp_path)
    transcript = Transcript(store)
    registry = registry_with(
        ToolSpec(
            name="read_file",
            description="read",
            effect=ToolEffect.READ,
            args_model=ToolArgs,
            run=lambda arguments: ToolResult(
                ok=True,
                output=body,
                summary="прочитано 20000 символов",
                full_output="artifacts/read-1.txt",
            ),
        )
    )
    model = FakeModel([assistant("read", [("call_a", "read_file")]), assistant("готово")])
    decider = ChatModelDecider(
        model,
        task="t",
        tools=registry.specs(),
        system="system",
        transcript=transcript.entries,
        on_message=transcript,
    )

    run_loop(
        decide=decider.decide,
        registry=registry,
        budget=Budget(max_steps=5),
        on_message=transcript,
    )

    entry = next(item for item in transcript.load() if item.role == "tool")
    assert body not in entry.content
    assert "[full output: artifacts/read-1.txt]" in entry.content


# --- reconciliation ---------------------------------------------------------


def test_an_unanswered_compute_call_is_synthesized_from_the_ledger() -> None:
    records = [
        make_record(
            tool_call_id="call_1",
            exit_code=0,
            outputs={"qc/summary.txt": "abc"},
            result={"status": "succeeded"},
        )
    ]

    answers = reconcile(
        pending_run_plan(),
        effects={"run_plan": ToolEffect.COMPUTE},
        records_for=lambda call_id: [item for item in records if item.tool_call_id == call_id],
    )

    assert [entry.role for entry in answers] == ["tool"]
    assert answers[0].tool_call_id == "call_1"
    text = answers[0].content
    assert "succeeded" in text
    assert "exit code 0" in text
    assert "/runs/step-a/attempt-1/qc/summary.txt" in text
    assert "not re-executed" in text


def test_an_unanswered_compute_call_without_a_record_is_not_executed() -> None:
    answers = reconcile(
        pending_run_plan(),
        effects={"run_plan": ToolEffect.COMPUTE},
        records_for=lambda call_id: [],
    )

    assert answers[0].tool_call_id == "call_1"
    assert "not executed" in answers[0].content


def test_an_unanswered_read_only_call_is_safe_to_retry() -> None:
    entries = [
        TranscriptEntry(
            role="assistant",
            content="",
            tool_calls=({"id": "call_1", "name": "read_file", "args": {"path": "a.txt"}},),
        )
    ]

    answers = reconcile(
        entries, effects={"read_file": ToolEffect.READ}, records_for=lambda call_id: []
    )

    assert "not executed" in answers[0].content
    assert "retrying is safe" in answers[0].content


def test_an_unanswered_write_call_fails_closed() -> None:
    entries = [
        TranscriptEntry(
            role="assistant",
            content="",
            tool_calls=({"id": "call_1", "name": "write_file", "args": {"path": "a.txt"}},),
        )
    ]

    with pytest.raises(TranscriptInvalid) as excinfo:
        reconcile(entries, effects={"write_file": ToolEffect.WRITE}, records_for=lambda call_id: [])

    assert excinfo.value.code == "transcript_invalid"
    assert "write_file" in str(excinfo.value)


def test_validate_refuses_a_history_with_an_unanswered_call() -> None:
    with pytest.raises(TranscriptInvalid):
        validate(pending_run_plan())

    validate(pending_run_plan(), allow_pending=True)


def test_a_restart_between_the_assistant_write_and_the_tool_result_rebuilds_a_valid_history(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    transcript = Transcript(store)
    transcript(
        [
            TranscriptEntry(role="system", content="system"),
            TranscriptEntry(role="user", content="посчитай QC"),
            TranscriptEntry(
                role="assistant",
                content="запускаю QC",
                tool_calls=({"id": "call_1", "name": "run_plan", "args": {}},),
            ),
        ]
    )
    # The process died here: call_1 has no answer and no second assistant turn.
    with pytest.raises(TranscriptInvalid):
        validate(transcript.load())

    records = [make_record(tool_call_id="call_1", exit_code=0, outputs={"qc.txt": "abc"})]
    answers = reconcile(
        transcript.load(),
        effects={"run_plan": ToolEffect.COMPUTE},
        records_for=lambda call_id: [item for item in records if item.tool_call_id == call_id],
    )
    transcript(answers)

    validate(transcript.load())
    model = FakeModel([assistant("готово")], on_invoke=assert_provider_valid)
    decider = ChatModelDecider(model, task="t", transcript=transcript.load())

    assert decider.decide([]).final == "готово"


# --- loop state and the durable deadline ------------------------------------


def test_an_old_agent_state_with_observations_loads_with_unknown_keys_ignored() -> None:
    state = LoopState.from_payload(
        {
            "observations": ["a 20k dump that must not be replayed"],
            "steps": 3,
            "spent_usd": 0.25,
            "tool_calls": 2,
            "previous_hash": "abc",
            "repeats": 1,
            "idle": 0,
            "absolute_deadline_epoch": 1_700_000_000.0,
            "some_future_key": True,
        }
    )

    assert state.steps == 3
    assert state.spent_usd == 0.25
    assert state.tool_calls == 2
    assert state.absolute_deadline_epoch == 1_700_000_000.0
    assert not hasattr(state, "observations")
    assert LoopState.from_payload(None) == LoopState()


def test_loop_state_observations_are_not_persisted_or_replayed(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def decide(observations: list[str]) -> ModelDecision:
        seen.append(list(observations))
        return ModelDecision(thought="done", final="ok")

    state = LoopState(
        steps=2,
        spent_usd=0.5,
        tool_calls=1,
        absolute_deadline_epoch=time.time() + 60,
    )
    run = run_loop(
        decide=decide,
        registry=registry_with(),
        budget=Budget(max_steps=10),
        state=state,
    )

    # Nothing from the stored state reaches the model as an observation.
    assert seen == [[]]
    assert run.observations == ()
    assert run.steps == 3
    payload = dataclasses.asdict(run.state)  # type: ignore[arg-type]
    assert "observations" not in payload
    assert payload["absolute_deadline_epoch"] == state.absolute_deadline_epoch


def test_a_stored_deadline_is_checked_before_the_next_model_call(tmp_path: Path) -> None:
    from loom.agent.budget import BudgetExceeded

    budget = Budget(max_wall_minutes=120, absolute_deadline_epoch=time.time() - 1)

    with pytest.raises(BudgetExceeded, match="wall-clock"):
        budget.check()


def test_a_fresh_budget_without_a_stored_deadline_keeps_the_wall_clock_limit() -> None:
    budget = Budget(max_wall_minutes=120)

    budget.check()  # no deadline recorded yet: the in-process limit applies


# --- a manual resume over two parallel calls --------------------------------


def test_a_manual_resume_with_two_parallel_calls_passes_a_strict_provider(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    transcript = Transcript(store)
    registry = registry_with(echo_tool())
    first_model = FakeModel(
        [assistant("два вызова", [("call_a", "look"), ("call_b", "look")])],
        on_invoke=assert_provider_valid,
    )
    first_decider = ChatModelDecider(
        first_model,
        task="t",
        system="system",
        tools=registry.specs(),
        transcript=transcript.entries,
        on_message=transcript,
    )

    first = run_loop(
        decide=first_decider.decide,
        registry=registry,
        budget=Budget(max_steps=5),
        pause_before=lambda state: state.steps > 0,
        on_message=transcript,
    )
    assert first.stop is AgentStop.PAUSED

    # A new drive builds a fresh decider from the durable transcript only.
    resumed = Transcript(store)
    validate(resumed.entries)
    second_model = FakeModel([assistant("готово")], on_invoke=assert_provider_valid)
    second_decider = ChatModelDecider(
        second_model,
        task="t",
        system="system",
        tools=registry.specs(),
        transcript=resumed.entries,
        on_message=resumed,
    )

    second = run_loop(
        decide=second_decider.decide,
        registry=registry,
        budget=Budget(max_steps=5),
        on_message=resumed,
    )

    assert second.stop is AgentStop.FINAL
    assert second.final == "готово"
    # The resumed provider saw each real answer exactly once, in the order
    # the assistant declared the calls.
    answered = [m.tool_call_id for m in second_model.seen[0] if isinstance(m, ToolMessage)]
    assert answered == ["call_a", "call_b"]
    # The resumed drive never re-added the task or the system prompt.
    assert [entry.role for entry in resumed.load()][:2] == ["system", "user"]


# --- the seq the sink writes is the seq the live view sees -------------------


def test_append_backfills_the_seq_into_the_written_objects(tmp_path: Path) -> None:
    """The live view a sink shares carries the durable order too: compaction
    refuses a covered range it cannot name (seq <= 0)."""
    store = make_store(tmp_path)
    transcript = TranscriptStore(store)
    one = TranscriptEntry(role="user", content="привет")
    two = TranscriptEntry(role="assistant", content="")

    assert transcript.append(SESSION, one) == 1
    group = [
        TranscriptEntry(role="user", content="дальше"),
        TranscriptEntry(role="assistant", content="ок"),
    ]
    assert transcript.append_many(SESSION, group) == [2, 3]

    assert one.seq == 1
    assert two.seq == 0  # never written: no seq is claimed
    assert [entry.seq for entry in group] == [2, 3]


def test_a_mixed_history_still_gets_a_valid_compaction_marker(tmp_path: Path) -> None:
    """Rows loaded with their seq next to fresh sink writes."""
    from loom.agent.compaction import compact, parse_marker

    store = make_store(tmp_path)
    transcript = TranscriptStore(store)
    body = "x" * 4_000
    transcript.append_many(
        SESSION,
        [
            TranscriptEntry(role="system", content="ты агент"),
            TranscriptEntry(role="user", content="посчитай QC"),
        ],
    )
    history = transcript.load(SESSION)  # loaded rows carry their seq
    fresh = [TranscriptEntry(role="assistant", content=body) for _ in range(3)]
    transcript.append_many(SESSION, fresh)  # a sink writes without a seq
    history.extend(fresh)  # the mixed live view

    marker = compact(history, max_tokens=100, tail_tokens=10)

    assert marker is not None
    parsed = parse_marker(marker)
    assert parsed is not None
    assert parsed.from_seq > 0
    assert parsed.to_seq >= parsed.from_seq


def test_rewind_cuts_to_the_last_real_user_turn(tmp_path: Path) -> None:
    """A compaction marker or a recovery prompt is not a turn boundary."""
    from loom.agent.compaction import COMPACTION_PREFIX
    from loom.agent.loop import PROMPT_PREFIX
    from loom.agent.transcript import rewind_keep_seq

    store = make_store(tmp_path)
    transcript = TranscriptStore(store)
    marker = COMPACTION_PREFIX + '{"from_seq": 1, "to_seq": 2}\nсводка'
    nudge = PROMPT_PREFIX + "верни финальный ответ"
    transcript.append_many(
        SESSION,
        [
            TranscriptEntry(role="user", content="посчитай QC"),
            TranscriptEntry(role="assistant", content="запускаю"),
            TranscriptEntry(role="user", content=marker),
            TranscriptEntry(role="user", content="ещё данные по S2"),
            TranscriptEntry(role="assistant", content="второй ход"),
            TranscriptEntry(role="user", content=nudge),
        ],
    )

    keep = rewind_keep_seq(transcript.load(SESSION))
    transcript.truncate(SESSION, keep)

    remaining = transcript.load(SESSION)
    # Everything through the operator's real message stays, including the
    # marker before it; the synthetic nudge after it goes.
    assert [entry.content for entry in remaining] == [
        "посчитай QC",
        "запускаю",
        marker,
        "ещё данные по S2",
    ]
