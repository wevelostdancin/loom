"""LangChain chat model -> loop decision adapter (docs/agent-auto.md §5)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessageChunk, ToolMessage

from loom.agent.model import ChatModelDecider


class FakeModel:
    """bind_tools/invoke surface of a chat model, without any network."""

    def __init__(self, responses: list[SimpleNamespace]) -> None:
        self.responses = responses
        self.seen: list[list[object]] = []
        self.tools: list[dict[str, object]] | None = None

    def bind_tools(self, tools: list[dict[str, object]]) -> FakeModel:
        self.tools = tools
        return self

    def invoke(self, messages: list[object]) -> SimpleNamespace:
        self.seen.append(list(messages))
        return self.responses.pop(0)


def response(content: str, tool_calls: list[dict[str, object]] | None = None):
    return SimpleNamespace(
        content=content,
        tool_calls=tool_calls or [],
        usage_metadata={"input_tokens": 10, "output_tokens": 5},
    )


def price(usage) -> float:
    payload = usage or {}
    return payload.get("input_tokens", 0) / 1000 + payload.get("output_tokens", 0) / 1000


def test_a_tool_call_becomes_a_decision(tmp_path) -> None:
    model = FakeModel(
        [
            response(
                "сначала прочитаю папку",
                [{"name": "list_dir", "args": {"path": "."}, "id": "call_1"}],
            )
        ]
    )
    decider = ChatModelDecider(
        model,
        task="профилируй данные",
        tools=[{"name": "list_dir", "description": "list", "parameters": {}}],
        cost_of=price,
    )

    decision = decider.decide([])

    assert decision.tool == "list_dir"
    assert decision.arguments == {"path": "."}
    assert decision.final is None
    assert decision.cost_usd == 0.015
    assert model.tools is not None


def test_a_plain_answer_finishes_and_the_tool_result_is_sent_back(tmp_path) -> None:
    model = FakeModel(
        [
            response("look", [{"name": "list_dir", "args": {}, "id": "call_9"}]),
            response("готово: данные в порядке"),
        ]
    )
    decider = ChatModelDecider(model, task="профилируй", cost_of=price)

    assert decider.decide([]).tool == "list_dir"
    decision = decider.decide(["list_dir: S1_R1.fastq.gz"])

    assert decision.final == "готово: данные в порядке"
    assert decision.tool is None
    last = model.seen[-1][-1]
    assert isinstance(last, ToolMessage)
    assert "S1_R1" in str(last.content)
    assert last.tool_call_id == "call_9"


def test_every_declared_call_reaches_the_loop_and_none_is_stubbed() -> None:
    """The batch mechanism is gone from the adapter: the loop answers each call."""
    from loom.agent.transcript import TranscriptEntry

    model = FakeModel(
        [
            response(
                "two",
                [
                    {"name": "list_dir", "args": {}, "id": "call_a"},
                    {"name": "list_dir", "args": {}, "id": "call_b"},
                ],
            ),
            response("done"),
        ]
    )
    written: list[list[TranscriptEntry]] = []
    decider = ChatModelDecider(
        model,
        task="t",
        tools=[{"name": "list_dir", "description": "list"}],
        cost_of=price,
        transcript=[TranscriptEntry(role="user", content="t")],
        on_message=written.append,
    )

    decision = decider.decide([])

    assert [call.tool_call_id for call in decision.tool_calls] == ["call_a", "call_b"]
    # The assistant turn is written alone: no synthetic "not executed" stubs.
    assert [(entry.role, entry.tool_call_id) for entry in written[0]] == [("assistant", None)]

    # The loop answers every call it executes; the history stays paired.
    decider.decide(["list_dir: files a", "list_dir: files b"])
    answered = [m.tool_call_id for m in model.seen[-1] if isinstance(m, ToolMessage)]
    assert answered == ["call_a", "call_b"]


def test_a_recovery_prompt_is_sent_as_a_user_turn_not_a_tool_result() -> None:
    """The loop's no-progress nudge must not answer the last tool call twice."""
    from langchain_core.messages import HumanMessage

    from loom.agent.loop import PROMPT_PREFIX

    model = FakeModel(
        [
            response("look", [{"name": "list_dir", "args": {}, "id": "call_7"}]),
            response("отчёт"),
        ]
    )
    decider = ChatModelDecider(model, task="t", cost_of=price)

    assert decider.decide([]).tool == "list_dir"
    decision = decider.decide([f"{PROMPT_PREFIX}заверши отчётом"])

    assert decision.final == "отчёт"
    last = model.seen[-1][-1]
    assert isinstance(last, HumanMessage)
    assert "заверши отчётом" in str(last.content)


