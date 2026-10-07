"""LLM cost tracking (WP6, plan §2 WP6; budget §6 product-plan: < $10 per run).

Two pieces:

- :class:`CostTrackingLLM` — a duck-typed wrapper around any chat model with
  ``invoke(messages)`` (a LangChain ``BaseChatModel`` or a test fake). Every
  call reports ``(provider, input_tokens, output_tokens)`` through the
  ``on_usage`` callback; the runner service wires the callback to the
  ``costs`` table ([loom/server/store.py](loom/server/store.py)). Token
  counts come from the response usage block when available (LangChain
  ``usage_metadata``, Anthropic-style ``.usage``, OpenAI-style
  ``usage.prompt_tokens``/``usage.completion_tokens``); otherwise they are
  estimated from the text length (``chars / 4``) and marked ``estimated``.
- Pricing helpers: :func:`price_for_model` (USD per 1M tokens from
  ``LoomConfig.cost_per_mtok``; unknown models and local Ollama models
  cost 0 — never raise) and :func:`compute_cost_usd`.

The wrapper never rewrites [loom/llm/factory.py](loom/factory.py): it wraps
whatever model the factory (or a test) produced.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "CostTrackingLLM",
    "UsageCallback",
    "UsageRecord",
    "compute_cost_usd",
    "detect_provider",
    "estimate_tokens",
    "extract_usage",
    "price_for_model",
    "render_cost_summary",
]

#: Callback invoked after every LLM call: ``(provider, input_tokens,
#: output_tokens)`` (WP6 hook wired by the runner service to the costs table).
UsageCallback = Callable[[str, int, int], None]

#: Average characters per token for the length-based estimate (WP6: chars/4).
_CHARS_PER_TOKEN = 4


@dataclass
class UsageRecord:
    """Token usage of one LLM call.

    Attributes:
        input_tokens: Prompt tokens (exact from usage, or estimated).
        output_tokens: Completion tokens (exact from usage, or estimated).
        estimated: ``True`` when the counts are length-based estimates
            (the response carried no usage block).

    """

    input_tokens: int
    output_tokens: int
    estimated: bool


def estimate_tokens(text: str) -> int:
    """Estimate the token count of a text as ``len(text) // 4`` (WP6)."""
    return len(text) // _CHARS_PER_TOKEN


def _content_text(content: Any) -> str:
    """Flatten message content (str, content-block list, or dict) to text."""
    if isinstance(content, str):
        return content
    if isinstance(content, Mapping):
        return str(content.get("text", ""))
    if isinstance(content, Sequence):
        return "".join(_content_text(block) for block in content)
    return str(content)


def _messages_text(messages: Any) -> str:
    """Concatenated text of the prompt messages (input for the estimate)."""
    if isinstance(messages, str):
        return messages
    parts: list[str] = []
    for message in messages or []:
        parts.append(_content_text(getattr(message, "content", str(message))))
    return "".join(parts)


def extract_usage(response: Any) -> UsageRecord | None:
    """Extract token usage from an LLM response (WP6).

    Lookup order (LangChain-норма first): ``response.usage_metadata``
    (``input_tokens``/``output_tokens``), then ``response.usage`` /
    ``response_metadata['usage']`` / ``additional_kwargs['usage']`` with
    either the ``input_tokens``/``output_tokens`` or the OpenAI-style
    ``prompt_tokens``/``completion_tokens`` keys.

    Args:
        response: The object returned by ``llm.invoke(...)``.

    Returns:
        A :class:`UsageRecord` with ``estimated=False``, or ``None`` when the
        response carries no usable usage block (the caller then estimates).

    """
    meta = getattr(response, "usage_metadata", None)
    if isinstance(meta, Mapping):
        input_tokens = meta.get("input_tokens")
        output_tokens = meta.get("output_tokens")
        if input_tokens is not None and output_tokens is not None:
            return UsageRecord(int(input_tokens), int(output_tokens), estimated=False)

    usage: Any = getattr(response, "usage", None)
    if usage is None:
        response_meta = getattr(response, "response_metadata", None)
        if isinstance(response_meta, Mapping):
            usage = response_meta.get("usage")
    if usage is None:
        additional = getattr(response, "additional_kwargs", None)
        if isinstance(additional, Mapping):
            usage = additional.get("usage")
    if usage is not None:
        data: Mapping[str, Any] = (
            usage if isinstance(usage, Mapping) else getattr(usage, "__dict__", {})
        )
        input_tokens = data.get("input_tokens", data.get("prompt_tokens"))
        output_tokens = data.get("output_tokens", data.get("completion_tokens"))
        if input_tokens is not None and output_tokens is not None:
            return UsageRecord(int(input_tokens), int(output_tokens), estimated=False)
    return None


