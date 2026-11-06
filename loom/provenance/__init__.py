"""Provenance package (WP5): verdicts, RO-Crate ETL, reports, artifacts.

Modules:

- [loom/provenance/verdict.py](loom/provenance/verdict.py) — §12 verdicts;
- [loom/provenance/etl.py](loom/provenance/etl.py) — trace → RO-Crate (§14);
- [loom/provenance/report.py](loom/provenance/report.py) — Markdown report;
- [loom/provenance/artifacts.py](loom/provenance/artifacts.py) —
  ArtifactStore protocol + LocalStore (MinIO — v1.0, §16).
"""

from loom.provenance.agent_facts import AgentFacts, ProvenanceError, build_agent_facts
from loom.provenance.artifacts import ArtifactStore, LocalStore
from loom.provenance.etl import build_crate, save_crate, validate_crate
from loom.provenance.finalize import ProvenanceResult, finalize_agent_run
from loom.provenance.report import (
    generate_report,
    render_agent_report,
    render_interpretation_report,
)
from loom.provenance.verdict import (
    Metric,
    MetricResult,
    Verdict,
    VerdictResult,
    compute_verdict,
    metrics_for,
    register_metric,
)

__all__ = [
    "AgentFacts",
    "ArtifactStore",
    "LocalStore",
    "Metric",
    "MetricResult",
    "ProvenanceError",
    "ProvenanceResult",
    "Verdict",
    "VerdictResult",
    "build_agent_facts",
    "build_crate",
    "compute_verdict",
    "finalize_agent_run",
    "generate_report",
    "metrics_for",
    "register_metric",
    "render_agent_report",
    "render_interpretation_report",
    "save_crate",
    "validate_crate",
]
