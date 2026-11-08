"""Drive one paper reproduction end to end: validate, run, judge, keep evidence.

This is the CLI-level orchestration used by ``loom reproduce``. It deliberately
does not go through the LangGraph agent: replaying a *specific* published
analysis must be deterministic, so the pipeline, parameters and reference come
from the manifest, not from the selector or the LLM.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import yaml

from loom.core.config import LoomConfig
from loom.execution.compiler import compile_explicit_pipeline
from loom.execution.ledger import new_boot_id
from loom.execution.models import PlanLimits, PlanStatus
from loom.execution.nextflow_runner import NextflowStepRunner
from loom.execution.service import PlanService
from loom.provenance.agent_facts import AgentFacts, build_agent_facts
from loom.provenance.etl import build_crate, save_crate, validate_crate
from loom.provenance.expected import load_expected_results
from loom.provenance.outputs import extract_metric_outputs
from loom.provenance.report import generate_report
from loom.provenance.verdict import MetricResult, Verdict, VerdictResult, compute_verdict
from loom.registry.index import RegistryIndex
from loom.registry.references import ResolvedReference, resolve_reference
from loom.reproduce.plan import ReproducePlan, build_plan, render_checklist
from loom.server.store import SessionStore

logger = logging.getLogger(__name__)


def _facts_evidence(
    facts: AgentFacts, output_root: Path
) -> tuple[str, str, dict[str, tuple[str, str]]]:
    """Write the facts document and its run traces next to the crate.

    A reproduction is a self-contained directory: the facts and the traces the
    crate references live beside ro-crate-metadata.json instead of a global
    artifact store, so the crate can be read on its own.
    """
    data = json.dumps(
        facts.model_dump(mode="json"), indent=2, sort_keys=True, ensure_ascii=False
    ).encode("utf-8")
    (output_root / "agent-facts.json").write_bytes(data)
    traces: dict[str, tuple[str, str]] = {}
    for run in facts.runs:
        if run.trace_path is None:
            continue
        source = Path(run.trace_path)
        if not source.is_file():
            continue
        payload = source.read_bytes()
        name = f"trace-{run.run_id}.txt"
        (output_root / name).write_bytes(payload)
        traces[run.run_id] = (name, hashlib.sha256(payload).hexdigest())
    return "agent-facts.json", hashlib.sha256(data).hexdigest(), traces


#: Verdicts that mean "the paper's result was reproduced".
SUCCESS_VERDICTS = {
    Verdict.REPRODUCED,
    Verdict.REPRODUCED_WITH_INTERVENTIONS,
}

Echo = Callable[[str], None]


@dataclass
class ReproductionResult:
    """Outcome of one reproduction attempt (what the CLI prints and returns)."""

    exit_code: int
    plan: ReproducePlan | None = None
    run_id: str | None = None
    #: Per-invocation directory holding the Nextflow work dir and artifacts.
    run_dir: Path | None = None
    #: Nextflow work dir (``run_dir/work``).
    work_dir: Path | None = None
    verdict: VerdictResult | None = None
    report_path: Path | None = None
    crate_path: Path | None = None
    resolved_reference: ResolvedReference | None = None
    stage: str = "validate"
    error: str | None = None
    metrics: list[MetricResult] = field(default_factory=list)


def _print_plan(plan: ReproducePlan, echo: Echo) -> None:
    paper = plan.paper.paper
    echo(f"paper:    {paper.title}")
    if paper.doi:
        echo(f"doi:      {paper.doi}")
    if plan.pipeline is None:
        echo(f"pipeline: <unresolved> (analysis.pipeline={plan.paper.analysis.pipeline!r})")
    else:
        echo(
            f"pipeline: {plan.pipeline.name} ({plan.pipeline.nextflow.pipeline}"
            f" @ {plan.pipeline.nextflow.revision})"
        )
    echo("checks:")
    echo(render_checklist(plan))


def _absolute_inputs(inputs: dict[str, str], base: Path) -> dict[str, str]:
    """Resolve manifest-relative input paths, leaving unknown paths untouched.

    The runner validates inputs against its work directory (where Nextflow
    runs), while a paper manifest legitimately uses paths relative to itself.
    Only paths that actually exist under ``base`` are rewritten, so a typo is
    still reported with the manifest's own spelling.
    """
    resolved: dict[str, str] = {}
    for key, value in inputs.items():
        candidate = Path(value)
        if candidate.is_absolute():
            resolved[key] = value
            continue
        absolute = base / candidate
        resolved[key] = str(absolute.resolve()) if absolute.exists() else value
    return resolved


def _tail(path: Path, lines: int = 20) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return "<no log>"


def reproduce(
    paper_path: str | Path,
    *,
    config: LoomConfig | None = None,
    dry_run: bool = False,
    profile: str | None = None,
    work_dir: str | Path | None = None,
    out_dir: str | Path | None = None,
    timeout_s: float | None = None,
    echo: Echo = print,
) -> ReproductionResult:
    """Validate a paper manifest and, unless ``dry_run``, run and judge it.

    Args:
        paper_path: Path to ``paper.yaml``.
        config: Configuration; ``None`` → :class:`LoomConfig` from the env.
        dry_run: Only build and print the pre-flight checklist.
        profile: Nextflow profile override (e.g. ``test,docker``).
        work_dir: *Parent* directory for the per-run directory; default
            ``<paper_dir>/runs/<session>``.
        out_dir: Where the report and RO-Crate are written; default
            ``<paper_dir>/runs/<session>``.
        timeout_s: Hard cap for the Nextflow process; ``None`` waits forever.
        echo: Line sink (tests pass a list append).

    Returns:
        :class:`ReproductionResult`; ``exit_code`` is 0 for a successful
        reproduction (or a ready dry run), 1 for a failed run/unreproduced
        verdict, 2 for a manifest that is not ready to run.
    """
    config = config or LoomConfig()
    path = Path(paper_path)
    try:
        plan = build_plan(path, config=config)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        echo(f"FAIL manifest: {exc}")
        return ReproductionResult(exit_code=2, stage="manifest", error=str(exc))

    _print_plan(plan, echo)
    if not plan.ready:
        echo("")
        echo("not ready: fix the FAIL rows above before spending compute")
        return ReproductionResult(exit_code=2, plan=plan, stage="validate")

    if dry_run:
        echo("")
        echo("dry run: manifest is runnable")
        return ReproductionResult(exit_code=0, plan=plan, stage="validate")

    session = plan.paper.analysis.session
    # A fresh directory per invocation: reusing runs/<session> let a second run
    # (or a failed retry) keep the previous report.md and read the previous
    # work dir, which produced false "reproduced" verdicts.
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_parent = Path(work_dir) if work_dir is not None else plan.paper_dir / "runs" / session
    # Random suffix: two runs started in the same second (CI retry, parallel
    # job) must not share a directory, and an explicit --work-dir is a parent
    # for the per-run directory for the same reason.
    run_root = run_parent / f"{stamp}-{uuid.uuid4().hex[:6]}"
    run_root.mkdir(parents=True, exist_ok=False)
    output_root = Path(out_dir) if out_dir is not None else run_root
    output_root.mkdir(parents=True, exist_ok=True)

    resolved: ResolvedReference | None = None
    inputs = _absolute_inputs(plan.paper.analysis.inputs, plan.paper_dir)
    if plan.reference_entry is not None:
        try:
            resolved = resolve_reference(plan.reference_entry, config.reference_cache_dir)
        except (ValueError, OSError) as exc:
            echo(f"FAIL reference: {exc}")
            return ReproductionResult(exit_code=2, plan=plan, stage="reference", error=str(exc))
        echo(f"reference: {resolved.root} (cached={resolved.cached})")
        inputs.update(resolved.params)

    pipeline = plan.pipeline
    if pipeline is None:
        echo("FAIL internal: plan changed state between checks")
        return ReproductionResult(exit_code=2, plan=plan, stage="validate")
    if plan.paper.smoke:
        # Smoke mode proves the execution path only: tolerate the missing
        # reference and skip the verdict, but never silence the fact.
        pipeline = pipeline.model_copy(update={"reference_required": False})

    nf_config = config.nextflow
    if profile is not None:
        nf_config = dataclasses.replace(nf_config, profile=profile)
    elif plan.paper.smoke and "test" not in nf_config.profile:
        echo("note: smoke run — set LOOM_NEXTFLOW_PROFILE=test,docker (or --profile)")
    nf_config = dataclasses.replace(nf_config, work_dir=str(run_root / "work"))
    if timeout_s is not None:
        # The CLI --timeout is a hard cap on the Nextflow process: it must reach
        # the step runner (which cancels and reaps a hung run), not just be
        # accepted and ignored.
        nf_config = dataclasses.replace(nf_config, run_timeout_s=timeout_s)

    # The reproduction is a stored one-step plan executed by the same executor
    # as every other analytical path: compile -> PlanStore.save -> PlanExecutor
    # -> NextflowStepRunner. The run db, plan revision and RunRecord live in
    # the per-invocation run dir, so the evidence travels with the artifacts.
    work_root = run_root / "work"
    registry = RegistryIndex(config.registry_path)
    read_roots = tuple(
        str(root)
        for root in (
            plan.paper_dir,
            work_root,
            config.registry_path,
            config.reference_cache_dir,
            config.artifact_root,
            *config.data_roots,
        )
        if root
    )
    limits = PlanLimits(
        max_parallel=1,
        # A healing revision may raise a step above the manifest hint, so the
        # budget must leave room for that growth: a budget equal to the hint
        # silently turns every OOM repair into a no-op.
        memory_budget_gb=2.0
        * max(1.0, float(pipeline.resources.memory_gb) if pipeline.resources else 1.0),
    )
    store = SessionStore(str(run_root / "run.db"))
    try:
        store.create_session(
            session,
            source="reproduce",
            mode="reproduce",
            runtime="agent",
            data_dir=str(plan.paper_dir),
        )
        resolved_entry = plan.reference_entry if not plan.paper.smoke else None
        service = PlanService(
            store,
            registry,
            session_id=session,
            workspace=plan.paper_dir,
            read_roots=read_roots,
            limits=limits,
            step_runner=NextflowStepRunner(
                registry,
                nf_config,
                session_id=session,
                reference=resolved_entry,
            ),
            base_work_dir=work_root,
            owner_instance_id=f"reproduce:{session}",
            boot_id=new_boot_id(),
            reference=resolved_entry,
        )
        execution_plan = compile_explicit_pipeline(
            pipeline,
            str(path),
            session,
            plan.paper_dir,
            read_roots,
            limits,
            registry=registry,
            inputs=inputs,
            params=dict(plan.paper.analysis.parameters),
            reference=resolved_entry,
        )
        service.save(execution_plan)
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        echo(f"FAIL launch: {exc}")
        return ReproductionResult(exit_code=1, plan=plan, stage="launch", error=str(exc))

    echo(f"run:      {session}")
    try:
        plan_run = service.execute(execution_plan)
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        echo(f"FAIL launch: {exc}")
        return ReproductionResult(exit_code=1, plan=plan, stage="launch", error=str(exc))
    step_run = plan_run.steps[0] if plan_run.steps else None
    run_id = step_run.run_id if step_run is not None else None
    run_work_dir = Path(step_run.work_dir) if step_run and step_run.work_dir else work_root
    echo(f"work dir: {run_work_dir}")
    if plan_run.status not in (PlanStatus.SUCCEEDED, PlanStatus.SUCCEEDED_WITH_WARNINGS):
        if step_run is not None and step_run.error_code == "timeout":
            # A timed-out run has no exit code: report the cap that stopped it,
            # not a phantom exit status.
            echo(f"FAIL timeout: {step_run.error}")
            return ReproductionResult(
                exit_code=1,
                plan=plan,
                run_id=run_id,
                run_dir=run_root,
                work_dir=run_work_dir,
                stage="run",
                error=f"timeout: {step_run.error}",
            )
        exit_code = step_run.exit_code if step_run and step_run.exit_code is not None else 1
        log_path = run_work_dir / "runner.log"
        echo(f"FAIL pipeline exited {exit_code}; last lines of {log_path}:")
        echo(_tail(log_path))
        return ReproductionResult(
            exit_code=1,
            plan=plan,
            run_id=run_id,
            run_dir=run_root,
            work_dir=run_work_dir,
            stage="run",
            error=f"nextflow exit {exit_code}",
        )
    echo("pipeline: exit 0")

    result = ReproductionResult(
        exit_code=0,
        plan=plan,
        run_id=run_id,
        run_dir=run_root,
        work_dir=run_work_dir,
        resolved_reference=resolved,
        stage="verdict",
    )

    expected = plan.paper.analysis.expected_results
    if plan.paper.smoke or expected is None:
        echo("verdict:  skipped (smoke run / no expected_results)")
        return result

    try:
        ground_truth = load_expected_results(expected, plan.paper_dir)
    except ValueError as exc:
        # The files parsed during pre-flight; a change in between must not
        # crash after hours of compute.
        echo(f"FAIL expected results changed since pre-flight: {exc}")
        result.exit_code = 1
        result.error = str(exc)
        return result
    thresholds = {**pipeline.thresholds, **ground_truth.get("thresholds", {})}
    outputs = extract_metric_outputs(pipeline, run_work_dir)
    verdict = compute_verdict(
        ground_truth,
        outputs,
        thresholds,
        analysis_type=pipeline.analysis_type,
    )
    result.verdict = verdict
    result.metrics = list(verdict.metrics)

    echo("")
    echo(f"VERDICT: {verdict.verdict.value}")
    for metric in verdict.metrics:
        value = "n/a" if metric.value is None else f"{metric.value:.3f}"
        mark = "ok  " if metric.passed else "FAIL"
        echo(f"  {mark} {metric.name}: {value} (threshold {metric.threshold:g})")
    if verdict.explanation:
        echo(f"  explanation: {verdict.explanation}")

    report = generate_report(
        session,
        verdict,
        thresholds,
        pipeline=pipeline.name,
        run_id=run_id,
    )
    overrides = dict(expected.metrics)
    threshold_lines = "".join(
        f"  - {name} = {value:g} ({'paper' if name in overrides else 'pipeline'})\n"
        for name, value in sorted(thresholds.items())
    )
    report = (
        f"# Reproduction of a published analysis\n\n"
        f"- paper: {plan.paper.paper.title}\n"
        f"- doi: {plan.paper.paper.doi or 'n/a'}\n"
        f"- pipeline: {pipeline.name} @ {pipeline.nextflow.revision}\n"
        f"- reference: {resolved.sha256 if resolved else 'n/a'}\n"
        f"- thresholds in effect:\n{threshold_lines}\n" + report
    )
    if out_dir is not None:
        # Explicit artifact directory: drop the previous run's evidence only
        # now — a run that failed before this point must not destroy the last
        # successful report.
        for stale in ("report.md", "reproduction.json", "ro-crate-metadata.json"):
            (output_root / stale).unlink(missing_ok=True)
    report_path = output_root / "report.md"
    report_path.write_text(report, encoding="utf-8")
    result.report_path = report_path

    crate_files = [
        candidate
        for candidate in (
            run_work_dir / "params.yaml",
            run_work_dir / "trace.txt",
            run_work_dir / "runner.log",
            plan.paper_dir / "paper.yaml",
        )
        if candidate.is_file()
    ]
    # The reproduction is a stored plan with a verified RunRecord: its crate is
    # built from those facts (plan, run, frozen output digests, environment),
    # not only from params/files/verdict. The facts document and the traces it
    # references travel with the crate, so the run directory is self-contained.
    facts = build_agent_facts(
        store,
        session,
        plan=execution_plan,
        environment={
            "nextflow_profile": nf_config.profile,
            "nextflow_binary": nf_config.nextflow_path or "nextflow",
        },
    )
    facts_name, facts_sha, crate_traces = _facts_evidence(facts, output_root)
    crate = build_crate(
        session,
        [],
        params=dict(plan.paper.analysis.parameters),
        files=crate_files,
        verdict=verdict.verdict.value,
        thresholds=thresholds,
        facts=facts,
        facts_file=facts_name,
        facts_sha256=facts_sha,
        traces=crate_traces,
    )
    crate_dir = save_crate(crate, output_root)
    try:
        validate_crate(crate_dir)
    except Exception as exc:  # rocrate is optional; never fail the verdict on it
        logger.warning("RO-Crate validation failed: %s", exc)
    result.crate_path = Path(crate_dir)

    manifest = {
        "paper": plan.paper.paper.model_dump(),
        "pipeline": pipeline.name,
        "revision": pipeline.nextflow.revision,
        "reference_sha256": resolved.sha256 if resolved else None,
        # The durable evidence of this reproduction: the stored plan revision
        # and the verified run, both readable from run_dir/run.db.
        "plan_id": execution_plan.plan_id,
        "plan_revision": execution_plan.revision,
        "run_id": run_id,
        "params": plan.paper.analysis.parameters,
        "inputs": inputs,
        "verdict": verdict.verdict.value,
        "metrics": [
            {"name": m.name, "value": m.value, "threshold": m.threshold, "passed": m.passed}
            for m in verdict.metrics
        ],
    }
    (output_root / "reproduction.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    echo(f"report:   {report_path}")
    result.exit_code = 0 if verdict.verdict in SUCCESS_VERDICTS else 1
    return result
