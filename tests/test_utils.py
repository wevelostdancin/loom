"""Tests for loom.core.utils."""

import logging
import os
import signal
import subprocess
from pathlib import Path

import pytest

import loom.core as core
from loom.core import utils
from loom.core.sandbox import SandboxPolicy


class _FakePopen:
    """Minimal Popen double with a scripted ``communicate``."""

    def __init__(self, *, returncode=0, stdout="", stderr="", timeout=False):
        self.pid = 4242
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._timeout = timeout
        self.communicate_calls = 0
        self.killed = False

    def communicate(self, timeout=None):
        self.communicate_calls += 1
        if self._timeout and self.communicate_calls == 1:
            raise subprocess.TimeoutExpired("cmd", timeout)
        return self._stdout, self._stderr

    def kill(self):
        self.killed = True


def _capture_run_subprocess(monkeypatch, result):
    """Replace ``_run_subprocess`` with a recorder returning ``result``."""
    calls = []

    def fake(argv, *, timeout_s, policy):
        calls.append({"argv": argv, "timeout_s": timeout_s, "policy": policy})
        return result

    monkeypatch.setattr(utils, "_run_subprocess", fake)
    return calls


def test_run_with_timeout_is_removed():
    assert not hasattr(utils, "run_with_timeout")
    assert not hasattr(core, "run_with_timeout")
    assert "run_with_timeout" not in core.__all__


class TestSanitizedEnv:
    def test_drops_secret_markers_and_keeps_ordinary_variables(self, monkeypatch):
        monkeypatch.setattr(
            utils.os,
            "environ",
            {
                "PATH": "/usr/bin",
                "API_KEY": "secret",
                "GITHUB_TOKEN": "secret",
                "AWS_SECRET_ACCESS_KEY": "secret",
                "DB_PASSWORD": "secret",
                "mixed_token_name": "secret",
                "NORMAL_VAR": "value",
            },
        )

        assert utils._sanitized_env() == {"PATH": "/usr/bin", "NORMAL_VAR": "value"}


class TestCleanupTempFile:
    def test_none_is_noop(self, monkeypatch):
        unlinked = []
        monkeypatch.setattr(utils.os, "unlink", unlinked.append)

        utils._cleanup_temp_file(None)

        assert unlinked == []

    def test_removes_existing_file(self, tmp_path):
        temp = tmp_path / "script.sh"
        temp.write_text("echo hi")

        utils._cleanup_temp_file(str(temp))

        assert not temp.exists()

    def test_oserror_logs_warning_without_raising(self, monkeypatch, caplog):
        def fail(path):
            raise OSError("permission denied")

        monkeypatch.setattr(utils.os, "unlink", fail)

        with caplog.at_level(logging.WARNING, logger="loom.core.utils"):
            utils._cleanup_temp_file("/missing/script.sh")

        assert "failed to remove temp script /missing/script.sh" in caplog.text


class TestSandboxEnv:
    def test_with_workspace_sets_home_and_tmpdir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(utils, "_sanitized_env", lambda: {"PATH": "/bin"})

        env = utils._sandbox_env(SandboxPolicy(workspace=tmp_path))

        assert env == {
            "PATH": "/bin",
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path / "tmp"),
        }

    def test_without_workspace_leaves_env_unchanged(self, monkeypatch):
        monkeypatch.setattr(utils, "_sanitized_env", lambda: {"PATH": "/bin"})

        assert utils._sandbox_env(SandboxPolicy()) == {"PATH": "/bin"}


