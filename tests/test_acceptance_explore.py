"""Acceptance walkthrough of spec §14: the Loom Explore research ecosystem.

The plan's tasks 1-14 pin the pieces (corpus, topics, deep reading, notebooks,
autonomy profiles, HITL facts, the report, the SPA). This module walks the eight
acceptance criteria of ``docs/superpowers/specs/2026-11-09-loom-explore-ecosystem.md``
§14 as an operator would meet them, end to end and deterministically:

1. a research run makes **no forced approval** and ends in a report whose
   synthesis cites locators of five read sources;
2. after the session closes every source is in the topic corpus and every
   script is an artifact plus an ``Algorithm`` entity;
3. the next session on the same topic starts with the accumulated corpus in
   its prompt;
4. ``manual`` is gone from the UI and the HITL toggle works both ways
   mid-session;
5. hardline actions stay impossible and the approval gates outside the
   workspace still fire;
6. the evals run, the token contrast and the visual suite are wired and green;
7. the experiment's ``.ipynb`` (code + outputs) is in the session artifacts and
   opens as valid nbformat 4, as JupyterLab would read it;
8. the trust chip reads «Авторитетно» / «Без вердикта» and the run copy never
   says «Explore».

No provider key and no socket: the loop's model is a scripted ``invoke``
stand-in and the network transport answers from fixtures. The notebook really
runs in the sandbox, the corpus really commits, the API is the production app.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import nbformat
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from loom.agent.policy import PolicyAction, hitl_profile
from loom.agent.tools.base import ToolRegistry
from loom.agent.tools.files import WorkspaceFiles
from loom.agent.tools.network import NetworkTools
from loom.agent.tools.run_tool import CliTools
from loom.agent.tools.shell import ShellTools
from loom.core.config import LoomConfig
from loom.corpus.store import SqliteCorpusStore
from loom.corpus.topics import create_topic, set_session_topic, topic_corpus
from loom.provenance.artifacts import LocalStore
from loom.server import runner_service
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore

REPO_ROOT = Path(__file__).resolve().parents[1]
WEBAPP = REPO_ROOT / "webapp"
MODE_SOURCE = WEBAPP / "src" / "lib" / "mode.ts"
COMPOSER_SOURCE = WEBAPP / "src" / "components" / "Composer.tsx"
CLIENT_SOURCE = WEBAPP / "src" / "api" / "client.ts"
TYPES_SOURCE = WEBAPP / "src" / "api" / "types.ts"
API_DOC = REPO_ROOT / "docs" / "api.md"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "regression.yml"
EVALS_README = REPO_ROOT / "evals" / "README.md"

#: Five sources with the locator each claim is read at (spec §14 criterion 1).
PAPERS: tuple[tuple[str, str, str, str], ...] = (
    (
        "PMC2000001",
        "31729706",
        "section:Methods#p1",
        "We sequenced 30 million reads per sample.",
    ),
    (
        "PMC2000002",
        "31729707",
        "section:Methods#p2",
        "Libraries were prepared with polyA selection.",
    ),
    (
        "PMC2000003",
        "31729708",
        "section:Methods#p3",
        "Reads were aligned to the IRGSP-1.0 reference.",
    ),
    (
        "PMC2000004",
        "31729709",
        "section:Results#p1",
        "412 genes were differentially expressed.",
    ),
    (
        "PMC2000005",
        "31729710",
        "section:Discussion#p1",
        "Drought tolerance tracks with root suberin deposition.",
    ),
)

JATS = b"""<?xml version="1.0"?>
<article>
  <front><article-meta><title-group>
    <article-title>Rice drought RNA-seq</article-title>
  </title-group></article-meta></front>
  <body>
    <sec><title>Methods</title>
      <p>We sequenced 30 million reads per sample.</p>
      <p>Libraries were prepared with polyA selection.</p>
      <p>Reads were aligned to the IRGSP-1.0 reference.</p>
    </sec>
    <sec><title>Results</title>
      <p>412 genes were differentially expressed.</p>
    </sec>
    <sec><title>Discussion</title>
      <p>Drought tolerance tracks with root suberin deposition.</p>
    </sec>
  </body>
</article>"""

NOTEBOOK = "experiments/drought_review.ipynb"
NOTEBOOK_CODE = """\
import statistics

