"""Tests for WP5 provenance: verdicts (§12), RO-Crate ETL (§14), report, artifacts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from loom.core.config import LoomConfig
from loom.provenance.agent_facts import AgentFacts
from loom.provenance.artifacts import LocalStore
from loom.provenance.etl import build_crate, save_crate
from loom.provenance.report import (
    generate_report,
    render_agent_report,
    render_interpretation_report,
)
from loom.provenance.verdict import (
    Verdict,
    compute_verdict,
    metrics_for,
    register_metric,
)
from loom.registry.enums import AnalysisType
from loom.runner.stream import TraceEvent
from loom.server.api import create_app

# --- fixtures -------------------------------------------------------------------

RNASEQ_THRESHOLDS = {"overlap_de_genes": 0.8, "log2fc_correlation": 0.9}

GT_MATCH = {
    "de_genes": ["Os01g1", "Os02g2", "Os03g3", "Os04g4", "Os05g5"],
    "log2fc": {"Os01g1": 2.0, "Os02g2": -1.0, "Os03g3": 0.5, "Os04g4": 1.5, "Os05g5": -2.5},
}
OUT_MATCH = {
    "de_genes": ["Os01g1", "Os02g2", "Os03g3", "Os04g4", "Os05g5"],
    "log2fc": {"Os01g1": 1.9, "Os02g2": -1.1, "Os03g3": 0.6, "Os04g4": 1.4, "Os05g5": -2.4},
}
OUT_MISMATCH = {
    "de_genes": ["Os01g1", "Os09g9"],
    "log2fc": {"Os01g1": -2.0, "Os09g9": 3.0},
}


def intervention(type_value: str) -> dict:
    """One WP4 intervention record (``Intervention.as_dict()`` shape, §2.6)."""
    return {
        "type": type_value,
        "strategy": "test_strategy",
        "before": {},
        "after": {},
        "timestamp": "2026-01-01T00:00:00+00:00",
    }


# --- verdict: all five outcomes (§12) ---------------------------------------------


class TestVerdictOutcomes:
    """The five §12 verdicts on synthetic ground truth/outputs."""

    def test_reproduced(self) -> None:
        result = compute_verdict(GT_MATCH, OUT_MATCH, RNASEQ_THRESHOLDS, [])
        assert result.verdict is Verdict.REPRODUCED
        assert all(metric.passed for metric in result.metrics)
        assert result.interventions_count == 0

    def test_reproduced_with_parametric_interventions(self) -> None:
        result = compute_verdict(
            GT_MATCH,
            OUT_MATCH,
            RNASEQ_THRESHOLDS,
            [intervention("parametric"), intervention("infrastructural")],
        )
        assert result.verdict is Verdict.REPRODUCED_WITH_INTERVENTIONS

    def test_infrastructural_and_cosmetic_do_not_lower(self) -> None:
        result = compute_verdict(
            GT_MATCH,
            OUT_MATCH,
            RNASEQ_THRESHOLDS,
            [intervention("infrastructural"), intervention("cosmetic")],
        )
        assert result.verdict is Verdict.REPRODUCED

    def test_structural_requires_human_confirmation(self) -> None:
        result = compute_verdict(
            GT_MATCH, OUT_MATCH, RNASEQ_THRESHOLDS, [intervention("structural")]
        )
        assert result.verdict is Verdict.REQUIRES_HUMAN_CONFIRMATION

    def test_not_reproduced_unexplained(self) -> None:
        result = compute_verdict(GT_MATCH, OUT_MISMATCH, RNASEQ_THRESHOLDS, [])
        assert result.verdict is Verdict.NOT_REPRODUCED_UNEXPLAINED
        assert result.explanation is None

    def test_not_reproduced_explained(self) -> None:
        result = compute_verdict(
            GT_MATCH,
            OUT_MISMATCH,
            RNASEQ_THRESHOLDS,
            [],
            explained="batch effect in the ground-truth run",
        )
        assert result.verdict is Verdict.NOT_REPRODUCED_EXPLAINED
        assert result.explanation == "batch effect in the ground-truth run"

    def test_unknown_intervention_type_is_conservative(self) -> None:
        result = compute_verdict(GT_MATCH, OUT_MATCH, RNASEQ_THRESHOLDS, [intervention("mystery")])
        assert result.verdict is Verdict.REQUIRES_HUMAN_CONFIRMATION

    def test_empty_ground_truth_rejected(self) -> None:
        with pytest.raises(ValueError, match="ground_truth"):
            compute_verdict({}, OUT_MATCH, RNASEQ_THRESHOLDS, [])


# --- placeholder metrics (§12) ------------------------------------------------------


class TestPlaceholderMetrics:
    """MVP metric behaviour: overlap, correlation, genus overlap."""

    def test_partial_overlap_fails_threshold(self) -> None:
        gt = {"de_genes": ["a", "b", "c", "d", "e"]}
        out = {"de_genes": ["a", "b", "c", "x"]}  # 3/5 = 0.6 < 0.8
        result = compute_verdict(gt, out, RNASEQ_THRESHOLDS, [])
        assert result.verdict is Verdict.NOT_REPRODUCED_UNEXPLAINED
        overlap = next(m for m in result.metrics if m.name == "overlap_de_genes")
        assert overlap.value == pytest.approx(0.6)
        assert not overlap.passed

    def test_string_ground_truth_is_split(self) -> None:
        # analysis.yaml ground_truth is dict[str, str] (§6.2) — comma-separated.
        result = compute_verdict(
            {"de_genes": "a, b, c, d, e"},
            {"de_genes": ["a", "b", "c", "d", "e"]},
            {"overlap_de_genes": 0.8},
            [],
        )
        assert result.verdict is Verdict.REPRODUCED

    def test_log2fc_correlation(self) -> None:
        metric = metrics_for(AnalysisType.RNASEQ_DE)[1]
        assert metric.name == "log2fc_correlation"
        gt = {"log2fc": {"g1": 1.0, "g2": -2.0, "g3": 0.5}}
        out = {"log2fc": {"g1": 2.0, "g2": -4.0, "g3": 1.0}}  # perfectly correlated
        assert metric.compute(gt, out) == pytest.approx(1.0)
        assert metric.compute(gt, {"log2fc": {"g1": 1.0}}) is None  # < 2 common genes

    def test_genus_overlap_16s(self) -> None:
        result = compute_verdict(
            {
                "taxa_genus": [
                    "Bacillus",
                    "Pseudomonas",
                    "Azospirillum",
                    "Rhizobium",
                    "Burkholderia",
                ]
            },
            {
                "taxa_genus": [
                    "Bacillus",
                    "Pseudomonas",
                    "Azospirillum",
                    "Rhizobium",
                    "Burkholderia",
                ]
            },
            {"overlap_taxa_genus": 0.8},
            [],
            analysis_type=AnalysisType.METAGENOMICS_16S,
        )
        assert result.verdict is Verdict.REPRODUCED

    def test_missing_threshold_skips_metric(self) -> None:
        result = compute_verdict(GT_MATCH, OUT_MATCH, {"overlap_de_genes": 0.8}, [])
        assert [metric.name for metric in result.metrics] == ["overlap_de_genes"]

    def test_custom_metric_registration(self) -> None:
        class DummyMetric:
            name = "dummy_metric"
            threshold_key = "dummy_threshold"

            def compute(self, ground_truth, outputs) -> float | None:
                return 1.0

        register_metric(DummyMetric(), (AnalysisType.RNASEQ_DE,))
        result = compute_verdict(GT_MATCH, OUT_MATCH, {"dummy_threshold": 0.5}, [])
        assert any(metric.name == "dummy_metric" and metric.passed for metric in result.metrics)


# --- RO-Crate ETL (§14) ---------------------------------------------------------------


class TestRocrateEtl:
    """Trace → RO-Crate mapping (§14.1) and round-trip (§14.2)."""

    def _trace_events(self) -> list[TraceEvent]:
        return [
            TraceEvent(
                process="FASTQC",
                tag="sample1",
                status="COMPLETED",
                percent_cpu=250.0,
                peak_rss=512.5,
                elapsed="00:02:10",
                raw="raw line",
            ),
            TraceEvent(
                process="DESEQ2",
                tag="",
                status="FAILED",
                percent_cpu=None,
                peak_rss=None,
                elapsed="",
                raw="raw line 2",
            ),
        ]

    def test_build_crate_mapping(self, tmp_path: Path) -> None:
        data_file = tmp_path / "de_genes.tsv"
        data_file.write_text("gene\tlog2fc\n", encoding="utf-8")
        interventions = [intervention("parametric")]
        crate = build_crate(
            "sess-1",
            self._trace_events(),
            params={"contrast": "stress_vs_control"},
            interventions=interventions,
            files=[data_file],
            containers={"FASTQC": "biocontainers/fastqc:0.11.9"},
            verdict="reproduced",
            thresholds=RNASEQ_THRESHOLDS,
        )
        graph = {entity["@id"]: entity for entity in crate["@graph"]}

        root = graph["./"]
        assert root["@type"] == "Dataset"
        assert root["hasPart"] == [{"@id": "data/de_genes.tsv"}]
        assert len(root["mentions"]) == 2
        assert root["instrument"] == ["#software-fastqc"]
        assert root["object"] == ["#param-contrast"]

        file_entity = graph["data/de_genes.tsv"]
        assert file_entity["@type"] == "File"
        assert len(file_entity["sha256"]) == 64

        actions = [graph[action_id] for action_id in root["mentions"]]
        assert all(action["@type"] == "CreateAction" for action in actions)
        assert actions[0]["name"] == "FASTQC"
        assert actions[0]["actionStatus"] == "CompletedActionStatus"
        assert actions[1]["actionStatus"] == "FailedActionStatus"
        metric_names = {prop["name"] for prop in actions[0]["additionalProperty"]}
        assert {"realtime", "peak_rss_mib", "percent_cpu"} <= metric_names

        software = graph["#software-fastqc"]
        assert software["@type"] == "SoftwareApplication"
        assert software["softwareVersion"] == "0.11.9"

        param = graph["#param-contrast"]
        assert param["@type"] == "PropertyValue"
        assert param["value"] == "stress_vs_control"

    def test_intervention_entity(self, tmp_path: Path) -> None:
        crate = build_crate("sess-1", [], interventions=[intervention("parametric")])
        graph = {entity["@id"]: entity for entity in crate["@graph"]}
        entity = graph["#intervention-0"]
        assert entity["@type"] == "Action"
        assert entity["intervention_type"] == "parametric"
        assert entity["name"] == "test_strategy"
        assert entity["endTime"] == "2026-01-01T00:00:00+00:00"

    def test_save_crate_sidecars(self, tmp_path: Path) -> None:
        crate = build_crate("sess-1", self._trace_events(), verdict="reproduced")
        interventions = [intervention("parametric")]
        dest = save_crate(
            crate,
            tmp_path / "crate",
            interventions=interventions,
            verdict="reproduced",
            thresholds=RNASEQ_THRESHOLDS,
        )
        metadata = json.loads((dest / "ro-crate-metadata.json").read_text(encoding="utf-8"))
        assert metadata["@context"] == crate["@context"]
        sidecar = json.loads((dest / "verdict.jsonld").read_text(encoding="utf-8"))
        assert sidecar == {"verdict": "reproduced", "thresholds": RNASEQ_THRESHOLDS}
        logged = json.loads((dest / "interventions.jsonld").read_text(encoding="utf-8"))
        assert logged == interventions

    def test_round_trip_with_rocrate(self, tmp_path: Path) -> None:
        """Round-trip validation with the optional rocrate package (§14.2)."""
        pytest.importorskip("rocrate")
        from loom.provenance.etl import validate_crate

        crate = build_crate("sess-1", self._trace_events(), verdict="reproduced")
        dest = save_crate(crate, tmp_path / "crate", verdict="reproduced")
        loaded = validate_crate(dest)
        graph = loaded.data["@graph"]
        assert any(entity["@id"] == "./" and entity["@type"] == "Dataset" for entity in graph)
        assert any(entity["@type"] == "CreateAction" for entity in graph)

    def test_validate_without_rocrate_raises_clear_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Missing optional package → actionable RuntimeError, not a crash (plan §2 WP5)."""
        import builtins
        import importlib
        import sys

        from loom.provenance.etl import validate_crate

        crate = build_crate("sess-1", [])
        dest = save_crate(crate, tmp_path / "crate")

        real_import = builtins.__import__

        def blocked_import(name, *args, **kwargs):
            if name == "rocrate" or name.startswith("rocrate."):
                raise ImportError("blocked in test")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", blocked_import)
        monkeypatch.delitem(sys.modules, "rocrate", raising=False)
        importlib.invalidate_caches()
        with pytest.raises(RuntimeError, match="loom\\[provenance\\]"):
            validate_crate(dest)


