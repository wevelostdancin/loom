"""Range rules and the verification bundle (docs/pilot.md, D7).

A rule is a metric plus optional warn/fail bands. "Worst band wins": a value
below `fail_below` is a failure even though it is also below `warn_below`.

A rule with no bounds records a number for the report without asserting
anything (`informational=True`), so it cannot turn a run into a pass — only
asserting checks can, exactly like `derive_verification_status`.

```python
checks = evaluate_rules(load_multiqc(multiqc_json), ECOLI_WGS_RULES)
verification = build_verification(checks, expected_checks=["genome_size", "n50"])
```
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import cast

from loom.explore.models import (
    CheckStatus,
    Verification,
    VerificationCheck,
    derive_verification_status,
)

__all__ = [
    "ECOLI_WGS_RULES",
    "RuleSpec",
    "build_verification",
    "evaluate_rules",
]


@dataclass(frozen=True)
class RuleSpec:
    """One metric range rule: warn/fail bands and an optional explanation."""

    check: str
    metric: str
    warn_below: float | None = None
    fail_below: float | None = None
    warn_above: float | None = None
    fail_above: float | None = None
    message: str = ""

    def has_bounds(self) -> bool:
        return any(
            bound is not None
            for bound in (self.warn_below, self.fail_below, self.warn_above, self.fail_above)
        )


#: Routine checks for an E. coli WGS assembly (docs/pilot.md §5 example).
ECOLI_WGS_RULES: tuple[RuleSpec, ...] = (
    RuleSpec(
        check="genome_size",
        metric="genome_size",
        warn_below=4_000_000,
        fail_below=3_000_000,
        warn_above=6_000_000,
        fail_above=7_000_000,
        message="genome size outside the E. coli K-12 range",
    ),
    RuleSpec(
        check="n50",
        metric="n50",
        warn_below=20_000,
        fail_below=10_000,
        warn_above=5_000_000,
        fail_above=8_000_000,
        message="N50 outside the expected assembly range",
    ),
    RuleSpec(
        check="annotation_genes",
        metric="annotation_genes",
        warn_below=3_000,
        fail_below=2_000,
        warn_above=6_000,
        fail_above=7_000,
        message="annotation gene count outside the E. coli K-12 range",
    ),
)


def evaluate_rules(
    metrics: dict[str, dict[str, float]] | dict[str, float],
    rules: Iterable[RuleSpec],
) -> list[VerificationCheck]:
    """Evaluate every rule for every sample.

    `metrics` is either `{sample: {metric: value}}` or a flat
    `{metric: value}` mapping for a single unnamed sample. Structured metrics
    put the sample into the check name (`genome_size:S1`) so checks stay
    unique across samples.
    """
    rule_list = list(rules)
    results: list[VerificationCheck] = []
    for sample, values in _per_sample(metrics).items():
        for rule in rule_list:
            results.append(_evaluate_one(rule, sample, values))
    return results


#: Structural marker for mandatory checks that produced no result.
_REQUIRED_CHECKS = "required_checks"


def build_verification(
    checks: Iterable[VerificationCheck],
    *,
    expected_checks: Iterable[str] = (),
) -> Verification:
    """Bundle checks into a routine verification with the derived status.

    `expected_checks` is the complete list of checks the routine must run,
    in profile order. A name with no check, or with a `NOT_RUN` one, was
    not measured: it lands in `not_checked` and the routine cannot pass
    (docs/pilot.md B5, D8, adversarial test 12).

    `Verification` re-derives its status from `checks` and rejects a
    contradiction, so a mandatory gap is recorded as a failing structural
    check instead of forcing the status. The caller's checks are never
    rewritten; the marker disappears once every expected check has run.
    """
    result = list(checks)
    ran = {check.check for check in result if check.status is not CheckStatus.NOT_RUN}
    not_checked = [name for name in expected_checks if name not in ran]
    if not_checked:
        result.append(
            VerificationCheck(
                check=_REQUIRED_CHECKS,
                status=CheckStatus.FAIL,
                kind="structural",
                message="required checks not run: " + ", ".join(not_checked),
            )
        )
    return Verification(
        status=derive_verification_status(result),
        checks=result,
        not_checked=not_checked,
    )


def _per_sample(
    metrics: Mapping[str, object],
) -> dict[str | None, Mapping[str, float]]:
    if all(not isinstance(value, Mapping) for value in metrics.values()):
        return {None: cast(Mapping[str, float], metrics)}
    return {
        str(sample): values for sample, values in metrics.items() if isinstance(values, Mapping)
    }


def _evaluate_one(
    rule: RuleSpec, sample: str | None, values: Mapping[str, float]
) -> VerificationCheck:
    name = rule.check if sample is None else f"{rule.check}:{sample}"
    raw = values.get(rule.metric)
    if raw is None or not math.isfinite(raw):
        return VerificationCheck(
            check=name,
            status=CheckStatus.NOT_RUN,
            message=f"{rule.metric} was not reported",
            informational=not rule.has_bounds(),
        )

    value = float(raw)
    status = _band(rule, value)
    return VerificationCheck(
        check=name,
        status=status,
        message=rule.message or _default_message(rule.metric, value, status),
        value=value,
        range=_pass_range(rule),
        informational=not rule.has_bounds(),
    )


def _band(rule: RuleSpec, value: float) -> CheckStatus:
    if (rule.fail_below is not None and value < rule.fail_below) or (
        rule.fail_above is not None and value > rule.fail_above
    ):
        return CheckStatus.FAIL
    if (rule.warn_below is not None and value < rule.warn_below) or (
        rule.warn_above is not None and value > rule.warn_above
    ):
        return CheckStatus.WARN
    return CheckStatus.PASS


def _pass_range(rule: RuleSpec) -> tuple[float, float] | None:
    """The band where the rule passes, when it is two-sided.

    Warn bounds win over fail bounds because they are the narrower, honest
    statement of "expected"; a one-sided rule has no expressible pass range.
    """
    low = rule.warn_below if rule.warn_below is not None else rule.fail_below
    high = rule.warn_above if rule.warn_above is not None else rule.fail_above
    if low is None or high is None or low > high:
        return None
    return (low, high)


def _default_message(metric: str, value: float, status: CheckStatus) -> str:
    if status is CheckStatus.PASS:
        return f"{metric}={value:g}"
    return f"{metric}={value:g} outside the expected range"
