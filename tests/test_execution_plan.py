"""ExecutionPlan, PlanProposal and the pure plan compilers (spec §4.1).

The planning layer must be deterministic, immutable and side-effect free: a
plan can be compiled (and recompiled to the same identity) without a runner,
while every path that could smuggle an unvalidated value into execution is
refused here, before a RunRecord exists.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from loom.core.config import NextflowConfig
from loom.execution.compiler import (
    compile_agent_proposal,
    compile_explicit_pipeline,
    compile_single_pipeline,
    pipeline_content_hash,
    validate_plan,
)
from loom.execution.executor import StepExecution
from loom.execution.models import (
    ExecutionPlan,
    OutputContract,
    PlanLimits,
    PlanProposal,
    PlanRun,
    PlanStatus,
    PlanStep,
    ProposalOutput,
    ProposalStep,
    ReferenceSelector,
    ResourceRequest,
    RunState,
    StepRun,
    StepStatus,
    seal_plan,
)
from loom.execution.nextflow_runner import NextflowStepRunner, _script_pipeline
from loom.execution.outputs import verify_outputs
from loom.execution.service import PlanService
from loom.registry.index import RegistryIndex
from loom.registry.loader import PipelineSpec
from loom.registry.references import ReferenceEntry
from loom.store import SessionStore

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_PIPELINES = REPO_ROOT / "pipelines"

PLAN_ID = re.compile(r"^plan-[0-9a-f]{64}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _pipeline_payload(
    name: str,
    *,
    status: str = "approved",
    outputs: list[dict[str, Any]] | None = None,
    parameters: list[dict[str, Any]] | None = None,
    passthrough: bool = False,
    memory_gb: int = 1,
    reference_required: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "name": name,
        "version": "1.0.0",
        "description": f"{name} demo pipeline",
        "analysis_type": "preprocessing",
        "organism_scope": [],
        "input_types": ["fastq"],
        "reference_required": reference_required,
        "tier": "core",
        "status": status,
        "nextflow": {"pipeline": f"pipelines/local/{name}.nf", "revision": "v1"},
        "parameters": (
            parameters
            if parameters is not None
            else [{"name": "min_quality", "type": "int", "default": 20, "range": [0, 60]}]
        ),
        "thresholds": {},
        "expected_outputs": (
            outputs
            if outputs is not None
            else [{"name": "summary", "path": "results/summary.tsv", "format": "tsv"}]
        ),
        "resources": {"cpus": 1, "memory_gb": memory_gb},
    }
    if passthrough:
        payload["passthrough_params"] = True
    return payload


def write_pipeline(registry_dir: Path, name: str, **overrides: Any) -> Path:
    """Write a valid demo manifest plus the local .nf it pins."""
    directory = registry_dir / name
    directory.mkdir(parents=True, exist_ok=True)
    (registry_dir / "local").mkdir(parents=True, exist_ok=True)
    (registry_dir / "local" / f"{name}.nf").write_text(f"// {name}\n", encoding="utf-8")
    path = directory / "pipeline.yaml"
    path.write_text(
        yaml.safe_dump(_pipeline_payload(name, **overrides), sort_keys=False),
        encoding="utf-8",
    )
    return path


def make_spec(name: str = "demo", **overrides: Any) -> PipelineSpec:
    return PipelineSpec.model_validate(_pipeline_payload(name, **overrides))


@pytest.fixture
def registry_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "pipelines"
    directory.mkdir()
    return directory


@pytest.fixture
def registry(registry_dir: Path) -> RegistryIndex:
    write_pipeline(registry_dir, "demo")
    write_pipeline(registry_dir, "other")
    write_pipeline(registry_dir, "draft", status="draft")
    write_pipeline(
        registry_dir,
        "floatp",
        parameters=[{"name": "frac", "type": "float", "default": 0.5, "range": [0, 1]}],
    )
    return RegistryIndex(registry_dir)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    directory = tmp_path / "workspace"
    directory.mkdir()
    return directory


@pytest.fixture
def limits() -> PlanLimits:
    return PlanLimits(max_parallel=2, memory_budget_gb=4.0)


def _proposal(
    *steps: ProposalStep,
    goal: str = "analyse the demo data",
) -> PlanProposal:
    return PlanProposal(goal=goal, steps=tuple(steps))


# --------------------------------------------------------------------------
# Models: status vocabulary, immutability, contracts
# --------------------------------------------------------------------------


def test_plan_and_step_status_vocabulary_is_complete() -> None:
    expected = {
        "planned",
        "running",
        "succeeded",
        "failed",
        "failed_optional",
        "skipped",
        "cancelled",
        "interrupted",
        "succeeded_with_warnings",
    }
    assert {status.value for status in PlanStatus} == expected
    assert {status.value for status in StepStatus} == expected


def test_plan_run_is_immutable_and_records_step_states() -> None:
    run = PlanRun(
        run_id="run-1",
        plan_id="plan-" + "a" * 64,
        revision=1,
        session_id="sess-1",
        status=PlanStatus.SUCCEEDED,
        steps=(
            StepRun(step_id="trim", status=StepStatus.SUCCEEDED, run_id="run-1-trim", exit_code=0),
        ),
    )
    assert run.steps[0].status is StepStatus.SUCCEEDED
    with pytest.raises(ValidationError):
        run.status = PlanStatus.FAILED


def test_output_contract_defaults_to_a_non_empty_file() -> None:
    contract = OutputContract(name="summary", glob="results/summary.tsv")
    assert contract.kind == "file"
    assert contract.min_bytes == 1

    directory = OutputContract(name="trimmed", glob="results/trim", kind="dir")
    assert directory.min_bytes == 0

    with pytest.raises(ValidationError):
        OutputContract(name="absolute", glob="/etc/passwd")
    with pytest.raises(ValidationError):
        OutputContract(name="escape", glob="../outside/results.tsv")


def test_output_contract_matches_are_sorted_with_a_canonical_first(tmp_path: Path) -> None:
    work_dir = tmp_path / "run"
    results = work_dir / "results"
    results.mkdir(parents=True)
    (results / "b.tsv").write_text("b")
    (results / "a.tsv").write_text("a")

    contract = OutputContract(name="table", glob="results/*.tsv")
    matches = contract.resolve_matches(work_dir)
    assert [path.name for path in matches] == ["a.tsv", "b.tsv"]
    assert matches[0] == (results / "a.tsv").resolve()


def test_a_contract_cannot_certify_the_runners_own_bookkeeping_file(tmp_path: Path) -> None:
    """A step must not "succeed" on files the runner wrote itself.

    runner.log/trace.txt/params.yaml/.nextflow.log exist in every attempt work
    dir before any pipeline output, so a contract naming one proves nothing.
    Only the run-dir root is reserved: a real pipeline may write
    results/trace.txt, and that stays a valid output.
    """
    work_dir = tmp_path / "run"
    results = work_dir / "results"
    results.mkdir(parents=True)
    for name in ("runner.log", "trace.txt", "params.yaml", ".nextflow.log"):
        (work_dir / name).write_text("bookkeeping\n", encoding="utf-8")
    (results / "trace.txt").write_text("real output\n", encoding="utf-8")

    def step(glob: str) -> PlanStep:
        return PlanStep(
            id="script-step",
            pipeline="agent-script",
            pipeline_content_hash="a" * 64,
            outputs=(OutputContract(name="result", glob=glob),),
        )

    for name in ("runner.log", "trace.txt", "params.yaml", ".nextflow.log"):
        verdict = verify_outputs(step(name), work_dir)
        assert verdict.ok is False, name
        assert verdict.error_code == "reserved_output", name
        assert verdict.artifacts == () and not verdict.hashes

    # A genuine artifact under results/ still verifies, even with that name.
    assert verify_outputs(step("results/trace.txt"), work_dir).ok is True


def test_duplicate_step_ids_are_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    with pytest.raises(ValueError, match="unique"):
        _proposal(
            ProposalStep(id="same", pipeline="demo"),
            ProposalStep(id="same", pipeline="other"),
        )


def test_unknown_dependency_is_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    proposal = _proposal(ProposalStep(id="a", pipeline="demo", needs=("ghost",)))
    with pytest.raises(ValueError, match="ghost"):
        compile_agent_proposal(proposal, registry, "sess-1", workspace, (), limits)


def test_dependency_cycle_is_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    proposal = _proposal(
        ProposalStep(id="a", pipeline="demo", needs=("b",)),
        ProposalStep(id="b", pipeline="other", needs=("a",)),
    )
    with pytest.raises(ValueError, match="cycle"):
        compile_agent_proposal(proposal, registry, "sess-1", workspace, (), limits)


def test_self_reference_is_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    proposal = _proposal(ProposalStep(id="a", pipeline="demo", needs=("a",)))
    with pytest.raises(ValueError, match="itself"):
        compile_agent_proposal(proposal, registry, "sess-1", workspace, (), limits)


def test_unknown_pipeline_is_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    with pytest.raises(ValueError, match="not in the registry"):
        compile_single_pipeline("fastq-trim-locl", registry, "sess-1", workspace, (), limits)


def test_draft_pipeline_is_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    with pytest.raises(ValueError, match="draft"):
        compile_single_pipeline("draft", registry, "sess-1", workspace, (), limits)


def test_empty_proposal_is_rejected(workspace: Path) -> None:
    with pytest.raises(ValidationError):
        PlanProposal(goal="nothing to do", steps=())


# --------------------------------------------------------------------------
# Inputs: roots, escapes and symlinks
# --------------------------------------------------------------------------


def test_absolute_input_outside_roots_is_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    proposal = _proposal(ProposalStep(id="a", pipeline="demo", inputs={"fastq": "/etc/hosts"}))
    with pytest.raises(ValueError, match="outside"):
        compile_agent_proposal(proposal, registry, "sess-1", workspace, (), limits)


def test_parent_escape_input_is_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits, tmp_path: Path
) -> None:
    (tmp_path / "outside.fastq").write_text("ACGT")
    proposal = _proposal(
        ProposalStep(id="a", pipeline="demo", inputs={"fastq": "../outside.fastq"})
    )
    with pytest.raises(ValueError, match="outside"):
        compile_agent_proposal(proposal, registry, "sess-1", workspace, (), limits)


def test_symlink_escape_input_is_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.fastq").write_text("ACGT")
    (workspace / "link").symlink_to(outside, target_is_directory=True)

    proposal = _proposal(
        ProposalStep(id="a", pipeline="demo", inputs={"fastq": "link/secret.fastq"})
    )
    with pytest.raises(ValueError, match="outside"):
        compile_agent_proposal(proposal, registry, "sess-1", workspace, (), limits)


def test_read_roots_allow_explicit_external_inputs(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits, tmp_path: Path
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "reads.fastq").write_text("ACGT")

    plan = compile_agent_proposal(
        _proposal(
            ProposalStep(id="a", pipeline="demo", inputs={"fastq": str(data / "reads.fastq")})
        ),
        registry,
        "sess-1",
        workspace,
        (data,),
        limits,
    )
    assert plan.steps[0].inputs == {"fastq": str((data / "reads.fastq").resolve())}
    assert validate_plan(plan, registry, workspace, (data,)) is None


def test_input_missing_from_a_narrower_root_set_fails_validation(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits, tmp_path: Path
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "reads.fastq").write_text("ACGT")
    plan = compile_agent_proposal(
        _proposal(
            ProposalStep(id="a", pipeline="demo", inputs={"fastq": str(data / "reads.fastq")})
        ),
        registry,
        "sess-1",
        workspace,
        (data,),
        limits,
    )
    with pytest.raises(ValueError, match="outside"):
        validate_plan(plan, registry, workspace, ())


# --------------------------------------------------------------------------
# PlanProposal: the model cannot inject plan fields
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    ["session_id", "plan_id", "revision", "limits", "policy", "plan_hash", "created_by"],
)
def test_proposal_rejects_plan_level_fields(field: str) -> None:
    with pytest.raises(ValidationError):
        PlanProposal.model_validate(
            {
                "goal": "g",
                "steps": [{"id": "a", "pipeline": "demo"}],
                field: "injected",
            }
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("resources", {"memory_gb": 1}),
        ("pipeline_content_hash", "0" * 64),
        ("reference_sha256", "0" * 64),
        ("source", "injected"),
    ],
)
def test_proposal_step_rejects_compiler_owned_fields(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        PlanProposal.model_validate(
            {
                "goal": "g",
                "steps": [{"id": "a", "pipeline": "demo", field: value}],
            }
        )


def test_repair_steps_require_a_parent_run_id(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    without_parent = _proposal(
        ProposalStep(id="fix", kind="repair", pipeline="demo"),
    )
    with pytest.raises(ValueError, match="parent_run_id"):
        compile_agent_proposal(without_parent, registry, "sess-1", workspace, (), limits)

    with_parent = _proposal(
        ProposalStep(id="fix", kind="repair", pipeline="demo", parent_run_id="run-1"),
    )
    plan = compile_agent_proposal(with_parent, registry, "sess-1", workspace, (), limits)
    assert plan.steps[0].kind == "repair"
    assert plan.steps[0].parent_run_id == "run-1"


def test_pipeline_steps_reject_a_parent_run_id(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    proposal = _proposal(
        ProposalStep(id="a", pipeline="demo", parent_run_id="run-1"),
    )
    with pytest.raises(ValueError, match="parent_run_id"):
        compile_agent_proposal(proposal, registry, "sess-1", workspace, (), limits)


# --------------------------------------------------------------------------
# Repair preparation commands: argv, repair-only and part of the identity
# --------------------------------------------------------------------------


def _repair_step(step: PlanStep, **update: Any) -> PlanStep:
    """A repair copy of a compiled step, the way compose_repair builds it."""
    return step.model_copy(update={"kind": "repair", "parent_run_id": "run-1", **update})


def test_a_pipeline_step_cannot_declare_pre_commands() -> None:
    """Preparation commands are a repair-only delta, never a normal launch."""
    with pytest.raises(ValidationError, match="pre-commands"):
        PlanStep(
            id="trim",
            pipeline="demo",
            pipeline_content_hash="a" * 64,
            pre_commands=(("bwa", "index", "ref.fa"),),
        )


@pytest.mark.parametrize(
    "command",
    [
        (),  # an empty argv names no executable
        ("bwa", ""),  # an empty argument is not an argument
        ("bwa", None),  # argv is strings only
        ("bwa\x00", "index"),  # a NUL cannot reach exec
    ],
)
def test_a_pre_command_is_a_non_empty_argv_of_non_empty_strings(
    command: tuple[Any, ...],
) -> None:
    with pytest.raises(ValidationError):
        PlanStep(
            id="fix",
            kind="repair",
            parent_run_id="run-1",
            pipeline="demo",
            pipeline_content_hash="a" * 64,
            pre_commands=(command,),
        )


def test_a_repair_step_carries_changed_params_and_pre_commands_through_validate_plan(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    plan = compile_single_pipeline("demo", registry, "sess-1", workspace, (), limits)
    repaired_step = _repair_step(
        plan.steps[0],
        params={"min_quality": 10},
        pre_commands=(("bwa", "index", "ref.fa"),),
    )
    repaired = _reescalate(plan, repaired_step)

    carried = repaired.steps[0]
    assert carried.params == {"min_quality": 10}
    assert carried.pre_commands == (("bwa", "index", "ref.fa"),)
    assert repaired.plan_id != plan.plan_id  # the delta is part of the identity
    assert validate_plan(repaired, registry, workspace, ()) is None


def test_pre_commands_are_part_of_the_plan_identity(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """Two revisions that prepare differently are two different plans."""
    plan = compile_single_pipeline("demo", registry, "sess-1", workspace, (), limits)
    first = _reescalate(
        plan, _repair_step(plan.steps[0], pre_commands=(("samtools", "faidx", "a.fa"),))
    )
    second = _reescalate(
        plan, _repair_step(plan.steps[0], pre_commands=(("samtools", "faidx", "b.fa"),))
    )

    assert first.plan_id != second.plan_id


def test_validate_plan_refuses_a_repair_param_the_manifest_does_not_declare(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    plan = compile_single_pipeline("demo", registry, "sess-1", workspace, (), limits)
    repaired = _reescalate(plan, _repair_step(plan.steps[0], params={"min_reads": 10}))

    with pytest.raises(ValueError, match="param"):
        validate_plan(repaired, registry, workspace, ())


def test_validate_plan_refuses_a_repair_param_outside_the_manifest_schema(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    plan = compile_single_pipeline("demo", registry, "sess-1", workspace, (), limits)
    repaired = _reescalate(plan, _repair_step(plan.steps[0], params={"min_quality": 900}))

    with pytest.raises(ValueError, match="param"):
        validate_plan(repaired, registry, workspace, ())


# --------------------------------------------------------------------------
# Outputs: manifest inheritance, directories and duplicates
# --------------------------------------------------------------------------


def test_pipeline_without_declared_outputs_is_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits, registry_dir: Path
) -> None:
    spec = make_spec("no-outputs", outputs=[])
    (registry_dir / "local" / "no-outputs.nf").write_text("// no outputs\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected_outputs"):
        compile_explicit_pipeline(
            spec, "papers/x/paper.yaml", "sess-1", workspace, (), limits, registry=registry
        )


def test_duplicate_output_names_are_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits, registry_dir: Path
) -> None:
    outputs = [
        {"name": "same", "path": "results/a.tsv", "format": "tsv"},
        {"name": "same", "path": "results/b.tsv", "format": "tsv"},
    ]
    spec = make_spec("duplicate-outputs", outputs=outputs)
    (registry_dir / "local" / "duplicate-outputs.nf").write_text("// dup\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate output"):
        compile_explicit_pipeline(
            spec, "papers/x/paper.yaml", "sess-1", workspace, (), limits, registry=registry
        )


def test_real_trim_pipeline_compiles_a_directory_output(
    workspace: Path, limits: PlanLimits, tmp_path: Path
) -> None:
    registry = RegistryIndex(REAL_PIPELINES)

    plan = compile_single_pipeline("fastq-trim-local", registry, "sess-1", workspace, (), limits)
    contracts = {contract.name: contract for contract in plan.steps[0].outputs}
    assert contracts["trim_stats"].kind == "file"
    assert contracts["trim_stats"].min_bytes == 1
    assert contracts["trimmed"].kind == "dir"
    assert contracts["trimmed"].glob == "results/trim"
    assert validate_plan(plan, registry, workspace, ()) is None

    run_dir = tmp_path / "run"
    trimmed = run_dir / "results" / "trim"
    trimmed.mkdir(parents=True)
    (trimmed / "reads.trimmed.fastq.gz").write_bytes(b"reads")
    matches = contracts["trimmed"].resolve_matches(run_dir)
    assert matches == (trimmed.resolve(),)
    assert (matches[0] / "reads.trimmed.fastq.gz").is_file()

    empty = tmp_path / "empty-run"
    (empty / "results" / "trim").mkdir(parents=True)
    assert contracts["trimmed"].resolve_matches(empty) == ((empty / "results/trim").resolve(),)


# --------------------------------------------------------------------------
# Determinism: same logic -> same id; any logic change -> a new id
# --------------------------------------------------------------------------


def _input_proposal(*, quality: int = 30, extra: bool = False) -> PlanProposal:
    steps = [
        ProposalStep(
            id="trim",
            pipeline="demo",
            params={"min_quality": quality},
            inputs={"fastq": "reads.fastq"},
        ),
        ProposalStep(id="qc", pipeline="other", needs=("trim",)),
    ]
    if extra:
        steps.append(ProposalStep(id="extra", pipeline="demo", needs=("qc",)))
    return _proposal(*steps)


def test_recompiling_identical_logic_yields_the_same_plan_id(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    (workspace / "reads.fastq").write_text("ACGT")
    proposal = _input_proposal()

    first = compile_agent_proposal(proposal, registry, "sess-1", workspace, (), limits)
    second = compile_agent_proposal(proposal, registry, "sess-1", workspace, (), limits)

    assert first.plan_id == second.plan_id
    assert first.plan_hash == second.plan_hash


def test_changed_steps_yield_a_new_plan_id(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    (workspace / "reads.fastq").write_text("ACGT")

    base = compile_agent_proposal(_input_proposal(), registry, "sess-1", workspace, (), limits)
    changed_child = compile_agent_proposal(
        _input_proposal(quality=10), registry, "sess-1", workspace, (), limits
    )
    extra_step = compile_agent_proposal(
        _input_proposal(extra=True), registry, "sess-1", workspace, (), limits
    )

    assert base.plan_id != changed_child.plan_id
    assert base.plan_id != extra_step.plan_id


def test_changing_only_limits_keeps_the_plan_id(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    (workspace / "reads.fastq").write_text("ACGT")
    proposal = _input_proposal()
    narrow = compile_agent_proposal(proposal, registry, "sess-1", workspace, (), limits)
    wide = compile_agent_proposal(
        proposal,
        registry,
        "sess-1",
        workspace,
        (),
        PlanLimits(max_parallel=1, memory_budget_gb=1.0),
    )

    assert narrow.plan_id == wide.plan_id
    assert narrow.plan_hash != wide.plan_hash


def test_plan_id_changes_with_session_and_goal(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    proposal = _proposal(ProposalStep(id="a", pipeline="demo"))
    first = compile_agent_proposal(proposal, registry, "sess-1", workspace, (), limits)
    other_session = compile_agent_proposal(proposal, registry, "sess-2", workspace, (), limits)
    other_goal = compile_agent_proposal(
        _proposal(ProposalStep(id="a", pipeline="demo"), goal="a different goal"),
        registry,
        "sess-1",
        workspace,
        (),
        limits,
    )

    assert first.plan_id != other_session.plan_id
    assert first.plan_id != other_goal.plan_id


def test_changing_inputs_params_or_dependencies_changes_the_plan_hash(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    (workspace / "a.fastq").write_text("ACGT")
    (workspace / "b.fastq").write_text("ACGT")

    base = compile_agent_proposal(
        _proposal(
            ProposalStep(id="a", pipeline="demo", inputs={"fastq": "a.fastq"}),
            ProposalStep(id="b", pipeline="other"),
        ),
        registry,
        "sess-1",
        workspace,
        (),
        limits,
    )
    other_input = compile_agent_proposal(
        _proposal(
            ProposalStep(id="a", pipeline="demo", inputs={"fastq": "b.fastq"}),
            ProposalStep(id="b", pipeline="other"),
        ),
        registry,
        "sess-1",
        workspace,
        (),
        limits,
    )
    other_param = compile_agent_proposal(
        _proposal(
            ProposalStep(
                id="a",
                pipeline="demo",
                inputs={"fastq": "a.fastq"},
                params={"min_quality": 10},
            ),
            ProposalStep(id="b", pipeline="other"),
        ),
        registry,
        "sess-1",
        workspace,
        (),
        limits,
    )
    other_dependency = compile_agent_proposal(
        _proposal(
            ProposalStep(id="a", pipeline="demo", inputs={"fastq": "a.fastq"}),
            ProposalStep(id="b", pipeline="other", needs=("a",)),
        ),
        registry,
        "sess-1",
        workspace,
        (),
        limits,
    )

    assert (
        len(
            {
                base.plan_hash,
                other_input.plan_hash,
                other_param.plan_hash,
                other_dependency.plan_hash,
            }
        )
        == 4
    )


# --------------------------------------------------------------------------
# Pipeline content hashing (manifest + local .nf bytes)
# --------------------------------------------------------------------------


def test_changing_local_nf_bytes_changes_pipeline_content_hash(
    registry: RegistryIndex, registry_dir: Path, workspace: Path, limits: PlanLimits
) -> None:
    spec = registry.get("demo")
    before = pipeline_content_hash(spec, registry_root=registry.path)
    assert SHA256.match(before)

    (registry_dir / "local" / "demo.nf").write_text("// changed\n", encoding="utf-8")
    after = pipeline_content_hash(spec, registry_root=registry.path)
    assert after != before

    plan = compile_single_pipeline("demo", registry, "sess-1", workspace, (), limits)
    changed = registry.get("demo")
    assert plan.steps[0].pipeline_content_hash == pipeline_content_hash(
        changed, registry_root=registry.path
    )


def test_pipeline_content_hash_resolves_against_the_registry_root_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry_dir = tmp_path / "pipelines"
    write_pipeline(registry_dir, "demo")
    registry = RegistryIndex(registry_dir)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    spec = registry.get("demo")
    original_cwd = Path.cwd()
    before = pipeline_content_hash(spec, registry_root=registry.path)
    monkeypatch.chdir(elsewhere)
    after = pipeline_content_hash(spec, registry_root=registry.path)

    assert Path.cwd() != original_cwd
    assert before == after
    assert SHA256.match(after)


def test_changing_manifest_content_changes_pipeline_content_hash(
    registry: RegistryIndex, registry_dir: Path
) -> None:
    before = pipeline_content_hash(registry.get("demo"), registry_root=registry.path)
    write_pipeline(registry_dir, "demo", memory_gb=2)
    after = pipeline_content_hash(
        RegistryIndex(registry_dir).get("demo"), registry_root=registry.path
    )
    assert after != before


# --------------------------------------------------------------------------
# Explicit reproduce manifests outside the registry
# --------------------------------------------------------------------------


def test_explicit_pipeline_compiles_without_registry_membership(
    registry: RegistryIndex, registry_dir: Path, workspace: Path, limits: PlanLimits
) -> None:
    spec = make_spec("paper-demo", memory_gb=2)
    (registry_dir / "local" / "paper-demo.nf").write_text("// paper\n", encoding="utf-8")

    with pytest.raises(KeyError):
        registry.get("paper-demo")

    plan = compile_explicit_pipeline(
        spec, "papers/x/paper.yaml", "sess-1", workspace, (), limits, registry=registry
    )

    assert plan.created_by == "explicit"
    assert plan.steps[0].pipeline == "paper-demo"
    assert plan.steps[0].source == "papers/x/paper.yaml"
    assert plan.steps[0].pipeline_content_hash == pipeline_content_hash(
        spec, registry_root=registry.path
    )
    assert plan.steps[0].resources == ResourceRequest(memory_gb=2.0, measured=False)
    assert validate_plan(plan, registry, workspace, ()) is None


def test_explicit_draft_pipeline_is_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    spec = make_spec("paper-draft", status="draft")
    with pytest.raises(ValueError, match="draft"):
        compile_explicit_pipeline(
            spec, "papers/x/paper.yaml", "sess-1", workspace, (), limits, registry=registry
        )


# --------------------------------------------------------------------------
# validate_plan: the stored plan cannot drift from what was compiled
# --------------------------------------------------------------------------


def test_validate_plan_detects_a_mutated_body(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    plan = compile_single_pipeline("demo", registry, "sess-1", workspace, (), limits)
    plan.steps[0].params["min_quality"] = 3

    with pytest.raises(ValueError, match="mutated"):
        validate_plan(plan, registry, workspace, ())


def _reescalate(plan: ExecutionPlan, step: PlanStep) -> ExecutionPlan:
    """Build a fresh plan around a tampered step, with a valid sealed identity."""
    return seal_plan(
        session_id=plan.session_id,
        goal=plan.goal,
        steps=(step,),
        created_by=plan.created_by,
        limits=plan.limits,
    )


def test_validate_plan_rejects_a_content_hash_that_does_not_match_the_registry(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    plan = compile_single_pipeline("demo", registry, "sess-1", workspace, (), limits)
    tampered_step = plan.steps[0].model_copy(update={"pipeline_content_hash": "0" * 64})
    tampered = _reescalate(plan, tampered_step)

    with pytest.raises(ValueError, match="content hash"):
        validate_plan(tampered, registry, workspace, ())


def test_validate_plan_rejects_aliased_output_contracts(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    plan = compile_single_pipeline("demo", registry, "sess-1", workspace, (), limits)
    aliased = plan.steps[0].outputs[0].model_copy(update={"glob": "results/other.tsv"})
    tampered_step = plan.steps[0].model_copy(update={"outputs": (aliased,)})
    tampered = _reescalate(plan, tampered_step)

    with pytest.raises(ValueError, match="output"):
        validate_plan(tampered, registry, workspace, ())


def test_validate_plan_rejects_params_that_do_not_fit_the_manifest(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    plan = compile_single_pipeline("demo", registry, "sess-1", workspace, (), limits)
    tampered_step = plan.steps[0].model_copy(update={"params": {"min_quality": 900}})
    tampered = _reescalate(plan, tampered_step)

    with pytest.raises(ValueError, match="param"):
        validate_plan(tampered, registry, workspace, ())


# --------------------------------------------------------------------------
# Params and compilers have no hidden side effects
# --------------------------------------------------------------------------


def test_non_scalar_pipeline_params_are_rejected(
    registry: RegistryIndex, registry_dir: Path, workspace: Path, limits: PlanLimits
) -> None:
    spec = make_spec("passthrough", passthrough=True)
    (registry_dir / "local" / "passthrough.nf").write_text("// p\n", encoding="utf-8")

    with pytest.raises(ValueError, match="parameter"):
        compile_explicit_pipeline(
            spec,
            "papers/x/paper.yaml",
            "sess-1",
            workspace,
            (),
            limits,
            registry=registry,
            params={"nested": {"not": "scalar"}},
        )


def test_limits_are_present_in_every_compile_entry_point(
    registry: RegistryIndex, registry_dir: Path, workspace: Path, limits: PlanLimits
) -> None:
    (workspace / "reads.fastq").write_text("ACGT")
    spec = make_spec("entrypoint")
    (registry_dir / "local" / "entrypoint.nf").write_text("// e\n", encoding="utf-8")

    plans = [
        compile_agent_proposal(
            _proposal(ProposalStep(id="trim", pipeline="demo")),
            registry,
            "sess-1",
            workspace,
            (),
            limits,
        ),
        compile_single_pipeline(
            "demo",
            registry,
            "sess-1",
            workspace,
            (),
            limits,
            inputs={"fastq": "reads.fastq"},
        ),
        compile_explicit_pipeline(
            spec, "papers/x/paper.yaml", "sess-1", workspace, (), limits, registry=registry
        ),
    ]

    assert all(plan.limits == limits for plan in plans)
    assert len({plan.created_by for plan in plans}) == 3


def test_compilers_never_call_a_runner(
    registry: RegistryIndex,
    registry_dir: Path,
    workspace: Path,
    limits: PlanLimits,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def _explode(*args: Any, **kwargs: Any) -> None:
        calls.append("runner")
        raise AssertionError("a compiler must not launch a runner")

    import loom.execution.nextflow_runner as step_runner
    import loom.runner.nextflow as nextflow_runner

    # The only two places a launch could be reached from: the low-level
    # definition and the execution layer that imports it by name.
    monkeypatch.setattr(nextflow_runner, "run_pipeline", _explode)
    monkeypatch.setattr(step_runner, "run_pipeline", _explode)

    (workspace / "reads.fastq").write_text("ACGT")
    spec = make_spec("side-effect-free")
    (registry_dir / "local" / "side-effect-free.nf").write_text("// s\n", encoding="utf-8")

    compile_agent_proposal(
        _proposal(ProposalStep(id="trim", pipeline="demo")),
        registry,
        "sess-1",
        workspace,
        (),
        limits,
    )
    compile_single_pipeline(
        "demo",
        registry,
        "sess-1",
        workspace,
        (),
        limits,
        inputs={"fastq": "reads.fastq"},
    )
    compile_explicit_pipeline(
        spec, "papers/x/paper.yaml", "sess-1", workspace, (), limits, registry=registry
    )

    assert calls == []


# --------------------------------------------------------------------------
# Fix round 1: review regressions
# --------------------------------------------------------------------------


def _reseal(plan: ExecutionPlan, **step_updates: Any) -> ExecutionPlan:
    return _reescalate(plan, plan.steps[0].model_copy(update=step_updates))


def test_raw_validation_without_identity_is_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    plan = compile_single_pipeline("demo", registry, "sess-1", workspace, (), limits)
    payload = plan.model_dump(mode="json")

    without_id = dict(payload)
    del without_id["plan_id"]
    with pytest.raises(ValidationError):
        ExecutionPlan.model_validate(without_id)

    without_hash = dict(payload)
    del without_hash["plan_hash"]
    with pytest.raises(ValidationError):
        ExecutionPlan.model_validate(without_hash)

    forged = dict(payload)
    forged["plan_id"] = "plan-" + "0" * 64
    with pytest.raises(ValidationError, match="mutated"):
        ExecutionPlan.model_validate(forged)


def test_empty_source_is_rejected_by_step_validation(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    plan = compile_single_pipeline("demo", registry, "sess-1", workspace, (), limits)
    payload = plan.steps[0].model_dump(mode="json")
    payload["source"] = "   "
    with pytest.raises(ValidationError):
        PlanStep.model_validate(payload)


def test_fake_source_cannot_bypass_registry_verification(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    plan = compile_single_pipeline("demo", registry, "sess-1", workspace, (), limits)
    tampered = _reseal(plan, source="papers/fake.yaml", pipeline_content_hash="0" * 64)
    with pytest.raises(ValueError, match="content hash"):
        validate_plan(tampered, registry, workspace, ())


def test_off_registry_explicit_manifest_still_validates(
    registry: RegistryIndex, registry_dir: Path, workspace: Path, limits: PlanLimits
) -> None:
    spec = make_spec("paper-off-registry")
    (registry_dir / "local" / "paper-off-registry.nf").write_text("// p\n", encoding="utf-8")
    plan = compile_explicit_pipeline(
        spec,
        "papers/x/paper.yaml",
        "sess-1",
        workspace,
        (),
        limits,
        registry=registry,
    )
    assert validate_plan(plan, registry, workspace, ()) is None


def test_non_canonical_stored_input_path_is_rejected(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    (workspace / "reads.fastq").write_text("ACGT")
    plan = compile_single_pipeline(
        "demo", registry, "sess-1", workspace, (), limits, inputs={"fastq": "reads.fastq"}
    )
    non_canonical = str(workspace) + "/../workspace/reads.fastq"
    tampered = _reseal(plan, inputs={"fastq": non_canonical})

    with pytest.raises(ValueError, match="canonical"):
        validate_plan(tampered, registry, workspace, ())


def test_declared_float_params_are_canonicalized(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    integer = compile_agent_proposal(
        _proposal(ProposalStep(id="f", pipeline="floatp", params={"frac": 1})),
        registry,
        "sess-1",
        workspace,
        (),
        limits,
    )
    decimal = compile_agent_proposal(
        _proposal(ProposalStep(id="f", pipeline="floatp", params={"frac": 1.0})),
        registry,
        "sess-1",
        workspace,
        (),
        limits,
    )

    assert integer.steps[0].params == {"frac": 1.0}
    assert integer.plan_id == decimal.plan_id
    assert integer.plan_hash == decimal.plan_hash


def test_non_finite_numbers_are_rejected(workspace: Path) -> None:
    with pytest.raises(ValidationError):
        PlanProposal(
            goal="g",
            steps=(ProposalStep(id="f", pipeline="floatp", params={"frac": float("nan")}),),
        )
    with pytest.raises(ValidationError):
        PlanLimits(max_parallel=1, memory_budget_gb=float("inf"))
    with pytest.raises(ValidationError):
        ResourceRequest(memory_gb=float("nan"))


def test_output_size_contract_is_explicit(workspace: Path) -> None:
    with pytest.raises(ValidationError):
        OutputContract(name="empty", glob="results/x.tsv", min_bytes=0)
    directory = OutputContract(name="d", glob="results/d", kind="dir", min_bytes=0)
    assert directory.min_bytes == 0
    with pytest.raises(ValidationError):
        OutputContract(name="d", glob="results/d", kind="dir", min_bytes=5)


# --- the reference digest is part of the plan (spec 4.1/4.5) ------------------


REFERENCE = ReferenceEntry(
    organism="Oryza_sativa",
    assembly="IRGSP-1.0",
    source="Ensembl Plants",
    source_release="release 59",
    sha256="a" * 64,
    annotation_quality="high",
)


@pytest.fixture
def ref_registry(registry_dir: Path) -> RegistryIndex:
    write_pipeline(registry_dir, "refp", reference_required=True)
    return RegistryIndex(registry_dir)


def test_a_reference_required_pipeline_carries_its_digest(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """Spec 4.1: the pinned reference digest is part of the plan."""
    plan = compile_single_pipeline(
        "refp", ref_registry, "sess-1", workspace, (), limits, reference=REFERENCE
    )

    assert plan.steps[0].reference_sha256 == REFERENCE.sha256


def test_a_pipeline_without_a_reference_keeps_none(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    plan = compile_single_pipeline(
        "demo", registry, "sess-1", workspace, (), limits, reference=REFERENCE
    )

    assert plan.steps[0].reference_sha256 is None


def test_the_reference_digest_changes_the_plan_identity(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """A re-proposal under a changed reference is a different plan, not a reuse."""
    other = REFERENCE.model_copy(update={"sha256": "b" * 64})
    first = compile_single_pipeline(
        "refp", ref_registry, "sess-1", workspace, (), limits, reference=REFERENCE
    )
    second = compile_single_pipeline(
        "refp", ref_registry, "sess-1", workspace, (), limits, reference=other
    )

    assert first.steps[0].reference_sha256 == REFERENCE.sha256
    assert second.steps[0].reference_sha256 == other.sha256
    assert first.plan_id != second.plan_id


def test_a_changed_reference_rejects_the_stored_revision(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """A stored revision pinned to another digest fails closed before execution."""
    plan = compile_single_pipeline(
        "refp", ref_registry, "sess-1", workspace, (), limits, reference=REFERENCE
    )
    other = REFERENCE.model_copy(update={"sha256": "b" * 64})

    assert validate_plan(plan, ref_registry, workspace, (), reference=REFERENCE) is None
    with pytest.raises(ValueError, match="reference"):
        validate_plan(plan, ref_registry, workspace, (), reference=other)
    with pytest.raises(ValueError, match="reference"):
        validate_plan(plan, ref_registry, workspace, (), reference=None)


def test_an_uppercase_reference_digest_is_normalized(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """ReferenceEntry accepts uppercase; the plan records the lowercase digest.

    PlanStep.reference_sha256 only accepts lowercase hex, so an uppercase pin
    (legal in the registry) must be normalized when the plan is compiled -- and
    validate_plan must compare the same normalized value.
    """
    upper = REFERENCE.model_copy(update={"sha256": "A" * 64})
    plan = compile_single_pipeline(
        "refp", ref_registry, "sess-1", workspace, (), limits, reference=upper
    )

    assert plan.steps[0].reference_sha256 == "a" * 64
    assert validate_plan(plan, ref_registry, workspace, (), reference=upper) is None


# --- a proposal names its reference by identity (text-only sessions) ----------


def _selector(**overrides: Any) -> ReferenceSelector:
    payload: dict[str, Any] = {"organism": "Oryza_sativa", "assembly": "IRGSP-1.0"}
    payload.update(overrides)
    return ReferenceSelector(**payload)


def _refp_proposal(*, reference: ReferenceSelector | None = None) -> PlanProposal:
    return _proposal(ProposalStep(id="align", pipeline="refp", reference=reference))


def test_a_proposal_selector_resolves_the_pinned_reference(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """A text-only session has no manifest: the step names the reference itself."""
    plan = compile_agent_proposal(
        _refp_proposal(reference=_selector()),
        ref_registry,
        "sess-1",
        workspace,
        (),
        limits,
        references=(REFERENCE,),
    )

    assert plan.steps[0].reference_sha256 == REFERENCE.sha256


def test_a_prose_spelling_resolves_the_same_reference(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """A model writes Oryza sativa; the curated registry says Oryza_sativa."""
    plan = compile_agent_proposal(
        _refp_proposal(reference=_selector(organism="Oryza sativa", assembly="irgsp-1.0")),
        ref_registry,
        "sess-1",
        workspace,
        (),
        limits,
        references=(REFERENCE,),
    )

    assert plan.steps[0].reference_sha256 == REFERENCE.sha256


def test_an_unknown_selector_lists_the_known_references(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    with pytest.raises(ValueError, match=r"known: Oryza_sativa/IRGSP\-1\.0"):
        compile_agent_proposal(
            _refp_proposal(reference=_selector(assembly="GRCh38")),
            ref_registry,
            "sess-1",
            workspace,
            (),
            limits,
            references=(REFERENCE,),
        )


def test_an_ambiguous_selector_asks_for_the_release(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    other = REFERENCE.model_copy(update={"source_release": "release 60", "sha256": "b" * 64})

    with pytest.raises(ValueError, match="source_release"):
        compile_agent_proposal(
            _refp_proposal(reference=_selector()),
            ref_registry,
            "sess-1",
            workspace,
            (),
            limits,
            references=(REFERENCE, other),
        )


def test_a_selector_on_a_pipeline_without_a_reference_is_refused(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    proposal = _proposal(ProposalStep(id="demo", pipeline="demo", reference=_selector()))

    with pytest.raises(ValueError, match="does not consume a reference"):
        compile_agent_proposal(
            proposal, registry, "sess-1", workspace, (), limits, references=(REFERENCE,)
        )


def test_a_reference_required_proposal_without_a_reference_is_refused(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """The refusal is actionable before a plan is saved, not a launch failure."""
    with pytest.raises(ValueError, match="pin_reference"):
        compile_agent_proposal(_refp_proposal(), ref_registry, "sess-1", workspace, (), limits)


def test_an_unpinned_selector_names_the_pin_as_the_fix(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    stub = REFERENCE.model_copy(update={"sha256": "PLACEHOLDER"})

    with pytest.raises(ValueError, match="not pinned"):
        compile_agent_proposal(
            _refp_proposal(reference=_selector()),
            ref_registry,
            "sess-1",
            workspace,
            (),
            limits,
            references=(stub,),
        )


def test_a_proposal_without_a_selector_keeps_the_session_reference(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """A manifest session keeps working exactly as before."""
    plan = compile_agent_proposal(
        _refp_proposal(),
        ref_registry,
        "sess-1",
        workspace,
        (),
        limits,
        reference=REFERENCE,
    )

    assert plan.steps[0].reference_sha256 == REFERENCE.sha256


def _registry_yaml(tmp_path: Path, sha256: str) -> Path:
    path = tmp_path / "registry.yaml"
    path.write_text(
        yaml.safe_dump(
            [
                {
                    "organism": "Oryza_sativa",
                    "assembly": "IRGSP-1.0",
                    "source": "Ensembl Plants",
                    "source_release": "release 59",
                    "sha256": sha256,
                    "annotation_quality": "high",
                }
            ]
        ),
        encoding="utf-8",
    )
    return path


def test_a_selector_plan_validates_against_the_live_registry(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """A text-only session has no session entry: the plan digest resolves live.

    Without this, a selector plan compiles but validate_plan (and the runner)
    compare against the absent session entry and the plan can never execute.
    """
    plan = compile_agent_proposal(
        _refp_proposal(reference=_selector()),
        ref_registry,
        "sess-1",
        workspace,
        (),
        limits,
        references=(REFERENCE,),
    )

    assert (
        validate_plan(plan, ref_registry, workspace, (), reference=None, references=(REFERENCE,))
        is None
    )
    with pytest.raises(ValueError, match="reference digest"):
        validate_plan(plan, ref_registry, workspace, (), reference=None, references=())


def test_the_runner_resolves_the_entry_from_the_plan_digest(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """The launch receives the selector-resolved entry, never the session one."""
    plan = compile_agent_proposal(
        _refp_proposal(reference=_selector()),
        ref_registry,
        "sess-1",
        workspace,
        (),
        limits,
        references=(REFERENCE,),
    )
    runner = NextflowStepRunner(
        ref_registry, NextflowConfig(), session_id="sess-1", references=(REFERENCE,)
    )

    assert runner._reference_for(plan.steps[0]) == REFERENCE
    with pytest.raises(ValueError, match="not in the registry"):
        runner._reference_for(plan.steps[0].model_copy(update={"reference_sha256": "b" * 64}))


def test_a_selector_cannot_override_the_manifest_pin(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """The human's pinned manifest reference is not replaceable by the model."""
    tomato = REFERENCE.model_copy(
        update={
            "organism": "Solanum_lycopersicum",
            "assembly": "SL4.0",
            "sha256": "b" * 64,
        }
    )

    with pytest.raises(ValueError, match="cannot override"):
        compile_agent_proposal(
            _refp_proposal(reference=_selector()),
            ref_registry,
            "sess-1",
            workspace,
            (),
            limits,
            reference=tomato,
            references=(REFERENCE, tomato),
        )


