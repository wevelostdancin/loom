"""A run that exited 0 explains nothing about a metric that missed its bar."""

from __future__ import annotations

from loom.provenance.finalize import _explained


def test_a_successful_run_hint_is_not_an_explanation() -> None:
    assert _explained({"verdict_hint": "run completed (exit 0)"}) is None
    assert _explained({"verdict_hint": "no pipeline run"}) is None


def test_deterministic_hint_does_not_fall_back_to_the_output_listing() -> None:
    """key_findings of a successful run list outputs, not a cause."""
    assert (
        _explained(
            {
                "verdict_hint": "run completed (exit 0)",
                "key_findings": ["de_genes_table = results/de.tsv"],
            }
        )
        is None
    )


def test_a_real_hint_still_explains_a_divergence() -> None:
    hint = "a batch effect shifted the DE list between the two runs"

    assert _explained({"verdict_hint": hint}) == hint


def test_key_findings_explain_when_no_hint_was_recorded() -> None:
    assert (
        _explained({"key_findings": ["reference assembly differs"]}) == "reference assembly differs"
    )
