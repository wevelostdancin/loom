"""Deterministic provider-view compaction (Hermes pattern)."""

from __future__ import annotations

import json
from dataclasses import replace
from itertools import pairwise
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
from loom.agent.output import TRUNCATION_KEY, apply_output_budget
from loom.agent.tools.base import ToolResult
from loom.agent.transcript import TranscriptEntry, validate
from loom.core.config import LoomConfig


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


def _assert_alternating(view: list[TranscriptEntry]) -> None:
    """No two user (or two assistant) turns in a row: providers reject it."""
    for previous, current in pairwise(view):
        assert not (previous.role in ("user", "assistant") and current.role == previous.role), (
            f"two {current.role} turns in a row: {[entry.role for entry in view]}"
        )


def test_a_marker_drops_its_covered_range_and_keeps_the_system_prompt_intact() -> None:
    marker = TranscriptEntry(
        role="user",
        content=COMPACTION_PREFIX + '{"from_seq": 3, "to_seq": 6}\nsummary of the middle',
        seq=10,
    )

    view = provider_view([*_history(), marker])

    # The covered range is gone, the head and the tail stay.
    assert [entry.seq for entry in view] == [1, 2, 7, 8, 9]
    # The system prompt is byte-identical: a compaction must never invalidate
    # the provider prefix cache (the whole prefix is matched from byte zero).
    assert view[0].content == "system prompt"
    # The summary rides in the user turn it would have preceded: a standalone
    # synthetic turn there would put two user turns in a row.
    assert view[1].role == "user"
    assert "summary of the middle" in view[1].content
    _assert_alternating(view)


def test_a_second_compaction_re_summarises_the_first_summary() -> None:
    """The earlier summary is the only copy of its range: it must survive."""
    history: list[TranscriptEntry] = [
        TranscriptEntry(role="system", content="system prompt", seq=1),
        TranscriptEntry(role="user", content="task", seq=2),
        TranscriptEntry(role="assistant", content="ok", seq=3),
    ]
    seq = 4
    for turn in range(60):
        history.append(TranscriptEntry(role="user", content=f"u{turn} " + "x" * 400, seq=seq))
        seq += 1
        history.append(TranscriptEntry(role="assistant", content=f"a{turn} " + "y" * 400, seq=seq))
        seq += 1

    first = compact(
        history, summarizer=lambda text: "SUM1", max_tokens=2_000, tail_tokens=500, prune_chars=0
    )
    assert first is not None
    history.append(first)

    # The session keeps growing after the first compaction, which is the
    # situation the second marker has to summarise.
    for turn in range(60, 120):
        history.append(TranscriptEntry(role="user", content=f"u{turn} " + "x" * 400, seq=seq))
        seq += 1
        history.append(TranscriptEntry(role="assistant", content=f"a{turn} " + "y" * 400, seq=seq))
        seq += 1

    seen: list[str] = []

    def capture(text: str) -> str:
        seen.append(text)
        return "SUM2"

    second = compact(history, summarizer=capture, max_tokens=2_000, tail_tokens=500, prune_chars=0)

    assert second is not None
    # The summariser input starts at the previous summary, not after it:
    # otherwise the first range is covered by a marker whose text is gone.
    assert seen and "SUM1" in seen[0]
    assert parse_marker(second) is not None


def test_tool_results_are_pruned_only_in_the_view() -> None:
    history = _history()
    # read_file is pinned (the model asked for that exact content), so this row
    # answers a different tool to exercise the prune path.
    history[4] = replace(
        history[4],
        tool_calls=({"id": "call_2", "name": "grep", "args": {"pattern": "ACGT"}},),
    )

    view = provider_view(history, prune_chars=100)

    tool = next(entry for entry in view if entry.seq == 6)
    assert len(tool.content) < len(history[5].content)
    assert "chars pruned" in tool.content
    # The cut lands on a line boundary: every kept line is whole.
    body = tool.content.rsplit("\n... [", 1)[0]
    assert all(line in {"@read", "ACGT@read", "ACGT"} for line in body.splitlines())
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


