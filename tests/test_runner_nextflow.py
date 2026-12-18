"""Unit tests for loom.runner.nextflow — no real nextflow required.

A fake ``nextflow`` shell script stands in for the binary: it records its
arguments to a file (path from ``$FAKE_NEXTFLOW_ARGS_FILE``), prints a
version line for ``-version``, and honours ``$FAKE_NEXTFLOW_SLEEP`` /
``$FAKE_NEXTFLOW_EXIT_CODE`` for wait/cancel tests.
"""

import os
import signal
import stat
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

from loom.core.config import NextflowConfig
from loom.registry.loader import PipelineSpec
from loom.runner.nextflow import (
    PipelineRunRequest,
    _process_cmdline,
    cancel,
    check_nextflow,
    get_active_run,
    run_pipeline,
    unregister_run,
    wait,
)

FAKE_SCRIPT = textwrap.dedent(
    """\
    #!/bin/bash
    # Fake nextflow binary for tests.
    if [ "$1" = "-version" ]; then
      printf 'N E X T F L O W  version 23.10.0 build 5888\\n'
      exit 0
    fi
    if [ -n "$FAKE_NEXTFLOW_ARGS_FILE" ]; then
      printf '%s\\n' "$@" > "$FAKE_NEXTFLOW_ARGS_FILE"
    fi
    if [ -n "$FAKE_NEXTFLOW_SLEEP" ]; then
      sleep "$FAKE_NEXTFLOW_SLEEP"
    fi
    if [ -n "$FAKE_NEXTFLOW_EXIT_CODE" ]; then
      exit "$FAKE_NEXTFLOW_EXIT_CODE"
    fi
    exit 0
    """
)


def make_pipeline(**overrides):
    """Minimal valid PipelineSpec (reference not required by default)."""
    base = {
        "schema_version": 1,
        "name": "test-pipeline",
        "version": "1.0.0",
        "description": "test pipeline",
        "analysis_type": "rnaseq_de",
        "organism_scope": ["Oryza_sativa"],
        "input_types": ["fastq"],
        "reference_required": False,
        "nextflow": {"pipeline": "nf-core/rnaseq", "revision": "3.14.0"},
        "parameters": [
            {"name": "min_quality", "type": "int", "default": 20, "range": [0, 40]},
            {"name": "contrast", "type": "str", "required": True},
        ],
        "thresholds": {"overlap_de_genes": 0.8},
        "expected_outputs": [{"name": "table", "path": "results/*.tsv", "format": "tsv"}],
    }
    base.update(overrides)
    return PipelineSpec.model_validate(base)


@pytest.fixture
def fake_nextflow(tmp_path, monkeypatch):
    """Create the fake nextflow script; return its path."""
    # The fake binary's control channel is env-based; with the production
    # allowlist in place it must be named explicitly as a test-only prefix.
    monkeypatch.setattr(
        "loom.runner.nextflow._RUN_ENV_PREFIXES", ("NXF_", "JAVA_", "FAKE_NEXTFLOW_")
    )
    script = tmp_path / "nextflow"
    script.write_text(FAKE_SCRIPT, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("FAKE_NEXTFLOW_ARGS_FILE", str(tmp_path / "args.txt"))
    return script


def make_config(fake_nextflow, tmp_path):
    return NextflowConfig(
        nextflow_path=str(fake_nextflow),
        profile="docker",
        work_dir=str(tmp_path / "work"),
    )


#: Existing file used as a stand-in input path: run_pipeline validates inputs
#: before launching, so a placeholder path would (correctly) fail.
_SAMPLE_INPUT = str(Path(__file__).resolve())


def make_request(pipeline, params=None, inputs=None):
    return PipelineRunRequest(
        pipeline=pipeline,
        params=params if params is not None else {"contrast": "control"},
        inputs=inputs if inputs is not None else {"reads": _SAMPLE_INPUT},
        reference=None,
        session_id="sess-1",
    )


def read_args(tmp_path):
    lines = (tmp_path / "args.txt").read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line != "run"]  # drop the subcommand


# ---------------------------------------------------------------- command assembly


def test_run_pipeline_command_contains_required_flags(fake_nextflow, tmp_path):
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline()), config)
    wait(handle, timeout_s=10)  # let the fake binary record its args
    args = read_args(tmp_path)
    assert "nf-core/rnaseq" in args
    assert "-revision" in args and "3.14.0" in args
    assert "-profile" in args and "docker" in args
    assert "-params-file" in args
    assert str(handle.params_file) in args
    assert "-work-dir" in args and str(handle.work_dir) in args
    assert "-with-trace" in args and str(handle.trace_path) in args
    assert isinstance(handle.command, list)
    assert all(isinstance(arg, str) for arg in handle.command)