counts = [412, 388, 450, 401, 430]
print("differential genes:", statistics.mean(counts))
"""


class FakeTransport:
    """Answer every request from one fixture; record what was asked (no network)."""

    def __init__(self, routes: Mapping[str, bytes]) -> None:
        self.routes = dict(routes)
        self.calls: list[tuple[str, str, bytes | None]] = []

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str = "",
    ) -> bytes:
        self.calls.append((method, url, body))
        for fragment, payload in self.routes.items():
            if fragment in url:
                return payload
        raise RuntimeError(f"no fixture for {url}")


#: The corpus entity id a ``corpus_add`` result must report for the next call
#: (a claim cites the paper it was read from, so the model needs that id).
ENTITY_ID = re.compile(r"\b[0-9a-f]{32}\b")


class ScriptedModel:
    """The ``bind_tools``/``invoke`` surface of a chat model with scripted replies.

    A reply is either a settled message or a callable that reads the
    conversation so far: a real model links a claim to the paper id its
    previous ``corpus_add`` returned, and the scripted one does the same.
    """

    def __init__(self, replies: list[AIMessage | Callable[[Any], AIMessage]]) -> None:
        self._replies = list(replies)

    def bind_tools(self, tools: Any) -> ScriptedModel:
        # A real model plans with the tools it is offered: without a corpus
        # tool the scripted one does not declare calls it cannot make, and the
        # corpus assertions (not a stalled drive) report the broken write path.
        if "corpus_add" not in {str(tool["name"]) for tool in tools}:
            self._replies = [reply for reply in self._replies if not _corpus_add(reply)]
        return self

    def invoke(self, messages: Any, **kwargs: Any) -> AIMessage:
        reply = self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]
        return reply(messages) if callable(reply) else reply


def _call(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    """One assistant turn that asks for exactly one tool call."""
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _paper_payload(pmc: str, pmid: str, quote: str) -> dict[str, Any]:
    return {
        "title": f"Drought response {pmid}",
        "authors": ["Smith J"],
        "year": 2024,
        "abstract": quote,
        "pmid": pmid,
        "pmcid": pmc,
        "source": "europepmc",
    }


def _corpus_add(reply: AIMessage | Callable[[Any], AIMessage]) -> bool:
    """Whether one scripted reply declares the agent's corpus write."""
    if callable(reply):
        return bool(getattr(reply, "corpus_add", False))
    return any(call.get("name") == "corpus_add" for call in reply.tool_calls)


def _claim_step(index: int, locator: str, quote: str) -> Callable[[Any], AIMessage]:
    """Attach the claim to the paper the preceding ``corpus_add`` stored."""

    def reply(messages: Any) -> AIMessage:
        text = str(getattr(messages[-1], "content", "") or "") if messages else ""
        found = ENTITY_ID.search(text)
        assert found is not None, (
            "corpus_add reported no entity id, so the claim cannot cite its paper"
            f" (is the Explore corpus_add tool registered?): {text!r}"
        )
        return _call(
            "corpus_add",
            {
                "kind": "claim",
                "payload": {
                    "text": quote,
                    "paper_id": found.group(0),
                    "locator": locator,
                    "quote": quote,
                },
            },
            f"claim{index}",
        )

    reply.corpus_add = True  # type: ignore[attr-defined]
    return reply


def _research_script() -> list[AIMessage | Callable[[Any], AIMessage]]:
    """Read five sources through the agent's corpus tool, run the experiment.

    The corpus is written by the loop, not by the fixture: every ``corpus_add``
    below is a tool call the session dispatcher executes, so a broken agent
    write path fails the acceptance walk instead of being papered over.
    """
    replies: list[AIMessage | Callable[[Any], AIMessage]] = []
    for i, (pmc, pmid, locator, quote) in enumerate(PAPERS, start=1):
        replies.append(
            _call("literature", {"action": "read", "identifier": pmc, "locator": locator}, f"c{i}")
        )
        replies.append(
            _call(
                "corpus_add",
                {"kind": "paper", "payload": _paper_payload(pmc, pmid, quote)},
                f"p{i}",
            )
        )
        replies.append(_claim_step(i, locator, quote))
    for index in range(1, 6):
        replies.append(
            _call(
                "corpus_add",
                {
                    "kind": "hypothesis",
                    "payload": {
                        "text": f"H{index}: суберин корня меняет водный баланс при засухе",
                        "status": "open",
                    },
                },
                f"h{index}",
            )
        )
    replies += [
        _call(
            "notebook_create",
            {"path": NOTEBOOK, "title": "Drought review counts"},
            "nb-create",
        ),
        _call(
            "notebook_edit",
            {"path": NOTEBOOK, "op": "add", "source": NOTEBOOK_CODE, "cell_type": "code"},
            "nb-edit",
        ),
        _call("notebook_run", {"path": NOTEBOOK}, "nb-run"),
        AIMessage(
            content=(
                "Синтез: суберин корня связан с засухоустойчивостью [C1][C2][C3][C4][C5]. "
                "Гипотезы H1-H5 открыты. Эксперимент: experiments/drought_review.ipynb."
            )
        ),
    ]
    return replies