# --- report (plan §2 WP5) --------------------------------------------------------------


class TestReport:
    """Markdown report structure: verdict, metrics, interventions, cost, artifacts."""

    def test_report_sections(self) -> None:
        result = compute_verdict(
            GT_MATCH,
            OUT_MATCH,
            RNASEQ_THRESHOLDS,
            [intervention("parametric")],
        )
        report = generate_report(
            "sess-1",
            result,
            RNASEQ_THRESHOLDS,
            [intervention("parametric")],
            {"report": "runs/sess-1/report.md", "ro_crate": "runs/sess-1/ro-crate-metadata.json"},
            pipeline="rnaseq-de-rice",
            run_id="run-1",
        )
        assert report.startswith("# Loom session report")
        assert "reproduced_with_interventions" in report
        assert "| overlap_de_genes |" in report
        assert "| log2fc_correlation |" in report
        assert "test_strategy" in report
        assert "WP6" in report  # cost placeholder until WP6 lands
        assert "`report`: `runs/sess-1/report.md`" in report
        assert "`overlap_de_genes`: 0.8" in report  # thresholds section

    def test_report_na_metrics_and_no_interventions(self) -> None:
        result = compute_verdict(
            {"de_genes": ["a"]}, {}, RNASEQ_THRESHOLDS, [], explained="no outputs"
        )
        report = generate_report("sess-2", result, RNASEQ_THRESHOLDS, [], {})
        assert "n/a" in report
        assert "No self-healing interventions" in report
        assert "not_reproduced_explained" in report
        assert "no outputs" in report
        assert "No artifacts registered." in report

    def test_report_marks_a_planned_change_that_was_not_applied(self) -> None:
        """The sealed plan is not mutated: the report must not imply it was."""
        result = compute_verdict(GT_MATCH, OUT_MATCH, RNASEQ_THRESHOLDS, [])
        record = {
            **intervention("infrastructural"),
            "after": {"resources": {"memory_gb": 64}, "applied": False},
        }
        report = generate_report("sess-3", result, RNASEQ_THRESHOLDS, [record], {})
        assert "not applied" in report
        assert "sealed plan" in report