def detect_provider(model: str, source: str | None = None) -> str:
    """Provider label for the ``costs`` table (WP6).

    Uses the explicit ``source`` when set; otherwise the same model-name
    prefix order as [loom/llm/factory.py](loom/factory.py) (simplified,
    mirroring ``_llm_config_status`` in the API). Unknown names default to
    ``"Ollama"`` (local, zero price) rather than raising.
    """
    if source:
        return source
    if model.startswith("claude-"):
        return "Anthropic"
    if model.startswith("gpt-oss"):
        return "Ollama"
    if model.startswith("gpt-"):
        return "OpenAI"
    if model.startswith("azure-"):
        return "AzureOpenAI"
    if model.startswith("gemini-"):
        return "Gemini"
    if "groq" in model.lower():
        return "Groq"
    return "Ollama"


def price_for_model(model: str, cost_per_mtok: Mapping[str, float]) -> float:
    """USD per 1M tokens for a model from the config price list (WP6, §6).

    Unknown models (including local Ollama models absent from the list)
    cost ``0.0`` — the price lookup never raises, so a missing entry can
    only under-count, never break a run.

    Args:
        model: Model name (exact key match against ``cost_per_mtok``).
        cost_per_mtok: ``LoomConfig.cost_per_mtok`` price list.

    Returns:
        USD per 1M tokens, ``0.0`` for unknown models.

    """
    return float(cost_per_mtok.get(model, 0.0))


def compute_cost_usd(input_tokens: int, output_tokens: int, price_per_mtok: float) -> float:
    """Cost of one call: ``(input + output) / 1M * price`` (WP6).

    A single blended per-model price is applied to both directions — the
    ``cost_per_mtok`` config (§6 product-plan) is intentionally coarse for
    the MVP budget check (< $10 per run).
    """
    return (input_tokens + output_tokens) / 1_000_000 * price_per_mtok


def render_cost_summary(summary: Mapping[str, Any]) -> str:
    """Render a cost aggregate as the Markdown cost section body (WP6).

    Args:
        summary: The dict returned by
            :meth:`loom.server.store.SessionStore.get_cost_summary`.

    Returns:
        Markdown lines (per-provider tokens, total cost, compute time), or
        a single "_No LLM usage recorded._" line for an empty session.

    """
    by_provider: Mapping[str, Any] = summary.get("by_provider") or {}
    if not by_provider:
        return "_No LLM usage recorded._"
    lines = [
        f"- `{provider}`: {agg['input_tokens']} in / {agg['output_tokens']} out tokens "
        f"({agg['calls']} calls)"
        for provider, agg in sorted(by_provider.items())
    ]
    total_cost = float(summary.get("total_cost_usd") or 0.0)
    total_compute = float(summary.get("total_compute_seconds") or 0.0)
    lines.append(f"- total cost: ${total_cost:.4f}")
    lines.append(f"- compute time: {total_compute:.1f} s")
    return "\n".join(lines)


class CostTrackingLLM:
    """Duck-typed LLM wrapper recording tokens per call (WP6, plan §2 WP6).

    Wraps any model with ``invoke(messages, **kwargs)`` — a LangChain
    ``BaseChatModel`` from the factory or a test fake. The call result is
    returned unchanged; usage is reported through ``on_usage``. Unknown
    attributes are delegated to the wrapped model, so the wrapper is
    transparent to LangGraph and the selector.

    Args:
        inner: The wrapped chat model.
        provider: Provider label written to the costs table
            (:func:`detect_provider`).
        on_usage: Callback ``(provider, input_tokens, output_tokens)``
            invoked after every call. The wrapper does not guard it — the
            wiring side decides the failure policy (the runner service
            logs and continues).

    """

    def __init__(self, inner: Any, provider: str, on_usage: UsageCallback) -> None:
        self._inner = inner
        self._provider = provider
        self._on_usage = on_usage
        self.last_record: UsageRecord | None = None

    def invoke(self, messages: Any, **kwargs: Any) -> Any:
        """Call the wrapped model and report this call's token usage (WP6).

        Exact usage from the response when available; otherwise a
        length-based estimate (``chars / 4``) marked ``estimated`` — works
        with test fakes whose responses carry no usage block.
        """
        response = self._inner.invoke(messages, **kwargs)
        record = extract_usage(response)
        if record is None:
            record = UsageRecord(
                input_tokens=estimate_tokens(_messages_text(messages)),
                output_tokens=estimate_tokens(_content_text(getattr(response, "content", ""))),
                estimated=True,
            )
        self.last_record = record
        self._on_usage(self._provider, record.input_tokens, record.output_tokens)
        return response

    def __getattr__(self, name: str) -> Any:
        """Delegate unknown attributes to the wrapped model.

        Dunder lookups (pickle/copy protocols) and accesses before
        ``__init__`` has set ``_inner`` raise ``AttributeError`` instead of
        recursing into ``__getattr__`` (T11.4).
        """
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        try:
            inner = object.__getattribute__(self, "_inner")
        except AttributeError:
            raise AttributeError(
                f"{type(self).__name__!r} object has no attribute {name!r}"
            ) from None
        return getattr(inner, name)
