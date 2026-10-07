"""Tests for loom.core.utils ported functions."""

import time

from loom.core.utils import (
    detect_code_language_and_tool,
    run_with_timeout,
)


class TestRunWithTimeout:
    def test_success_returns_result(self):
        def add(a, b):
            return a + b

        assert run_with_timeout(add, args=[2, 3], timeout=5) == 5

    def test_kwargs_supported(self):
        def mul(a, b=2):
            return a * b

        assert run_with_timeout(mul, kwargs={"a": 3, "b": 4}, timeout=5) == 12

    def test_timeout_returns_error_message(self):
        def slow():
            time.sleep(5)

        result = run_with_timeout(slow, timeout=0.5)

        assert isinstance(result, str)
        assert "timed out" in result

    def test_exception_in_function_reported(self):
        def boom():
            raise RuntimeError("kaput")

        result = run_with_timeout(boom, timeout=5)

        assert "kaput" in result


class TestDetectCodeLanguageAndTool:
    def test_r_marker(self):
        assert detect_code_language_and_tool("#!R\nlibrary(ggplot2)") == ("r", "R REPL")

    def test_bash_marker(self):
        assert detect_code_language_and_tool("#!BASH\necho 'hello'") == ("bash", "Bash Script")

    def test_python_default(self):
        assert detect_code_language_and_tool("print('hi')") == ("python", "Python REPL")

    def test_cli_marker(self):
        assert detect_code_language_and_tool("#!CLI\nls -la") == ("bash", "CLI Command")
