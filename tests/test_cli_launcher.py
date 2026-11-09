"""Launcher (spec §4): bare ``loom`` serves + opens the browser, ``doctor`` probes.

``loom`` without a subcommand is the supported way to start the pilot: it runs
the same ``serve`` command and opens the web UI once uvicorn is up. Server
deployments must be able to keep the browser closed (``--no-open`` /
``LOOM_OPEN_BROWSER=0``). ``loom doctor`` answers the launcher questions the
paper-test probes do not: is the SPA built, is the platform sandbox available,
is this a checkout that can update, and is a login configured?
"""

from __future__ import annotations

import json
import sys
import time
import types
import webbrowser
from pathlib import Path

import pytest
from typer.testing import CliRunner

import loom.doctor as doctor
from loom.cli.main import _browser_url, app
from loom.core.config import LoomConfig
from loom.server.auth import make_record, save_auth

runner = CliRunner()

#: Seconds to wait for the browser-open timer (fires 0.8 s after the bind).
_TIMER_WAIT_S = 3.0


class _FakeUvicorn(types.ModuleType):
    """Stand-in for uvicorn: records the bind and returns immediately."""

    def __init__(self) -> None:
        super().__init__("uvicorn")
        self.calls: list[dict[str, object]] = []

    def run(self, application: object, *, host: str, port: int) -> None:
        self.calls.append({"application": application, "host": host, "port": port})


@pytest.fixture()
def fake_uvicorn(monkeypatch: pytest.MonkeyPatch) -> _FakeUvicorn:
    """Replace the lazily imported uvicorn module (the serve test seam)."""
    module = _FakeUvicorn()
    monkeypatch.setitem(sys.modules, "uvicorn", module)
    return module


@pytest.fixture()
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record ``webbrowser.open`` URLs instead of launching a browser."""
    urls: list[str] = []
    monkeypatch.setattr(webbrowser, "open", urls.append)
    return urls


@pytest.fixture(autouse=True)
def _launcher_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the bare launcher away from the checkout's database and SPA."""
    monkeypatch.setenv("LOOM_DB_PATH", str(tmp_path / "loom.db"))
    monkeypatch.setenv("LOOM_WEBAPP_DIST", str(tmp_path / "webapp-dist"))


def _wait_for_urls(urls: list[str], timeout: float = _TIMER_WAIT_S) -> None:
    """Wait for the delayed browser-open timer to fire."""
    deadline = time.monotonic() + timeout
    while not urls and time.monotonic() < deadline:
        time.sleep(0.05)


def test_bare_loom_starts_serve_and_opens_browser(
    fake_uvicorn: _FakeUvicorn, opened: list[str]
) -> None:
    result = runner.invoke(app, [])

    assert result.exit_code == 0, result.output
    assert "Usage" not in result.output
    assert fake_uvicorn.calls == [
        {"application": fake_uvicorn.calls[0]["application"], "host": "127.0.0.1", "port": 8000}
    ]
    _wait_for_urls(opened)
    assert opened == ["http://127.0.0.1:8000/"]


