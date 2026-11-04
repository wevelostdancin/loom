"""LangChain chat model -> loop decision adapter (docs/agent-auto.md §5)."""

from __future__ import annotations

from types import SimpleNamespace

from langchain_core.messages import ToolMessage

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


def test_parallel_tool_calls_are_answered_with_stubs() -> None:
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
    decider = ChatModelDecider(
        model, task="t", tools=[{"name": "list_dir", "description": "list"}], cost_of=price
    )

    assert decider.decide([]).tool == "list_dir"
    decider.decide(["list_dir: files"])

    answered = [m.tool_call_id for m in model.seen[-1] if isinstance(m, ToolMessage)]
    assert answered == ["call_b", "call_a"]