# --- interpretation renderer (plan §3.2) ---------------------------------------------------


_INTERPRETATION = {
    "verdict_hint": "reproduced",
    "key_findings": ["5 genes are differentially expressed under stress"],
    "caveats": ["single biological replicate"],
}


class TestRenderInterpretationReport:
    """The non-LLM Markdown renderer for the interpret-stage JSON (plan §3.2)."""

    def test_renders_sections_from_json(self) -> None:
        report = render_interpretation_report(
            _INTERPRETATION,
            pipeline="rnaseq-de-rice",
            run_id="run-1",
            exit_code=0,
            resumed=False,
        )
        assert report.startswith("# Session report")
        assert "- pipeline: rnaseq-de-rice" in report
        assert "- run_id: `run-1`" in report
        assert "- exit_code: 0" in report
        assert "- resumed: False" in report
        assert "## Verdict hint" in report
        assert "reproduced" in report
        assert "## Key findings" in report
        assert "- 5 genes are differentially expressed under stress" in report
        assert "## Caveats" in report
        assert "- single biological replicate" in report

    def test_renderer_is_deterministic_and_pure(self) -> None:
        """Same JSON in → identical Markdown out; no LLM involved."""
        first = render_interpretation_report(
            _INTERPRETATION, pipeline="p", run_id="r", exit_code=0, resumed=False
        )
        second = render_interpretation_report(
            _INTERPRETATION, pipeline="p", run_id="r", exit_code=0, resumed=False
        )
        assert first == second

    def test_empty_payload_renders_placeholders(self) -> None:
        report = render_interpretation_report({})
        assert "n/a" in report
        assert "_No findings reported._" in report
        assert "_No caveats reported._" in report


