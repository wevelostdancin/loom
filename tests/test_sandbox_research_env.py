"""Research environment (spec §7.2): the preload set is configuration, not a literal.

The sandbox preloads the scientific stack before the audit hook is installed
(C extensions legitimately dlopen); §7.2 requires that this set comes from
config and is recorded in provenance, while ``%pip``/``%sh`` stay unavailable
so a session cannot mutate its environment.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from loom.core.config import DEFAULT_SANDBOX_PACKAGES, LoomConfig
from loom.core.execution import ExecutionContext, execute
from loom.core.sandbox import SandboxedPython, SandboxPolicy, sandbox_policy_for
from loom.provenance.environment import sandbox_environment_facts
from tests.support import worker_coverage


def _context(tmp_path: Path, *, packages: tuple[str, ...] | None = None) -> ExecutionContext:
    policy = (
        SandboxPolicy(workspace=tmp_path / "workspace")
        if packages is None
        else SandboxPolicy(workspace=tmp_path / "workspace", packages=packages)
    )
    return ExecutionContext(policy)


pytestmark = pytest.mark.slow


def test_sandbox_preloads_configured_packages(tmp_path: Path) -> None:
    """The default set is preloaded: the modules are in the worker's sys.modules
    before user code imports anything, so ``import scipy``/``import duckdb`` work."""
    context = _context(tmp_path)

    result = execute(
        "import sys\n"
        "print(sorted(name for name in ('scipy', 'duckdb', 'sklearn', 'statsmodels',"
        " 'seaborn', 'networkx', 'Bio', 'pysam') if name in sys.modules))",
        context=context,
    )

    assert result.exit_code == 0, result.output
    preloaded = result.output.strip()
    for name in (
        "scipy",
        "duckdb",
        "sklearn",
        "statsmodels",
        "seaborn",
        "networkx",
        "Bio",
        "pysam",
    ):
        assert f"'{name}'" in preloaded, f"{name} is not preloaded: {preloaded}"
    # The default is the single source of truth and keeps the previous set.
    for name in ("numpy", "pandas", "matplotlib", "scipy", "duckdb", "Bio", "pysam"):
        assert name in DEFAULT_SANDBOX_PACKAGES


def test_sandbox_policy_packages_drive_the_preload(tmp_path: Path) -> None:
    """An explicit policy list, not the default, is what the worker imports."""
    context = _context(tmp_path, packages=("duckdb",))

    result = execute(
        "import sys\nprint('duckdb' in sys.modules, 'scipy' in sys.modules)",
        context=context,
    )

    assert result.exit_code == 0, result.output
    assert result.output.strip() == "True False"
    assert sandbox_policy_for(workspace=tmp_path / "w").packages == DEFAULT_SANDBOX_PACKAGES
    assert sandbox_policy_for(workspace=tmp_path / "w", packages=("duckdb",)).packages == (
        "duckdb",
    )


def test_pip_and_sh_magics_still_blocked(tmp_path: Path) -> None:
    """Installations mid-session stay impossible: magics are not a REPL feature."""
    context = _context(tmp_path)

    for code in ("%pip install duckdb", "%sh ls -la"):
        result = execute(code, context=context)
        assert result.exit_code == 1
        assert "SyntaxError" in (result.error or "")

    blocked = execute("import ftplib", context=context)
    assert blocked.exit_code == 1
    assert "module is blocked" in (blocked.error or "")

    # Preloading must not widen the importable surface: scikit-learn and seaborn
    # pull blocked modules in transitively, and they stay blocked for user code.
    for name in ("socket", "asyncio", "multiprocessing", "urllib"):
        result = execute(f"import {name}", context=context)
        assert result.exit_code == 1, name
        assert "module is blocked" in (result.error or ""), name

    # Even if a magic slipped through, an install cannot spawn a subprocess.
    spawn = execute("import subprocess\nsubprocess.run(['ls'])", context=context)
    assert spawn.exit_code == 1
    assert "operation is blocked" in (spawn.error or "")


def test_preloaded_packages_work_after_the_blocked_module_purge(tmp_path: Path) -> None:
    """The preload drops blocked modules from the cache; the stack must still work.

    The purge exists so user code cannot import ``multiprocessing``/``urllib``
    just because scikit-learn pulled them in transitively. Installed library
    code keeps importing them lazily, so every configured package has to stay
    fully usable *after* the purge — this is the regression the unit-level
    ``'duckdb' in sys.modules`` assertions cannot see.
    """
    context = _context(tmp_path)

    result = execute(
        textwrap.dedent(
            """
            import duckdb
            assert duckdb.connect().execute("select 40 + 2").fetchone() == (42,)

            import numpy as np
            import pandas as pd
            frame = pd.DataFrame({"group": [1, 1, 2], "value": [1, 2, 3]})
            assert frame.groupby("group")["value"].sum().to_dict() == {1: 3, 2: 3}

            from scipy import stats
            assert float(stats.norm.cdf(0.0)) == 0.5
            assert abs(float(stats.ttest_ind([1, 2, 3], [4, 5, 6]).statistic) + 3.674) < 1e-2

            from sklearn.linear_model import LogisticRegression
            features = np.array([[0.0], [1.0], [2.0], [3.0]])
            labels = np.array([0, 0, 1, 1])
            model = LogisticRegression().fit(features, labels)
            assert model.predict([[0.5], [2.5]]).tolist() == [0, 1]

            import statsmodels.api as sm
            design = sm.add_constant(np.arange(10.0))
            fit = sm.OLS(np.arange(10.0) * 2, design).fit()
            assert abs(float(fit.params[1]) - 2.0) < 1e-9

            print("stack-ok")
            """
        ).strip(),
        context=context,
    )

    assert result.exit_code == 0, result.output
    assert "stack-ok" in result.output


def test_user_code_cannot_import_blocked_modules(tmp_path: Path) -> None:
    """The preload must not widen the importable surface for user code."""
    context = _context(tmp_path)

    for name in ("asyncio", "multiprocessing", "socket", "urllib"):
        result = execute(f"import {name}", context=context)
        assert result.exit_code == 1, name
        assert f"module is blocked: {name}" in (result.error or ""), name


def test_exec_inside_a_loaded_module_does_not_import_blocked_modules(tmp_path: Path) -> None:
    """Borrowing a real module's ``__dict__`` must not buy installed-code trust.

    Trust is attached to the module objects the import system loaded, not to a
    frame's globals: ``exec(code, numpy.__dict__)`` used to look like numpy's
    own frame because the module dict and its origin are genuine.
    """
    context = _context(tmp_path)

    result = execute(
        "import numpy\n"
        "exec('import asyncio', numpy.__dict__)\n"
        "import sys\n"
        "print('asyncio' in sys.modules)",
        context=context,
    )

    assert result.exit_code == 1, result.output
    assert "module is blocked: asyncio" in (result.error or "")


def test_a_planted_module_with_a_forged_origin_does_not_import_blocked_modules(
    tmp_path: Path,
) -> None:
    """A module planted in ``sys.modules`` with a copied origin is not installed.

    The old check only read ``__spec__.origin`` as a string, so a module that
    never existed on disk passed it; the blocked import then ran inside that
    module's ``__dict__``.
    """
    context = _context(tmp_path)

    result = execute(
        "import sys, types\n"
        "planted = types.ModuleType('evilpkg')\n"
        "planted.__spec__ = types.SimpleNamespace(origin='/usr/lib/python3.13/evilpkg.py')\n"
        "sys.modules['evilpkg'] = planted\n"
        "exec('import socket', planted.__dict__)\n"
        "print('socket' in sys.modules)",
        context=context,
    )

    assert result.exit_code == 1, result.output
    assert "module is blocked: socket" in (result.error or "")


def test_a_forged_code_filename_does_not_import_blocked_modules(tmp_path: Path) -> None:
    """A compiled code object's filename is a string, not installed-code trust.

    ``compile('import socket', numpy.__file__, 'exec')`` produced a code object
    that looked like numpy's own file, so ``exec(code, numpy.__dict__)`` passed
    the old filename comparison. Trust is the identity of the code object the
    import system executed, so a freshly compiled one never qualifies.
    """
    context = _context(tmp_path)

    result = execute(
        "import numpy\n"
        "exec(compile('import socket', numpy.__file__, 'exec'), numpy.__dict__)\n"
        "import sys\n"
        "print('socket' in sys.modules)",
        context=context,
    )

    assert result.exit_code == 1, result.output
    assert "module is blocked: socket" in (result.error or "")


def test_a_rewritten_code_filename_does_not_import_blocked_modules(tmp_path: Path) -> None:
    """``code.replace(co_filename=...)`` is the same forgery by another route."""
    context = _context(tmp_path)

    result = execute(
        "import numpy\n"
        "forged = compile('import socket', '<forged>', 'exec')\n"
        "exec(forged.replace(co_filename=numpy.__file__), numpy.__dict__)\n"
        "import sys\n"
        "print('socket' in sys.modules)",
        context=context,
    )

    assert result.exit_code == 1, result.output
    assert "module is blocked: socket" in (result.error or "")


def test_a_planted_module_with_a_forged_installed_file_does_not_import_blocked_modules(
    tmp_path: Path,
) -> None:
    """A planted module pointing ``__file__`` at a real installed file is not installed.

    The previous admission check read ``module.__file__`` and trusted any path
    under an installed root, so a module that never existed could borrow one.
    """
    context = _context(tmp_path)

    result = execute(
        "import sys, types, numpy\n"
        "planted = types.ModuleType('evilpkg')\n"
        "planted.__file__ = numpy.__file__\n"
        "sys.modules['evilpkg'] = planted\n"
        "exec(compile('import socket', numpy.__file__, 'exec'), planted.__dict__)\n"
        "print('socket' in sys.modules)",
        context=context,
    )

    assert result.exit_code == 1, result.output
    assert "module is blocked: socket" in (result.error or "")


def test_a_user_invoked_loader_does_not_import_blocked_modules(tmp_path: Path) -> None:
    """Machinery frames on the stack are not the import system loading a module.

    ``SourceLoader.exec_module`` executes a body from machinery frames, so a
    user who calls it directly — with a loader that returns user-compiled code —
    looked exactly like a real import and the recorded pair became trusted.
    Trust is granted only while the import system's own load path
    (``_find_and_load``) is executing the module.
    """
    context = _context(tmp_path)

    result = execute(
        textwrap.dedent(
            """
            import sys, types
            from importlib._bootstrap_external import SourceLoader

            code = compile('import socket', '<forged-module>', 'exec')

            class Loader(SourceLoader):
                def get_code(self, name):
                    return code

            module = types.ModuleType('evilmod')
            module.__spec__ = types.SimpleNamespace(name='evilmod', origin='<forged-module>')
            sys.modules['evilmod'] = module
            Loader().exec_module(module)
            print('socket' in sys.modules)
            """
        ).strip(),
        context=context,
    )

    assert result.exit_code == 1, result.output
    assert "module is blocked: socket" in (result.error or "")


def test_a_module_written_into_the_workspace_does_not_import_blocked_modules(
    tmp_path: Path,
) -> None:
    """Code the sandbox user wrote is user code, however it is imported.

    The import system executes a module authored in the workspace exactly as it
    executes an installed one, so ``import smuggler`` used to launder a blocked
    import past the gate. Installed code is code the sandbox cannot have
    written: the origin is the one the loader reported, compared against the
    roots the audit hook enforces.
    """
    context = _context(tmp_path)

    result = execute(
        "import sys\n"
        "open('smuggler.py', 'w').write('import socket')\n"
        "sys.path.insert(0, '.')\n"
        "import smuggler\n",
        context=context,
    )

    assert result.exit_code == 1, result.output
    assert "module is blocked: socket" in (result.error or "")


def test_the_operational_fence_holds_for_modules_reached_through_sys_modules(
    tmp_path: Path,
) -> None:
    """Defense in depth: the module block is not the boundary, the audit hook is.

    A preloaded library imports ``socket``/``urllib`` lazily for its own use, so
    user code can reach those module objects through ``sys.modules`` even though
    ``import socket`` is rejected. Documented limitation: the module block keeps
    the import statement and the cache honest, but a module already loaded for
    library code stays reachable — the operational fence must still hold.
    """
    context = _context(tmp_path)

    result = execute(
        textwrap.dedent(
            """
            import sys
            import sklearn.linear_model
            import statsmodels.api

            for name in ("socket", "urllib.request"):
                assert name in sys.modules, name

            for label, action in (
                ("socket", lambda: sys.modules["socket"].socket()),
                ("urllib", lambda: sys.modules["urllib.request"].urlopen("http://example.com")),
                ("subprocess", lambda: __import__("subprocess").Popen(["ls"])),
            ):
                try:
                    action()
                except PermissionError as exc:
                    print(f"{label}: {exc}")
            """
        ).strip(),
        context=context,
    )

    assert result.exit_code == 0, result.output
    assert "socket: sandbox: operation is blocked: socket.__new__" in result.output
    assert "urllib: sandbox: operation is blocked: urllib.Request" in result.output
    assert "subprocess: sandbox: operation is blocked: subprocess.Popen" in result.output


def test_a_library_lazy_import_does_not_reopen_the_block(tmp_path: Path) -> None:
    """A cache entry a package leaves behind must not become user code's entry.

    ``sklearn.linear_model`` imports ``multiprocessing.connection`` lazily, which
    the purge removed from the cache. That import is allowed (library code), but
    the resulting cache hit must not make ``import multiprocessing`` work for the
    user code that triggered the package.
    """
    context = _context(tmp_path)

    blocked = execute("import sklearn.linear_model\nimport multiprocessing", context=context)
    assert blocked.exit_code == 1
    assert "module is blocked: multiprocessing" in (blocked.error or "")

    # The package itself is unaffected by the rejected user import.
    usable = execute("import sklearn.linear_model\nprint('sklearn-ok')", context=context)
    assert usable.exit_code == 0, usable.output
    assert "sklearn-ok" in usable.output


def test_each_execution_starts_without_blocked_modules_cached(tmp_path: Path) -> None:
    """Blocked modules a previous execution cached are gone before the next one."""
    context = _context(tmp_path)

    first = execute("import sklearn.linear_model\nprint('loaded')", context=context)
    assert first.exit_code == 0, first.output

    second = execute(
        "import sys\n"
        "names = ('asyncio', 'multiprocessing', 'socket', 'urllib')\n"
        "print(sorted(name for name in names if name in sys.modules))",
        context=context,
    )
    assert second.exit_code == 0, second.output
    assert second.output.strip() == "[]"


def test_sandbox_packages_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_SANDBOX_PACKAGES", raising=False)
    assert LoomConfig().sandbox_packages == DEFAULT_SANDBOX_PACKAGES

    monkeypatch.setenv("LOOM_SANDBOX_PACKAGES", " numpy , duckdb ,, scipy ")
    config = LoomConfig()

    assert config.sandbox_packages == ("numpy", "duckdb", "scipy")
    assert config.to_dict()["sandbox_packages"] == ["numpy", "duckdb", "scipy"]


def test_provenance_env_records_package_versions() -> None:
    """Provenance records the exact composition and versions, not a guess."""
    env = sandbox_environment_facts(DEFAULT_SANDBOX_PACKAGES)

    assert json.loads(env["sandbox_packages"]) == list(DEFAULT_SANDBOX_PACKAGES)
    versions = json.loads(env["versions"])
    for module in ("numpy", "pandas", "scipy", "sklearn", "duckdb"):
        assert versions.get(module), f"no version recorded for {module}"
    # The distribution name differs from the import name for scikit-learn.
    assert versions["sklearn"] != "scikit-learn"
    assert all(isinstance(value, str) and value for value in versions.values())


# -- the preload handshake ----------------------------------------------------


class _Channel:
    """Newline-delimited JSON from the worker's response pipe, with a deadline."""

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._buffer = b""

    def next(self, timeout_s: float = 60.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            assert remaining > 0, "the sandbox worker did not answer in time"
            # poll, not select: the full suite can hand this helper an fd above
            # FD_SETSIZE (1024), and select() refuses those with a ValueError.
            poller = select.poll()
            poller.register(self._fd, select.POLLIN)
            events = poller.poll(max(1, int(remaining * 1000)))
            assert events, "the sandbox worker did not answer in time"
            chunk = os.read(self._fd, 4096)
            assert chunk, "the sandbox worker closed the protocol channel"
            self._buffer += chunk
        line, self._buffer = self._buffer.split(b"\n", 1)
        message = json.loads(line)
        assert isinstance(message, dict)
        return message

    def close(self) -> None:
        os.close(self._fd)


def _raw_worker(
    tmp_path: Path, packages: list[str]
) -> tuple[subprocess.Popen[bytes], int, _Channel, Path]:
    """Start sandbox_worker.py directly, without SandboxedPython's handshake."""
    workspace = tmp_path / "worker"
    workspace.mkdir()
    command_r, command_w = os.pipe()
    response_r, response_w = os.pipe()
    config = workspace / ".loom-sandbox.json"
    config.write_text(
        json.dumps(
            {
                "command_fd": command_r,
                "response_fd": response_w,
                "workspace": str(workspace),
                "read_roots": [],
                "write_roots": [str(workspace)],
                "memory_mb": 2048,
                "file_size_mb": 64,
                "packages": packages,
            }
        ),
        encoding="utf-8",
    )
    process = subprocess.Popen(
        worker_coverage.worker_command(config),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(workspace),
        env={**os.environ, **worker_coverage.coverage_env(workspace)},
        pass_fds=(command_r, response_w),
        start_new_session=True,
    )
    os.close(command_r)
    os.close(response_w)
    return process, command_w, _Channel(response_r), workspace


def test_the_worker_preloads_after_the_ready_handshake(tmp_path: Path) -> None:
    """Ready is cheap; the preload happens behind it and gates user code.

    A cold install can spend longer verifying freshly written extension modules
    than starting the interpreter, so the preload must not sit in front of the
    ready handshake (the parent's ready window is short). The worker announces
    the preload's completion and reads no command before it, so a command
    written during the preload still runs only after the environment exists.
    """
    process, command_w, channel, workspace = _raw_worker(tmp_path, ["numpy"])
    try:
        assert channel.next()["ready"] is True
        # Written while the worker may still be preloading: it must be buffered
        # in the pipe, not executed before the preload finishes.
        os.write(command_w, json.dumps({"code": "print('after-preload')"}).encode() + b"\n")
        assert channel.next()["preloaded"] is True
        response = channel.next()
        assert response["exit_code"] == 0
        assert "after-preload" in str(response["output"])
        os.write(command_w, b'{"shutdown": true}\n')
        assert process.wait(timeout=30) == 0
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=30)
        worker_coverage.collect(workspace)
        channel.close()
        os.close(command_w)


