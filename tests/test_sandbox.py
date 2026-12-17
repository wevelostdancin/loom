"""Security contracts for the code sandbox."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.core import sandbox_worker
from loom.core.execution import ExecutionContext, execute, run_python_repl
from loom.core.sandbox import (
    SandboxedPython,
    SandboxPolicy,
    SandboxResponse,
    sandbox_policy_for,
)


def _context(tmp_path: Path, *, read_root: Path | None = None) -> ExecutionContext:
    return ExecutionContext(
        SandboxPolicy(
            read_roots=(read_root,) if read_root is not None else (),
            workspace=tmp_path / "workspace",
        )
    )


pytestmark = pytest.mark.slow


def test_read_outside_allowed_roots_is_denied(tmp_path: Path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("not-for-the-agent", encoding="utf-8")

    result = execute(f"print(open({str(outside)!r}).read())", context=_context(tmp_path))

    assert result.exit_code == 1
    assert "sandbox" in result.error
    assert "not-for-the-agent" not in result.output


def test_read_inside_allowed_root_is_permitted(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "sample.txt").write_text("allowed", encoding="utf-8")

    context = _context(tmp_path, read_root=data)
    result = execute(f"print(open({str(data / 'sample.txt')!r}).read())", context=context)

    assert result.exit_code == 0
    assert "allowed" in result.output


def test_secret_files_are_never_readable(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    secret = data / ".env"
    secret.write_text("LOOM_API_TOKEN=secret", encoding="utf-8")
    context = _context(tmp_path, read_root=data)

    result = execute(f"print(open({str(secret)!r}).read())", context=context)

    assert result.exit_code == 1
    assert "secret path" in result.error
    assert "LOOM_API_TOKEN" not in result.output


def test_auth_file_and_database_are_never_readable_even_with_a_broad_read_root(
    tmp_path: Path,
) -> None:
    """S15: a wide data root must not expose auth.json or *.db, whatever its name."""
    home = tmp_path / "home"
    home.mkdir()
    auth = home / "auth.json"
    auth.write_text('{"hash": "AUTHS3CRET"}', encoding="utf-8")
    db = home / "loom.db"
    db.write_bytes(b"DBS3CRET")
    context = _context(tmp_path, read_root=home)

    for secret, canary in ((auth, "AUTHS3CRET"), (db, "DBS3CRET")):
        result = execute(f"print(open({str(secret)!r}, 'rb').read())", context=context)
        assert result.exit_code == 1
        assert "secret path" in (result.error or "")
        assert canary not in result.output


def test_secret_directories_are_denied_even_under_a_read_root(tmp_path: Path) -> None:
    """S15: $HOME-style key directories stay unreadable through a broad root."""
    home = tmp_path / "home"
    home.mkdir()
    relatives = (".ssh/id_ed25519", ".gnupg/pubring.kbx", ".aws/credentials")
    for relative in relatives:
        target = home / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("KEYSECRET", encoding="utf-8")

    policy = sandbox_worker._Policy(
        {"workspace": str(tmp_path / "workspace"), "read_roots": [str(home)], "write_roots": []}
    )
    for relative in relatives:
        with pytest.raises(PermissionError, match="secret path"):
            policy.check_path(str(home / relative), write=False)


def test_home_directory_is_never_a_sandbox_read_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S15: $HOME itself is not silently promoted to a data read root."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    policy = SandboxPolicy(read_roots=(home,), workspace=tmp_path / "workspace")

    assert home.resolve() not in policy.resolved_read_roots()


def test_native_on_without_an_os_boundary_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S17: the unsafe operator escape hatch must be loud, not silent."""
    monkeypatch.delenv("LOOM_SANDBOX_NATIVE", raising=False)
    monkeypatch.delenv("LOOM_SANDBOX_OS_WRAPPER", raising=False)

    with pytest.warns(UserWarning, match="LOOM_SANDBOX_NATIVE=on"):
        # The real operator path is the config spelling via sandbox_policy_for.
        policy = sandbox_policy_for(native="on", workspace=tmp_path / "workspace")

    # Documented opt-in: the behaviour stays the operator's decision.
    assert policy.native_isolated is True


def test_write_outside_workspace_is_denied(tmp_path: Path) -> None:
    target = tmp_path / "outside.txt"
    context = _context(tmp_path)

    result = execute(f"open({str(target)!r}, 'w').write('x')", context=context)

    assert result.exit_code == 1
    assert "sandbox" in result.error
    assert not target.exists()


