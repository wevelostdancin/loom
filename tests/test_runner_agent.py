"""Auto-mode agent session wiring (docs/agent-auto.md §4, §13 S3)."""

from __future__ import annotations

import gzip
from pathlib import Path

from loom.agent.loop import ModelDecision
from loom.core.config import LoomConfig
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore


def write_pair(root: Path, sample: str = "S1", reads: int = 600) -> None:
    for mate in (1, 2):
        text = "".join(f"@r{index}/{mate}\nACGTACGTAC\n+\nIIIIIIIIII\n" for index in range(reads))
        (root / f"{sample}_R{mate}.fastq.gz").write_bytes(gzip.compress(text.encode("utf-8")))


def make_service(tmp_path: Path, *, agent_loop: bool = True, agent_mode: str = "auto"):
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
        agent_profiling=True,
        agent_loop=agent_loop,
        agent_mode=agent_mode,
        agent_max_steps=5,
    )
    store = SessionStore(config.db_path)
    return config, store, SessionRunnerService(store, config)


def seed(store: SessionStore, tmp_path: Path) -> str:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    write_pair(data)
    store.create_session(
        "s1", source="test", task_text="профилируй и отчитайся", data_dir=str(data), mode="explore"
    )
    return str(data)


def test_auto_mode_runs_the_loop_and_finishes_the_session(tmp_path: Path, monkeypatch) -> None:
    config, store, service = make_service(tmp_path)
    seed(store, tmp_path)
    decisions = iter(
        [
            ModelDecision(
                thought="запишу отчёт",
                tool="write_file",
                arguments={"path": "report.md", "content": "# отчёт"},
            ),
            ModelDecision(thought="готово", final="анализ завершён"),
        ]
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    actions = [row["action"] for row in store.decisions("s1")]
    assert "write_file" in actions and "final" in actions
    kinds = [event["kind"] for event in store.get_events("s1")]
    assert "done" in kinds
    assert (Path(config.artifact_root) / "s1" / "workspace" / "report.md").exists()


def test_a_budget_stop_ends_the_session_with_the_reason(tmp_path: Path, monkeypatch) -> None:
    _config, store, service = make_service(tmp_path)
    seed(store, tmp_path)
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: (
            lambda observations: ModelDecision(
                thought="ещё", tool="write_file", arguments={"path": "a.txt", "content": "x"}
            )
        ),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "failed"
    assert session["status"] != "done"


def test_the_old_graph_path_stays_default(tmp_path: Path, monkeypatch) -> None:
    _config, store, service = make_service(tmp_path, agent_loop=False)
    seed(store, tmp_path)

    def boom(*args, **kwargs):
        raise ValueError("graph path")

    monkeypatch.setattr(service, "_load_context", boom)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "failed"
    assert store.decisions("s1")[0]["action"] == "profile"