def test_no_open_flag_and_env_disable_browser(
    fake_uvicorn: _FakeUvicorn, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    result = runner.invoke(app, ["serve", "--no-open", "--no-worker"])
    assert result.exit_code == 0, result.output

    monkeypatch.setenv("LOOM_OPEN_BROWSER", "0")
    result = runner.invoke(app, ["serve", "--no-worker"])
    assert result.exit_code == 0, result.output
    result = runner.invoke(app, [])  # bare `loom` honours the env opt-out too
    assert result.exit_code == 0, result.output

    monkeypatch.setenv("LOOM_OPEN_BROWSER", "1")
    result = runner.invoke(app, ["serve", "--no-open", "--no-worker"])
    assert result.exit_code == 0, result.output

    time.sleep(1.0)  # the timer would have fired by now
    assert opened == []


def test_serve_open_flag_and_env_enable_browser(
    fake_uvicorn: _FakeUvicorn, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    result = runner.invoke(app, ["serve", "--open", "--no-worker"])
    assert result.exit_code == 0, result.output
    _wait_for_urls(opened)
    assert opened == ["http://127.0.0.1:8000/"]

    opened.clear()
    monkeypatch.setenv("LOOM_OPEN_BROWSER", "1")
    result = runner.invoke(app, ["serve", "--no-worker"])
    assert result.exit_code == 0, result.output
    _wait_for_urls(opened)
    assert opened == ["http://127.0.0.1:8000/"]


def test_wildcard_bind_opens_the_loopback_url(
    fake_uvicorn: _FakeUvicorn, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # non-loopback binds need a real-looking secret (short/placeholder tokens are refused)
    monkeypatch.setenv("LOOM_API_TOKEN", "0123456789abcdef0123456789abcdef")
    result = runner.invoke(app, ["serve", "--host", "0.0.0.0", "--open", "--no-worker"])

    assert result.exit_code == 0, result.output
    _wait_for_urls(opened)
    assert opened == ["http://127.0.0.1:8000/"]


def test_browser_url_maps_wildcard_binds_to_loopback() -> None:
    assert _browser_url("0.0.0.0", 8000) == "http://127.0.0.1:8000/"
    assert _browser_url("::", 8080) == "http://127.0.0.1:8080/"
    assert _browser_url("127.0.0.1", 9000) == "http://127.0.0.1:9000/"


def test_serve_help_still_lists_subcommands() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0, result.output
    for command in ("serve", "doctor", "run", "update", "set-password"):
        assert command in result.output


def test_doctor_reports_missing_spa_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_WEBAPP_DIST", str(tmp_path / "missing-dist"))

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1, result.output
    assert "npm ci && npm run build" in result.output


def test_doctor_on_windows_prints_wsl2_instruction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1, result.output
    assert "WSL2" in result.output
    assert "Traceback" not in result.output


def test_serve_on_windows_prints_wsl2_instruction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    result = runner.invoke(app, ["serve"])

    assert result.exit_code == 1, result.output
    assert "WSL2" in result.output
    assert "Traceback" not in result.output


def test_update_on_windows_prints_wsl2_instruction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    result = runner.invoke(app, ["update"])

    assert result.exit_code == 1, result.output
    assert "WSL2" in result.output
    assert "Traceback" not in result.output


def test_check_webapp_reports_the_build_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_WEBAPP_DIST", str(tmp_path / "missing-dist"))

    check = doctor.check_webapp(LoomConfig())

    assert check.status == "fail"
    assert "npm ci && npm run build" in check.hint


def test_check_webapp_is_ok_with_a_built_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "index.html").write_text("<!doctype html>", encoding="utf-8")
    monkeypatch.setenv("LOOM_WEBAPP_DIST", str(tmp_path))

    assert doctor.check_webapp(LoomConfig()).status == "ok"


def test_check_sandbox_ok_on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/sandbox-exec")

    check = doctor.check_sandbox()

    assert check.status == "ok"
    assert "sandbox-exec" in check.detail


def test_check_sandbox_warns_without_bwrap_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)

    check = doctor.check_sandbox()

    assert check.status == "warn"
    assert "bubblewrap" in check.hint


def test_check_sandbox_fails_without_sandbox_exec_on_macos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)

    assert doctor.check_sandbox().status == "fail"


def test_check_sandbox_warns_on_an_unsupported_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "freebsd13")

    check = doctor.check_sandbox()

    assert check.status == "warn"
    assert "WSL2" in check.hint


def test_check_git_checkout_reports_origin_and_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def probe(argv: list[str]) -> tuple[bool, str]:
        if "remote" in argv:
            return True, "https://ghp_secret@github.com/example/loom.git"
        return True, "abc1234"

    monkeypatch.setattr(doctor, "_probe", probe)

    check = doctor.check_git_checkout(tmp_path)

    assert check.status == "ok"
    assert "https://github.com/example/loom.git" in check.detail
    assert "abc1234" in check.detail
    assert "ghp_secret" not in check.detail
    assert "ghp_secret" not in json.dumps(doctor.as_dict([check]))


