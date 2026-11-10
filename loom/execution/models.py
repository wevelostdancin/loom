"""Immutable execution-plan contracts (spec §4.1).

The planning layer is pure: it validates a proposed goal/steps against the
registry and the allowed filesystem roots and returns an immutable
:class:`ExecutionPlan`. It never launches a runner, writes a ledger row or
touches persistence — those are later tasks.

Determinism is structural: ``plan_id`` is ``plan-<sha256(body)>`` over the
canonical session id, goal and ordered steps (resolved inputs/params,
preparation commands, pipeline content hashes, output contracts,
``parent_run_id``). It deliberately excludes
``plan_id``, ``plan_hash``, ``revision``, ``limits``, ``created_at``,
``created_by`` and manifest ``source`` provenance: recompiling identical
logic yields the same id. ``plan_hash`` covers the whole stored plan except
itself, so any post-validation mutation is detectable.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

__all__ = [
    "OPEN_RUN_STATES",
    "TERMINAL_RUN_STATES",
    "ExecutionPlan",
    "OutputContract",
    "PlanLimits",
    "PlanProposal",
    "PlanRun",
    "PlanStatus",
    "PlanStep",
    "ProposalStep",
    "ReferenceSelector",
    "ResourceRequest",
    "RetryPolicy",
    "RunState",
    "StepRun",
    "StepStatus",
    "VerificationState",
    "canonical_json",
    "seal_plan",
]

#: A parameter value a manifest modeled: nested structures are never launched.
ScalarParam = bool | int | float | str

_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
_SHA256_PATTERN = r"^[0-9a-f]{64}$"
_PLAN_ID_PATTERN = r"^(plan-[0-9a-f]{64})?$"
_SHA256_OR_EMPTY_PATTERN = r"^([0-9a-f]{64})?$"
_STEP_REFERENCE_PREFIX = "$steps."


class PlanStatus(StrEnum):
    """Lifecycle of one plan run (spec §4.1)."""

    PLANNED = "planned"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    FAILED_OPTIONAL = "failed_optional"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    SUCCEEDED_WITH_WARNINGS = "succeeded_with_warnings"


class StepStatus(StrEnum):
    """Lifecycle of one plan step; optional failures are distinct."""

    PLANNED = "planned"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    FAILED_OPTIONAL = "failed_optional"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    SUCCEEDED_WITH_WARNINGS = "succeeded_with_warnings"


class RunState(StrEnum):
    """Execution state of one write-ahead RunRecord (spec §4.1, §4.5)."""

    PRELAUNCH = "prelaunch"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    VERIFIED_WITHOUT_EXIT_CODE = "verified_without_exit_code"
    ACCEPTED_WITHOUT_EXIT_CODE = "accepted_without_exit_code"


class VerificationState(StrEnum):
    """Verification of the frozen outputs of one run (spec §4.1, §4.6)."""

    UNVERIFIED = "unverified"
    VERIFIED = "verified"
    INVALID = "invalid"


#: States that still need reconciliation, ownership adoption or a human
#: decision. An open run blocks activating a new plan revision.
OPEN_RUN_STATES = frozenset(
    {
        RunState.PRELAUNCH,
        RunState.RUNNING,
        RunState.INTERRUPTED,
        RunState.VERIFIED_WITHOUT_EXIT_CODE,
    }
)

#: Execution history that can never be rewritten; only verification_state may
#: be invalidated afterwards, with an audit event.
TERMINAL_RUN_STATES = frozenset(
    {
        RunState.SUCCEEDED,
        RunState.FAILED,
        RunState.CANCELLED,
        RunState.ACCEPTED_WITHOUT_EXIT_CODE,
    }
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def canonical_json(value: Any) -> str:
    """Strict stable serialization: sorted keys, compact, no NaN/Infinity."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def step_reference(raw: str) -> tuple[str, str] | None:
    """Parse a ``$steps.<id>.<output>`` input reference.

    Returns ``None`` when the value is an ordinary path and raises for a
    malformed reference: an ambiguous reference must never be guessed at
    execution time.
    """
    if not raw.startswith(_STEP_REFERENCE_PREFIX):
        return None
    body = raw[len(_STEP_REFERENCE_PREFIX) :]
    step_id, separator, output_name = body.partition(".")
    if not separator or not step_id or not output_name:
        raise ValueError(f"malformed step reference: {raw!r}")
    return step_id, output_name


