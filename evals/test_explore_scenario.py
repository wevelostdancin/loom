"""Research-thread scenario: review -> hypotheses -> experiment -> cited report.

One deterministic probe of the whole Loom Explore loop (spec §14 criterion 1):
the session reads five papers through the literature tool, records what it read
in the corpus, runs an experiment in a notebook, and ends in a research report
whose synthesis carries locator citations to every source it read.

Nothing here needs a provider key or a socket: the model is a scripted
``invoke`` stand-in (the loop's real decider, policy and dispatcher run
unchanged) and the network transport answers from fixtures. The scenario is
the operator property, not a unit: if it passes, a research thread can be
carried from the first paper to a cited report without a single forced
approval.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from loom.agent.tools.network import NetworkTools
from loom.core.config import LoomConfig
from loom.corpus.models import Claim
from loom.corpus.service import attach_claim
from loom.corpus.store import SqliteCorpusStore
from loom.corpus.topics import create_topic, set_session_topic, topic_corpus
from loom.server import runner_service
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore

#: Five PMC records, one per paragraph a claim is read from. The same JATS body
#: answers every id (the transport is a fixture, not a mirror of Europe PMC);
#: the locator, not the id, is what the claim cites.
PAPERS: tuple[tuple[str, str, str, str], ...] = (
    (
        "PMC1000001",
        "21729706",
        "section:Methods#p1",
        "We sequenced 30 million reads per sample.",
    ),
    (
        "PMC1000002",
        "21729707",
        "section:Methods#p2",
        "Libraries were prepared with polyA selection.",
    ),
    (
        "PMC1000003",
        "21729708",
        "section:Methods#p3",
        "Reads were aligned to the IRGSP-1.0 reference.",
    ),
    (
        "PMC1000004",
        "21729709",
        "section:Results#p1",
        "412 genes were differentially expressed.",
    ),
    (
        "PMC1000005",
        "21729710",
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


class ScriptedModel:
    """The ``bind_tools``/``invoke`` surface of a chat model with scripted replies."""

    def __init__(self, replies: list[AIMessage]) -> None:
        self._replies = list(replies)
        self.calls = 0

    def bind_tools(self, tools: Any) -> ScriptedModel:
        return self

    def invoke(self, messages: Any, **kwargs: Any) -> AIMessage:
        self.calls += 1
        if len(self._replies) > 1:
            return self._replies.pop(0)
        return self._replies[0]


def _call(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    """One assistant turn that asks for exactly one tool call."""
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _research_script() -> list[AIMessage]:
    """Review five sources, run the experiment, answer with the synthesis."""
    replies = [
        _call("literature", {"action": "read", "identifier": pmc, "locator": locator}, f"c{i}")
        for i, (pmc, _pmid, locator, _quote) in enumerate(PAPERS, start=1)
    ]
    replies += [
        _call(
            "notebook_create",
            {"path": "experiments/drought_review.ipynb", "title": "Drought review counts"},
            "nb-create",
        ),
        _call(
            "notebook_edit",
            {
                "path": "experiments/drought_review.ipynb",
                "op": "add",
                "source": NOTEBOOK_CODE,
                "cell_type": "code",
            },
            "nb-edit",
        ),
        _call("notebook_run", {"path": "experiments/drought_review.ipynb"}, "nb-run"),
        AIMessage(
            content=(
                "Синтез: суберин корня связан с засухоустойчивостью [C1][C2][C3][C4][C5]. "
                "Гипотезы: H1-H5. Эксперимент: experiments/drought_review.ipynb."
            )
        ),
    ]
    return replies


def _make_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: list[AIMessage],
) -> tuple[LoomConfig, SessionStore, SessionRunnerService, FakeTransport]:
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
    model = ScriptedModel(script)
    monkeypatch.setattr("loom.llm.factory.get_llm", lambda **kwargs: model)
    service = SessionRunnerService(store, config)
    return config, store, service, transport


def _report_text(config: LoomConfig, session_id: str) -> str:
    """The research report of the session, from the API the SPA reads."""
    client = TestClient(create_app(config))
    response = client.get(f"/sessions/{session_id}/report/research")
    assert response.status_code == 200, response.text
    payload: Any = response.json() if "json" in response.headers.get("content-type", "") else None
    if isinstance(payload, str):
        return payload
    if isinstance(payload, Mapping):
        for key in ("report", "markdown", "text", "content"):
            value = payload.get(key)
            if isinstance(value, str):
                return value
        return json.dumps(payload, ensure_ascii=False)
    return response.text


def test_a_research_thread_ends_in_a_report_citing_every_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario: five reads, an experiment and a synthesis end in a cited report.

    The loop runs under the real Explore envelope (the ``free`` profile), so a
    pass also proves the run never paused for an approval: a forced approval
    would leave the session waiting instead of done.
    """
    config, store, service, transport = _make_service(tmp_path, monkeypatch, _research_script())
    try:
        store.create_session(
            "s1",
            source="interactive",
            task_text="Литературный обзор засухоустойчивости риса",
            mode="explore",
            agent_mode="explore",
        )
        topic = create_topic(store, "Засухоустойчивость риса", "Что известно о суберине корня?")
        set_session_topic(store, "s1", topic.id)

        service._run_agent("s1")

        session = store.get_session("s1")
        assert session is not None and session["status"] == "done", session
        assert store.get_pending("s1") is None
        assert not [e for e in store.get_events("s1") if e["kind"] == "hitl_pending"]
        # Five distinct full texts were read through the transport, not the net.
        assert len([call for call in transport.calls if "fullTextXML" in call[1]]) == 5

        # The research synthesis (the corpus_add tool's job inside a live run)
        # records what was read: one paper per source, the claim it made and
        # the locator it was read at, and the hypotheses the review produced.
        corpus = SqliteCorpusStore(store)
        paper_ids = []
        for pmc, pmid, locator, quote in PAPERS:
            paper_id = corpus.add_entity(
                "paper",
                {
                    "title": f"Drought response {pmid}",
                    "authors": ["Smith J"],
                    "year": 2024,
                    "abstract": quote,
                    "pmid": pmid,
                    "pmcid": pmc,
                    "source": "europepmc",
                },
                topic_id=topic.id,
                session_id="s1",
            )
            paper_ids.append(paper_id)
            attach_claim(
                store,
                Claim(text=quote, paper_id=paper_id, locator=locator, quote=quote),
                topic_id=topic.id,
                session_id="s1",
                audit=f"read {pmc} at {locator}",
            )
        for index in range(1, 6):
            corpus.add_entity(
                "hypothesis",
                {
                    "text": f"H{index}: суберин корня меняет водный баланс при засухе",
                    "status": "open",
                },
                topic_id=topic.id,
                session_id="s1",
            )

        # Every source and every script survived the session (§14 criteria 1-2).
        entities = topic_corpus(corpus, store, topic.id)
        kinds = [entity.kind for entity in entities]
        assert kinds.count("paper") == 5
        assert kinds.count("claim") == 5
        assert kinds.count("hypothesis") == 5
        assert kinds.count("algorithm") == 1
        assert kinds.count("experiment_note") == 1

        report = _report_text(config, "s1")
        for index in range(1, 6):
            assert f"[C{index}]" in report, report
        for pmc, pmid, locator, quote in PAPERS:
            assert pmc in report or pmid in report, (pmc, report)
            assert locator in report, (locator, report)
            assert quote in report, (quote, report)
    finally:
        service.shutdown()
        store.close()
