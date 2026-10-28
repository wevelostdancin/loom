"""Assistant contracts: schema normalization and HTTP persistence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

import loom.server.api as api_module
from loom.assistant import AssistantError, design_experiment, normalize_design
from loom.assistant.service import interpret_biology
from loom.core.config import LoomConfig
from loom.server.api import create_app
from loom.server.runner_service import RunResult, SessionRunnerService
from tests.conftest import FakeLLM

DESIGN = {
    "summary": "Compare salt-stressed and control rice with three biological replicates.",
    "hypothesis": "Salt stress changes expression of ion transporters.",
    "design_type": "controlled comparison",
    "groups": [
        {"name": "control", "role": "control", "n": 3, "notes": "mock-treated"},
        {"name": "salt", "role": "treatment", "n": 3, "notes": "200 mM NaCl"},
    ],
    "contrasts": ["salt_vs_control"],
    "controls": ["same genotype, same harvest time"],
    "sample_size_rationale": "3 replicates is a pilot assumption, not a power calculation.",
    "sequencing_depth": "20M reads/sample (assumption for a small plant genome).",
    "randomization": "randomize tray position",
    "confounders": ["tray position"],
    "pipeline": "rnaseq-de-rice",
    "parameters": {"contrast": "salt_vs_control"},
    "risks": ["low replication"],
    "caveats": ["no power calculation"],
}

BIOLOGY = {
    "summary": "Salt treatment is associated with ion-transport changes.",
    "key_findings": [
        {
            "finding": "Ion transporters are up-regulated",
            "evidence": "overlap_de_genes=0.9",
            "confidence": "medium",
        }
    ],
    "biological_mechanisms": ["osmotic stress response (hypothesis)"],
    "pathways": [],
    "caveats": ["pathway enrichment was not measured"],
    "next_experiments": ["qPCR validation"],
}


def _fake_runner(request, config, *, run_id, work_dir, resume) -> RunResult:
    return RunResult(run_id=run_id, work_dir=work_dir, exit_code=0)


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_SOURCE", "OpenAI")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path / "runs"))
    app = create_app(config)
    app.state.service = SessionRunnerService(
        app.state.store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
        runner_fn=_fake_runner,
    )
    test_client = TestClient(app)
    yield test_client
    app.state.store.close()


def test_normalize_design_coerces_llm_shapes() -> None:
    result = normalize_design(DESIGN)
    assert result["groups"][0]["n"] == 3
    assert result["contrasts"] == ["salt_vs_control"]
    assert result["pipeline"] == "rnaseq-de-rice"


def test_design_and_interpretation_use_strict_json() -> None:
    llm = FakeLLM([AIMessage(content=json.dumps(DESIGN)), AIMessage(content=json.dumps(BIOLOGY))])
    design = design_experiment(llm, task="Design a salt experiment")
    assert design["hypothesis"].startswith("Salt stress")

    biology = interpret_biology(
        llm,
        task="Interpret",
        pipeline_name="rnaseq-de-rice",
        verdict={"verdict": "reproduced"},
        results_context="# report",
    )
    assert biology["key_findings"][0]["confidence"] == "medium"


def test_invalid_llm_output_raises() -> None:
    llm = FakeLLM([AIMessage(content="not json")])
    with pytest.raises(AssistantError):
        design_experiment(llm, task="Design")


def test_standalone_design_is_persisted(client: TestClient) -> None:
    app = client.app
    app.state.assistant_llm = FakeLLM([AIMessage(content=json.dumps(DESIGN))])

    response = client.post("/assistant/design", json={"task_text": "Design a salt experiment"})
    assert response.status_code == 201
    body = response.json()
    assert body["kind"] == "design"
    assert body["content"]["hypothesis"] == DESIGN["hypothesis"]
    assert body["session_id"] is None

    fetched = client.get(f"/assistant/{body['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["content"]["pipeline"] == "rnaseq-de-rice"
    assert any(row["action"] == "assistant.design" for row in app.state.store.list_audit(limit=10))


def test_session_biology_uses_report_and_attaches_artifact(client: TestClient) -> None:
    app = client.app
    session_id = client.post("/sessions", json={"task_text": "Interpret rice RNA-seq"}).json()[
        "session_id"
    ]
    report = app.state.artifacts.put_bytes(session_id, "report.md", b"# Report\n")
    app.state.store.add_artifact(session_id, "report", report)
    app.state.store.save_verdict(session_id, "reproduced", "{}", 0)
    app.state.assistant_llm = FakeLLM([AIMessage(content=json.dumps(BIOLOGY))])

    response = client.post(
        f"/sessions/{session_id}/assistant/biology", json={"question": "What does this mean?"}
    )
    assert response.status_code == 201
    body = response.json()
    assert body["kind"] == "biology"
    assert body["session_id"] == session_id
    assert body["content"]["caveats"] == ["pathway enrichment was not measured"]

    listing = client.get(f"/sessions/{session_id}/assistant").json()
    assert listing["items"][0]["kind"] == "biology"
    assert any(row["kind"] == "biology" for row in app.state.store.get_artifacts(session_id))


def test_biology_requires_a_report(client: TestClient) -> None:
    session_id = client.post("/sessions", json={"task_text": "too early"}).json()["session_id"]
    response = client.post(f"/sessions/{session_id}/assistant/biology", json={})
    assert response.status_code == 409
