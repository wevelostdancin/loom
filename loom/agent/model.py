"""Adapt a LangChain chat model into loop decisions (docs/agent-auto.md section 5).

The adapter owns the conversation, and the conversation is the durable
transcript: the provider history is rebuilt from it on every call, so a restart
sends the model exactly the turns it already answered. The loop reports
observations only as a signal of what has been written; an answer the loop
persisted itself is never mirrored twice.
"""

from __future__ import annotations

import base64
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    message_chunk_to_message,
)

from loom.agent.compaction import compact, compaction_trigger, provider_view
from loom.agent.loop import PROMPT_PREFIX, ModelDecision, ToolCallArgs
from loom.agent.retry import retry_call
from loom.agent.transcript import (
    ASSISTANT,
    SYSTEM,
    TOOL,
    USER,
    MessageSink,
    TranscriptEntry,
    pending_calls,
    validate,
)
from loom.llm.cost import extract_usage

__all__ = ["ChatModelDecider"]

#: usage metadata (or None) -> USD for this call
PriceOf = Callable[[Mapping[str, Any] | None], float]
#: usage metadata (or None) -> side effect (the session token accounting)
UsageSink = Callable[[Mapping[str, Any] | None], None]
#: one streamed text delta -> the live answer view (spec §1.1)
DeltaSink = Callable[[str], None]

#: A model name -> a chat model with that name (the fallback chain builder).
ModelFactory = Callable[[str], Any]

#: The answer of a call still open when the loop asks for a final answer.
RECOVERY_ANSWER = "not executed: the loop asked for a final answer"


def _positive_int(value: Any) -> int:
    """A token count from config/model metadata, or 0 when it is unknown."""
    try:
        tokens = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return tokens if tokens > 0 else 0


def _context_tokens(config: Any | None, model: Any) -> int:
    """The model's context window, when the deployment exposes one.

    The config value (agent_context_tokens) wins; a model that advertises its
    own window is the fallback. 0 means unknown: the configured compact_tokens
    stays the trigger, exactly as before this change.
    """
    for source, attribute in (
        (config, "agent_context_tokens"),
        (model, "context_length"),
        (model, "max_input_tokens"),
    ):
        if source is not None and (tokens := _positive_int(getattr(source, attribute, 0))):
            return tokens
    return 0


def _max_output_tokens(config: Any | None, model: Any) -> int:
    """The output budget reserved from the window (0 when it is unknown)."""
    for source, attribute in (
        (config, "agent_max_output_tokens"),
        (model, "max_output_tokens"),
    ):
        if source is not None and (tokens := _positive_int(getattr(source, attribute, 0))):
            return tokens
    return 0


def _reasoning(response: Any) -> str:
    """Provider-side reasoning text, when the model exposes it.

    DeepSeek-style endpoints return it separately from the answer, so it never
    leaks into the final report; it is shown to the operator as the step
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


def _delta_text(chunk: Any) -> str:
    """The answer text of one streamed chunk (reasoning never leaks here)."""
    content = getattr(chunk, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part if isinstance(part, str) else str(part.get("text", ""))
            for part in content
            if isinstance(part, (str, dict))
        )
    return str(content or "")


def _calls(raw: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Provider tool calls normalized to the transcript shape.

    An id is what an answer is correlated with, so a provider that omits one
    gets a placeholder instead of a call that can never be answered. The
    placeholder is unique per decide call: a second anonymous turn must not
    claim the first one's id, or the history answers one call twice.
    """
    token = uuid.uuid4().hex[:8]
    calls: list[dict[str, Any]] = []
    for index, call in enumerate(raw):
        calls.append(
            {
                "id": str(call.get("id") or f"call_{token}_{index}"),
                "name": str(call.get("name") or ""),
                "args": dict(call.get("args") or {}),
            }
        )
    return calls


def _default_model_factory(name: str) -> Any:
    """Build a fallback model by name (the loom llm factory, imported lazily)."""
    from loom.llm.factory import get_llm

    return get_llm(model=name)


#: Largest image handed to the provider in one tool answer. A plot is a few
#: hundred kilobytes; anything larger is a file the model should be told about,
#: not shown, and the base64 payload would crowd out the rest of the context.
_MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024


