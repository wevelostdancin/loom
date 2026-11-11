"""Deployment guards for the Docker-in-Docker paper reproduction overlay.

Also maps the deployment env knobs onto LoomConfig (remote execution, Task 11).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from loom.core.config import LoomConfig

ROOT = Path(__file__).resolve().parents[1]


def test_reproduce_overlay_keeps_nxf_home_on_the_host_visible_path() -> None:
    """Nextflow stages module bin files from NXF_HOME into sibling containers.

    Docker Desktop cannot bind-mount a path that only exists inside the worker
    container. The overlay must therefore put NXF_HOME on the same host path
    that is already mounted and shared with the daemon.
    """
    overlay = yaml.safe_load((ROOT / "docker-compose.reproduce.yml").read_text(encoding="utf-8"))
    worker = overlay["services"]["worker"]

    assert any(str(entry).startswith("NXF_HOME=${PWD}") for entry in worker["environment"])
    assert "loom-nxf" not in overlay.get("volumes", {})


def test_runtime_image_ships_the_environment_manager() -> None:
    """Auto and Explore drive the same tools: the image must have the manager.

    Without a conda-family binary ``ensure_environment`` correctly refuses, and
    the agent reports "no conda" and falls back to hand-written parsers. The
    manager is therefore an image contract, not an optional extra.
    """
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    # The install shape, not just the word: deleting the RUN must fail the guard.
    assert re.search(r"micromamba-\$\{mamba_arch\}.*?sha256sum -c -", dockerfile, re.S)
    prefix_match = re.search(r"MAMBA_ROOT_PREFIX=(\S+)", dockerfile)
    assert prefix_match is not None
    prefix = prefix_match.group(1)
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    for service in ("api", "worker"):
        environment = compose["services"][service]["environment"]
        assert any(f"MAMBA_ROOT_PREFIX={prefix}" == str(entry) for entry in environment), service


def test_loom_nextflow_profile_env_maps_to_the_profile(monkeypatch) -> None:
    """The deployment profile for remote executors reaches NextflowConfig."""
    monkeypatch.setenv("LOOM_NEXTFLOW_PROFILE", "slurm")
    assert LoomConfig().nextflow.profile == "slurm"


def test_loom_nextflow_config_env_maps_to_the_config_file(monkeypatch, tmp_path) -> None:
    """The remote nextflow.config path reaches NextflowConfig (Task 11)."""
    path = str(tmp_path / "remote.config")
    monkeypatch.setenv("LOOM_NEXTFLOW_CONFIG", path)
    config = LoomConfig()
    assert config.nextflow.config_file == path