def test_run_pipeline_omits_profile_when_none_is_configured(fake_nextflow, tmp_path):
    """An empty profile lets the pipeline's nextflow.config choose the executor."""
    config = NextflowConfig(
        nextflow_path=str(fake_nextflow),
        profile="",
        work_dir=str(tmp_path / "work"),
    )
    handle = run_pipeline(make_request(make_pipeline()), config)
    try:
        wait(handle, timeout_s=10)
        args = read_args(tmp_path)
        assert "-profile" not in args
    finally:
        if handle.process and handle.process.poll() is None:
            handle.process.kill()
            handle.process.wait(timeout=5)


def test_run_pipeline_local_script_resolves_path_and_omits_revision(
    fake_nextflow, tmp_path, monkeypatch
):
    """A repo-relative local `.nf` is launched by absolute path without -revision."""
    pipeline_dir = tmp_path / "local-pipeline"
    pipeline_dir.mkdir()
    main_nf = pipeline_dir / "main.nf"
    main_nf.write_text("workflow { }\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    config = make_config(fake_nextflow, tmp_path)
    pipeline = make_pipeline(
        nextflow={"pipeline": "local-pipeline/main.nf", "revision": "local-v1"}
    )
    handle = run_pipeline(make_request(pipeline), config)
    try:
        wait(handle, timeout_s=10)
        args = read_args(tmp_path)
        assert str(main_nf.resolve()) in args
        assert "-revision" not in args
    finally:
        if handle.process and handle.process.poll() is None:
            handle.process.kill()
            handle.process.wait(timeout=5)


def test_run_pipeline_params_file_is_valid_yaml(fake_nextflow, tmp_path):
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline()), config)
    try:
        content = yaml.safe_load(handle.params_file.read_text(encoding="utf-8"))
        assert content["contrast"] == "control"
        assert content["min_quality"] == 20
        assert content["reads"] == _SAMPLE_INPUT
    finally:
        wait(handle, timeout_s=10)


def test_run_pipeline_run_id_and_paths(fake_nextflow, tmp_path):
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline()), config)
    try:
        assert handle.run_id.startswith("sess-1-")
        assert handle.work_dir == Path(config.work_dir) / handle.run_id
        assert handle.work_dir.is_dir()
        assert handle.trace_path == handle.work_dir / "trace.txt"
        assert handle.params_file == handle.work_dir / "params.yaml"
    finally:
        wait(handle, timeout_s=10)


def test_run_pipeline_writes_no_legacy_pid_marker(fake_nextflow, tmp_path):
    """launch.json is the only liveness source: run_pipeline leaves no nextflow.pid."""
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline()), config)
    try:
        assert not (handle.work_dir / "nextflow.pid").exists()
    finally:
        wait(handle, timeout_s=10)


def test_run_pipeline_injection_value_never_reaches_command(fake_nextflow, tmp_path):
    malicious = '"; rm -rf / #'
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline(), params={"contrast": malicious}), config)
    try:
        assert malicious not in handle.command
        assert not any("rm -rf" in arg for arg in handle.command)
        content = yaml.safe_load(handle.params_file.read_text(encoding="utf-8"))
        assert content["contrast"] == malicious  # safely inside the YAML file
    finally:
        wait(handle, timeout_s=10)


def test_run_pipeline_validation_failure_before_launch(fake_nextflow, tmp_path):
    config = make_config(fake_nextflow, tmp_path)
    with pytest.raises(ValueError, match="missing required parameter"):
        run_pipeline(make_request(make_pipeline(), params={}), config)
    assert not (tmp_path / "args.txt").exists()  # nothing was launched


# ---------------------------------------------------------------- check_nextflow


def test_check_nextflow_parses_version(fake_nextflow, tmp_path):
    assert check_nextflow(make_config(fake_nextflow, tmp_path)) == "23.10.0"