class TestRunSubprocess:
    def test_no_sandbox_available_returns_126(self, monkeypatch):
        monkeypatch.setattr(utils, "sandbox_available", lambda policy: False)

        code, out, err, timed_out = utils._run_subprocess(
            ["echo", "hi"], timeout_s=1, policy=SandboxPolicy()
        )

        assert (code, out, timed_out) == (126, "", False)
        assert "no platform sandbox" in err

    def test_wrapped_command_none_returns_126(self, monkeypatch):
        monkeypatch.setattr(utils, "sandbox_available", lambda policy: True)
        monkeypatch.setattr(utils, "sandboxed_command", lambda argv, policy: None)

        code, out, err, timed_out = utils._run_subprocess(
            ["echo", "hi"], timeout_s=1, policy=SandboxPolicy()
        )

        assert (code, out, timed_out) == (126, "", False)
        assert "no platform sandbox" in err

    def test_wrapped_success_uses_wrapped_argv_and_sandbox_env(self, monkeypatch, tmp_path):
        monkeypatch.setattr(utils, "sandbox_available", lambda policy: True)
        monkeypatch.setattr(utils, "sandboxed_command", lambda argv, policy: ["bwrap", *argv])
        monkeypatch.setattr(utils, "_sandbox_env", lambda policy: {"PATH": "/bin"})
        calls = []

        def fake_popen(argv, **kwargs):
            calls.append((argv, kwargs))
            return _FakePopen(stdout="ok\n")

        monkeypatch.setattr(utils.subprocess, "Popen", fake_popen)

        result = utils._run_subprocess(
            ["echo", "hi"], timeout_s=2, policy=SandboxPolicy(workspace=tmp_path)
        )

        assert result == (0, "ok\n", "", False)
        argv, kwargs = calls[0]
        assert argv == ["bwrap", "echo", "hi"]
        assert kwargs["cwd"] == str(tmp_path)
        assert kwargs["env"] == {"PATH": "/bin"}
        assert kwargs["start_new_session"] is True

    def test_legacy_mode_uses_cwd_and_sanitized_env(self, monkeypatch):
        monkeypatch.setattr(utils, "_sanitized_env", lambda: {"PATH": "/bin"})
        calls = []

        def fake_popen(argv, **kwargs):
            calls.append((argv, kwargs))
            return _FakePopen(stdout="legacy\n")

        monkeypatch.setattr(utils.subprocess, "Popen", fake_popen)

        result = utils._run_subprocess(["echo", "hi"], timeout_s=2, policy=None)

        assert result == (0, "legacy\n", "", False)
        argv, kwargs = calls[0]
        assert argv == ["echo", "hi"]
        assert kwargs["cwd"] == os.getcwd()
        assert kwargs["env"] == {"PATH": "/bin"}

    def test_nonzero_returncode_is_returned(self, monkeypatch):
        monkeypatch.setattr(utils.subprocess, "Popen", lambda *a, **k: _FakePopen(returncode=3))

        assert utils._run_subprocess(["false"], timeout_s=1, policy=None)[0] == 3

    def test_file_not_found_returns_127(self, monkeypatch):
        def fail(argv, **kwargs):
            raise FileNotFoundError("no such binary")

        monkeypatch.setattr(utils.subprocess, "Popen", fail)

        code, out, err, timed_out = utils._run_subprocess(["missing"], timeout_s=1, policy=None)

        assert (code, out, timed_out) == (127, "", False)
        assert "no such binary" in err

    def test_timeout_kills_process_group(self, monkeypatch):
        fake = _FakePopen(timeout=True, stdout="partial", stderr="oops")
        monkeypatch.setattr(utils.subprocess, "Popen", lambda *a, **k: fake)
        monkeypatch.setattr(utils.os, "getpgid", lambda pid: 999)
        signals = []
        monkeypatch.setattr(utils.os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))

        result = utils._run_subprocess(["sleep", "10"], timeout_s=0.1, policy=None)

        assert result == (-1, "partial", "oops", True)
        assert signals == [(999, signal.SIGKILL)]
        assert fake.killed is False

    def test_timeout_killpg_falls_back_to_process_kill(self, monkeypatch):
        fake = _FakePopen(timeout=True)
        monkeypatch.setattr(utils.subprocess, "Popen", lambda *a, **k: fake)
        monkeypatch.setattr(utils.os, "getpgid", lambda pid: 999)

        def fail(pgid, sig):
            raise ProcessLookupError("group gone")

        monkeypatch.setattr(utils.os, "killpg", fail)

        code, _out, _err, timed_out = utils._run_subprocess(
            ["sleep", "10"], timeout_s=0.1, policy=None
        )

        assert (code, timed_out) == (-1, True)
        assert fake.killed is True


