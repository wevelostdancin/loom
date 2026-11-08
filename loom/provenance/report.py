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

from loom.provenance.agent_facts import AgentFacts
from loom.provenance.verdict import MetricResult, VerdictResult

__all__ = [
    "generate_report",
    "mode_notice",
    "render_agent_report",
    "render_interpretation_report",
]

#: Usage section placeholder until WP6 lands (plan §2 WP5: «стоимость (WP6)»).
_USAGE_PLACEHOLDER = "_Usage accounting is not implemented yet (WP6)._"

#: Structured command line a mutating/shell call folds into its journal
#: rationale (loom.agent.session._JOURNAL_COMMAND_PREFIX — keep in sync).
_JOURNAL_COMMAND_PREFIX = "command: "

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
    if result.divergence is not None:
        # Labelled as evidence, not as a cause: the verdict above is the one
        # the numbers support, and this is what the tables show.
        lines.extend(
            [
                "Divergence (evidence, not a cause):",
                "",
                f"> {result.divergence}",
                "",
            ]
        )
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


def _exit_text(exit_code: int | None) -> str:
    """A missing exit code is unknown; it is never rendered as 0."""
    return "unknown" if exit_code is None else str(exit_code)


def _facts_session_section(facts: AgentFacts, *, steps: int = 0) -> list[str]:
    """Session metadata and the analysis flag (the facts-first header)."""
    lines = [
        "## Session",
        "",
        f"- session: `{facts.session_id}`",
        f"- runtime: {facts.runtime or 'unknown'}",
        f"- mode: {facts.mode or 'unknown'}",
        f"- analysis performed: {'yes' if facts.analysis_performed else 'no'}",
    ]
    if steps:
        lines.append(f"- model steps: {steps}")
    if facts.transcript is not None:
        lines.append(f"- transcript entries: {facts.transcript.entries}")
    if facts.analysis_performed:
        lines.append(f"- plan status: {facts.plan_status or 'n/a'}")
        if facts.plan is not None:
            lines.append(f"- plan: `{facts.plan.plan_id}` revision {facts.plan.revision}")
    lines.append("")
    return lines


def _facts_plan_section(facts: AgentFacts) -> list[str]:
    """The stored plan: identity, hash and the resolved steps."""
    plan = facts.plan
    if plan is None:
        return []
    lines = [
        "## Plan",
        "",
        f"- plan_id: `{plan.plan_id}`",
        f"- revision: {plan.revision}",
        f"- plan_hash: `{plan.plan_hash or 'n/a'}`",
        f"- created by: {plan.created_by or 'n/a'}",
        f"- goal: {plan.goal or 'n/a'}",
        "",
    ]
    if plan.steps:
        lines.extend(
            [
                "| step | pipeline | optional | content hash | params hash |",
                "|---|---|---|---|---|",
            ]
        )
        for step in plan.steps:
            lines.append(
                f"| `{step.id}` | {step.pipeline} | {'yes' if step.optional else 'no'} "
                f"| `{step.pipeline_content_hash}` | `{step.params_hash}` |"
            )
        lines.append("")
    return lines


def _facts_runs_section(facts: AgentFacts) -> list[str]:
    """Every RunRecord: state, verification, exit code and work dir."""
    if not facts.runs:
        return ["## Runs", "", "_No analysis run was recorded._", ""]
    lines = [
        "## Runs",
        "",
        "| run_id | step | attempt | state | verification | exit code | work dir |",
        "|---|---|---|---|---|---|---|",
    ]
    for run in facts.runs:
        lines.append(
            f"| `{run.run_id}` | `{run.step_id}` | {run.attempt} "
            f"| {run.state.value} | {run.verification_state.value} "
            f"| {_exit_text(run.exit_code)} | `{run.work_dir}` |"
        )
    lines.append("")
    with_outputs = [run for run in facts.runs if run.outputs]
    if with_outputs:
        lines.extend(
            [
                "### Output hashes (frozen at completion)",
                "",
                "| run | path | sha256 |",
                "|---|---|---|",
            ]
        )
        for run in with_outputs:
            for output in run.outputs:
                lines.append(f"| `{run.run_id}` | `{output.path}` | `{output.sha256}` |")
        lines.append("")
    with_inputs = [run for run in facts.runs if run.inputs]
    if with_inputs:
        lines.extend(
            [
                "### Inputs (hashed before the launch)",
                "",
                "| run | path | size | sha256 |",
                "|---|---|---|---|",
            ]
        )
        for run in with_inputs:
            for entry in run.inputs:
                lines.append(
                    f"| `{run.run_id}` | `{entry.path}` | {entry.size} | `{entry.sha256}` |"
                )
        lines.append("")
    return lines


