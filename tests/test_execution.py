"""Tests for loom.core.execution.execute() and its helpers."""

import shutil

import pytest

from loom.core import execution as execution_module
from loom.core.execution import (
    MAX_OUTPUT_CHARS,
    ExecutionContext,
    _is_error,
    execute,
    run_python_repl,
)
from loom.core.sandbox import SandboxPolicy, SandboxResponse, SandboxStartError, sandbox_available

pytestmark = pytest.mark.slow


class _FakeSandbox:
    """Test double for a started worker: records calls, never spawns a process."""

    def __init__(
        self, *, output: str = "ok", plots: list[str] | None = None, calls: list | None = None
    ):
        self.output = output
        self.plots = plots or []
        self.calls = calls if calls is not None else []
        self.closed = False

    def run(self, code: str, timeout_s: float = 600) -> SandboxResponse:
        self.calls.append((code, timeout_s))
        return SandboxResponse(output=self.output, plots=list(self.plots))

    def close(self) -> None:
        self.closed = True


class TestNoInProcessPath:
    """The sandbox is mandatory: the old LOOM_SANDBOX=0 path is gone."""

    def test_legacy_in_process_helpers_are_gone(self):
        for name in (
            "_EXEC_LOCK",
            "_EXEC_LOCK_TIMEOUT_S",
            "_current_context",
            "_CappedStdout",
            "_capture_matplotlib_plots",
            "_apply_matplotlib_patches",
            "make_execute_fn",
        ):
            assert not hasattr(execution_module, name), name

    def test_run_python_repl_always_routes_through_a_sandbox(self, monkeypatch):
        fake = _FakeSandbox(output="from-worker")
        context = ExecutionContext()
        monkeypatch.setattr(context, "sandbox", lambda: fake)

        assert run_python_repl("print('x')", context=context) == "from-worker"
        assert fake.calls == [("print('x')", 600)]

    def test_run_python_repl_without_context_creates_a_one_shot_context(self, monkeypatch):
        fake = _FakeSandbox(output="one-shot")
        monkeypatch.setattr(ExecutionContext, "sandbox", lambda self: fake)

        assert run_python_repl("print(1)") == "one-shot"
        assert fake.calls == [("print(1)", 600)]

    def test_sandbox_start_error_is_reported(self, monkeypatch):
        def refuse_start():
            raise SandboxStartError("docker missing")

        context = ExecutionContext()
        monkeypatch.setattr(context, "sandbox", refuse_start)

        assert run_python_repl("print(1)", context=context) == (
            "Error: sandbox unavailable: docker missing"
        )

    def test_worker_duplicate_plots_are_not_appended_twice(self, monkeypatch):
        plot = "data:image/png;base64,AAAA"
        context = ExecutionContext()
        context.plots.append(plot)
        fake = _FakeSandbox(output="ok", plots=[plot, plot])
        monkeypatch.setattr(context, "sandbox", lambda: fake)

        assert run_python_repl("plot()", context=context) == "ok"
        assert context.plots == [plot]


class TestExecutionState:
    def test_bind_interpreter_matching_target_sets_label(self, tmp_path):
        interpreter = tmp_path / "python"
        context = ExecutionContext(interpreter=interpreter)

        assert context.bind_interpreter(interpreter, label="my-env") is None
        assert context.interpreter == interpreter.resolve()
        assert context.env_label == "my-env"

    def test_bind_interpreter_matching_target_without_label_keeps_state(self, tmp_path):
        interpreter = tmp_path / "python"
        context = ExecutionContext(interpreter=interpreter)

        assert context.bind_interpreter(interpreter) is None
        assert context.interpreter == interpreter.resolve()
        assert context.env_label is None

    def test_bind_interpreter_sets_a_new_target_before_start(self, tmp_path):
        interpreter = tmp_path / "other-python"
        context = ExecutionContext()

        assert context.bind_interpreter(interpreter, label="new-env") is None
        assert context.interpreter == interpreter.resolve()
        assert context.env_label == "new-env"

    def test_bind_interpreter_refuses_after_the_worker_started(self, tmp_path):
        context = ExecutionContext(interpreter=tmp_path / "old-python")
        fake = _FakeSandbox()
        context._sandbox = fake

        error = context.bind_interpreter(tmp_path / "new-python", label="new-env")

        assert error is not None
        assert "already runs on" in error
        assert str(tmp_path / "old-python") in error
        assert "new-env" in error
        assert context.interpreter == (tmp_path / "old-python").resolve()
        assert context._sandbox is fake

    def test_bind_interpreter_error_names_the_current_environment_label(self, tmp_path):
        context = ExecutionContext(interpreter=tmp_path / "old-python")
        context.env_label = "old-env"
        context._sandbox = _FakeSandbox()

        error = context.bind_interpreter(tmp_path / "new-python", label="new-env")

        assert error is not None
        assert "old-env" in error
        assert "new-env" in error

    def test_bind_interpreter_refuses_the_container_backend(self, tmp_path):
        context = ExecutionContext(SandboxPolicy(backend="container"))

        error = context.bind_interpreter(tmp_path / "python", label="env")

        assert error is not None
        assert "container" in error
        assert context.interpreter is None

    def test_bind_interpreter_can_clear_the_interpreter(self, tmp_path):
        context = ExecutionContext(interpreter=tmp_path / "python")

        assert context.bind_interpreter(None) is None
        assert context.interpreter is None

    def test_set_sandbox_policy_closes_an_existing_worker(self):
        context = ExecutionContext()
        fake = _FakeSandbox()
        context._sandbox = fake
        policy = SandboxPolicy(memory_mb=128)

        context.set_sandbox_policy(policy)

        assert fake.closed is True
        assert context._sandbox is None
        assert context.sandbox_policy is policy

    def test_set_sandbox_policy_before_a_worker_starts(self):
        context = ExecutionContext()
        policy = SandboxPolicy(memory_mb=128)

        context.set_sandbox_policy(policy)

        assert context._sandbox is None
        assert context.sandbox_policy is policy