def test_check_nextflow_parses_json_version(tmp_path, monkeypatch):
    script = tmp_path / "nextflow-json"
    script.write_text(
        '#!/bin/bash\nprintf \'{"version": "24.04.2"}\'\n',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    config = NextflowConfig(nextflow_path=str(script))
    assert check_nextflow(config) == "24.04.2"


def test_nextflow_explicit_path_missing_fails_fast(tmp_path):
    config = NextflowConfig(nextflow_path=str(tmp_path / "no-such-nextflow"))
    with pytest.raises(RuntimeError, match="not found"):
        run_pipeline(make_request(make_pipeline()), config)


def test_nextflow_autodetect_failure_fails_fast(monkeypatch):
    monkeypatch.setattr("loom.runner.nextflow.shutil.which", lambda name: None)
    with pytest.raises(RuntimeError, match="not found"):
        check_nextflow(NextflowConfig())


# ---------------------------------------------------------------- wait / cancel


def test_wait_returns_exit_code(fake_nextflow, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_NEXTFLOW_EXIT_CODE", "3")
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline()), config)
    assert wait(handle, timeout_s=10) == 3


def test_wait_without_process_raises(fake_nextflow, tmp_path):
    from loom.runner.nextflow import RunHandle

    handle = RunHandle(
        run_id="x",
        work_dir=tmp_path,
        trace_path=tmp_path / "trace.txt",
        params_file=tmp_path / "params.yaml",
        command=[],
    )
    with pytest.raises(RuntimeError, match="no live process"):
        wait(handle)


def test_cancel_terminates_running_process(fake_nextflow, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_NEXTFLOW_SLEEP", "30")
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline()), config)
    try:
        assert handle.process is not None
        assert handle.process.poll() is None  # still running
        cancel(handle)
        returncode = handle.process.wait(timeout=10)
        assert returncode != 0  # terminated, not finished cleanly
        assert handle.process.poll() is not None
    finally:
        if handle.process and handle.process.poll() is None:
            handle.process.kill()
            handle.process.wait(timeout=5)


def test_cancel_on_finished_process_is_noop(fake_nextflow, tmp_path):
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline()), config)
    wait(handle, timeout_s=10)
    cancel(handle)  # must not raise


