"""Tests for loom.core.execution.execute() and its helpers."""

import shutil

import pytest

from loom.core.execution import (
    MAX_OUTPUT_CHARS,
    ExecutionContext,
    execute,
)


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
    def test_bash_marker(self):
        result = execute("#!BASH\necho hello-from-bash")

        assert "hello-from-bash" in result.output
        assert result.exit_code == 0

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

    def test_bash_timeout_returns_error(self):
        result = execute("#!BASH\nsleep 5", timeout_s=1)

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
    def test_output_truncated_to_10k(self):
        result = execute("print('x' * 20000)")

        assert len(result.output) < MAX_OUTPUT_CHARS + 200
        assert result.output.startswith("The output is too long")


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
