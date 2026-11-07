"""Regressions found by the independent review of d2e366e..HEAD."""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from loom.agent.tools.base import (
    ToolArgs,
    ToolDispatcher,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)
from loom.agent.tools.files import WorkspaceFiles
from loom.execution.ptc_bridge import ToolBridge
from loom.server.scheduler import create, run_due
from loom.server.store import SessionStore


def _files(tmp_path: Path) -> tuple[ToolDispatcher, ToolRegistry]:
    files = WorkspaceFiles(tmp_path)
    registry = ToolRegistry()
    files.register(registry)
    return ToolDispatcher(), registry


def test_read_file_without_arguments_keeps_the_legacy_whole_file(tmp_path: Path) -> None:
    dispatcher, registry = _files(tmp_path)
    (tmp_path / "notes.txt").write_text(
        "\n".join(f"line-{index}" for index in range(500)), encoding="utf-8"
    )

    result = dispatcher.run(registry.get("read_file"), {"path": "notes.txt"})

    assert result.ok
    assert result.output.startswith("line-0")
    assert "line-499" in result.output
    assert "L1:" not in result.output


def test_a_paged_read_caps_one_giant_line(tmp_path: Path) -> None:
    dispatcher, registry = _files(tmp_path)
    (tmp_path / "big.txt").write_text("x" * 3_000_000, encoding="utf-8")

    result = dispatcher.run(registry.get("read_file"), {"path": "big.txt", "offset": 1, "limit": 2})

    assert result.ok
    assert len(result.output) < 50_000
    assert "…" in result.output


def test_edit_file_rejects_an_empty_old_string(tmp_path: Path) -> None:
    dispatcher, registry = _files(tmp_path)
    (tmp_path / "a.txt").write_text("abc", encoding="utf-8")

    result = dispatcher.run(
        registry.get("edit_file"), {"path": "a.txt", "old_string": "", "new_string": "x"}
    )

    assert not result.ok


def test_a_v1_database_gains_the_run_id_column(tmp_path: Path) -> None:
    path = str(tmp_path / "loom.db")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE memories ("
        "id INTEGER PRIMARY KEY, session_id TEXT, kind TEXT, text TEXT, created_at TEXT)"
    )
    conn.execute("CREATE TABLE schema_version (id INTEGER PRIMARY KEY, version INTEGER NOT NULL)")
    conn.execute("INSERT INTO schema_version (id, version) VALUES (1, 1)")
    conn.commit()
    conn.close()

    store = SessionStore(path)
    try:
        store.add_memory("legacy db fact", "fact", run_id="run-1")
        rows = store.search_memories("legacy")
        assert rows and rows[0]["run_id"] == "run-1"
    finally:
        store.close()


class _EmptyArgs(ToolArgs):
    pass


def test_parallel_serializes_tools_that_are_not_parallel_safe(tmp_path: Path) -> None:
    lock = threading.Lock()
    active = 0
    peak = 0

    def slow(args: dict) -> ToolResult:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.1)
        with lock:
            active -= 1
        return ToolResult(ok=True, output="ok")

    registry = ToolRegistry()
    for name in ("exclusive_a", "exclusive_b"):
        registry.register(
            ToolSpec(
                name=name,
                description=name,
                effect=ToolEffect.COMPUTE,
                args_model=_EmptyArgs,
                run=slow,
                parallel_safe=False,
            )
        )
    bridge = ToolBridge(directory=tmp_path, registry=registry)

    reply = bridge._reply(
        {
            "id": "1",
            "parallel": [
                {"tool": "exclusive_a", "arguments": {}},
                {"tool": "exclusive_b", "arguments": {}},
            ],
        }
    )

    assert reply["ok"] is True
    assert [item["ok"] for item in reply["results"]] == [True, True]
    assert peak == 1


def test_a_fired_schedule_records_the_requested_runtime(tmp_path: Path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        create(store, kind="at", at="2026-11-08T10:00:00+00:00", task_text="x")
        fired = run_due(store, now=datetime(2026, 11, 8, 10, 0, 1, tzinfo=UTC), runtime="graph")
        session = store.get_session(fired[0]["session_id"])
        assert session is not None
        assert session["runtime"] == "graph"
    finally:
        store.close()
