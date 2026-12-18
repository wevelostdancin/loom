"""The bash tool's platform-sandbox seam (LOOM_SHELL_SANDBOX).

A bare ShellTools (no SandboxPolicy) keeps the legacy unwrapped behaviour; the
server always supplies a policy, and then the command is wrapped by
sandbox-exec/bwrap when the host supports it. "require" fails closed, "auto"
falls back to the effect policy with a warning, "off" never wraps.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from loom.agent.tools.environments import environment_process_env
from loom.agent.tools.shell import SHELL_SANDBOX_ENV, ShellTools, sandbox_env
from loom.core.sandbox import SandboxPolicy


def _policy(workspace: Path) -> SandboxPolicy:
    return SandboxPolicy(workspace=workspace, read_roots=(workspace,))


def _run(shell: ShellTools, command: str = "echo hi") -> Any:
    return shell.run({"command": command, "cwd": None, "timeout": 30})


def test_a_bare_shell_tools_keeps_the_legacy_unwrapped_command(tmp_path: Path) -> None:
    """Direct callers and the test suite must not depend on a host sandbox."""
    result = _run(ShellTools(workspace=tmp_path))

    assert result.ok
    assert result.data["sandboxed"] is False


def test_require_mode_fails_closed_without_a_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("loom.agent.tools.shell.sandbox_available", lambda policy: False)
    shell = ShellTools(workspace=tmp_path, policy=_policy(tmp_path), sandbox_mode="require")

    result = _run(shell)

    assert result.ok is False
    assert "sandbox" in (result.error or "").lower()
    assert result.data["sandboxed"] is False


def test_auto_mode_falls_back_to_the_policy_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("loom.agent.tools.shell.sandbox_available", lambda policy: False)
    shell = ShellTools(workspace=tmp_path, policy=_policy(tmp_path), sandbox_mode="auto")

    result = _run(shell)

    assert result.ok
    assert result.data["sandboxed"] is False


def test_a_wrapped_command_reports_sandboxed_and_gets_a_private_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("loom.agent.tools.shell.sandbox_available", lambda policy: True)
    monkeypatch.setattr(
        "loom.agent.tools.shell.sandboxed_command",
        lambda argv, policy: list(argv),
    )
    shell = ShellTools(workspace=tmp_path, policy=_policy(tmp_path), sandbox_mode="auto")

    result = _run(shell, "echo $HOME")

    assert result.ok
    assert result.data["sandboxed"] is True
    assert result.output.strip() == str(tmp_path.resolve())


def test_off_mode_never_wraps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("loom.agent.tools.shell.sandbox_available", lambda policy: True)
    shell = ShellTools(workspace=tmp_path, policy=_policy(tmp_path), sandbox_mode="off")

    result = _run(shell)

    assert result.ok
    assert result.data["sandboxed"] is False


def test_background_jobs_receive_the_wrapped_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    class _Job:
        job_id = "job-1"

    def fake_start(**kwargs: Any) -> _Job:
        captured.update(kwargs)
        return _Job()

    monkeypatch.setattr("loom.agent.tools.shell.sandbox_available", lambda policy: True)
    monkeypatch.setattr(
        "loom.agent.tools.shell.sandboxed_command",
        lambda argv, policy: ["sandbox-exec", *argv],
    )
    shell = ShellTools(workspace=tmp_path, policy=_policy(tmp_path), sandbox_mode="auto")
    monkeypatch.setattr(shell._jobs, "start", fake_start)

    result = shell.run({"command": "sleep 1", "cwd": None, "timeout": 30, "background": True})

    assert result.ok
    assert captured["argv"] == ["sandbox-exec", "bash", "-c", "sleep 1"]
    assert captured["env"]["HOME"] == str(tmp_path.resolve())


def test_an_unknown_mode_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=SHELL_SANDBOX_ENV):
        ShellTools(workspace=tmp_path, policy=_policy(tmp_path), sandbox_mode="sometimes")


# -- S1: the agent's env is an allowlist, never the server's env ---------------

_CANARY_SECRET_ENV: dict[str, str] = {
    "LOOM_TEST_API_KEY": "CANARY-S1-LOOM-TEST",
    "OPENAI_API_KEY": "CANARY-S1-OPENAI",
    "ANTHROPIC_API_KEY": "CANARY-S1-ANTHROPIC",
    "LOOM_API_TOKEN": "CANARY-S1-API-TOKEN",
    "LOOM_UPDATER_TOKEN": "CANARY-S1-UPDATER",
    "LOOM_CUSTOM_API_KEY": "CANARY-S1-CUSTOM",
    "DB_PASSWORD": "CANARY-S1-PASSWORD",
    "AWS_SECRET_ACCESS_KEY": "CANARY-S1-SECRET",
    "LOOM_AUTH_FILE": "/CANARY-S1/auth.json",
}


def _plant_canaries(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in _CANARY_SECRET_ENV.items():
        monkeypatch.setenv(name, value)


def test_sandbox_env_is_a_secret_free_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1: sandbox_env keeps safe variables and drops every secret-looking name."""
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    _plant_canaries(monkeypatch)

    env = sandbox_env(tmp_path)

    for name in _CANARY_SECRET_ENV:
        assert name not in env, name
    assert env["PATH"] == os.environ["PATH"]
    assert env["HOME"] == str(tmp_path)
    assert env["TMPDIR"] == str(tmp_path / "tmp")
    assert env["LANG"] == "en_US.UTF-8"
    assert env["MPLBACKEND"] == "Agg"
    assert env["PYTHONNOUSERSITE"] == "1"


def test_bare_bash_does_not_expose_canary_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1: even an unwrapped bash must not print the server's secrets."""
    _plant_canaries(monkeypatch)

    result = _run(
        ShellTools(workspace=tmp_path),
        'printf "%s|%s|%s" "$LOOM_TEST_API_KEY" "$OPENAI_API_KEY" "$LOOM_API_TOKEN"',
    )

    assert result.ok
    assert result.output == "||"


def test_wrapped_bash_does_not_expose_canary_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1: the wrapped (sandboxed) path uses the same secret-free allowlist."""
    _plant_canaries(monkeypatch)
    monkeypatch.setattr("loom.agent.tools.shell.sandbox_available", lambda policy: True)
    monkeypatch.setattr(
        "loom.agent.tools.shell.sandboxed_command",
        lambda argv, policy: list(argv),
    )
    shell = ShellTools(workspace=tmp_path, policy=_policy(tmp_path), sandbox_mode="auto")

    result = _run(shell, 'printf "%s|%s" "$OPENAI_API_KEY" "$LOOM_UPDATER_TOKEN"')

    assert result.ok
    assert result.data["sandboxed"] is True
    assert result.output == "|"


def test_environment_process_env_without_a_base_does_not_inherit_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1: env=<name> must not reintroduce the server's secrets via a None base."""
    monkeypatch.setenv("OPENAI_API_KEY", "CANARY-S1-OPENAI")
    monkeypatch.setenv("LOOM_TEST_API_KEY", "CANARY-S1-LOOM-TEST")
    env_dir = tmp_path / "env-test"
    (env_dir / "bin").mkdir(parents=True)

    values = environment_process_env(env_dir)

    assert "OPENAI_API_KEY" not in values
    assert "LOOM_TEST_API_KEY" not in values
    assert values["CONDA_PREFIX"] == str(env_dir)