def test_provider_reasoning_travels_beside_the_step_commentary() -> None:
    """DeepSeek-style endpoints return reasoning separately.

    The operator sees it as its own collapsed block ("Размышления"), while the
    step's commentary is what the model actually said before the call — the two
    are not glued together, and neither leaks into the final report.
    """
    reply = response("", [{"name": "list_dir", "args": {"path": "."}, "id": "call_2"}])
    reply.additional_kwargs = {"reasoning_content": "Сначала проверю папку"}
    model = FakeModel([reply])
    decider = ChatModelDecider(model, task="профилируй", cost_of=price)

    decision = decider.decide([])

    assert decision.reasoning == "Сначала проверю папку"
    assert decision.thought == ""


def test_a_spoken_commentary_before_a_call_stays_the_rationale() -> None:
    """A model that writes a sentence before its tool call keeps that sentence
    as the step rationale; the reasoning block stays separate."""
    reply = response("Проверю папку.", [{"name": "list_dir", "args": {"path": "."}, "id": "c"}])
    reply.additional_kwargs = {"reasoning_content": "думаю"}
    decider = ChatModelDecider(FakeModel([reply]), task="t", cost_of=price)

    decision = decider.decide([])

    assert decision.thought == "Проверю папку."
    assert decision.reasoning == "думаю"


def test_usage_reaches_the_accounting_sink() -> None:
    seen: list[object] = []
    decider = ChatModelDecider(
        FakeModel([response("готово")]), task="t", cost_of=price, on_usage=seen.append
    )

    decider.decide([])

    assert seen == [{"input_tokens": 10, "output_tokens": 5}]


def _usage_response(shape: str):
    """One answer whose usage lives outside the LangChain usage_metadata slot."""
    reply = response("готово")
    reply.usage_metadata = None
    if shape == "usage_attr":
        reply.usage = SimpleNamespace(input_tokens=1200, output_tokens=300)
    elif shape == "response_metadata":
        reply.response_metadata = {"usage": {"input_tokens": 1200, "output_tokens": 300}}
    elif shape == "additional_kwargs":
        reply.additional_kwargs = {"usage": {"prompt_tokens": 1200, "completion_tokens": 300}}
    elif shape == "openai_keys":
        reply.usage_metadata = {"prompt_tokens": 1200, "completion_tokens": 300}
    return reply


@pytest.mark.parametrize(
    "shape", ["usage_attr", "response_metadata", "additional_kwargs", "openai_keys"]
)
def test_every_usage_shape_reaches_both_accounting_sinks(shape: str) -> None:
    """B21/B22: the decider must call extract_usage, not read one attribute."""
    seen: list[object] = []
    priced: list[object] = []

    def cost_of(usage) -> float:
        priced.append(usage)
        return 1.5

    decider = ChatModelDecider(
        FakeModel([_usage_response(shape)]),
        task="t",
        cost_of=cost_of,
        on_usage=seen.append,
    )

    decision = decider.decide([])

    assert seen == [{"input_tokens": 1200, "output_tokens": 300}]
    assert priced == [{"input_tokens": 1200, "output_tokens": 300}]
    assert decision.cost_usd == 1.5


def test_a_resumed_decider_rebuilds_the_provider_history_from_the_transcript() -> None:
    """The transcript is the only history: nothing is re-seeded, nothing lost."""
    from loom.agent.transcript import TranscriptEntry

    transcript = [
        TranscriptEntry(role="system", content="ты агент"),
        TranscriptEntry(role="user", content="задача"),
        TranscriptEntry(
            role="assistant",
            content="",
            tool_calls=({"id": "call_1", "name": "list_dir", "args": {}},),
        ),
        TranscriptEntry(role="tool", content="list_dir: files", tool_call_id="call_1"),
    ]
    model = FakeModel([response("готово")])
    written: list[object] = []

    decider = ChatModelDecider(model, task="t", transcript=transcript, on_message=written.extend)
    decision = decider.decide([])

    assert decision.final == "готово"
    messages = model.seen[-1]
    assert [type(message).__name__ for message in messages] == [
        "SystemMessage",
        "HumanMessage",
        "AIMessage",
        "ToolMessage",
    ]
    assert messages[2].tool_calls[0]["id"] == "call_1"
    assert messages[3].tool_call_id == "call_1"
    # The stored turns are not written again: only the new answer is.
    assert [entry.role for entry in written] == ["assistant"]


