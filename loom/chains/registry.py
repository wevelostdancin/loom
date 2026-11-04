"""Chain registry: load every chain and pick the one a profile asks for.

The session can execute a chain instead of a single pipeline
(docs/superpowers/specs/2026-11-04-planned-execution-design.md): the profile
already knows the data kind, so selection is deterministic — kind first,
organism scope only as a tie-breaker. An ambiguous choice returns ``None``:
guessing a chain here would run the wrong pipelines on the data.

A manifest that names ``chain: <id>`` is resolved by id instead
(:func:`load_chain_by_id`): with two chains of the same data kind there is no
automatic choice to make, and the id is the operator's decision.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from loom.chains.loader import load_chain
from loom.explore.models import ChainSpec, DataKind, DataProfile

__all__ = ["chains_dir", "load_chain_by_id", "load_chains", "select_chain"]

#: Sub-directory of a pipeline registry that holds the chain manifests.
_CHAINS_SUBDIR = "chains"


def chains_dir(registry_path: str | Path) -> Path:
    """Chain directory of a pipeline registry (``<registry>/chains``)."""
    return Path(registry_path) / _CHAINS_SUBDIR


def load_chains(chains_dir: str | Path) -> list[ChainSpec]:
    """Load every ``*.yaml`` chain of a registry directory, in file order.

    Raises:
        FileNotFoundError: the directory does not exist — a missing chain
            registry is a configuration error, not an empty registry.

    """
    directory = Path(chains_dir)
    if not directory.is_dir():
        raise FileNotFoundError(f"chain registry not found: {directory}")
    return [load_chain(path) for path in sorted(directory.glob("*.yaml"))]


def load_chain_by_id(registry_path: str | Path, chain_id: str) -> ChainSpec:
    """Load the chain a manifest names, or fail loudly (never guess).

    Args:
        registry_path: Pipeline registry root (chains live in ``chains/``).
        chain_id: Chain id from the analysis manifest.

    Returns:
        The chain with that id.

    Raises:
        FileNotFoundError: The registry has no chain directory — a
            configuration error, not an empty registry.
        ValueError: No chain has this id; the message lists the known ids.

    """
    chains = {chain.id: chain for chain in load_chains(chains_dir(registry_path))}
    try:
        return chains[chain_id]
    except KeyError:
        known = ", ".join(sorted(chains)) or "none"
        raise ValueError(f"unknown chain {chain_id!r}; known chains: {known}") from None


def _organism_key(value: str) -> str:
    """Normalize an organism name for comparison (case and spacing)."""
    return " ".join(value.split()).casefold()


def select_chain(profile: DataProfile, chains: Sequence[ChainSpec]) -> ChainSpec | None:
    """Pick the chain for a profile, or ``None`` when the choice is not obvious.

    Rules:

    * ``kind == unknown`` → no chain (nothing to match);
    * exactly one chain of the profile's kind → that chain (organism scope is
      advisory, not a hard filter);
    * several candidates → the one whose organism scope matches the profile's
      panel candidate; no match → ``None`` (never guess).

    """
    if profile.kind == DataKind.UNKNOWN:
        return None
    candidates = [chain for chain in chains if chain.data_kind == profile.kind]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    matched = {_organism_key(match.organism) for match in profile.organism_matches}
    if matched:
        for chain in candidates:
            if matched & {_organism_key(name) for name in chain.organism_scope}:
                return chain
    return None