# --- ArtifactStore (plan §2 WP5) ---------------------------------------------------------


class TestLocalStore:
    """LocalStore round-trip and path-traversal guards."""

    def test_put_read_round_trip(self, tmp_path: Path) -> None:
        store = LocalStore(tmp_path)
        key = store.put_bytes("sess-1", "report.md", b"# report")
        assert key == "runs/sess-1/report.md"
        assert store.read_bytes(key) == b"# report"
        assert store.exists(key)
        assert store.local_path(key) == tmp_path / "runs" / "sess-1" / "report.md"

    def test_put_file(self, tmp_path: Path) -> None:
        source = tmp_path / "source.txt"
        source.write_bytes(b"data")
        store = LocalStore(tmp_path / "store")
        key = store.put_file("sess-1", "trace.txt", source)
        assert store.read_bytes(key) == b"data"

    def test_put_file_streams_without_full_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "source.bin"
        payload = bytes(range(256)) * 4096  # 1 MiB
        source.write_bytes(payload)
        store = LocalStore(tmp_path / "store")

        def _fail_read_bytes(self: Path) -> bytes:
            raise AssertionError("put_file must not read the file into memory")

        monkeypatch.setattr(Path, "read_bytes", _fail_read_bytes)
        key = store.put_file("sess-1", "big.bin", source)
        monkeypatch.undo()
        assert store.read_bytes(key) == payload

    def test_missing_key_raises(self, tmp_path: Path) -> None:
        store = LocalStore(tmp_path)
        with pytest.raises(FileNotFoundError):
            store.read_bytes("runs/sess-1/absent.md")

    def test_traversal_rejected(self, tmp_path: Path) -> None:
        store = LocalStore(tmp_path)
        with pytest.raises(ValueError, match="invalid artifact name"):
            store.put_bytes("sess-1", "../escape.md", b"x")
        with pytest.raises(ValueError, match="invalid artifact name"):
            store.put_bytes("sess-1", "/abs.md", b"x")
        assert not store.exists("../escape.md")


