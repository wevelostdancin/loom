"""Output contracts: what counts as a produced output after a runner exits.

The verifier is pure: it reads the attempt work dir and returns a verdict, it
never writes, never touches the ledger and never decides a plan state.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from loom.execution.models import OutputContract, PlanStep
from loom.execution.outputs import (
    EMPTY_OUTPUT,
    MISSING_REQUIRED_OUTPUT,
    OUTPUT_CHANGED,
    OUTPUT_ESCAPED,
    UNREADABLE_OUTPUT,
    verify_frozen,
    verify_outputs,
)

#: Any well-formed sha256 for the step's pipeline content hash.
CONTENT_HASH = "a" * 64


def contract(
    glob: str = "results/out.txt",
    *,
    name: str = "out",
    kind: str = "file",
    min_bytes: int | None = None,
) -> OutputContract:
    if kind == "dir":
        return OutputContract(name=name, glob=glob, kind="dir")
    if min_bytes is None:
        return OutputContract(name=name, glob=glob)
    return OutputContract(name=name, glob=glob, min_bytes=min_bytes)


def step(*outputs: OutputContract) -> PlanStep:
    return PlanStep(
        id="trim", pipeline="fastq-trim", pipeline_content_hash=CONTENT_HASH, outputs=outputs
    )


def write(path: Path, text: str = "output\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_a_declared_file_is_verified_with_its_hash(tmp_path: Path) -> None:
    target = write(tmp_path / "results" / "out.txt")

    result = verify_outputs(step(contract()), tmp_path)

    assert result.ok is True
    assert result.artifacts == ("results/out.txt",)
    assert result.matches == {"out": ("results/out.txt",)}
    assert result.hashes["results/out.txt"] == hashlib.sha256(target.read_bytes()).hexdigest()
    assert result.error_code is None


def test_a_missing_output_fails_the_step(tmp_path: Path) -> None:
    result = verify_outputs(step(contract()), tmp_path)

    assert result.ok is False
    assert result.error_code == MISSING_REQUIRED_OUTPUT
    assert result.artifacts == ()


def test_an_empty_output_fails_the_step(tmp_path: Path) -> None:
    write(tmp_path / "results" / "out.txt", "")

    result = verify_outputs(step(contract()), tmp_path)

    assert result.ok is False
    assert result.error_code == EMPTY_OUTPUT


def test_min_bytes_is_enforced(tmp_path: Path) -> None:
    write(tmp_path / "results" / "out.txt", "abc")

    assert verify_outputs(step(contract(min_bytes=4)), tmp_path).error_code == EMPTY_OUTPUT
    assert verify_outputs(step(contract(min_bytes=3)), tmp_path).ok is True


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read anything")
def test_an_unreadable_output_fails_instead_of_raising(tmp_path: Path) -> None:
    target = write(tmp_path / "results" / "out.txt")
    target.chmod(0o000)
    try:
        result = verify_outputs(step(contract()), tmp_path)
    finally:
        target.chmod(0o644)

    assert result.ok is False
    assert result.error_code == UNREADABLE_OUTPUT


def test_a_directory_where_a_file_is_declared_fails(tmp_path: Path) -> None:
    (tmp_path / "results" / "out.txt").mkdir(parents=True)

    result = verify_outputs(step(contract()), tmp_path)

    assert result.ok is False
    assert result.error_code == UNREADABLE_OUTPUT


def test_a_directory_output_is_manifested_deterministically(tmp_path: Path) -> None:
    write(tmp_path / "results" / "trim" / "a.txt", "a")
    write(tmp_path / "results" / "trim" / "sub" / "b.txt", "bb")

    first = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)
    second = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)

    assert first.ok is True
    assert first.artifacts == ("results/trim",)
    assert first.hashes["results/trim"] == second.hashes["results/trim"]
    assert len(first.hashes["results/trim"]) == 64


def test_a_directory_tree_hash_ignores_creation_order(tmp_path: Path) -> None:
    other = tmp_path / "other"
    write(tmp_path / "results" / "trim" / "a.txt", "a")
    write(tmp_path / "results" / "trim" / "b.txt", "b")
    write(other / "results" / "trim" / "b.txt", "b")
    write(other / "results" / "trim" / "a.txt", "a")

    here = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)
    there = verify_outputs(step(contract("results/trim", kind="dir")), other)

    assert here.hashes == there.hashes


def test_changing_one_file_changes_the_directory_hash(tmp_path: Path) -> None:
    write(tmp_path / "results" / "trim" / "a.txt", "a")
    before = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)
    write(tmp_path / "results" / "trim" / "a.txt", "changed")
    after = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)

    assert before.hashes != after.hashes


def test_an_empty_directory_output_fails(tmp_path: Path) -> None:
    (tmp_path / "results" / "trim").mkdir(parents=True)

    result = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)

    assert result.ok is False
    assert result.error_code == EMPTY_OUTPUT


def test_multiple_matches_record_every_path_and_a_canonical_first(tmp_path: Path) -> None:
    write(tmp_path / "results" / "b.txt", "b")
    write(tmp_path / "results" / "a.txt", "a")

    result = verify_outputs(step(contract("results/*.txt")), tmp_path)

    assert result.ok is True
    assert result.artifacts == ("results/a.txt", "results/b.txt")
    assert result.matches == {"out": ("results/a.txt", "results/b.txt")}
    assert set(result.hashes) == {"results/a.txt", "results/b.txt"}


def test_a_glob_that_matches_nothing_fails(tmp_path: Path) -> None:
    (tmp_path / "results").mkdir(parents=True)

    result = verify_outputs(step(contract("results/*.txt")), tmp_path)

    assert result.ok is False
    assert result.error_code == MISSING_REQUIRED_OUTPUT


def test_a_symlink_escaping_the_run_dir_is_rejected(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside") / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    (tmp_path / "results").mkdir(parents=True)
    (tmp_path / "results" / "out.txt").symlink_to(outside)

    result = verify_outputs(step(contract()), tmp_path)

    assert result.ok is False
    assert result.error_code == OUTPUT_ESCAPED


def test_a_step_without_declared_outputs_cannot_verify(tmp_path: Path) -> None:
    result = verify_outputs(step(), tmp_path)

    assert result.ok is False
    assert result.error_code == MISSING_REQUIRED_OUTPUT


def test_verification_does_not_write_into_the_run_dir(tmp_path: Path) -> None:
    write(tmp_path / "results" / "out.txt")
    before = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*"))

    verify_outputs(step(contract()), tmp_path)

    assert sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*")) == before


def test_frozen_hashes_match_an_unchanged_tree(tmp_path: Path) -> None:
    write(tmp_path / "results" / "out.txt")
    frozen = verify_outputs(step(contract()), tmp_path).hashes

    result = verify_frozen(step(contract()), tmp_path, frozen)

    assert result.ok is True
    assert result.hashes == frozen


def test_a_changed_file_against_frozen_hashes_is_flagged(tmp_path: Path) -> None:
    write(tmp_path / "results" / "out.txt", "original")
    frozen = verify_outputs(step(contract()), tmp_path).hashes
    write(tmp_path / "results" / "out.txt", "tampered")

    result = verify_frozen(step(contract()), tmp_path, frozen)

    assert result.ok is False
    assert result.error_code == OUTPUT_CHANGED


def test_a_disappeared_frozen_artifact_is_a_change(tmp_path: Path) -> None:
    target = write(tmp_path / "results" / "out.txt")
    frozen = verify_outputs(step(contract()), tmp_path).hashes
    target.unlink()

    result = verify_frozen(step(contract()), tmp_path, frozen)

    assert result.ok is False
    assert result.error_code == OUTPUT_CHANGED


def test_frozen_hashes_from_another_shape_are_a_change(tmp_path: Path) -> None:
    write(tmp_path / "results" / "out.txt")

    result = verify_frozen(step(contract()), tmp_path, {"results/other.txt": "b" * 64})

    assert result.ok is False
    assert result.error_code == OUTPUT_CHANGED


def test_an_unreadable_subdirectory_fails_the_tree(
    tmp_path: Path,
) -> None:
    write(tmp_path / "results" / "trim" / "a.txt", "a")
    hidden = tmp_path / "results" / "trim" / "hidden"
    hidden.mkdir()
    (hidden / "secret.txt").write_text("secret", encoding="utf-8")
    hidden.chmod(0o000)
    try:
        result = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)
    finally:
        hidden.chmod(0o755)

    assert result.ok is False
    assert result.error_code == UNREADABLE_OUTPUT


def test_a_symlinked_directory_inside_the_tree_is_manifested(tmp_path: Path) -> None:
    write(tmp_path / "results" / "trim" / "a.txt", "a")
    write(tmp_path / "results" / "other" / "b.txt", "b")
    link = tmp_path / "results" / "trim" / "link"
    link.symlink_to(tmp_path / "results" / "other", target_is_directory=True)

    with_link = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)
    link.unlink()
    without_link = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)

    assert with_link.ok is True
    assert without_link.ok is True
    assert with_link.hashes != without_link.hashes


def test_a_symlinked_directory_escaping_the_run_dir_is_rejected(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (outside / "leak.txt").write_text("secret", encoding="utf-8")
    write(tmp_path / "results" / "trim" / "a.txt", "a")
    (tmp_path / "results" / "trim" / "link").symlink_to(outside, target_is_directory=True)

    result = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)

    assert result.ok is False
    assert result.error_code == OUTPUT_ESCAPED


def test_a_broken_symlink_inside_the_tree_fails(tmp_path: Path) -> None:
    write(tmp_path / "results" / "trim" / "a.txt", "a")
    (tmp_path / "results" / "trim" / "broken").symlink_to(
        tmp_path / "results" / "trim" / "missing.txt"
    )

    result = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)

    assert result.ok is False
    assert result.error_code == UNREADABLE_OUTPUT


def test_a_fifo_inside_the_tree_fails(tmp_path: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("mkfifo is not available on this platform")
    write(tmp_path / "results" / "trim" / "a.txt", "a")
    os.mkfifo(tmp_path / "results" / "trim" / "pipe")

    result = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)

    assert result.ok is False
    assert result.error_code == UNREADABLE_OUTPUT


def test_a_symlink_loop_returns_a_verdict_instead_of_raising(tmp_path: Path) -> None:
    (tmp_path / "results").mkdir(parents=True)
    (tmp_path / "results" / "a").symlink_to(tmp_path / "results" / "b")
    (tmp_path / "results" / "b").symlink_to(tmp_path / "results" / "a")

    result = verify_outputs(step(contract("results/a")), tmp_path)

    assert result.ok is False
    assert result.error_code == UNREADABLE_OUTPUT


def test_a_contract_cannot_declare_the_run_dir_itself() -> None:
    with pytest.raises(ValueError):
        OutputContract(name="out", glob=".")


def test_a_frozen_mismatch_returns_no_freezable_hashes(tmp_path: Path) -> None:
    write(tmp_path / "results" / "out.txt", "original")
    frozen = verify_outputs(step(contract()), tmp_path).hashes
    write(tmp_path / "results" / "out.txt", "tampered")

    result = verify_frozen(step(contract()), tmp_path, frozen)

    assert result.ok is False
    assert result.error_code == OUTPUT_CHANGED
    assert result.artifacts == ()
    assert result.hashes == {}


def test_overlapping_contracts_do_not_duplicate_artifacts(tmp_path: Path) -> None:
    write(tmp_path / "results" / "a.txt", "a")
    both = step(
        contract("results/*.txt", name="all"),
        contract("results/a.txt", name="one"),
    )

    result = verify_outputs(both, tmp_path)

    assert result.ok is True
    assert result.artifacts == ("results/a.txt",)
    assert result.matches == {"all": ("results/a.txt",), "one": ("results/a.txt",)}


def test_the_verdict_hashes_are_read_only(tmp_path: Path) -> None:
    write(tmp_path / "results" / "out.txt")

    result = verify_outputs(step(contract()), tmp_path)

    with pytest.raises(TypeError):
        result.hashes["results/out.txt"] = "tampered"  # type: ignore[index]


def test_a_directory_tree_symlink_loop_returns_a_verdict(tmp_path: Path) -> None:
    write(tmp_path / "results" / "trim" / "a.txt", "a")
    (tmp_path / "results" / "trim" / "x").symlink_to(tmp_path / "results" / "trim" / "y")
    (tmp_path / "results" / "trim" / "y").symlink_to(tmp_path / "results" / "trim" / "x")

    result = verify_outputs(step(contract("results/trim", kind="dir")), tmp_path)

    assert result.ok is False
    assert result.error_code == UNREADABLE_OUTPUT


def test_an_existing_entry_that_cannot_be_resolved_is_unreadable_not_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlink loop must not be classified by the interpreter's glob.

    On 3.11/3.12 a literal pattern whose entry cannot be resolved yields no
    match, so the verifier asks the filesystem directly instead of reporting an
    existing output as missing.
    """
    (tmp_path / "results").mkdir(parents=True)
    (tmp_path / "results" / "a").symlink_to(tmp_path / "results" / "b")
    (tmp_path / "results" / "b").symlink_to(tmp_path / "results" / "a")
    # Simulate the older pathlib: the literal pattern yields no match.
    monkeypatch.setattr(OutputContract, "resolve_matches", lambda self, work_dir: ())

    result = verify_outputs(step(contract("results/a")), tmp_path)

    assert result.ok is False
    assert result.error_code == UNREADABLE_OUTPUT


def test_a_genuinely_absent_literal_output_is_still_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unreadable fallback must not turn a missing output into a verdict it is not."""
    (tmp_path / "results").mkdir(parents=True)
    monkeypatch.setattr(OutputContract, "resolve_matches", lambda self, work_dir: ())

    result = verify_outputs(step(contract("results/absent.txt")), tmp_path)

    assert result.ok is False
    assert result.error_code == MISSING_REQUIRED_OUTPUT
