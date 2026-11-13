"""Tool registry and workspace-scoped file tools (docs/agent-auto.md §6)."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.agent.tools.base import ToolDispatcher, ToolRegistry
from loom.agent.tools.files import WorkspaceFiles


def make(tmp_path: Path):
    files = WorkspaceFiles(tmp_path)
    registry = ToolRegistry()
    files.register(registry)
    return files, registry


def test_paths_outside_the_workspace_are_refused(tmp_path: Path) -> None:
    files, _ = make(tmp_path)

    assert files.write_file({"path": "../escape.txt", "content": "x"}).ok is False
    assert files.read_file({"path": "/etc/passwd"}).ok is False


def test_write_read_glob_grep_roundtrip(tmp_path: Path) -> None:
    _, registry = make(tmp_path)
    dispatcher = ToolDispatcher()

    def call(name: str, arguments: dict):
        return dispatcher.run(registry.get(name), arguments)

    written = call("write_file", {"path": "notes/a.txt", "content": "hello world\nsecond"})

    assert written.ok
    assert written.artifacts == ("notes/a.txt",)
    # Legacy contract: no offset/limit means the raw file, not a numbered page.
    assert call("read_file", {"path": "notes/a.txt"}).output == "hello world\nsecond"
    assert "notes/a.txt" in call("glob", {"pattern": "**/*.txt"}).output
    assert "hello world" in call("grep", {"pattern": "hello"}).output


def test_read_file_offset_limit_and_edit_file(tmp_path: Path) -> None:
    _, registry = make(tmp_path)
    dispatcher = ToolDispatcher()

    def call(name: str, arguments: dict):
        return dispatcher.run(registry.get(name), arguments)

    text = "\n".join(f"line-{i}" for i in range(1, 11))
    assert call("write_file", {"path": "table.tsv", "content": text}).ok

    page = call("read_file", {"path": "table.tsv", "offset": 3, "limit": 2})
    assert page.ok
    assert "L3: line-3\nL4: line-4" in page.output
    assert "truncated" in page.output

    edited = call(
        "edit_file",
        {"path": "table.tsv", "old_string": "line-4", "new_string": "line-four"},
    )
    assert edited.ok
    assert edited.artifacts == ("table.tsv",)
    verify = call("read_file", {"path": "table.tsv", "offset": 4, "limit": 1})
    assert verify.output == "L4: line-four\n… truncated (showing 1 of 10 lines from L4)"

    multi = call(
        "edit_file",
        {"path": "table.tsv", "old_string": "line-", "new_string": "row-", "replace_all": False},
    )
    assert not multi.ok
    assert "multiple matches" in (multi.error or "")

    replaced_all = call(
        "edit_file",
        {"path": "table.tsv", "old_string": "line-", "new_string": "row-", "replace_all": True},
    )
    assert replaced_all.ok
    assert "L1: row-1" in call("read_file", {"path": "table.tsv", "offset": 1, "limit": 1}).output


def test_unknown_tool_is_an_error_not_none(tmp_path: Path) -> None:
    _, registry = make(tmp_path)

    with pytest.raises(KeyError):
        registry.get("bash")


def test_specs_are_prompt_ready_without_handlers(tmp_path: Path) -> None:
    _, registry = make(tmp_path)

    specs = registry.specs()

    assert {spec["name"] for spec in specs} >= {
        "read_file",
        "write_file",
        "list_dir",
        "glob",
        "grep",
    }
    assert all("description" in spec and "parameters" in spec for spec in specs)
    read_spec = next(spec for spec in specs if spec["name"] == "read_file")
    assert read_spec["parameters"]["required"] == ["path"]
    assert "path" in read_spec["parameters"]["properties"]
    assert all("run" not in spec and "handler" not in spec for spec in specs)


def test_symlink_targets_do_not_escape_the_workspace(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("TOPSECRET", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "link.txt").symlink_to(secret)
    (workspace / "ok.txt").write_text("hello", encoding="utf-8")
    files = WorkspaceFiles(workspace)

    assert "TOPSECRET" not in files.grep({"pattern": "TOPSECRET"}).output
    listed = files.glob({"pattern": "**/*.txt"}).output.splitlines()
    assert "link.txt" not in listed
    assert "ok.txt" in listed


def test_reads_and_writes_are_capped(tmp_path: Path) -> None:
    files = WorkspaceFiles(tmp_path)
    (tmp_path / "big.txt").write_text("x" * 100_000, encoding="utf-8")

    read = files.read_file({"path": "big.txt"})
    assert read.ok and len(read.output) <= 20_100 and "truncated" in read.output

    written = files.write_file({"path": "huge.txt", "content": "x" * 1_000_001})
    assert written.ok is False
    assert "too large" in (written.error or "").lower()


def test_errors_do_not_leak_absolute_paths(tmp_path: Path) -> None:
    result = WorkspaceFiles(tmp_path).read_file({"path": "missing.txt"})

    assert result.ok is False
    assert str(tmp_path) not in (result.error or "")


def test_grep_of_a_missing_path_is_an_error(tmp_path: Path) -> None:
    result = WorkspaceFiles(tmp_path).grep({"pattern": "x", "path": "nope"})

    assert result.ok is False


def test_declared_read_roots_are_readable_but_not_writable(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "reads.fastq").write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    files = WorkspaceFiles(workspace, read_roots=(data,))

    assert files.read_file({"path": str(data / "reads.fastq")}).ok
    assert files.write_file({"path": str(data / "new.txt"), "content": "x"}).ok is False


def test_grep_reports_matches_inside_a_declared_read_root(tmp_path: Path) -> None:
    """A read root is not under the workspace: the hit keeps its absolute path."""
    data = tmp_path / "data"
    data.mkdir()
    target = data / "reads.fastq"
    target.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    files = WorkspaceFiles(workspace, read_roots=(data,))

    result = files.grep({"pattern": "ACGT", "path": str(data)})

    assert result.ok is True
    assert str(target.resolve()) in result.output
    assert "ACGT" in result.output