# --- store + API report endpoint (§11, plan §2 WP5) ----------------------------------------


class TestVerdictStoreAndApi:
    """verdicts/artifacts persistence and the real GET .../report endpoint."""

    def test_store_verdict_round_trip(self, tmp_path: Path) -> None:
        from loom.server.store import SessionStore

        store = SessionStore(str(tmp_path / "loom.db"))
        store.create_session("sess-1", source="interactive")
        store.save_verdict("sess-1", "reproduced", json.dumps(RNASEQ_THRESHOLDS), 2)
        store.add_artifact("sess-1", "report", "runs/sess-1/report.md")
        verdict = store.get_latest_verdict("sess-1")
        assert verdict is not None
        assert verdict["verdict"] == "reproduced"
        assert verdict["interventions_count"] == 2
        assert json.loads(verdict["thresholds"]) == RNASEQ_THRESHOLDS
        assert store.get_latest_verdict("absent") is None
        assert store.get_artifacts("sess-1")[0]["kind"] == "report"

    def _client(self, tmp_path: Path) -> TestClient:
        config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path / "runs"))
        return TestClient(create_app(config))

    def test_report_404_for_unknown_session(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        response = client.get("/sessions/absent/report")
        assert response.status_code == 404

    def test_report_404_when_not_generated(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        session_id = client.post("/sessions", json={"task_text": "x"}).json()["session_id"]
        response = client.get(f"/sessions/{session_id}/report")
        assert response.status_code == 404
        assert "not generated yet" in response.json()["detail"]

    def test_report_served_from_artifact_store(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        session_id = client.post("/sessions", json={"task_text": "x"}).json()["session_id"]
        store = LocalStore(tmp_path / "runs")
        key = store.put_bytes(session_id, "report.md", b"# Loom session report\n\nbody")
        client.app.state.store.add_artifact(session_id, "report", key)  # type: ignore[attr-defined]
        response = client.get(f"/sessions/{session_id}/report")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/markdown")
        assert response.text.startswith("# Loom session report")


# --- agent-only RO-Crate (WS2) ---------------------------------------------------------


class TestAgentOnlyRocrate:
    """Answer-only sessions get a facts-first crate and report (Task 9).

    The old path recorded the generated code and the execution observations as
    crate entities. Task 9 removes it: text the model produced is not evidence.
    """

    def _snapshot(self) -> Any:
        """Final graph state of an answer-only session (code + answer in history)."""

        from langchain_core.messages import AIMessage, HumanMessage

        messages = [
            HumanMessage(content="How many rows are in the CSV?"),
            AIMessage(
                content=(
                    "thinking about it.</think>"
                    "<execute>import pandas as pd\nprint('rows=3')</execute>"
                )
            ),
            AIMessage(content="<observation>rows=3</observation>"),
            AIMessage(content="<solution>There are 3 rows.</solution>"),
        ]
        return {
            "messages": messages,
            "report": "# Session report\n\nThere are 3 rows.\n",
        }

    def test_agent_only_session_writes_a_facts_first_crate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The autouse isolation fixture points LOOM_ARTIFACT_ROOT at tmp_path;
        # this test asserts the explicit constructor value instead.
        monkeypatch.delenv("LOOM_ARTIFACT_ROOT", raising=False)
        from loom.provenance.finalize import finalize_provenance
        from loom.registry.index import RegistryIndex
        from loom.registry.loader import AnalysisSpec
        from loom.server.events import EventBus
        from loom.server.store import SessionStore

        config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path))
        store = SessionStore(str(tmp_path / "loom.db"))
        store.create_session("sess-agent", source="interactive")
        events = EventBus(store)
        analysis = AnalysisSpec(schema_version=1, session="sess-agent", inputs={})
        registry = RegistryIndex(Path(__file__).resolve().parents[1] / "pipelines")

        result = finalize_provenance(
            store,
            events,
            config,
            "sess-agent",
            self._snapshot(),
            (analysis, None, registry),
        )

        assert result.crate_key and result.report_key
        crate_path = tmp_path / "runs" / "sess-agent" / "ro-crate-metadata.json"
        assert crate_path.is_file()
        crate = json.loads(crate_path.read_text(encoding="utf-8"))
        assert crate["@context"][0] == "https://w3id.org/ro/crate/1.1/context"
        graph = {entity["@id"]: entity for entity in crate["@graph"]}
        assert graph["./"]["@type"] == "Dataset"
        assert graph["#session"]["analysis_performed"] is False

        # No answer, execute block or observation body is evidence.
        assert not any(entity.get("@type") == "SoftwareSourceCode" for entity in crate["@graph"])
        assert not any(entity["@id"].startswith("#output-") for entity in crate["@graph"])
        assert "print('rows=3')" not in json.dumps(crate)
        assert "rows=3" not in json.dumps(crate)

        kinds = {artifact["kind"] for artifact in store.get_artifacts("sess-agent")}
        assert {"agent_facts", "report", "ro_crate"} <= kinds

        report = (tmp_path / "runs" / "sess-agent" / "report.md").read_text(encoding="utf-8")
        assert "## Interpretation" in report
        assert "There are 3 rows." in report[report.index("## Interpretation") :]
        assert "analysis performed: no" in report

    def test_agent_only_crate_round_trips_with_rocrate(self, tmp_path: Path) -> None:
        """The facts-first answer-only crate is valid RO-Crate 1.1 (§14.2)."""
        pytest.importorskip("rocrate")
        from loom.provenance.etl import validate_crate

        facts = AgentFacts(
            session_id="sess-agent", runtime="agent", mode="explore", analysis_performed=False
        )
        crate = build_crate(
            "sess-agent",
            [],
            facts=facts,
            facts_file="agent-facts.json",
            facts_sha256="f" * 64,
        )
        dest = save_crate(crate, tmp_path / "crate")
        loaded = validate_crate(dest)
        graph = loaded.data["@graph"]
        assert any(entity["@id"] == "#session" for entity in graph)
        assert any(entity["@id"] == "data/agent-facts.json" for entity in graph)
        assert not any(entity.get("@type") == "SoftwareSourceCode" for entity in graph)


class TestPipelineRunWithoutGroundTruth:
    """A real pipeline run with no expected results is execution-only provenance.

    Data-retrieval and metric-less analytical pipelines (variant calling today)
    must not be misclassified as the agent-only path: that crate drops the
    Nextflow trace and claims generated code instead.
    """

    @pytest.mark.parametrize("pipeline_name", ["fetchngs", "sarek"])
    def test_trace_and_params_are_kept_but_no_verdict_is_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pipeline_name: str
    ) -> None:

        from loom.provenance.finalize import finalize_provenance
        from loom.registry.index import RegistryIndex
        from loom.registry.loader import AnalysisSpec, load_pipeline
        from loom.server.events import EventBus
        from loom.server.store import SessionStore

        monkeypatch.delenv("LOOM_ARTIFACT_ROOT", raising=False)
        repo_root = Path(__file__).resolve().parents[1]
        pipeline = load_pipeline(repo_root / "pipelines" / pipeline_name / "pipeline.yaml")
        session_id = f"sess-{pipeline_name}"
        config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path))
        store = SessionStore(config.db_path)
        try:
            store.create_session(session_id, source="interactive", mode="explore")
            analysis = AnalysisSpec(
                schema_version=1,
                pipeline=pipeline_name,
                session=session_id,
                inputs={},
            )
            work_dir = tmp_path / "work"
            work_dir.mkdir()
            (work_dir / "trace.txt").write_text(
                "task_id\tprocess\ttag\tstatus\t%cpu\tpeak_rss_mib\ttime\n"
                "1\tFASTQC\tS1\tCOMPLETED\t100\t128\t1m\n",
                encoding="utf-8",
            )
            snapshot = {
                "messages": [],
                "report": f"# {pipeline_name} report\n",
                "run_result": {
                    "run_id": "run-1",
                    "work_dir": str(work_dir),
                    "exit_code": 0,
                },
                "params": {"input": "/data/input"},
            }

            finalize_provenance(
                store,
                EventBus(store),
                config,
                session_id,
                snapshot,
                (analysis, pipeline, RegistryIndex(repo_root / "pipelines")),
            )

            assert store.get_latest_verdict(session_id) is None
            kinds = {row["kind"] for row in store.get_artifacts(session_id)}
            assert {"report", "ro_crate", "trace"} <= kinds

            crate_path = tmp_path / "runs" / session_id / "ro-crate-metadata.json"
            crate = json.loads(crate_path.read_text(encoding="utf-8"))
            assert any(
                entity.get("@type") == "CreateAction" and entity.get("name") == "FASTQC"
                for entity in crate["@graph"]
            )
            assert not any(
                entity.get("@type") == "SoftwareSourceCode" for entity in crate["@graph"]
            )
        finally:
            store.close()

    def test_qc_pipeline_without_ground_truth_uses_the_quality_branch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """QC is not execution-only: no outputs still yields qc_unverifiable."""

        from loom.provenance.finalize import finalize_provenance
        from loom.registry.index import RegistryIndex
        from loom.registry.loader import AnalysisSpec, load_pipeline
        from loom.server.events import EventBus
        from loom.server.store import SessionStore

        monkeypatch.delenv("LOOM_ARTIFACT_ROOT", raising=False)
        repo_root = Path(__file__).resolve().parents[1]
        pipeline = load_pipeline(repo_root / "pipelines" / "qc-fastq" / "pipeline.yaml")
        session_id = "sess-qc-no-outputs"
        config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path))
        store = SessionStore(config.db_path)
        try:
            store.create_session(session_id, source="interactive", mode="explore")
            analysis = AnalysisSpec(
                schema_version=1, pipeline="qc-fastq", session=session_id, inputs={}
            )
            snapshot = {
                "messages": [],
                "report": "# QC report\n",
                "run_result": {"run_id": "run-qc", "work_dir": str(tmp_path), "exit_code": 0},
                "outputs": {},
            }

            finalize_provenance(
                store,
                EventBus(store),
                config,
                session_id,
                snapshot,
                (analysis, pipeline, RegistryIndex(repo_root / "pipelines")),
            )

            verdict = store.get_latest_verdict(session_id)
            assert verdict is not None
            assert verdict["verdict"] == "qc_unverifiable"
            crate_path = tmp_path / "runs" / session_id / "ro-crate-metadata.json"
            crate = json.loads(crate_path.read_text(encoding="utf-8"))
            assert not any(
                entity.get("@type") == "SoftwareSourceCode" for entity in crate["@graph"]
            )
        finally:
            store.close()


