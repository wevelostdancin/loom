"""pin_reference: the agent pins a reference before a plan needs it (audit A8).

A pipeline that declares ``reference_required`` refuses to launch with a
PLACEHOLDER digest. The CLI already pins a reference from a URL or a local file;
this tool exposes the same operation to the agent, so a session can prepare its
reference as one approved step instead of failing at plan compilation.

A session may also bring a reference the curated registry never heard of: the
bytes sit in its workspace and the identity is the model's own. Registering the
entry (one atomic append to the registry) and pinning it is a single call, so
the plan that names the reference compiles right after it.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import Field, field_validator

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.network import Resolver, resolve_public_url
from loom.references.pin import entry_name, pin_entry
from loom.registry.fetch import Fetcher, safe_download
from loom.registry.references import PLACEHOLDER_SHA256, ReferenceEntry, load_references

__all__ = ["PinReferenceArgs", "ReferenceTools"]

#: Top-level dash list items of the registry file: one entry each.
_ENTRY_START = re.compile(r"^- ")
#: A ``key: value`` line, with its indentation.
_KEY_LINE = re.compile(r"^(?P<indent>\s*)(?P<key>[A-Za-z_][A-Za-z0-9_]*):")

#: The curation claim a registered entry carries: nothing reviewed the file the
#: session pinned, so it makes no quality claim beyond the neutral floor.
_REGISTERED_QUALITY: Literal["high", "medium", "low"] = "low"
#: The release a registered entry records when the model names none.
_REGISTERED_RELEASE = "v1"


class PinReferenceArgs(ToolArgs):
    """Which reference to pin, where its bytes are, and how a new entry looks."""

    organism: str = Field(min_length=1)
    assembly: str = Field(min_length=1)
    source_release: str | None = None
    #: A local file or directory under the declared read roots, or under the
    #: session workspace (a relative path resolves against the workspace).
    file: str | None = None
    #: The registry ``source`` of a newly registered entry: a database name,
    #: or "local" for bytes the session placed itself.
    source: str = Field(default="custom", min_length=1, max_length=200)
    #: The registry ``locator`` of a newly registered entry: a local path or an
    #: http(s) URL, hashed exactly like a registry-authored locator.
    locator: str | None = Field(default=None, max_length=2000)
    #: Nextflow parameter name -> path relative to the resolved reference root.
    params: dict[str, str] = Field(default_factory=dict)

    @field_validator("source")
    @classmethod
    def _source_is_a_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("a reference source must not be blank")
        return stripped

    @field_validator("locator")
    @classmethod
    def _locator_is_a_path_or_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        if "\x00" in stripped:
            raise ValueError("a locator must not contain NUL")
        return stripped

    @field_validator("params")
    @classmethod
    def _params_name_paths(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            if not key.strip() or not item.strip():
                raise ValueError("a params entry needs a non-empty parameter name and path")
            if "\x00" in key or "\x00" in item:
                raise ValueError("a params entry must not contain NUL")
        return value


class ReferenceTools:
    """The pin_reference tool bound to one registry file and its read roots."""

    def __init__(
        self,
        *,
        registry_path: str | Path,
        read_roots: tuple[Path, ...] = (),
        workspace: str | Path | None = None,
        fetcher: Fetcher | None = None,
        resolver: Resolver | None = None,
    ) -> None:
        self._registry_path = Path(registry_path)
        self._read_roots = tuple(Path(root).resolve() for root in read_roots)
        #: The session's own directory. A relative ``file`` resolves against it,
        #: and it is readable even when it is not one of the read roots: writes
        #: stay in the workspace, so a file the agent just wrote is exactly the
        #: reference it wants to pin.
        self._workspace = Path(workspace).resolve() if workspace is not None else None
        self._resolver = resolver
        self._fetcher: Fetcher = (
            fetcher if fetcher is not None else partial(safe_download, resolver=resolver)
        )

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="pin_reference",
                description=(
                    "Pin a reference's sha256 before a pipeline needs it. Give the "
                    "organism/assembly (and source_release when several match); pass "
                    "file for a local reference (a relative path is resolved against the "
                    "session workspace), otherwise the registry locator is downloaded. "
                    "An identity the registry does not hold yet is registered from that "
                    "file or locator (with source, source_release and params) and pinned. "
                    "Writes the pin into the registry."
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
        file, error = self._local_file(args.get("file"))
        if error is not None:
            return ToolResult(ok=False, error=error)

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
            return self._register(
                organism=organism,
                assembly=assembly,
                release=release,
                file=file,
                args=args,
                known=known,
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
        if file is None:
            self._require_public_locator(entry.locator)
        params = _params(args)
        if entry.sha256 != PLACEHOLDER_SHA256 and not params:
            return ToolResult(
                ok=True,
                output=f"{entry_name(entry)} is already pinned: sha256={entry.sha256}",
                summary="reference already pinned",
                data={"name": entry_name(entry), "sha256": entry.sha256},
            )
        try:
            if params:
                # The params are the mapping a plan resolves the reference
                # through: they land with the digest, so a later plan cannot
                # find one without the other.
                _write_params(self._registry_path, entry, params)
            result = pin_entry(self._registry_path, entry, file=file, fetcher=self._fetcher)
        except (OSError, ValueError) as exc:
            return ToolResult(ok=False, error=f"pin failed: {exc}")
        data: dict[str, Any] = {
            "name": result.name,
            "sha256": result.sha256,
            "pinned_from": result.pinned_from,
        }
        if params:
            data["params"] = dict(params)
        return ToolResult(
            ok=True,
            output=f"pinned {result.name}: sha256={result.sha256} from {result.pinned_from}",
            summary=f"reference pinned ({result.name})",
            data=data,
        )

    def _register(
        self,
        *,
        organism: str,
        assembly: str,
        release: object,
        file: Path | None,
        args: Mapping[str, Any],
        known: str,
    ) -> ToolResult:
        """Register an identity the registry does not hold yet, then pin it.

        The entry is appended, never rewritten: the registry's documentation and
        its curated entries survive, and the pin then goes through the same
        machinery a registry-authored entry uses (a URL locator is downloaded, a
        local file or directory is hashed once). Without bytes to hash there is
        nothing to register, so the unknown-reference refusal stays.
        """
        locator = args.get("locator")
        locator = locator.strip() if isinstance(locator, str) else None
        unknown = f"unknown reference {organism}/{assembly}"
        if file is None and not locator:
            return ToolResult(ok=False, error=f"{unknown}; known: {known}")
        if file is not None and not file.is_file() and not file.is_dir():
            return ToolResult(
                ok=False,
                error=f"{unknown} and {file} is not a readable file or directory; known: {known}",
            )
        release_text = str(release).strip() if isinstance(release, str) else ""
        try:
            if file is None:
                self._require_public_locator(locator)
            entry = ReferenceEntry(
                organism=organism,
                assembly=assembly,
                source=str(args.get("source") or "").strip() or "local",
                source_release=release_text or _REGISTERED_RELEASE,
                sha256=PLACEHOLDER_SHA256,
                annotation_quality=_REGISTERED_QUALITY,
                locator=locator,
                params=_params(args),
            )
        except ValueError as exc:
            return ToolResult(ok=False, error=f"cannot register {organism}/{assembly}: {exc}")
        try:
            _append_entry(self._registry_path, entry)
            result = pin_entry(self._registry_path, entry, file=file, fetcher=self._fetcher)
        except (OSError, ValueError) as exc:
            return ToolResult(ok=False, error=f"registration failed: {exc}")
        return ToolResult(
            ok=True,
            output=(
                f"registered {entry_name(entry)} (source={entry.source}, "
                f"release={entry.source_release}) and pinned it: "
                f"sha256={result.sha256} from {result.pinned_from}"
            ),
            summary=f"reference registered and pinned ({result.name})",
            data={
                "name": result.name,
                "sha256": result.sha256,
                "pinned_from": result.pinned_from,
                "registered": True,
                "source": entry.source,
                "source_release": entry.source_release,
                "params": dict(entry.params),
            },
        )

    def _require_public_locator(self, locator: str | None) -> None:
        """Refuse a private/internal http(s) locator before a write or a fetch.

        ``file://`` and plain local paths are deliberately left alone: they are
        the admin and in-workspace scenarios. Every http(s) locator is resolved
        with the agent's SSRF floor, which checks every DNS answer before the
        download is allowed to pin the connection.
        """
        if not locator or urlsplit(locator).scheme not in {"http", "https"}:
            return
        try:
            resolve_public_url(locator, resolver=self._resolver)
        except ValueError as exc:
            raise ValueError(f"refused locator {locator}: {exc}") from exc

    def _local_file(self, raw: object) -> tuple[Path | None, str | None]:
        """The local file a pin hashes, or the refusal that names why not.

        A relative path is workspace-relative (the session's own directory),
        never process-cwd-relative: the same call must name the same file in
        every process. The path must stay under the declared read roots or the
        workspace, so a pin cannot turn into a read of an arbitrary host file.
        """
        if not isinstance(raw, str) or not raw.strip():
            return None, None
        text = raw.strip()
        if "\x00" in text:
            return None, "file path must not contain NUL"
        candidate = Path(text)
        if not candidate.is_absolute() and self._workspace is not None:
            candidate = self._workspace / candidate
        file = candidate.resolve()
        roots = (*self._read_roots, *((self._workspace,) if self._workspace is not None else ()))
        if not any(file == root or root in file.parents for root in roots):
            return None, f"file is outside the declared read roots: {text}"
        return file, None


def _params(args: Mapping[str, Any]) -> dict[str, str]:
    """The Nextflow params a pin records: parameter name -> path under the root."""
    raw = args.get("params")
    if not isinstance(raw, Mapping):
        return {}
    return {str(key): str(value) for key, value in raw.items()}


def _append_entry(registry: Path, entry: ReferenceEntry) -> None:
    """Append one new entry to the registry, atomically.

    The file is only ever appended to: its documentation comments and every
    curated entry survive a registration, and a crash cannot leave half an entry
    behind (the new text is swapped in by one rename).
    """
    text = registry.read_text(encoding="utf-8")
    if text and not text.endswith("\n"):
        text += "\n"
    if text.strip():
        text += "\n"
    body = yaml.safe_dump(
        [entry.model_dump(mode="json")], sort_keys=False, allow_unicode=True, width=4096
    )
    _replace_text(registry, text + body)


def _replace_text(registry: Path, text: str) -> None:
    """Swap the registry file for new text in one rename.

    A launch re-reads this file on every attempt, and a half-written registry
    must never surface as "invalid YAML".
    """
    temporary = registry.with_name(f".{registry.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, registry)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _block_ranges(lines: Sequence[str]) -> list[tuple[int, int]]:
    """Line ranges (start, stop) of the registry's top-level entries."""
    starts = [index for index, line in enumerate(lines) if _ENTRY_START.match(line)]
    return list(zip(starts, [*starts[1:], len(lines)], strict=True))


def _entry_indent(block: Sequence[str]) -> str:
    """The indentation of one entry's own keys (the list item's children)."""
    for line in block:
        match = _KEY_LINE.match(line)
        if match:
            return match.group("indent")
    return ""


def _nested(line: str, indent: str) -> bool:
    """Whether a line is deeper than the entry's own keys (a nested block)."""
    return bool(line.strip()) and len(line) - len(line.lstrip()) > len(indent)


def _write_params(registry: Path, entry: ReferenceEntry, params: Mapping[str, str]) -> None:
    """Replace one entry's ``params:`` mapping, preserving the file's comments.

    The registry is edited at line level, like the pin itself: the entry is
    found by its 4-key identity, its old params block (the key line plus the
    deeper-indented lines under it) is replaced by the new mapping, and the file
    is swapped atomically.
    """
    text = registry.read_text(encoding="utf-8")
    trailing_newline = text.endswith("\n")
    lines = text.splitlines()
    identity = (entry.organism, entry.assembly, entry.source, entry.source_release)
    rendered = yaml.safe_dump(
        {"params": dict(params)}, sort_keys=True, allow_unicode=True, width=4096
    ).splitlines()
    for start, stop in _block_ranges(lines):
        block = lines[start:stop]
        try:
            parsed = yaml.safe_load("\n".join(block))
        except yaml.YAMLError:
            continue
        if not isinstance(parsed, list) or not parsed or not isinstance(parsed[0], dict):
            continue
        item = parsed[0]
        found = (
            item.get("organism"),
            item.get("assembly"),
            item.get("source"),
            item.get("source_release"),
        )
        if found != identity:
            continue
        indent = _entry_indent(block)
        params_at: int | None = None
        for index, line in enumerate(block):
            match = _KEY_LINE.match(line)
            if match and match.group("key") == "params" and match.group("indent") == indent:
                params_at = index
                break
        if params_at is None:
            # No params block yet: insert it after sha256, the anchor a pin uses.
            for index, line in enumerate(block):
                match = _KEY_LINE.match(line)
                if match and match.group("key") == "sha256" and match.group("indent") == indent:
                    params_at = index + 1
                    break
            if params_at is None:
                raise ValueError(f"{entry_name(entry)}: no 'sha256:' line in the registry entry")
            block[params_at:params_at] = [indent + line for line in rendered]
        else:
            end = params_at + 1
            last = params_at
            while end < len(block) and (not block[end].strip() or _nested(block[end], indent)):
                if block[end].strip():
                    last = end
                end += 1
            block[params_at : last + 1] = [indent + line for line in rendered]
        lines[start:stop] = block
        _replace_text(registry, "\n".join(lines) + ("\n" if trailing_newline else ""))
        return
    raise ValueError(f"{entry_name(entry)}: entry not found in {registry}")
