"""Routine self-checks for explore runs (docs/pilot.md, D7).

Structural checks, MultiQC metric extraction and range rules. The bundle is
`pass|warn|review`; it is never a reproducibility verdict (that belongs to
`loom.provenance.verdict`).
"""

from loom.provenance.verify.multiqc import load_multiqc, parse_multiqc
from loom.provenance.verify.rules import (
    ECOLI_WGS_RULES,
    RuleSpec,
    build_verification,
    evaluate_rules,
)
from loom.provenance.verify.structural import check_gzip, check_non_empty, check_output

__all__ = [
    "ECOLI_WGS_RULES",
    "RuleSpec",
    "build_verification",
    "check_gzip",
    "check_non_empty",
    "check_output",
    "evaluate_rules",
    "load_multiqc",
    "parse_multiqc",
]
