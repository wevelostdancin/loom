# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""Loom CLI (typer): run / validate / pipelines / serve (tech-spec §1, T0.10).

``loom run`` executes an analysis.yaml through ``SessionRunnerService`` —
the same single execution path the HTTP server uses (plan §4.1): the session
is created in the durable store, dispatched by the queue worker, graph steps
stream to stdout as ``[step]`` lines, HITL interrupts (§4) are resolved
interactively via confirm/comment prompts, and the provenance report is
printed from the artifact store at the end. Synchronous, no server involved.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from typing import Any

import typer
import yaml

from loom import __version__
from loom.cli.provenance_cmd import provenance_app
from loom.cli.references_cmd import references_app
from loom.core.config import LoomConfig
from loom.doctor import as_dict, run_checks
from loom.registry.enums import AnalysisType
from loom.registry.index import RegistryIndex
from loom.registry.loader import (
    AnalysisSpec,
    load_analysis,
    load_pipeline,
    validate_analysis_against_pipeline,
)
from loom.registry.scaffold import scaffold_pipeline

app = typer.Typer(
    name="loom",
    help="Reproducible agro/biotech analysis platform with audit.",
    invoke_without_command=True,
    no_args_is_help=False,
)

pipeline_app = typer.Typer(
    name="pipeline",
    help="Create and inspect pipeline manifests (pipelines/<slug>/pipeline.yaml).",
    no_args_is_help=True,
)
app.add_typer(pipeline_app, name="pipeline")

audit_app = typer.Typer(
    name="audit",
    help="Verify the tamper-evident audit journal.",
    no_args_is_help=True,
)
app.add_typer(audit_app, name="audit")

app.add_typer(references_app, name="references")
app.add_typer(provenance_app, name="provenance")


def _build_llm(config: LoomConfig) -> Any:
    """Create the chat model for ``loom run`` (tests monkeypatch this)."""
    from loom.llm.factory import get_llm

    return get_llm(config=config)


def _build_step_runner(config: LoomConfig) -> Any:
    """Return an optional StepRunner override for ``loom run`` (tests monkeypatch).

    None keeps the production runner (NextflowStepRunner, built by the session
    service from the session registry and Nextflow config).
    """
    return None


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"loom {__version__}")
        raise typer.Exit()


#: ``loom serve`` defaults, reused by the bare ``loom`` launcher (spec §4).
_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8000

#: Seconds between the server start and the browser open (spec §4).
_BROWSER_OPEN_DELAY_S = 0.8

#: Fail-closed answer for native Windows (spec §5): no sandbox, no bash tools.
_WSL2_INSTRUCTION = (
    "native Windows is not supported (spec §5): use WSL2 or Docker Desktop.\n"
    "  WSL2 (all features): in an elevated PowerShell run `wsl --install`, open "
    "the Ubuntu shell, clone the repository there and run `loom` "
    "(or `uv tool install .`).\n"
    "  Docker Desktop: run the compose stack from README.md.\n"
    "Nothing was started."
)


def _refuse_native_windows() -> bool:
    """Print the WSL2 instruction and return True on native Windows (spec §5)."""
    if sys.platform != "win32":
        return False
    typer.echo(f"error: {_WSL2_INSTRUCTION}", err=True)
    return True


def _browser_url(host: str, port: int) -> str:
    """URL the launcher opens: a wildcard bind is reachable on loopback only."""
    reachable = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    return f"http://{reachable}:{port}/"


def _browser_open_enabled(flag: bool | None, configured: bool | None) -> bool:
    """Resolve ``--open`` / ``--no-open`` / ``LOOM_OPEN_BROWSER`` (spec §4).

    ``--no-open`` and ``LOOM_OPEN_BROWSER=0`` are hard vetoes (a server
    deployment must never pop a browser); ``--open``, ``LOOM_OPEN_BROWSER=1``
    or the bare ``loom`` launcher (``flag=True``) open it.
    """
    if flag is False or configured is False:
        return False
    return flag is True or configured is True


def _schedule_browser_open(host: str, port: int) -> None:
    """Open the web UI shortly after uvicorn binds (spec §4).

    The timer is a daemon thread: a browser that cannot start never keeps the
    server (or a test) alive.
    """
    url = _browser_url(host, port)
    timer = threading.Timer(_BROWSER_OPEN_DELAY_S, webbrowser.open, args=(url,))
    timer.daemon = True
    timer.start()


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the loom version and exit.",
    ),
) -> None:
    """Loom command-line interface.

    Without a subcommand, ``loom`` starts the server (``loom serve``) and opens
    the web UI in the default browser (spec §4); ``--no-open`` or
    ``LOOM_OPEN_BROWSER=0`` keep it closed.
    """
    if ctx.invoked_subcommand is None:
        serve(
            host=_DEFAULT_HOST,
            port=_DEFAULT_PORT,
            registry_path=None,
            no_worker=False,
            open_browser=True,
        )


