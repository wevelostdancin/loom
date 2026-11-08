"""pin_reference: the agent pins a reference before a plan needs it (audit A8).

A pipeline that declares ``reference_required`` refuses to launch with a
PLACEHOLDER digest. The CLI already pins a reference from a URL or a local file;
this tool exposes the same operation to the agent, so a session can prepare its
reference as one approved step instead of failing at plan compilation.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import Field

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.references.pin import entry_name, pin_entry
from loom.registry.fetch import Fetcher
from loom.registry.references import PLACEHOLDER_SHA256, load_references

__all__ = ["PinReferenceArgs", "ReferenceTools"]


class PinReferenceArgs(ToolArgs):
    """Which reference to pin, and where its bytes are when they are local."""

    organism: str = Field(min_length=1)
    assembly: str = Field(min_length=1)
    source_release: str | None = None
    #: A local file or directory under the declared read roots.
    file: str | None = None


class ReferenceTools:
    """The pin_reference tool bound to one registry file and its read roots."""

    def __init__(
        self,
        *,
        registry_path: str | Path,
        read_roots: tuple[Path, ...] = (),
        fetcher: Fetcher | None = None,
    ) -> None:
        self._registry_path = Path(registry_path)
        self._read_roots = tuple(Path(root).resolve() for root in read_roots)
        self._fetcher = fetcher

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="pin_reference",
                description=(
                    "Pin a reference's sha256 before a pipeline needs it. Give the "
                    "organism/assembly (and source_release when several match); pass "
                    "file for a local reference under the read roots, otherwise the "
                    "registry locator is downloaded. Writes the pin into the registry."
                ),
                # A download or a registry write: the operator approves it.
                effect=ToolEffect.NETWORK,
                args_model=PinReferenceArgs,
                run=self.pin,
                parallel_safe=False,
            )
        )

    def pin(self, args: Mapping[str, Any]) -> ToolResult:
        """Pin one reference entry and report the digest that was written."""
        organism = str(args.get("organism") or "").strip()
        assembly = str(args.get("assembly") or "").strip()
        release = args.get("source_release")
        try:
            entries = load_references(self._registry_path)
        except (OSError, ValueError) as exc:
            return ToolResult(ok=False, error=f"cannot read the reference registry: {exc}")

        def exact(left: str, right: str) -> bool:
            return left.strip().casefold() == right.strip().casefold()

        def folded(left: str, right: str) -> bool:
            def key(value: str) -> str:
                return value.strip().casefold().replace("-", "_").replace(" ", "_")

            return key(left) == key(right)

        wanted_release = release.strip() if isinstance(release, str) else None
        matches = [
            entry
            for entry in entries
            if exact(entry.organism, organism)
            and exact(entry.assembly, assembly)
            and (not wanted_release or exact(entry.source_release, wanted_release))
        ]
        if not matches:
            # Same fallback the compiler applies, so the pin the model is told
            # to perform accepts the spelling the compiler accepted.
            matches = [
                entry
                for entry in entries
                if folded(entry.organism, organism)
                and folded(entry.assembly, assembly)
                and (not wanted_release or exact(entry.source_release, wanted_release))
            ]
        if not matches:
            known = ", ".join(entry_name(entry) for entry in entries) or "(registry is empty)"
            return ToolResult(
                ok=False,
                error=f"unknown reference {organism}/{assembly}; known: {known}",
            )
        if len(matches) > 1:
            # The release check runs before the digest dedupe: two unpinned
            # releases share the PLACEHOLDER marker, and collapsing them would
            # pin one of two references without saying which.
            releases = sorted({entry.source_release for entry in matches})
            if len(releases) > 1:
                return ToolResult(
                    ok=False,
                    error=(
                        f"ambiguous reference {organism}/{assembly}: pass source_release "
                        f"(one of: {', '.join(releases)})"
                    ),
                )
            digests = {entry.sha256.lower() for entry in matches}
            if len(digests) == 1 and PLACEHOLDER_SHA256.lower() not in digests:
                matches = [matches[0]]
            else:
                sources = ", ".join(sorted({entry.source for entry in matches}))
                return ToolResult(
                    ok=False,
                    error=(
                        f"ambiguous reference {organism}/{assembly} across sources: {sources}; "
                        "the registry must disambiguate"
                    ),
                )
        entry = matches[0]
        if entry.sha256 != PLACEHOLDER_SHA256:
            return ToolResult(
                ok=True,
                output=f"{entry_name(entry)} is already pinned: sha256={entry.sha256}",
                summary="reference already pinned",
                data={"name": entry_name(entry), "sha256": entry.sha256},
            )
        local = args.get("file")
        file: Path | None = None
        if isinstance(local, str) and local.strip():
            file = Path(local).resolve()
            if not any(file == root or root in file.parents for root in self._read_roots):
                return ToolResult(
                    ok=False, error=f"file is outside the declared read roots: {local}"
                )
        try:
            result = pin_entry(self._registry_path, entry, file=file, fetcher=self._fetcher)
        except (OSError, ValueError) as exc:
            return ToolResult(ok=False, error=f"pin failed: {exc}")
        return ToolResult(
            ok=True,
            output=f"pinned {result.name}: sha256={result.sha256} from {result.pinned_from}",
            summary=f"reference pinned ({result.name})",
            data={"name": result.name, "sha256": result.sha256, "pinned_from": result.pinned_from},
        )
