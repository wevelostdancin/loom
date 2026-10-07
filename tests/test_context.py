"""Plan §1.1 tests: deterministic bounded-context pruning (loom/core/context.py).

Covers the token-economy acceptance: the newest observation stays verbatim,
early large observations are reduced to one-line digests, the total prompt
size is bounded regardless of the early observation sizes, and the pruning
never calls an LLM (pure function).
"""

from langchain_core.messages import AIMessage, HumanMessage

from loom.core.context import build_llm_messages

SYSTEM_PROMPT = "You are a test agent."

OBS_OPEN = "<" + "observation" + ">"
OBS_CLOSE = "</" + "observation" + ">"


def observation(text: str) -> AIMessage:
    """AIMessage carrying an observation block (execute-node shape)."""
    return AIMessage(content=f"{OBS_OPEN}{text}{OBS_CLOSE}")


def big_observation_text(size: int, marker: str) -> str:
    """Deterministic large observation body with a unique marker line."""
    return f"stage=execute exit=0 first_line={marker}\n" + ("x" * size)


class TestBoundedPrompt:
    def test_latest_observation_verbatim_early_pruned(self) -> None:
        """The early 10K observation is not verbatim; the latest one is."""
        early = observation(big_observation_text(10_000, "EARLY-MARKER"))
        latest = observation("small latest output\n[exit_code=0]")
        # The early observation sits outside the recent window (3 turns):
        # [task, early, mid-1, mid-2, latest] → older = [task, early].
        messages = [
            HumanMessage(content="task"),
            early,
            AIMessage(content="mid-1"),
            AIMessage(content="mid-2"),
            latest,
        ]

        pruned = build_llm_messages(SYSTEM_PROMPT, messages, recent_turns=3)

        contents = [str(m.content) for m in pruned]
        assert not any("EARLY-MARKER" in c and "x" * 100 in c for c in contents), (
            "early 10K observation must not survive verbatim"
        )
        assert any("small latest output" in c for c in contents), (
            "the newest observation must stay verbatim"
        )

    def test_total_prompt_size_bounded(self) -> None:
        """Prompt size stays bounded no matter how large early messages were."""
        huge = "y" * 50_000
        messages = [AIMessage(content=huge), HumanMessage(content=huge)] * 10
        messages.append(HumanMessage(content="recent"))

        pruned = build_llm_messages(
            SYSTEM_PROMPT, messages, recent_turns=3, max_observation_chars=800
        )

        total = sum(len(str(m.content)) for m in pruned)
        # System prompt + 27 digested messages (<= 800 chars each) + 3 verbatim
        # (<= 50K each, but small here) — far below the raw history size.
        assert total < 10 * 50_000
        assert total < len(SYSTEM_PROMPT) + 27 * 800 + 3 * 50_000

    def test_older_observation_digest_format(self) -> None:
        """Older observation blocks collapse to one-line digests."""
        early = observation("some tool output\n[exit_code=137]")
        messages = [HumanMessage(content="task"), early, HumanMessage(content="recent")]

        pruned = build_llm_messages(SYSTEM_PROMPT, messages, recent_turns=1)

        digests = [str(m.content) for m in pruned if "[pruned]" in str(m.content)]
        assert len(digests) == 1
        assert "stage=execute exit=137" in digests[0]
        assert "first_line=some tool output" in digests[0]
        # The digest is a single line — no multi-line log content survives.
        assert digests[0].count("\n") == 0

    def test_recent_turns_kept_verbatim(self) -> None:
        """The last ``recent_turns`` messages are untouched."""
        messages = [
            HumanMessage(content="task"),
            observation("old output"),
            AIMessage(content="recent-1"),
            HumanMessage(content="recent-2"),
        ]

        pruned = build_llm_messages(SYSTEM_PROMPT, messages, recent_turns=2)

        assert str(pruned[0].content) == SYSTEM_PROMPT
        assert str(pruned[-2].content) == "recent-1"
        assert str(pruned[-1].content) == "recent-2"
        # The older turns were pruned: the task head and the observation digest.
        assert str(pruned[1].content) == "task"
        assert "[pruned]" in str(pruned[2].content)
        assert "stage=execute exit=0" in str(pruned[2].content)

    def test_deterministic(self) -> None:
        """Same input → same output (no LLM, no randomness)."""
        messages = [observation("out\n[exit_code=1]"), HumanMessage(content="recent")]

        first = build_llm_messages(SYSTEM_PROMPT, messages, recent_turns=1)
        second = build_llm_messages(SYSTEM_PROMPT, messages, recent_turns=1)

        assert [str(m.content) for m in first] == [str(m.content) for m in second]

    def test_empty_history(self) -> None:
        """No messages → just the system prompt."""
        pruned = build_llm_messages(SYSTEM_PROMPT, [], recent_turns=3)
        assert [str(m.content) for m in pruned] == [SYSTEM_PROMPT]

    def test_invalid_params_raise(self) -> None:
        """Negative bounds are rejected early."""
        try:
            build_llm_messages(SYSTEM_PROMPT, [], recent_turns=-1)
        except ValueError as exc:
            assert "recent_turns" in str(exc)
        else:
            raise AssertionError("negative recent_turns must raise ValueError")
        try:
            build_llm_messages(SYSTEM_PROMPT, [], max_observation_chars=-1)
        except ValueError as exc:
            assert "max_observation_chars" in str(exc)
        else:
            raise AssertionError("negative max_observation_chars must raise ValueError")