def test_estimate_tokens_does_not_under_count_cyrillic() -> None:
    """Cyrillic tokenizes denser than English: chars/4 would under-count it."""
    latin = [TranscriptEntry(role="user", content="a" * 400, seq=1)]
    cyrillic = [TranscriptEntry(role="user", content="ж" * 400, seq=1)]
    mixed = [TranscriptEntry(role="user", content="a" * 200 + "ж" * 200, seq=1)]

    # The Latin rate is pinned: without this the test passes for any rate.
    assert estimate_tokens(latin) == 100
    # Two characters per token, not four.
    assert estimate_tokens(cyrillic) == 200
    # Mixed text sits between the two rates.
    assert estimate_tokens(latin) < estimate_tokens(mixed) < estimate_tokens(cyrillic)


def test_a_zero_tail_budget_does_not_crash_compaction() -> None:
    """tail_tokens=0 is allowed by config: the window must clamp, not raise."""
    history = _history()

    marker = compact(
        history, summarizer=lambda text: "SUM", max_tokens=10, tail_tokens=0, prune_chars=0
    )

    # Either a safe window exists or compaction refuses; neither may raise.
    assert marker is None or parse_marker(marker) is not None


# -- valid-boundary pruning and the read_file escape hatch -------------------


def test_a_budgeted_json_preview_survives_the_prune_as_valid_json() -> None:
    """The provider view must never turn a JSON preview back into a cut string."""
    records = [{"id": index, "gene": f"Os{index:05d}"} for index in range(1_000)]
    result = apply_output_budget(
        ToolResult(ok=True, output=json.dumps(records)),
        "dump",
        spill=lambda tool, body: ".loom/observations/dump-abc.txt",
        default_chars=12_000,
    )
    history = [
        TranscriptEntry(role="system", content="system prompt", seq=1),
        TranscriptEntry(role="user", content="task", seq=2),
        TranscriptEntry(
            role="assistant",
            content="",
            seq=3,
            tool_calls=({"id": "call_1", "name": "dump", "args": {}},),
        ),
        TranscriptEntry(
            role="tool",
            content=f"dump: {result.observation}",
            tool_call_id="call_1",
            seq=4,
        ),
    ]

    view = provider_view(history, prune_chars=2_000)

    row = next(entry for entry in view if entry.seq == 4)
    assert len(row.content) <= 2_000
    body = row.content.split("dump: ", 1)[1].split("\n[full output: ", 1)[0]
    parsed = json.loads(body)
    assert isinstance(parsed, list)
    assert parsed[-1][TRUNCATION_KEY]["dropped"] > 0
    # The reference to the untruncated artifact survives the prune.
    assert ".loom/observations/dump-abc.txt" in row.content


def test_a_pruned_read_file_row_is_left_untouched() -> None:
    """The escape hatch: the model explicitly asked for this exact content."""
    content = "line of a spill artifact\n" * 2_000
    assert len(content) > 20_000
    history = [
        TranscriptEntry(role="system", content="system prompt", seq=1),
        TranscriptEntry(role="user", content="task", seq=2),
        TranscriptEntry(
            role="assistant",
            content="",
            seq=3,
            tool_calls=({"id": "call_1", "name": "read_file", "args": {"path": "x"}},),
        ),
        TranscriptEntry(role="tool", content=content, tool_call_id="call_1", seq=4),
    ]

    view = provider_view(history, prune_chars=100)

    row = next(entry for entry in view if entry.seq == 4)
    assert row.content == content


def test_a_pathological_legacy_row_is_still_bounded() -> None:
    """A row written before the result budget existed is cut, but stays JSON."""
    content = json.dumps([{"id": index, "blob": "x" * 100} for index in range(10_000)])
    assert len(content) > 1_000_000
    history = [
        TranscriptEntry(role="system", content="system prompt", seq=1),
        TranscriptEntry(role="user", content="task", seq=2),
        TranscriptEntry(role="tool", content=content, tool_call_id="legacy", seq=3),
    ]

    view = provider_view(history, prune_chars=2_000)

    row = next(entry for entry in view if entry.seq == 3)
    assert len(row.content) <= 2_000
    parsed = json.loads(row.content)
    assert isinstance(parsed, list)
    assert parsed[-1][TRUNCATION_KEY]["dropped"] > 0


def test_the_prune_limit_is_a_safety_net_not_a_second_budget(monkeypatch) -> None:
    monkeypatch.delenv("LOOM_AGENT_PRUNE_TOOL_CHARS", raising=False)
    # The per-result budget (12_000) spills first; the prune only has to catch a
    # pathological or legacy row, so its default sits above the read_file cap.
    assert LoomConfig().agent_prune_tool_chars == 20_000
