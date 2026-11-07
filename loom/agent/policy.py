"""Effect policy: hardline floors, deny/allow globs and approval gates.

Hermes splits approvals into floors (hardline, user deny-globs, allowlist) and
an optional risk assessment. Loom already declares every tool's effect
(ToolSpec.effect); this module turns that declaration into a decision before the
dispatcher can touch anything.

The policy is deterministic. An optional risk_assessor hook (an LLM, wired by
the caller) only adds findings; it can never turn a DENY into an ALLOW.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from loom.agent.tools.base import ToolEffect, ToolSpec

__all__ = [
    "ApprovalRequired",
    "EffectPolicy",
    "PolicyAction",
    "PolicyDecision",
]

#: The shell gate the operator turns with one environment variable (spec §3.2):
#: off denies every command, ask (the default) routes it to an operator
#: approval, on allows commands outside the hardline floor.
SHELL_MODE_ENV = "LOOM_AGENT_SHELL"
SHELL_MODES = ("off", "ask", "on")

#: Commands no approval can authorize (the operator cannot override a floor).
HARDLINE_SHELL = (
    # rm aimed at the filesystem root: any mix of r/f/recursive/force flags
    # (clustered or separate, any order), the target being / or /* at the end.
    # The target is / or /* followed by end of line, a shell separator or
    # more arguments: "rm -rf /; echo x" still wipes the root.
    r"\brm\s+(?:-(?:[rRfF]{1,8}|-rec[a-z]*|-forc[a-z]*|-)\s+)+/\*?(?:\s|[;|&]|$)",
    r"\bfind\s+/\*?\s+-delete\b",
    r"\bfind\s+/\*?\s+-exec\s+rm\b",
    r"\bmkfs(?:\.|\s|$)",
    r"\bdd\s+[^\n]*\bof=/dev/(?:sd|nvme|disk)",
    r"\b(?:shutdown|reboot|halt|poweroff)\b",
    r":\(\)\s*\{[^}]*\}\s*;\s*:",
    r"\bchmod\s+-R\s+777\s+/",
    r">\s*/dev/(?:sd|nvme|disk)",
)


class PolicyAction(StrEnum):
    """What the loop may do with one tool call."""

    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


@dataclass(frozen=True)
class PolicyDecision:
    """The verdict for one call, with the evidence the operator will see."""

    action: PolicyAction
    risk: str = "low"
    findings: tuple[str, ...] = ()
    provenance: str = ""


class ApprovalRequired(RuntimeError):
    """Raised when the loop must stop for an operator effect approval."""

    def __init__(self, payload: Mapping[str, Any]) -> None:
        super().__init__("operator approval required for a tool effect")
        self.payload = dict(payload)


def _globs(raw: str | Sequence[str]) -> tuple[str, ...]:
    if isinstance(raw, str):
        return tuple(item.strip() for item in raw.split(",") if item.strip())
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _matches(patterns: Sequence[str], value: str) -> str | None:
    for pattern in patterns:
        if fnmatch.fnmatch(value, pattern):
            return pattern
    return None


@dataclass
class EffectPolicy:
    """Deterministic effect policy for one agent session.

    Args:
        workspace: The only directory a write may target.
        ask_effects: Effects that need an operator approval (default: shell and
            network; write and compute are allowed inside their own guards).
        deny_globs: Path globs that are always refused.
        allow_globs: Path globs that skip an otherwise-required approval.
        ask_tools: Tool names that always ask, regardless of their effect
            (Explore mode gates run_plan without gating a read-only REPL).
        shell_mode: The LOOM_AGENT_SHELL gate for shell commands: "off" denies
            every command, "ask" (the default) requests operator approval,
            "on" allows commands outside the hardline floor. None reads the
            environment at construction time; an unset variable counts as
            "ask" (spec §3.2).
        risk_assessor: Optional untrusted-input-aware risk hook. It only adds
            findings and risk; a DENY from the floors is final.
    """

    workspace: Path
    ask_effects: frozenset[ToolEffect] = frozenset({ToolEffect.SHELL, ToolEffect.NETWORK})
    deny_globs: tuple[str, ...] = ()
    allow_globs: tuple[str, ...] = ()
    ask_tools: frozenset[str] = frozenset()
    risk_assessor: Callable[[str, Mapping[str, Any]], str] | None = field(default=None)
    shell_mode: str | None = None

    def __post_init__(self) -> None:
        self.workspace = Path(self.workspace).resolve()
        self.deny_globs = _globs(self.deny_globs)
        self.allow_globs = _globs(self.allow_globs)
        if self.shell_mode is None:
            self.shell_mode = (os.environ.get(SHELL_MODE_ENV, "") or "ask").strip().lower()
        if self.shell_mode not in SHELL_MODES:
            raise ValueError(
                f"{SHELL_MODE_ENV} must be one of {'/'.join(SHELL_MODES)}, got {self.shell_mode!r}"
            )

    def check(self, spec: ToolSpec, arguments: Mapping[str, Any]) -> PolicyDecision:
        """Classify one call; never executes anything."""
        denied = self._denied_path(arguments)
        if denied is not None:
            return denied
        if spec.name in self.ask_tools:
            return self._ask(
                spec.name,
                arguments,
                risk="medium",
                findings=(f"{spec.name} requires operator approval in this mode",),
            )
        if spec.effect == ToolEffect.WRITE:
            return self._check_write(arguments)
        if spec.effect == ToolEffect.SHELL:
            return self._check_shell(arguments)
        if spec.effect == ToolEffect.NETWORK:
            return self._check_askable(spec.effect, arguments, risk="medium")
        return PolicyDecision(
            action=PolicyAction.ALLOW,
            risk="low",
            provenance=f"{spec.effect.value} effect has no external side effect",
        )

    def _denied_path(self, arguments: Mapping[str, Any]) -> PolicyDecision | None:
        """The user deny floor: a `path` argument is checked for every effect."""
        raw = arguments.get("path")
        if not isinstance(raw, str) or not raw:
            return None
        denied = _matches(self.deny_globs, raw)
        if denied is None:
            return None
        return PolicyDecision(
            action=PolicyAction.DENY,
            risk="high",
            findings=(f"path matches the deny list: {denied}",),
            provenance="user deny-glob",
        )

    def _check_write(self, arguments: Mapping[str, Any]) -> PolicyDecision:
        raw = arguments.get("path")
        if not isinstance(raw, str) or not raw:
            # A write without a path (skill_write names a skill, not a file) has
            # no target to check against the guards: ask the operator instead of
            # killing a legitimate effect. Hardline checks below stay final.
            return self._ask(
                "write",
                arguments,
                risk="medium",
                findings=("a write without a path requires operator approval",),
            )
        path = Path(raw)
        if path.is_absolute() or ".." in path.parts:
            return PolicyDecision(
                action=PolicyAction.DENY,
                risk="high",
                findings=(f"path escapes the workspace: {raw}",),
                provenance="hardline: path must stay inside the workspace",
            )
        allowed = _matches(self.allow_globs, raw)
        if allowed is not None:
            return PolicyDecision(
                action=PolicyAction.ALLOW,
                risk="low",
                provenance=f"path matches the allow list: {allowed}",
            )
        if ToolEffect.WRITE in self.ask_effects:
            return self._ask(
                "write", arguments, risk="medium", findings=("write effect requires approval",)
            )
        return PolicyDecision(
            action=PolicyAction.ALLOW,
            risk="low",
            provenance="write inside the session workspace",
        )

    def _check_shell(self, arguments: Mapping[str, Any]) -> PolicyDecision:
        command = arguments.get("command")
        text = command if isinstance(command, str) else ""
        for pattern in HARDLINE_SHELL:
            if re.search(pattern, text):
                return PolicyDecision(
                    action=PolicyAction.DENY,
                    risk="high",
                    findings=(f"command matches a hardline rule: {pattern}",),
                    provenance="hardline floor",
                )
        if self.shell_mode == "off":
            return PolicyDecision(
                action=PolicyAction.DENY,
                risk="high",
                findings=(f"shell is disabled ({SHELL_MODE_ENV}=off)",),
                provenance=f"{SHELL_MODE_ENV}=off",
            )
        if self.shell_mode == "ask":
            return self._ask("shell", arguments, risk="high", findings=("shell requires approval",))
        return PolicyDecision(
            action=PolicyAction.ALLOW,
            risk="medium",
            provenance=f"shell is allowlisted ({SHELL_MODE_ENV}=on)",
        )

    def _check_askable(
        self, effect: ToolEffect, arguments: Mapping[str, Any], *, risk: str
    ) -> PolicyDecision:
        if effect in self.ask_effects:
            return self._ask(
                effect.value, arguments, risk=risk, findings=(f"{effect.value} requires approval",)
            )
        return PolicyDecision(
            action=PolicyAction.ALLOW,
            risk=risk,
            provenance=f"{effect.value} is allowlisted",
        )

    def _ask(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        *,
        risk: str,
        findings: tuple[str, ...],
    ) -> PolicyDecision:
        extra: tuple[str, ...] = ()
        if self.risk_assessor is not None:
            try:
                note = self.risk_assessor(tool, arguments)
            except Exception:  # an assessor failure never blocks the floor
                note = ""
            if note:
                extra = (note,)
        return PolicyDecision(
            action=PolicyAction.ASK,
            risk=risk,
            findings=(*findings, *extra),
            provenance="operator approval required",
        )
