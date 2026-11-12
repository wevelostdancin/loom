"""Export path safety, journal paging and audit completeness (review of 780b373)."""

from __future__ import annotations

import json
import os
import tempfile
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from loom.core.config import LoomConfig
from loom.provenance.artifacts import LocalStore
from loom.provenance.export import workspace_files, write_export_all_file, write_export_file
from loom.store import SessionStore

SESSION = "s1"


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[SessionStore]:
    s = SessionStore(str(tmp_path / "loom.db"))
    yield s
    s.close()


@pytest.fixture()
def artifacts(tmp_path: Path) -> LocalStore:
    return LocalStore(tmp_path / "runs")


@pytest.fixture()
def config(tmp_path: Path) -> LoomConfig:
    return LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path / "runs"))


def _workspace(config: LoomConfig, session_id: str = SESSION) -> Path:
    workspace = Path(config.artifact_root) / session_id / "workspace"
    workspace.mkdir(parents=True)
    return workspace


def _export(store: SessionStore, artifacts: LocalStore, config: LoomConfig, tmp_path: Path) -> Path:
    target = tmp_path / "export.zip"
    write_export_file(store, artifacts, config, {"session_id": SESSION}, target)
    return target


def _zip_names(target: Path) -> set[str]:
    with zipfile.ZipFile(target) as archive:
        return set(archive.namelist())


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs only")
def test_a_fifo_in_the_workspace_is_skipped_instead_of_blocking(
    store: SessionStore, artifacts: LocalStore, config: LoomConfig, tmp_path: Path
) -> None:
    """open() on a FIFO blocks until a writer appears: it is not a result file."""
    workspace = _workspace(config)
    (workspace / "plot.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    os.mkfifo(workspace / "pipe")

    names = _zip_names(_export(store, artifacts, config, tmp_path))

    assert "workspace/plot.png" in names
    assert "workspace/pipe" not in names


def test_an_unsafe_session_id_never_escapes_the_scratch_dir(
    store: SessionStore,
    artifacts: LocalStore,
    config: LoomConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'../../evil' must not write outside the scratch dir nor enter a zip entry."""
    scratch_parent = tmp_path / "scratch"
    scratch_parent.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch_parent))
    target = tmp_path / "all.zip"

    write_export_all_file(
        store, artifacts, config, [{"session_id": "../../evil", "status": "done"}], target
    )

    assert not (tmp_path / "evil.zip").exists()
    with zipfile.ZipFile(target) as archive:
        assert not [name for name in archive.namelist() if ".." in name]
        index = json.loads(archive.read("index.json"))
    assert index["sessions"][0]["error"]


def test_an_unsafe_session_id_is_refused_by_the_single_session_export(
    store: SessionStore, artifacts: LocalStore, config: LoomConfig, tmp_path: Path
) -> None:
    """The single-session path is validated too: the API check is not the only one."""
    with pytest.raises(ValueError):
        write_export_file(
            store, artifacts, config, {"session_id": "../../evil"}, tmp_path / "evil.zip"
        )


def test_a_file_name_that_is_not_utf8_is_skipped(
    store: SessionStore, artifacts: LocalStore, config: LoomConfig, tmp_path: Path
) -> None:
    """zipfile encodes member names as UTF-8: a surrogate name must skip, not abort."""
    workspace = _workspace(config)
    (workspace / "good.txt").write_text("ok", encoding="utf-8")
    raw = os.fsencode(str(workspace)) + b"/bad-\xff.txt"
    try:
        descriptor = os.open(raw, os.O_CREAT | os.O_WRONLY, 0o600)
    except OSError:
        pytest.skip("this filesystem cannot store a non-UTF-8 file name")
    os.close(descriptor)

    names = _zip_names(_export(store, artifacts, config, tmp_path))

    assert "workspace/good.txt" in names
    assert not [name for name in names if "bad-" in name]


def test_a_surrogate_member_name_skips_the_file_instead_of_aborting(
    store: SessionStore,
    artifacts: LocalStore,
    config: LoomConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """zipfile raises UnicodeEncodeError (a ValueError): the export must go on."""
    workspace = _workspace(config)
    (workspace / "good.txt").write_text("ok", encoding="utf-8")
    real = workspace / "good.txt"
    monkeypatch.setattr(
        "loom.provenance.export.workspace_files",
        lambda workspace, session_root=None: iter([("bad-\udcff.txt", real), ("good.txt", real)]),
    )

    names = _zip_names(_export(store, artifacts, config, tmp_path))

    assert "workspace/good.txt" in names
    assert not [name for name in names if "bad-" in name]


def test_the_whole_journal_is_exported_across_pages(
    store: SessionStore, artifacts: LocalStore, config: LoomConfig, tmp_path: Path
) -> None:
    """A long journal is read in bounded pages, not one fetchall()."""
    store.create_session(SESSION, source="test")
    for index in range(1205):
        store.append_event(SESSION, "stage", json.dumps({"i": index}))

    target = _export(store, artifacts, config, tmp_path)

    with zipfile.ZipFile(target) as archive:
        lines = archive.read("journal/events.jsonl").decode("utf-8").splitlines()
    assert len(lines) == 1205
    assert json.loads(lines[0])["seq"] == 1
    assert json.loads(lines[-1])["seq"] == 1205


def test_the_audit_trail_is_exported_in_full(
    store: SessionStore, artifacts: LocalStore, config: LoomConfig, tmp_path: Path
) -> None:
    """audit.json is the audit trail: a silent limit=1000 truncates it."""
    store.create_session(SESSION, source="test")
    for index in range(1205):
        store.add_audit("tester", "test.action", SESSION, f"n={index}")

    target = _export(store, artifacts, config, tmp_path)

    with zipfile.ZipFile(target) as archive:
        rows = json.loads(archive.read("audit.json"))
    assert len(rows) == 1205
    assert {row["detail"] for row in rows} == {f"n={index}" for index in range(1205)}


def test_a_symlink_into_the_sandbox_scratch_is_not_exported(
    store: SessionStore, artifacts: LocalStore, config: LoomConfig, tmp_path: Path
) -> None:
    """The scratch filter must hold for the resolved path, not just the link name."""
    workspace = _workspace(config)
    scratch = workspace / ".cache"
    scratch.mkdir()
    (scratch / "leak.txt").write_text("cache", encoding="utf-8")
    (workspace / "result.txt").symlink_to(scratch / "leak.txt")

    names = _zip_names(_export(store, artifacts, config, tmp_path))

    assert "workspace/.cache/leak.txt" not in names
    assert "workspace/result.txt" not in names


def test_tool_output_spills_are_not_results(
    store: SessionStore, artifacts: LocalStore, config: LoomConfig, tmp_path: Path
) -> None:
    """The panel and the zip share workspace_files: .loom/observations duplicates the journal."""
    workspace = _workspace(config)
    (workspace / "plot.png").write_bytes(b"png")
    observations = workspace / ".loom" / "observations"
    observations.mkdir(parents=True)
    (observations / "grep-abc.txt").write_text("spill", encoding="utf-8")

    assert [relative for relative, _ in workspace_files(workspace)] == ["plot.png"]
    names = _zip_names(_export(store, artifacts, config, tmp_path))
    assert not [name for name in names if name.startswith("workspace/.loom")]


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX permissions only")
def test_an_unreadable_artifact_does_not_hide_the_next_one(
    store: SessionStore, artifacts: LocalStore, config: LoomConfig, tmp_path: Path
) -> None:
    """A failed _add_path must not mark the name written: the next artifact wins."""
    if os.geteuid() == 0:
        pytest.skip("root can read a 0o000 file")
    store.create_session(SESSION, source="test")
    blocked_key = artifacts.put_bytes(SESSION, "blocked/report.md", b"# blocked")
    good_key = artifacts.put_bytes(SESSION, "good/report.md", b"# good")
    blocked = artifacts.local_path(blocked_key)
    assert blocked is not None
    blocked.chmod(0)
    try:
        store.add_artifact(SESSION, "report", blocked_key)
        store.add_artifact(SESSION, "report", good_key)
        target = _export(store, artifacts, config, tmp_path)
    finally:
        blocked.chmod(0o600)

    with zipfile.ZipFile(target) as archive:
        assert archive.read("report.md") == b"# good"