def test_check_git_checkout_redacts_scp_like_userinfo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def probe(argv: list[str]) -> tuple[bool, str]:
        if "remote" in argv:
            return True, "git@github.com:example/loom.git"
        return True, "abc1234"

    monkeypatch.setattr(doctor, "_probe", probe)

    check = doctor.check_git_checkout(tmp_path)

    assert "github.com:example/loom.git" in check.detail
    assert "git@" not in check.detail


def test_check_git_checkout_redacts_all_userinfo_before_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def probe(argv: list[str]) -> tuple[bool, str]:
        if "remote" in argv:
            return True, "git@ghp_secret@github.com:example/loom.git"
        return True, "abc1234"

    monkeypatch.setattr(doctor, "_probe", probe)

    check = doctor.check_git_checkout(tmp_path)

    assert "github.com:example/loom.git" in check.detail
    assert "ghp_secret" not in check.detail


@pytest.mark.parametrize(
    "remote",
    [
        "/Volumes/Backup@2026/loom.git",
        "../repo@2",
        "~/repos/team@work/loom.git",
    ],
)
def test_check_git_checkout_keeps_local_paths_that_contain_an_at_sign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote: str
) -> None:
    def probe(argv: list[str]) -> tuple[bool, str]:
        if "remote" in argv:
            return True, remote
        return True, "abc1234"

    monkeypatch.setattr(doctor, "_probe", probe)

    check = doctor.check_git_checkout(tmp_path)

    # Only scp-like ``user@host:path`` carries userinfo; a path with ``@`` is a
    # plain filesystem path and must be reported verbatim.
    assert f"(origin: {remote})" in check.detail


def test_check_git_checkout_survives_a_malformed_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def probe(argv: list[str]) -> tuple[bool, str]:
        if "remote" in argv:
            return True, "https://ghp_secret@[::1"
        return True, "abc1234"

    monkeypatch.setattr(doctor, "_probe", probe)

    check = doctor.check_git_checkout(tmp_path)

    assert check.status == "ok"
    assert "unparseable remote" in check.detail
    assert "ghp_secret" not in check.detail


def test_check_git_checkout_without_origin_is_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(doctor, "_probe", lambda argv: (False, "error: no such remote 'origin'"))

    check = doctor.check_git_checkout(tmp_path)

    assert check.status == "warn"
    assert "origin" in check.detail
    assert check.hint


def test_check_git_checkout_with_a_broken_head_is_a_blocker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def probe(argv: list[str]) -> tuple[bool, str]:
        if "remote" in argv:
            return True, "git@github.com:example/loom.git"
        return False, "fatal: not a git repository"

    monkeypatch.setattr(doctor, "_probe", probe)

    check = doctor.check_git_checkout(tmp_path)

    assert check.status == "fail"
    assert check.hint


def test_check_git_checkout_falls_back_to_the_cwd_outside_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "site-packages" / "loom"
    package.mkdir(parents=True)
    (package / "doctor.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(doctor, "__file__", str(package / "doctor.py"))
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    check = doctor.check_git_checkout()

    assert check.status == "warn"
    assert str(workdir) in check.detail


def test_check_auth_warns_without_password_or_token(tmp_path: Path) -> None:
    config = LoomConfig(auth_file=str(tmp_path / "auth.json"))
    config.api_token = None

    check = doctor.check_auth(config)

    assert check.status == "warn"
    assert "loom set-password" in check.hint


def test_check_auth_is_ok_with_a_bearer_token(tmp_path: Path) -> None:
    config = LoomConfig(auth_file=str(tmp_path / "missing-auth.json"))
    config.api_token = "machine-token"

    check = doctor.check_auth(config)

    assert check.status == "ok"
    assert "machine-token" not in check.detail


def test_check_auth_is_ok_with_a_password_file(tmp_path: Path) -> None:
    auth_file = tmp_path / "auth.json"
    save_auth(auth_file, make_record("loom", "correct horse"))

    assert doctor.check_auth(LoomConfig(auth_file=str(auth_file))).status == "ok"


def test_check_auth_fails_closed_on_a_corrupt_file(tmp_path: Path) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text("{not json", encoding="utf-8")

    check = doctor.check_auth(LoomConfig(auth_file=str(auth_file)))

    assert check.status == "fail"
    assert "loom set-password" in check.hint
