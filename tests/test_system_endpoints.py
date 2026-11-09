"""Tests for ``/system/version`` and ``/system/update-check`` (spec §2.1).

The update probe is a replaceable seam: most tests script the git operations
instead of running them. The lazy ``git fetch`` is additionally covered against
a real local bare repository (``file://``-style remote), so no test reaches the
network. The cache is exercised through the injectable clock — no sleeps.
"""

from __future__ import annotations

import itertools
import shutil
import subprocess
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

import loom
import loom.server.api as api_module
import loom.server.update as update_module
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.server.update import UpdateOps
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import FakeStepRunner, graph_config, make_data_dir

AppFactory = Callable[..., FastAPI]


class FakeUpdateOps(UpdateOps):
    """Scripted git probes: no subprocess, every call counted."""

    def __init__(
        self,
        *,
        local: str | None = "aaa",
        remote: str | None = "bbb",
        behind: tuple[int, str | None] | None = (3, "2026-11-08"),
    ) -> None:
        super().__init__()
        self._local = local
        self._remote = remote
        self._behind = behind
        self.local_calls = 0
        self.remote_calls = 0
        self.behind_calls = 0

    def local_head(self) -> str | None:
        self.local_calls += 1
        return self._local

    def remote_head(self) -> str | None:
        self.remote_calls += 1
        return self._remote

    def behind_count(self, remote: str) -> tuple[int, str | None] | None:
        self.behind_calls += 1
        return self._behind


@pytest.fixture()
def webapp_dist(tmp_path: Path) -> Path:
    """Minimal built SPA, so the fallback would answer HTML if it caught /system."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>Loom</title>\n", encoding="utf-8")
    return dist


@pytest.fixture()
def make_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, webapp_dist: Path
) -> Iterator[AppFactory]:
    """Factory for apps with an isolated DB/artifacts/dist and fakes wired in."""
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    apps: list[FastAPI] = []
    sequence = itertools.count()

    def _factory() -> FastAPI:
        index = next(sequence)
        make_data_dir(tmp_path)
        config = graph_config(
            tmp_path,
            db_path=str(tmp_path / f"loom-{index}.db"),
            artifact_root=str(tmp_path / f"artifacts-{index}"),
            webapp_dist=str(webapp_dist),
        )
        app = create_app(config)
        app.state.service = SessionRunnerService(
            app.state.store,
            config,
            llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
            step_runner=FakeStepRunner(trace=True),
        )
        apps.append(app)
        return app

    yield _factory
    for app in apps:
        app.state.store.close()


def test_version_endpoint_reports_version_commit_and_deploy(
    make_app: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /system/version names the build, the commit and the deploy kind."""
    app = make_app()
    app.state.update_ops = FakeUpdateOps(local="abc1234")
    client = TestClient(app)

    response = client.get("/system/version")
    assert response.status_code == 200
    body = response.json()
    assert body["version"] == loom.__version__
    assert body["commit"] == "abc1234"
    assert body["deploy"] == "native"
    assert datetime.fromisoformat(body["started_at"])

    monkeypatch.setenv("LOOM_DEPLOY", "docker")
    docker_app = make_app()
    # Keep the ops create_app built (that is where the docker flag is wired)
    # and only stub the git calls.
    docker_ops = docker_app.state.update_ops
    monkeypatch.setattr(docker_ops, "local_head", lambda: "aaa")
    monkeypatch.setattr(docker_ops, "remote_head", lambda: "bbb")
    monkeypatch.setattr(docker_ops, "behind_count", lambda remote: (3, "2026-11-08"))
    docker_body = TestClient(docker_app).get("/system/version").json()
    assert docker_body["deploy"] == "docker"
    assert TestClient(docker_app).get("/system/update-check").json()["ui_update_supported"] is False


