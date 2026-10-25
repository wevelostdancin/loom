"""Utility helpers for the Loom core.

Ported from Biomni's utils.py (partial extract, tech-spec §2.3 step 3):
execution helpers only — subprocess runners for R/Bash (with sanitized
environment and real subprocess timeouts), the thread-based timeout runner,
and code-marker detection/cleanup.
"""

import logging
import os
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from typing import Any

logger = logging.getLogger(__name__)

#: Case-insensitive substrings marking an environment variable name as a
#: secret — such variables are stripped from the environment passed to
#: bash/R subprocesses (audit №3: no API keys in LLM code or logs).
_SECRET_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD")


def _sanitized_env() -> dict[str, str]:
    """Copy of ``os.environ`` without secret-looking variables.

    A variable is dropped when its uppercased name contains any of
    :data:`_SECRET_MARKERS` (e.g. ``API_KEY``, ``GITHUB_TOKEN``,
    ``AWS_SECRET_ACCESS_KEY``, ``DB_PASSWORD``).

    Returns:
        Sanitized environment mapping safe to pass to subprocesses.

    """
    return {
        name: value
        for name, value in os.environ.items()
        if not any(marker in name.upper() for marker in _SECRET_MARKERS)
    }


def _cleanup_temp_file(temp_file: str | None) -> None:
    """Remove a temp script file (best-effort, never raises)."""
    if temp_file is None:
        return
    try:
        os.unlink(temp_file)
    except OSError:
        logger.warning("failed to remove temp script %s", temp_file)


def run_r_code(code: str, timeout_s: int | None = None) -> str:
    """Run R code using subprocess.

    Args:
        code: R code to run.
        timeout_s: Subprocess timeout in seconds; ``None`` means no timeout.
            On expiry the Rscript process is killed and an error message is
            returned (audit №19).

    Returns:
        Output of the R code, or an ``Error ...`` message on failure/timeout.

    """
    temp_file = None
    try:
        # Create a temporary file to store the R code
        with tempfile.NamedTemporaryFile(suffix=".R", mode="w", delete=False) as f:
            f.write(code)
            temp_file = f.name

        # Run the R code using Rscript
        result = subprocess.run(
            ["Rscript", temp_file],
            capture_output=True,
            text=True,
            check=False,
            # Same secret hygiene as the bash runner (audit №3).
            env=_sanitized_env(),
            cwd=os.getcwd(),
            timeout=timeout_s,
        )

        # Return the output
        if result.returncode != 0:
            return f"Error running R code:\n{result.stderr}"
        else:
            return result.stdout
    except subprocess.TimeoutExpired:
        return f"Error running R code: timed out after {timeout_s} seconds"
    except Exception as e:
        return f"Error running R code: {e!s}"
    finally:
        _cleanup_temp_file(temp_file)


def run_bash_script(script: str, timeout_s: int | None = None) -> str:
    """Run a Bash script using subprocess.

    The script runs with a sanitized environment: variables whose name looks
    like a secret (``KEY``/``TOKEN``/``SECRET``/``PASSWORD``) are removed
    (audit №3). ``set -e`` is prepended unless the script already contains a
    line starting with ``set -e`` (checked per line, not by substring — a
    comment mentioning ``set -e`` must not suppress the flag).

    Args:
        script: Bash script to run.
        timeout_s: Subprocess timeout in seconds; ``None`` means no timeout.
            On expiry the process is killed and an error message is returned.

    Returns:
        Output of the Bash script, or an ``Error ...`` message on failure.

    """
    temp_file = None
    try:
        # Trim any leading/trailing whitespace
        script = script.strip()

        # If the script is empty, return an error
        if not script:
            return "Error: Empty script"

        # Create a temporary file to store the Bash script
        with tempfile.NamedTemporaryFile(suffix=".sh", mode="w", delete=False) as f:
            # Add shebang if not present
            if not script.startswith("#!/"):
                f.write("#!/bin/bash\n")
            # Add set -e to exit on error (per-line check, not substring)
            if not any(line.strip().startswith("set -e") for line in script.splitlines()):
                f.write("set -e\n")
            f.write(script)
            temp_file = f.name

        # Make the script executable
        os.chmod(temp_file, 0o755)

        # Run the Bash script directly (executable, has a shebang) —
        # no shell involved: the script path is a single fixed argument.
        result = subprocess.run(
            [temp_file],
            capture_output=True,
            text=True,
            check=False,
            env=_sanitized_env(),
            cwd=os.getcwd(),
            timeout=timeout_s,
        )

        # Return the output
        if result.returncode != 0:
            return f"Error running Bash script (exit code {result.returncode}):\n{result.stderr}"
        else:
            return result.stdout
    except subprocess.TimeoutExpired:
        return f"Error running Bash script: timed out after {timeout_s} seconds"
    except Exception as e:
        return f"Error running Bash script: {e!s}"
    finally:
        _cleanup_temp_file(temp_file)


