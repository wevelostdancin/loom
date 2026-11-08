"""Deterministic bounded-context pruning for the generate loop (plan §1.1).

The LLM conversation grows with every execute/observe round-trip: each
observation can carry kilobytes of tool output, and a long agent loop would
push ever-larger prompts to the LLM. This module prunes the history
**deterministically** — no extra LLM call, no summarization model:

- the system prompt is always kept;
- the last ``recent_turns`` messages are kept verbatim (so the newest
  observation is always seen in full);
- every older message is collapsed to a bounded digest: ``<observation>``
  blocks become one-line digests (``stage=execute exit=0 first_line=...``)
  and other content is truncated to ``max_observation_chars``.

The result is a prompt whose size is bounded by the system prompt, the
recent window and one digest line per older message — regardless of how
large the early observations were.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from langchain_core.messages import BaseMessage, SystemMessage

#: Observation blocks a tool/execute step appends to the message history.
_OBSERVATION_RE = re.compile(r"<observation>(.*?)</observation>", re.DOTALL | re.IGNORECASE)

#: Exit-code marker appended to failing observations (``[exit_code=N]``).
_EXIT_RE = re.compile(r"\bexit(?:_code)?=(-?\d+)")

__all__ = ["build_llm_messages"]


def _digest_observation_body(body: str, max_chars: int) -> str:
    """One-line deterministic digest of a single observation body.

    Args:
        body: Raw text between ``<observation>`` and ``</observation>``.
        max_chars: Upper bound for the kept ``first_line`` excerpt.

    Returns:
        Digest of the form ``stage=execute exit=0 first_line=...`` — the
        stage is always ``execute`` (observations come from the execute
        node), the exit code is parsed from the ``[exit_code=N]`` marker
        (``0`` when the observation carries none) and ``first_line`` is the
        first non-empty line truncated to ``max_chars``.

    """
    text = body.strip()
    exit_match = _EXIT_RE.search(text)
    exit_code = exit_match.group(1) if exit_match else "0"
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    return f"stage=execute exit={exit_code} first_line={first_line[:max_chars]}"


def _digest_message(message: BaseMessage, max_observation_chars: int) -> BaseMessage:
    """Collapse one older message to a bounded digest (same message type).

    Args:
        message: A message from the pruned (older) part of the history.
        max_observation_chars: Upper bound for digests / truncated content.

    Returns:
        A new message of the same class whose content is either a list of
        one-line observation digests or the head of the original content
        truncated to ``max_observation_chars``.

    """
    content = str(message.content)
    observations = _OBSERVATION_RE.findall(content)
    if observations:
        digested = "\n".join(
            "<observation>[pruned] "
            f"{_digest_observation_body(body, max_observation_chars)}</observation>"
            for body in observations
        )
    else:
        digested = content[:max_observation_chars]
    return message.__class__(content=digested)


def build_llm_messages(
    system_prompt: str,
    messages: Sequence[BaseMessage],
    recent_turns: int = 3,
    max_observation_chars: int = 800,
) -> list[BaseMessage]:
    """Build the bounded message list sent to the LLM in the generate loop.

    Deterministic history pruning (plan §1.1, locked decision — never an
    LLM call): the system prompt plus the last ``recent_turns`` messages
    verbatim, with every older message collapsed to a bounded digest.

    Args:
        system_prompt: System prompt prepended to the pruned history.
        messages: Full conversation history (``AgentState["messages"]``).
        recent_turns: How many trailing messages stay verbatim.
            (``LoomConfig.context_recent_turns``.)
        max_observation_chars: Upper bound for the digest of each older
            message (``LoomConfig.context_max_observation_chars``).

    Returns:
        ``[SystemMessage, *digested_older, *recent]`` — the newest
        observation is always verbatim, early large observations are
        reduced to one-line digests, and the total size is bounded.

    Raises:
        ValueError: ``recent_turns`` or ``max_observation_chars`` is negative.

    """
    if recent_turns < 0:
        raise ValueError(f"recent_turns must be >= 0, got {recent_turns}")
    if max_observation_chars < 0:
        raise ValueError(f"max_observation_chars must be >= 0, got {max_observation_chars}")

    history = list(messages)
    if recent_turns == 0:
        older, recent = history, []
    else:
        older, recent = history[:-recent_turns], history[-recent_turns:]

    pruned: list[BaseMessage] = [SystemMessage(content=system_prompt)]
    pruned.extend(_digest_message(message, max_observation_chars) for message in older)
    pruned.extend(recent)
    return pruned
