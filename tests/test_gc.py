"""The disk sweep: reclaim finished work dirs without losing evidence.

A completed Nextflow run leaves its work directory behind, and that is where a
deployment disk goes. The sweep deletes only those directories, never the
session, its report, its RO-Crate, the corpus or the transcript, and it
records every pruned run so a later projection reports the recorded outcome.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from loom.core.config import LoomConfig
from loom.execution.ledger import RunLedger
from loom.execution.models import RunState
from loom.execution.service import WORKDIR_PRUNED_FACT
from loom.gc import apply, apply_envs, build_env_plan, build_plan, env_root, pruned_run_ids
from loom.server.store import SessionStore


def _config(tmp_path: Path) -> LoomConfig:
    config = LoomConfig()
    config.nextflow.work_dir = str(tmp_path / "work")
    (tmp_path / "work").mkdir(parents=True, exist_ok=True)
    return config


def _session(store: SessionStore, session_id: str, status: str = "done") -> None:
    store.create_session(session_id, source="interactive")
    store.update_status(session_id, "running")
    store.update_status(session_id, status)


def _record(work_dir: Path, *, run_id: str = "run-1", state: RunState = RunState.SUCCEEDED):
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "trace.txt").write_text("trace\n", encoding="utf-8")
    return SimpleNamespace(run_id=run_id, work_dir=str(work_dir), state=state)


def _fake_runs(monkeypatch: pytest.MonkeyPatch, records: list[SimpleNamespace]) -> None:
    monkeypatch.setattr(
        RunLedger,
        "runs_for_session",
        lambda self, session_id: list(records),
    )


def _later(days: int) -> datetime:
    return datetime.now(UTC) + timedelta(days=days)


def test_a_finished_run_is_a_candidate_and_the_dry_run_deletes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    _session(store, "s1")
    work = tmp_path / "work" / "run-1"
    _fake_runs(monkeypatch, [_record(work)])

    plan = build_plan(store, _config(tmp_path), older_than_days=7, now=_later(30))

    assert plan["total"] == 1
    assert plan["protected"] == 0
    assert plan["reclaimable_bytes"] == len("trace\n")
    assert plan["dry_run"] is True
    assert work.is_dir(), "a dry run never deletes"


def test_a_recent_session_is_not_a_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    _session(store, "s1")
    _fake_runs(monkeypatch, [_record(tmp_path / "work" / "run-1")])

    plan = build_plan(store, _config(tmp_path), older_than_days=7, now=_later(1))

    assert plan["items"] == []


def test_a_running_session_is_not_a_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("s1", source="interactive")
    store.update_status("s1", "running")
    _fake_runs(monkeypatch, [_record(tmp_path / "work" / "run-1")])

    plan = build_plan(store, _config(tmp_path), older_than_days=7, now=_later(30))

    assert plan["items"] == []


def test_an_open_run_is_protected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    _session(store, "s1")
    work = tmp_path / "work" / "run-1"
    _fake_runs(monkeypatch, [_record(work, state=RunState.RUNNING)])

    plan = build_plan(store, _config(tmp_path), older_than_days=7, now=_later(30))

    assert plan["items"][0]["protected"] is True
    assert plan["items"][0]["reason"] == "open_run"


def test_a_work_dir_outside_the_nextflow_root_is_protected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    _session(store, "s1")
    outside = tmp_path / "elsewhere" / "run-1"
    _fake_runs(monkeypatch, [_record(outside)])

    plan = build_plan(store, _config(tmp_path), older_than_days=7, now=_later(30))

    assert plan["items"][0]["protected"] is True
    assert plan["items"][0]["reason"] == "outside_work_root"


def test_apply_deletes_the_work_dir_and_records_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    _session(store, "s1")
    work = tmp_path / "work" / "run-1"
    _fake_runs(monkeypatch, [_record(work)])

    plan = apply(store, _config(tmp_path), older_than_days=7, confirm=True, now=_later(30))

    assert plan["deleted"] == ["run-1"]
    assert not work.exists()
    assert pruned_run_ids(store, "s1") == frozenset({"run-1"})
    assert store.get_fact("s1", WORKDIR_PRUNED_FACT) == {"run_ids": ["run-1"]}
    # A second sweep finds nothing: the directory is gone.
    assert build_plan(store, _config(tmp_path), older_than_days=7, now=_later(30))["items"] == []


def test_a_symlinked_work_dir_is_never_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    _session(store, "s1")
    config = _config(tmp_path)
    real = tmp_path / "real"
    real.mkdir()
    (real / "payload.bin").write_bytes(b"x" * 16)
    link = tmp_path / "work" / "run-1"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setattr(
        RunLedger,
        "runs_for_session",
        lambda self, session_id: [
            SimpleNamespace(run_id="run-1", work_dir=str(link), state=RunState.SUCCEEDED)
        ],
    )

    plan = build_plan(store, config, older_than_days=7, now=_later(30))

    assert plan["items"][0]["protected"] is True
    assert plan["items"][0]["reason"] == "symlink"


# ---------------------------------------------------------------------------
# Dynamic environments: <artifact_root>/envs
# ---------------------------------------------------------------------------


def _envs_config(tmp_path: Path) -> LoomConfig:
    config = LoomConfig()
    config.artifact_root = str(tmp_path / "runs")
    (tmp_path / "runs" / "envs").mkdir(parents=True, exist_ok=True)
    return config


def _env(root: Path, name: str, *, age_days: int = 30, payload: bytes = b"bin\n") -> Path:
    path = root / name
    (path / "bin").mkdir(parents=True, exist_ok=True)
    (path / "bin" / "tool").write_bytes(payload)
    stamp = (datetime.now(UTC) - timedelta(days=age_days)).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _reference_env(store: SessionStore, session_id: str, name: str, path: Path) -> None:
    store.create_session(session_id, source="interactive")
    store.set_fact(
        session_id,
        "environment",
        {
            f"env:{name}": json.dumps(
                {"name": name, "path": str(path), "manager": "pixi", "packages": []}
            )
        },
    )


def test_an_unreferenced_old_environment_is_a_candidate_and_dry_run_keeps_it(
    tmp_path: Path,
) -> None:
    config = _envs_config(tmp_path)
    store = SessionStore(str(tmp_path / "loom.db"))
    root = env_root(config)
    env = _env(root, "old-env")

    plan = build_env_plan(store, config, older_than_days=7)

    assert plan["dry_run"] is True
    assert [item["name"] for item in plan["items"]] == ["old-env"]
    assert plan["items"][0]["protected"] is False
    assert plan["reclaimable_bytes"] == len("bin\n")
    assert env.is_dir(), "a dry run never deletes"
    store.close()


def test_a_referenced_recent_or_symlinked_environment_is_protected(tmp_path: Path) -> None:
    config = _envs_config(tmp_path)
    store = SessionStore(str(tmp_path / "loom.db"))
    root = env_root(config)
    referenced = _env(root, "referenced-env")
    _env(root, "recent-env", age_days=0)
    outside = tmp_path / "outside-env"
    (outside / "bin").mkdir(parents=True)
    (outside / "bin" / "tool").write_bytes(b"x")
    (root / "linked-env").symlink_to(outside)
    _reference_env(store, "s1", "referenced-env", referenced)

    plan = build_env_plan(store, config, older_than_days=7)

    by_name = {item["name"]: item for item in plan["items"]}
    assert by_name["referenced-env"]["protected"] is True
    assert by_name["referenced-env"]["reason"] == "referenced"
    assert by_name["recent-env"]["protected"] is True
    assert by_name["recent-env"]["reason"] == "recent"
    assert by_name["linked-env"]["protected"] is True
    assert by_name["linked-env"]["reason"] == "symlink"
    assert plan["reclaimable_bytes"] == 0
    assert plan["protected"] == 3
    store.close()


def test_apply_deletes_only_the_unreferenced_old_environments(tmp_path: Path) -> None:
    config = _envs_config(tmp_path)
    store = SessionStore(str(tmp_path / "loom.db"))
    root = env_root(config)
    old = _env(root, "old-env")
    referenced = _env(root, "referenced-env")
    outside = tmp_path / "outside-env"
    (outside / "bin").mkdir(parents=True)
    (root / "linked-env").symlink_to(outside)
    _reference_env(store, "s1", "referenced-env", referenced)

    plan = apply_envs(store, config, older_than_days=7, confirm=True)

    assert plan["dry_run"] is False
    assert plan["deleted"] == ["old-env"]
    assert plan["failed"] == []
    assert not old.exists()
    assert referenced.is_dir()
    assert (root / "linked-env").is_symlink()
    assert (outside / "bin").is_dir(), "the symlink target is never touched"
    assert any(row["action"] == "gc.envs" for row in store.list_audit(limit=20))
    store.close()


def test_an_absent_environment_root_is_an_empty_plan(tmp_path: Path) -> None:
    config = LoomConfig()
    config.artifact_root = str(tmp_path / "nothing-here")
    store = SessionStore(str(tmp_path / "loom.db"))

    plan = build_env_plan(store, config, older_than_days=7)

    assert plan["items"] == []
    assert plan["total"] == 0
    store.close()


def test_the_environment_window_must_be_at_least_one_day(tmp_path: Path) -> None:
    config = _envs_config(tmp_path)
    store = SessionStore(str(tmp_path / "loom.db"))

    with pytest.raises(ValueError, match="at least one day"):
        build_env_plan(store, config, older_than_days=0)
    store.close()