# --- agent-loop provenance (S4) ---------------------------------------------------------


def _answer_facts(session_id: str = "sess-1") -> AgentFacts:
    """An answer-only session: no plan, no run, no output."""
    return AgentFacts(
        session_id=session_id,
        runtime="agent",
        mode="explore",
        analysis_performed=False,
    )


class TestAgentLoopReport:
    """The loop's final text is the Interpretation, never a fact (§3.2)."""

    def test_the_report_is_facts_first_and_the_answer_is_the_interpretation(self) -> None:
        text = render_agent_report(
            "sess-1",
            _answer_facts(),
            "There are 3 rows.",
            mode="explore",
            steps=2,
            decisions=[
                {"action": "read_file", "outcome": "ok", "rationale": "look at the CSV"},
            ],
            cost="_No LLM usage recorded._",
        )

        assert text.startswith("# Loom session report")
        marker = text.index("## Interpretation")
        assert "There are 3 rows." in text[marker:]
        assert "Exploratory run" in text
        assert "read_file" in text
        assert "## Journal" in text
        assert "## Answer" not in text
        assert "analysis performed: no" in text

    def test_an_empty_journal_omits_the_section(self) -> None:
        text = render_agent_report("sess-1", _answer_facts(), "answer", mode=None, steps=0)

        assert "## Journal" not in text
        assert "## Interpretation" in text
        assert "## Answer" not in text


