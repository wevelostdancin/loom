"""Paper reproduction: validate a manifest, run it, judge it, keep evidence."""

from loom.provenance.outputs import extract_metric_outputs
from loom.reproduce.plan import Check, ReproducePlan, build_plan, render_checklist
from loom.reproduce.run import ReproductionResult, reproduce

__all__ = [
    "Check",
    "ReproducePlan",
    "ReproductionResult",
    "build_plan",
    "extract_metric_outputs",
    "render_checklist",
    "reproduce",
]
