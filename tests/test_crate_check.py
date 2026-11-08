"""The external contract: a crate can be checked without running Loom."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from loom.cli.main import app
from loom.provenance.crate_check import check_crate

runner = CliRunner()

CRATE = {
    "@context": "https://w3id.org/ro/crate/1.1/context",
    "@graph": [
        {"@id": "ro-crate-metadata.json", "@type": "CreativeWork", "about": {"@id": "./"}},
        {
            "@id": "./",
            "@type": "Dataset",
            "name": "loom session",
            "hasPart": [{"@id": "report.md"}, {"@id": "trace.txt"}],
        },
        {"@id": "report.md", "@type": "File", "name": "report.md"},
        {"@id": "trace.txt", "@type": "File", "name": "trace.txt"},
    ],
}


def write_crate(root: Path, crate: dict, *, parts: tuple[str, ...] = ("report.md", "trace.txt")):
    root.mkdir(parents=True, exist_ok=True)
    (root / "ro-crate-metadata.json").write_text(json.dumps(crate), encoding="utf-8")
    for name in parts:
        (root / name).write_text("x", encoding="utf-8")
    return root


def test_a_complete_crate_verifies(tmp_path: Path) -> None:
    report = check_crate(write_crate(tmp_path / "crate", CRATE))

    assert report.ok is True
    assert report.problems == ()
    assert report.parts == 2
    assert report.entities == 4


def test_a_missing_part_file_fails(tmp_path: Path) -> None:
    """A crate that names a file it does not carry is not a reproduction package."""
    crate = write_crate(tmp_path / "crate", CRATE, parts=("report.md",))

    report = check_crate(crate)

    assert report.ok is False
    assert report.missing == ("trace.txt",)
    assert any(problem.code == "missing_files" for problem in report.problems)


def test_an_undescribed_part_fails(tmp_path: Path) -> None:
    crate = {
        "@context": CRATE["@context"],
        "@graph": [
            {"@id": "./", "@type": "Dataset", "hasPart": [{"@id": "ghost.txt"}]},
        ],
    }

    report = check_crate(write_crate(tmp_path / "crate", crate, parts=("ghost.txt",)))

    assert report.ok is False
    assert any(problem.code == "part_not_described" for problem in report.problems)


def test_a_directory_without_a_descriptor_fails(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()

    report = check_crate(tmp_path / "empty")

    assert report.ok is False
    assert report.problems[0].code == "missing_descriptor"


def test_an_unreadable_descriptor_fails(tmp_path: Path) -> None:
    path = tmp_path / "crate" / "ro-crate-metadata.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")

    report = check_crate(path)

    assert report.ok is False
    assert report.problems[0].code == "unreadable_descriptor"


def test_a_root_that_is_not_a_dataset_fails(tmp_path: Path) -> None:
    crate = {"@context": CRATE["@context"], "@graph": [{"@id": "./", "@type": "File"}]}

    report = check_crate(write_crate(tmp_path / "crate", crate, parts=()))

    assert report.ok is False
    assert any(problem.code == "root_is_not_a_dataset" for problem in report.problems)


def test_the_cli_exits_non_zero_on_a_broken_crate(tmp_path: Path) -> None:
    crate = write_crate(tmp_path / "crate", CRATE, parts=("report.md",))

    result = runner.invoke(app, ["provenance", "verify", str(crate)])

    assert result.exit_code == 1
    assert "FAILED" in result.output


def test_the_cli_reports_json_for_a_good_crate(tmp_path: Path) -> None:
    crate = write_crate(tmp_path / "crate", CRATE)

    result = runner.invoke(app, ["provenance", "verify", str(crate), "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["parts"] == 2


def test_a_descriptor_path_still_checks_the_parts(tmp_path: Path) -> None:
    """The file form must not skip the existence check: CI passes it that way."""
    crate = write_crate(tmp_path / "crate", CRATE, parts=("report.md",))

    report = check_crate(crate / "ro-crate-metadata.json")

    assert report.ok is False
    assert report.missing == ("trace.txt",)


def test_a_part_outside_the_crate_is_refused(tmp_path: Path) -> None:
    (tmp_path / "secret.txt").write_text("x", encoding="utf-8")
    crate = {
        "@context": CRATE["@context"],
        "@graph": [
            {"@id": "ro-crate-metadata.json", "about": {"@id": "./"}},
            {"@id": "./", "@type": "Dataset", "hasPart": [{"@id": "../secret.txt"}]},
        ],
    }

    report = check_crate(write_crate(tmp_path / "crate", crate, parts=()))

    assert report.ok is False
    assert any(problem.code == "part_outside_crate" for problem in report.problems)


def test_an_absolute_part_is_refused(tmp_path: Path) -> None:
    crate = {
        "@context": CRATE["@context"],
        "@graph": [
            {"@id": "ro-crate-metadata.json", "about": {"@id": "./"}},
            {"@id": "./", "@type": "Dataset", "hasPart": [{"@id": "/etc/hosts"}]},
        ],
    }

    report = check_crate(write_crate(tmp_path / "crate", crate, parts=()))

    assert report.ok is False
    assert any(problem.code == "part_outside_crate" for problem in report.problems)


def test_a_symlinked_part_is_refused(tmp_path: Path) -> None:
    """exists() follows symlinks: a crate could bless somebody else's file."""
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    crate = {
        "@context": CRATE["@context"],
        "@graph": [
            {"@id": "ro-crate-metadata.json", "about": {"@id": "./"}},
            {"@id": "./", "@type": "Dataset", "hasPart": [{"@id": "leak.txt"}]},
            {"@id": "leak.txt", "@type": "File"},
        ],
    }
    root = write_crate(tmp_path / "crate", crate, parts=())
    (root / "leak.txt").symlink_to(outside)

    report = check_crate(root)

    assert report.ok is False
    assert any(problem.code == "part_is_symlink" for problem in report.problems)


def test_a_foreign_context_is_refused(tmp_path: Path) -> None:
    crate = {
        "@context": "https://example.com/not-a-crate",
        "@graph": [{"@id": "./", "@type": "Dataset"}],
    }

    report = check_crate(write_crate(tmp_path / "crate", crate, parts=()))

    assert report.ok is False
    assert any(problem.code == "missing_context" for problem in report.problems)


def test_the_metadata_entity_is_required(tmp_path: Path) -> None:
    crate = {
        "@context": CRATE["@context"],
        "@graph": [{"@id": "./", "@type": "Dataset"}],
    }

    report = check_crate(write_crate(tmp_path / "crate", crate, parts=()))

    assert report.ok is False
    assert any(problem.code == "missing_metadata_entity" for problem in report.problems)


def test_an_unusable_has_part_entry_is_reported(tmp_path: Path) -> None:
    crate = {
        "@context": CRATE["@context"],
        "@graph": [
            {"@id": "ro-crate-metadata.json", "about": {"@id": "./"}},
            {"@id": "./", "@type": "Dataset", "hasPart": [123, None, {"@id": 5}]},
        ],
    }

    report = check_crate(write_crate(tmp_path / "crate", crate, parts=()))

    assert report.ok is False
    assert any(problem.code == "invalid_has_part" for problem in report.problems)