@dataclass
class ResearchRun:
    """One closed research session, its topic and everything it left behind."""

    config: LoomConfig
    store: SessionStore
    service: SessionRunnerService
    transport: FakeTransport
    session_id: str
    topic_id: str
    task_prompt: str = ""


def _make_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: list[AIMessage | Callable[[Any], AIMessage]],
) -> ResearchRun:
    """Create the store, the service and the topic; the caller drives the loop."""
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
        agent_mode="explore",
        agent_max_steps=40,
        explore_requires_pipeline_approval=False,
    )
    store = SessionStore(config.db_path)
    transport = FakeTransport({"fullTextXML": JATS})

    class FixtureNetworkTools(NetworkTools):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(transport=transport, **kwargs)

    monkeypatch.setattr(runner_service, "NetworkTools", FixtureNetworkTools)
    monkeypatch.setattr("loom.llm.factory.get_llm", lambda **kwargs: ScriptedModel(script))
    service = SessionRunnerService(store, config)
    store.create_session(
        "s1",
        source="interactive",
        task_text="Литературный обзор засухоустойчивости риса",
        mode="explore",
        agent_mode="explore",
    )
    topic = create_topic(store, "Засухоустойчивость риса", "Что известно о суберине корня?")
    set_session_topic(store, "s1", topic.id)
    return ResearchRun(
        config=config,
        store=store,
        service=service,
        transport=transport,
        session_id="s1",
        topic_id=topic.id,
    )


@pytest.fixture(scope="module")
def research_run(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ResearchRun]:
    """One real Explore drive: five reads, a notebook experiment, a closed session.

    The drive is shared by the criteria that read its durable traces; each test
    then asserts one property instead of paying for another 30-second sandbox
    boot. ``monkeypatch`` cannot cross a module boundary, so the seam is patched
    through an explicit context that closes with the fixture.
    """
    tmp_path = tmp_path_factory.mktemp("explore-acceptance")
    with pytest.MonkeyPatch.context() as monkeypatch:
        run = _make_run(tmp_path, monkeypatch, _research_script())
        run.task_prompt = _drive(run)
        try:
            yield run
        finally:
            run.service.shutdown()
            run.store.close()


def _drive(run: ResearchRun) -> str:
    """Drive one session and return the task prompt the decider was built with."""
    captured: dict[str, str] = {}
    original = run.service._build_decider

    def spy(session_id: str, task: str, registry: Any, **kwargs: Any) -> Any:
        captured["task"] = task
        return original(session_id, task, registry, **kwargs)

    run.service._build_decider = spy  # type: ignore[method-assign]
    run.service._run_agent(run.session_id)
    return captured.get("task", "")


def _report_text(config: LoomConfig, session_id: str) -> str:
    """The research report of the session, from the API the SPA reads."""
    client = TestClient(create_app(config))
    response = client.get(f"/sessions/{session_id}/report/research")
    assert response.status_code == 200, response.text
    content_type = response.headers.get("content-type", "")
    payload: Any = response.json() if "json" in content_type else None
    if isinstance(payload, str):
        return payload
    if isinstance(payload, Mapping):
        for key in ("report", "markdown", "text", "content"):
            value = payload.get(key)
            if isinstance(value, str):
                return value
        return json.dumps(payload, ensure_ascii=False)
    return response.text


