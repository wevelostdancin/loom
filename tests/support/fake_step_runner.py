"""The one fake StepRunner the graph tests inject (Task 6b).

The session graph no longer launches through a launch function: every
analytical path compiles a plan and the PlanExecutor calls a StepRunner. These
tests need a runner that behaves like a successful Nextflow attempt without a
process, so this module owns the single implementation:

* it materialises every output the plan declares (a file at/above min_bytes, or
  a non-empty directory tree), so the executor's verification is real;
* it returns a positive pid, which the ledger requires before it freezes the
  outputs of a RUNNING record;
* it can be told to fail, to fail a number of times first, to look like an OOM
  kill, or to block until released.

Tests that used to assert on a fake launch function assert on this runner's
`calls` instead: one call is one launched attempt.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from loom.execution.executor import CancellationToken, StepExecution
from loom.execution.models import PlanStep, RunState

#: Body of a materialised output file (must be >= 1 byte).
PAYLOAD = b"output\n"
#: Stand-in for a glob segment in a declared output path.
_GLOB = "out"

__all__ = [
    "PAYLOAD",
    "FakeStepRunner",
    "analysis_yaml",
    "graph_config",
    "make_data_dir",
    "materialize_outputs",
]


def materialize_outputs(
    step: PlanStep,
    work_dir: Path,
    *,
    payload: bytes = PAYLOAD,
    empty: bool = False,
) -> None:
    """Write every declared output of `step` into its attempt work dir."""
    for contract in step.outputs:
        target = work_dir / contract.glob.replace("*", _GLOB)
        if contract.kind == "dir":
            target.mkdir(parents=True, exist_ok=True)
            (target / "artifact.bin").write_bytes(payload if not empty else b"")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"" if empty else payload)


class FakeStepRunner:
    """A StepRunner that writes the declared outputs and reports success.

    Args:
        fail: pipelines whose attempts fail (exit 1) instead of succeeding.
        fail_times: how many attempts of a failing pipeline fail before it
            succeeds; None means every attempt fails.
        oom: a failing attempt also writes an OOM runner.log, so the repair
            strategy recognises it.
        empty: pipelines whose declared outputs are written zero-byte (an
            empty_output failure with exit 0, i.e. a false success attempt).
        block: an event a fresh attempt waits on (the restart test snapshots a
            run that is still in flight).
        trace: write a trace.txt row per attempt (the SSE trace poller reads it).
        on_run: optional callback called with the step and work dir after the
            attempt is materialised (tests that need a side effect).
    """

    def __init__(
        self,
        *,
        fail: frozenset[str] = frozenset(),
        fail_times: int | None = None,
        oom: bool = False,
        oom_pipelines: frozenset[str] | None = None,
        empty: frozenset[str] = frozenset(),
        block: threading.Event | None = None,
        trace: bool = False,
        on_run: Any = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail
        self.fail_times = fail_times
        self.oom = oom
        self.oom_pipelines = oom_pipelines
        self.empty = empty
        self.block = block
        self.trace = trace
        self.on_run = on_run
        self.attempts: dict[str, int] = {}

    def run(
        self,
        step: PlanStep,
        inputs: Any,
        token: CancellationToken,
        *,
        run_id: str,
        work_dir: Path,
        resume: bool = False,
    ) -> StepExecution:
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        self.calls.append(
            {
                "step": step.id,
                "kind": step.kind,
                "pipeline": step.pipeline,
                "run_id": run_id,
                "work_dir": work_dir,
                "inputs": dict(inputs),
                "params": dict(step.params),
                # Task 8: the same-attempt retry (Nextflow -resume) is visible to
                # the tests that pin it.
                "resume": resume,
            }
        )
        if self.trace:
            (work_dir / "trace.txt").write_text(
                "task_id\thash\tprocess\ttag\tstatus\t%cpu\tpeak_rss\ttime\n"
                f"1\t0x1\t{step.pipeline.upper()}\t-\tCOMPLETED\t100.0%\t16 MB\t1s\n",
                encoding="utf-8",
            )
        if self.on_run is not None:
            self.on_run(step, work_dir)
        if self.block is not None:
            self.block.wait(timeout=30)
        attempt = self.attempts.get(step.pipeline, 0)
        self.attempts[step.pipeline] = attempt + 1
        failing = step.pipeline in self.fail and (
            self.fail_times is None or attempt < self.fail_times
        )
        materialize_outputs(step, work_dir, empty=(not failing and step.pipeline in self.empty))
        if failing:
            is_oom = self.oom if self.oom_pipelines is None else step.pipeline in self.oom_pipelines
            if is_oom:
                (work_dir / "runner.log").write_text(
                    "Error: Cannot allocate memory\nKilled\n", encoding="utf-8"
                )
            return StepExecution(
                state=RunState.FAILED,
                exit_code=137 if is_oom else 1,
                work_dir=work_dir,
                error_code="runner_failed",
                error="the pipeline failed",
            )
        return StepExecution(state=RunState.SUCCEEDED, exit_code=0, work_dir=work_dir, pid=4242)


def make_data_dir(tmp_path: Path, *, name: str = "data") -> Path:
    """Create a real session data dir the compiler accepts as a read root.

    The graph tests used to point analysis.inputs at `/data/raw` and
    `/data/samples.csv`: the compiler refuses inputs outside the workspace and
    read roots by design, and the executor hashes literal inputs before any
    launch, so the fixture must provide real files instead.
    """
    data = tmp_path / name
    raw = data / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    (raw / "s1.fastq.gz").write_text("@r\nA\n+\nI\n", encoding="utf-8")
    (data / "samplesheet.csv").write_text("sample,fastq_1\ns1,raw/s1.fastq.gz\n", encoding="utf-8")
    return data


def analysis_yaml(
    data: Path | None,
    *,
    session: str,
    pipeline: str = "rnaseq-de-rice",
    parameters: dict[str, Any] | None = None,
    reference: bool = False,
) -> str:
    """A valid analysis.yaml whose inputs are real files under `data`."""
    lines = ["schema_version: 1"]
    if pipeline:
        lines.append(f"pipeline: {pipeline}")
    lines.append(f"session: {session}")
    if data is not None:
        lines.extend(
            [
                "inputs:",
                f"  fastq_dir: {data / 'raw'}",
                f"  samplesheet: {data / 'samplesheet.csv'}",
            ]
        )
    else:
        lines.append("inputs: {}")
    if reference:
        lines.extend(
            [
                "reference:",
                "  organism: Oryza_sativa",
                "  assembly: IRGSP-1.0",
                '  source: "Ensembl Plants"',
                '  source_release: "release 59"',
            ]
        )
    params = parameters if parameters is not None else {"contrast": "stress_vs_control"}
    if params:
        lines.append("parameters:")
        lines.extend(f"  {key}: {value}" for key, value in params.items())
    else:
        lines.append("parameters: {}")
    lines.append("follow_up: null")
    return "\n".join(lines) + "\n"


def pinned_references(tmp_path: Path) -> Path:
    """A references registry whose Oryza entry is pinned (not PLACEHOLDER).

    The graph node pauses for manual review when the session reference is
    unpinned, so every fixture that expects a run to happen needs a pinned
    entry. The four identity keys match the analysis fixtures.
    """
    import yaml

    path = tmp_path / "references" / "registry.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            [
                {
                    "organism": "Oryza_sativa",
                    "assembly": "IRGSP-1.0",
                    "source": "Ensembl Plants",
                    "source_release": "release 59",
                    "sha256": "a" * 64,
                    "annotation_quality": "high",
                }
            ]
        ),
        encoding="utf-8",
    )
    return path


def graph_config(tmp_path: Path, **overrides: Any) -> Any:
    """A LoomConfig whose work dirs, database and data roots live in tmp_path.

    The graph path now creates executor attempt directories under
    `nextflow.work_dir`; without this the tests would write into the checkout.
    The reference registry is a pinned tmp one, so a fixture that expects a run
    does not pause on the placeholder reference policy.
    """
    import dataclasses

    from loom.core.config import LoomConfig, NextflowConfig

    data = make_data_dir(tmp_path)
    nextflow = overrides.pop("nextflow", None) or NextflowConfig()
    # The executor attempt space always lives in tmp_path, whatever the caller
    # pins about parallelism or profiles.
    nextflow = dataclasses.replace(nextflow, work_dir=str(tmp_path / "work"))
    config = LoomConfig(
        db_path=overrides.pop("db_path", str(tmp_path / "loom.db")),
        registry_path=overrides.pop("registry_path", "./pipelines"),
        references_path=overrides.pop("references_path", str(pinned_references(tmp_path))),
        artifact_root=overrides.pop("artifact_root", str(tmp_path / "runs")),
        # These tests drive the deterministic graph path; the agent is the
        # product default now, so the legacy runtime is opted into explicitly.
        agent_loop=overrides.pop("agent_loop", False),
        data_roots=[str(data)],
        nextflow=nextflow,
        **overrides,
    )
    return config
