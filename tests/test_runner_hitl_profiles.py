"""HITL profiles in session facts: the manual preset and the Explore preset.

Spec §3.2 (the Auto HITL toggle lives in session facts), §5.4 (the presets) and
§5.5 (the Explore prompt no longer stages the run) of
``docs/superpowers/specs/2026-11-09-loom-explore-ecosystem.md``.

``agent_mode`` is the run mode (``auto``/``explore``); ``manual`` is Auto plus
the ``manual`` HITL preset, stored in the ``hitl_profile`` fact. These tests pin
the new value on the way out, the mid-session toggle and the free Explore
envelope.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from loom.agent.guardrails import FREE_GUARDRAILS
from loom.agent.loop import AgentRun, AgentStop, LoopState
from loom.agent.transcript import (
    CORPUS_SUMMARY_PREFIX,
    TranscriptEntry,
    TranscriptStore,
    validate,
)
from loom.corpus.models import Algorithm
from loom.corpus.service import attach_algorithm
from loom.corpus.topics import create_topic, get_topic, list_topics, set_session_topic
from loom.server import agent_driver, runner_service
from loom.server.api import create_app
from loom.server.runner_service import (
    SessionRunnerService,
    _agent_mode_of,
    hitl_profile_name,
)
from loom.server.store import SessionStore
from tests.support.fake_step_runner import graph_config


def make_store(tmp_path: Path) -> SessionStore:
    """A store on a tmp database (the config lives in the tmp tree)."""
    config = graph_config(tmp_path)
    return SessionStore(config.db_path)


class Harness:
    """One real service whose loop seam is stubbed, plus the HTTP app on top.

    The subject is the runner/API wiring: the session fact, the preset the
    drive builds and the step boundary. The loop has its own tests.
    """

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> None:
        self.config = graph_config(
            tmp_path,
            explore_requires_pipeline_approval=False,
            **overrides,
        )
        self.store = SessionStore(self.config.db_path)
        self.service = SessionRunnerService(self.store, self.config)
        self.app = create_app(self.config, service=self.service)
        self.client = TestClient(self.app)
        #: The task text the drive assembled and the kwargs it handed the loop.
        self.captured: dict[str, Any] = {}
        self._monkeypatch = monkeypatch

    def session(self, session_id: str, *, agent_mode: str = "auto") -> str:
        self.store.create_session(
            session_id,
            source="test",
            task_text="Поздоровайся",
            agent_mode=agent_mode,
        )
        return session_id

    def drive(self, session_id: str, *, stop: AgentStop = AgentStop.FINAL) -> dict[str, Any]:
        """Run one real drive with the loop replaced by a scripted final answer.

        ``stop`` selects how the scripted loop ends: the default closes the
        session, ``PAUSED`` parks it for the human like a per-step preset.
        """
        captured = self.captured

        def build_decider(target: str, task: str, registry: Any, **kwargs: Any) -> Any:
            captured["task"] = task
            return lambda observations: None

        def fake_run_agent_session(**kwargs: Any) -> AgentRun:
            captured.update(kwargs)
            return AgentRun(
                stop=stop,
                reason=stop.value,
                steps=1,
                final="ok" if stop is AgentStop.FINAL else None,
                state=LoopState(steps=1),
            )

        self._monkeypatch.setattr(self.service, "_build_decider", build_decider)
        self._monkeypatch.setattr(agent_driver, "run_agent_session", fake_run_agent_session)
        self.service._run_agent(session_id)
        return captured

    def close(self) -> None:
        self.service.shutdown()
        self.app.state.store.close()
        self.store.close()


#: A factory for harnesses the fixture closes after the test.
MakeHarness = Any


@pytest.fixture
def make_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[MakeHarness]:
    """Build harnesses on one tmp tree and close every store afterwards."""
    created: list[Harness] = []

    def factory(**overrides: Any) -> Harness:
        harness = Harness(tmp_path, monkeypatch, **overrides)
        created.append(harness)
        return harness

    yield factory
    for harness in created:
        harness.close()


def test_responses_expose_new_hitl_profile_value(tmp_path: Path) -> None:
    """A session response carries ``agent_mode: auto`` and the new preset value."""
    config = graph_config(tmp_path)
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    app = create_app(config, service=service)
    client = TestClient(app)
    try:
        created = client.post("/sessions", json={"task_text": "Поздоровайся", "agent_mode": "auto"})
        assert created.status_code == 201
        session_id = created.json()["session_id"]
        switched = client.patch(f"/sessions/{session_id}/hitl", json={"profile": "manual"})
        assert switched.status_code == 200

        detail = client.get(f"/sessions/{session_id}").json()["session"]
        assert detail["agent_mode"] == "auto"
        assert detail["hitl_profile"] == "manual"

        listed = client.get("/sessions").json()["items"]
        row = next(item for item in listed if item["session_id"] == session_id)
        assert row["agent_mode"] == "auto"
        assert row["hitl_profile"] == "manual"
    finally:
        service.shutdown()
        app.state.store.close()
        store.close()


def test_hitl_toggle_mid_session_applies_next_step(make_harness: MakeHarness) -> None:
    """PATCH writes the fact now; the running drive pauses from the next step."""
    harness = make_harness(agent_max_steps=5)
    session_id = harness.session("toggle", agent_mode="auto")
    pause_before = harness.drive(session_id)["pause_before"]

    # The default Auto preset is smart: no per-step pause.
    assert pause_before(LoopState(steps=2)) is False

    response = harness.client.patch(f"/sessions/{session_id}/hitl", json={"profile": "manual"})
    assert response.status_code == 200
    assert response.json() == {
        "session_id": session_id,
        "agent_mode": "auto",
        "hitl_profile": "manual",
    }
    assert harness.store.get_fact(session_id, "hitl_profile") == {"profile": "manual"}
    # The same drive (its callback) now stops at the next boundary.
    assert pause_before(LoopState(steps=2)) is True

    response = harness.client.patch(f"/sessions/{session_id}/hitl", json={"profile": "smart"})
    assert response.status_code == 200
    assert pause_before(LoopState(steps=2)) is False


def test_explore_session_uses_free_profile_and_rejects_toggle(
    make_harness: MakeHarness,
) -> None:
    """Explore runs the free preset and the toggle is refused for it."""
    harness = make_harness(agent_max_steps=5)
    session_id = harness.session("explore", agent_mode="explore")

    loop = harness.drive(session_id)

    assert loop["guardrails"].repeated_action.warn_at == FREE_GUARDRAILS.repeated_action.warn_at
    assert loop["guardrails"].repeated_action.halt_at == FREE_GUARDRAILS.repeated_action.halt_at
    assert loop["budget"].max_steps == 10  # the free profile doubles 5
    assert loop["policy"].ask_effects == frozenset()
    assert loop["policy"].ask_tools == frozenset()
    assert loop["pause_before"](LoopState(steps=1)) is False

    detail = harness.client.get(f"/sessions/{session_id}").json()["session"]
    assert detail["agent_mode"] == "explore"
    assert detail["hitl_profile"] == "free"

    response = harness.client.patch(f"/sessions/{session_id}/hitl", json={"profile": "manual"})
    assert response.status_code == 400
    assert "free" in response.json()["detail"]
    assert harness.store.get_fact(session_id, "hitl_profile") is None


def test_explore_probes_the_platform_sandbox_before_free_shell(
    make_harness: MakeHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec §5: without sandbox-exec/bwrap Explore does not run shell unattended.

    The runner probes the wrapper the shell tools will use and hands the verdict
    to the profile; the free preset then drops ``shell_mode="on"`` for the
    operator's approval instead of an unwrapped host process.
    """
    harness = make_harness()
    monkeypatch.setattr(agent_driver, "sandbox_available", lambda policy: False)
    no_sandbox = harness.drive(harness.session("no-sandbox", agent_mode="explore"))["policy"]

    assert no_sandbox.shell_mode == "ask"
    assert no_sandbox.sandbox_available is False
    assert no_sandbox.ask_effects == frozenset()

    monkeypatch.setattr(agent_driver, "sandbox_available", lambda policy: True)
    sandboxed = harness.drive(harness.session("sandboxed", agent_mode="explore"))["policy"]

    assert sandboxed.shell_mode == "on"
    assert sandboxed.sandbox_available is True


