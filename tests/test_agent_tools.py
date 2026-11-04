"""Tool registry and workspace-scoped file tools (docs/agent-auto.md §6)."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.agent.tools.base import ToolRegistry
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

    written = registry.get("write_file").run(
        {"path": "notes/a.txt", "content": "hello world\nsecond"}
    )

    assert written.ok
    assert written.artifacts == ("notes/a.txt",)
    assert registry.get("read_file").run({"path": "notes/a.txt"}).output.startswith("hello world")
    assert "notes/a.txt" in registry.get("glob").run({"pattern": "**/*.txt"}).output
    assert "hello world" in registry.get("grep").run({"pattern": "hello"}).output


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
    assert all("description" in spec and "effect" in spec for spec in specs)
    assert all("run" not in spec and "handler" not in spec for spec in specs)