def run_with_timeout(
    func: Callable[..., Any],
    args: Sequence[Any] | None = None,
    kwargs: Mapping[str, Any] | None = None,
    timeout: float = 600,
) -> Any:
    """Run a function in a daemon thread with a timeout.

    On timeout the worker thread is NOT terminated: there is no safe way to
    kill a thread in Python (the previous ``PyThreadState_SetAsyncExc`` hack
    was unreliable and could corrupt the interpreter), so the thread is left
    running in the background as a daemon and its result is discarded.
    Timed-out Python code therefore keeps executing until it finishes or the
    process exits; full isolation requires a process-based executor (v1.0).

    Args:
        func: Function to run.
        args: Positional arguments for ``func``.
        kwargs: Keyword arguments for ``func``.
        timeout: Timeout in seconds.

    Returns:
        The function result, or an ``ERROR: ... timed out ...`` message.

    """
    if args is None:
        args = ()
    if kwargs is None:
        kwargs = {}

    import queue
    import threading

    result_queue: queue.Queue[tuple[str, Any]] = queue.Queue()

    def thread_func(
        func: Callable[..., Any],
        args: Sequence[Any],
        kwargs: Mapping[str, Any],
        result_queue: queue.Queue[tuple[str, Any]],
    ) -> None:
        """Function to run in a separate thread."""
        try:
            result = func(*args, **kwargs)
            result_queue.put(("success", result))
        except Exception as e:
            result_queue.put(("error", str(e)))

    # Start a separate daemon thread — it dies with the main process.
    thread = threading.Thread(target=thread_func, args=(func, args, kwargs, result_queue))
    thread.daemon = True
    thread.start()

    # Wait for the specified timeout
    thread.join(timeout)

    # Check if the thread is still running after timeout
    if thread.is_alive():
        # No thread-termination hack: timed-out code keeps running in the
        # background (daemon thread); full isolation is process-based (v1.0).
        logger.warning(
            "code execution timed out after %s seconds; the worker thread is left running in the background",
            timeout,
        )
        return f"ERROR: Code execution timed out after {timeout} seconds. Please try with simpler inputs or break your task into smaller steps."

    # Get the result from the queue if available
    try:
        status, result = result_queue.get(block=False)
        return result if status == "success" else f"Error in execution: {result}"
    except queue.Empty:
        return "Error: Execution completed but no result was returned"


def detect_code_language_and_tool(code_content: str) -> tuple[str, str]:
    """Detect the programming language and tool name from code content.

    This function analyzes code content to determine the programming language
    and appropriate tool name based on language markers at the beginning of
    the code block.

    Args:
        code_content: The code content to analyze for language markers

    Returns:
        Tuple containing (language, tool_name) where:
        - language: The detected programming language ("python", "r", "bash")
        - tool_name: The human-readable tool name for display

    Example:
        >>> detect_code_language_and_tool("#!R\\nlibrary(ggplot2)")
        ('r', 'R REPL')
        >>> detect_code_language_and_tool("#!BASH\\necho 'hello'")
        ('bash', 'Bash Script')
    """
    if code_content.startswith(("#!R", "# R code", "# R script")):
        return "r", "R REPL"
    elif code_content.startswith(("#!BASH", "# Bash script")):
        return "bash", "Bash Script"
    elif code_content.startswith("#!CLI"):
        return "bash", "CLI Command"
    else:
        return "python", "Python REPL"


def clean_code_content(code_content: str, language: str) -> str:
    """Clean code content by removing language markers.

    This function removes language-specific markers from the beginning of code
    content to prepare it for display in code blocks. The markers are used
    internally for language detection but should not appear in the final output.

    Args:
        code_content: The raw code content that may contain language markers
        language: The detected programming language ("python", "r", "bash")

    Returns:
        Cleaned code content with language markers removed
    """
    import re

    if language == "r":
        return re.sub(r"^#!R|^# R code|^# R script", "", code_content, count=1).strip()
    elif language == "bash":
        if code_content.startswith(("#!BASH", "# Bash script")):
            return re.sub(r"^#!BASH|^# Bash script", "", code_content, count=1).strip()
        elif code_content.startswith("#!CLI"):
            return re.sub(r"^#!CLI", "", code_content, count=1).strip()
    return code_content