def _facts_warnings_section(facts: AgentFacts) -> list[str]:
    """Accepted runs without an exit code: done-with-warning, never success."""
    accepted = [run for run in facts.runs if run.state.value == "accepted_without_exit_code"]
    if not accepted:
        return []
    lines = ["## Warnings", ""]
    for run in accepted:
        actor = run.accepted_actor or "unknown actor"
        lines.append(
            f"- run `{run.run_id}` is `accepted_without_exit_code` by"
            f" `{actor}`: the exit code is unknown"
        )
    lines.append("")
    return lines


def _facts_environment_section(facts: AgentFacts) -> list[str]:
    if not facts.environment:
        return []
    return [
        "## Environment",
        "",
        *[f"- `{item.name}`: {item.value}" for item in facts.environment],
        "",
    ]


def _facts_approvals_section(facts: AgentFacts) -> list[str]:
    if not facts.approvals:
        return []
    lines = ["## Approvals", ""]
    for approval in facts.approvals:
        detail = f" — {approval.detail}" if approval.detail else ""
        lines.append(f"- {approval.created_at} `{approval.action}` by `{approval.actor}`{detail}")
    lines.append("")
    return lines


def _facts_interventions_section(facts: AgentFacts) -> list[str]:
    if not facts.interventions:
        return ["_No self-healing interventions were applied._"]
    lines = []
    for record in facts.interventions:
        lines.append(
            f"{record.index + 1}. **{record.strategy or 'unknown'}** "
            f"(type: `{record.type}`, at {record.timestamp or 'n/a'})"
        )
        if record.before is not None or record.after is not None:
            lines.append(f"   - before: `{record.before}`")
            lines.append(f"   - after: `{record.after}`")
        if record.applied is False:
            lines.append(
                "   - applied: not applied - the sealed plan was not mutated;"
                " the repair revision re-ran the step without this change"
            )
    return lines


def render_agent_report(
    session_id: str,
    facts: AgentFacts,
    interpretation: str,
    *,
    mode: str | None = None,
    steps: int = 0,
    decisions: Sequence[Mapping[str, Any]] = (),
    cost: str | None = None,
) -> str:
    """Render the session report facts-first (§3.2, §14).

    The body is rendered from AgentFacts only: the plan, every run, the frozen
    output and input hashes, the environment, the approvals and the
    interventions. The model's final text is appended verbatim under
    Interpretation — it can never become a fact of the report.

    Args:
        session_id: Session identifier.
        facts: Deterministic evidence document (see build_agent_facts).
        interpretation: The model's final answer, appended after the facts.
        mode: Run mode (reproduce/explore) for the trust banner.
        steps: Model steps the loop took.
        decisions: Durable journal rows (see SessionStore.decisions).
        cost: Pre-rendered usage section body (WP6 aggregate).

    Returns:
        The full Markdown report.

    """
    lines: list[str] = ["# Loom session report", ""]
    notice = mode_notice(mode)
    if notice:
        lines.extend([notice, ""])
    lines.extend(_facts_session_section(facts, steps=steps))
    if facts.analysis_performed:
        lines.extend(_facts_plan_section(facts))
        lines.extend(_facts_runs_section(facts))
        lines.extend(_facts_warnings_section(facts))
        lines.extend(_facts_environment_section(facts))
        lines.extend(_facts_approvals_section(facts))
        lines.extend(["## Interventions", "", *_facts_interventions_section(facts), ""])
    if decisions:
        lines.extend(["## Journal", ""])
        for row in decisions:
            # Structured decision facts only: the free-form rationale is
            # model-authored text and stays in the journal API, never here —
            # except its structured command line, which is the audited command
            # of a mutating/shell call and belongs to the report.
            action = str(row.get("action") or row.get("kind") or "step")
            outcome = str(row.get("outcome") or "ok")
            lines.append(f"- `{action}` — {outcome}")
            rationale = row.get("rationale")
            if isinstance(rationale, str):
                for entry in rationale.splitlines():
                    if entry.startswith(_JOURNAL_COMMAND_PREFIX):
                        lines.append(f"  - command: `{entry[len(_JOURNAL_COMMAND_PREFIX) :]}`")
        lines.append("")
    lines.extend(["## Usage", "", cost or _USAGE_PLACEHOLDER, ""])
    lines.extend(
        [
            "## Interpretation",
            "",
            interpretation.strip() or "_No interpretation was recorded._",
            "",
        ]
    )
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
