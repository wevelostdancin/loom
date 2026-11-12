"""Pre-flight checks for reproducing a paper (no data is touched).

The answer to "can this platform reproduce this paper?" is a checklist, not a
guess: pipeline resolvable, parameters valid, inputs present, reference pinned
and fetchable, expected results parseable. :func:`build_plan` produces that
checklist; :func:`loom.reproduce.run.reproduce` refuses to spend compute on a
plan that has blocking problems.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from loom.core.config import LoomConfig
from loom.provenance.expected import load_expected_results
from loom.provenance.verdict import metrics_for
from loom.registry.index import RegistryIndex
from loom.registry.loader import PipelineSpec
from loom.registry.paper import PaperSpec, load_paper
from loom.registry.references import (
    PLACEHOLDER_SHA256,
    ReferenceEntry,
    find_reference,
    load_references,
)
from loom.runner.params import validate_inputs, validate_params

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Check:
    """One row of the pre-flight checklist.

    Attributes:
        name: Short identifier (stable, used by tests and the CLI table).
        ok: Whether the check passed. A failed non-blocking check is a
            warning, not a reason to refuse the run.
        detail: Human-readable evidence (what was found, what is missing).
        blocking: When true a failure prevents the run.
    """

    name: str
    ok: bool
    detail: str
    blocking: bool = True


@dataclass
class ReproducePlan:
    """Everything needed to run a paper reproduction, plus the checklist."""

    paper: PaperSpec
    paper_dir: Path
    pipeline: PipelineSpec | None
    reference_entry: ReferenceEntry | None
    checks: list[Check] = field(default_factory=list)

    @property
    def blocking_problems(self) -> list[Check]:
        """Failed checks that must be fixed before a run."""
        return [check for check in self.checks if not check.ok and check.blocking]

    @property
    def warnings(self) -> list[Check]:
        """Failed non-blocking checks (reported, never fatal)."""
        return [check for check in self.checks if not check.ok and not check.blocking]

    @property
    def ready(self) -> bool:
        """True when no blocking check failed."""
        return not self.blocking_problems


#: Session ids become directory names: keep them boring on purpose.
_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

#: Threshold keys a paper may override in ``expected_results.metrics``.
KNOWN_THRESHOLD_KEYS = frozenset(
    {
        "overlap_de_genes",
        "log2fc_correlation",
        "spearman_log2fc",
        "concordant_direction_fraction",
        "overlap_taxa_genus",
        "variant_f1",
        "assembly_n50_ratio",
    }
)


def _check_reference(
    paper: PaperSpec, pipeline: PipelineSpec, entries: Sequence[ReferenceEntry]
) -> tuple[Check, ReferenceEntry | None]:
    if paper.smoke:
        return (
            Check(
                "reference",
                True,
                "smoke run: reference policy skipped (no verdict expected)",
                blocking=False,
            ),
            None,
        )
    wanted = paper.analysis.reference
    if wanted is None:
        if pipeline.reference_required:
            return (
                Check("reference", False, f"pipeline '{pipeline.name}' requires a reference"),
                None,
            )
        return Check("reference", True, "pipeline does not require a reference"), None

    entry = find_reference(entries, wanted)
    if entry is None:
        return (
            Check(
                "reference",
                False,
                f"reference {wanted.organism}/{wanted.assembly} is not in references/registry.yaml",
            ),
            None,
        )
    if entry.sha256 == PLACEHOLDER_SHA256:
        return (
            Check(
                "reference",
                False,
                f"{wanted.organism}/{wanted.assembly}: sha256 is PLACEHOLDER — "
                "pin it with `loom references hash <dir>`",
            ),
            entry,
        )
    if not entry.locator:
        return (
            Check(
                "reference",
                False,
                f"{wanted.organism}/{wanted.assembly}: no locator in the registry "
                "(local path or http(s) URL)",
            ),
            entry,
        )
    return (
        Check(
            "reference",
            True,
            f"{wanted.organism}/{wanted.assembly} pinned (sha256 {entry.sha256[:12]}…, "
            f"locator {entry.locator})",
        ),
        entry,
    )


def _check_nextflow_pin(pipeline: PipelineSpec) -> Check:
    """A scaffolded manifest carries TODO pins; they must not reach a launch."""
    source = pipeline.nextflow.pipeline.strip()
    revision = pipeline.nextflow.revision.strip()
    todo = [value for value in (source, revision) if value.upper().startswith("TODO")]
    if todo:
        return Check(
            "nextflow_pin",
            False,
            f"pipeline '{pipeline.name}' still has placeholder pin(s): {', '.join(todo)}",
        )
    return Check("nextflow_pin", True, f"{source} @ {revision}")


def _check_expected_results(paper: PaperSpec, paper_dir: Path, pipeline: PipelineSpec) -> Check:
    spec = paper.analysis.expected_results
    if paper.smoke:
        return Check(
            "expected_results",
            True,
            "smoke run: expected results are not evaluated",
            blocking=False,
        )
    if spec is None:
        if paper.smoke:
            return Check(
                "expected_results",
                True,
                "smoke run: no verdict expected",
                blocking=False,
            )
        return Check(
            "expected_results",
            False,
            "no expected_results: a reproduction must compare against the article's "
            "own numbers — add expected_results, or use smoke: true to test the "
            "execution path only",
        )
    missing: list[str] = []
    for attribute in ("de_genes", "log2fc", "taxa_genus"):
        value = getattr(spec, attribute)
        if value is None:
            continue
        path = Path(value)
        if not path.is_absolute():
            path = paper_dir / path
        if not path.is_file():
            missing.append(f"{attribute}={value}")
    if missing:
        return Check(
            "expected_results",
            False,
            "expected result file(s) not found: " + ", ".join(missing),
        )
    declared = [name for name in ("de_genes", "log2fc", "taxa_genus") if getattr(spec, name)]
    # Parse now, not after a multi-hour run: a malformed table must be a
    # pre-flight FAIL, not a surprise at verdict time.
    try:
        loaded = load_expected_results(spec, paper_dir)
    except ValueError as exc:
        return Check("expected_results", False, f"cannot parse: {exc}")
    if not loaded:
        return Check("expected_results", False, "expected-result files are empty")
    if not any(loaded.get(name) for name in ("de_genes", "taxa_genus", "log2fc")):
        return Check("expected_results", False, "expected-result files contain no values")
    allowed = {metric.threshold_key for metric in metrics_for(pipeline.analysis_type)}
    unknown = sorted(set(spec.metrics) - allowed)
    if unknown:
        return Check(
            "expected_results",
            False,
            "unknown threshold override(s): "
            + ", ".join(unknown)
            + f" (known for this analysis type: {', '.join(sorted(allowed))})",
        )
    if spec.metrics:
        effective = ", ".join(f"{name}={value:g}" for name, value in sorted(spec.metrics.items()))
        detail = "files present: " + ", ".join(declared) + f"; paper thresholds: {effective}"
    else:
        detail = "files present: " + ", ".join(declared)
    if "log2fc" in loaded:
        detail += f" ({len(loaded['log2fc'])} log2FC values)"
    return Check("expected_results", True, detail)


def _check_nfcore_inputs(paper: PaperSpec, pipeline: PipelineSpec) -> Check:
    """Warn when an nf-core pipeline is not given its two required params."""
    if not pipeline.nextflow.pipeline.startswith("nf-core/"):
        return Check("nfcore_params", True, "not an nf-core pipeline", blocking=False)
    provided = set(paper.analysis.inputs) | set(paper.analysis.parameters)
    if "input" not in provided:
        return Check(
            "nfcore_params",
            False,
            "nf-core expects params.input (samplesheet path); outdir is filled automatically",
            blocking=False,
        )
    return Check("nfcore_params", True, "input parameter provided", blocking=False)


def build_plan(
    paper_path: str | Path,
    *,
    config: LoomConfig | None = None,
    registry: RegistryIndex | None = None,
    references: Sequence[ReferenceEntry] | None = None,
) -> ReproducePlan:
    """Validate a paper manifest against the local registry and reference store.

    Args:
        paper_path: Path to ``paper.yaml``.
        config: Configuration (paths to registry and reference registry).
        registry: Pre-built pipeline index (tests); default: from ``config``.
        references: Pre-loaded reference entries (tests); default: from
            ``config.references_path``.

    Returns:
        A plan with a full checklist. Never raises for content problems —
        they are reported as failed checks.

    Raises:
        FileNotFoundError: The manifest does not exist.
        ValueError: The manifest is invalid (schema, YAML).
    """
    config = config or LoomConfig()
    path = Path(paper_path)
    paper = load_paper(path)
    paper_dir = path.parent.resolve()
    checks: list[Check] = []

    registry = registry or RegistryIndex(config.registry_path)
    if references is None:
        references_path = Path(config.references_path)
        if references_path.is_dir():
            references_path = references_path / "registry.yaml"
        references = load_references(references_path)

    name = paper.analysis.pipeline
    pipeline: PipelineSpec | None = None
    if name is None:
        checks.append(
            Check(
                "pipeline",
                False,
                "analysis.pipeline is null: a paper reproduction must name its pipeline "
                "(pipeline auto-choice is for exploration, not for reproducing a specific article)",
            )
        )
    else:
        try:
            pipeline = registry.require_runnable(name)
            checks.append(Check("pipeline", True, f"'{name}' found in {registry.path}"))
            checks.append(_check_nextflow_pin(pipeline))
        except KeyError as exc:
            checks.append(
                Check(
                    "pipeline",
                    False,
                    f"'{name}' is not in the registry ({registry.path}): {exc}",
                )
            )
        except ValueError as exc:
            checks.append(Check("pipeline", False, str(exc)))

    if pipeline is None:
        # Everything below needs a pipeline; report the rest as not checked.
        for label in ("parameters", "inputs", "reference", "expected_results", "session"):
            checks.append(Check(label, False, "not checked: no pipeline resolved", blocking=False))
        return ReproducePlan(
            paper=paper,
            paper_dir=paper_dir,
            pipeline=None,
            reference_entry=None,
            checks=checks,
        )

    try:
        validate_params(pipeline, paper.analysis.parameters)
        checks.append(
            Check(
                "parameters",
                True,
                f"{len(paper.analysis.parameters)} parameter(s) accepted"
                + (" (passthrough)" if pipeline.passthrough_params else ""),
            )
        )
    except ValueError as exc:
        checks.append(Check("parameters", False, str(exc)))

    input_problems = validate_inputs(paper.analysis.inputs, base_dir=paper_dir)
    if input_problems:
        checks.append(Check("inputs", False, "; ".join(input_problems)))
    else:
        checks.append(
            Check(
                "inputs",
                True,
                f"{len(paper.analysis.inputs)} input(s) exist"
                if paper.analysis.inputs
                else "no inputs declared",
            )
        )

    session = paper.analysis.session
    if not _SESSION_RE.fullmatch(session):
        checks.append(
            Check(
                "session",
                False,
                f"session {session!r} must match {_SESSION_RE.pattern}: it names the "
                "run directory under papers/<slug>/runs/",
            )
        )
    else:
        checks.append(Check("session", True, session))

    reference_check, entry = _check_reference(paper, pipeline, references)
    checks.append(reference_check)
    checks.append(_check_expected_results(paper, paper_dir, pipeline))
    checks.append(_check_nfcore_inputs(paper, pipeline))

    return ReproducePlan(
        paper=paper,
        paper_dir=paper_dir,
        pipeline=pipeline,
        reference_entry=entry,
        checks=checks,
    )


def render_checklist(plan: ReproducePlan) -> str:
    """Render the checklist as a human-readable block (CLI/pre-flight logs)."""
    lines: list[str] = []
    for check in plan.checks:
        if check.ok:
            mark = "OK  "
        elif check.blocking:
            mark = "FAIL"
        else:
            mark = "WARN"
        lines.append(f"  {mark} {check.name}: {check.detail}")
    return "\n".join(lines)