class TestRunRCode:
    def test_disabled_policy_returns_error(self, monkeypatch):
        calls = _capture_run_subprocess(monkeypatch, (0, "", "", False))

        result = utils.run_r_code("1+1", policy=SandboxPolicy(allow_shell=False))

        assert result.startswith("Error running R code: execution is disabled")
        assert calls == []

    def test_success_writes_and_cleans_r_file(self, monkeypatch, tmp_path):
        calls = _capture_run_subprocess(monkeypatch, (0, "result\n", "", False))
        workspace = tmp_path / "workspace"

        result = utils.run_r_code(
            "cat('hi')",
            timeout_s=3,
            policy=SandboxPolicy(workspace=workspace, allow_shell=True),
        )

        assert result == "result\n"
        assert workspace.is_dir()
        assert calls[0]["argv"][0] == "Rscript"
        r_file = Path(calls[0]["argv"][1])
        assert r_file.suffix == ".R"
        assert not r_file.exists()

    def test_timeout_returns_error(self, monkeypatch):
        _capture_run_subprocess(monkeypatch, (-1, "", "", True))

        assert "timed out after 1 seconds" in utils.run_r_code("Sys.sleep(10)", timeout_s=1)

    def test_nonzero_exit_returns_stderr(self, monkeypatch):
        _capture_run_subprocess(monkeypatch, (2, "out", "syntax error", False))

        assert utils.run_r_code("bad(") == "Error running R code:\nsyntax error"

    def test_exception_is_reported_and_temp_file_cleaned(self, monkeypatch, tmp_path):
        cleaned = []
        real_cleanup = utils._cleanup_temp_file

        def spy(path):
            cleaned.append(path)
            real_cleanup(path)

        monkeypatch.setattr(utils, "_cleanup_temp_file", spy)

        def fail(argv, *, timeout_s, policy):
            assert Path(argv[1]).exists()
            raise RuntimeError("kaboom")

        monkeypatch.setattr(utils, "_run_subprocess", fail)

        result = utils.run_r_code("x", policy=SandboxPolicy(workspace=tmp_path, allow_shell=True))

        assert result == "Error running R code: kaboom"
        assert len(cleaned) == 1
        assert not Path(cleaned[0]).exists()