def test_the_release_disambiguates_after_the_ambiguity_error(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    other = REFERENCE.model_copy(update={"source_release": "release 60", "sha256": "b" * 64})

    with pytest.raises(ValueError, match="release 59, release 60"):
        compile_agent_proposal(
            _refp_proposal(reference=_selector()),
            ref_registry,
            "sess-1",
            workspace,
            (),
            limits,
            references=(REFERENCE, other),
        )

    plan = compile_agent_proposal(
        _refp_proposal(reference=_selector(source_release="release 60")),
        ref_registry,
        "sess-1",
        workspace,
        (),
        limits,
        references=(REFERENCE, other),
    )

    assert plan.steps[0].reference_sha256 == "b" * 64


def test_same_release_different_source_is_a_registry_error(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    ncbi = REFERENCE.model_copy(update={"source": "NCBI RefSeq", "sha256": "b" * 64})

    with pytest.raises(ValueError, match="across sources"):
        compile_agent_proposal(
            _refp_proposal(reference=_selector()),
            ref_registry,
            "sess-1",
            workspace,
            (),
            limits,
            references=(REFERENCE, ncbi),
        )


def test_an_exact_spelling_wins_over_the_folded_fallback(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    folded = REFERENCE.model_copy(update={"assembly": "IRGSP_1.0", "sha256": "b" * 64})

    plan = compile_agent_proposal(
        _refp_proposal(reference=_selector(assembly="IRGSP-1.0")),
        ref_registry,
        "sess-1",
        workspace,
        (),
        limits,
        references=(REFERENCE, folded),
    )

    assert plan.steps[0].reference_sha256 == REFERENCE.sha256


def test_a_blank_release_means_any_release() -> None:
    selector = ReferenceSelector(organism="Oryza_sativa", assembly="IRGSP-1.0", source_release="  ")

    assert selector.source_release is None


def test_the_same_selector_compiles_to_the_same_plan(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    first = compile_agent_proposal(
        _refp_proposal(reference=_selector()),
        ref_registry,
        "sess-1",
        workspace,
        (),
        limits,
        references=(REFERENCE,),
    )
    second = compile_agent_proposal(
        _refp_proposal(reference=_selector()),
        ref_registry,
        "sess-1",
        workspace,
        (),
        limits,
        references=(REFERENCE,),
    )

    assert first.plan_id == second.plan_id


def test_the_runner_rereads_the_registry_after_a_pin(tmp_path: Path, registry_dir: Path) -> None:
    """N1: the runner is built before the pin; it must re-read the registry."""
    write_pipeline(registry_dir, "refp", reference_required=True)
    registry = RegistryIndex(registry_dir)
    path = _registry_yaml(tmp_path, "PLACEHOLDER")
    plan = compile_agent_proposal(
        _refp_proposal(reference=_selector()),
        registry,
        "sess-1",
        tmp_path,
        (),
        PlanLimits(max_parallel=2, memory_budget_gb=4.0),
        references=(REFERENCE,),
    )
    runner = NextflowStepRunner(
        registry, NextflowConfig(), session_id="sess-1", references_path=path
    )

    with pytest.raises(ValueError, match="not in the registry"):
        runner._reference_for(plan.steps[0])

    _registry_yaml(tmp_path, "a" * 64)

    assert runner._reference_for(plan.steps[0]).sha256 == "a" * 64


def test_the_runner_refuses_a_plan_that_disagrees_with_the_session_pin(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """N4: relaunch_attempt bypasses validate_plan; the runner is the last guard."""
    plan = compile_agent_proposal(
        _refp_proposal(reference=_selector()),
        ref_registry,
        "sess-1",
        workspace,
        (),
        limits,
        references=(REFERENCE,),
    )
    runner = NextflowStepRunner(
        ref_registry, NextflowConfig(), session_id="sess-1", reference=REFERENCE
    )

    assert runner._reference_for(plan.steps[0]) == REFERENCE
    other = REFERENCE.model_copy(update={"sha256": "b" * 64})
    conflicting = NextflowStepRunner(
        ref_registry, NextflowConfig(), session_id="sess-1", reference=other
    )
    with pytest.raises(ValueError, match="cannot override"):
        conflicting._reference_for(plan.steps[0])


def test_a_digest_mapping_to_several_identities_is_refused() -> None:
    """N5: the plan records no identity, so an ambiguous digest must fail closed."""
    from loom.execution.compiler import _entry_by_digest

    tomato = REFERENCE.model_copy(update={"organism": "Solanum_lycopersicum", "assembly": "SL4.0"})
    with pytest.raises(ValueError, match="several registry identities"):
        _entry_by_digest((REFERENCE, tomato), REFERENCE.sha256)


def test_a_placeholder_release_is_ambiguous_not_unpinned(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """N2: two unpinned releases are two references, not one."""
    other = REFERENCE.model_copy(update={"source_release": "release 60"})

    with pytest.raises(ValueError, match="pass source_release"):
        compile_agent_proposal(
            _refp_proposal(reference=_selector()),
            ref_registry,
            "sess-1",
            workspace,
            (),
            limits,
            references=(REFERENCE, other),
        )


def test_plan_service_fails_closed_when_the_registry_drops_the_identity(
    tmp_path: Path, registry_dir: Path, limits: PlanLimits
) -> None:
    """N6: a readable registry without the identity is an error, not a stale launch."""
    write_pipeline(registry_dir, "refp", reference_required=True)
    registry = RegistryIndex(registry_dir)
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("sess-1", source="interactive")
    path = _registry_yaml(tmp_path, "a" * 64)
    service = PlanService(
        store,
        registry,
        session_id="sess-1",
        workspace=tmp_path,
        read_roots=(tmp_path,),
        limits=limits,
        step_runner=None,
        base_work_dir=tmp_path / "work",
        owner_instance_id="owner",
        boot_id="boot",
        reference=REFERENCE,
        references_path=path,
    )
    path.write_text(
        yaml.safe_dump(
            [
                {
                    "organism": "Solanum_lycopersicum",
                    "assembly": "SL4.0",
                    "source": "Ensembl Plants",
                    "source_release": "release 59",
                    "sha256": "b" * 64,
                    "annotation_quality": "high",
                }
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="no longer in the registry"):
        service._session_entry()


def test_a_digest_shared_by_two_sources_is_refused_at_compile(
    ref_registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    """M1: compile must not accept a digest that validate/launch will refuse."""
    ncbi = REFERENCE.model_copy(update={"source": "NCBI RefSeq"})

    with pytest.raises(ValueError, match="maps to several registry identities"):
        compile_agent_proposal(
            _refp_proposal(reference=_selector()),
            ref_registry,
            "sess-1",
            workspace,
            (),
            limits,
            references=(REFERENCE, ncbi),
        )


def test_an_empty_registry_file_fails_closed(
    tmp_path: Path, registry_dir: Path, limits: PlanLimits
) -> None:
    """M2: a present-but-empty registry is not the same as an absent one."""
    write_pipeline(registry_dir, "refp", reference_required=True)
    registry = RegistryIndex(registry_dir)
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("sess-1", source="interactive")
    path = tmp_path / "registry.yaml"
    path.write_text("[]", encoding="utf-8")
    service = PlanService(
        store,
        registry,
        session_id="sess-1",
        workspace=tmp_path,
        read_roots=(tmp_path,),
        limits=limits,
        step_runner=None,
        base_work_dir=tmp_path / "work",
        owner_instance_id="owner",
        boot_id="boot",
        reference=REFERENCE,
        references_path=path,
    )

    with pytest.raises(ValueError, match="no longer in the registry"):
        service._session_entry()


def test_a_reference_free_plan_still_compiles_after_a_registry_drop(
    tmp_path: Path, registry_dir: Path, limits: PlanLimits
) -> None:
    """M3: a registry edit must not break reference-free work."""
    write_pipeline(registry_dir, "demo")
    registry = RegistryIndex(registry_dir)
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("sess-1", source="interactive")
    path = _registry_yaml(tmp_path, "b" * 64)  # the session identity is absent
    service = PlanService(
        store,
        registry,
        session_id="sess-1",
        workspace=tmp_path,
        read_roots=(tmp_path,),
        limits=limits,
        step_runner=None,
        base_work_dir=tmp_path / "work",
        owner_instance_id="owner",
        boot_id="boot",
        reference=REFERENCE,
        references_path=path,
    )

    plan = service.compile_single("demo")

    assert plan.steps[0].reference_sha256 is None


class _OkRunner:
    """A step runner that satisfies every declared output (no Nextflow)."""

    def run(self, step: Any, inputs: Any, token: Any, *, run_id: str, work_dir: Path) -> Any:
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        for output in step.outputs:
            target = work_dir / output.glob
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("output\n", encoding="utf-8")
        return StepExecution(state=RunState.SUCCEEDED, exit_code=0, work_dir=work_dir, pid=1)


def test_execute_of_a_reference_free_plan_ignores_a_dropped_identity(
    tmp_path: Path, registry_dir: Path, limits: PlanLimits
) -> None:
    """M3 on the execute path: a registry edit must not fail reference-free runs."""
    write_pipeline(registry_dir, "demo")
    registry = RegistryIndex(registry_dir)
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("sess-1", source="interactive")
    path = _registry_yaml(tmp_path, "b" * 64)  # the session identity is absent
    service = PlanService(
        store,
        registry,
        session_id="sess-1",
        workspace=tmp_path,
        read_roots=(tmp_path,),
        limits=limits,
        step_runner=_OkRunner(),
        base_work_dir=tmp_path / "work",
        owner_instance_id="owner",
        boot_id="boot",
        reference=REFERENCE,
        references_path=path,
    )
    plan = service.compile_single("demo")
    service.save(plan)

    run = service.execute(plan)

    assert run.status is PlanStatus.SUCCEEDED


def test_an_unknown_pipeline_reports_its_own_error(
    tmp_path: Path, registry_dir: Path, limits: PlanLimits
) -> None:
    """M3 nit: a typo must not be reported as a missing session reference."""
    registry = RegistryIndex(registry_dir)
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("sess-1", source="interactive")
    path = _registry_yaml(tmp_path, "b" * 64)
    service = PlanService(
        store,
        registry,
        session_id="sess-1",
        workspace=tmp_path,
        read_roots=(tmp_path,),
        limits=limits,
        step_runner=None,
        base_work_dir=tmp_path / "work",
        owner_instance_id="owner",
        boot_id="boot",
        reference=REFERENCE,
        references_path=path,
    )

    with pytest.raises(ValueError, match="is not in the registry"):
        service.compile_single("nope")


def test_plan_service_picks_up_a_reference_pinned_mid_session(
    tmp_path: Path, registry_dir: Path, limits: PlanLimits
) -> None:
    """Unpinned registry refuses; the pin makes the same proposal compile.

    This is the text-only-session contract: the registry is re-read at compile
    time, so pin_reference followed by run_plan works without a restart.
    """
    write_pipeline(registry_dir, "refp", reference_required=True)
    registry = RegistryIndex(registry_dir)
    path = _registry_yaml(tmp_path, "PLACEHOLDER")
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("sess-1", source="interactive")
    service = PlanService(
        store,
        registry,
        session_id="sess-1",
        workspace=tmp_path,
        read_roots=(tmp_path,),
        limits=limits,
        step_runner=None,
        base_work_dir=tmp_path / "work",
        owner_instance_id="owner",
        boot_id="boot",
        references_path=path,
    )
    proposal = _refp_proposal(reference=_selector())

    with pytest.raises(ValueError, match="not pinned"):
        service.compile_proposal(proposal)

    _registry_yaml(tmp_path, "a" * 64)
    plan = service.compile_proposal(proposal)

    assert plan.steps[0].reference_sha256 == "a" * 64


# --------------------------------------------------------------------------
# Local script proposals: the agent's own .nf through run_plan
# --------------------------------------------------------------------------


def _write_script(
    workspace: Path, name: str = "scripts/analysis.nf", body: str = "process A {}\n"
) -> Path:
    path = workspace / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _script_proposal(script: str = "scripts/analysis.nf", **overrides: Any) -> PlanProposal:
    return _proposal(
        ProposalStep(
            id="custom",
            pipeline="local-run",
            script=script,
            outputs=(ProposalOutput(name="summary", glob="results/summary.tsv"),),
            **overrides,
        )
    )


def test_a_local_script_step_compiles_with_verified_outputs(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    path = _write_script(workspace)

    plan = compile_agent_proposal(_script_proposal(), registry, "sess-1", workspace, (), limits)

    step = plan.steps[0]
    assert step.script == str(path.resolve())
    assert step.script_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert step.outputs == (
        OutputContract(name="summary", glob="results/summary.tsv", kind="file", min_bytes=1),
    )
    assert step.pipeline == "local-run"
    assert step.resources == ResourceRequest(memory_gb=1.0, measured=False)
    assert step.reference_sha256 is None
    assert validate_plan(plan, registry, workspace, ()) is None


def test_script_bytes_change_the_plan_identity(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    path = _write_script(workspace)
    first = compile_agent_proposal(_script_proposal(), registry, "sess-1", workspace, (), limits)

    path.write_text("process B {}\n", encoding="utf-8")
    second = compile_agent_proposal(_script_proposal(), registry, "sess-1", workspace, (), limits)

    assert first.plan_id != second.plan_id
    assert first.steps[0].pipeline_content_hash != second.steps[0].pipeline_content_hash
    # The stored first plan no longer describes the file on disk.
    with pytest.raises(ValueError, match="changed"):
        validate_plan(first, registry, workspace, ())


@pytest.mark.parametrize(
    "script",
    [
        "/etc/analysis.nf",
        "../outside.nf",
        "scripts/../analysis.nf",
        "scripts/notes.txt",
        "scripts/helper.py",
        "",
    ],
)
def test_a_script_path_outside_the_contract_is_refused(script: str) -> None:
    with pytest.raises(ValidationError):
        ProposalStep(
            id="custom",
            pipeline="local-run",
            script=script,
            outputs=(ProposalOutput(name="summary", glob="results/summary.tsv"),),
        )


def test_a_missing_local_script_is_refused(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    with pytest.raises(ValueError, match="missing"):
        compile_agent_proposal(
            _script_proposal("scripts/missing.nf"), registry, "sess-1", workspace, (), limits
        )


def test_a_symlinked_script_cannot_escape_the_workspace(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.nf"
    outside.write_text("process B {}\n", encoding="utf-8")
    (workspace / "scripts").mkdir()
    (workspace / "scripts" / "escape.nf").symlink_to(outside)

    with pytest.raises(ValueError, match="inside the session workspace"):
        compile_agent_proposal(
            _script_proposal("scripts/escape.nf"), registry, "sess-1", workspace, (), limits
        )


def test_a_script_step_must_declare_outputs() -> None:
    with pytest.raises(ValidationError, match="outputs"):
        ProposalStep(id="custom", pipeline="local-run", script="scripts/analysis.nf")


def test_a_registry_step_cannot_declare_outputs() -> None:
    with pytest.raises(ValidationError, match="compiler-owned"):
        ProposalStep(
            id="demo",
            pipeline="demo",
            outputs=(ProposalOutput(name="summary", glob="results/summary.tsv"),),
        )


def test_a_script_step_cannot_select_a_reference(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    _write_script(workspace)
    proposal = _script_proposal(
        reference=ReferenceSelector(organism="Oryza_sativa", assembly="IRGSP-1.0")
    )

    with pytest.raises(ValueError, match="reference"):
        compile_agent_proposal(proposal, registry, "sess-1", workspace, (), limits)


def test_the_runner_builds_a_local_script_launch_spec(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    path = _write_script(workspace)
    plan = compile_agent_proposal(_script_proposal(), registry, "sess-1", workspace, (), limits)

    spec = _script_pipeline(plan.steps[0])

    assert spec.nextflow.pipeline == str(path.resolve())
    assert spec.nextflow.profile is None
    assert spec.reference_required is False
    assert spec.passthrough_params is True
    assert spec.parameters == []


def test_the_runner_refuses_a_script_edited_after_compilation(
    registry: RegistryIndex, workspace: Path, limits: PlanLimits
) -> None:
    path = _write_script(workspace)
    plan = compile_agent_proposal(_script_proposal(), registry, "sess-1", workspace, (), limits)

    path.write_text("process B {}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="changed"):
        _script_pipeline(plan.steps[0])


def test_a_step_without_an_environment_never_sees_another_steps_prefix(
    registry: RegistryIndex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launch lock must cover the env=None branch too.

    run_pipeline starts Popen with the inherited os.environ, and
    _launched_environment patches it globally for the duration of the call. A
    step that declared no environment must not inherit the prefix of a step
    launching at the same time.
    """
    import os
    import threading
    import time

    import loom.execution.nextflow_runner as step_runner
    from loom.execution.executor import CancellationToken
    from loom.runner.nextflow import RunHandle

    env_root = tmp_path / "envs"
    (env_root / "myenv" / "bin").mkdir(parents=True)
    work = tmp_path / "work"
    a_inside = threading.Event()
    release_a = threading.Event()
    seen: dict[str, str] = {}

    def fake_run_pipeline(
        request: Any, config: Any, *, run_id: Any = None, work_dir: Any = None, resume: bool = False
    ) -> RunHandle:
        first = os.environ.get("PATH", "").split(os.pathsep)[0]
        if request.session_id == "A":
            a_inside.set()
            release_a.wait(10)
        seen[request.session_id] = first
        directory = Path(work_dir)
        return RunHandle(
            run_id=run_id or "run",
            work_dir=directory,
            trace_path=directory / "trace.txt",
            params_file=directory / "params.yaml",
            command=[],
            process=None,
        )

    monkeypatch.setattr(step_runner, "run_pipeline", fake_run_pipeline)

    step = PlanStep(
        id="demo",
        pipeline="demo",
        pipeline_content_hash="a" * 64,
        outputs=(OutputContract(name="summary", glob="results/summary.tsv"),),
    )
    env_bin = str((env_root / "myenv" / "bin").resolve())

    def launch(session: str, declared_env: str | None) -> None:
        runner = NextflowStepRunner(
            registry, NextflowConfig(), session_id=session, env_root=env_root
        )
        runner.run(
            step.model_copy(update={"env": declared_env}),
            {},
            CancellationToken(),
            run_id=session,
            work_dir=work / session,
        )

    a = threading.Thread(target=launch, args=("A", "myenv"))
    a.start()
    assert a_inside.wait(5)
    b = threading.Thread(target=launch, args=("B", None))
    b.start()
    # B had its chance to reach the launch: the env step is still inside.
    time.sleep(0.3)
    release_a.set()
    a.join(10)
    b.join(10)

    assert seen["A"] == env_bin  # control: the env step saw its own prefix
    assert seen["B"] != env_bin  # the env-less step must not inherit it
