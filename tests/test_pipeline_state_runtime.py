"""Host capability decides whether a pipeline is advertised as runnable.

nf-core is no longer banned by a hardcoded prefix: the guide asks the host.
A missing launcher, a missing container engine and a missing network are three
different sentences, because each has a different fix.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from loom.execution.container_runtime import ContainerRuntime
from tests.test_runner_agent import make_service


def spec(pipeline: str, status: str = "approved"):
    return SimpleNamespace(status=status, nextflow=SimpleNamespace(pipeline=pipeline))


def test_nfcore_is_executable_when_the_host_can_run_it(tmp_path: Path) -> None:
    _config, _store, service = make_service(tmp_path)
    service._runtime_capability = ContainerRuntime(
        nextflow="/usr/bin/nextflow", engine="docker", network=True, profile="docker"
    )

    state, reason = service._pipeline_state(spec("nf-core/rnaseq"), tmp_path)

    assert (state, reason) == ("executable", "")


def test_nfcore_names_the_missing_launcher(tmp_path: Path) -> None:
    _config, _store, service = make_service(tmp_path)
    service._runtime_capability = ContainerRuntime()

    state, reason = service._pipeline_state(spec("nf-core/rnaseq"), tmp_path)

    assert state == "unavailable"
    assert "nextflow is not installed" in reason


def test_nfcore_names_the_missing_engine_and_network(tmp_path: Path) -> None:
    _config, _store, service = make_service(tmp_path)
    service._runtime_capability = ContainerRuntime(
        nextflow="/usr/bin/nextflow", engine=None, network=True, profile="conda"
    )
    assert "container engine" in service._pipeline_state(spec("nf-core/sarek"), tmp_path)[1]

    service._runtime_capability = ContainerRuntime(
        nextflow="/usr/bin/nextflow", engine="docker", network=False, profile="docker"
    )
    assert "network" in service._pipeline_state(spec("nf-core/sarek"), tmp_path)[1]


def test_a_local_container_script_needs_an_engine(tmp_path: Path) -> None:
    script = tmp_path / "local.nf"
    script.write_text("process X {\n container 'ubuntu:22.04'\n}\n", encoding="utf-8")
    _config, _store, service = make_service(tmp_path)

    service._runtime_capability = ContainerRuntime()
    assert service._pipeline_state(spec("local.nf"), tmp_path)[0] == "unavailable"

    service._runtime_capability = ContainerRuntime(engine="docker", profile="docker")
    assert service._pipeline_state(spec("local.nf"), tmp_path)[0] == "executable"


def test_a_draft_is_never_advertised(tmp_path: Path) -> None:
    _config, _store, service = make_service(tmp_path)

    assert service._pipeline_state(spec("nf-core/rnaseq", status="draft"), tmp_path) == (
        "draft",
        "not approved",
    )