class TestDispatch:
    def test_r_code_is_dispatched_to_run_r_code(self, monkeypatch):
        calls: list = []

        def fake_run_r_code(code, *, timeout_s=None, policy=None):
            calls.append((code, timeout_s, policy))
            return "r-output"

        monkeypatch.setattr("loom.core.execution.run_r_code", fake_run_r_code)
        context = ExecutionContext()

        result = execute("#!R\nprint('x')", timeout_s=7, context=context)

        assert "r-output" in result.output
        assert calls == [("print('x')", 7, context.sandbox_policy)]

    def test_bash_allowed_by_policy_uses_the_sandbox(self, monkeypatch, tmp_path):
        policy = SandboxPolicy(workspace=tmp_path, allow_shell=True)
        monkeypatch.setattr(
            "loom.core.utils._run_subprocess",
            lambda argv, *, timeout_s, policy: (0, "allowed-output", "", False),
        )

        result = execute("#!BASH\necho hi", context=ExecutionContext(policy))

        assert result.exit_code == 0
        assert "allowed-output" in result.output

    def test_is_error_heuristic(self):
        assert _is_error("Error: boom") is True
        assert _is_error("ERROR: boom") is True
        assert _is_error("Code execution timed out") is True
        assert _is_error("plain output") is False

    def test_poisoned_context_is_reset_before_reuse(self, monkeypatch):
        context = ExecutionContext()
        context.namespace["stale"] = 1
        context.plots.append("old-plot")
        context.poisoned = True
        fake = _FakeSandbox(output="clean")
        monkeypatch.setattr(context, "sandbox", lambda: fake)

        result = execute("print('fresh')", context=context)

        assert result.exit_code == 0
        assert "stale" not in context.namespace
        assert context.plots == []
        assert context.poisoned is False

    def test_execute_without_context_closes_the_one_shot_context(self, monkeypatch):
        closed: list[ExecutionContext] = []

        class TrackingContext(ExecutionContext):
            def close(self):
                closed.append(self)
                super().close()

        # Patch the factory instead of the class method: a monkeypatched close
        # on the base class is called from __del__ during fixture teardown,
        # which can crash the interpreter on Python 3.11 + coverage.
        monkeypatch.setattr(execution_module, "ExecutionContext", TrackingContext)

        result = execute("print('one-shot')")

        assert result.exit_code == 0
        assert "one-shot" in result.output
        assert len(closed) == 1


class TestExecutePython:
    def test_print_captured(self):
        result = execute("print('hello loom')")

        assert "hello loom" in result.output
        assert result.exit_code == 0
        assert result.error is None

    def test_persistent_namespace_within_context(self):
        context = ExecutionContext()
        execute("loom_var = 41 + 1", context=context)
        result = execute("print(loom_var)", context=context)

        assert "42" in result.output

    def test_contexts_are_isolated(self):
        ctx_a, ctx_b = ExecutionContext(), ExecutionContext()

        execute("secret_var = 42", context=ctx_a)
        result = execute("print(secret_var)", context=ctx_b)

        assert result.exit_code == 1
        assert result.error is not None
        assert "secret_var" in result.error

    def test_exception_reported_as_error(self):
        result = execute("raise ValueError('boom')")

        assert result.exit_code == 1
        assert result.error is not None
        assert "boom" in result.error