def _image_block(path: str, media_type: str) -> dict[str, Any] | None:
    """One provider image content block, or None when the file cannot be read."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    if len(data) > _MAX_INLINE_IMAGE_BYTES:
        return None
    encoded = base64.b64encode(data).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{encoded}"}}


def _to_message(entry: TranscriptEntry, images: Sequence[tuple[str, str]] = ()) -> Any:
    """One transcript entry as the LangChain message a provider reads.

    A tool answer that drew something carries the pictures themselves, not only
    the sentence "1 plot(s)": the model can then notice a batch effect or a
    bimodal distribution in a plot it produced.
    """
    if entry.role == SYSTEM:
        return SystemMessage(content=entry.content)
    if entry.role == USER:
        return HumanMessage(content=entry.content)
    if entry.role == ASSISTANT:
        return AIMessage(
            content=entry.content,
            tool_calls=[
                {
                    "name": str(call.get("name") or ""),
                    "args": dict(call.get("args") or {}),
                    "id": str(call.get("id") or ""),
                }
                for call in entry.tool_calls
            ],
        )
    blocks = [block for path, media_type in images if (block := _image_block(path, media_type))]
    if blocks:
        return ToolMessage(
            content=[{"type": "text", "text": entry.content}, *blocks],
            tool_call_id=entry.tool_call_id or "",
        )
    return ToolMessage(content=entry.content, tool_call_id=entry.tool_call_id or "")


class ChatModelDecider:
    """One chat model, one durable transcript, one decision per decide call.

    Args:
        model: The chat model (or a test double with bind_tools/invoke).
        task: The user turn of a fresh session (already persisted, ignored).
        tools: Tool schemas the model may call.
        system: The system prompt of a fresh session, or a callable re-read
            before every provider call: the research state it carries moves
            between turns, and only the derived view may be rebuilt.
        cost_of: usage metadata -> USD for this call.
        on_usage: usage metadata -> the session token accounting.
        on_delta: One streamed text delta -> the live answer view. Deltas are
            only streamed (never sent for an invoke fallback); the transcript
            still gets one settled write per answer.
        transcript: The stored transcript. A mutable list is the live view the
            drive shares with its sink, so a message the loop persists is
            visible here without a reload.
        on_message: Persist a group of entries atomically. The sink must make
            the group visible in the transcript passed above (the production
            sink appends to that same list).
    """

    def __init__(
        self,
        model: Any,
        *,
        task: str,
        tools: Sequence[Mapping[str, Any]] = (),
        system: str | Callable[[], str] = "",
        cost_of: PriceOf | None = None,
        on_usage: UsageSink | None = None,
        on_delta: DeltaSink | None = None,
        transcript: Sequence[TranscriptEntry] = (),
        on_message: MessageSink | None = None,
        compact_tokens: int = 0,
        compact_tail_tokens: int = 8_000,
        # 2k cut page and table bodies mid-sentence for every decider built
        # without the argument (the research/critic children): the default now
        # matches the config default (agent_prune_tool_chars).
        prune_tool_chars: int = 20_000,
        summarizer: Callable[[str], str] | None = None,
        fallback_models: Sequence[str] = (),
        model_factory: ModelFactory | None = None,
        retry_attempts: int = 5,
        retry_base_delay: float = 1.0,
        retry_max_delay: float = 30.0,
        retry_sleep: Callable[[float], None] = time.sleep,
        config: Any | None = None,
    ) -> None:
        self._tool_schemas = list(tools)
        self._model = model.bind_tools(list(tools)) if tools else model
        # The fallback chain (spec §2.3): when a model fails -- after retries
        # for transient errors, immediately for the rest -- the next model of
        # the chain is asked the same question.
        self._fallbacks = tuple(fallback_models)
        self._model_factory = model_factory
        self._retry_attempts = retry_attempts
        self._retry_base_delay = retry_base_delay
        self._retry_max_delay = retry_max_delay
        self._retry_sleep = retry_sleep
        self._cost_of = cost_of or (lambda usage: 0.0)
        self._on_usage = on_usage or (lambda usage: None)
        self._on_delta = on_delta
        # Whether the live view already saw text of the current decide call:
        # a retried generation after a partial one streams silently.
        self._deltas_sent = False
        # Compaction is a derived provider view: the transcript is never
        # rewritten, only one marker row is appended when a safe window exists.
        self._compact_tokens = compact_tokens
        self._compact_tail_tokens = compact_tail_tokens
        # When the deployment exposes a context window, the trigger is derived
        # from it (Hermes rule) instead of the fixed compact_tokens.
        self._context_tokens = _context_tokens(config, model)
        self._max_output_tokens = _max_output_tokens(config, model)
        self._prune_tool_chars = prune_tool_chars
        self._summarizer = summarizer
        self._history: list[TranscriptEntry] = (
            transcript if isinstance(transcript, list) else list(transcript)
        )
        self._sink = on_message
        # The system prompt of the session. A callable is re-read before every
        # provider call: the research state it carries moves between turns, and
        # only the derived view may be rebuilt (the durable transcript keeps
        # the prompt of turn 1).
        self._system = system
        # Pictures a tool drew, by the call that drew them. The transcript keeps
        # the text; this map is what lets the NEXT provider call see the image,
        # and it is empty after a restart (the durable history is text-only).
        self._images: dict[str, tuple[tuple[str, str], ...]] = {}
        self._seen = 0
        if not self._history:
            # A fresh session: the system prompt and the task are the first
            # provider-visible turns, and they are durable like every other.
            seeded: list[TranscriptEntry] = []
            initial = self._system_text()
            if initial:
                seeded.append(TranscriptEntry(role=SYSTEM, content=initial))
            seeded.append(TranscriptEntry(role=USER, content=task))
            self._persist(seeded)

    def __call__(self, observations: Sequence[str]) -> ModelDecision:
        """The loop's decide callable, with the image hook still attached.

        The driver hands the loop this object instead of the bound decide
        method: report_images looks for remember_images on what it is given,
        and a bound method has none.
        """
        return self.decide(observations)

    def decide(self, observations: Sequence[str]) -> ModelDecision:
        """Send the transcript to the model and return its next step."""
        self._deltas_sent = False
        for text in observations[self._seen :]:
            self._seen += 1
            self._absorb(text)
        # Compact before the call when the estimated prompt is over budget. The
        # durable transcript is untouched; the marker row records the range.
        self._maybe_compact()
        # The invariant every provider enforces: exactly one answer per call.
        validate(self._history)
        view = provider_view(self._history, prune_chars=self._prune_tool_chars)
        response = self._invoke(
            [
                _to_message(entry, self._images.get(entry.tool_call_id or "", ()))
                for entry in self._with_system(view)
            ]
        )
        # One usage reader for every provider shape (usage_metadata, .usage,
        # response_metadata, additional_kwargs) — B21/B22.
        record = extract_usage(response)
        usage = record.as_mapping() if record is not None else None
        cost = self._cost_of(usage)
        # Token accounting lives with the caller: the loop only needs the price.
        self._on_usage(usage)
        reasoning = _reasoning(response)
        calls = _calls(getattr(response, "tool_calls", None) or [])
        if calls:
            # Every declared call travels to the loop; the loop answers each one
            # (result or "not executed") before the next provider call, so the
            # assistant turn is persisted alone here.
            self._persist(
                [TranscriptEntry(role=ASSISTANT, content=_text(response), tool_calls=tuple(calls))]
            )
            declared = tuple(
                ToolCallArgs(
                    tool=str(call["name"]),
                    arguments=dict(call["args"]),
                    tool_call_id=str(call["id"]),
                )
                for call in calls
            )
            first = declared[0]
            return ModelDecision(
                # What the model said before the call is the step's commentary;
                # its private reasoning travels separately, so the UI can fold it
                # into a collapsed block instead of mixing the two.
                thought=_text(response),
                reasoning=reasoning,
                tool=first.tool,
                arguments=dict(first.arguments),
                cost_usd=cost,
                tool_call_id=first.tool_call_id,
                tool_calls=declared,
            )
        text = _text(response)
        self._persist([TranscriptEntry(role=ASSISTANT, content=text)])
        return ModelDecision(thought=text, final=text, cost_usd=cost)

    def _system_text(self) -> str:
        """The system prompt for this call; a callable is re-read every turn."""
        if callable(self._system):
            return self._system()
        return self._system

    def _with_system(self, view: Sequence[TranscriptEntry]) -> list[TranscriptEntry]:
        """The provider view with the current system prompt at the front.

        The durable transcript keeps the prompt of turn 1: rewriting it would
        lose the record, and the research state embedded in it changes every
        turn. Only the derived view is rebuilt, with the leading SYSTEM entry
        replaced in place (or inserted when the history has none).
        """
        text = self._system_text()
        if not text:
            return list(view)
        if view and view[0].role == SYSTEM:
            return [replace(view[0], content=text), *view[1:]]
        return [TranscriptEntry(role=SYSTEM, content=text), *view]

    def remember_images(self, call_id: str, images: Sequence[tuple[str, str]]) -> None:
        """Attach the pictures a tool answer drew to the next provider call.

        The loop reports absolute paths (it knows the workspace); an empty list
        is a no-op, so a tool that draws nothing costs one dict lookup.
        """
        if images:
            self._images[call_id] = tuple(images)

    def _invoke(self, messages: list[Any]) -> Any:
        """The model call itself: retries for transient failures, then fallback.

        Retries cover only this call -- a tool side effect must never run twice.
        When a model is done failing, the next model of the fallback chain
        (spec §2.3) is asked the same messages.
        """
        last: Exception | None = None
        for index in range(len(self._fallbacks) + 1):
            try:
                model = (
                    self._model if index == 0 else self._build_fallback(self._fallbacks[index - 1])
                )
                return retry_call(
                    partial(self._complete, model, messages),
                    attempts=self._retry_attempts,
                    base_delay=self._retry_base_delay,
                    max_delay=self._retry_max_delay,
                    sleep=self._retry_sleep,
                )
            except Exception as exc:
                last = exc
        assert last is not None  # at least the primary model was tried
        raise last

    def _complete(self, model: Any, messages: list[Any]) -> Any:
        """One provider call: streamed when the model can, invoked otherwise.

        Deltas reach on_delta as they arrive so the operator sees the answer
        grow; the durable transcript is written once at settle. A retried
        generation after a partially delivered one streams silently: the live
        view keeps what it already showed and is replaced by the settled
        message, instead of doubling the text.
        """
        stream = getattr(model, "stream", None)
        if not callable(stream):
            return model.invoke(messages)
        sink = self._on_delta if not self._deltas_sent else None
        chunks: list[Any] = []
        for chunk in stream(messages):
            chunks.append(chunk)
            text = _delta_text(chunk)
            if text and sink is not None:
                self._deltas_sent = True
                sink(text)
        if not chunks:
            raise ValueError("the model stream returned no chunks")
        merged = chunks[0]
        for chunk in chunks[1:]:
            merged = merged + chunk
        message = message_chunk_to_message(merged)
        # Some providers stream the reasoning on every chunk and drop it when
        # the chunks are merged; without this the UI has nothing to put in the
        # "Размышления" block even though the model did think.
        if not _reasoning(message):
            streamed = "".join(
                str(
                    (getattr(chunk, "additional_kwargs", None) or {}).get("reasoning_content") or ""
                )
                for chunk in chunks
            ).strip()
            if streamed:
                try:
                    extra = dict(getattr(message, "additional_kwargs", None) or {})
                    extra["reasoning_content"] = streamed
                    message.additional_kwargs = extra
                except (AttributeError, TypeError):  # a provider object may be frozen
                    pass
        return message

    def _build_fallback(self, name: str) -> Any:
        """One fallback model, bound to the same tool schemas."""
        factory = self._model_factory or _default_model_factory
        model = factory(name)
        return model.bind_tools(list(self._tool_schemas)) if self._tool_schemas else model

    def _maybe_compact(self) -> None:
        """Append a compaction marker when the provider view exceeds the budget."""
        if self._compact_tokens <= 0:
            return
        # A pending call has no answer yet: compacting could drop the turn that
        # declares it, so wait until the loop has answered.
        if pending_calls(self._history):
            return
        trigger = self._compact_tokens
        if self._context_tokens:
            computed = compaction_trigger(self._context_tokens, self._max_output_tokens)
            if computed is not None:
                trigger = computed
        marker = compact(
            self._history,
            summarizer=self._summarizer,
            max_tokens=trigger,
            tail_tokens=self._compact_tail_tokens,
            prune_chars=self._prune_tool_chars,
        )
        if marker is not None:
            self._persist([marker])

    # -- the transcript ------------------------------------------------------

    def _absorb(self, text: str) -> None:
        """Mirror one loop observation into the transcript, exactly once."""
        if text.startswith(PROMPT_PREFIX):
            # A loop-level recovery prompt is a user turn: answering the last
            # tool call twice is rejected by every provider. A user turn while a
            # call is still open is rejected too, so every open call is closed
            # first (the loop normally wrote its answer already; this is the
            # safety net for a prompt that arrives without one).
            pending = self._pending_call_id()
            while pending is not None:
                self._persist(
                    [TranscriptEntry(role=TOOL, content=RECOVERY_ANSWER, tool_call_id=pending)]
                )
                pending = self._pending_call_id()
            self._persist([TranscriptEntry(role=USER, content=text[len(PROMPT_PREFIX) :])])
            return
        call_id = self._pending_call_id()
        if call_id is None:
            # The loop persists every tool result itself, so this observation is
            # already in the history: mirroring it again answers the call twice.
            return
        self._persist([TranscriptEntry(role=TOOL, content=text, tool_call_id=call_id)])

    def _pending_call_id(self) -> str | None:
        """The id of the last declared call that has no answer yet."""
        answered: set[str] = set()
        for entry in reversed(self._history):
            if entry.role == TOOL and entry.tool_call_id:
                answered.add(entry.tool_call_id)
                continue
            if entry.role == ASSISTANT and entry.tool_calls:
                for call in entry.tool_calls:
                    call_id = str(call.get("id") or "")
                    if call_id and call_id not in answered:
                        return call_id
                return None
            if entry.role in (USER, SYSTEM):
                return None
        return None

    def _persist(self, group: Sequence[TranscriptEntry]) -> None:
        """Write a group, keeping the live view in sync exactly once."""
        if self._sink is not None:
            self._sink(group)
            if self._history and self._history[-1] is group[-1]:
                return  # the sink made the group visible in the shared view
        self._history.extend(group)
