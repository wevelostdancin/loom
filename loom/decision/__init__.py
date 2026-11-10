"""Admission decisions before any compute (docs/pilot.md D6).

The pilot's E. coli envelope gate (a full ExecutionPlan cross-checked against
an immutable attestation) was removed: it decided a single isolate of a single
organism, and every other analysis bypassed it. What survives is the part that
earns its keep — loom.decision.preflight.admission_decision, which refuses data
that cannot be analysed at all and asks a human about ambiguity that a human
can fix.
"""

from loom.decision.preflight import admission_decision

__all__ = ["admission_decision"]
