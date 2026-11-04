"""Workspace-scoped file tools: the agent cannot leave the session folder."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from loom.agent.tools.base import ToolEffect, ToolRegistry, ToolResult, ToolSpec

__all__ = ["WorkspaceFiles"]

_MAX_READ_CHARS = 20_000
_MAX_GLOB = 200
_MAX_GREP = 200
_MAX_GREP_BYTES = 2_000_000


class WorkspaceFiles:
    """File tools bound to one writable root (the session workspace)."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()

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

    def read_file(self, args: Mapping[str, Any]) -> ToolResult:
        try:
            path = self._path(args.get("path"))
            text = path.read_text(encoding="utf-8", errors="replace")
        except (ValueError, OSError) as exc:
            return ToolResult(ok=False, error=str(exc))
        if len(text) > _MAX_READ_CHARS:
            text = text[:_MAX_READ_CHARS] + f"\n… truncated at {_MAX_READ_CHARS} characters"
        return ToolResult(ok=True, output=text)

    def write_file(self, args: Mapping[str, Any]) -> ToolResult:
        content = args.get("content")
        if not isinstance(content, str):
            return ToolResult(ok=False, error="content must be a string")
        try:
            path = self._path(args.get("path"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        except (ValueError, OSError) as exc:
            return ToolResult(ok=False, error=str(exc))
        relative = self._relative(path)
        return ToolResult(ok=True, output=f"wrote {relative}", artifacts=(relative,))

    def list_dir(self, args: Mapping[str, Any]) -> ToolResult:
        try:
            path = self._path(args.get("path", "."))
            entries = sorted(path.iterdir(), key=lambda item: item.name.casefold())
        except (ValueError, OSError) as exc:
            return ToolResult(ok=False, error=str(exc))
        lines = [f"{entry.name}/" if entry.is_dir() else entry.name for entry in entries]
        return ToolResult(ok=True, output="\n".join(lines))

    def glob(self, args: Mapping[str, Any]) -> ToolResult:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            return ToolResult(ok=False, error="pattern is required")
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            return ToolResult(ok=False, error=f"pattern escapes the workspace: {pattern!r}")
        matches = sorted(self.root.glob(pattern), key=lambda item: item.as_posix())
        shown = [self._relative(item) for item in matches[:_MAX_GLOB]]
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
            root = self._path(args.get("path", "."))
        except (ValueError, re.error) as exc:
            return ToolResult(ok=False, error=str(exc))
        files = [root] if root.is_file() else sorted(root.rglob("*"))
        hits: list[str] = []
        for path in files:
            if len(hits) >= _MAX_GREP:
                break
            try:
                if not path.is_file() or path.stat().st_size > _MAX_GREP_BYTES:
                    continue
                text = path.read_text(encoding="utf-8", errors="strict")
            except (OSError, UnicodeDecodeError):
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    hits.append(f"{self._relative(path)}:{number}: {line.strip()}")
                    if len(hits) >= _MAX_GREP:
                        break
        return ToolResult(ok=True, output="\n".join(hits))

    def register(self, registry: ToolRegistry) -> None:
        """Add the five file tools to a registry (read tool, write tool)."""
        registry.register(
            ToolSpec(
                name="read_file",
                description="Read a UTF-8 text file inside the workspace.",
                effect=ToolEffect.READ,
                run=self.read_file,
                schema={"path": {"type": "string", "required": True}},
            )
        )
        registry.register(
            ToolSpec(
                name="write_file",
                description="Write a UTF-8 text file inside the workspace.",
                effect=ToolEffect.WRITE,
                run=self.write_file,
                schema={
                    "path": {"type": "string", "required": True},
                    "content": {"type": "string", "required": True},
                },
            )
        )
        registry.register(
            ToolSpec(
                name="list_dir",
                description="List the entries of a workspace directory.",
                effect=ToolEffect.READ,
                run=self.list_dir,
                schema={"path": {"type": "string"}},
            )
        )
        registry.register(
            ToolSpec(
                name="glob",
                description="Find workspace files by glob pattern (**/*.fastq.gz).",
                effect=ToolEffect.READ,
                run=self.glob,
                schema={"pattern": {"type": "string", "required": True}},
            )
        )
        registry.register(
            ToolSpec(
                name="grep",
                description="Search workspace files with a regular expression.",
                effect=ToolEffect.READ,
                run=self.grep,
                schema={
                    "pattern": {"type": "string", "required": True},
                    "path": {"type": "string"},
                },
            )
        )
