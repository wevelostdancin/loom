"""Security contracts for the code sandbox."""

from __future__ import annotations

from pathlib import Path

from loom.core.execution import ExecutionContext, execute
from loom.core.sandbox import SandboxPolicy


def _context(tmp_path: Path, *, read_root: Path | None = None) -> ExecutionContext:
    return ExecutionContext(
        SandboxPolicy(
            read_roots=(read_root,) if read_root is not None else (),
            workspace=tmp_path / "workspace",
        )
    )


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
