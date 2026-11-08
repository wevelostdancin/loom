"""Compile registry-backed or explicit plans (spec §4.1).

Every compiler takes an explicit registry, workspace, read roots and limits;
there are no hidden globals and no runner calls. Anything that could make a
plan unsafe — unknown/draft pipeline, a path outside the allowed roots, a
malformed dependency, a missing output contract — is refused here, before any
RunRecord or side effect exists.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from loom.execution.models import (
    ExecutionPlan,
    OutputContract,
    PlanLimits,
    PlanProposal,
    PlanStep,
    ReferenceSelector,
    ResourceRequest,
    RetryPolicy,
    canonical_json,
    seal_plan,
    step_reference,
)
from loom.explore.models import ChainSpec
from loom.registry.index import RegistryIndex
from loom.registry.loader import PipelineSpec
from loom.registry.references import PLACEHOLDER_SHA256, ReferenceEntry
from loom.runner.params import validate_params

__all__ = [
    "DEFAULT_MEMORY_GB",
    "compile_agent_proposal",
    "compile_chain",
    "compile_explicit_pipeline",
    "compile_single_pipeline",
    "pipeline_content_hash",
    "validate_plan",
]

#: Memory reservation when a manifest declares no resources hint (GB).
DEFAULT_MEMORY_GB = 1.0
_DATA_DIR = "{data_dir}"


def _resolve_local_script(source: str, registry_root: str | Path) -> Path:
    """Resolve a registry-relative .nf script from the registry or an ancestor.

    Most registries sit at the repository root (./pipelines), so the script
    path is repo-relative and resolves from the registry's parent. A nested
    registry (the synthetic demo lives at examples/<name>/registry) keeps the
    same repo-relative manifest, so the same path must also resolve from a
    higher ancestor. Candidate bases are tried nearest-first and the resolved
    script must stay inside the base it was found under.
    """
    root = Path(registry_root).resolve()
    for base in (root, *root.parents):
        script = (base / source).resolve()
        try:
            script.relative_to(base)
        except ValueError:
            continue
        if script.is_file():
            return script
    raise ValueError(f"local Nextflow script is missing: {source}")


def pipeline_content_hash(pipeline: PipelineSpec, *, registry_root: str | Path) -> str:
    """sha256 of the canonical manifest plus the local .nf bytes it pins.

    A repo-local script is resolved from the recorded registry root (or a
    repository ancestor for a nested registry), never from the current working
    directory, so the digest does not depend on where Loom is started.
    """
    source = pipeline.nextflow.pipeline
    local_script: dict[str, str] | None = None
    if source.endswith(".nf"):
        if Path(source).is_absolute():
            raise ValueError("a local Nextflow script must be registry-relative")
        script = _resolve_local_script(source, registry_root)
        try:
            digest = hashlib.sha256(script.read_bytes()).hexdigest()
        except OSError as exc:
            raise ValueError(f"cannot read local Nextflow script {script}: {exc}") from exc
        local_script = {"path": source, "sha256": digest}
    payload = {"pipeline": pipeline.model_dump(mode="json"), "local_script": local_script}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _roots(
    workspace: str | Path, read_roots: Sequence[str | Path]
) -> tuple[Path, tuple[Path, ...]]:
    ws = Path(workspace).resolve()
    roots = tuple(dict.fromkeys(Path(root).resolve() for root in read_roots))
    return ws, roots


def _resolve_path(raw: str, *, workspace: Path, read_roots: tuple[Path, ...]) -> str:
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ValueError(f"input path must be a non-empty string: {raw!r}")
    candidate = Path(raw.replace(_DATA_DIR, str(workspace)))
    if not candidate.is_absolute():
        candidate = workspace / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"cannot resolve input path {raw!r}: {exc}") from exc
    allowed = (workspace, *read_roots)
    if not any(resolved == root or root in resolved.parents for root in allowed):
        raise ValueError(f"input path is outside the workspace and read roots: {raw!r}")
    return str(resolved)


def _compile_inputs(
    raw_inputs: Mapping[str, str],
    *,
    workspace: Path,
    read_roots: tuple[Path, ...],
) -> dict[str, str]:
    checked: dict[str, str] = {}
    for key, raw in raw_inputs.items():
        if not isinstance(key, str) or not key:
            raise ValueError("input names must be non-empty strings")
        if not isinstance(raw, str):
            raise ValueError(f"input {key!r} must be a path string")
        checked[key] = (
            raw
            if step_reference(raw) is not None
            else _resolve_path(raw, workspace=workspace, read_roots=read_roots)
        )
    return checked


def _validated_params(
    spec: PipelineSpec, raw: Mapping[str, Any] | None
) -> dict[str, bool | int | float | str]:
    """Validate against the manifest and canonicalize declared numeric types.

    Nextflow renders ``1`` and ``1.0`` identically for a float parameter, so
    both must produce the same plan identity; non-finite values are refused
    because canonical JSON cannot represent them safely.
    """
    declared = {param.name: param for param in spec.parameters}
    normalized = validate_params(spec, dict(raw or {}))
    canonical: dict[str, bool | int | float | str] = {}
    for name in sorted(normalized):
        value = normalized[name]
        parameter = declared.get(name)
        if parameter is not None and parameter.type == "float":
            value = float(value)
        elif parameter is not None and parameter.type == "int":
            value = int(value)
        elif parameter is not None and parameter.type == "bool":
            value = bool(value)
        elif parameter is not None and parameter.type == "str":
            value = str(value)
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"parameter {name!r} must be finite")
        canonical[name] = value
    return canonical


def _contracts_for(spec: PipelineSpec) -> tuple[OutputContract, ...]:
    entries = spec.expected_outputs
    if not entries:
        raise ValueError(
            f"pipeline {spec.name!r} declares no expected_outputs: a step without "
            "declared outputs cannot become a successful analytical step"
        )
    names = [entry.name for entry in entries]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"pipeline {spec.name!r}: duplicate output names: {', '.join(duplicates)}")
    return tuple(
        OutputContract(
            name=entry.name,
            glob=entry.path,
            kind=entry.kind,
            min_bytes=1 if entry.kind == "file" else 0,
        )
        for entry in entries
    )


def _is_memory_repair(step: PlanStep, manifest: ResourceRequest) -> bool:
    """A repair revision may raise its memory request above the manifest hint.

    The manifest resources are a hint, and the one thing a repair exists for
    is to give a step that ran out of memory more of it. Every other step
    stays pinned, and a repair may only go UP: a lower request would be a
    silent downgrade of a verified manifest.
    """
    return (
        step.kind == "repair"
        and step.resources.measured is False
        and step.resources.memory_gb > manifest.memory_gb
    )


def _resources_for(spec: PipelineSpec) -> ResourceRequest:
    memory = float(spec.resources.memory_gb) if spec.resources is not None else DEFAULT_MEMORY_GB
    return ResourceRequest(memory_gb=memory, measured=False)


def _require_runnable(registry: RegistryIndex, name: str) -> PipelineSpec:
    try:
        return registry.require_runnable(name)
    except KeyError:
        raise ValueError(f"pipeline {name!r} is not in the registry") from None


def _content_hash(spec: PipelineSpec, registry: RegistryIndex) -> str:
    return pipeline_content_hash(spec, registry_root=Path(registry.path).resolve())


def _step_reference(spec: PipelineSpec, reference: ReferenceEntry | None) -> str | None:
    """The pinned reference digest a step consumes, or None (spec 4.1).

    Only a pipeline that requires a reference pins one: a step whose pipeline
    does not ask for it must not carry a digest it never used (the digest is
    part of plan_id and of the idempotency key, so an unrelated reference would
    fork the plan identity for no reason).
    """
    if not spec.reference_required or reference is None:
        return None
    if reference.sha256 == PLACEHOLDER_SHA256:
        # An unpinned stub is not a digest: the runner refuses it at launch and
        # the session pauses for a human (the reference HITL), so the plan must
        # not claim a pinned reference it does not have.
        return None
    # ReferenceEntry accepts uppercase hex (the registry is case-insensitive);
    # PlanStep requires lowercase, and validate_plan compares the same
    # normalized value, so the plan records one canonical digest.
    return reference.sha256.lower()


def _build_step(
    *,
    step_id: str,
    kind: str,
    spec: PipelineSpec,
    pipeline_hash: str,
    needs: Sequence[str],
    optional: bool,
    inputs: Mapping[str, str],
    params: Mapping[str, Any],
    parent_run_id: str | None,
    source: str | None,
    workspace: Path,
    read_roots: tuple[Path, ...],
    reference: ReferenceEntry | None,
) -> PlanStep:
    return PlanStep(
        id=step_id,
        kind=kind,  # type: ignore[arg-type]
        pipeline=spec.name,
        needs=tuple(needs),
        inputs=_compile_inputs(inputs, workspace=workspace, read_roots=read_roots),
        params=_validated_params(spec, params),
        outputs=_contracts_for(spec),
        optional=optional,
        resources=_resources_for(spec),
        retry_policy=RetryPolicy(),
        pipeline_content_hash=pipeline_hash,
        reference_sha256=_step_reference(spec, reference),
        parent_run_id=parent_run_id,
        source=source,
    )


def compile_chain(
    chain: ChainSpec,
    registry: RegistryIndex,
    session_id: str,
    workspace: str | Path,
    read_roots: Sequence[str | Path],
    limits: PlanLimits,
    *,
    inputs: Mapping[str, str] | None = None,
    reference: ReferenceEntry | None = None,
) -> ExecutionPlan:
    """Compile an explicit chain; base inputs are merged under each step's own.

    reference is the session's resolved reference entry: a step whose pipeline
    requires one pins its sha256 in the plan (spec 4.1), so the plan identity and
    the idempotency key carry the exact digest the run consumed.
    """
    ws, roots = _roots(workspace, read_roots)
    base = _compile_inputs(inputs or {}, workspace=ws, read_roots=roots)
    steps = tuple(
        _build_step(
            step_id=chain_step.id,
            kind="pipeline",
            spec=spec,
            pipeline_hash=_content_hash(spec, registry),
            needs=chain_step.needs,
            optional=chain_step.optional,
            inputs={**base, **dict(chain_step.inputs)},
            params=chain_step.params,
            parent_run_id=None,
            source=None,
            workspace=ws,
            read_roots=roots,
            reference=reference,
        )
        for chain_step in chain.steps
        for spec in (_require_runnable(registry, chain_step.pipeline),)
    )
    return seal_plan(
        session_id=session_id,
        goal=f"Run chain '{chain.id}'",
        steps=steps,
        created_by="chain",
        limits=limits,
    )


def _reference_key(value: str) -> str:
    """A comparison key for a registry identity: case, spaces and dashes folded.

    The registry is curated by hand (Oryza_sativa, IRGSP-1.0), while a model
    names the same organism in prose (Oryza sativa). Folding both sides keeps
    the selector usable without letting two genuinely different identities
    collide: the assembly string is compared as a whole, never as a prefix.
    """
    return value.strip().casefold().replace("-", "_").replace(" ", "_")


def _resolve_selector(
    selector: ReferenceSelector,
    references: Sequence[ReferenceEntry],
    *,
    step_id: str,
) -> ReferenceEntry:
    """Resolve a proposal's reference identity against the registry entries.

    Raises:
        ValueError: No entry matches (the message lists what the registry
            holds), more than one matches (the caller must name the release),
            or the matching entry is still a PLACEHOLDER.
    """
    organism = _reference_key(selector.organism)
    assembly = _reference_key(selector.assembly)
    release = _reference_key(selector.source_release) if selector.source_release else None
    matches = [
        entry
        for entry in references
        if _reference_key(entry.organism) == organism
        and _reference_key(entry.assembly) == assembly
        and (release is None or _reference_key(entry.source_release) == release)
    ]
    if not matches:
        known = (
            ", ".join(sorted(f"{entry.organism}/{entry.assembly}" for entry in references))
            or "(the reference registry is empty)"
        )
        raise ValueError(
            f"step {step_id!r}: reference {selector.organism}/{selector.assembly} is not in "
            f"the reference registry; known: {known}"
        )
    if len(matches) > 1:
        releases = ", ".join(sorted({entry.source_release for entry in matches}))
        raise ValueError(
            f"step {step_id!r}: reference {selector.organism}/{selector.assembly} is ambiguous; "
            f"pass source_release (one of: {releases})"
        )
    return matches[0]


def _proposal_reference(
    proposed: Any,
    spec: PipelineSpec,
    references: Sequence[ReferenceEntry],
    session_reference: ReferenceEntry | None,
) -> ReferenceEntry | None:
    """The entry a proposed step consumes, or an actionable refusal.

    A selector is resolved against the registry; without one the step inherits
    the session's entry (a manifest session keeps working unchanged). A
    reference-required pipeline is refused HERE, before a plan is saved, with
    the fix the model can perform (name a reference in the step, or pin one),
    instead of failing at Nextflow launch after the plan was announced.
    """
    if proposed.reference is not None and not spec.reference_required:
        raise ValueError(
            f"step {proposed.id!r}: pipeline {proposed.pipeline!r} does not consume a "
            "reference; remove the reference selector"
        )
    entry = (
        _resolve_selector(proposed.reference, references, step_id=proposed.id)
        if proposed.reference is not None
        else session_reference
    )
    if not spec.reference_required:
        return entry
    if entry is None:
        raise ValueError(
            f"step {proposed.id!r}: pipeline {proposed.pipeline!r} requires a reference; "
            "add reference {organism, assembly} to the step, or pin one with pin_reference"
        )
    if entry.sha256 == PLACEHOLDER_SHA256:
        raise ValueError(
            f"step {proposed.id!r}: reference {entry.organism}/{entry.assembly} is not pinned "
            "(sha256 is PLACEHOLDER); pin it with pin_reference or loom references pin"
        )
    return entry


def compile_agent_proposal(
    proposal: PlanProposal,
    registry: RegistryIndex,
    session_id: str,
    workspace: str | Path,
    read_roots: Sequence[str | Path],
    limits: PlanLimits,
    *,
    reference: ReferenceEntry | None = None,
    references: Sequence[ReferenceEntry] = (),
) -> ExecutionPlan:
    """Compile a model proposal; identity, limits and outputs stay server-owned.

    references are the registry entries a step selector may resolve against;
    reference is the session-level entry a step without a selector inherits. A
    text-only session passes no session reference and lets every step name its
    own.
    """
    ws, roots = _roots(workspace, read_roots)
    steps: list[PlanStep] = []
    for proposed in proposal.steps:
        spec = _require_runnable(registry, proposed.pipeline)
        if proposed.kind == "repair" and proposed.parent_run_id is None:
            raise ValueError(f"repair step {proposed.id!r} needs parent_run_id")
        if proposed.kind == "pipeline" and proposed.parent_run_id is not None:
            raise ValueError(f"pipeline step {proposed.id!r} must not set parent_run_id")
        steps.append(
            _build_step(
                step_id=proposed.id,
                kind=proposed.kind,
                spec=spec,
                pipeline_hash=_content_hash(spec, registry),
                needs=proposed.needs,
                optional=proposed.optional,
                inputs=proposed.inputs,
                params=proposed.params,
                parent_run_id=proposed.parent_run_id,
                source=None,
                workspace=ws,
                read_roots=roots,
                reference=_proposal_reference(proposed, spec, references, reference),
            )
        )
    return seal_plan(
        session_id=session_id,
        goal=proposal.goal,
        steps=tuple(steps),
        created_by="proposal",
        limits=limits,
    )


def compile_single_pipeline(
    pipeline: str,
    registry: RegistryIndex,
    session_id: str,
    workspace: str | Path,
    read_roots: Sequence[str | Path],
    limits: PlanLimits,
    *,
    inputs: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    reference: ReferenceEntry | None = None,
) -> ExecutionPlan:
    """Compile one registry pipeline as a one-step plan."""
    ws, roots = _roots(workspace, read_roots)
    spec = _require_runnable(registry, pipeline)
    step = _build_step(
        step_id=spec.name,
        kind="pipeline",
        spec=spec,
        pipeline_hash=_content_hash(spec, registry),
        needs=(),
        optional=False,
        inputs=inputs or {},
        params=params or {},
        parent_run_id=None,
        source=None,
        workspace=ws,
        read_roots=roots,
        reference=reference,
    )
    return seal_plan(
        session_id=session_id,
        goal=f"Run pipeline '{spec.name}'",
        steps=(step,),
        created_by="single",
        limits=limits,
    )


def compile_explicit_pipeline(
    pipeline: PipelineSpec,
    source: str,
    session_id: str,
    workspace: str | Path,
    read_roots: Sequence[str | Path],
    limits: PlanLimits,
    *,
    registry: RegistryIndex,
    inputs: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    reference: ReferenceEntry | None = None,
) -> ExecutionPlan:
    """Compile a reproduce manifest that is not necessarily in the registry.

    ``source`` is recorded as manifest provenance; the content hash pins the
    exact spec, so the plan remains reproducible even outside ``RegistryIndex``.
    """
    if not source or not source.strip():
        raise ValueError("an explicit pipeline needs its manifest provenance source")
    if pipeline.status != "approved":
        raise ValueError(f"pipeline {pipeline.name!r} is a draft and cannot run")
    ws, roots = _roots(workspace, read_roots)
    step = _build_step(
        step_id=pipeline.name,
        kind="pipeline",
        spec=pipeline,
        pipeline_hash=_content_hash(pipeline, registry),
        needs=(),
        optional=False,
        inputs=inputs or {},
        params=params or {},
        parent_run_id=None,
        source=source,
        workspace=ws,
        read_roots=roots,
        reference=reference,
    )
    return seal_plan(
        session_id=session_id,
        goal=f"Run pipeline '{pipeline.name}'",
        steps=(step,),
        created_by="explicit",
        limits=limits,
    )


def validate_plan(
    plan: ExecutionPlan,
    registry: RegistryIndex,
    workspace: str | Path,
    read_roots: Sequence[str | Path],
    *,
    reference: ReferenceEntry | None = None,
) -> None:
    """Re-check a stored plan before execution; any drift fails closed.

    reference is the session's CURRENT resolved entry: a stored step that pinned
    another digest (the registry legitimately changed its reference) must not be
    executed, because its RunRecord idempotency key would silently reuse the old
    verified attempt instead of running against the new reference.
    """
    plan.verify_integrity()
    ws, roots = _roots(workspace, read_roots)
    for step in plan.steps:
        for value in step.inputs.values():
            if step_reference(value) is None:
                resolved = _resolve_path(value, workspace=ws, read_roots=roots)
                if resolved != value:
                    raise ValueError(
                        f"step {step.id!r}: input is not a canonical resolved path: {value!r}"
                    )
        try:
            spec = registry.require_runnable(step.pipeline)
        except KeyError:
            spec = None
        if spec is None:
            if step.source is None:
                raise ValueError(f"pipeline {step.pipeline!r} is not in the registry")
            # A genuine off-registry reproduce manifest is sealed by its content
            # hash inside plan_hash at compile time. A registry pipeline is
            # always re-verified against the current manifest, even when it
            # carries a source, so a fake source cannot bypass verification.
            continue
        if step.pipeline_content_hash != _content_hash(spec, registry):
            raise ValueError(
                f"step {step.id!r}: pipeline content hash does not match the registry manifest"
            )
        if step.outputs != _contracts_for(spec):
            raise ValueError(
                f"step {step.id!r}: output contracts do not match the registry manifest"
            )
        if dict(step.params) != _validated_params(spec, dict(step.params)):
            raise ValueError(f"step {step.id!r}: parameters do not match the registry manifest")
        manifest_resources = _resources_for(spec)
        if step.resources != manifest_resources:
            if not _is_memory_repair(step, manifest_resources):
                raise ValueError(
                    f"step {step.id!r}: resource request does not match the registry manifest"
                )
            # The producer already caps the request, but a plan is re-read from
            # the store and validated again: the budget must be enforced HERE,
            # or a hand-edited revision could activate a step the executor will
            # refuse anyway — after the revision was announced and recorded.
            if step.resources.memory_gb > plan.limits.memory_budget_gb:
                raise ValueError(
                    f"step {step.id!r}: repair memory request "
                    f"({step.resources.memory_gb:g} GB) exceeds the plan budget "
                    f"({plan.limits.memory_budget_gb:g} GB)"
                )
            if step.parent_run_id is None:
                raise ValueError(f"step {step.id!r}: a repair step must name the run it repairs")
        if step.reference_sha256 != _step_reference(spec, reference):
            raise ValueError(
                f"step {step.id!r}: reference digest does not match the resolved reference"
            )