def test_explore_prompt_has_no_stage_directives(make_harness: MakeHarness) -> None:
    """§5.5: the assembled task no longer stages Explore; the system prompt frees it."""
    harness = make_harness()
    session_id = harness.session("prompt", agent_mode="explore")

    task = harness.drive(session_id)["task"]

    assert "Режим Explore" not in task
    assert "сначала исследуй" not in task
    assert "предложи план и задай вопросы" not in task
    assert "run_plan выполнится только после подтверждения оператора" not in task

    # Containment, not permission: the prompt says the sandbox is the boundary.
    assert "не спрашивай разрешения на обычную работу" in runner_service._AGENT_SYSTEM_PROMPT
    # Parallel tool calls are advertised: the loop runs them as a batch.
    assert "НЕСКОЛЬКО независимых инструментов" in runner_service._AGENT_SYSTEM_PROMPT
    # The research tools stay declared.
    assert "run_tool" in runner_service._AGENT_SYSTEM_PROMPT
    assert "env_info" in runner_service._AGENT_SYSTEM_PROMPT
    assert "corpus_add" in runner_service._AGENT_SYSTEM_PROMPT
    # Explore adds the research cycle on top of the same tool protocol.
    assert "Режим исследования" in runner_service._EXPLORE_SYSTEM_PROMPT
    assert "гипотез" in runner_service._EXPLORE_SYSTEM_PROMPT


