"""Workspace-scoped file tools: the agent cannot leave the session folder."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from loom.agent.tools.base import (
    ToolArgs,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)

__all__ = ["WorkspaceFiles"]

_MAX_READ_CHARS = 20_000
_MAX_WRITE_CHARS = 1_000_000
_MAX_LIST = 500
_MAX_GLOB = 200
_MAX_GREP = 200
_MAX_GREP_BYTES = 2_000_000
_MAX_SCAN_FILES = 2_000
_MAX_SCAN_BYTES = 32_000_000
_SCAN_SECONDS = 5.0
#: Above this size read_file stops counting total lines and streams the page.
_READ_COUNT_MAX_BYTES = 2_000_000
#: One logical line is never materialised beyond this many characters.
_MAX_LINE_CHARS = 20_000


def _iter_capped_lines(handle: Any) -> Iterator[str]:
    """Yield logical lines, each capped: a huge single line cannot OOM a read."""
    while True:
        line = handle.readline(_MAX_LINE_CHARS + 1)
        if not line:
            return
        if len(line) > _MAX_LINE_CHARS and not line.endswith("\n"):
            # Consume the rest of this logical line without keeping it.
            while True:
                rest = handle.readline(_MAX_LINE_CHARS + 1)
                if not rest or rest.endswith("\n"):
                    break
            line = line[:_MAX_LINE_CHARS] + "…"
        yield line


class ReadFileArgs(ToolArgs):
    path: str
    # None distinguishes "not requested" from a page starting at line 1: the
    # dispatcher validates defaults into the arguments, so a plain int default
    # would make the legacy whole-file read unreachable.
    offset: int | None = None
    limit: int | None = None


class WriteFileArgs(ToolArgs):
    path: str
    content: str


class EditFileArgs(ToolArgs):
    path: str
    old_string: str
    new_string: str
    replace_all: bool = False


class ListDirArgs(ToolArgs):
    path: str = "."


class GlobArgs(ToolArgs):
    pattern: str


class GrepArgs(ToolArgs):
    pattern: str
    path: str = "."


class WorkspaceFiles:
    """File tools bound to one writable root (the session workspace)."""

    def __init__(self, root: str | Path, *, read_roots: tuple[Path, ...] = ()) -> None:
        self.root = Path(root).resolve()
        self.read_roots = tuple(Path(item).resolve() for item in read_roots)

    def _path(self, raw: Any) -> Path:
        if not isinstance(raw, str) or not raw:
            raise ValueError("path is required")
        candidate = Path(raw)
        if candidate.is_absolute():
            raise ValueError(f"paths are relative to the workspace: {raw!r}")
        resolved = (self.root / candidate).resolve()
        if resolved != self.root and self.root not in resolved.parents:
            raise ValueError(f"path escapes the workspace: {raw!r}")
        return resolved

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def _display(self, path: Path) -> str:
        """How a hit is named in a tool answer: workspace-relative when it can be.

        A read-only root is not under the workspace, so a match there has no
        workspace-relative name. Reporting the absolute path keeps the hit
        useful; raising ValueError (pathlib's refusal) would fail the whole
        call instead of answering it.
        """
        try:
            return self._relative(path)
        except ValueError:
            return str(path)

    def _read_path(self, raw: Any) -> Path:
        """Read paths may be absolute inside a declared read-only root."""
        if isinstance(raw, str) and Path(raw).is_absolute():
            resolved = Path(raw).resolve()
            if any(resolved == root or root in resolved.parents for root in self.read_roots):
                return resolved
            raise ValueError(f"path is outside the workspace: {raw!r}")
        return self._path(raw)

    def _contained(self, path: Path) -> bool:
        """Resolve symlinks before trusting a path: a link must not escape."""
        resolved = path.resolve()
        return resolved == self.root or self.root in resolved.parents

    def _allowed(self, path: Path) -> bool:
        """Workspace plus the declared read-only roots, after resolving links."""
        resolved = path.resolve()
        return any(
            resolved == root or root in resolved.parents for root in (self.root, *self.read_roots)
        )

    def _read_error(self, raw: Any, exc: OSError) -> ToolResult:
        reason = exc.strerror or "read failed"
        return ToolResult(ok=False, error=f"{raw}: {reason}")

    def read_file(self, args: Mapping[str, Any]) -> ToolResult:
        raw = args.get("path")
        # Backwards compatibility: no offset/limit means the legacy whole-file
        # read (raw text, one character budget), not a 200-line page.
        requested_offset = args.get("offset")
        requested_limit = args.get("limit")
        paged = requested_offset is not None or requested_limit is not None
        offset = max(1, int(requested_offset or 1))
        limit = max(1, int(requested_limit or 200))
        try:
            path = self._read_path(raw)
            size = path.stat().st_size
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc))
        except OSError as exc:
            return self._read_error(raw, exc)

        if not paged:
            try:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    text = handle.read(_MAX_READ_CHARS + 1)
            except OSError as exc:
                return self._read_error(raw, exc)
            if len(text) > _MAX_READ_CHARS:
                text = text[:_MAX_READ_CHARS] + f"\n… truncated at {_MAX_READ_CHARS} characters"
            return ToolResult(ok=True, output=text)

        start = offset - 1
        end = start + limit
        # Counting the total is what makes "of N lines" honest. A huge file is
        # streamed page by page instead of being loaded into memory whole, and
        # every line is capped so one giant line cannot materialise the file.
        count_total = size <= _READ_COUNT_MAX_BYTES
        selected: list[str] = []
        total = 0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for index, line in enumerate(_iter_capped_lines(handle)):
                    total = index + 1
                    if index < start:
                        continue
                    if index < end:
                        selected.append(line.rstrip("\r\n"))
                    elif not count_total:
                        break
        except OSError as exc:
            return self._read_error(raw, exc)

        output = "\n".join(f"L{idx}: {line}" for idx, line in enumerate(selected, start=offset))
        if len(output) > _MAX_READ_CHARS:
            output = output[:_MAX_READ_CHARS] + f"\n… truncated at {_MAX_READ_CHARS} characters"
        elif count_total and total > end:
            output += f"\n… truncated (showing {len(selected)} of {total} lines from L{offset})"
        elif not count_total and total >= end:
            output += f"\n… truncated (showing {len(selected)} lines from L{offset})"
        elif not selected:
            suffix = f"the file has {total} lines" if count_total else "no line here"
            output = f"(no lines at L{offset}: {suffix})"
        return ToolResult(ok=True, output=output)

    def write_file(self, args: Mapping[str, Any]) -> ToolResult:
        content = args.get("content")
        if not isinstance(content, str):
            return ToolResult(ok=False, error="content must be a string")
        if len(content) > _MAX_WRITE_CHARS:
            return ToolResult(
                ok=False,
                error=f"content is too large ({len(content)} > {_MAX_WRITE_CHARS} characters)",
            )
        raw = args.get("path")
        try:
            path = self._path(raw)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc))
        except OSError as exc:
            return self._read_error(raw, exc)
        relative = self._relative(path)
        return ToolResult(ok=True, output=f"wrote {relative}", artifacts=(relative,))

    def edit_file(self, args: Mapping[str, Any]) -> ToolResult:
        path_raw = args.get("path")
        old = args.get("old_string")
        new = args.get("new_string")
        replace_all = args.get("replace_all", False)

        if not isinstance(old, str) or not isinstance(new, str):
            return ToolResult(ok=False, error="old_string and new_string must be strings")
        if not old:
            return ToolResult(ok=False, error="old_string must not be empty")

        try:
            path = self._path(path_raw)
            raw_bytes = path.read_bytes()
            try:
                content = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                # Preserve bytes the UTF-8 decoder cannot represent:
                # surrogateescape round-trips them unchanged outside the span.
                content = raw_bytes.decode("utf-8", errors="surrogateescape")

            if old not in content:
                return ToolResult(ok=False, error=f"string not found: {old!r}")

            if not replace_all and content.count(old) > 1:
                return ToolResult(ok=False, error="multiple matches found; set replace_all=True")

            updated = content.replace(old, new) if replace_all else content.replace(old, new, 1)
            payload = updated.encode("utf-8", errors="surrogateescape")
            temporary = path.with_name(path.name + ".loom-edit.tmp")
            temporary.write_bytes(payload)
            os.replace(temporary, path)
            relative = self._relative(path)
            return ToolResult(ok=True, output=f"updated {relative}", artifacts=(relative,))
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc))
        except OSError as exc:
            return self._read_error(path_raw, exc)

    def list_dir(self, args: Mapping[str, Any]) -> ToolResult:
        raw = args.get("path", ".")
        try:
            path = self._read_path(raw)
            entries = sorted(path.iterdir(), key=lambda item: item.name.casefold())
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc))
        except OSError as exc:
            return self._read_error(raw, exc)
        lines = [
            f"{entry.name}/" if entry.is_dir() else entry.name for entry in entries[:_MAX_LIST]
        ]
        if len(entries) > _MAX_LIST:
            lines.append(f"… {len(entries) - _MAX_LIST} more entries")
        return ToolResult(ok=True, output="\n".join(lines))

    def glob(self, args: Mapping[str, Any]) -> ToolResult:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            return ToolResult(ok=False, error="pattern is required")
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            return ToolResult(ok=False, error=f"pattern escapes the workspace: {pattern!r}")
        matches = sorted(self.root.glob(pattern), key=lambda item: item.as_posix())
        shown = [
            self._relative(item) for item in matches[: _MAX_GLOB * 4] if self._contained(item)
        ][:_MAX_GLOB]
        return ToolResult(
            ok=True,
            output="\n".join(shown),
            artifacts=tuple(shown),
        )

    def grep(self, args: Mapping[str, Any]) -> ToolResult:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            return ToolResult(ok=False, error="pattern is required")
        try:
            regex = re.compile(pattern)
            root = self._read_path(args.get("path", "."))
        except (ValueError, re.error) as exc:
            return ToolResult(ok=False, error=str(exc))
        if not root.exists():
            return ToolResult(
                ok=False, error=f"{args.get('path', '.')}: no such path in the workspace"
            )
        files = [root] if root.is_file() else root.rglob("*")
        hits: list[str] = []
        skipped = 0
        scanned_files = 0
        scanned_bytes = 0
        deadline = time.monotonic() + _SCAN_SECONDS
        for path in files:
            if len(hits) >= _MAX_GREP or scanned_files >= _MAX_SCAN_FILES:
                break
            if time.monotonic() > deadline or scanned_bytes > _MAX_SCAN_BYTES:
                break
            try:
                if not path.is_file() or not self._allowed(path):
                    skipped += 1
                    continue
                size = path.stat().st_size
                if size > _MAX_GREP_BYTES:
                    skipped += 1
                    continue
                text = path.read_text(encoding="utf-8", errors="strict")
            except (OSError, UnicodeDecodeError):
                skipped += 1
                continue
            scanned_files += 1
            scanned_bytes += len(text)
            for number, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    hits.append(f"{self._display(path)}:{number}: {line.strip()}")
                    if len(hits) >= _MAX_GREP:
                        break
        output = "\n".join(hits)
        if skipped:
            output += f"\n(skipped {skipped} unreadable or outside files)"
        return ToolResult(ok=True, output=output)

    def register(self, registry: ToolRegistry) -> None:
        """Add the five file tools to a registry (read tool, write tool)."""
        registry.register(
            ToolSpec(
                name="read_file",
                description="Read a UTF-8 text file inside the workspace.",
                effect=ToolEffect.READ,
                args_model=ReadFileArgs,
                run=self.read_file,
                parallel_safe=True,
            )
        )
        registry.register(
            ToolSpec(
                name="write_file",
                description="Write a UTF-8 text file inside the workspace.",
                effect=ToolEffect.WRITE,
                args_model=WriteFileArgs,
                run=self.write_file,
            )
        )
        registry.register(
            ToolSpec(
                name="edit_file",
                description="Edit a UTF-8 text file inside the workspace.",
                effect=ToolEffect.WRITE,
                args_model=EditFileArgs,
                run=self.edit_file,
            )
        )
        registry.register(
            ToolSpec(
                name="list_dir",
                description="List the entries of a workspace directory.",
                effect=ToolEffect.READ,
                args_model=ListDirArgs,
                run=self.list_dir,
                parallel_safe=True,
            )
        )
        registry.register(
            ToolSpec(
                name="glob",
                description="Find workspace files by glob pattern (**/*.fastq.gz).",
                effect=ToolEffect.READ,
                args_model=GlobArgs,
                run=self.glob,
                parallel_safe=True,
            )
        )
        registry.register(
            ToolSpec(
                name="grep",
                description="Search workspace files with a regular expression.",
                effect=ToolEffect.READ,
                args_model=GrepArgs,
                run=self.grep,
                parallel_safe=True,
            )
        )