@app.command()
def run(
    analysis: Path = typer.Argument(
        ..., exists=True, dir_okay=False, readable=True, help="Path to analysis.yaml."
    ),
    db: Path | None = typer.Option(
        None, help="Override the sqlite database path (checkpoints + sessions)."
    ),
    task: str | None = typer.Option(
        None,
        "--task",
        help=(
            "Natural-language task for the agent — required when "
            "analysis.yaml has `pipeline: null`."
        ),
    ),
) -> None:
    """Run an analysis.yaml through SessionRunnerService (the server's single path).

    The session is created in the durable store, dispatched by the queue
    worker and executed by the same ``SessionRunnerService`` the HTTP API
    uses — no bespoke graph loop. Graph steps stream to stdout as ``[step]``
    lines, HITL interrupts (§4) are resolved interactively (approve / reject
    with a comment) and the provenance report is printed from the artifact
    store at the end. Exit 0 on success, 1 on validation or pipeline failure.
    """
    try:
        spec = load_analysis(analysis)
    except (yaml.YAMLError, ValueError) as exc:
        typer.echo(f"invalid analysis.yaml: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    config = LoomConfig()
    if db is not None:
        config.db_path = str(db)

    if spec.pipeline is not None:
        # Fail fast with readable errors before the dispatch (inside the
        # service a bad pipeline/reference would only mark the session
        # failed in the worker log).
        index = RegistryIndex(config.registry_path)
        try:
            pipeline = index.get(spec.pipeline)
        except KeyError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        errors = validate_analysis_against_pipeline(spec, pipeline)
        if errors:
            typer.echo(f"analysis does not match pipeline '{pipeline.name}':", err=True)
            for error in errors:
                typer.echo(f"  - {error}", err=True)
            raise typer.Exit(code=1)
        typer.echo(
            f"pipeline: {pipeline.name} {pipeline.version} "
            f"(source: {pipeline.nextflow.pipeline}@{pipeline.nextflow.revision})"
        )
    elif not task:
        # Agent path: no explicit pipeline — the agent conversation needs a
        # natural-language task to work from.
        typer.echo(
            "no explicit pipeline in analysis.yaml: the agent "
            "requires --task (a natural-language task description)",
            err=True,
        )
        raise typer.Exit(code=1)

    typer.echo("inputs:")
    for name, value in spec.inputs.items():
        typer.echo(f"  {name}: {value}")
    typer.echo("parameters:")
    for name, value in spec.parameters.items():
        typer.echo(f"  {name}: {value}")
    if spec.reference is not None:
        typer.echo(
            f"reference: {spec.reference.organism}/{spec.reference.assembly} "
            f"({spec.reference.source} {spec.reference.source_release})"
        )

    _execute_analysis(
        spec,
        config,
        analysis_yaml=analysis.read_text(encoding="utf-8"),
        task_text=task,
        manifest_dir=analysis.parent.resolve(),
    )


def _execute_analysis(
    spec: AnalysisSpec,
    config: LoomConfig,
    *,
    analysis_yaml: str,
    task_text: str | None,
    manifest_dir: Path,
) -> None:
    """Run the session through ``SessionRunnerService`` — the server's single path.

    No bespoke graph loop (plan §4.1): the session is created in the durable
    ``SessionStore``, dispatched by the queue worker (``run_once``, same as
    ``POST /sessions/{id}/task``) and driven by the same service the HTTP
    API uses. HITL pauses are resolved interactively through the service;
    the report is read from the artifact store at the end.
    """
    from loom.queue.worker import INTERACTIVE_PRIORITY, run_once
    from loom.server.runner_service import SessionRunnerService
    from loom.store import SessionStore

    # spec.session is a human-readable label; the session_id must be unique per
    # run so re-running the same analysis never resumes an old session (T7.3).
    session_id = f"{spec.session}-{uuid.uuid4().hex[:8]}"
    store = SessionStore(config.db_path)
    service = None
    session_status: str | None = None
    report: str | None = None
    try:
        service = SessionRunnerService(
            store,
            config,
            llm=_build_llm(config),
            step_runner=_build_step_runner(config),
        )
        store.create_session(
            session_id,
            source="cli",
            task_text=task_text,
            analysis_yaml=analysis_yaml,
            manifest_dir=str(manifest_dir),
            mode="reproduce" if spec.pipeline else "explore",
            actor=config.actor,
            pipeline_name=spec.pipeline,
        )
        store.enqueue(session_id, INTERACTIVE_PRIORITY)
        run_once(store, service, config)  # worker dispatch — same as the server
        if _session_status(store, session_id) == "pending":
            raise RuntimeError("queue dispatch did not start the session")
        cursor = 0
        while True:
            service.wait(session_id)
            cursor = _print_new_steps(store, session_id, cursor)
            session_status = _session_status(store, session_id)
            if session_status != "waiting_hitl":
                break
            _resolve_hitl_interactively(store, service, session_id)
        report = _read_report(store, config, session_id)
    except Exception as exc:
        typer.echo(f"run failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        if service is not None:
            service.shutdown(wait=False)
        store.close()

    if session_status == "failed":
        typer.echo(f"run failed: session {session_id} failed", err=True)
        raise typer.Exit(code=1)
    if report:
        typer.echo(report)


def _session_status(store: Any, session_id: str) -> str:
    """Session lifecycle status, or ``""`` for an unknown session.

    ``store.get_session`` returns ``None`` for an unknown id; the CLI treats
    that as "not pending" instead of raising ``TypeError`` on subscripting.
    """
    session = store.get_session(session_id)
    return str(session["status"]) if session else ""


def _print_new_steps(store: Any, session_id: str, cursor: int) -> int:
    """Echo new stage/agent_step events as ``[step]`` lines (§8 event log).

    Returns the advanced event cursor (``get_events`` ``after_seq`` semantics).
    """
    for row in store.get_events(session_id, after_seq=cursor):
        cursor = row["seq"]
        if row["kind"] not in {"stage", "agent_step"}:
            continue
        payload = json.loads(row["payload"])
        typer.echo(f"[step] {payload.get('node')}")
    return cursor


def _resolve_hitl_interactively(store: Any, service: Any, session_id: str) -> None:
    """Resolve one HITL pause via terminal prompts, through the service (§4).

    Approve resumes the graph via :meth:`SessionRunnerService.approve`;
    reject writes the comment via :meth:`SessionRunnerService.reject` (the
    approve node turns it into a HumanMessage and the flow returns to the
    previous stage).
    """
    pending = store.get_pending(session_id) or {}
    hitl_type = pending.get("type") or "unknown"
    typer.echo(f"[hitl] awaiting approval: {hitl_type}")
    if pending.get("content"):
        typer.echo(str(pending["content"]))
    if typer.confirm("Approve?"):
        service.approve(session_id, hitl_type)
    else:
        comment = typer.prompt("Rejection comment")
        service.reject(session_id, hitl_type, comment)


def _read_report(store: Any, config: LoomConfig, session_id: str) -> str | None:
    """Read the Markdown provenance report from the artifact store (WP5, §14.2).

    ``None`` when the session has no report (no ``ground_truth`` in
    analysis.yaml — no verdict was computed) or the artifact is missing.
    """
    from loom.provenance.artifacts import LocalStore

    key = next(
        (row["minio_key"] for row in store.get_artifacts(session_id) if row["kind"] == "report"),
        None,
    )
    if key is None:
        return None
    artifacts = LocalStore(config.artifact_root)
    if not artifacts.exists(key):
        return None
    return artifacts.read_bytes(key).decode("utf-8")


@app.command()
def validate(
    path: Path = typer.Argument(
        ...,
        exists=True,
        dir_okay=False,
        readable=True,
        help="Path to analysis.yaml or pipeline.yaml.",
    ),
) -> None:
    """Validate an analysis.yaml or pipeline.yaml against the schema.

    Exit 0 on success, 1 with a readable error otherwise.
    """
    pipeline_error: str | None = None
    analysis_error: str | None = None
    paper_error: str | None = None
    try:
        load_pipeline(path)
    except (yaml.YAMLError, ValueError) as exc:
        pipeline_error = str(exc)
    try:
        load_analysis(path)
    except (yaml.YAMLError, ValueError) as exc:
        analysis_error = str(exc)
    try:
        from loom.registry.paper import load_paper

        load_paper(path)
    except (yaml.YAMLError, ValueError) as exc:
        paper_error = str(exc)

    if pipeline_error and analysis_error and paper_error:
        typer.echo(f"invalid YAML spec: {path}", err=True)
        typer.echo(f"  as pipeline.yaml: {pipeline_error}", err=True)
        typer.echo(f"  as analysis.yaml: {analysis_error}", err=True)
        typer.echo(f"  as paper.yaml: {paper_error}", err=True)
        raise typer.Exit(code=1)
    kind = (
        "pipeline" if pipeline_error is None else "analysis" if analysis_error is None else "paper"
    )
    typer.echo(f"ok: {path} is a valid {kind} spec (schema_version 1)")


@app.command("pipelines")
def pipelines() -> None:
    """List the pipeline registry (name, version, analysis_type, description)."""
    index = RegistryIndex(LoomConfig().registry_path)
    for entry in index.all_entries():
        typer.echo(
            f"{entry.name:<24} {entry.tier:<9} {entry.status:<9} {entry.version:<10} "
            f"{entry.analysis_type.value:<16} {entry.description}"
        )
    for path, message in index.errors():
        typer.echo(f"invalid pipeline skipped: {path}: {message}", err=True)


@pipeline_app.command("new")
def pipeline_new(
    slug: str = typer.Argument(..., help="Pipeline name; also the directory under --dir."),
    analysis_type: AnalysisType = typer.Option(
        ...,
        "--analysis-type",
        "-t",
        help="Analysis type that shapes the scaffold (its metrics and thresholds).",
    ),
    nextflow: str = typer.Option(
        "", "--nextflow", help="nf-core pipeline (default: the pin of an existing one)."
    ),
    revision: str = typer.Option(
        "", "--revision", help="Pinned revision (default: the pin of an existing one)."
    ),
    organism: list[str] = typer.Option(
        [], "--organism", help="Organism scope; repeat the flag for several."
    ),
    description: str = typer.Option("", "--description", help="One-line description."),
    dir_: Path = typer.Option(
        Path("pipelines"), "--dir", help="Registry directory that receives <slug>/."
    ),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing manifest."),
) -> None:
    """Create a valid pipeline manifest from a reviewed template.

    The scaffold inherits the Nextflow pin, input types, thresholds and outputs
    of an existing manifest with the same analysis type, so a new pipeline
    starts green and only needs the paper-specific fields filled in.
    """
    try:
        manifest = scaffold_pipeline(
            slug,
            analysis_type=analysis_type,
            pipelines_dir=dir_,
            nextflow=nextflow or None,
            revision=revision or None,
            organism_scope=organism,
            description=description or None,
            force=force,
        )
    except (FileExistsError, ValueError) as exc:
        typer.echo(f"cannot scaffold pipeline: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"created {manifest}")
    typer.echo(f"created {manifest.parent / 'README.md'}")
    typer.echo(f"next: fill the TODO fields, then `loom validate {manifest}`")
    typer.echo(
        "the manifest is a draft: approve it in the UI or "
        f"POST /pipelines/{manifest.parent.name}/approve"
    )


@app.command()
def reproduce(
    paper: Path = typer.Argument(
        ...,
        exists=True,
        dir_okay=False,
        readable=True,
        help="Path to paper.yaml (see papers/_template).",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Only run the pre-flight checks (pipeline, params, inputs, reference, expected results).",
    ),
    profile: str | None = typer.Option(
        None,
        "--profile",
        help="Nextflow profile override, e.g. 'test,docker' (default: config nextflow.profile).",
    ),
    work_dir: Path | None = typer.Option(
        None,
        "--work-dir",
        help="Parent directory for the per-run directory (default: <paper dir>/runs/<session>).",
    ),
    out_dir: Path | None = typer.Option(
        None,
        "--out-dir",
        help="Where report.md / ro-crate / reproduction.json go (default: --work-dir).",
    ),
    timeout_s: float | None = typer.Option(
        None,
        "--timeout",
        help="Hard cap in seconds for the Nextflow run (default: no cap).",
    ),
) -> None:
    """Reproduce a published analysis described by a paper manifest.

    Never guesses: the pipeline, parameters and reference come from
    ``paper.yaml``; the verdict is computed from the article's own expected
    results. Exit 0 = reproduced, 1 = run failed or not reproduced,
    2 = manifest not ready (fix the FAIL rows, no compute spent).
    """
    from loom.reproduce.run import reproduce as run_reproduction

    result = run_reproduction(
        paper,
        dry_run=dry_run,
        profile=profile,
        work_dir=work_dir,
        out_dir=out_dir,
        timeout_s=timeout_s,
        echo=typer.echo,
    )
    raise typer.Exit(code=result.exit_code)


@app.command()
def doctor(
    json_output: bool = typer.Option(False, "--json", help="Machine-readable report."),
    papers: Path = typer.Option(Path("papers"), "--papers", help="Directory of paper manifests."),
) -> None:
    """Check that this machine can run a real paper test.

    Probes the interpreter, Nextflow, Java, the Docker daemon (when the profile
    needs it), the reference registry and cache, and counts paper manifests that
    would pass the pre-flight right now. The launcher probes answer spec §4:
    is the SPA built, is the platform sandbox available, is this a checkout
    with an origin, and is a login (``auth.json`` or ``LOOM_API_TOKEN``)
    configured. Exit code 1 means a hard blocker; native Windows prints the
    WSL2 instruction instead (spec §5).
    """
    if _refuse_native_windows():
        raise typer.Exit(code=1)
    checks = run_checks(LoomConfig(), papers)
    payload = as_dict(checks)
    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for check in checks:
            typer.echo(f"{check.status.upper():<5} {check.name:<16} {check.detail}")
            if check.hint and check.status != "ok":
                typer.echo(f"      fix: {check.hint}")
        failures = sum(check.status == "fail" for check in checks)
        typer.echo(f"\n{'ready' if payload['ok'] else 'not ready'} ({failures} blocker(s))")
    if not payload["ok"]:
        raise typer.Exit(1)


@app.command()
def update(
    skip_drain: bool = typer.Option(
        False,
        "--skip-drain",
        help="The server was already drained; skip the POST /system/drain step.",
    ),
) -> None:
    """Update this checkout: backup, drain, pull, sync, build the web UI.

    The server never updates itself over HTTP: the browser button is gone and
    this command is the host-side entry point. It runs scripts/update.sh from
    the checkout the CLI belongs to, with the paths this deployment actually
    uses, and prints every step. Restarting the server is a separate step
    (scripts/loom-serve.sh or systemd); active Nextflow runs are resumed from
    their work dirs after the restart.
    """
    if _refuse_native_windows():
        raise typer.Exit(code=1)
    config = LoomConfig()
    if config.deploy_kind == "docker":
        typer.echo(
            "this is a container deployment: rebuild the image on the host instead:\n"
            "  docker compose build && docker compose up -d",
            err=True,
        )
        raise typer.Exit(code=1)
    root = Path(__file__).resolve().parents[2]
    script = root / "scripts" / "update.sh"
    if not script.is_file():
        typer.echo(
            f"no update script at {script}: run the update from a git checkout, "
            "or rebuild the container on the host",
            err=True,
        )
        raise typer.Exit(code=1)
    env = dict(os.environ)
    env.update(
        {
            "LOOM_DB_PATH": str(Path(config.db_path).expanduser().resolve()),
            "LOOM_BACKUPS_DIR": str(Path(config.backups_dir).expanduser().resolve()),
            "LOOM_ARTIFACT_ROOT": str(Path(config.artifact_root).expanduser().resolve()),
            "LOOM_PYTHON": sys.executable,
        }
    )
    argv = ["bash", str(script)]
    if skip_drain:
        argv.append("--skip-drain")
    completed = subprocess.run(argv, cwd=str(root), env=env, check=False)
    if completed.returncode != 0:
        raise typer.Exit(code=completed.returncode)
    typer.echo("update complete: restart the server (scripts/loom-serve.sh or systemd)")


@app.command("update-agent")
def update_agent(
    host: str = typer.Option("0.0.0.0", help="Bind host (internal compose network)."),
    port: int = typer.Option(8099, help="Bind port."),
    image: str = typer.Option("", help="Image to track (default LOOM_UPDATE_IMAGE)."),
    compose_project: str = typer.Option(
        "", help="Compose project (default LOOM_COMPOSE_PROJECT or loom)."
    ),
    compose_file: Path | None = typer.Option(
        None, help="Fallback compose file (default LOOM_COMPOSE_FILE)."
    ),
    repo_dir: Path | None = typer.Option(
        None, help="Project directory that holds .env (default LOOM_REPO_DIR)."
    ),
    state_file: Path | None = typer.Option(
        None, help="State JSON path (default LOOM_UPDATE_STATE)."
    ),
    api_url: str = typer.Option("", help="API base URL for health probes (LOOM_API_URL)."),
    token: str = typer.Option("", help="Shared secret (default LOOM_UPDATER_TOKEN)."),
    health_timeout_s: float = typer.Option(
        180.0, help="How long a recreated api may take to answer /health."
    ),
) -> None:
    """Run the internal updater service used by a Docker deployment.

    The service is a compose sibling of api and worker: it owns the Docker
    socket and the host checkout (read-only, for .env), pulls the image the CI
    publishes and recreates api/worker with docker compose up -d --no-deps.
    The browser button only reaches it through POST /system/update; it never
    listens on a published port.
    """
    resolved_image = (image or os.getenv("LOOM_UPDATE_IMAGE", "")).strip()
    if not resolved_image:
        typer.echo(
            "LOOM_UPDATE_IMAGE is not set: the updater has no image to track",
            err=True,
        )
        raise typer.Exit(code=1)
    from loom.update.agent import AgentConfig
    from loom.update.server import run_agent

    resolved_project = (compose_project or os.getenv("LOOM_COMPOSE_PROJECT", "loom")).strip()
    config = AgentConfig(
        image=resolved_image,
        compose_project=resolved_project or "loom",
        compose_file=compose_file
        or Path(os.getenv("LOOM_COMPOSE_FILE", "/app/docker-compose.yml")),
        repo_dir=repo_dir or Path(os.getenv("LOOM_REPO_DIR", "/repo")),
        state_file=state_file or Path(os.getenv("LOOM_UPDATE_STATE", "/data/update-state.json")),
        api_url=(api_url or os.getenv("LOOM_API_URL", "http://api:8000")).rstrip("/"),
        token=token or os.getenv("LOOM_UPDATER_TOKEN", ""),
        # A private GHCR package needs its own credentials: the updater runs
        # in a container and cannot see the host docker login or keychain.
        registry_user=os.getenv("LOOM_GHCR_USER", ""),
        registry_token=os.getenv("LOOM_GHCR_TOKEN", ""),
        health_timeout_s=health_timeout_s,
    )
    run_agent(config, host=host, port=port)


@app.command()
def serve(
    host: str = typer.Option(_DEFAULT_HOST, help="Bind host."),
    port: int = typer.Option(_DEFAULT_PORT, help="Bind port."),
    registry_path: Path | None = typer.Option(
        None, help="Override the pipeline registry directory."
    ),
    no_worker: bool = typer.Option(
        False, "--no-worker", help="Disable the background queue worker (WP7, §9.2)."
    ),
    open_browser: bool | None = typer.Option(
        None,
        "--open/--no-open",
        help=(
            "Open the web UI in the default browser once the server is up "
            "(default: LOOM_OPEN_BROWSER; the bare `loom` launcher always opens)."
        ),
    ),
) -> None:
    """Serve the Loom HTTP API (uvicorn) with the queue worker (WP7, §9.2).

    The worker drains the durable queue (interactive priority 0 < batch 10,
    max_concurrent_runs from the config) in a daemon thread; ``--no-worker``
    disables it (sessions stay queued and pending until the next start).
    ``--open`` opens the web UI in the browser shortly after the bind;
    ``--no-open`` (or ``LOOM_OPEN_BROWSER=0``) is the server-deployment opt-out.
    """
    if _refuse_native_windows():
        raise typer.Exit(code=1)
    try:
        import uvicorn
    except ImportError as exc:
        typer.echo("uvicorn is not installed — run: pip install uvicorn", err=True)
        raise typer.Exit(code=1) from exc

    from loom.queue.worker import start_worker_thread
    from loom.server.api import configure_json_logging, create_app, require_secure_bind
    from loom.server.auth import auth_configured, make_record, save_auth

    configure_json_logging()  # T15: one-JSON-per-line logs with request ids
    config = LoomConfig()
    if registry_path is not None:
        config.registry_path = str(registry_path)
    try:
        # P0-1 (post-review hardening): never serve an unauthenticated
        # non-loopback bind — the agent runs LLM-generated code in-process.
        require_secure_bind(host, config)
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    # Spec §3.1: first start without a password prints one once, so a network
    # client can log in. Loopback callers never need it (spec §3.2). Only a
    # missing file is generated: a corrupt one is refused (fail closed) rather
    # than silently replaced with a fresh password.
    try:
        has_password = auth_configured(config.auth_file)
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if not has_password:
        if config.setup_allowed:
            # First-run setup (``LOOM_SETUP=1``, the Docker Desktop path): the
            # browser creates the account, so nothing is generated, written or
            # printed here — a generated secret in the logs is exactly what the
            # setup screen replaces.
            typer.echo(
                f"first run: open {_browser_url(host, port)} and create the account "
                "(no password was generated)"
            )
        else:
            generated = secrets.token_urlsafe(12)
            save_auth(Path(config.auth_file), make_record(config.actor or "loom", generated))
            typer.echo(
                f"web UI password for {config.actor!r} (shown once; change it: "
                f"`loom set-password`): {generated}"
            )
    application = create_app(config)

    worker_thread = None
    stop_event = None
    if not no_worker:
        worker_thread, stop_event = start_worker_thread(
            application.state.store, application.state.service, config
        )
    # Tell the operator where the browser UI lives (and why it may be absent):
    # a missing dist is a 503 on `/` only, never an API failure.
    if (Path(config.webapp_dist) / "index.html").is_file():
        typer.echo(f"Loom web UI: http://{host}:{port}/")
    else:
        typer.echo(
            "web UI is not built — run `npm --prefix webapp ci && npm --prefix webapp run build`"
            " (the JSON API below still works)",
            err=True,
        )
    try:
        if _browser_open_enabled(open_browser, config.open_browser):
            _schedule_browser_open(host, port)
        uvicorn.run(application, host=host, port=port)
    finally:
        if stop_event is not None and worker_thread is not None:
            stop_event.set()
            worker_thread.join(timeout=5.0)
        application.state.service.shutdown()


@app.command("set-password")
def set_password(
    username: str = typer.Option(
        "", help="Account name for the password file (default: LOOM_ACTOR)."
    ),
) -> None:
    """Set the single-user web password (``~/.loom/auth.json``, mode 0600).

    Prompted twice without echo; a mismatch or an empty password changes
    nothing. The bearer token keeps working for machines (spec §3.2).
    """
    import getpass

    from loom.server.auth import make_record, save_auth

    config = LoomConfig()
    account = username or config.actor or "loom"
    password = getpass.getpass("Password: ")
    if not password:
        typer.echo("error: the password must not be empty", err=True)
        raise typer.Exit(code=1)
    confirm = getpass.getpass("Repeat password: ")
    if password != confirm:
        typer.echo("error: the passwords do not match — nothing was written", err=True)
        raise typer.Exit(code=1)
    target = Path(config.auth_file).expanduser()
    save_auth(target, make_record(account, password))
    typer.echo(f"password set for {account!r}: {target}")


@app.command()
def worker(
    interval_s: float = typer.Option(1.0, help="Idle poll interval in seconds."),
) -> None:
    """Run the queue worker loop (WP7, §9.2) without the HTTP API.

    Used by docker-compose to scale workers independently of the API
    process; both share the durable sqlite queue (§11).
    """
    from loom.queue.worker import worker_loop
    from loom.server.api import configure_json_logging
    from loom.server.runner_service import SessionRunnerService
    from loom.store import SessionStore

    configure_json_logging()  # T15: one-JSON-per-line logs
    config = LoomConfig()
    store = SessionStore(config.db_path)
    # The worker drives both runtimes through the one plan executor.
    service = SessionRunnerService(store, config)
    try:
        worker_loop(store, service, config, interval_s=interval_s)
    finally:
        service.shutdown()
        store.close()


def _dev_commands(root: Path, host: str, port: int) -> list[list[str]]:
    """The two long-running commands of `loom dev`: API autoreload and the SPA.

    The API is started as `python -m uvicorn` with the application factory, so
    uvicorn's own reloader watches the checkout. The SPA runs through
    `npm --prefix webapp run dev` (the Vite dev server proxies /api to the API).
    """
    return [
        [
            sys.executable,
            "-m",
            "uvicorn",
            "loom.server.api:create_app",
            "--factory",
            "--reload",
            "--host",
            host,
            "--port",
            str(port),
        ],
        ["npm", "--prefix", str(root / "webapp"), "run", "dev"],
    ]


def _run_dev_commands(commands: list[list[str]], *, cwd: Path) -> int:
    """Run the commands side by side; Ctrl-C stops both. Returns the exit code.

    The first process that exits on its own ends the session (a crashed API
    should not leave a dev server running unnoticed). On Ctrl-C every child is
    terminated, then killed if it does not stop within the grace period.
    """
    processes = [subprocess.Popen(argv, cwd=str(cwd)) for argv in commands]
    try:
        while True:
            for process in processes:
                code = process.poll()
                if code is not None:
                    return code
            time.sleep(0.2)
    except KeyboardInterrupt:
        return 0
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


@app.command()
def dev(
    host: str = typer.Option("127.0.0.1", help="Bind host for the API."),
    port: int = typer.Option(8000, help="Bind port for the API."),
) -> None:
    """Run the API with autoreload and the SPA dev server side by side.

    One command for development: uvicorn --reload watches the Python code and
    `npm --prefix webapp run dev` serves the SPA with hot reload. A missing
    piece (npm, webapp/node_modules, uvicorn) is a warning with the fix, not a
    failure. Ctrl-C stops both processes.
    """
    if _refuse_native_windows():
        raise typer.Exit(code=1)
    root = Path(__file__).resolve().parents[2]
    webapp = root / "webapp"
    if not (webapp / "package.json").is_file():
        typer.echo(
            f"warning: no {webapp / 'package.json'}: the SPA dev server will not start",
            err=True,
        )
    elif not (webapp / "node_modules").is_dir():
        typer.echo(
            "warning: webapp/node_modules is missing: run `npm --prefix webapp ci`",
            err=True,
        )
    if shutil.which("npm") is None:
        typer.echo("warning: npm is not installed: the SPA dev server will not start", err=True)
    try:
        import uvicorn  # noqa: F401
    except ImportError:
        typer.echo("warning: uvicorn is not installed: the API will not start", err=True)
    typer.echo(f"API  http://{host}:{port}/ (autoreload)")
    typer.echo("SPA  http://127.0.0.1:5173/ (vite)")
    raise typer.Exit(code=_run_dev_commands(_dev_commands(root, host, port), cwd=root))


@app.command()
def gc(
    days: int = typer.Option(7, "--days", help="Only finished runs older than this many days."),
    apply_now: bool = typer.Option(
        False, "--apply", help="Delete for real; without it this is a dry run."
    ),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable plan."),
    envs: bool = typer.Option(
        False,
        "--envs",
        help="Reclaim unused dynamic environments (<artifact_root>/envs) instead of run work dirs.",
    ),
) -> None:
    """Reclaim finished-run work dirs or unused environments (dry run unless --apply).

    By default it deletes only the Nextflow work directories of terminal
    sessions: the session, its report, its RO-Crate, the corpus, the notebooks
    and the transcript are never touched. Every pruned run is recorded, so a
    later projection reports the recorded outcome instead of invalidating a
    success whose bytes were archived on purpose.

    With --envs it sweeps <artifact_root>/envs instead: an environment no
    session fact names (key "env:<name>") and older than --days is removed; a
    symlink is never followed or deleted.
    """
    from loom.gc import apply as gc_apply
    from loom.gc import apply_envs
    from loom.store import SessionStore

    if days < 1:
        raise typer.BadParameter("--days must be at least 1", param_hint="--days")
    config = LoomConfig()
    # Opening the store creates it: a dry run must not leave a database behind.
    if not Path(config.db_path).is_file():
        if envs:
            typer.echo(
                f"no database at {config.db_path}: cannot tell which environments are in use"
            )
        else:
            typer.echo(f"no database at {config.db_path}: nothing to reclaim")
        return
    store = SessionStore(config.db_path)
    try:
        if envs:
            plan = apply_envs(store, config, older_than_days=days, confirm=apply_now)
        else:
            plan = gc_apply(store, config, older_than_days=days, confirm=apply_now)
    finally:
        store.close()
    if json_output:
        typer.echo(json.dumps(plan, ensure_ascii=False, indent=2))
        return
    if not plan["items"]:
        typer.echo(
            "nothing to reclaim: every environment is referenced or recent"
            if envs
            else "nothing to reclaim: no finished run is old enough"
        )
        return
    label = "environment" if envs else "run"
    for item in plan["items"]:
        state = f"keep ({item['reason']})" if item["protected"] else "reclaimable"
        name = item["name"] if envs else item["run_id"]
        where = item["path"] if envs else item["work_dir"]
        typer.echo(f"  {state:<24} {name}  {item['size_bytes']} byte(s)  {where}")
    typer.echo(
        f"{plan['total']} {label}(s), {plan['protected']} protected, "
        f"{plan['reclaimable_bytes']} byte(s) reclaimable"
    )
    if plan["dry_run"]:
        typer.echo("nothing was deleted; re-run with --apply to reclaim")
    else:
        typer.echo(f"deleted {len(plan['deleted'])} {label}(s), {len(plan['failed'])} failed")
    if plan.get("failed"):
        raise typer.Exit(1)


@audit_app.command("verify")
def audit_verify() -> None:
    """Verify the HMAC chain of the audit journal.

    The journal is tamper-evident, not tamper-proof: a row changed, removed or
    inserted without the install key breaks the chain, but an attacker holding
    both the database and the key file can recompute it. Exits non-zero when the
    chain is broken or the key is missing, because an unverifiable journal is
    not a clean one.
    """
    from loom.store import SessionStore

    config = LoomConfig()
    db_path = Path(config.db_path)
    if not db_path.is_file():
        typer.echo(f"cannot verify: no database at {db_path}", err=True)
        raise typer.Exit(code=1)
    store = SessionStore(config.db_path)
    try:
        status = store.verify_audit_chain()
    finally:
        store.close()
    if status.ok:
        typer.echo(f"ok: {status.reason}")
        return
    typer.echo(f"BROKEN: {status.reason}", err=True)
    if status.broken_at is not None:
        typer.echo(f"  first bad row: id={status.broken_at}", err=True)
    if not status.key_present or "is not sealed" in status.reason:
        typer.echo(
            "  hint: restore the key file; a journal written before the HMAC chain can"
            " be accepted once with 'loom audit seal'",
            err=True,
        )
    raise typer.Exit(code=1)


@audit_app.command("seal")
def audit_seal() -> None:
    """Accept audit rows written before the HMAC chain existed (one-time upgrade).

    Opening a database never seals rows on its own: a journal whose hashes were
    stripped looks exactly like one written before the chain existed, and the
    verifier must not invent trust. Run this once after upgrading a deployment
    that already had audit history. A partly sealed journal is repaired only
    when its sealed prefix verifies; otherwise the command refuses and names the
    break.
    """
    from loom.store import AuditChainError, AuditKeyError, SessionStore

    config = LoomConfig()
    db_path = Path(config.db_path)
    if not db_path.is_file():
        typer.echo(f"cannot seal: no database at {db_path}", err=True)
        raise typer.Exit(code=1)
    store = SessionStore(config.db_path)
    try:
        try:
            sealed = store.seal_audit_journal()
        except (AuditChainError, AuditKeyError) as exc:
            typer.echo(f"refused: {exc}", err=True)
            raise typer.Exit(code=1) from exc
    finally:
        store.close()
    if sealed:
        typer.echo(f"sealed {sealed} audit row(s); run 'loom audit verify' to confirm")
        return
    typer.echo("nothing to seal: every audit row already carries a hash")


if __name__ == "__main__":  # python -m loom.cli.main
    app()