class TestRunBashScript:
    def test_disabled_policy_returns_error(self, monkeypatch):
        calls = _capture_run_subprocess(monkeypatch, (0, "", "", False))

        result = utils.run_bash_script("echo hi", policy=SandboxPolicy(allow_shell=False))

        assert result.startswith("Error running Bash script: execution is disabled")
        assert calls == []

    def test_empty_script_returns_error(self, monkeypatch):
        calls = _capture_run_subprocess(monkeypatch, (0, "", "", False))

        assert utils.run_bash_script("  \n  ") == "Error: Empty script"
        assert calls == []

    def test_prepends_shebang_and_set_e_and_chmods(self, monkeypatch, tmp_path):
        seen = {}

        def fake(argv, *, timeout_s, policy):
            path = Path(argv[0])
            seen["content"] = path.read_text()
            seen["mode"] = path.stat().st_mode & 0o777
            return (0, "ok", "", False)

        monkeypatch.setattr(utils, "_run_subprocess", fake)

        result = utils.run_bash_script(
            "  echo hi  ", policy=SandboxPolicy(workspace=tmp_path, allow_shell=True)
        )

        assert result == "ok"
        assert seen["content"] == "#!/bin/bash\nset -e\necho hi"
        assert seen["mode"] == 0o755

    def test_existing_shebang_and_set_e_are_preserved(self, monkeypatch, tmp_path):
        script = "#!/bin/bash\nset -e\necho hi"
        seen = {}

        def fake(argv, *, timeout_s, policy):
            seen["content"] = Path(argv[0]).read_text()
            return (0, "", "", False)

        monkeypatch.setattr(utils, "_run_subprocess", fake)

        utils.run_bash_script(script, policy=SandboxPolicy(workspace=tmp_path, allow_shell=True))

        assert seen["content"] == script

    def test_set_e_substring_in_argument_is_not_counted(self, monkeypatch, tmp_path):
        seen = {}

        def fake(argv, *, timeout_s, policy):
            seen["content"] = Path(argv[0]).read_text()
            return (0, "", "", False)

        monkeypatch.setattr(utils, "_run_subprocess", fake)

        utils.run_bash_script(
            "echo 'set -e'",
            policy=SandboxPolicy(workspace=tmp_path, allow_shell=True),
        )

        assert seen["content"] == "#!/bin/bash\nset -e\necho 'set -e'"

    def test_timeout_returns_error(self, monkeypatch):
        _capture_run_subprocess(monkeypatch, (-1, "", "", True))

        assert "timed out after 2 seconds" in utils.run_bash_script("echo hi", timeout_s=2)

    def test_nonzero_exit_returns_stderr(self, monkeypatch):
        _capture_run_subprocess(monkeypatch, (7, "", "boom", False))

        assert utils.run_bash_script("echo hi") == (
            "Error running Bash script (exit code 7):\nboom"
        )

    def test_exception_is_reported_and_temp_file_cleaned(self, monkeypatch, tmp_path):
        cleaned = []
        real_cleanup = utils._cleanup_temp_file

        def spy(path):
            cleaned.append(path)
            real_cleanup(path)

        monkeypatch.setattr(utils, "_cleanup_temp_file", spy)

        def fail(argv, *, timeout_s, policy):
            assert Path(argv[0]).exists()
            raise RuntimeError("kaboom")

        monkeypatch.setattr(utils, "_run_subprocess", fail)

        result = utils.run_bash_script(
            "echo hi", policy=SandboxPolicy(workspace=tmp_path, allow_shell=True)
        )

        assert result == "Error running Bash script: kaboom"
        assert len(cleaned) == 1
        assert not Path(cleaned[0]).exists()


class TestCleanCodeContent:
    @pytest.mark.parametrize("marker", ["#!R", "# R code", "# R script"])
    def test_r_markers_stripped(self, marker):
        assert utils.clean_code_content(f"{marker}\n1+1", "r") == "1+1"

    @pytest.mark.parametrize("marker", ["#!BASH", "# Bash script"])
    def test_bash_markers_stripped(self, marker):
        assert utils.clean_code_content(f"{marker}\necho hi", "bash") == "echo hi"

    def test_cli_marker_stripped(self):
        assert utils.clean_code_content("#!CLI\nls -la", "bash") == "ls -la"

    def test_unknown_language_or_no_marker_unchanged(self):
        assert utils.clean_code_content("print('hi')", "python") == "print('hi')"
        assert utils.clean_code_content("#!R\n1+1", "python") == "#!R\n1+1"
        assert utils.clean_code_content("echo hi", "bash") == "echo hi"


class TestDetectCodeLanguageAndTool:
    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            ("#!R\nlibrary(ggplot2)", ("r", "R REPL")),
            ("# R code\nlibrary(ggplot2)", ("r", "R REPL")),
            ("#!BASH\necho 'hello'", ("bash", "Bash Script")),
            ("# Bash script\necho 'hello'", ("bash", "Bash Script")),
            ("#!CLI\nls -la", ("bash", "CLI Command")),
            ("print('hi')", ("python", "Python REPL")),
        ],
    )
    def test_marker_detection(self, code, expected):
        assert utils.detect_code_language_and_tool(code) == expected