def test_the_decider_seeds_the_system_prompt_and_the_task() -> None:
    from loom.agent.transcript import TranscriptEntry

    model = FakeModel([response("готово")])
    written: list[list[TranscriptEntry]] = []

    decider = ChatModelDecider(
        model, task="профилируй", system="ты агент", on_message=written.append
    )
    decider.decide([])

    assert [(entry.role, entry.content) for entry in written[0]] == [
        ("system", "ты агент"),
        ("user", "профилируй"),
    ]
    assert [type(message).__name__ for message in model.seen[-1]] == [
        "SystemMessage",
        "HumanMessage",
    ]


def test_the_decider_writes_the_assistant_turn_declaring_every_call() -> None:
    from loom.agent.transcript import TranscriptEntry

    model = FakeModel(
        [
            response(
                "two",
                [
                    {"name": "list_dir", "args": {}, "id": "call_a"},
                    {"name": "list_dir", "args": {}, "id": "call_b"},
                ],
            )
        ]
    )
    written: list[list[TranscriptEntry]] = []
    decider = ChatModelDecider(
        model,
        task="t",
        transcript=[TranscriptEntry(role="user", content="t")],
        on_message=written.append,
    )

    decision = decider.decide([])

    assert decision.tool_call_id == "call_a"
    assert [(entry.role, entry.tool_call_id) for entry in written[0]] == [("assistant", None)]
    assert written[0][0].tool_calls == (
        {"id": "call_a", "name": "list_dir", "args": {}},
        {"id": "call_b", "name": "list_dir", "args": {}},
    )


class FlakyModel(FakeModel):
    """A model whose invoke fails while failures remain."""

    def __init__(self, responses: list[SimpleNamespace], error: Exception, failures: int) -> None:
        super().__init__(responses)
        self.error = error
        self.failures = failures
        self.calls = 0

    def invoke(self, messages: list[object]) -> SimpleNamespace:
        self.calls += 1
        if self.failures > 0:
            self.failures -= 1
            raise self.error
        return super().invoke(messages)


def test_transient_model_errors_are_retried_within_one_model() -> None:
    model = FlakyModel([response("готово")], TimeoutError("timed out"), failures=2)
    decider = ChatModelDecider(model, task="t", cost_of=price, retry_sleep=lambda seconds: None)

    decision = decider.decide([])

    assert decision.final == "готово"
    assert model.calls == 3


def test_exhausted_retries_fall_back_to_the_next_model() -> None:
    primary = FlakyModel([response("never")], TimeoutError("timed out"), failures=10**6)
    backup = FakeModel([response("готово из запасной")])
    factory = {"backup-model": backup}
    decider = ChatModelDecider(
        primary,
        task="t",
        cost_of=price,
        fallback_models=("backup-model",),
        model_factory=lambda name: factory[name],
        retry_attempts=2,
        retry_sleep=lambda seconds: None,
    )

    decision = decider.decide([])

    assert decision.final == "готово из запасной"
    assert primary.calls == 2  # retried, then the fallback chain moved on
    assert backup.seen


def test_a_non_transient_error_is_not_retried_but_still_falls_back() -> None:
    primary = FlakyModel([response("never")], ValueError("bad request"), failures=10**6)
    backup = FakeModel([response("готово из запасной")])
    factory = {"backup-model": backup}
    decider = ChatModelDecider(
        primary,
        task="t",
        cost_of=price,
        fallback_models=("backup-model",),
        model_factory=lambda name: factory[name],
        retry_sleep=lambda seconds: None,
    )

    decision = decider.decide([])

    assert decision.final == "готово из запасной"
    assert primary.calls == 1  # a client error is not worth retrying


def test_a_failing_model_without_a_fallback_raises() -> None:
    import pytest

    model = FlakyModel([response("never")], ValueError("bad request"), failures=10**6)
    decider = ChatModelDecider(model, task="t", cost_of=price, retry_sleep=lambda seconds: None)

    with pytest.raises(ValueError):
        decider.decide([])


# -- streaming (spec §1.1): deltas to on_delta, one durable settle ----------


class FakeStreamModel:
    """stream/bind_tools surface: real chunks, no network."""

    def __init__(self, calls: list[list[object]]) -> None:
        self.calls = calls
        self.seen: list[list[object]] = []
        self.tools: list[dict[str, object]] | None = None

    def bind_tools(self, tools: list[dict[str, object]]) -> FakeStreamModel:
        self.tools = tools
        return self

    def stream(self, messages: list[object]):
        self.seen.append(list(messages))
        yield from self.calls.pop(0)


