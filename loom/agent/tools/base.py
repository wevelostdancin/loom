"""Tool contract: what the agent may call, what it may touch, and what came back (§6).

Every tool declares a strict Pydantic argument model, and ToolDispatcher is the
only production invocation point: arguments are validated before a handler can
touch anything. Results stay structured so the journal, the model and (later)
the RunLedger read the same facts.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

__all__ = [
    "EFFECT_NOT_ALLOWED",
    "INVALID_ARGUMENTS",
    "TOOL_ERROR",
    "ImageRef",
    "ToolArgs",
    "ToolDispatcher",
    "ToolEffect",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
]

#: The model called a tool with arguments its schema refuses.
INVALID_ARGUMENTS = "invalid_arguments"
#: The tool's effect is outside what the dispatcher is allowed to execute.
EFFECT_NOT_ALLOWED = "effect_not_allowed"
#: The handler raised: a tool bug reported as a result, never as a crash.
TOOL_ERROR = "tool_error"


class ToolEffect(StrEnum):
    """What a tool may touch; drives approvals and (later) sandboxing."""

    READ = "read"
    WRITE = "write"
    COMPUTE = "compute"
    NETWORK = "network"
    SHELL = "shell"


class ToolArgs(BaseModel):
    """Base of every tool's argument model: strict types, no unknown keys.

    strict=True refuses coercion ("5" is not 5, 5 is not "x") and
    extra="forbid" refuses arguments the schema does not declare, so a malformed
    model call can never smuggle a parameter into a handler.
    """

    model_config = ConfigDict(strict=True, extra="forbid")


@dataclass(frozen=True)
class ImageRef:
    """One image a tool produced, as a file inside the session workspace.

    A tool that draws a plot saves it and says where: the provider can then
    hand the model the picture itself instead of the sentence "1 plot(s)".
    The path is workspace-relative (POSIX), so the files tool reads it too;
    the size is what the file header says, when it is a PNG.
    """

    path: str
    media_type: str = "image/png"
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class ToolResult:
    """What one tool call produced.

    output stays the model-facing text for compatibility. summary, data, run_id,
    error_code and full_output are additive structured facts: the provider sees
    the summary plus a reference to the full output instead of a giant dump, and
    the journal records the machine facts. images carries the plots a call drew
    (empty for every tool that draws nothing).
    """

    ok: bool
    output: str = ""
    summary: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    artifacts: tuple[str, ...] = ()
    run_id: str | None = None
    error_code: str | None = None
    error: str | None = None
    full_output: str | None = None
    images: tuple[ImageRef, ...] = ()

    @property
    def observation(self) -> str:
        """The provider-visible text: the output (or the error) plus a reference.

        A tool's summary is a short machine fact for the journal, not a
        replacement for what the model asked for: a database response or a
        Python stdout must reach the model even when the summary is set. When a
        full-output reference exists the body is the summary plus the reference
        (the full text is one read_file away), never the full dump itself.
        """
        if self.full_output:
            body = self.summary if self.ok else (self.error or self.summary or "")
            reference = f"[full output: {self.full_output}]"
            return f"{body}\n{reference}" if body else reference
        if self.ok:
            return self.output or self.summary
        return self.error or self.summary or ""


@dataclass(frozen=True)
class ToolSpec:
    """One callable tool: its prompt-facing description and its handler."""

    name: str
    description: str
    effect: ToolEffect
    args_model: type[BaseModel] = field(repr=False)
    run: Callable[[Mapping[str, Any]], ToolResult] = field(repr=False)
    #: May run concurrently with other parallel_safe calls in one model turn;
    #: mutating tools default to False and act as exclusive barriers (DSH-style).
    parallel_safe: bool = False

    def __post_init__(self) -> None:
        if not callable(self.run):
            raise TypeError(f"tool {self.name!r} needs a callable handler")
        model = self.args_model
        if not isinstance(model, type) or not issubclass(model, BaseModel):
            raise TypeError(f"tool {self.name!r} needs a Pydantic args model")
        config = model.model_config
        if config.get("strict") is not True or config.get("extra") != "forbid":
            raise TypeError(
                f"tool {self.name!r} needs a strict args model (strict=True, extra='forbid')"
            )


def _format_validation_error(exc: ValidationError) -> str:
    details = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"]) or "arguments"
        details.append(f"{location}: {error['msg']}")
    return f"invalid arguments ({'; '.join(details)})"


class ToolDispatcher:
    """The only place a tool handler is invoked: validate, authorize, run.

    allowed_effects bounds what this dispatcher may execute: P0 is a plain
    allow-list, and P1 effect policy / approvals build on the same seam.
    """

    def __init__(self, *, allowed_effects: frozenset[ToolEffect] = frozenset(ToolEffect)) -> None:
        self._allowed_effects = allowed_effects

    def run(self, spec: ToolSpec, arguments: Mapping[str, Any]) -> ToolResult:
        """Validate arguments against spec and invoke the handler."""
        if spec.effect not in self._allowed_effects:
            return ToolResult(
                ok=False,
                error_code=EFFECT_NOT_ALLOWED,
                error=f"effect {spec.effect.value!r} is not allowed for {spec.name}",
            )
        try:
            validated = self._validate(spec, arguments)
        except ValidationError as exc:
            return ToolResult(
                ok=False,
                error_code=INVALID_ARGUMENTS,
                error=_format_validation_error(exc),
            )
        return spec.run(validated)

    def _validate(self, spec: ToolSpec, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Private to the dispatcher: handlers only ever see validated values."""
        return spec.args_model.model_validate(arguments).model_dump()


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

    def effects(self) -> dict[str, ToolEffect]:
        """Effect by tool name: reconciliation classifies an unanswered call."""
        return {name: spec.effect for name, spec in self._tools.items()}

    def all(self) -> dict[str, ToolSpec]:
        """A read-only view of every registered spec, keyed by name.

        Delegation builds a narrower registry from this view; the returned dict
        is a copy, so a caller cannot register into the parent by mutating it.
        """
        return dict(self._tools)

    def specs(self) -> list[dict[str, Any]]:
        """OpenAI-style function declarations built from the args models."""
        result: list[dict[str, Any]] = []
        for spec in self._tools.values():
            parameters = dict(spec.args_model.model_json_schema())
            # "title" is prompt noise, not a validation keyword. additionalProperties
            # stays: the published schema must match extra="forbid" at runtime.
            parameters.pop("title", None)
            parameters.setdefault("required", [])
            result.append(
                {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": parameters,
                }
            )
        return result
