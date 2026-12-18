"""Runner wiring: the autonomy preset a session uses actually reaches the loop.

The presets and the failure ladder are declared in ``loom.agent.policy``;
``SessionRunnerService._run_agent`` is the one place that binds them to a drive.
A unit test of the presets cannot see that wiring regress — a ladder never passed
to the loop or a preset never selected — so these tests drive the real
``_run_agent`` and inspect what it hands to ``run_agent_session``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from loom.agent.guardrails import DEFAULT_GUARDRAILS
from loom.agent.loop import AgentRun, AgentStop, LoopState
from loom.agent.policy import PolicyAction
from loom.server import agent_driver
from loom.server.runner_service import SessionRunnerService
from loom.store import SessionStore
from tests.support.fake_step_runner import graph_config


class Harness:
    """One real service whose drive is stubbed at the loop seam.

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
        self.config = graph_config(tmp_path, **overrides)
        self.store = SessionStore(self.config.db_path)
        self.service = SessionRunnerService(self.store, self.config)
        #: The kwargs of the last run_agent_session call.
        self.loop_kwargs: dict[str, Any] = {}
        # The decider is built before the loop: it needs a provider key in
        # production and the loop is stubbed here, so a no-op decider is enough.
        monkeypatch.setattr(
            self.service,
            "_build_decider",
            lambda *args, **kwargs: lambda observations: None,
        )
        self._monkeypatch = monkeypatch

    def session(self, session_id: str) -> str:
        self.store.create_session(
            session_id,
            source="interactive",
            task_text="Поздоровайся",
        )
        return session_id

    def drive(self, session_id: str) -> Mapping[str, Any]:
        """Run one real drive; return the kwargs handed to the loop."""

        def fake_run_agent_session(**kwargs: Any) -> AgentRun:
            self.loop_kwargs = dict(kwargs)
            return AgentRun(
                stop=AgentStop.FINAL,
                reason="final",
                steps=1,
                final="ok",
                state=LoopState(steps=1),
            )

        self._monkeypatch.setattr(agent_driver, "run_agent_session", fake_run_agent_session)
        self.service._run_agent(session_id)
        return self.loop_kwargs

    def close(self) -> None:
        self.service.shutdown()
        self.store.close()


#: A factory for harnesses the fixture closes after the test.
MakeHarness = Callable[..., Harness]


@pytest.fixture
def make_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[MakeHarness]:
    """Build harnesses on one tmp tree and close them afterwards."""
    created: list[Harness] = []

    def factory(**overrides: Any) -> Harness:
        harness = Harness(tmp_path, monkeypatch, **overrides)
        created.append(harness)
        return harness

    yield factory
    for harness in created:
        harness.close()


def test_the_smart_profile_reaches_the_loop(make_harness: MakeHarness) -> None:
    harness = make_harness(agent_max_steps=10)
    session_id = harness.session("sess-wire-smart")

    loop = harness.drive(session_id)

    assert loop["guardrails"] == DEFAULT_GUARDRAILS
    assert loop["budget"].max_steps == 10
    assert loop["pause_before"](LoopState(steps=1)) is False
    registry = loop["registry"]
    assert loop["policy"].check(registry.get("bash"), {"command": "python train.py"}).action is (
        PolicyAction.ASK
    )
    assert loop["policy"].check(registry.get("download"), {"path": "in/x.fa"}).action is (
        PolicyAction.ALLOW
    )
    assert loop["policy"].check(registry.get("bash"), {"command": "rm -rf /"}).action is (
        PolicyAction.DENY
    )


def test_the_manual_preset_reaches_the_loop(make_harness: MakeHarness) -> None:
    harness = make_harness(agent_max_steps=10)
    session_id = harness.session("sess-wire-manual")
    harness.store.set_fact(session_id, "hitl_profile", {"profile": "manual"})

    loop = harness.drive(session_id)

    assert loop["guardrails"] == DEFAULT_GUARDRAILS
    assert loop["pause_before"](LoopState(steps=1)) is True