class FlakyStreamModel(FakeStreamModel):
    """stream() that dies after one partial delta while failures remain."""

    def __init__(self, calls: list[list[object]], *, partial: str, failures: int) -> None:
        super().__init__(calls)
        self.partial = partial
        self.failures = failures
        self.stream_calls = 0

    def stream(self, messages: list[object]):
        self.stream_calls += 1
        if self.failures > 0:
            self.failures -= 1
            yield AIMessageChunk(content=self.partial)
            raise TimeoutError("connection dropped mid-stream")
        yield from super().stream(messages)


def test_streamed_deltas_reach_the_callback_and_the_final_is_their_join() -> None:
    from loom.agent.transcript import TranscriptEntry

    model = FakeStreamModel(
        [
            [
                AIMessageChunk(content="Привет"),
                AIMessageChunk(content=", мир"),
                AIMessageChunk(
                    content="!",
                    usage_metadata={
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "total_tokens": 15,
                    },
                ),
            ]
        ]
    )
    deltas: list[str] = []
    written: list[list[TranscriptEntry]] = []
    decider = ChatModelDecider(
        model,
        task="t",
        cost_of=price,
        on_delta=deltas.append,
        transcript=[TranscriptEntry(role="user", content="t")],
        on_message=written.append,
    )

    decision = decider.decide([])

    assert deltas == ["Привет", ", мир", "!"]
    assert decision.final == "Привет, мир!"
    # Durable settle: one transcript write, the joined text, exactly once.
    assert [(entry.role, entry.content) for entry in written[0]] == [("assistant", "Привет, мир!")]
    assert decision.cost_usd == 0.015


def test_a_model_without_stream_falls_back_to_invoke() -> None:
    deltas: list[str] = []
    model = FakeModel([response("готово без стрима")])
    decider = ChatModelDecider(model, task="t", cost_of=price, on_delta=deltas.append)

    decision = decider.decide([])

    assert decision.final == "готово без стрима"
    # No streaming means no deltas: the answer settles at once, as before.
    assert deltas == []


def test_streaming_without_a_delta_callback_still_settles() -> None:
    model = FakeStreamModel([[AIMessageChunk(content="раз"), AIMessageChunk(content=" два")]])
    decider = ChatModelDecider(model, task="t", cost_of=price)

    decision = decider.decide([])

    assert decision.final == "раз два"


def test_streamed_tool_call_chunks_merge_into_one_decision() -> None:
    model = FakeStreamModel(
        [
            [
                AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {"name": "list_dir", "args": '{"pa', "id": "call_s", "index": 0}
                    ],
                ),
                AIMessageChunk(
                    content="",
                    tool_call_chunks=[{"name": None, "args": 'th": "."}', "id": None, "index": 0}],
                ),
            ]
        ]
    )
    decider = ChatModelDecider(
        model, task="t", tools=[{"name": "list_dir", "description": "list"}], cost_of=price
    )

    decision = decider.decide([])

    assert decision.tool == "list_dir"
    assert decision.arguments == {"path": "."}
    assert decision.tool_call_id == "call_s"


def test_a_retried_stream_does_not_double_the_deltas_already_shown() -> None:
    """A generation that died mid-stream is retried silently: the live view
    keeps what it already showed and is replaced by the settled message."""
    model = FlakyStreamModel(
        [[AIMessageChunk(content="Привет, я завершил анализ")]],
        partial="Привет, я завер",
        failures=1,
    )
    deltas: list[str] = []
    decider = ChatModelDecider(
        model,
        task="t",
        cost_of=price,
        on_delta=deltas.append,
        retry_sleep=lambda seconds: None,
    )

    decision = decider.decide([])

    assert decision.final == "Привет, я завершил анализ"
    assert deltas == ["Привет, я завер"]


def test_two_turns_with_anonymous_tool_calls_stay_provider_valid() -> None:
    """A provider that omits call ids must not make the second turn collide
    with the first: one placeholder answered twice is a dead session."""
    from loom.agent.transcript import TranscriptEntry, validate

    model = FakeModel(
        [
            response("первый ход", [{"name": "list_dir", "args": {}}]),
            response("второй ход", [{"name": "list_dir", "args": {}}]),
            response("готово"),
        ]
    )
    history: list[TranscriptEntry] = []
    decider = ChatModelDecider(
        model,
        task="t",
        transcript=history,
        on_message=lambda group: history.extend(group),
    )

    observations: list[str] = []
    first = decider.decide(observations)
    observations.append(f"{first.tool}: файлы")  # the loop answers the call
    second = decider.decide(observations)
    observations.append("list_dir: ещё файлы")
    decision = decider.decide(observations)

    assert first.tool_call_id and second.tool_call_id
    assert first.tool_call_id != second.tool_call_id
    assert decision.final == "готово"
    validate(history)