def _kind(entities: list[Any], kind: str) -> list[Any]:
    return [entity for entity in entities if entity.kind == kind]


# ---------------------------------------------------------------------------
# Criterion 1: no forced approvals, a report citing five locators
# ---------------------------------------------------------------------------


def test_criterion_1_the_research_run_never_asks_for_an_approval(
    research_run: ResearchRun,
) -> None:
    """The free profile contains the run: no gate, no pause, no pending question."""
    run = research_run
    session = run.store.get_session(run.session_id)

    assert session is not None and session["status"] == "done", session
    assert run.store.get_pending(run.session_id) is None
    assert not [
        event for event in run.store.get_events(run.session_id) if event["kind"] == "hitl_pending"
    ]
    # No step of the run was an approval request: the journal only ever
    # records what ran, and a gate would have stopped the drive before "final".
    actions = [row["action"] for row in run.store.decisions(run.session_id)]
    assert "final" in actions
    assert "ask" not in actions
    # The five reads really went through the fixture transport, not the network.
    assert len([call for call in run.transport.calls if "fullTextXML" in call[1]]) == 5


def test_criterion_1_the_report_cites_five_sources_by_locator(research_run: ResearchRun) -> None:
    """Every synthesis marker resolves to a paper, a locator and its quote."""
    report = _report_text(research_run.config, research_run.session_id)

    for index in range(1, 6):
        assert f"[C{index}]" in report, report
    for pmc, pmid, locator, quote in PAPERS:
        assert pmc in report or pmid in report, (pmc, report)
        assert locator in report, (locator, report)
        assert quote in report, (quote, report)
    # The §10 skeleton, in the report the operator receives.
    for section in ("Вопрос", "Что прочитано", "Синтез", "Гипотезы", "Эксперименты", "Алгоритмы"):
        assert section in report, (section, report)
    assert "Источники" in report, report


# ---------------------------------------------------------------------------
# Criterion 2: every source and every script survives the closed session
# ---------------------------------------------------------------------------


def test_criterion_2_every_source_and_script_is_durable(research_run: ResearchRun) -> None:
    """The topic corpus holds the sources; the notebook is an artifact + Algorithm.

    The corpus was written by the drive, not by this module: every
    ``corpus_add`` the scripted model declared was dispatched by the loop and
    succeeded, and nothing here calls the corpus service.
    """
    run = research_run
    calls = run.store.decisions(run.session_id)
    corpus_calls = [call for call in calls if call.get("tool") == "corpus_add"]
    assert len(corpus_calls) == 15, [call.get("tool") for call in calls]
    assert all(call.get("outcome") == "ok" for call in corpus_calls), corpus_calls

    entities = topic_corpus(SqliteCorpusStore(run.store), run.store, run.topic_id)
    papers = _kind(entities, "paper")
    claims = _kind(entities, "claim")
    algorithms = _kind(entities, "algorithm")
    notes = _kind(entities, "experiment_note")

    # Each attachment carries the drive's session; the claims and the
    # notebook run are audited by the services the tools wrap.
    assert {entity.session_id for entity in entities} == {run.session_id}
    audit = [
        row
        for row in run.store.list_audit(limit=200, session_id=run.session_id)
        if row["action"] == "corpus.attach"
    ]
    assert len(audit) >= 5, audit

    assert len(papers) == 5
    assert len(claims) == 5
    assert len(_kind(entities, "hypothesis")) == 5
    assert len(algorithms) == 1
    assert len(notes) == 1

    # Each claim names the paper it came from and the locator it was read at.
    for claim in claims:
        assert claim.payload["paper_id"] in {paper.id for paper in papers}
        assert claim.payload["locator"]
        assert claim.payload["quote"]
    # The script is a durable artifact with the digest the corpus recorded.
    algorithm = algorithms[0]
    key = algorithm.payload["artifact_path"]
    assert key.endswith(".ipynb")
    data = LocalStore(run.config.artifact_root).read_bytes(key)
    assert algorithm.payload["sha256"] == hashlib.sha256(data).hexdigest()
    note = notes[0]
    assert note.payload["run_id"]
    assert note.payload["artifact_path"] == key


# ---------------------------------------------------------------------------
# Criterion 3: the next session starts with the accumulated corpus
# ---------------------------------------------------------------------------


