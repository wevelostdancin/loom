"""The OS-level wrapper around the Python worker (opt-in, probed)."""

from __future__ import annotations

from pathlib import Path

import loom.core.sandbox as sandbox
from loom.core.sandbox import SandboxPolicy, worker_command


def _policy() -> SandboxPolicy:
    return SandboxPolicy(workspace=Path("/tmp/loom-worker-test"))


def test_the_wrapper_is_opt_in(monkeypatch) -> None:
    """A silent default change would break hosts where the profile cannot run."""
    monkeypatch.delenv("LOOM_SANDBOX_OS_WRAPPER", raising=False)
    monkeypatch.setattr(sandbox, "sandbox_available", lambda policy: True)

    assert worker_command(["python"], _policy()) == ["python"]


def test_the_worker_is_wrapped_when_enabled_and_the_probe_passes(monkeypatch) -> None:
    monkeypatch.setenv("LOOM_SANDBOX_OS_WRAPPER", "1")
    monkeypatch.setattr(
        sandbox, "sandboxed_command", lambda argv, policy: ["sandbox-exec", "-p", "x", *argv]
    )
    monkeypatch.setattr(sandbox, "sandbox_available", lambda policy: True)

    wrapped = worker_command(["python", "-I", "worker.py"], _policy())

    assert wrapped == ["sandbox-exec", "-p", "x", "python", "-I", "worker.py"]


def test_the_worker_falls_back_when_the_probe_fails(monkeypatch) -> None:
    """Nested sandboxes and bwrap without user namespaces must still start."""
    monkeypatch.setenv("LOOM_SANDBOX_OS_WRAPPER", "1")
    monkeypatch.setattr(
        sandbox, "sandboxed_command", lambda argv, policy: ["sandbox-exec", "-p", "x", *argv]
    )
    monkeypatch.setattr(sandbox, "sandbox_available", lambda policy: False)

    assert worker_command(["python"], _policy()) == ["python"]


def test_a_host_without_any_wrapper_keeps_the_plain_worker(monkeypatch) -> None:
    monkeypatch.setenv("LOOM_SANDBOX_OS_WRAPPER", "1")
    monkeypatch.setattr(sandbox, "sandboxed_command", lambda argv, policy: None)

    assert worker_command(["python"], _policy()) == ["python"]
