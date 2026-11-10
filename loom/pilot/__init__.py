"""Pilot-mode building blocks (single-user, explicit trust modes).

This package is deliberately free of FastAPI imports: path containment,
retention policy, export packaging, share rendering, HITL escalation and
runtime estimates are testable without an app instance.
"""

from loom.pilot.data import (
    DataRoot,
    browse,
    configured_roots,
    validate_analysis_inputs,
    validate_data_dir,
)
from loom.pilot.estimates import estimate_pipeline
from loom.pilot.export import build_export
from loom.pilot.hitl import inbox_items
from loom.pilot.retention import build_manifest, sweep

__all__ = [
    "DataRoot",
    "browse",
    "build_export",
    "build_manifest",
    "configured_roots",
    "estimate_pipeline",
    "inbox_items",
    "sweep",
    "validate_analysis_inputs",
    "validate_data_dir",
]
