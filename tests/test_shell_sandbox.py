"""The bash tool's platform-sandbox seam (LOOM_SHELL_SANDBOX).

A bare ShellTools (no SandboxPolicy) keeps the legacy unwrapped behaviour; the
server always supplies a policy, and then the command is wrapped by
sandbox-exec/bwrap when the host supports it. "require" fails closed, "auto"
falls back to the effect policy with a warning, "off" never wraps.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from loom.agent.tools.shell import SHELL_SANDBOX_ENV, ShellTools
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