class RetryPolicy(_Strict):
    """Bounded retry policy for one step; the default is a single attempt."""

    max_attempts: int = Field(default=1, ge=1, le=5)


class ResourceRequest(_Strict):
    """Memory hint for one step; ``measured=False`` until profiling proves it."""

    memory_gb: float = Field(gt=0, allow_inf_nan=False)
    measured: bool = False


class PlanLimits(_Strict):
    """Resource bounds for one plan run (spec §4.1)."""

    max_parallel: int = Field(default=1, ge=1, le=64)
    memory_budget_gb: float = Field(default=8.0, gt=0, allow_inf_nan=False)


class OutputEscapeError(ValueError):
    """A declared output resolves outside its attempt work dir."""


class OutputContract(_Strict):
    """A required output of one step, compiled from ``expected_outputs``.

    Files are verified by size (``min_bytes``, default 1) and sha256; directory
    outputs require a non-empty deterministic tree manifest/hash (the verifier
    is a later task). A glob with several matches is resolved deterministically
    by :meth:`resolve_matches`: sorted, first is canonical, all are recorded.
    """

    name: str = Field(pattern=_NAME_PATTERN)
    glob: str = Field(min_length=1)
    kind: Literal["file", "dir"] = "file"
    min_bytes: int = Field(default=1, ge=0)

    @field_validator("glob")
    @classmethod
    def _relative_glob(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("output glob must not contain NUL")
        path = Path(value)
        if path.is_absolute():
            raise ValueError(f"output glob must be relative to the run dir: {value!r}")
        if ".." in path.parts:
            raise ValueError(f"output glob must not escape the run dir: {value!r}")
        if path in (Path(""), Path(".")):
            raise ValueError("output glob must name a path inside the run dir, not the run dir")
        return value

    @model_validator(mode="after")
    def _size_contract(self) -> OutputContract:
        if self.kind == "dir":
            if "min_bytes" in self.model_fields_set and self.min_bytes != 0:
                raise ValueError(
                    "directory outputs are verified by a tree manifest; min_bytes must be 0"
                )
            object.__setattr__(self, "min_bytes", 0)
            return self
        if self.min_bytes < 1:
            raise ValueError("file outputs need min_bytes >= 1")
        return self

    def resolve_matches(self, work_dir: str | Path) -> tuple[Path, ...]:
        """Deterministically resolve this contract inside a run directory.

        Matches are sorted lexicographically (the first one is canonical) and
        every match must stay inside ``work_dir``: a symlink planted by a
        pipeline cannot turn a declared output into an arbitrary file read.
        """
        root = Path(work_dir).resolve()
        if not root.is_dir():
            return ()
        matches: list[Path] = []
        for candidate in root.glob(self.glob):
            try:
                resolved = candidate.resolve()
            except (OSError, RuntimeError) as exc:
                # A symlink loop or unreadable path: no real path can be
                # attributed, and it is not an escape either.
                raise RuntimeError(
                    f"output {self.name!r} cannot be resolved: {candidate}: {exc}"
                ) from exc
            if resolved != root and root not in resolved.parents:
                raise OutputEscapeError(f"output {self.name!r} escapes the run dir: {candidate}")
            matches.append(resolved)
        return tuple(sorted(matches))


class PlanStep(_Strict):
    """One resolved step of an execution plan (spec §4.1)."""

    id: str = Field(pattern=_NAME_PATTERN)
    kind: Literal["pipeline", "repair"] = "pipeline"
    pipeline: str = Field(pattern=_NAME_PATTERN)
    needs: tuple[str, ...] = ()
    inputs: dict[str, str] = Field(default_factory=dict)
    params: dict[str, ScalarParam] = Field(default_factory=dict)
    #: argv preparation commands (bwa index, samtools faidx) run in the attempt
    #: work dir BEFORE Nextflow starts. Repair-only: a normal launch prepares
    #: nothing. Each command is an argv, never a shell line.
    pre_commands: tuple[tuple[str, ...], ...] = ()
    outputs: tuple[OutputContract, ...] = ()
    optional: bool = False
    resources: ResourceRequest = Field(default_factory=lambda: ResourceRequest(memory_gb=1.0))
    retry_policy: RetryPolicy = Field(default_factory=RetryPolicy)
    #: sha256 of the canonical PipelineSpec plus the local .nf bytes.
    pipeline_content_hash: str = Field(pattern=_SHA256_PATTERN)
    #: Pinned reference digest, when this step consumes a reference.
    reference_sha256: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    #: The run a healing revision repairs; required for kind="repair" only.
    parent_run_id: str | None = Field(default=None, pattern=_NAME_PATTERN)
    #: Manifest provenance for a reproduce pipeline outside the registry.
    source: str | None = None

    @field_validator("source")
    @classmethod
    def _source_is_provenance(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("manifest provenance source must not be empty")
        if value != value.strip():
            raise ValueError("manifest provenance source must not have surrounding whitespace")
        return value

    @field_validator("inputs")
    @classmethod
    def _input_keys(cls, value: dict[str, str]) -> dict[str, str]:
        for key, raw in value.items():
            if not key:
                raise ValueError("input names must not be empty")
            if not raw:
                raise ValueError(f"input {key!r} must not be empty")
        return value

    @field_validator("params")
    @classmethod
    def _scalar_params(cls, value: dict[str, ScalarParam]) -> dict[str, ScalarParam]:
        for key, item in value.items():
            if not key:
                raise ValueError("parameter names must not be empty")
            if not isinstance(item, bool | int | float | str):
                raise ValueError(f"parameter {key!r} must be a scalar")
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError(f"parameter {key!r} must be finite")
        return value

    @field_validator("pre_commands")
    @classmethod
    def _argv_commands(cls, value: tuple[tuple[str, ...], ...]) -> tuple[tuple[str, ...], ...]:
        """Every preparation command is a non-empty argv of non-empty strings.

        argv is the contract: the runner passes the list to exec, so no shell
        ever parses it and a quoted argument stays one argument. An empty
        command or argument names nothing runnable, and a NUL cannot reach exec.
        """
        for command in value:
            if not command:
                raise ValueError("a pre-command must be a non-empty argv")
            for argument in command:
                if not argument:
                    raise ValueError("pre-command arguments must be non-empty strings")
                if "\x00" in argument:
                    raise ValueError("pre-command arguments must not contain NUL")
        return value

    @model_validator(mode="after")
    def _step_contract(self) -> PlanStep:
        if len(set(self.needs)) != len(self.needs):
            raise ValueError(f"step {self.id!r}: duplicate dependencies")
        if self.kind == "repair" and self.parent_run_id is None:
            raise ValueError(f"step {self.id!r}: a repair step needs parent_run_id")
        if self.kind == "pipeline" and self.parent_run_id is not None:
            raise ValueError(f"step {self.id!r}: a pipeline step must not set parent_run_id")
        if self.kind != "repair" and self.pre_commands:
            raise ValueError(f"step {self.id!r}: only a repair step may declare pre-commands")
        names = [contract.name for contract in self.outputs]
        duplicates = sorted(name for name, count in Counter(names).items() if count > 1)
        if duplicates:
            raise ValueError(f"step {self.id!r}: duplicate output names: {', '.join(duplicates)}")
        return self


class ReferenceSelector(_Strict):
    """A reference a proposal asks for by identity, resolved by the compiler.

    A text-only session has no analysis.yaml to name a reference, so the step
    names the identity instead (organism/assembly, plus the source release when
    the registry holds several) and the compiler resolves it to the pinned
    entry. Resolution happens at compile time, so a reference pinned earlier in
    the same session is picked up by the next run_plan call.
    """

    organism: str = Field(min_length=1, max_length=200)
    assembly: str = Field(min_length=1, max_length=200)
    source_release: str | None = Field(default=None, max_length=200)

    @field_validator("organism", "assembly")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped

    @field_validator("source_release")
    @classmethod
    def _blank_release_is_none(cls, value: str | None) -> str | None:
        """A blank release means "any", never a literal empty string to match."""
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class ProposalStep(_Strict):
    """A step as proposed by a model: only declarative fields, no hashes.

    Outputs, resources, content hashes and provenance are compiler-owned: a
    proposal can describe *what* to run and on *which* inputs, never how the
    result is verified or which manifest is claimed.
    """

    id: str = Field(pattern=_NAME_PATTERN)
    kind: Literal["pipeline", "repair"] = "pipeline"
    pipeline: str = Field(pattern=_NAME_PATTERN)
    needs: tuple[str, ...] = ()
    inputs: dict[str, str] = Field(default_factory=dict)
    params: dict[str, ScalarParam] = Field(default_factory=dict)
    optional: bool = False
    parent_run_id: str | None = Field(default=None, pattern=_NAME_PATTERN)
    #: The reference this step consumes, by identity; resolved against the
    #: registry at compile time. None keeps the session's resolved reference.
    reference: ReferenceSelector | None = None

    @field_validator("params")
    @classmethod
    def _scalar_params(cls, value: dict[str, ScalarParam]) -> dict[str, ScalarParam]:
        for key, item in value.items():
            if not isinstance(item, bool | int | float | str):
                raise ValueError(f"parameter {key!r} must be a scalar")
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError(f"parameter {key!r} must be finite")
        return value


class PlanProposal(_Strict):
    """A model-proposed plan: a goal and steps, with no plan-level authority.

    ``session_id``, ``plan_id``, ``revision``, ``limits``, ``policy`` and
    ``plan_hash`` are deliberately absent and rejected by ``extra="forbid"``:
    identity, budgets and policy are server-owned.
    """

    goal: str = Field(min_length=1)
    steps: tuple[ProposalStep, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_step_ids(self) -> PlanProposal:
        ids = [step.id for step in self.steps]
        duplicates = sorted(step_id for step_id, count in Counter(ids).items() if count > 1)
        if duplicates:
            raise ValueError(f"step ids must be unique: {', '.join(duplicates)}")
        return self


class StepRun(_Strict):
    """Outcome of one step inside a :class:`PlanRun`."""

    step_id: str = Field(pattern=_NAME_PATTERN)
    status: StepStatus
    run_id: str | None = None
    work_dir: str | None = None
    exit_code: int | None = None
    error_code: str | None = None
    error: str | None = None


class PlanRun(_Strict):
    """Immutable result of executing a stored plan (produced by Task 4)."""

    run_id: str = Field(min_length=1)
    plan_id: str = Field(pattern=r"^plan-[0-9a-f]{64}$")
    revision: int = Field(ge=1)
    session_id: str = Field(min_length=1)
    status: PlanStatus
    steps: tuple[StepRun, ...] = ()
    error: str | None = None

    @model_validator(mode="after")
    def _unique_step_ids(self) -> PlanRun:
        ids = [step.step_id for step in self.steps]
        if len(set(ids)) != len(ids):
            raise ValueError("plan run step ids must be unique")
        return self


class ExecutionPlan(_Strict):
    """The only executable plan: immutable, seeded and hash-sealed (spec §4.1)."""

    plan_id: str = Field(pattern=_PLAN_ID_PATTERN)
    session_id: str = Field(min_length=1)
    revision: int = Field(default=1, ge=1)
    goal: str = Field(min_length=1)
    steps: tuple[PlanStep, ...] = Field(min_length=1)
    created_by: str = Field(default="compiler", min_length=1)
    plan_hash: str = Field(pattern=_SHA256_OR_EMPTY_PATTERN)
    limits: PlanLimits

    @model_validator(mode="after")
    def _check_identity(self) -> ExecutionPlan:
        _check_graph(self.steps)
        if self.plan_id != plan_id_for(self):
            raise ValueError("plan_id does not match the canonical plan body: the plan was mutated")
        if self.plan_hash != plan_hash_for(self):
            raise ValueError("plan_hash does not match the canonical plan: the plan was mutated")
        return self

    def verify_integrity(self) -> None:
        """Recompute both digests; a mutated body blocks execution."""
        if self.plan_id != plan_id_for(self):
            raise ValueError(
                "plan body does not match plan_id: the plan was mutated after compilation"
            )
        if self.plan_hash != plan_hash_for(self):
            raise ValueError(
                "plan body does not match plan_hash: the plan was mutated after compilation"
            )


def seal_plan(
    *,
    session_id: str,
    goal: str,
    steps: Sequence[PlanStep],
    limits: PlanLimits,
    created_by: str = "compiler",
    revision: int = 1,
) -> ExecutionPlan:
    """Build a plan and mint its identity; the only way a plan is created.

    ``ExecutionPlan.model_validate`` and the constructor require an existing
    ``plan_id``/``plan_hash`` and only verify them, so a manufactured plan can
    never acquire identity implicitly. Compilers call this factory, which
    computes both digests and re-validates the complete plan.
    """
    draft = ExecutionPlan.model_construct(
        plan_id="",
        session_id=session_id,
        revision=revision,
        goal=goal,
        steps=tuple(steps),
        created_by=created_by,
        plan_hash="",
        limits=limits,
    )
    object.__setattr__(draft, "plan_id", plan_id_for(draft))
    object.__setattr__(draft, "plan_hash", plan_hash_for(draft))
    return ExecutionPlan.model_validate(draft.model_dump(mode="json"))


def _step_body(step: PlanStep) -> dict[str, Any]:
    """Logic-only step projection for plan identity (manifest source excluded)."""
    return {
        "id": step.id,
        "kind": step.kind,
        "pipeline": step.pipeline,
        "needs": sorted(step.needs),
        "inputs": dict(step.inputs),
        "params": dict(step.params),
        "pre_commands": [list(command) for command in step.pre_commands],
        "outputs": [
            {
                "name": contract.name,
                "glob": contract.glob,
                "kind": contract.kind,
                "min_bytes": contract.min_bytes,
            }
            for contract in step.outputs
        ],
        "optional": step.optional,
        "resources": {
            "memory_gb": step.resources.memory_gb,
            "measured": step.resources.measured,
        },
        "retry_policy": {"max_attempts": step.retry_policy.max_attempts},
        "pipeline_content_hash": step.pipeline_content_hash,
        "reference_sha256": step.reference_sha256,
        "parent_run_id": step.parent_run_id,
    }


def plan_id_for(plan: ExecutionPlan) -> str:
    """``plan-<sha256(body)>``; independent of servers, limits and randomness."""
    body = {
        "session_id": plan.session_id,
        "goal": plan.goal,
        "steps": [_step_body(step) for step in plan.steps],
    }
    digest = hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()
    return f"plan-{digest}"


def plan_hash_for(plan: ExecutionPlan) -> str:
    """sha256 of the canonical plan without ``plan_hash`` (spec §4.1)."""
    payload = plan.model_dump(mode="json", exclude={"plan_hash"})
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _check_graph(steps: Sequence[PlanStep]) -> None:
    """Unique ids, known acyclic dependencies and resolvable step references."""
    ids = [step.id for step in steps]
    duplicates = sorted(step_id for step_id, count in Counter(ids).items() if count > 1)
    if duplicates:
        raise ValueError(f"step ids must be unique: {', '.join(duplicates)}")
    by_id = {step.id: step for step in steps}
    outputs = {step.id: {contract.name for contract in step.outputs} for step in steps}

    dependencies: dict[str, set[str]] = {}
    for step in steps:
        implicit: set[str] = set()
        for value in step.inputs.values():
            reference = step_reference(value)
            if reference is None:
                continue
            referenced_id, output_name = reference
            if referenced_id not in by_id:
                raise ValueError(f"step {step.id!r} references unknown step {referenced_id!r}")
            if output_name not in outputs[referenced_id]:
                raise ValueError(
                    f"step {step.id!r} references unknown output {output_name!r} "
                    f"of step {referenced_id!r}"
                )
            implicit.add(referenced_id)
        explicit = set(step.needs)
        unknown = sorted((explicit | implicit) - set(by_id))
        if unknown:
            raise ValueError(f"step {step.id!r} depends on unknown step(s): {', '.join(unknown)}")
        if step.id in explicit | implicit:
            raise ValueError(f"step {step.id!r} depends on itself")
        dependencies[step.id] = explicit | implicit

    resolved: set[str] = set()
    while len(resolved) < len(dependencies):
        ready = {
            step_id
            for step_id, needs in dependencies.items()
            if step_id not in resolved and needs <= resolved
        }
        if not ready:
            pending = sorted(set(dependencies) - resolved)
            raise ValueError(f"the plan has a dependency cycle among {pending}")
        resolved |= ready
