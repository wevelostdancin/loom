"""Tests for loom.core.execution.execute() and its helpers."""

import shutil

import pytest

from loom.core.execution import (
    MAX_OUTPUT_CHARS,
    ExecutionContext,
    execute,
)
from loom.core.sandbox import SandboxPolicy, sandbox_available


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
