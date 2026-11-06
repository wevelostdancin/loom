"""Markdown provenance report (WP5, plan §2 WP5).

``generate_report`` renders the session report served by
``GET /sessions/{id}/report`` ([loom/server/api.py](loom/server/api.py)):
verdict, thresholds and metric evidence, the WP4 intervention log, token
usage (WP6 aggregate, pre-rendered by the caller) and artifact links (§14.2:
the report is part of the RO-Crate ``hasPart``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from loom.provenance.verdict import MetricResult, VerdictResult

__all__ = [
    "generate_report",
    "mode_notice",
    "render_agent_report",
    "render_interpretation_report",
]

#: Usage section placeholder until WP6 lands (plan §2 WP5: «стоимость (WP6)»).
_USAGE_PLACEHOLDER = "_Usage accounting is not implemented yet (WP6)._"

#: Verdict → human-readable summary line (§12 table).
_VERDICT_SUMMARY: dict[str, str] = {
    "reproduced": "Thresholds met; interventions did not lower the verdict.",
    "reproduced_with_interventions": (
        "Thresholds met; parametric interventions were applied — "
        "the result is reproduced with interventions."
    ),
    "requires_human_confirmation": (
        "Structural interventions were applied — human confirmation required."
    ),
    "not_reproduced_explained": "Thresholds not met; the failure is explained below.",
    "not_reproduced_unexplained": (
        "Thresholds not met; no explanation found — diagnostic report is v1.0 (§12)."
    ),
    "qc_pass": "All declared quality thresholds met; the data are suitable for downstream analysis.",
    "qc_warn": "At least one quality metric is outside its declared threshold; review before analysis.",
    "qc_fail": "Quality is outside the declared thresholds; downstream analysis is not advised.",
    "qc_unverifiable": "Too few reads or no computable QC metric; quality cannot be verified.",
}


def mode_notice(mode: str | None) -> str:
    """Trust banner for a run report: no ambiguity between modes.

    Reproduce runs state that their verdict is authoritative; explore runs
    state the opposite in the first lines of the report. Reports written
    before modes existed (mode=None) get no banner.
    """
    if mode == "reproduce":
        return (
            "> **Authoritative reproduction.** The pipeline and parameters come "
            "from an explicit analysis manifest; a verdict in this report is "
            "authoritative."
        )
    if mode == "explore":
        return (
            "> **Exploratory run — no reproducibility verdict.** The pipeline "
            "may have been proposed by the selector; treat the findings as an "
            "investigation, not as evidence that a published result was reproduced."
        )
    return ""


def _format_value(value: float | None) -> str:
    """Metric cell: ``n/a`` when not computable, else a rounded number."""
    return "n/a" if value is None else f"{value:.4f}".rstrip("0").rstrip(".")


def _metrics_table(metrics: Sequence[MetricResult]) -> list[str]:
    """Render the metrics/thresholds evidence table (§12)."""
    if not metrics:
        return ["_No metrics were computed (no thresholds matched or no data)._"]
    lines = [
        "| metric | value | threshold | met |",
        "|---|---|---|---|",
    ]
    for metric in metrics:
        lines.append(
            f"| {metric.name} | {_format_value(metric.value)} | {metric.threshold} "
            f"| {'yes' if metric.passed else 'no'} |"
        )
    return lines


def _qc_section(qc: Mapping[str, Any] | None) -> list[str]:
    if not qc:
        return ["_No pre-flight QC gate was run._"]
    verdict = str(qc.get("verdict") or "unknown")
    lines = [f"- verdict: **{verdict}** (category: quality)"]
    if qc.get("error"):
        lines.append(f"- error: {qc['error']}")
    for metric in qc.get("metrics") or []:
        if not isinstance(metric, Mapping):
            continue
        lines.append(
            f"- {metric.get('name')}: value={metric.get('value')} "
            f"threshold={metric.get('threshold')} passed={metric.get('passed')}"
        )
    return lines


def _steps_section(steps: Sequence[Mapping[str, Any]] | None) -> list[str]:
    """Render the executed chain steps (S6a): status, exit code and run id.

    A single-pipeline run has no steps, so the section is omitted entirely
    instead of claiming an empty chain.
    """
    if not steps:
        return []
    lines = [
        "## Chain steps",
        "",
        "| step | status | exit code | run_id | work dir |",
        "|---|---|---|---|---|",
    ]
    for step in steps:
        exit_code = step.get("exit_code")
        lines.append(
            f"| `{step.get('id')}` | {step.get('status') or 'n/a'} "
            f"| {'n/a' if exit_code is None else exit_code} "
            f"| `{step.get('run_id') or 'n/a'}` | `{step.get('work_dir') or 'n/a'}` |"
        )
    lines.append("")
    return lines


def _interventions_section(interventions: Sequence[Mapping[str, Any]]) -> list[str]:
    """Render the WP4 intervention log (``Intervention.as_dict()`` records)."""
    if not interventions:
        return ["_No self-healing interventions were applied._"]
    lines = []
    for index, record in enumerate(interventions, start=1):
        lines.append(
            f"{index}. **{record.get('strategy', 'unknown')}** "
            f"(type: `{record.get('type', 'unknown')}`, at {record.get('timestamp', 'n/a')})"
        )
        before = record.get("before")
        after = record.get("after")
        if before is not None or after is not None:
            lines.append(f"   - before: `{before}`")
            lines.append(f"   - after: `{after}`")
        if isinstance(after, dict) and after.get("applied") is False:
            # A plan revision is immutable: the strategy intent is recorded,
            # but the sealed plan was not mutated (the revision re-ran the
            # step without it). The report must not imply it was applied.
            lines.append(
                "   - applied: not applied - the sealed plan was not mutated;"
                " the repair revision re-ran the step without this change"
            )
    return lines


def generate_report(
    session_id: str,
    result: VerdictResult,
    thresholds: Mapping[str, float],
    interventions: Sequence[Mapping[str, Any]] | None = None,
    artifacts: Mapping[str, str] | None = None,
    *,
    pipeline: str | None = None,
    run_id: str | None = None,
    cost: str | None = None,
    mode: str | None = None,
    qc_preflight: Mapping[str, Any] | None = None,
    steps: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """Render the Markdown provenance report (plan §2 WP5).

    Sections: verdict (§12), metrics vs thresholds, the WP4 intervention log,
    token usage (WP6 aggregate) and artifact links (§14.2).

    Args:
        session_id: Session identifier.
        result: Verdict + metric evidence from
            :func:`loom.provenance.verdict.compute_verdict`.
        thresholds: ``pipeline.yaml.thresholds`` in effect (§6.1).
        interventions: WP4 log (``Intervention.as_dict()`` records).
        artifacts: ``kind → artifact key`` mapping (§11 ``artifacts`` rows).
        pipeline: Pipeline name, when known.
        run_id: Nextflow run id, when known.
        cost: Pre-rendered usage section body (WP6 aggregate, see
            :func:`loom.llm.cost.render_usage_summary`); ``None`` → placeholder.
        mode: Run mode (reproduce or explore) for the trust banner.
        qc_preflight: Optional QC gate result included in the report.
        steps: Chain steps executed by this run (S6a): id, status, exit_code,
            run_id and work_dir per step; None for a single-pipeline run.

    Returns:
        The full Markdown report.

    """
    verdict_value = result.verdict.value
    lines: list[str] = [
        "# Loom session report",
        "",
        f"- session: `{session_id}`",
        f"- pipeline: {pipeline if pipeline else 'n/a'}",
        f"- run_id: `{run_id}`" if run_id else "- run_id: n/a",
        f"- generated: {datetime.now(UTC).isoformat(timespec='seconds')}",
        "",
    ]
    notice = mode_notice(mode)
    if notice:
        lines.extend([notice, ""])
    lines.extend(
        [
            "## Verdict",
            "",
            f"**{verdict_value}** — {_VERDICT_SUMMARY.get(verdict_value, '')}",
            "",
        ]
    )
    if result.explanation is not None:
        lines.extend(["Explanation:", "", f"> {result.explanation}", ""])
    lines.extend(
        [
            "## Metrics vs thresholds",
            "",
            *_metrics_table(result.metrics),
            "",
            *_steps_section(steps),
            "## Pre-flight QC",
            "",
            *_qc_section(qc_preflight),
            "",
            "## Interventions",
            "",
            *_interventions_section(list(interventions or [])),
            "",
            "## Usage",
            "",
            cost if cost is not None else _USAGE_PLACEHOLDER,
            "",
            "## Artifacts",
            "",
        ]
    )
    if artifacts:
        lines.extend(f"- `{kind}`: `{key}`" for kind, key in sorted(artifacts.items()))
    else:
        lines.append("_No artifacts registered._")
    if thresholds:
        lines.extend(
            [
                "",
                "## Thresholds (pipeline.yaml, §6.1)",
                "",
                *[f"- `{name}`: {value}" for name, value in sorted(thresholds.items())],
            ]
        )
    lines.append("")
    return "\n".join(lines)


def render_agent_report(
    session_id: str,
    final: str,
    *,
    mode: str | None = None,
    steps: int = 0,
    decisions: Sequence[Mapping[str, Any]] = (),
    cost: str | None = None,
) -> str:
    """Render the report of a session finished by the agent loop (§3.2).

    The loop has no verdict to report — there is no ground truth to compare
    against (§12) — and no pipeline trace of its own: the evidence is the
    answer plus the journal rows already written to ``decisions``.

    Args:
        session_id: Session identifier.
        final: The agent's final answer.
        mode: Run mode (reproduce/explore) for the trust banner.
        steps: Model steps the loop took.
        decisions: Journal rows (see ``SessionStore.decisions``).
        cost: Pre-rendered usage section body (WP6 aggregate).

    Returns:
        The full Markdown report.

    """
    lines: list[str] = ["# Loom session report", ""]
    notice = mode_notice(mode)
    if notice:
        lines.extend([notice, ""])
    lines.extend(
        [
            f"- session: `{session_id}`",
            "- runtime: agent loop",
            f"- steps: {steps}",
            "",
            "## Answer",
            "",
            final.strip() or "_No answer was recorded._",
        ]
    )
    if decisions:
        lines.extend(["", "## Journal", ""])
        for row in decisions:
            action = str(row.get("action") or row.get("kind") or "step")
            outcome = str(row.get("outcome") or "ok")
            rationale = str(row.get("rationale") or "").strip()
            entry = f"- `{action}` — {outcome}"
            if rationale:
                entry += f" — {rationale}"
            lines.append(entry)
    lines.extend(["", "## Usage", "", cost or _USAGE_PLACEHOLDER, ""])
    return "\n".join(lines)


def render_interpretation_report(
    interpretation: Mapping[str, Any],
    *,
    pipeline: str | None = None,
    run_id: str | None = None,
    exit_code: int | None = None,
    resumed: bool | None = None,
    steps: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """Render the interpretation JSON into Markdown — no LLM involved (plan §3.2).

    The ``interpret`` stage asks the LLM for STRICT JSON
    ``{"verdict_hint": str, "key_findings": [str], "caveats": [str]}``; this
    pure function is the only place that turns that payload into the human-readable report, so the LLM never produces Markdown.

    Args:
        interpretation: Parsed interpretation payload (see above); missing
            keys render as empty sections.
        pipeline: Pipeline name, when known.
        run_id: Nextflow run id, when known.
        exit_code: Runner exit code, when known.
        resumed: Whether the run attached via ``-resume``.
        steps: Chain steps executed by this run (S6a), or None for a single
            pipeline — the served report must name what actually ran.

    Returns:
        The Markdown session report (deterministic: same input → same output).

    """
    lines: list[str] = [
        "# Session report",
        "",
        f"- pipeline: {pipeline if pipeline else 'n/a'}",
        f"- run_id: `{run_id}`" if run_id else "- run_id: n/a",
        "- exit_code: n/a" if exit_code is None else f"- exit_code: {exit_code}",
        "- resumed: n/a" if resumed is None else f"- resumed: {resumed}",
        "",
        *_steps_section(steps),
        "## Verdict hint",
        "",
        str(interpretation.get("verdict_hint") or "n/a"),
        "",
        "## Key findings",
        "",
    ]
    findings = interpretation.get("key_findings") or []
    if findings:
        lines.extend(f"- {finding}" for finding in findings)
    else:
        lines.append("_No findings reported._")
    lines.extend(["", "## Caveats", ""])
    caveats = interpretation.get("caveats") or []
    if caveats:
        lines.extend(f"- {caveat}" for caveat in caveats)
    else:
        lines.append("_No caveats reported._")
    lines.append("")
    return "\n".join(lines)