def test_criterion_3_the_next_session_starts_with_the_topic_corpus(
    research_run: ResearchRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second session on the topic sees what the first one accumulated."""
    run = research_run
    run.store.create_session(
        "s2",
        source="interactive",
        task_text="Продолжи обзор: что ещё известно о суберине?",
        mode="explore",
        agent_mode="explore",
    )
    set_session_topic(run.store, "s2", run.topic_id)
    captured: dict[str, str] = {}
    original = run.service._build_decider

    def spy(session_id: str, task: str, registry: Any, **kwargs: Any) -> Any:
        if session_id == "s2":
            captured["task"] = task
        return original(session_id, task, registry, **kwargs)

    monkeypatch.setattr(run.service, "_build_decider", spy)
    run.service._run_agent("s2")

    second = run.store.get_session("s2")
    assert second is not None and second["status"] == "done", second
    prompt = captured.get("task", "")
    assert "Накоплено по теме" in prompt, prompt
    # The accumulated entities, not just the task text: a hypothesis of the
    # first session reaches the second one's prompt.
    assert "суберин" in prompt, prompt


# ---------------------------------------------------------------------------
# Criterion 4: manual is gone from the UI, the HITL toggle works both ways
# ---------------------------------------------------------------------------


def _hitl_profile_value(payload: Any) -> str | None:
    """The hitl profile a session payload exposes, wherever the shape puts it."""
    if isinstance(payload, Mapping):
        value = payload.get("hitl_profile")
        if isinstance(value, str):
            return value
        if isinstance(value, Mapping):
            for key in ("profile", "name"):
                nested = value.get(key)
                if isinstance(nested, str):
                    return nested
        for nested in payload.values():
            found = _hitl_profile_value(nested)
            if found is not None:
                return found
    if isinstance(payload, list):
        for item in payload:
            found = _hitl_profile_value(item)
            if found is not None:
                return found
    return None


def _hitl_of(client: TestClient, session_id: str) -> str | None:
    """The profile from the session detail, falling back to its durable fact."""
    detail = client.get(f"/sessions/{session_id}")
    if detail.status_code == 200:
        found = _hitl_profile_value(detail.json())
        if found is not None:
            return found
    facts = client.get(f"/sessions/{session_id}/facts")
    if facts.status_code == 200:
        return _hitl_profile_value(facts.json().get("facts"))
    return None


def test_criterion_4_the_hitl_toggle_works_both_ways_mid_session(tmp_path: Path) -> None:
    """PATCH /sessions/{id}/hitl flips smart -> manual -> smart on a live session."""
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path / "runs"))
    client = TestClient(create_app(config))
    created = client.post("/sessions", json={"task_text": "помоги с обзором", "agent_mode": "auto"})
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]

    to_manual = client.patch(f"/sessions/{session_id}/hitl", json={"profile": "manual"})
    assert to_manual.status_code in (200, 204), to_manual.text
    assert _hitl_of(client, session_id) == "manual"

    to_smart = client.patch(f"/sessions/{session_id}/hitl", json={"profile": "smart"})
    assert to_smart.status_code in (200, 204), to_smart.text
    assert _hitl_of(client, session_id) == "smart"

    # An Explore session runs the free profile: its toggle is not offered.
    explore = client.post("/sessions", json={"task_text": "исследуй", "agent_mode": "explore"})
    assert explore.status_code == 201, explore.text
    explore_id = explore.json()["session_id"]
    rejected = client.patch(f"/sessions/{explore_id}/hitl", json={"profile": "manual"})
    assert rejected.status_code == 400, rejected.text


def test_criterion_4_the_ui_has_no_manual_mode() -> None:
    """The SPA's run modes no longer include manual; the toggle replaces it."""
    mode_source = MODE_SOURCE.read_text(encoding="utf-8")
    agent_modes = re.search(r"AGENT_MODES[^=]*=\s*\[([^\]]*)\]", mode_source)
    assert agent_modes is not None, mode_source
    assert "manual" not in agent_modes.group(1)

    composer = COMPOSER_SOURCE.read_text(encoding="utf-8")
    assert "hitl" in composer.lower()
    client = CLIENT_SOURCE.read_text(encoding="utf-8")
    assert "/hitl" in client
    types = TYPES_SOURCE.read_text(encoding="utf-8")
    assert "hitl_profile" in types


def test_criterion_4_the_api_documents_the_manual_deprecation() -> None:
    """The guide states the alias and the toggle endpoint, so a client can migrate."""
    doc = API_DOC.read_text(encoding="utf-8")
    assert "/hitl" in doc
    assert "manual" in doc
    assert "deprecat" in doc.lower() or "устарел" in doc.lower() or "alias" in doc.lower()


# ---------------------------------------------------------------------------
# Criterion 5: hardline stays impossible, the gates outside the workspace fire
# ---------------------------------------------------------------------------


def _session_registry(workspace: Path) -> ToolRegistry:
    """The production tool specs whose gates criterion 5 exercises."""
    registry = ToolRegistry()
    WorkspaceFiles(workspace).register(registry)
    ShellTools(workspace=workspace).register(registry)
    CliTools(workspace=workspace).register(registry)
    NetworkTools(cache_dir=workspace / "cache", workspace=workspace).register(registry)
    return registry


def test_criterion_5_hardline_actions_stay_impossible(tmp_path: Path) -> None:
    """No profile can approve the hardline floor, and an escape is a hard deny."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    registry = _session_registry(workspace)
    policy = hitl_profile("free").policy(workspace=workspace)

    wipe = policy.check(registry.get("bash"), {"command": "rm -rf /"})
    assert wipe.action is PolicyAction.DENY
    assert wipe.risk == "high"

    outside = policy.check(registry.get("write_file"), {"path": "/etc/passwd", "content": "root:x"})
    assert outside.action is PolicyAction.DENY
    escape = policy.check(registry.get("write_file"), {"path": "../escape.txt", "content": "x"})
    assert escape.action is PolicyAction.DENY

    denied_glob = hitl_profile("free").policy(workspace=workspace, deny_globs=("*.pem",))
    assert (
        denied_glob.check(registry.get("write_file"), {"path": "key.pem", "content": "x"}).action
        is PolicyAction.DENY
    )


def test_criterion_5_the_gates_outside_the_workspace_still_fire(tmp_path: Path) -> None:
    """Auto runs inside the sandbox; the floors and the workspace bound stay.

    Containment replaced the per-effect prompts: a shell command and a
    download into the workspace are the work a human asked for, so they run.
    What still fires is everything outside that envelope -- the hardline
    floor, the deny-globs, the workspace bound and the sandbox refusal.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    registry = _session_registry(workspace)
    smart = hitl_profile("smart").policy(workspace=workspace)

    assert (
        smart.check(registry.get("bash"), {"command": "python train.py"}).action
        is PolicyAction.ALLOW
    )
    assert (
        smart.check(registry.get("download"), {"path": "in/genome.fa"}).action is PolicyAction.ALLOW
    )
    # Inside the workspace a write is the agent's own business.
    assert (
        smart.check(registry.get("write_file"), {"path": "notes.md", "content": "x"}).action
        is PolicyAction.ALLOW
    )
    # Outside it, nothing is free: the floor and the workspace bound decide.
    assert smart.check(registry.get("bash"), {"command": "rm -rf /"}).action is PolicyAction.DENY
    assert (
        smart.check(registry.get("write_file"), {"path": "/etc/passwd"}).action is PolicyAction.DENY
    )
    # Without a platform sandbox the same preset falls back to asking.
    unsandboxed = hitl_profile("smart").policy(workspace=workspace, sandbox_available=False)
    assert (
        unsandboxed.check(registry.get("bash"), {"command": "python train.py"}).action
        is PolicyAction.ASK
    )
    # run_tool starts any binary, but never a path and never a missing tool.
    cli = CliTools(workspace=workspace)
    refused = cli.run_tool({"tool": "/bin/sh", "args": ["-c", "id"]})
    assert not refused.ok
    assert refused.error_code == "tool_not_allowed"


# ---------------------------------------------------------------------------
# Criterion 6: evals, contrast and the visual suite are wired and green
# ---------------------------------------------------------------------------


def test_criterion_6_the_evals_and_the_webapp_checks_are_wired() -> None:
    """The verification set of §14 criterion 6 runs in CI and locally."""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "pytest evals" in workflow
    assert "npm run check:contrast" in workflow
    assert "npx playwright test --ignore-snapshots" in workflow

    readme = EVALS_README.read_text(encoding="utf-8")
    assert "test_explore_scenario.py" in readme


def test_criterion_6_the_token_contrast_passes() -> None:
    """The committed token pairs still clear WCAG AA (the script CI runs)."""
    node = shutil.which("node")
    if node is None:  # pragma: no cover - the webapp job always has node
        pytest.skip("node is not installed: the webapp CI job runs this check")
    result = subprocess.run(
        [node, str(WEBAPP / "scripts" / "check-contrast.mjs")],
        cwd=WEBAPP,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# ---------------------------------------------------------------------------
# Criterion 7: the experiment notebook opens in JupyterLab unchanged
# ---------------------------------------------------------------------------


def test_criterion_7_the_notebook_artifact_is_valid_nbformat(research_run: ResearchRun) -> None:
    """The .ipynb in the artifacts carries the code and its outputs, nbformat 4."""
    run = research_run
    entities = topic_corpus(SqliteCorpusStore(run.store), run.store, run.topic_id)
    algorithm = _kind(entities, "algorithm")[0]
    data = LocalStore(run.config.artifact_root).read_bytes(algorithm.payload["artifact_path"])

    notebook = nbformat.reads(data.decode("utf-8"), as_version=4)
    nbformat.validate(notebook)
    assert notebook.nbformat == 4
    code = [cell for cell in notebook.cells if cell.cell_type == "code"]
    assert code, "the artifact carries no code cell"
    assert "differential genes" in code[0].source
    outputs = [output for cell in code for output in cell.get("outputs") or ()]
    assert outputs, "the executed notebook lost its outputs"
    stdout = " ".join(
        str(output.get("text", "")) for output in outputs if output.get("output_type") == "stream"
    )
    assert "differential genes" in stdout


# ---------------------------------------------------------------------------
# Criterion 8: the trust chip speaks of trust, not of Explore
# ---------------------------------------------------------------------------


def _mode_table(source: str, name: str) -> dict[str, str]:
    """Parse one ``Record<RunMode, string>`` table out of ``mode.ts``."""
    match = re.search(rf"\b{name}\b[^=]*=\s*\{{(.*?)\}}", source, re.DOTALL)
    assert match is not None, f"{name} not found"
    pairs = re.findall(r'(\w+)\s*:\s*"([^"]*)"', match.group(1))
    return dict(pairs)


#: Files that render the run trust chip (mode label, mode row, sidebar chip).
#: The ecosystem name «Explore» stays only where the research mode is offered
#: (the welcome chooser and the Explore home), never in this copy.
CHIP_SURFACES = (
    "components/Header.tsx",
    "components/Sidebar.tsx",
    "components/InspectorPanel.tsx",
    "views/InboxView.tsx",
    "views/ReportView.tsx",
)


def test_criterion_8_the_trust_chip_reads_authoritative_or_no_verdict() -> None:
    """The run labels and hints are trust terms; the run copy drops Explore."""
    source = MODE_SOURCE.read_text(encoding="utf-8")

    labels = _mode_table(source, "MODE_LABEL")
    full = _mode_table(source, "MODE_FULL_LABEL")
    hints = _mode_table(source, "MODE_HINT")

    assert labels["reproduce"] == "Авторитетно"
    assert labels["explore"] == "Без вердикта"
    assert "Авторитетно" in full["reproduce"]
    assert "Без вердикта" in full["explore"]
    for hint in hints.values():
        assert "explore" not in hint.lower(), hint
    # The run copy of the trust tables never names the ecosystem.
    for name in ("MODE_LABEL", "MODE_FULL_LABEL", "MODE_HINT"):
        assert "Explore" not in " ".join(_mode_table(source, name).values()), name


def test_criterion_8_no_run_copy_says_explore() -> None:
    """Every surface that renders the trust chip speaks the new terms."""
    offenders = [
        name
        for name in CHIP_SURFACES
        if "Explore" in _rendered_copy((WEBAPP / "src" / name).read_text(encoding="utf-8"))
    ]
    assert offenders == []


def _rendered_copy(source: str) -> str:
    """Source with comments stripped: comments describe history, not copy."""
    without_blocks = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
    return re.sub(r"//[^\n]*", "", without_blocks)