def test_legacy_manual_session_reads_without_migration(tmp_path: Path) -> None:
    """A pre-toggle row (column ``manual``) keeps its preset without a rewrite."""
    store = make_store(tmp_path)
    try:
        store.create_session("legacy", source="test", agent_mode="auto")
        # Simulate the pre-Task-9 database: the mode lived in the column and no
        # hitl_profile fact existed yet.
        with store.write_transaction() as conn:
            conn.execute("UPDATE sessions SET agent_mode = 'manual' WHERE session_id = 'legacy'")

        row = store.get_session("legacy")
        assert row is not None
        assert row["agent_mode"] == "manual"
        assert _agent_mode_of(row) == "auto"
        assert hitl_profile_name(store, "legacy", row) == "manual"
        # Reading resolves the alias; it never migrates the row or writes a fact.
        assert store.get_fact("legacy", "hitl_profile") is None
    finally:
        store.close()


def _attach_script(harness: Harness, session_id: str, name: str = "qc_script") -> None:
    """Attach one Algorithm to the session, as a research step would."""
    attach_algorithm(
        harness.store,
        Algorithm(
            name=name,
            description="Adapter trimming with the measured thresholds.",
            session_id=session_id,
            artifact_path="runs/qc.py",
            sha256="a" * 64,
        ),
        session_id=session_id,
    )


def _seed_transcript(harness: Harness, session_id: str) -> None:
    """Give the session the provider transcript a real drive would have."""
    TranscriptStore(harness.store).append(
        session_id, TranscriptEntry(role="user", content="Поздоровайся")
    )


def _summaries(harness: Harness, session_id: str) -> list[dict[str, Any]]:
    return [
        event for event in harness.store.get_events(session_id) if event["kind"] == "corpus_summary"
    ]


def _audits(harness: Harness, session_id: str) -> list[dict[str, Any]]:
    return [
        row
        for row in harness.store.list_audit(session_id=session_id)
        if row["action"] == "corpus.summary"
    ]


def test_session_close_records_the_attachment_summary(
    make_harness: MakeHarness,
) -> None:
    """§8.4: the closing summary names what the session attached to the corpus."""
    harness = make_harness()
    session_id = harness.session("summary", agent_mode="auto")
    _attach_script(harness, session_id)
    _seed_transcript(harness, session_id)

    harness.drive(session_id)

    summaries = _summaries(harness, session_id)
    assert summaries, "the close did not record the attachment summary"
    payload = json.loads(summaries[-1]["payload"])
    text = payload["text"]
    assert "Итог сессии" in text
    assert "algorithm: 1" in text
    assert payload["entities"][0]["kind"] == "algorithm"

    audits = _audits(harness, session_id)
    assert audits and "algorithm: 1" in audits[0]["detail"]

    # "в transcript": the provider transcript ends with the summary, so the
    # model resuming this session reads what was fixed.
    rows = TranscriptStore(harness.store).load(session_id)
    assert rows[-1].content == f"{CORPUS_SUMMARY_PREFIX}{text}"