def _read_cmdline(pid: int) -> str | None:
    """Command line of ``pid`` via /proc, else ``ps``; ``None`` if unavailable."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        raw = b""
    if raw:
        return raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    try:
        return subprocess.check_output(
            ["ps", "-o", "command=", "-p", str(pid)], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def test_popen_without_shell(fake_nextflow, tmp_path, monkeypatch):
    """The launched process must be the fake binary itself, not a shell."""
    # Keep the fake launcher alive while its command line is read: an
    # already-exited process shows as "[nextflow] <defunct>" on Linux, which
    # would make the assertion below race the process exit.
    monkeypatch.setenv("FAKE_NEXTFLOW_SLEEP", "30")
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline()), config)
    try:
        assert handle.process is not None
        cmdline = _read_cmdline(handle.process.pid)
        if cmdline is None:
            pytest.skip("neither /proc nor ps can read process command lines here")
        # The fake script runs directly (macOS shows it as "/bin/bash <script>");
        # crucially there is no "sh -c <string>" wrapper → no shell=True.
        assert str(fake_nextflow) in cmdline
        assert " -c " not in cmdline
    finally:
        if handle.process and handle.process.poll() is None:
            handle.process.kill()
            handle.process.wait(timeout=5)


# ---------------------------------------------------------------- cmdline probe


def test_process_cmdline_probe_nonzero_rc_is_unknown(monkeypatch):
    """A non-zero ``ps`` exit is "not attributable" (``None``), not "gone" (``""``)."""
    monkeypatch.setattr(
        "loom.runner.nextflow.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, "", ""),
    )
    assert _process_cmdline(2_000_000_000) is None


def test_process_cmdline_successful_empty_output_is_empty(monkeypatch):
    """A successful probe with no output returns ``""`` (process exited / zombie)."""
    monkeypatch.setattr(
        "loom.runner.nextflow.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, "", ""),
    )
    assert _process_cmdline(2_000_000_000) == ""


# ---------------------------------------------------------------- cancel / registry (T6.2, T6.3)


def test_cancel_signals_process_group(fake_nextflow, tmp_path, monkeypatch):
    """cancel() must signal the process group (start_new_session), not just the pid."""
    monkeypatch.setenv("FAKE_NEXTFLOW_SLEEP", "30")
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline()), config)
    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "loom.runner.nextflow.os.killpg",
        lambda pgid, sig: killpg_calls.append((pgid, sig)),
    )
    try:
        cancel(handle)
        assert len(killpg_calls) == 1
        pgid, sig = killpg_calls[0]
        # start_new_session=True → the launcher is its own group leader.
        assert pgid == handle.process.pid
        assert sig == signal.SIGTERM
    finally:
        if handle.process and handle.process.poll() is None:
            handle.process.kill()
            handle.process.wait(timeout=5)


def test_cancel_falls_back_to_terminate_when_killpg_fails(fake_nextflow, tmp_path, monkeypatch):
    def _raise(pgid, sig):
        raise PermissionError(f"no permission for group {pgid}")

    monkeypatch.setenv("FAKE_NEXTFLOW_SLEEP", "30")
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline()), config)
    monkeypatch.setattr("loom.runner.nextflow.os.killpg", _raise)
    try:
        cancel(handle)  # must not raise — falls back to process.terminate()
        assert handle.process.poll() is not None or handle.process.wait(timeout=10) != 0
    finally:
        if handle.process and handle.process.poll() is None:
            handle.process.kill()
            handle.process.wait(timeout=5)


def test_active_run_registration_is_removed_after_wait(fake_nextflow, tmp_path):
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline()), config)
    try:
        assert get_active_run(handle.run_id) is handle
    finally:
        wait(handle, timeout_s=10)
    assert get_active_run(handle.run_id) is None


def test_unregister_run_is_idempotent(fake_nextflow, tmp_path):
    config = make_config(fake_nextflow, tmp_path)
    handle = run_pipeline(make_request(make_pipeline()), config)
    try:
        unregister_run(handle.run_id)
        unregister_run(handle.run_id)  # must not raise
        assert get_active_run(handle.run_id) is None
    finally:
        wait(handle, timeout_s=10)


def test_wait_escalates_to_sigkill_when_sigterm_is_ignored(tmp_path, monkeypatch):
    """A JVM that ignores SIGTERM must still be gone when wait() returns."""
    script = tmp_path / "stubborn-nextflow"
    script.write_text(
        textwrap.dedent(
            """\
            #!/bin/bash
            if [ "$1" = "-version" ]; then
              printf 'N E X T F L O W  version 23.10.0 build 5888\\n'
              exit 0
            fi
            trap '' TERM
            sleep 60
            """
        ),
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setattr("loom.runner.nextflow.CANCEL_GRACE_S", 0.2)
    config = NextflowConfig(
        nextflow_path=str(script), profile="docker", work_dir=str(tmp_path / "work")
    )
    handle = run_pipeline(make_request(make_pipeline()), config)
    with pytest.raises(TimeoutError):
        wait(handle, timeout_s=0.3)
    assert handle.process is not None
    assert handle.process.poll() is not None


# --- #plan-31: child env allowlist (B1/B27, S1) -------------------------------


def test_nextflow_child_env_excludes_server_secrets_and_keeps_the_allowlist(tmp_path, monkeypatch):
    """A real child process sees PATH/HOME/TMPDIR/NXF_*/JAVA_* but no secrets."""
    record = tmp_path / "child-env.txt"
    binary = tmp_path / "nextflow-env"
    binary.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/bash
            env > "{record}"
            exit 0
            """
        ),
        encoding="utf-8",
    )
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    for name, value in {
        "AUDIT_SECRET_TOKEN": "s3cr3t-do-not-leak",
        "OPENAI_API_KEY": "sk-audit-canary",
        "LOOM_API_TOKEN": "loom-audit-canary",
        "NXF_AUTH_TOKEN": "nxf-token-canary",
        "JAVA_SECRET_KEY": "java-key-canary",
        "NXF_AUDIT_FLAG": "nxf-kept",
        "JAVA_AUDIT_FLAG": "java-kept",
        "NXF_OPTS": "-Dnxf.kept=true",
        "JAVA_HOME": "/opt/java-home",
        "TMPDIR": str(tmp_path / "tmp"),
        "LC_ALL": "C",
    }.items():
        monkeypatch.setenv(name, value)
    config = NextflowConfig(nextflow_path=str(binary), work_dir=str(tmp_path / "work"))

    handle = run_pipeline(make_request(make_pipeline()), config)

    assert wait(handle) == 0
    child = dict(
        line.split("=", 1)
        for line in record.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    for name in (
        "AUDIT_SECRET_TOKEN",
        "OPENAI_API_KEY",
        "LOOM_API_TOKEN",
        "NXF_AUTH_TOKEN",
        "JAVA_SECRET_KEY",
    ):
        assert name not in child, f"{name} leaked into the Nextflow child env"
    assert child["PATH"] == os.environ["PATH"]
    assert child["HOME"] == os.environ["HOME"]
    assert child["TMPDIR"] == str(tmp_path / "tmp")
    assert child["LC_ALL"] == "C"
    assert child["NXF_AUDIT_FLAG"] == "nxf-kept"
    assert child["JAVA_AUDIT_FLAG"] == "java-kept"
    assert child["NXF_OPTS"] == "-Dnxf.kept=true"
    assert child["JAVA_HOME"] == "/opt/java-home"


def test_run_pipeline_passes_an_explicit_env_to_popen(fake_nextflow, tmp_path, monkeypatch):
    """The launcher hands Popen an env mapping, not the inherited os.environ."""
    captured: dict[str, object] = {}

    class FakeProcess:
        pid = 4242

    def fake_popen(command, **kwargs):
        captured["env"] = kwargs.get("env")
        return FakeProcess()

    monkeypatch.setattr("loom.runner.nextflow.subprocess.Popen", fake_popen)
    monkeypatch.setenv("AUDIT_SECRET_TOKEN", "canary")
    monkeypatch.setenv("NXF_KEEP", "kept")

    handle = run_pipeline(make_request(make_pipeline()), make_config(fake_nextflow, tmp_path))

    env = captured["env"]
    assert isinstance(env, dict), "Popen was called without an explicit env mapping"
    assert handle.process is not None and handle.process.pid == 4242
    assert "AUDIT_SECRET_TOKEN" not in env
    assert env["NXF_KEEP"] == "kept"
    assert env["PATH"] == os.environ["PATH"]


def test_run_pipeline_merges_explicit_env_overrides_without_secrets(
    fake_nextflow, tmp_path, monkeypatch
):
    """Step/env overrides (PATH, CONDA_PREFIX) travel explicitly; secrets never do."""
    captured: dict[str, object] = {}

    class FakeProcess:
        pid = 4242

    def fake_popen(command, **kwargs):
        captured["env"] = kwargs.get("env")
        return FakeProcess()

    monkeypatch.setattr("loom.runner.nextflow.subprocess.Popen", fake_popen)

    run_pipeline(
        make_request(make_pipeline()),
        make_config(fake_nextflow, tmp_path),
        env={
            "CONDA_PREFIX": "/opt/env",
            "STEP_VALUE": "v",
            "AUDIT_SECRET_TOKEN": "smuggled-canary",
        },
    )

    env = captured["env"]
    assert isinstance(env, dict)
    assert env["CONDA_PREFIX"] == "/opt/env"
    assert env["STEP_VALUE"] == "v"
    assert "AUDIT_SECRET_TOKEN" not in env


def test_build_run_env_is_the_shared_allowlist_seam(monkeypatch):
    """The single env builder is reusable by the launcher and pre-commands."""
    from loom.runner import nextflow as nf

    build = getattr(nf, "build_run_env", None)
    assert callable(build), "the shared build_run_env seam is missing"
    monkeypatch.setenv("AUDIT_SECRET_TOKEN", "canary")
    monkeypatch.setenv("NXF_KEEP", "kept")

    env = build({"CONDA_PREFIX": "/opt/env"})

    assert "AUDIT_SECRET_TOKEN" not in env
    assert env["NXF_KEEP"] == "kept"
    assert env["CONDA_PREFIX"] == "/opt/env"


def test_build_run_env_refuses_secret_names_inside_allowed_prefixes(monkeypatch):
    """NXF_*/JAVA_* are allowed families, not a bypass of the secret deny."""
    from loom.runner import nextflow as nf

    monkeypatch.setenv("NXF_AUTH_TOKEN", "nxf-token-canary")
    monkeypatch.setenv("JAVA_SECRET_KEY", "java-key-canary")
    monkeypatch.setenv("NXF_OPTS", "-Dnxf.kept=true")
    monkeypatch.setenv("JAVA_HOME", "/opt/java-home")

    env = nf.build_run_env()

    assert "NXF_AUTH_TOKEN" not in env
    assert "JAVA_SECRET_KEY" not in env
    assert env["NXF_OPTS"] == "-Dnxf.kept=true"
    assert env["JAVA_HOME"] == "/opt/java-home"


def test_check_nextflow_probe_also_uses_the_allowlist(fake_nextflow, tmp_path, monkeypatch):
    """The version probe starts a JVM too; it must not inherit server secrets."""
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(
            command, 0, "N E X T F L O W  version 23.10.0 build 5888\n", ""
        )

    monkeypatch.setattr("loom.runner.nextflow.subprocess.run", fake_run)
    monkeypatch.setenv("AUDIT_SECRET_TOKEN", "probe-canary")
    monkeypatch.setenv("NXF_KEEP", "kept")

    assert check_nextflow(make_config(fake_nextflow, tmp_path)) == "23.10.0"
    env = captured["env"]
    assert isinstance(env, dict), "the version probe inherited os.environ"
    assert "AUDIT_SECRET_TOKEN" not in env
    assert env["NXF_KEEP"] == "kept"
