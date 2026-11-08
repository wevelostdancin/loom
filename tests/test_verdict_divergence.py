"""The deterministic explanation of a divergence (not_reproduced_explained)."""

from __future__ import annotations

from loom.provenance.verdict import explain_divergence


def test_a_sign_flip_is_named() -> None:
    truth = {"log2fc": {"A": 1.5, "B": -2.0, "C": 0.5}}
    produced = {"log2fc": {"A": 1.4, "B": 2.1, "C": 0.4}}

    explained = explain_divergence(truth, produced)

    assert explained is not None
    assert "3/3 keys shared" in explained
    assert "1 sign flip(s)" in explained


def test_missing_and_extra_keys_are_counted() -> None:
    truth = {"log2fc": {"A": 1.0, "B": 2.0, "C": 3.0}}
    produced = {"log2fc": {"A": 1.0, "B": 2.0, "D": 4.0}}

    explained = explain_divergence(truth, produced)

    assert explained is not None
    assert "2/3 keys shared" in explained
    assert "1 missing" in explained
    assert "1 extra" in explained


def test_agreeing_signs_are_reported_as_such() -> None:
    truth = {"log2fc": {"A": 1.0, "B": 2.0}}
    produced = {"log2fc": {"A": 1.1, "B": 2.2}}

    explained = explain_divergence(truth, produced)

    assert explained is not None
    assert "same signs" in explained


def test_nothing_comparable_yields_no_explanation() -> None:
    """An empty sentence would turn an unexplained failure into a fake one."""
    assert explain_divergence({}, {}) is None
    assert explain_divergence({"text": "x"}, {"text": "y"}) is None
    assert explain_divergence({"log2fc": {"A": 1.0}}, {}) is None


def test_non_numeric_cells_are_ignored_not_guessed() -> None:
    truth = {"log2fc": {"A": 1.0, "B": "n/a"}}
    produced = {"log2fc": {"A": 1.0, "B": 2.0}}

    explained = explain_divergence(truth, produced)

    assert explained is not None
    # The unusable truth cell is not counted as a shared key.
    assert "1/1 keys shared" in explained


def test_a_disjoint_table_claims_nothing_about_signs_or_drift() -> None:
    """Nothing was compared, so nothing may be asserted."""
    explained = explain_divergence({"log2fc": {"A": 1.0}}, {"log2fc": {"B": 2.0}})

    assert explained is not None
    assert "no comparable keys" in explained
    assert "same signs" not in explained
    assert "max |Δ|" not in explained


def test_zeros_have_no_sign_to_compare() -> None:
    explained = explain_divergence({"log2fc": {"A": 0.0}}, {"log2fc": {"A": 0.0}})

    assert explained is not None
    assert "sign not comparable" in explained
    assert "same signs" not in explained


def test_divergence_is_evidence_and_never_promotes_the_verdict() -> None:
    """A symptom is not a cause: unexplained must stay reachable."""
    from loom.provenance.verdict import Verdict, compute_verdict

    result = compute_verdict(
        {"log2fc": {"A": 1.0, "B": -2.0}},
        {"log2fc": {"A": 1.0, "B": 2.0}},
        {},
        divergence="log2fc: 2/2 keys shared, 1 sign flip(s), max |Δ| 4",
    )

    assert result.verdict is Verdict.NOT_REPRODUCED_UNEXPLAINED
    assert result.explanation is None
    assert result.divergence is not None


def test_a_causal_explanation_still_wins_over_evidence() -> None:
    from loom.provenance.verdict import Verdict, compute_verdict

    result = compute_verdict(
        {"log2fc": {"A": 1.0}},
        {"log2fc": {"A": 2.0}},
        {},
        explained="the paper used a different reference genome",
        divergence="log2fc: 1/1 keys shared, same signs, max |Δ| 1",
    )

    assert result.verdict is Verdict.NOT_REPRODUCED_EXPLAINED
    assert result.explanation == "the paper used a different reference genome"
    assert result.divergence is not None
