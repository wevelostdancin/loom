"""Host capability detection for Nextflow pipelines.

The pipeline catalog has to tell the model what this host can actually run, and
"cannot" is not a good enough answer: a missing launcher, a missing container
engine and a missing network are three different problems with three different
fixes. This module turns them into one probe and one sentence per case.

It is deliberately pure: one detection call plus pure decisions, no imports from
loom.server and no global state. The runner can therefore wire it in without
dragging the server layer along, and the tests pin every host combination by
injecting ``which`` and ``network_probe``.
"""

from __future__ import annotations

import shutil
import socket
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

__all__ = [
    "NETWORK_PROBE_HOST",
    "NETWORK_PROBE_PORT",
    "NETWORK_PROBE_TIMEOUT_S",
    "ContainerRuntime",
    "detect",
    "nfcore_available",
    "pipeline_state",
]

#: Registry the probe asks about. Docker Hub is the one an nf-core run reaches
#: first: Nextflow pulls every process image from it (or from a mirror
#: configured the same way), so a host that cannot reach it cannot run nf-core
#: even with the engine installed.
NETWORK_PROBE_HOST = "registry-1.docker.io"
NETWORK_PROBE_PORT = 443
#: Short on purpose: the probe runs while a prompt is built, and a slow network
#: already is the answer (unavailable) — waiting longer buys nothing.
NETWORK_PROBE_TIMEOUT_S = 1.5

#: Container engines Nextflow can drive, in preference order, with the Nextflow
#: profile each one needs. Docker and podman share the "docker" profile (podman
#: serves the docker API); singularity and apptainer share "singularity".
_ENGINES: tuple[tuple[str, str], ...] = (
    ("docker", "docker"),
    ("podman", "docker"),
    ("singularity", "singularity"),
    ("apptainer", "singularity"),
)

#: Nextflow profile for a host without a container engine: Nextflow still runs
#: conda-based processes, so the launcher alone is worth reporting.
_CONDA_PROFILE = "conda"


class _NextflowSpec(Protocol):
    """The slice of a manifest's nextflow section this module reads."""

    @property
    def pipeline(self) -> str: ...


class PipelineSpec(Protocol):
    """The slice of a registry manifest this module reads.

    Structural on purpose: importing loom.registry here would tie a pure
    capability check to the manifest models (and their pydantic validation).
    """

    @property
    def nextflow(self) -> _NextflowSpec: ...


@dataclass(frozen=True)
class ContainerRuntime:
    """What this host can run a pipeline with.

    Attributes:
        nextflow: Path of the nextflow launcher, or None when it is absent.
        engine: The container engine found on PATH ("docker", "podman",
            "singularity" or "apptainer"), or None.
        network: Whether an image registry is reachable from here.
        profile: The Nextflow profile matching the engine ("docker" or
            "singularity"); "conda" when Nextflow is installed but no engine
            is; None when Nextflow itself is missing — a profile without a
            launcher names nothing.
    """

    nextflow: str | None = None
    engine: str | None = None
    network: bool = False
    profile: str | None = None


def detect(
    *,
    which: Callable[[str], str | None] = shutil.which,
    network_probe: Callable[[], bool] | None = None,
) -> ContainerRuntime:
    """Probe the host once and report what it can run pipelines with.

    ``which`` and ``network_probe`` are injection seams: the decisions below
    are pure, and a test pins every host combination without a container
    engine or a network. The network is probed only when a launcher exists —
    without Nextflow no image is ever pulled, and the probe would be a 1.5 s
    stall on every prompt build for an answer nobody reads.

    Args:
        which: PATH lookup (``shutil.which`` by default).
        network_probe: Callable answering whether a registry is reachable;
            None uses :func:`_registry_reachable`.

    Returns:
        The detected runtime, with every field resolved (never a guess).
    """
    nextflow = which("nextflow")
    engine: str | None = None
    profile: str | None = None
    for binary, nextflow_profile in _ENGINES:
        if which(binary) is not None:
            engine = binary
            profile = nextflow_profile
            break
    if nextflow is None:
        # No launcher, no profile: "docker" would claim a capability the host
        # does not have.
        profile = None
    elif engine is None:
        profile = _CONDA_PROFILE
    network = (network_probe or _registry_reachable)() if nextflow is not None else False
    return ContainerRuntime(nextflow=nextflow, engine=engine, network=network, profile=profile)


def _registry_reachable() -> bool:
    """Whether a TCP connection to the image registry succeeds.

    A TCP connect is the cheapest honest signal: an HTTP answer would add a
    protocol to the question, and a timeout is a "no" either way.
    """
    try:
        with socket.create_connection(
            (NETWORK_PROBE_HOST, NETWORK_PROBE_PORT), timeout=NETWORK_PROBE_TIMEOUT_S
        ):
            return True
    except OSError:
        return False


def nfcore_available(runtime: ContainerRuntime) -> tuple[bool, str]:
    """Whether an nf-core pipeline can start, and why not when it cannot.

    All three requirements are hard: nf-core ships no scripts, it resolves
    every process to a container image (engine) it has to pull (network) from a
    launcher (Nextflow). Each failure gets its own sentence because each has a
    different fix, and the model reads the sentence.

    Returns:
        ``(True, "")`` when runnable, otherwise ``(False, reason)``.
    """
    if runtime.nextflow is None:
        return False, "nextflow is not installed"
    if runtime.engine is None:
        return False, "no container engine (docker/podman/singularity)"
    if not runtime.network:
        return False, "no network to pull images"
    return True, ""


def pipeline_state(
    spec: PipelineSpec, registry_root: Path, runtime: ContainerRuntime
) -> tuple[str, str]:
    """Whether one manifest can start here, and the reason it cannot.

    Two kinds of pipeline reach this check: an nf-core project (fetched and
    resolved by Nextflow, needs the whole runner) and a repo-local ``.nf``
    script, which needs its file to exist and — only when it pins a container
    image — an engine to run that image. A container-free local script keeps
    the historical answer: executable, because the launcher question is the
    runner's, not this module's.

    Returns:
        ``("executable", "")`` or ``("unavailable", reason)``, where the
        reason is a sentence the model can act on.
    """
    source = spec.nextflow.pipeline
    if source.startswith("nf-core/"):
        available, reason = nfcore_available(runtime)
        return ("executable", "") if available else ("unavailable", reason)
    if not source.endswith(".nf"):
        return "unavailable", "not a repo-local Nextflow script"
    script = Path(source)
    if not script.is_absolute():
        script = registry_root / script
    if not script.is_file():
        return "unavailable", f"local script {source} is missing"
    try:
        body = script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "unavailable", f"local script {source} is unreadable"
    has_container_directive = any(
        line.strip().startswith("container ") for line in body.splitlines()
    )
    # A pinned image is the script's own requirement: without an engine the
    # run fails at the first process, not at the launcher.
    if has_container_directive and runtime.engine is None:
        return "unavailable", "no container engine (docker/podman/singularity)"
    return "executable", ""
