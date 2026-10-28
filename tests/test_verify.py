"""Tests for the routine verification engine (docs/pilot.md, D7)."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from loom.explore.models import CheckStatus, Verification, VerificationCheck, VerificationStatus
from loom.provenance.verify import (
    ECOLI_WGS_RULES,
    RuleSpec,
    build_verification,
    check_gzip,
    check_non_empty,
    check_output,
    evaluate_rules,
    load_multiqc,
    parse_multiqc,
)

# --- structural checks ----------------------------------------------------


def test_check_output_passes_for_an_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "multiqc.html"
    path.write_text("<html></html>", encoding="utf-8")

    check = check_output(path)

    assert check.kind == "structural"
    assert check.status is CheckStatus.PASS
    assert "multiqc.html" in check.check


def test_check_output_fails_when_the_file_is_missing(tmp_path: Path) -> None:
    check = check_output(tmp_path / "missing.bam")

    assert check.kind == "structural"
    assert check.status is CheckStatus.FAIL
    assert "missing" in check.message.lower()


def test_check_non_empty_passes_for_a_non_empty_file(tmp_path: Path) -> None:
    path = tmp_path / "assembly.fasta"
    path.write_text(">contig1\nACGT\n", encoding="utf-8")

    check = check_non_empty(path)

    assert check.kind == "structural"
    assert check.status is CheckStatus.PASS


def test_check_non_empty_fails_for_an_empty_file(tmp_path: Path) -> None:
    path = tmp_path / "empty.txt"
    path.touch()

    check = check_non_empty(path)

    assert check.status is CheckStatus.FAIL
    assert "empty" in check.message.lower()


def test_check_non_empty_fails_when_missing(tmp_path: Path) -> None:
    check = check_non_empty(tmp_path / "nope.txt")
    assert check.status is CheckStatus.FAIL


def test_check_gzip_passes_for_a_valid_stream(tmp_path: Path) -> None:
    path = tmp_path / "reads.fastq.gz"
    path.write_bytes(gzip.compress(b"@r1\nACGT\n+\nIIII\n"))

    check = check_gzip(path)

    assert check.kind == "structural"
    assert check.status is CheckStatus.PASS


def test_check_gzip_fails_for_a_truncated_stream(tmp_path: Path) -> None:
    path = tmp_path / "truncated.fastq.gz"
    payload = gzip.compress(b"@r1\nACGT\n+\nIIII\n" * 100)
    path.write_bytes(payload[: len(payload) // 2])

    check = check_gzip(path)

    assert check.status is CheckStatus.FAIL
    assert check.message


def test_check_gzip_fails_for_a_plain_text_file(tmp_path: Path) -> None:
    path = tmp_path / "not-really.fastq.gz"
    path.write_text("ACGT", encoding="utf-8")

    check = check_gzip(path)

    assert check.status is CheckStatus.FAIL


def test_check_gzip_fails_for_an_empty_file(tmp_path: Path) -> None:
    path = tmp_path / "empty.fastq.gz"
    path.touch()

    check = check_gzip(path)

    assert check.status is CheckStatus.FAIL


def test_check_gzip_fails_when_missing(tmp_path: Path) -> None:
    check = check_gzip(tmp_path / "absent.fastq.gz")
    assert check.status is CheckStatus.FAIL


# --- MultiQC parsing ------------------------------------------------------

LEGACY_PAYLOAD = [
    {"S1": {"genome_size": 4_620_000, "n50": 120_000.5}},
    {"S2": {"genome_size": 4_700_000}},
]

MODERN_PAYLOAD = {
    "assembly": {
        "S1": {"genome_size": 4_620_000, "n50": 120_000.5},
    },
    "busco": {
        "S2": {"genome_size": 4_700_000},
    },
}


def test_parse_multiqc_reads_the_legacy_list_schema() -> None:
    assert parse_multiqc(LEGACY_PAYLOAD) == {
        "S1": {"genome_size": 4_620_000.0, "n50": 120_000.5},
        "S2": {"genome_size": 4_700_000.0},
    }


def test_parse_multiqc_reads_the_modern_module_schema() -> None:
    assert parse_multiqc(MODERN_PAYLOAD) == {
        "S1": {"genome_size": 4_620_000.0, "n50": 120_000.5},
        "S2": {"genome_size": 4_700_000.0},
    }


@pytest.mark.parametrize("payload", [LEGACY_PAYLOAD, MODERN_PAYLOAD])
def test_load_multiqc_reads_both_schemas_from_disk(tmp_path: Path, payload: object) -> None:
    path = tmp_path / "multiqc_data.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert load_multiqc(path)["S1"]["genome_size"] == pytest.approx(4_620_000.0)


def test_parse_multiqc_handles_a_full_multiqc_document() -> None:
    document = {
        "multiqc_version": "1.21",
        "report_general_stats_data": [{"S1": {"percent_duplicates": 1.5}}],
        "report_saved_raw_data": {"assembly": {"S1": {"genome_size": 4_620_000}}},
    }

    assert parse_multiqc(document) == {
        "S1": {"percent_duplicates": 1.5, "genome_size": 4_620_000.0}
    }


def test_parse_multiqc_handles_a_bare_sample_block() -> None:
    assert parse_multiqc({"S1": {"genome_size": 4_620_000}}) == {"S1": {"genome_size": 4_620_000.0}}


def test_parse_multiqc_keeps_floats_only() -> None:
    payload = {
        "module": {
            "S1": {
                "reads": 1000,
                "ratio": 0.5,
                "status": "pass",
                "flag": True,
                "nothing": None,
                "nested": {"x": 1},
                "missing": float("nan"),
            }
        }
    }

    assert parse_multiqc(payload) == {"S1": {"reads": 1000.0, "ratio": 0.5}}


@pytest.mark.parametrize("payload", ["nope", 42, [42]])
def test_parse_multiqc_rejects_unsupported_payloads(payload: object) -> None:
    with pytest.raises(ValueError):
        parse_multiqc(payload)


def test_load_multiqc_raises_for_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_multiqc(tmp_path / "absent.json")


# --- range rules ----------------------------------------------------------

SIZE_RULE = RuleSpec(
    check="genome_size",
    metric="genome_size",
    warn_below=4_000_000,
    fail_below=3_000_000,
    warn_above=6_000_000,
    fail_above=7_000_000,
    message="genome size outside the E. coli K-12 range",
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (4_620_000.0, CheckStatus.PASS),
        (3_500_000.0, CheckStatus.WARN),
        (2_500_000.0, CheckStatus.FAIL),
        (6_500_000.0, CheckStatus.WARN),
        (7_500_000.0, CheckStatus.FAIL),
    ],
)
def test_band_precedence_follows_the_worst_band(value: float, expected: CheckStatus) -> None:
    checks = evaluate_rules({"S1": {"genome_size": value}}, [SIZE_RULE])

    assert [check.status for check in checks] == [expected]


def test_sample_key_is_part_of_the_check_name() -> None:
    checks = evaluate_rules({"S1": {"genome_size": 4_620_000}}, [SIZE_RULE])

    assert [check.check for check in checks] == ["genome_size:S1"]


def test_flat_metrics_have_no_sample_suffix() -> None:
    checks = evaluate_rules({"genome_size": 4_620_000}, [SIZE_RULE])

    assert [check.check for check in checks] == ["genome_size"]
    assert checks[0].value == pytest.approx(4_620_000.0)


def test_rule_without_bounds_is_informational_and_neutral() -> None:
    rule = RuleSpec(check="reads", metric="reads")
    checks = evaluate_rules({"S1": {"reads": 1000}}, [rule])

    assert checks[0].informational is True
    assert checks[0].status is CheckStatus.PASS
    assert checks[0].range is None


def test_informational_rule_does_not_change_the_verification_status() -> None:
    warn = RuleSpec(check="n50", metric="n50", warn_below=20_000)
    informational = RuleSpec(check="reads", metric="reads")
    checks = evaluate_rules({"S1": {"n50": 15_000, "reads": 1_000_000}}, [warn, informational])

    verification = build_verification(checks)

    assert verification.status is VerificationStatus.WARN


def test_missing_metric_is_not_run_and_neutral() -> None:
    checks = evaluate_rules({"S1": {"other": 1.0}}, [SIZE_RULE])

    assert checks[0].status is CheckStatus.NOT_RUN
    assert checks[0].value is None
    assert "genome_size" in checks[0].message
    assert build_verification(checks).status is VerificationStatus.REVIEW


def test_check_carries_the_value_the_range_and_the_rule_message() -> None:
    check = evaluate_rules({"S1": {"genome_size": 2_500_000}}, [SIZE_RULE])[0]

    assert check.value == pytest.approx(2_500_000.0)
    assert check.range == (4_000_000.0, 6_000_000.0)
    assert check.message == SIZE_RULE.message
    assert check.kind == "metric"


def test_one_sided_rule_has_no_range() -> None:
    rule = RuleSpec(check="n50", metric="n50", warn_below=20_000)
    check = evaluate_rules({"S1": {"n50": 120_000}}, [rule])[0]

    assert check.range is None


def test_default_message_names_the_metric_and_value() -> None:
    rule = RuleSpec(check="n50", metric="n50", warn_below=20_000)
    check = evaluate_rules({"S1": {"n50": 15_000}}, [rule])[0]

    assert "n50" in check.message
    assert check.status is CheckStatus.WARN


# --- verification bundle --------------------------------------------------


def test_build_verification_derives_pass_warn_and_review() -> None:
    passing = evaluate_rules({"S1": {"genome_size": 4_620_000}}, [SIZE_RULE])
    warning = evaluate_rules({"S1": {"genome_size": 3_500_000}}, [SIZE_RULE])
    failing = evaluate_rules({"S1": {"genome_size": 2_500_000}}, [SIZE_RULE])

    assert build_verification(passing).status is VerificationStatus.PASS
    assert build_verification(warning).status is VerificationStatus.WARN
    assert build_verification(failing).status is VerificationStatus.REVIEW


def test_build_verification_with_no_asserting_checks_is_review() -> None:
    assert build_verification([]).status is VerificationStatus.REVIEW


def test_build_verification_derives_not_checked_and_keeps_scope() -> None:
    passive = RuleSpec(check="reads", metric="reads")
    checks = evaluate_rules({"S1": {"reads": 10}}, [passive])

    verification = build_verification(checks, expected_checks=["reads:S1"])

    assert verification.not_checked == []
    assert verification.scope == "routine"
    assert verification.status is VerificationStatus.REVIEW


def test_a_missing_expected_check_makes_the_routine_review() -> None:
    checks = evaluate_rules({"S1": {"genome_size": 4_620_000}}, [SIZE_RULE])

    verification = build_verification(checks, expected_checks=["genome_size:S1", "busco"])

    assert verification.status is VerificationStatus.REVIEW
    assert verification.not_checked == ["busco"]
    assert any(
        check.check == "genome_size:S1" and check.status is CheckStatus.PASS
        for check in verification.checks
    )


def test_a_not_run_expected_check_is_review_and_not_checked() -> None:
    checks = [
        *evaluate_rules({"S1": {"genome_size": 4_620_000}}, [SIZE_RULE]),
        VerificationCheck(check="busco", status=CheckStatus.NOT_RUN),
    ]

    verification = build_verification(checks, expected_checks=["genome_size:S1", "busco"])

    assert verification.status is VerificationStatus.REVIEW
    assert verification.not_checked == ["busco"]


def test_all_expected_checks_passing_is_pass() -> None:
    n50 = RuleSpec(check="n50", metric="n50", warn_below=20_000)
    checks = evaluate_rules({"S1": {"genome_size": 4_620_000, "n50": 120_000}}, [SIZE_RULE, n50])

    verification = build_verification(checks, expected_checks=["genome_size:S1", "n50:S1"])

    assert verification.status is VerificationStatus.PASS
    assert verification.not_checked == []
    assert len(verification.checks) == 2


def test_warn_survives_a_complete_expected_list() -> None:
    checks = evaluate_rules({"S1": {"genome_size": 3_500_000}}, [SIZE_RULE])

    verification = build_verification(checks, expected_checks=["genome_size:S1"])

    assert verification.status is VerificationStatus.WARN
    assert verification.not_checked == []


def test_a_failure_is_review_even_when_every_expected_check_ran() -> None:
    checks = evaluate_rules({"S1": {"genome_size": 2_500_000}}, [SIZE_RULE])

    verification = build_verification(checks, expected_checks=["genome_size:S1"])

    assert verification.status is VerificationStatus.REVIEW
    assert verification.not_checked == []


def test_not_checked_follows_the_expected_order() -> None:
    checks = [
        *evaluate_rules({"S1": {"genome_size": 4_620_000}}, [SIZE_RULE]),
        VerificationCheck(check="mlst", status=CheckStatus.NOT_RUN),
    ]

    verification = build_verification(
        checks, expected_checks=["busco", "mlst", "genome_size:S1", "assembly"]
    )

    assert verification.not_checked == ["busco", "mlst", "assembly"]


def test_a_review_bundle_survives_a_round_trip_through_storage() -> None:
    checks = evaluate_rules({"S1": {"genome_size": 4_620_000}}, [SIZE_RULE])

    verification = build_verification(checks, expected_checks=["genome_size:S1", "busco"])

    assert Verification.model_validate(verification.model_dump()) == verification


def test_a_status_that_contradicts_the_checks_is_rejected() -> None:
    failing = evaluate_rules({"S1": {"genome_size": 2_500_000}}, [SIZE_RULE])

    with pytest.raises(ValidationError):
        Verification(status=VerificationStatus.PASS, checks=failing)


# --- the E. coli example rule set ----------------------------------------


def test_ecoli_rules_cover_the_documented_metrics() -> None:
    assert {rule.check for rule in ECOLI_WGS_RULES} == {
        "genome_size",
        "n50",
        "annotation_genes",
    }


def test_ecoli_rules_pass_on_the_documented_values() -> None:
    metrics = {
        "E. coli K-12": {"genome_size": 4_620_000, "n50": 120_000, "annotation_genes": 4_300}
    }

    verification = build_verification(evaluate_rules(metrics, ECOLI_WGS_RULES))

    assert verification.status is VerificationStatus.PASS
    assert all(check.status is CheckStatus.PASS for check in verification.checks)
    assert {check.check for check in verification.checks} == {
        "genome_size:E. coli K-12",
        "n50:E. coli K-12",
        "annotation_genes:E. coli K-12",
    }


def test_ecoli_rules_flag_a_fragment_assembly_for_review() -> None:
    metrics = {
        "E. coli K-12": {"genome_size": 1_000_000, "n50": 120_000, "annotation_genes": 4_300}
    }

    verification = build_verification(evaluate_rules(metrics, ECOLI_WGS_RULES))

    assert verification.status is VerificationStatus.REVIEW
    genome_size = next(
        check for check in verification.checks if check.check.startswith("genome_size")
    )
    assert genome_size.status is CheckStatus.FAIL
