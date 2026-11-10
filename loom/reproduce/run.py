"""Drive one paper reproduction end to end on the platform's one runtime.

'loom reproduce' used to be a third execution path: its own store, its own
compile step and its own finalize. It is now only a client of the one runtime.
The paper manifest becomes a stored session (mode="reproduce", data_dir and
manifest_dir = the paper directory) and SessionRunnerService drives it on the
same compile -> execute -> finalize path the server uses; this module waits for
the terminal status and projects the finished session back into the CLI
summary.

The pre-flight checklist (loom.reproduce.plan) still decides whether compute
may be spent at all, and it never executes anything.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import shutil
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from loom.core.config import LoomConfig
from loom.execution.ledger import RunLedger, RunRecord
from loom.provenance.verdict import MetricResult, Verdict, VerdictCategory, VerdictResult
from loom.registry.references import ResolvedReference, resolve_reference
from loom.reproduce.plan import ReproducePlan, build_plan, render_checklist
from loom.server.runner_service import STATE_FACT, SessionRunnerService
from loom.server.store import SessionStore

#: Verdicts that mean "the paper's result was reproduced".
SUCCESS_VERDICTS = {
    Verdict.REPRODUCED,
    Verdict.REPRODUCED_WITH_INTERVENTIONS,
}

Echo = Callable[[str], None]

#: Error codes of a run that hit its wall-clock cap instead of failing on its own.
_TIMEOUT_CODES = frozenset({"timeout", "timeout_unkillable"})


@dataclass
class ReproductionResult:
    """Outcome of one reproduction attempt (what the CLI prints and returns)."""

    exit_code: int
    plan: ReproducePlan | None = None
    run_id: str | None = None
    #: Per-invocation directory holding the Nextflow work dir and artifacts.
    run_dir: Path | None = None
    #: Nextflow work dir of the run.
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


def _tail(path: Path, lines: int = 20) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return "<no log>"


def _analysis_yaml(analysis: Any) -> str:
    """The stored analysis manifest the runtime parses back."""
    return yaml.safe_dump(
        analysis.model_dump(mode="json", exclude_none=True),
        sort_keys=False,
        allow_unicode=True,
    )


def _drive_config(
    config: LoomConfig,
    run_root: Path,
    *,
    profile: str | None,
    timeout_s: float | None,
) -> LoomConfig:
    """The config the session drive sees: this invocation's work dir and caps.

    The session runs under the deployment's store and artifact root, so its
    report and crate are registered like any other session's; only the
    intermediate work dir is per-invocation, and --timeout becomes the
    runtime's own wall-clock cap instead of being accepted and ignored.
    """
    nextflow = dataclasses.replace(
        config.nextflow,
        work_dir=str(run_root / "work"),
        profile=profile if profile is not None else config.nextflow.profile,
    )
    drive = dataclasses.replace(config, nextflow=nextflow)
    if timeout_s is not None:
        # Assigned after construction: __post_init__ re-reads the environment,
        # and the CLI flag must win over a deployment default.
        drive.run_timeout_seconds = float(timeout_s)
    return drive


def _latest_record(store: SessionStore, session_id: str) -> RunRecord | None:
    """The last RunRecord of the session (the projection's run), or None."""
    records = RunLedger(store).runs_for_session(session_id)
    return records[-1] if records else None


def _run_error(record: RunRecord | None) -> tuple[str | None, str | None]:
    """(error code, message) a failed attempt recorded, or (None, None)."""
    if record is None:
        return None, None
    detail = record.result if isinstance(record.result, Mapping) else {}
    code = detail.get("error_code")
    recorded = detail.get("error")
    return (
        str(code) if code else None,
        record.error or (str(recorded) if recorded else None),
    )


def _last_error(store: SessionStore, session_id: str) -> str | None:
    """The message of the last error event, or None.

    A session can fail after its pipeline succeeded (an unverified run, a
    missing audit trail): the terminal status alone does not say why, the
    published event does.
    """
    for event in reversed(store.get_events(session_id)):
        if event["kind"] != "error":
            continue
        try:
            payload = json.loads(event["payload"])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, Mapping):
            continue
        message = payload.get("error") or payload.get("code")
        if message:
            return str(message)
    return None


def _verdict_result(row: Mapping[str, Any]) -> VerdictResult:
    """Rebuild the CLI verdict from the durable verdict row.

    The finalizer owns the verdict; the CLI only reads it back. The per-metric
    evidence is the same JSON the inspector draws, so the summary and the UI
    cannot disagree.
    """
    metrics: list[MetricResult] = []
    raw = row.get("metrics")
    if isinstance(raw, str):
        with contextlib.suppress(json.JSONDecodeError):
            for item in json.loads(raw):
                if not isinstance(item, Mapping):
                    continue
                threshold = item.get("threshold")
                metrics.append(
                    MetricResult(
                        name=str(item.get("name")),
                        value=None if item.get("value") is None else float(item["value"]),
                        threshold=float("nan") if threshold is None else float(threshold),
                        passed=bool(item.get("passed")),
                        direction=str(item.get("direction") or "min"),
                    )
                )
    return VerdictResult(
        verdict=Verdict(str(row.get("verdict"))),
        metrics=tuple(metrics),
        interventions_count=int(row.get("interventions_count") or 0),
        category=VerdictCategory(str(row.get("category") or VerdictCategory.REPRODUCIBILITY.value)),
    )


