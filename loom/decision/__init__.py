"""Admission/release decisions for the pilot (docs/pilot.md D6).

The gate takes one ExecutionPlan, an immutable attestation and the snapshot
re-check; it no longer takes independent loose objects (B1).
"""

from loom.decision.gate import POLICY_NAME, GatePolicy, SnapshotCheck, decide_plan

__all__ = ["POLICY_NAME", "GatePolicy", "SnapshotCheck", "decide_plan"]
