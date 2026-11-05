"""Adapt a LangChain chat model into loop decisions (docs/agent-auto.md §5).

The adapter owns the conversation: the loop only reports observations, and the
new ones are sent back as tool results correlated with the last tool-call id.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from loom.agent.loop import PROMPT_PREFIX, ModelDecision

__all__ = ["ChatModelDecider"]

#: usage metadata (or None) -> USD for this call
PriceOf = Callable[[Mapping[str, Any] | None], float]
#: usage metadata (or None) -> side effect (the session's token accounting)
UsageSink = Callable[[Mapping[str, Any] | None], None]


def _reasoning(response: Any) -> str:
    """Provider-side reasoning text, when the model exposes it.

    DeepSeek-style endpoints return it separately from the answer, so it never
    leaks into the final report; it is shown to the operator as the step's
    rationale instead.
    """
    extra = getattr(response, "additional_kwargs", None)
    if not isinstance(extra, Mapping):
        return ""
    for key in ("reasoning_content", "reasoning"):
        value = extra.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _text(response: Any) -> str:
    content = getattr(response, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            part if isinstance(part, str) else str(part.get("text", ""))
            for part in content
            if isinstance(part, (str, dict))
        ).strip()
    return str(content or "")


class ChatModelDecider:
    """One chat model, one conversation, one decision per ``decide`` call."""

    def __init__(
        self,
        model: Any,
        *,
        task: str,
        tools: Sequence[Mapping[str, Any]] = (),
        system: str = "",
        cost_of: PriceOf | None = None,
        on_usage: UsageSink | None = None,
    ) -> None:
        self._model = model.bind_tools(list(tools)) if tools else model
        self._cost_of = cost_of or (lambda usage: 0.0)
        self._on_usage = on_usage or (lambda usage: None)
        self._messages: list[Any] = []
        if system:
            self._messages.append(SystemMessage(content=system))
        self._messages.append(HumanMessage(content=task))
        self._seen = 0
        self._last_call_id: str | None = None

    def decide(self, observations: Sequence[str]) -> ModelDecision:
        """Send new observations to the model and return its next step."""
        while self._seen < len(observations):
            text = observations[self._seen]
            self._seen += 1
            if text.startswith(PROMPT_PREFIX):
                # A loop-level recovery prompt is a user turn: answering the
                # last tool call twice is rejected by every provider.
                self._messages.append(HumanMessage(content=text[len(PROMPT_PREFIX) :]))
                continue
            self._messages.append(
                ToolMessage(
                    content=text,
                    tool_call_id=self._last_call_id or "call_0",
                )
            )

        response = self._model.invoke(self._messages)
        self._messages.append(response)
        usage = getattr(response, "usage_metadata", None)
        cost = self._cost_of(usage)
        # Token accounting lives with the caller: the loop only needs the price.
        self._on_usage(usage)
        reasoning = _reasoning(response)
        calls = getattr(response, "tool_calls", None) or []
        if calls:
            call = calls[0]
            self._last_call_id = call.get("id")
            # One tool call per step: every other id still needs an answer, or
            # the next request is rejected by the provider (unanswered ids).
            for extra in calls[1:]:
                self._messages.append(
                    ToolMessage(
                        content="not executed: one tool call per step",
                        tool_call_id=extra.get("id") or "call_unknown",
                    )
                )
            return ModelDecision(
                thought="\n\n".join(part for part in (reasoning, _text(response)) if part),
                tool=call.get("name"),
                arguments=dict(call.get("args") or {}),
                cost_usd=cost,
            )
        text = _text(response)
        return ModelDecision(thought=text, final=text, cost_usd=cost)
