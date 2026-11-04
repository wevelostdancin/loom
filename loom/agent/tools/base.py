"""Tool contract: what the agent may call, and what each call may touch (§6)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

__all__ = ["ToolEffect", "ToolRegistry", "ToolResult", "ToolSpec"]


class ToolEffect(StrEnum):
    """What a tool may touch; drives approvals and (later) sandboxing."""

    READ = "read"
    WRITE = "write"
    COMPUTE = "compute"
    NETWORK = "network"
    SHELL = "shell"


@dataclass(frozen=True)
class ToolResult:
    """What one tool call produced: text for the model, files for the journal."""

    ok: bool
    output: str = ""
    artifacts: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class ToolSpec:
    """One callable tool: its prompt-facing description and its handler."""

    name: str
    description: str
    effect: ToolEffect
    run: Callable[[Mapping[str, Any]], ToolResult] = field(repr=False)
    schema: Mapping[str, Any] = field(default_factory=dict, repr=False)


class ToolRegistry:
    """The set of tools one agent run may call, keyed by name."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool {spec.name!r} is already registered")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec:
        try:
            return self._tools[name]
        except KeyError:
            raise KeyError(f"unknown tool {name!r}: known {sorted(self._tools)}") from None

    def specs(self) -> list[dict[str, Any]]:
        """OpenAI-style function declarations: the model needs the arguments."""
        result: list[dict[str, Any]] = []
        for spec in self._tools.values():
            schema = dict(spec.schema or {})
            required = [name for name, entry in schema.items() if entry.get("required")]
            properties = {
                name: {key: value for key, value in entry.items() if key != "required"}
                for name, entry in schema.items()
            }
            result.append(
                {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                    },
                }
            )
        return result