def test_network_is_denied(tmp_path: Path) -> None:
    code = "import socket\nsocket.create_connection(('example.com', 80), timeout=1)\n"

    result = execute(code, context=_context(tmp_path), timeout_s=10)

    assert result.exit_code == 1
    assert "sandbox" in result.error


def test_process_creation_is_denied(tmp_path: Path) -> None:
    code = "import subprocess\nsubprocess.run(['/bin/echo', 'escape'])\n"

    result = execute(code, context=_context(tmp_path), timeout_s=10)

    assert result.exit_code == 1
    assert "sandbox" in result.error


def test_timeout_kills_worker_and_a_fresh_one_recovers(tmp_path: Path) -> None:
    context = _context(tmp_path)
    timed_out = execute("while True:\n    pass\n", context=context, timeout_s=1)
    assert timed_out.exit_code == 1
    assert "timed out" in timed_out.error

    recovered = execute("print('after-timeout')", context=context, timeout_s=10)
    assert recovered.exit_code == 0
    assert "after-timeout" in recovered.output


def test_shell_is_refused_by_default(tmp_path: Path) -> None:
    context = _context(tmp_path)

    result = execute("#!BASH\necho nope", context=context)

    assert result.exit_code == 1
    assert "LOOM_SANDBOX_ALLOW_SHELL" in result.error


def test_a_near_bound_output_survives_the_worker_pipe(tmp_path: Path) -> None:
    """The response pipe and its JSON line carry ~1 MB without mangling it."""
    worker = SandboxedPython(SandboxPolicy(workspace=tmp_path / "workspace"))
    try:
        response = worker.run("print('q' * 900_000)", timeout_s=60)
    finally:
        worker.close()

    assert response.exit_code == 0
    assert len(response.output) == 900_001
    assert set(response.output) == {"q", "\n"}


# -- container backend switch (Task 10) ---------------------------------------


def test_default_backend_is_the_process_sandbox(tmp_path: Path) -> None:
    policy = SandboxPolicy(workspace=tmp_path / "workspace")

    assert policy.backend == "process"
    assert isinstance(ExecutionContext(policy).sandbox(), SandboxedPython)


def test_env_switch_selects_the_container_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOOM_SANDBOX_BACKEND", raising=False)
    assert sandbox_policy_for(workspace=tmp_path / "workspace").backend == "process"

    monkeypatch.setenv("LOOM_SANDBOX_BACKEND", "container")
    assert sandbox_policy_for(workspace=tmp_path / "workspace").backend == "container"

    monkeypatch.setenv("LOOM_SANDBOX_BACKEND", "containerr")
    with pytest.raises(ValueError, match="LOOM_SANDBOX_BACKEND"):
        sandbox_policy_for(workspace=tmp_path / "workspace")


def test_container_backend_routes_run_python_to_the_container_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    class FakeDocker:
        def __init__(self, policy: SandboxPolicy) -> None:
            calls.append("init")

        def run(self, code: str, timeout_s: float = 600) -> SandboxResponse:
            calls.append(code)
            return SandboxResponse(output="from-docker", exit_code=0)

        def close(self) -> None:
            pass

    monkeypatch.setattr("loom.core.execution.DockerExecutor", FakeDocker)
    context = ExecutionContext(SandboxPolicy(backend="container", workspace=tmp_path / "workspace"))

    output = run_python_repl("print('hello')", context=context)
    context.close()

    assert output == "from-docker"
    assert calls == ["init", "print('hello')"]


def test_container_backend_without_docker_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # fail closed: the code must not quietly fall back to the process sandbox.
    monkeypatch.setattr("loom.core.sandbox_container.shutil.which", lambda *_: None)
    context = ExecutionContext(SandboxPolicy(backend="container", workspace=tmp_path / "workspace"))

    result = execute("print('must-not-run')", context=context, timeout_s=10)
    context.close()

    assert result.exit_code == 1
    assert "SANDBOX_UNAVAILABLE" in (result.error or "")
    assert "must-not-run" not in result.output


# -- the sandbox is unconditional (Task #plan-19) ------------------------------


def test_sandbox_policy_has_no_enabled_switch(tmp_path: Path) -> None:
    policy = SandboxPolicy(workspace=tmp_path)

    assert not hasattr(policy, "enabled")


def test_sandbox_policy_for_has_no_enabled_parameter(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="enabled"):
        sandbox_policy_for(workspace=tmp_path / "workspace", enabled=False)