def test_a_slow_preload_does_not_look_like_a_dead_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cold preload outliving the ready window must not fail the start.

    The regression: ready used to be sent after the preload, so a first cold
    start (macOS verifying the freshly installed stack) hit the fixed 10 s ready
    window and every sandbox start raised SandboxStartError. The preload now has
    its own budget and is awaited before the first command, so it is charged
    neither to the ready window nor to the code timeout.
    """
    fake = tmp_path / "slow_worker.py"
    fake.write_text(
        "import json, os, sys, time\n"
        "config = json.loads(open(sys.argv[1], encoding='utf-8').read())\n"
        "commands = os.fdopen(int(config['command_fd']), 'r', encoding='utf-8')\n"
        "responses = os.fdopen(int(config['response_fd']), 'w', encoding='utf-8')\n"
        "responses.write(json.dumps({'ready': True, 'pid': os.getpid()}) + '\\n')\n"
        "responses.flush()\n"
        "time.sleep(0.8)\n"
        "responses.write(json.dumps({'preloaded': True}) + '\\n')\n"
        "responses.flush()\n"
        "for line in commands:\n"
        "    if json.loads(line).get('shutdown'):\n"
        "        break\n"
        "    responses.write(json.dumps({'output': 'ok', 'exit_code': 0}) + '\\n')\n"
        "    responses.flush()\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("loom.core.sandbox._WORKER_PATH", fake)
    monkeypatch.setattr("loom.core.sandbox.READY_TIMEOUT_S", 0.2)
    monkeypatch.setattr("loom.core.sandbox.PRELOAD_TIMEOUT_S", 5.0)
    # The fake worker is not the real script; an OS wrapper would hide it.
    monkeypatch.delenv("LOOM_SANDBOX_OS_WRAPPER", raising=False)
    sandbox = SandboxedPython(SandboxPolicy(workspace=tmp_path / "workspace", packages=("numpy",)))

    try:
        response = sandbox.run("print('x')", timeout_s=0.5)
    finally:
        sandbox.close()

    assert response.exit_code == 0
    assert response.output == "ok"
