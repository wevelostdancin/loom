"""Workspace-scoped file tools: the agent cannot leave the session folder."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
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


class ReadFileArgs(ToolArgs):
    path: str


class WriteFileArgs(ToolArgs):
    path: str
    content: str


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
        try:
            path = self._read_path(raw)
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                text = handle.read(_MAX_READ_CHARS + 1)
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc))
        except OSError as exc:
            return self._read_error(raw, exc)
        if len(text) > _MAX_READ_CHARS:
            text = text[:_MAX_READ_CHARS] + f"\n… truncated at {_MAX_READ_CHARS} characters"
        return ToolResult(ok=True, output=text)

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
                    hits.append(f"{self._relative(path)}:{number}: {line.strip()}")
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
