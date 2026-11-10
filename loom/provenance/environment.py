"""Sandbox research-environment facts for provenance (spec §7.2).

The sandbox composition is configuration, so provenance must record what the
run actually had: the configured module list plus the installed versions. The
versions are read from distribution metadata (``importlib.metadata.version``)
without importing the modules, so recording the environment stays cheap.
"""

from __future__ import annotations

import importlib.metadata
import json
from collections.abc import Sequence

from loom.core.config import LoomConfig


def sandbox_package_versions(packages: Sequence[str]) -> dict[str, str]:
    """Installed version per top-level module name.

    ``sklearn``/``Bio`` are import names whose distributions are named
    ``scikit-learn``/``biopython``, so the distribution is resolved through
    ``packages_distributions`` first. Modules that are not installed are
    omitted: the record must not invent a version.
    """
    distributions = importlib.metadata.packages_distributions()
    versions: dict[str, str] = {}
    for module in packages:
        top = module.split(".")[0]
        if top in versions:
            continue
        for distribution in distributions.get(top) or [top]:
            try:
                versions[top] = importlib.metadata.version(distribution)
            except importlib.metadata.PackageNotFoundError:
                continue
            break
    return versions


def sandbox_environment_facts(packages: Sequence[str]) -> dict[str, str]:
    """Provenance environment entries: the configured set and its versions.

    ``EnvironmentFact.value`` is a string, so the list and the mapping are
    JSON-encoded with sorted keys for a deterministic crate.
    """
    return {
        "sandbox_packages": json.dumps(list(packages)),
        "versions": json.dumps(sandbox_package_versions(packages), sort_keys=True),
    }


def environment_facts(config: LoomConfig) -> dict[str, str]:
    """Environment facts every run's provenance records.

    One builder for both finalizers: the planned path
    (:func:`loom.provenance.finalize.finalize_provenance`) and the agent loop,
    which builds its own facts in the runner service. The sandbox composition
    belongs to both — ``run_python`` only exists in the loop, so recording it on
    the planned path alone named a sandbox that path never uses.
    """
    return {
        "nextflow_profile": config.nextflow.profile,
        "nextflow_binary": config.nextflow.nextflow_path or "nextflow",
        **sandbox_environment_facts(config.sandbox_packages),
    }
