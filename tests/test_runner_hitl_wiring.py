"""Runner wiring: the autonomy preset a run mode picks actually reaches the loop.

The presets, the failure ladder and the disk counter are declared in
``loom.agent.policy``; ``SessionRunnerService._run_agent`` is the one place
that binds them to a drive. A unit test of the presets cannot see that wiring
regress — explore mapped to smart, a ladder never passed to the loop, a counter
never handed to the network tools, or the download half of the counter reset by
every resume — so these tests drive the real ``_run_agent`` and inspect what it
hands to ``run_agent_session`` and to ``NetworkTools``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from loom.agent.guardrails import DEFAULT_GUARDRAILS
from loom.agent.loop import AgentRun, AgentStop, LoopState
from loom.agent.policy import DiskBudget, PolicyAction
from loom.agent.tools.network import NetworkTools
from loom.corpus.models import payload_size
from loom.corpus.store import SqliteCorpusStore
from loom.server import runner_service
from loom.server.runner_service import (
    SessionRunnerService,
    _hitl_profile_of,
    _stored_download_bytes,
)
from loom.server.store import SessionStore
from tests.support.fake_step_runner import graph_config

#: A minimal valid claim: the corpus half of the disk counter sums the stored
#: payloads of the session's entities.
CLAIM = {
    "text": "Overexpression of OsNAC6 improves drought tolerance in rice.",
    "paper_id": "pmid:12345678",
    "locator": "p. 4, table 2",
    "quote": "OsNAC6 overexpression lines showed a 23% higher survival rate.",
}


class Harness:
    """One real service whose drive is stubbed at the loop and network seams.

    The loop itself is replaced by a scripted ``AgentRun``: the subject of
    these tests is the wiring in ``_run_agent``, not the loop (which has its
    own tests). Everything else — the registry, the policy, the transcript,
    the persistence — is the production path.
    """

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        **overrides: Any,
    ) -> None:
        self.config = graph_config(
            tmp_path,
            explore_requires_pipeline_approval=False,
            **overrides,
        )
        self.store = SessionStore(self.config.db_path)
        self.service = SessionRunnerService(self.store, self.config)
        #: The disk counter each drive handed to NetworkTools (None: no cap).
        self.handed: list[DiskBudget | None] = []
        #: The kwargs of the last run_agent_session call.
        self.loop_kwargs: dict[str, Any] = {}
        handed = self.handed

        class SpyNetworkTools(NetworkTools):
            def __init__(self, **kwargs: Any) -> None:
                super().__init__(**kwargs)
                handed.append(kwargs.get("disk_budget"))

        monkeypatch.setattr(runner_service, "NetworkTools", SpyNetworkTools)
        # The decider is built before the loop: it needs a provider key in
        # production and the loop is stubbed here, so a no-op decider is enough.
        monkeypatch.setattr(
            self.service,
            "_build_decider",
            lambda *args, **kwargs: lambda observations: None,
        )
        self._monkeypatch = monkeypatch

    def session(self, session_id: str, *, agent_mode: str = "explore") -> str:
        self.store.create_session(
            session_id,
            source="interactive",
            task_text="Поздоровайся",
            agent_mode=agent_mode,
        )
        return session_id

    def drive(self, session_id: str, *, charge: int = 0) -> Mapping[str, Any]:
        """Run one real drive; optionally charge a download before it ends.

        The charge is one-shot: the stub stays installed for a follow-up drive
        the service starts itself (``continue_session``), which must not charge
        again.
        """
        pending_charge = charge

        def fake_run_agent_session(**kwargs: Any) -> AgentRun:
            nonlocal pending_charge
            self.loop_kwargs = dict(kwargs)
            if pending_charge:
                budget = self.handed[-1]
                assert budget is not None
                budget.add_download(pending_charge)
                pending_charge = 0
            return AgentRun(
                stop=AgentStop.FINAL,
                reason="final",
                steps=1,
                final="ok",
                state=LoopState(steps=1),
            )

        self._monkeypatch.setattr(runner_service, "run_agent_session", fake_run_agent_session)
        self.service._run_agent(session_id)
        return self.loop_kwargs

    def close(self) -> None:
        self.service.shutdown()
        self.store.close()


#: A factory for harnesses the fixture closes after the test.
MakeHarness = Callable[..., Harness]


@pytest.fixture
def make_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[MakeHarness]:
    """Build harnesses on one tmp tree and close them afterwards.

    The suite runs in one process: a leaked SQLite connection or worker pool
    survives as a file descriptor, and a later subprocess test fails on a
    ``select()`` that cannot reach it.
    """
    created: list[Harness] = []

    def factory(**overrides: Any) -> Harness:
        harness = Harness(tmp_path, monkeypatch, **overrides)
        created.append(harness)
        return harness

    yield factory
    for harness in created:
        harness.close()


def test_a_malformed_disk_record_never_blocks_a_resume() -> None:
    """The durable counter is accounting: a corrupt value reads as zero."""
    assert _stored_download_bytes({}) == 0
    assert _stored_download_bytes({"disk": "nonsense"}) == 0
    assert _stored_download_bytes({"disk": {"download_bytes": "nonsense"}}) == 0
    assert _stored_download_bytes({"disk": {"download_bytes": -5}}) == 0
    assert _stored_download_bytes({"disk": {"download_bytes": 42}}) == 42


def test_the_run_mode_selects_the_preset() -> None:
    """The mapping Task 9 replaces with a session fact; until then it is code."""
    assert _hitl_profile_of("explore") == "free"
    assert _hitl_profile_of("manual") == "manual"
    assert _hitl_profile_of("auto") == "smart"
    # A mode the operator did not pick cannot widen the envelope.
    assert _hitl_profile_of("") == "smart"


def test_explore_reaches_the_loop_as_the_free_profile(
    make_harness: MakeHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The free shell is free only behind a working platform sandbox (spec §5);
    # the fallback without one is pinned in test_runner_hitl_profiles.
    monkeypatch.setattr(runner_service, "sandbox_available", lambda policy: True)
    harness = make_harness(agent_max_steps=10)
    session_id = harness.session("sess-wire-free", agent_mode="explore")

    loop = harness.drive(session_id)

    # The free ladder, not the default one: 6/12 instead of 2/4.
    assert loop["guardrails"] is not None
    assert loop["guardrails"].repeated_action.warn_at == 6
    assert loop["guardrails"].repeated_action.halt_at == 12
    assert loop["guardrails"] != DEFAULT_GUARDRAILS
    # Explore gets the wider step budget (×2) and no per-step pause.
    assert loop["budget"].max_steps == 20
    assert loop["pause_before"](LoopState(steps=1)) is False
    # Nothing in the workspace asks: the floors stay, the gate does not.
    registry = loop["registry"]
    assert loop["policy"].check(registry.get("bash"), {"command": "python train.py"}).action is (
        PolicyAction.ALLOW
    )
    assert loop["policy"].check(registry.get("download"), {"path": "in/x.fa"}).action is (
        PolicyAction.ALLOW
    )
    # The default Explore envelope does not gate run_plan; the operator's
    # LOOM_EXPLORE_REQUIRE_APPROVAL=true adds it back (see test_policy_profiles).
    plan_call = loop["policy"].check(
        registry.get("run_plan"), {"proposal": {"goal": "test", "steps": []}}
    )
    assert plan_call.action is PolicyAction.ALLOW
    hardline = loop["policy"].check(registry.get("bash"), {"command": "rm -rf /"})
    assert hardline.action is PolicyAction.DENY


def test_auto_reaches_the_loop_as_the_smart_profile(make_harness: MakeHarness) -> None:
    harness = make_harness(agent_max_steps=10)
    session_id = harness.session("sess-wire-smart", agent_mode="auto")

    loop = harness.drive(session_id)

    # The default ladder and the configured budget, not Explore's envelope.
    assert loop["guardrails"] == DEFAULT_GUARDRAILS
    assert loop["budget"].max_steps == 10
    assert loop["pause_before"](LoopState(steps=1)) is False
    registry = loop["registry"]
    assert loop["policy"].check(registry.get("bash"), {"command": "python train.py"}).action is (
        PolicyAction.ASK
    )
    # A download into the workspace is contained by the disk budget and the
    # sandbox, so Auto does not stop for it either.
    assert loop["policy"].check(registry.get("download"), {"path": "in/x.fa"}).action is (
        PolicyAction.ALLOW
    )
    assert loop["policy"].check(registry.get("bash"), {"command": "rm -rf /"}).action is (
        PolicyAction.DENY
    )


def test_manual_reaches_the_loop_as_the_manual_profile(make_harness: MakeHarness) -> None:
    harness = make_harness(agent_max_steps=10)
    session_id = harness.session("sess-wire-manual", agent_mode="manual")

    loop = harness.drive(session_id)

    # The legacy "step by step" mode is the preset that stops at every boundary.
    assert loop["guardrails"] == DEFAULT_GUARDRAILS
    assert loop["pause_before"](LoopState(steps=1)) is True


def test_the_disk_counter_reaches_the_network_tools(make_harness: MakeHarness) -> None:
    harness = make_harness(disk_budget_mb=64, download_limit_mb=8)
    session_id = harness.session("sess-wire-disk", agent_mode="explore")

    harness.drive(session_id)

    budget = harness.handed[-1]
    assert budget is not None
    assert budget.disk_budget_mb == 64
    assert budget.download_limit_mb == 8


def test_the_asking_profiles_carry_no_disk_counter(make_harness: MakeHarness) -> None:
    """Only Explore caps the session disk: smart/manual pay nothing."""
    harness = make_harness()

    for agent_mode in ("auto", "manual"):
        session_id = harness.session(f"sess-wire-nodisk-{agent_mode}", agent_mode=agent_mode)
        harness.drive(session_id)
        assert harness.handed[-1] is None, agent_mode


def test_persist_state_counts_the_corpus_half(make_harness: MakeHarness) -> None:
    """The corpus half is refreshed from the durable store at every boundary."""
    harness = make_harness()
    session_id = harness.session("sess-wire-corpus", agent_mode="explore")
    SqliteCorpusStore(harness.store).add_entity("claim", CLAIM, session_id=session_id)

    loop = harness.drive(session_id)
    loop["on_state"](LoopState(steps=2))

    entities = SqliteCorpusStore(harness.store).by_session(session_id)
    expected = sum(payload_size(entity.payload) for entity in entities)
    assert expected > 0
    budget = harness.handed[-1]
    assert budget is not None
    assert budget.corpus_bytes == expected


def test_the_download_counter_survives_a_resume(make_harness: MakeHarness) -> None:
    """A resumed drive continues the session's downloads (spec §5.2).

    ``_run_agent`` rebuilds the counter on every drive (question, approval,
    follow-up, restart). Without the durable half each resume handed the
    session a fresh ``download_limit_mb``.
    """
    first = make_harness(download_limit_mb=8)
    session_id = first.session("sess-wire-resume", agent_mode="explore")
    first.drive(session_id, charge=1234)

    stored = first.store.get_fact(session_id, "agent_state") or {}
    assert stored["disk"]["download_bytes"] == 1234

    # A restart: a new service over the same durable store re-drives the row.
    restarted = make_harness(download_limit_mb=8)
    restarted.drive(session_id)

    budget = restarted.handed[-1]
    assert budget is not None
    assert budget.download_bytes == 1234
    # The restored counter still bites: the session has what is left of the
    # limit, not a fresh allowance.
    limit = 8 * 1024 * 1024
    assert budget.refuse("download", limit - 1234) is None
    assert budget.refuse("download", limit - 1234 + 1) is not None


def test_a_follow_up_keeps_the_session_download_counter(make_harness: MakeHarness) -> None:
    """A follow-up is a new turn, not a new session: the counter stays.

    ``continue_session`` rewrites the durable state with fresh per-turn
    counters; the per-session disk counter must survive that rewrite.
    """
    harness = make_harness(download_limit_mb=8)
    session_id = harness.session("sess-wire-followup", agent_mode="explore")
    harness.drive(session_id, charge=2048)

    harness.service.continue_session(session_id, "А если иначе?")
    harness.service.wait(session_id, timeout=10)

    budget = harness.handed[-1]
    assert budget is not None
    assert budget.download_bytes == 2048