def test_system_routes_require_the_bearer_token(
    make_app: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both routes sit behind the same auth dependency as the rest of the API."""
    monkeypatch.setenv("LOOM_API_TOKEN", "s3cret-token")
    app = make_app()
    app.state.update_ops = FakeUpdateOps()
    client = TestClient(app)

    assert client.get("/system/version").status_code == 401
    assert client.get("/system/update-check").status_code == 401
    headers = {"Authorization": "Bearer s3cret-token"}
    assert client.get("/system/version", headers=headers).status_code == 200
    assert client.get("/system/update-check", headers=headers).status_code == 200


def test_update_check_reports_available_update_with_count(make_app: AppFactory) -> None:
    """A remote commit the local checkout does not have is an available update."""
    app = make_app()
    app.state.update_ops = FakeUpdateOps(local="aaa", remote="bbb", behind=(3, "2026-11-08"))
    client = TestClient(app)

    response = client.get("/system/update-check")
    assert response.status_code == 200
    body = response.json()
    assert body["update_available"] is True
    assert body["behind_count"] == 3
    assert body["remote_commit"] == "bbb"
    assert body["local_commit"] == "aaa"
    assert body["remote_date"] == "2026-11-08"
    assert body["ui_update_supported"] is True
    assert datetime.fromisoformat(body["checked_at"])


def test_update_check_reports_unknown_count_as_null_not_zero(make_app: AppFactory) -> None:
    """An unreadable remote commit is reported as unknown, never as "0 commits".

    ``behind_count=0`` would make the UI render "0 commits from <date>" while
    ``update_available`` says there is one; null keeps the payload honest.
    """
    app = make_app()
    app.state.update_ops = FakeUpdateOps(local="aaa", remote="bbb", behind=None)
    client = TestClient(app)

    body = client.get("/system/update-check").json()
    assert body["update_available"] is True
    assert body["behind_count"] is None
    assert body["remote_date"] is None


def test_update_check_known_zero_count_is_not_an_available_update(make_app: AppFactory) -> None:
    """A readable "0 commits behind" is authoritative even if the date is absent."""
    app = make_app()
    app.state.update_ops = FakeUpdateOps(local="aaa", remote="bbb", behind=(0, None))
    client = TestClient(app)

    body = client.get("/system/update-check").json()
    assert body["update_available"] is False
    assert body["behind_count"] == 0
    assert body["remote_date"] is None


def test_update_check_up_to_date(make_app: AppFactory) -> None:
    """Equal local and remote commits report no update and nothing behind."""
    app = make_app()
    ops = FakeUpdateOps(local="aaa", remote="aaa", behind=(0, None))
    app.state.update_ops = ops
    client = TestClient(app)

    body = client.get("/system/update-check").json()
    assert body["update_available"] is False
    assert body["behind_count"] == 0
    assert body["remote_date"] is None
    assert ops.behind_calls == 0


def test_update_check_cached_for_interval(
    make_app: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated calls hit git once until the interval passes (or is zero)."""
    clock = {"now": 1_000.0}
    monkeypatch.setattr(update_module, "_now", lambda: clock["now"])
    app = make_app()
    ops = FakeUpdateOps(local="aaa", remote="bbb")
    app.state.update_ops = ops
    client = TestClient(app)

    client.get("/system/update-check")
    client.get("/system/update-check")
    assert ops.local_calls == 1

    clock["now"] += 21_601.0  # past the default 6 h interval
    client.get("/system/update-check")
    assert ops.local_calls == 2

    app.state.config.update_check_interval_s = 0
    clock["now"] += 1.0
    client.get("/system/update-check")
    assert ops.local_calls == 3


def test_system_prefix_answers_json_404_not_spa(make_app: AppFactory) -> None:
    """Unknown /system paths stay JSON 404 instead of the SPA shell."""
    client = TestClient(make_app())

    response = client.get("/system/nope")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")


def test_update_ops_outside_a_git_checkout_returns_none(tmp_path: Path) -> None:
    """The real probes fail closed (None) where git cannot answer."""
    ops = UpdateOps(repo_root=tmp_path)

    assert ops.local_head() is None
    assert ops.remote_head() is None
    assert ops.behind_count("deadbeef") is None


def test_update_ops_parses_git_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real probes shell out to git; parsing is tested without a repo."""
    outputs = {
        ("rev-parse", "HEAD"): "1111111\n",
        ("ls-remote", "origin", "main"): "2222222\trefs/heads/main\n",
        ("rev-list", "--count", "HEAD..2222222"): "3\n",
        ("show", "-s", "--format=%cs", "2222222"): "2026-11-08\n",
    }
    calls: list[tuple[str, ...]] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(args[1:]))
        return subprocess.CompletedProcess(args, 0, stdout=outputs[tuple(args[1:])], stderr="")

    monkeypatch.setattr(update_module.subprocess, "run", _run)
    ops = UpdateOps()

    assert ops.local_head() == "1111111"
    assert ops.remote_head() == "2222222"
    assert ops.behind_count("2222222") == (3, "2026-11-08")
    assert calls[0] == ("rev-parse", "HEAD")


def _git(*args: str, cwd: Path) -> str:
    """Run one git command in a throw-away repo and return its trimmed output."""
    completed = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return completed.stdout.strip()


def _seed_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    """A bare origin with one commit, plus a clone that has it checked out."""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    clone = tmp_path / "clone"
    subprocess.run(["git", "init", "--quiet", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "--quiet", str(seed)], check=True)
    _git("config", "user.email", "loom@example.invalid", cwd=seed)
    _git("config", "user.name", "Loom Tests", cwd=seed)
    (seed / "file.txt").write_text("one\n", encoding="utf-8")
    _git("add", "file.txt", cwd=seed)
    _git("commit", "--quiet", "-m", "one", cwd=seed)
    _git("branch", "-M", "main", cwd=seed)
    _git("remote", "add", "origin", str(origin), cwd=seed)
    _git("push", "--quiet", "origin", "main", cwd=seed)
    subprocess.run(["git", "clone", "--quiet", str(origin), str(clone)], check=True)
    return seed, clone


@pytest.fixture()
def behind_checkout(tmp_path: Path) -> tuple[UpdateOps, str, str]:
    """A clone two commits behind its origin: the normal "update available" case."""
    seed, clone = _seed_and_clone(tmp_path)
    # These two commits land on origin only: the clone has never fetched them.
    for name in ("two", "three"):
        (seed / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
        _git("add", f"{name}.txt", cwd=seed)
        _git("commit", "--quiet", "-m", name, cwd=seed)
    _git("push", "--quiet", "origin", "main", cwd=seed)
    remote_sha = _git("rev-parse", "HEAD", cwd=seed)
    remote_date = _git("show", "-s", "--format=%cs", remote_sha, cwd=seed)
    return UpdateOps(repo_root=clone), remote_sha, remote_date


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_update_ops_fetches_lazily_when_remote_commit_is_missing(
    behind_checkout: tuple[UpdateOps, str, str],
) -> None:
    """A count and a date appear after the lazy fetch, without touching the tree."""
    ops, remote_sha, remote_date = behind_checkout
    clone = ops.repo_root
    assert clone is not None
    missing = subprocess.run(
        ["git", "cat-file", "-e", f"{remote_sha}^{{commit}}"],
        cwd=clone,
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode != 0  # ls-remote alone leaves the object absent

    assert ops.behind_count(remote_sha) == (2, remote_date)

    # The fetch writes .git metadata only: same HEAD, same clean working tree.
    assert _git("rev-parse", "HEAD", cwd=clone) == ops.local_head()
    assert _git("status", "--porcelain", cwd=clone) == ""
    assert (clone / "file.txt").read_text(encoding="utf-8") == "one\n"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_update_check_reports_count_and_date_after_lazy_fetch(
    behind_checkout: tuple[UpdateOps, str, str],
) -> None:
    """The reported pair is consistent: the update has a real count and date."""
    ops, remote_sha, remote_date = behind_checkout

    check = update_module.check_for_update(ops, interval_s=0)

    assert check.update_available is True
    assert check.behind_count == 2
    assert check.remote_commit == remote_sha
    assert check.remote_date == remote_date
    assert check.local_commit is not None


def test_update_ops_does_not_fetch_when_remote_commit_is_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An already-fetched commit is counted locally; no second fetch is made."""
    outputs = {
        ("rev-list", "--count", "HEAD..2222222"): "3\n",
        ("show", "-s", "--format=%cs", "2222222"): "2026-11-08\n",
    }
    calls: list[tuple[str, ...]] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(args[1:]))
        assert args[1] != "fetch", "fetch must stay lazy"
        return subprocess.CompletedProcess(args, 0, stdout=outputs[tuple(args[1:])], stderr="")

    monkeypatch.setattr(update_module.subprocess, "run", _run)

    assert UpdateOps().behind_count("2222222") == (3, "2026-11-08")
    assert [call[0] for call in calls] == ["rev-list", "show"]


def test_update_ops_reports_unknown_count_when_fetch_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreachable remote fails closed: the count stays unknown, no exception."""
    calls: list[tuple[str, ...]] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(args[1:]))
        return subprocess.CompletedProcess(args, 128, stdout="", stderr="fatal: unreachable")

    monkeypatch.setattr(update_module.subprocess, "run", _run)

    assert UpdateOps().behind_count("deadbeef") is None
    assert calls.count(("fetch", "--quiet", "--no-tags", "origin", "main")) == 1


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_update_check_local_ahead_is_not_an_available_update(tmp_path: Path) -> None:
    """Unpushed local commits are ahead, not behind: no "0 commits" update banner."""
    _, clone = _seed_and_clone(tmp_path)
    _git("config", "user.email", "loom@example.invalid", cwd=clone)
    _git("config", "user.name", "Loom Tests", cwd=clone)
    (clone / "local.txt").write_text("local\n", encoding="utf-8")
    _git("add", "local.txt", cwd=clone)
    _git("commit", "--quiet", "-m", "local", cwd=clone)

    check = update_module.check_for_update(UpdateOps(repo_root=clone), interval_s=0)

    assert check.local_commit != check.remote_commit
    assert check.update_available is False
    assert check.behind_count == 0