def test_the_summary_reaches_a_live_stream_before_done(
    make_harness: MakeHarness,
) -> None:
    """§8.4: the summary is published BEFORE the terminal frame, not after it.

    The SPA stops reading the SSE stream on ``done`` (``webapp/src/lib/sse.ts``
    finishes the connection there and the journal is not refetched), so a
    summary published after the terminal frame reaches only a client that
    reopens the session: the live one never renders it. The live queue below
    is exactly what the SSE generator reads, and the HTTP stream is the same
    journal in seq order.
    """
    harness = make_harness()
    session_id = harness.session("summary-live", agent_mode="auto")
    _attach_script(harness, session_id)
    _seed_transcript(harness, session_id)
    live = harness.service.events.subscribe(session_id)
    try:
        harness.drive(session_id)
    finally:
        harness.service.events.unsubscribe(session_id, live)

    live_kinds: list[str] = []
    while not live.empty():
        live_kinds.append(live.get_nowait().kind)
    assert "corpus_summary" in live_kinds, "the live stream never carried the summary"
    assert "done" in live_kinds
    assert live_kinds.index("corpus_summary") < live_kinds.index("done")

    # The endpoint replays the same order: the seq is assigned on publish.
    body = harness.client.get(f"/sessions/{session_id}/events").text
    stream_kinds = [
        line.removeprefix("event: ") for line in body.splitlines() if line.startswith("event: ")
    ]
    assert stream_kinds.count("corpus_summary") == 1
    assert stream_kinds.index("corpus_summary") < stream_kinds.index("done")


def test_the_summary_is_written_to_the_topic(make_harness: MakeHarness) -> None:
    """§8.4: the summary lands in the topic, not only in the session journal."""
    harness = make_harness()
    session_id = harness.session("summary-topic", agent_mode="auto")
    topic = create_topic(harness.store, "Адаптеры", "Какие адаптеры оставить?")
    set_session_topic(harness.store, session_id, topic.id)
    _attach_script(harness, session_id)
    _seed_transcript(harness, session_id)

    harness.drive(session_id)

    text = json.loads(_summaries(harness, session_id)[-1]["payload"])["text"]
    assert get_topic(harness.store, topic.id).summary == text
    assert [item["summary"] for item in list_topics(harness.store)] == [text]


def test_a_parked_stop_records_the_summary_once(make_harness: MakeHarness) -> None:
    """The waiting_hitl stop keeps the summary too, and does not repeat it."""
    harness = make_harness()
    session_id = harness.session("summary-parked", agent_mode="auto")
    _attach_script(harness, session_id)
    _seed_transcript(harness, session_id)

    harness.drive(session_id, stop=AgentStop.PAUSED)

    assert harness.store.get_session(session_id)["status"] == "waiting_hitl"
    text = json.loads(_summaries(harness, session_id)[-1]["payload"])["text"]
    assert "algorithm: 1" in text
    rows = TranscriptStore(harness.store).load(session_id)
    assert rows[-1].content == f"{CORPUS_SUMMARY_PREFIX}{text}"

    # A second stop at the same corpus state adds neither a journal line nor a
    # second transcript row: the summary is evidence, not per-step noise.
    harness.drive(session_id, stop=AgentStop.PAUSED)
    assert len(_summaries(harness, session_id)) == 1
    contents = [row.content for row in TranscriptStore(harness.store).load(session_id)]
    assert contents.count(f"{CORPUS_SUMMARY_PREFIX}{text}") == 1


def test_a_failed_close_records_the_attachment_summary(make_harness: MakeHarness) -> None:
    """§8.4: a failed drive closes with its summary, not without one."""
    harness = make_harness()
    session_id = harness.session("summary-failed-close", agent_mode="auto")
    _attach_script(harness, session_id)
    _seed_transcript(harness, session_id)
    harness.store.update_status(session_id, "running")

    harness.service._fail_session(session_id, RuntimeError("the sandbox died"))

    assert harness.store.get_session(session_id)["status"] == "failed"
    text = json.loads(_summaries(harness, session_id)[-1]["payload"])["text"]
    assert "algorithm: 1" in text
    assert _audits(harness, session_id)
    rows = TranscriptStore(harness.store).load(session_id)
    assert rows[-1].content == f"{CORPUS_SUMMARY_PREFIX}{text}"


