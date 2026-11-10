"""Host capability detection for pipelines: nf-core and container scripts.

The decisions are pure and every probe is injected, so the whole matrix —
launcher, engine, network — is pinned without a container engine or a network
on the test host.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from loom.execution import container_runtime
from loom.execution.container_runtime import (
    ContainerRuntime,
    detect,
    nfcore_available,
    pipeline_state,
)


@dataclass(frozen=True)
class _Nextflow:
    pipeline: str


@dataclass(frozen=True)
class _Spec:
    nextflow: _Nextflow


def _spec(pipeline: str) -> _Spec:
    return _Spec(_Nextflow(pipeline))


def _which(paths: dict[str, str]) -> Callable[[str], str | None]:
    return lambda name: paths.get(name)


def _no_network() -> bool:
    raise AssertionError("the network must not be probed here")


READY = ContainerRuntime(
    nextflow="/usr/local/bin/nextflow", engine="docker", network=True, profile="docker"
)


# -- detect -----------------------------------------------------------------


def test_detect_reports_a_complete_runner() -> None:
    runtime = detect(
        which=_which({"nextflow": "/usr/local/bin/nextflow", "docker": "/usr/bin/docker"}),
        network_probe=lambda: True,
    )

    assert runtime == ContainerRuntime(
        nextflow="/usr/local/bin/nextflow",
        engine="docker",
        network=True,
        profile="docker",
    )


def test_podman_drives_the_docker_profile() -> None:
    runtime = detect(
        which=_which({"nextflow": "nf", "podman": "/usr/bin/podman"}),
        network_probe=lambda: True,
    )

    assert runtime.engine == "podman"
    assert runtime.profile == "docker"


def test_singularity_and_apptainer_drive_the_singularity_profile() -> None:
    for binary in ("singularity", "apptainer"):
        runtime = detect(
            which=_which({"nextflow": "nf", binary: f"/usr/bin/{binary}"}),
            network_probe=lambda: True,
        )

        assert runtime.engine == binary
        assert runtime.profile == "singularity"


def test_the_engine_preference_order_is_docker_first() -> None:
    """Docker Hub images run as-is; a host with both must report the primary."""
    runtime = detect(
        which=_which(
            {
                "nextflow": "nf",
                "docker": "/usr/bin/docker",
                "podman": "/usr/bin/podman",
                "singularity": "/usr/bin/singularity",
            }
        ),
        network_probe=lambda: True,
    )

    assert runtime.engine == "docker"


def test_a_launcher_without_an_engine_still_reports_conda() -> None:
    runtime = detect(which=_which({"nextflow": "nf"}), network_probe=lambda: True)

    assert runtime.nextflow == "nf"
    assert runtime.engine is None
    assert runtime.profile == "conda"
    assert runtime.network is True


def test_without_a_launcher_nothing_is_claimed_and_no_network_is_probed() -> None:
    """No Nextflow means no image is ever pulled: probing would be a stall.

    The engine is still reported (it is a host fact), but a profile without a
    launcher names nothing, and the network answer is not collected.
    """
    runtime = detect(
        which=_which({"docker": "/usr/bin/docker"}),
        network_probe=_no_network,
    )

    assert runtime.nextflow is None
    assert runtime.engine == "docker"
    assert runtime.network is False
    assert runtime.profile is None


def test_a_host_with_nothing_reports_nothing() -> None:
    runtime = detect(which=_which({}), network_probe=_no_network)

    assert runtime == ContainerRuntime()


def test_the_default_network_probe_answers_false_when_the_registry_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise OSError("no route to host")

    monkeypatch.setattr(container_runtime.socket, "create_connection", refuse)

    assert container_runtime._registry_reachable() is False


def test_the_default_network_probe_asks_the_registry_on_443(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    class _Socket:
        def __enter__(self) -> _Socket:
            return self

        def __exit__(self, *exc: Any) -> bool:
            return False

    def connect(address: tuple[str, int], timeout: float | None = None) -> _Socket:
        seen["address"] = address
        seen["timeout"] = timeout
        return _Socket()

    monkeypatch.setattr(container_runtime.socket, "create_connection", connect)

    assert container_runtime._registry_reachable() is True
    assert seen["address"] == (
        container_runtime.NETWORK_PROBE_HOST,
        container_runtime.NETWORK_PROBE_PORT,
    )
    assert seen["timeout"] == container_runtime.NETWORK_PROBE_TIMEOUT_S


# -- nf-core ----------------------------------------------------------------


def test_nfcore_names_the_launcher_first() -> None:
    assert nfcore_available(ContainerRuntime()) == (False, "nextflow is not installed")


def test_nfcore_names_the_missing_engine() -> None:
    runtime = ContainerRuntime(nextflow="nf", network=True, profile="conda")

    assert nfcore_available(runtime) == (
        False,
        "no container engine (docker/podman/singularity)",
    )


def test_nfcore_names_the_missing_network() -> None:
    runtime = ContainerRuntime(nextflow="nf", engine="docker", profile="docker")

    assert nfcore_available(runtime) == (False, "no network to pull images")


def test_nfcore_runs_when_the_whole_runner_exists() -> None:
    assert nfcore_available(READY) == (True, "")


# -- pipeline_state ---------------------------------------------------------


def test_an_nfcore_pipeline_is_executable_when_the_runner_exists() -> None:
    assert pipeline_state(_spec("nf-core/rnaseq"), Path("/registry"), READY) == (
        "executable",
        "",
    )


def test_an_nfcore_pipeline_names_the_missing_piece() -> None:
    state, reason = pipeline_state(_spec("nf-core/rnaseq"), Path("/registry"), ContainerRuntime())

    assert state == "unavailable"
    assert reason == "nextflow is not installed"


def test_a_container_free_local_script_keeps_the_historical_answer(tmp_path: Path) -> None:
    """The launcher question belongs to the runner, not to this capability check.

    A repo-local script without a container directive needs no engine and no
    network, so this module must not turn a previously runnable manifest into
    an unavailable one.
    """
    script = tmp_path / "pipeline.nf"
    script.write_text("process X { script: 'echo hi' }\n", encoding="utf-8")

    assert pipeline_state(_spec("pipeline.nf"), tmp_path, ContainerRuntime()) == ("executable", "")


def test_a_local_script_with_a_container_directive_needs_an_engine(tmp_path: Path) -> None:
    script = tmp_path / "pipeline.nf"
    script.write_text("process X {\n    container 'ubuntu:22.04'\n}\n", encoding="utf-8")

    bare = pipeline_state(_spec("pipeline.nf"), tmp_path, ContainerRuntime())
    with_engine = pipeline_state(_spec("pipeline.nf"), tmp_path, ContainerRuntime(engine="docker"))

    assert bare == ("unavailable", "no container engine (docker/podman/singularity)")
    assert with_engine == ("executable", "")


def test_an_absolute_script_path_is_used_as_is(tmp_path: Path) -> None:
    script = tmp_path / "absolute.nf"
    script.write_text("workflow { }\n", encoding="utf-8")

    state, _reason = pipeline_state(_spec(str(script)), Path("/elsewhere"), ContainerRuntime())

    assert state == "executable"


def test_a_missing_local_script_is_reported_by_name(tmp_path: Path) -> None:
    assert pipeline_state(_spec("gone.nf"), tmp_path, READY) == (
        "unavailable",
        "local script gone.nf is missing",
    )


def test_a_source_that_is_not_a_local_script_is_refused() -> None:
    assert pipeline_state(_spec("my-pipeline"), Path("/registry"), READY) == (
        "unavailable",
        "not a repo-local Nextflow script",
    )