def _print_verdict(verdict: VerdictResult, echo: Echo) -> None:
    echo("")
    echo(f"VERDICT: {verdict.verdict.value}")
    for metric in verdict.metrics:
        value = "n/a" if metric.value is None else f"{metric.value:.3f}"
        mark = "ok  " if metric.passed else "FAIL"
        echo(f"  {mark} {metric.name}: {value} (threshold {metric.threshold:g})")
    if verdict.explanation:
        echo(f"  explanation: {verdict.explanation}")


def _publish_evidence(
    artifact_root: str | Path,
    session_id: str,
    output_root: Path,
    manifest: Mapping[str, Any],
) -> tuple[Path | None, Path | None]:
    """Copy the finished session's report and crate into the run directory.

    The runtime registers the artifacts in the deployment store; a reproduction
    is also a self-contained directory (report, crate, facts, traces, summary),
    so the evidence travels with the paper. Nothing is copied unless the
    session reached done: a failed retry must not destroy the previous
    successful evidence.
    """
    source = Path(artifact_root) / "runs" / session_id
    if not source.is_dir():
        return None, None
    output_root.mkdir(parents=True, exist_ok=True)
    for item in sorted(source.iterdir()):
        if item.is_file():
            shutil.copyfile(item, output_root / item.name)
    (output_root / "reproduction.json").write_text(
        json.dumps(dict(manifest), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = output_root / "report.md"
    crate = output_root / "ro-crate-metadata.json"
    return (
        report if report.is_file() else None,
        output_root if crate.is_file() else None,
    )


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
    """Validate a paper manifest and, unless dry_run, run and judge it.

    The run is one stored session driven by SessionRunnerService: this function
    never compiles, executes or finalizes anything itself.

    Args:
        paper_path: Path to paper.yaml.
        config: Configuration; None -> LoomConfig from the env.
        dry_run: Only build and print the pre-flight checklist.
        profile: Nextflow profile override (e.g. test,docker).
        work_dir: Parent directory for the per-run directory; default
            <paper_dir>/runs/<session>.
        out_dir: Where the report and RO-Crate are copied; default
            <paper_dir>/runs/<session>/<run>.
        timeout_s: Hard cap for the Nextflow process; None keeps the
            deployment's run_timeout_seconds.
        echo: Line sink (tests pass a list append).

    Returns:
        ReproductionResult; exit_code is 0 for a successful reproduction (or a
        ready dry run), 1 for a failed run/unreproduced verdict, 2 for a
        manifest that is not ready to run.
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

    paper_dir = plan.paper_dir
    analysis = plan.paper.analysis
    if plan.paper.smoke:
        # Smoke mode proves the execution path only: tolerate the missing
        # reference and skip the verdict, but never silence the fact.
        analysis = analysis.model_copy(update={"reference": None})

    resolved: ResolvedReference | None = None
    if plan.reference_entry is not None and not plan.paper.smoke:
        # Fetch and verify before any compute: a corrupt or tampered reference
        # is a pre-flight failure, not a session that dies in the drive.
        try:
            resolved = resolve_reference(plan.reference_entry, config.reference_cache_dir)
        except (ValueError, OSError) as exc:
            echo(f"FAIL reference: {exc}")
            return ReproductionResult(exit_code=2, plan=plan, stage="reference", error=str(exc))
        echo(f"reference: {resolved.root} (cached={resolved.cached})")
    elif plan.paper.smoke and "test" not in config.nextflow.profile and profile is None:
        echo("note: smoke run - set LOOM_NEXTFLOW_PROFILE=test,docker (or --profile)")

    base_session = plan.paper.analysis.session
    # A fresh directory per invocation: reusing runs/<session> let a second run
    # (or a failed retry) keep the previous report.md and read the previous
    # work dir, which produced false "reproduced" verdicts. The random suffix
    # keeps two runs started in the same second apart; an explicit --work-dir
    # is a parent for the per-run directory for the same reason.
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_parent = Path(work_dir) if work_dir is not None else paper_dir / "runs" / base_session
    run_root = run_parent / f"{stamp}-{uuid.uuid4().hex[:6]}"
    run_root.mkdir(parents=True, exist_ok=False)
    output_root = Path(out_dir) if out_dir is not None else run_root
    output_root.mkdir(parents=True, exist_ok=True)

    # The session id is unique per invocation: the deployment store keeps every
    # reproduction as its own auditable session.
    session_id = f"{base_session}-{run_root.name}"
    drive_config = _drive_config(config, run_root, profile=profile, timeout_s=timeout_s)
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, drive_config)
    try:
        try:
            store.create_session(
                session_id,
                source="reproduce",
                task_text=f"Reproduce {plan.paper.paper.title}",
                analysis_yaml=_analysis_yaml(analysis),
                manifest_dir=str(paper_dir),
                mode="reproduce",
                data_dir=str(paper_dir),
                pipeline_name=plan.pipeline.name if plan.pipeline is not None else None,
                runtime="agent",
            )
            service.start_session(session_id)
        except (KeyError, OSError, RuntimeError, ValueError) as exc:
            echo(f"FAIL launch: {exc}")
            # A session that never started must not sit in the queue forever.
            with contextlib.suppress(Exception):
                store.delete_session(session_id)
            return ReproductionResult(exit_code=1, plan=plan, stage="launch", error=str(exc))
        echo(f"run:      {session_id}")

        try:
            service.wait(session_id)
        except Exception as exc:  # a drive thread that died must not hang the CLI
            echo(f"FAIL launch: {exc}")
            return ReproductionResult(exit_code=1, plan=plan, stage="launch", error=str(exc))

        row = store.get_session(session_id) or {}
        status = str(row.get("status") or "")
        state = store.get_fact(session_id, STATE_FACT) or {}
        record = _latest_record(store, session_id)
        run_id = record.run_id if record is not None else state.get("run_id")
        work_path = (
            Path(record.work_dir)
            if record is not None
            else Path(str(state.get("work_dir") or run_root / "work"))
        )
        echo(f"work dir: {work_path}")
        partial: dict[str, Any] = {
            "plan": plan,
            "run_id": run_id,
            "run_dir": run_root,
            "work_dir": work_path,
            "resolved_reference": resolved,
        }

        if status == "waiting_hitl":
            pending = store.get_pending(session_id) or {}
            gate = str(pending.get("type") or "review")
            echo(
                f"FAIL review: the reproduction paused at the {gate!r} gate;"
                " a human must answer it in the UI"
            )
            return ReproductionResult(
                exit_code=1,
                stage="review",
                error=f"waiting for a human decision: {gate}",
                **partial,
            )
        if status not in {"done", "failed"}:
            echo(f"FAIL run: the session ended in status {status!r} without a terminal outcome")
            return ReproductionResult(
                exit_code=1,
                stage="run",
                error=f"session ended in status {status!r}",
                **partial,
            )
        if status == "failed":
            error_code, record_error = _run_error(record)
            if error_code in _TIMEOUT_CODES:
                # A timed-out run has no exit code: report the cap that stopped
                # it, not a phantom exit status.
                echo(f"FAIL timeout: {record_error or 'the run exceeded its wall-clock cap'}")
                return ReproductionResult(
                    exit_code=1,
                    stage="run",
                    error=f"timeout: {record_error or 'wall-clock cap exceeded'}",
                    **partial,
                )
            exit_code = record.exit_code if record is not None else None
            if exit_code not in (None, 0):
                log_path = work_path / "runner.log"
                echo(f"FAIL pipeline exited {exit_code}; last lines of {log_path}:")
                echo(_tail(log_path))
                return ReproductionResult(
                    exit_code=1,
                    stage="run",
                    error=f"nextflow exit {exit_code}",
                    **partial,
                )
            message = _last_error(store, session_id) or record_error or "the session failed"
            echo(f"FAIL session: {message}")
            return ReproductionResult(exit_code=1, stage="run", error=message, **partial)

        echo("pipeline: exit 0")
        result = ReproductionResult(exit_code=0, stage="verdict", **partial)

        if plan.paper.smoke or analysis.expected_results is None:
            echo("verdict:  skipped (smoke run / no expected_results)")
        else:
            verdict_row = store.get_latest_verdict(session_id)
            if verdict_row is None:
                echo("verdict:  unavailable (the finalizer recorded no metric)")
            else:
                result.verdict = _verdict_result(verdict_row)
                result.metrics = list(result.verdict.metrics)
                _print_verdict(result.verdict, echo)

        active_plan = state.get("active_plan")
        plan_ref = active_plan if isinstance(active_plan, Mapping) else {}
        manifest = {
            "paper": plan.paper.paper.model_dump(mode="json"),
            "pipeline": plan.pipeline.name if plan.pipeline is not None else None,
            "revision": plan.pipeline.nextflow.revision if plan.pipeline is not None else None,
            "reference_sha256": resolved.sha256 if resolved is not None else None,
            "plan_id": plan_ref.get("plan_id"),
            "plan_revision": plan_ref.get("revision"),
            "run_id": run_id,
            "params": dict(analysis.parameters),
            "inputs": dict(analysis.inputs),
            "verdict": result.verdict.verdict.value if result.verdict is not None else None,
            "metrics": [
                {
                    "name": metric.name,
                    "value": metric.value,
                    "threshold": metric.threshold,
                    "passed": metric.passed,
                }
                for metric in result.metrics
            ],
        }
        result.report_path, result.crate_path = _publish_evidence(
            drive_config.artifact_root, session_id, output_root, manifest
        )
        if result.report_path is not None:
            echo(f"report:   {result.report_path}")
        result.exit_code = (
            0 if result.verdict is None or result.verdict.verdict in SUCCESS_VERDICTS else 1
        )
        return result
    finally:
        service.shutdown()
        store.close()