def test_a_cancelled_close_records_the_attachment_summary(make_harness: MakeHarness) -> None:
    """The cancelled branch of the same terminal keeps the summary as well."""
    harness = make_harness()
    session_id = harness.session("summary-cancelled", agent_mode="auto")
    _attach_script(harness, session_id)
    _seed_transcript(harness, session_id)
    harness.service._cancelled.add(session_id)

    harness.service._fail_session(session_id, RuntimeError("cancelled by the operator"))

    assert harness.store.get_session(session_id)["status"] == "cancelled"
    text = json.loads(_summaries(harness, session_id)[-1]["payload"])["text"]
    assert "algorithm: 1" in text
    assert TranscriptStore(harness.store).load(session_id)[-1].content == (
        f"{CORPUS_SUMMARY_PREFIX}{text}"
    )


def test_a_summary_never_breaks_an_unanswered_transcript(make_harness: MakeHarness) -> None:
    """The note waits for the answer: a provider rejects a turn inside a call."""
    harness = make_harness()
    session_id = harness.session("summary-pending", agent_mode="auto")
    _attach_script(harness, session_id)
    transcript = TranscriptStore(harness.store)
    transcript.append(session_id, TranscriptEntry(role="user", content="Поздоровайся"))
    transcript.append(
        session_id,
        TranscriptEntry(
            role="assistant",
            tool_calls=({"id": "call_1", "name": "read_file", "args": {}},),
        ),
    )

    harness.service._fail_session(session_id, RuntimeError("the provider died mid-call"))

    # The journal and the audit keep the summary; the transcript stays valid.
    assert _summaries(harness, session_id)
    rows = TranscriptStore(harness.store).load(session_id)
    assert rows[-1].role == "assistant"
    assert not any(row.content.startswith(CORPUS_SUMMARY_PREFIX) for row in rows)
    validate(rows, allow_pending=True)


def test_an_unreadable_corpus_is_an_explicit_journal_line(
    make_harness: MakeHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§8.4: what cannot be recorded says so instead of disappearing."""
    harness = make_harness()
    session_id = harness.session("summary-failed", agent_mode="auto")
    _seed_transcript(harness, session_id)

    class BrokenCorpus:
        def __init__(self, store: Any) -> None:
            pass

        def by_session(self, session_id: str) -> list[Any]:
            raise RuntimeError("corpus unavailable")

    monkeypatch.setattr(agent_driver, "SqliteCorpusStore", BrokenCorpus)

    harness.drive(session_id)

    text = json.loads(_summaries(harness, session_id)[-1]["payload"])["text"]
    assert "не удалось зафиксировать" in text
    assert _audits(harness, session_id)
    # The explicit line reaches the transcript too: a resumed model reads it.
    assert TranscriptStore(harness.store).load(session_id)[-1].content == (
        f"{CORPUS_SUMMARY_PREFIX}{text}"
    )


def test_an_unset_effect_list_keeps_the_manual_preset_gates(tmp_path: Path) -> None:
    """LOOM_AGENT_ASK_EFFECTS unset must not silently empty the manual gates.

    The driver used to pass an empty frozenset when the variable was unset,
    which overrode the preset's own shell/network set: the documented manual
    gate for a network call simply never asked.
    """
    from loom.agent.policy import HITL_PROFILES, ToolEffect
    from loom.server.agent_driver import configured_ask_effects

    config = graph_config(tmp_path)
    assert config.agent_ask_effects == ""
    assert configured_ask_effects(config, "manual") is None
    assert configured_ask_effects(config, "free") is None
    assert ToolEffect.NETWORK in HITL_PROFILES["manual"].ask_effects

    config.agent_ask_effects = "network"
    assert configured_ask_effects(config, "manual") == frozenset({ToolEffect.NETWORK})