class TestExecuteBash:
    def test_bash_is_disabled_by_default(self):
        result = execute("#!BASH\necho hello-from-bash")

        assert result.exit_code == 1
        assert "sandbox" in result.error
        assert "LOOM_SANDBOX_ALLOW_SHELL" in result.error

    def test_bash_runs_only_behind_a_working_platform_sandbox(self, tmp_path):
        policy = SandboxPolicy(workspace=tmp_path / "ws", allow_shell=True)
        result = execute("#!BASH\necho hello-from-bash", context=ExecutionContext(policy))

        if sandbox_available(policy):
            assert "hello-from-bash" in result.output
            assert result.exit_code == 0
        else:
            # Fail closed: no working sandbox-exec/bwrap on this host.
            assert result.exit_code == 1
            assert "sandbox" in result.error

    def test_bash_error_exit_code(self):
        result = execute("#!BASH\nexit 3")

        assert result.exit_code == 1
        assert result.error is not None

    def test_bash_env_sanitized(self, monkeypatch):
        monkeypatch.setenv("LOOM_TEST_API_KEY", "supersecret-value")

        result = execute('#!BASH\necho "$LOOM_TEST_API_KEY"')

        assert "supersecret-value" not in result.output

    def test_set_e_added_despite_comment_mentioning_it(self):
        script = "# a comment mentioning set -e in passing\nfalse\necho 'must-not-print'"

        result = execute(f"#!BASH\n{script}")

        assert result.exit_code == 1
        assert "must-not-print" not in result.output

    def test_bash_timeout_returns_error(self, tmp_path):
        policy = SandboxPolicy(workspace=tmp_path / "ws", allow_shell=True)
        if not sandbox_available(policy):
            pytest.skip("no working platform sandbox for shell")
        result = execute("#!BASH\nsleep 5", timeout_s=1, context=ExecutionContext(policy))

        assert result.exit_code == 1
        assert result.error is not None
        assert "timed out" in result.error


class TestExecuteR:
    @pytest.mark.skipif(shutil.which("Rscript") is None, reason="Rscript not installed")
    def test_r_marker(self):
        result = execute("#!R\ncat('hello-from-r')")

        assert "hello-from-r" in result.output
        assert result.exit_code == 0

    @pytest.mark.skipif(shutil.which("Rscript") is None, reason="Rscript not installed")
    def test_r_timeout_returns_error(self):
        result = execute("#!R\nSys.sleep(5)", timeout_s=1)

        assert result.exit_code == 1
        assert result.error is not None
        assert "timed out" in result.error


class TestExecuteTimeout:
    def test_timeout_produces_error(self):
        result = execute("import time\ntime.sleep(5)", timeout_s=1)

        assert result.exit_code == 1
        assert result.error is not None
        assert "timed out" in result.error


class TestExecuteTruncation:
    def test_fifty_thousand_characters_arrive_whole(self):
        """The sandbox cap no longer eats an ordinary log-sized output."""
        result = execute("print('y' * 50000)")

        assert result.exit_code == 0
        assert len(result.output) == 50_001
        assert result.output.count("y") == 50_000
        assert "too long" not in result.output

    def test_a_pathological_output_is_cut_at_the_bound_with_a_note(self):
        result = execute(f"print('Z' * {MAX_OUTPUT_CHARS + 20_000})")

        assert result.output.startswith("The output is too long")
        assert MAX_OUTPUT_CHARS <= len(result.output) < MAX_OUTPUT_CHARS + 500
        assert result.output.count("Z") == MAX_OUTPUT_CHARS


class TestPlots:
    def test_plot_capture(self):
        pytest.importorskip("matplotlib")
        import matplotlib

        matplotlib.use("Agg")

        code = "import matplotlib.pyplot as plt\nplt.plot([1, 2, 3], [1, 4, 9])\nplt.show()\n"
        result = execute(code)

        assert len(result.plots) >= 1
        assert result.plots[0].startswith("data:image/png;base64,")

    def test_plots_scoped_to_context(self):
        pytest.importorskip("matplotlib")
        import matplotlib

        matplotlib.use("Agg")

        ctx_a, ctx_b = ExecutionContext(), ExecutionContext()
        code = "import matplotlib.pyplot as plt\nplt.plot([1], [1])\nplt.show()\n"

        result_a = execute(code, context=ctx_a)

        assert result_a.plots
        assert ctx_b.plots == []
