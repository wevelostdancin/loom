"""Deterministic provider-view compaction (Hermes pattern)."""

from __future__ import annotations

from types import SimpleNamespace

from loom.agent.compaction import (
    COMPACTION_PREFIX,
    PROTECT_LAST_N,
    compact,
    compaction_trigger,
    deterministic_summary,
    estimate_tokens,
    parse_marker,
    provider_view,
)
from loom.agent.model import ChatModelDecider
from loom.agent.transcript import TranscriptEntry, validate


def _history() -> list[TranscriptEntry]:
    """A valid transcript: system, task, two call/answer turns, a final answer."""
    return [
        TranscriptEntry(role="system", content="system prompt", seq=1),
        TranscriptEntry(role="user", content="analyse the reads", seq=2),
        TranscriptEntry(
            role="assistant",
            content="",
            seq=3,
            tool_calls=({"id": "call_1", "name": "list_dir", "args": {"path": "."}},),
        ),
        TranscriptEntry(role="tool", content="A.fastq\nB.fastq", tool_call_id="call_1", seq=4),
        TranscriptEntry(
            role="assistant",
            content="",
            seq=5,
            tool_calls=({"id": "call_2", "name": "read_file", "args": {"path": "A.fastq"}},),
        ),
        TranscriptEntry(role="tool", content="@read\nACGT" * 500, tool_call_id="call_2", seq=6),
        TranscriptEntry(role="assistant", content="report one", seq=7),
        TranscriptEntry(role="user", content="continue", seq=8),
        TranscriptEntry(role="assistant", content="report two", seq=9),
    ]


def test_a_marker_drops_its_covered_range_and_merges_the_summary() -> None:
    marker = TranscriptEntry(
        role="user",
        content=COMPACTION_PREFIX + '{"from_seq": 3, "to_seq": 6}\nsummary of the middle',
        seq=10,
    )

    view = provider_view([*_history(), marker])

    assert [entry.seq for entry in view] == [1, 2, 7, 8, 9]
    assert "summary of the middle" in view[0].content
    assert "system prompt" in view[0].content


def test_tool_results_are_pruned_only_in_the_view() -> None:
    history = _history()

    view = provider_view(history, prune_chars=100)

    tool = next(entry for entry in view if entry.seq == 6)
    assert len(tool.content) < len(history[5].content)
    assert "chars pruned" in tool.content
    # The durable row is untouched.
    assert history[5].content == _history()[5].content


def test_compaction_appends_a_parseable_marker_and_shrinks_the_view() -> None:
    history = _history()
    before = estimate_tokens(provider_view(history))

    marker = compact(
        history,
        summarizer=lambda text: "the middle was summarized",
        max_tokens=100,
        tail_tokens=50,
        prune_chars=0,
    )

    assert marker is not None
    parsed = parse_marker(marker)
    assert parsed is not None
    assert parsed.summary == "the middle was summarized"
    assert parsed.from_seq >= 2
    assert parsed.to_seq >= parsed.from_seq
    after = estimate_tokens(provider_view([*history, marker], prune_chars=50))
    assert after < before
    validate([*history, marker])


def test_a_failed_summarizer_falls_back_to_a_deterministic_digest() -> None:
    def broken(text: str) -> str:
        raise RuntimeError("summary provider is down")

    marker = compact(_history(), summarizer=broken, max_tokens=100, tail_tokens=50)

    assert marker is not None
    parsed = parse_marker(marker)
    assert parsed is not None
    assert parsed.summary.startswith("Deterministic summary")
    assert "list_dir" in parsed.summary


def test_no_compaction_without_a_safe_window() -> None:
    history = _history()

    marker = compact(history, max_tokens=10_000_000, tail_tokens=50)

    assert marker is None


def test_deterministic_summary_keeps_tool_names_and_paths() -> None:
    summary = deterministic_summary(_history())

    assert "list_dir" in summary
    assert "read_file" in summary
    assert "report one" in summary


class _RecordingModel:
    def __init__(self, response) -> None:
        self.response = response
        self.seen: list[list[object]] = []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.seen.append(list(messages))
        return self.response


def _response(text: str):
    return SimpleNamespace(content=text, tool_calls=[], usage_metadata=None)


def test_the_decider_compacts_the_provider_view_but_not_the_transcript() -> None:
    history = _history()
    original = list(history)
    written: list[TranscriptEntry] = []
    model = _RecordingModel(_response("final answer"))
    decider = ChatModelDecider(
        model,
        task="task",
        transcript=history,
        on_message=written.extend,
        compact_tokens=10,
        compact_tail_tokens=50,
        prune_tool_chars=0,
        summarizer=lambda text: "compressed middle",
    )

    decision = decider.decide([])

    assert decision.final == "final answer"
    # The transcript gained one marker row and the final answer; no original
    # row changed.
    assert len(history) == len(original) + 2
    assert history[: len(original)] == original
    assert parse_marker(written[0]) is not None
    assert written[-1].content == "final answer"
    # The provider saw the compacted view, not the dropped middle.
    contents = "\n".join(str(message.content) for message in model.seen[-1])
    assert "compressed middle" in contents
    assert "A.fastq" not in contents