class TestAgentLoopFinalize:
    """A done agent-loop session leaves a facts-first report and crate (§14)."""

    def test_finalize_writes_report_and_crate_without_a_verdict(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("LOOM_ARTIFACT_ROOT", raising=False)
        from loom.provenance.finalize import finalize_agent_run
        from loom.server.store import SessionStore

        config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path))
        store = SessionStore(config.db_path)
        try:
            store.create_session("sess-loop", source="interactive", mode="explore")
            store.record_decision(
                "sess-loop",
                kind="tool_call",
                action="write_file",
                tool="write_file",
                outcome="ok",
                rationale="save the answer",
            )

            result = finalize_agent_run(
                store,
                config,
                "sess-loop",
                facts=_answer_facts("sess-loop"),
                interpretation="There are 3 rows.",
                steps=2,
            )

            assert result.crate_key and result.report_key
            assert store.get_latest_verdict("sess-loop") is None
            kinds = {row["kind"] for row in store.get_artifacts("sess-loop")}
            assert {"agent_facts", "report", "ro_crate"} <= kinds

            report = (tmp_path / "runs" / "sess-loop" / "report.md").read_text(encoding="utf-8")
            marker = report.index("## Interpretation")
            assert "There are 3 rows." in report[marker:]
            assert "write_file" in report

            crate = json.loads(
                (tmp_path / "runs" / "sess-loop" / "ro-crate-metadata.json").read_text(
                    encoding="utf-8"
                )
            )
            assert any(entity["@id"] == "#session" for entity in crate["@graph"])
            assert not any(entity.get("@id") == "#output-answer" for entity in crate["@graph"])
            assert not any(
                entity.get("@type") == "SoftwareSourceCode" for entity in crate["@graph"]
            )
        finally:
            store.close()

    def test_finalize_appends_the_research_report_of_a_corpus_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An Explore session that read papers carries its research sections too.

        The facts-first report describes the execution; an Explore analysis that
        attached a corpus also owes the reader what it read and concluded. Both
        live in the one report.md artifact, the facts-first part still first.
        """
        monkeypatch.delenv("LOOM_ARTIFACT_ROOT", raising=False)
        from loom.corpus.store import SqliteCorpusStore
        from loom.provenance.finalize import finalize_agent_run
        from loom.server.store import SessionStore

        config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path))
        store = SessionStore(config.db_path)
        try:
            store.create_session(
                "sess-research",
                source="interactive",
                mode="explore",
                task_text="Does OsNAC6 improve drought tolerance?",
            )
            SqliteCorpusStore(store).add_entity(
                "claim",
                {
                    "text": "OsNAC6 overexpression improves drought tolerance.",
                    "paper_id": "pmid:12345678",
                    "locator": "p. 4, table 2",
                    "quote": "23% higher survival rate.",
                },
                session_id="sess-research",
            )

            finalize_agent_run(
                store,
                config,
                "sess-research",
                facts=_answer_facts("sess-research"),
                interpretation="Yes, per the cited trial.",
                steps=1,
            )

            report = (tmp_path / "runs" / "sess-research" / "report.md").read_text(encoding="utf-8")
            assert report.startswith("# Loom session report"), "facts first, research after"
            assert "## Interpretation" in report
            assert "# Loom research report" in report
            assert "## Синтез" in report
            assert "Does OsNAC6 improve drought tolerance?" in report
            assert "OsNAC6 overexpression improves drought tolerance." in report
            # One report artifact: the research sections are appended, not a second file.
            assert [row["kind"] for row in store.get_artifacts("sess-research")].count(
                "report"
            ) == 1
        finally:
            store.close()