# -- trigger math (Hermes rule) ----------------------------------------------


def test_the_trigger_table_follows_the_hermes_rule() -> None:
    cases = [
        # A small effective window is capped at 85% of it, not at the minimum.
        (20_000, 12_000, 0.5, 8_000, 6_800),
        # A large window triggers at the configured percentage.
        (200_000, 20_000, 0.5, 8_000, 90_000),
        # A lower percentage still never goes below the minimum.
        (100_000, 0, 0.05, 8_000, 8_000),
        # The minimum is capped too when the window is tiny.
        (10_000, 2_000, 0.5, 8_000, 6_800),
    ]
    for context, output, percent, minimum, expected in cases:
        assert compaction_trigger(context, output, percent, minimum) == expected


def test_an_unknown_context_keeps_the_configured_compact_tokens() -> None:
    # The pure function says "unknown"; the decider keeps compact_tokens.
    assert compaction_trigger(None, 0) is None
    assert compaction_trigger(0, 0) is None
    assert compaction_trigger(-1, 0) is None
    assert compaction_trigger(1_000, 1_000) is None  # no room for output

    history = _history()
    written: list[TranscriptEntry] = []
    decider = ChatModelDecider(
        _RecordingModel(_response("final answer")),
        task="t",
        transcript=history,
        on_message=written.extend,
        compact_tokens=10,
        compact_tail_tokens=50,
        prune_tool_chars=0,
        config=SimpleNamespace(agent_context_tokens=0),
    )

    decider.decide([])

    assert any(parse_marker(entry) is not None for entry in written)


def test_a_known_context_window_drives_the_trigger() -> None:
    history = _history()
    written: list[TranscriptEntry] = []
    model = _RecordingModel(_response("final answer"))
    decider = ChatModelDecider(
        model,
        task="t",
        transcript=history,
        on_message=written.extend,
        # Far above the estimate: only the context-derived trigger can compact.
        compact_tokens=10_000_000,
        compact_tail_tokens=50,
        prune_tool_chars=0,
        config=SimpleNamespace(agent_context_tokens=1_000),
        summarizer=lambda text: "compressed middle",
    )

    decision = decider.decide([])

    assert decision.final == "final answer"
    assert any(parse_marker(entry) is not None for entry in written)
    contents = "\n".join(str(message.content) for message in model.seen[-1])
    assert "compressed middle" in contents


# -- protected head and tail -------------------------------------------------


def _long_history(turns: int = 10) -> list[TranscriptEntry]:
    """A valid transcript long enough to leave a middle after protection."""
    entries = [
        TranscriptEntry(role="system", content="system prompt", seq=1),
        TranscriptEntry(role="user", content="analyse the reads", seq=2),
        TranscriptEntry(role="assistant", content="starting", seq=3),
    ]
    seq = 4
    for index in range(turns):
        entries.append(TranscriptEntry(role="user", content=f"turn {index}", seq=seq))
        seq += 1
        entries.append(
            TranscriptEntry(
                role="assistant",
                content="",
                seq=seq,
                tool_calls=(
                    {"id": f"call_{index}", "name": "read_file", "args": {"path": f"f{index}"}},
                ),
            )
        )
        seq += 1
        entries.append(
            TranscriptEntry(
                role="tool",
                content="x" * 400,
                tool_call_id=f"call_{index}",
                seq=seq,
            )
        )
        seq += 1
    return entries


def test_compaction_never_summarises_the_protected_tail() -> None:
    history = _long_history()

    marker = compact(history, summarizer=lambda text: "middle", max_tokens=10, tail_tokens=0)

    assert marker is not None
    parsed = parse_marker(marker)
    assert parsed is not None
    # The last PROTECT_LAST_N messages stay outside the covered range ...
    assert parsed.to_seq < history[-PROTECT_LAST_N].seq
    # ... and the first three stay verbatim too.
    view = provider_view([*history, marker], prune_chars=0)
    seqs = [entry.seq for entry in view]
    assert all(seq in seqs for seq in (1, 2, 3))
    assert all(entry.seq in seqs for entry in history[-PROTECT_LAST_N:])


def test_a_short_transcript_still_compacts_with_the_token_tail() -> None:
    """The protected tail only applies when it leaves a middle to summarise."""
    history = _history()

    marker = compact(history, summarizer=lambda text: "middle", max_tokens=100, tail_tokens=50)

    assert marker is not None
    parsed = parse_marker(marker)
    assert parsed is not None
    assert parsed.from_seq >= 3
