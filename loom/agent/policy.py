# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""Effect policy: hardline floors, workspace bounds and approval gates.

The policy answers one question before the dispatcher can touch anything: may
this call run, must a human approve it, or is it forbidden outright? It is
deterministic; an optional risk_assessor hook (an LLM, wired by the caller) only
adds findings and can never turn a DENY into an ALLOW.

The pilot shipped a hand-written classifier of shell flags: ~350 lines that
tried to prove whether `sed` was writing, whether `samtools` named an output
file, whether `awk` called `system()`. It could not keep up with the
bioinformatics toolbox (fastp, bwa, star, salmon, iqtree, diamond, hmmer,
prodigal, gatk ...) and it was never the real boundary: the boundary is the
platform sandbox, which confines every host process to the session workspace
with no network. The policy therefore decides by *containment*:

* the hardline floor and the deny-globs run first and no preset can widen them;
* a write must stay inside the session workspace;
* inside the sandbox a shell command runs without asking (``shell_mode=on``);
* without a working sandbox the preset falls back to asking, so an unwrapped
  host process is never started silently.

What is left of the old classifier is one honest heuristic: a fixed set of
plain readers with no shell metacharacters and no output flag runs without an
approval, and a pipe or an and-list runs when every stage is such a reader. It
does not claim to prove a command safe -- it only avoids asking about `ls`
and about reading the session's own files with `grep ... | wc -l`.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from loom.agent.guardrails import DEFAULT_GUARDRAILS, FREE_GUARDRAILS, GuardrailConfig
from loom.agent.tools.base import ToolEffect, ToolSpec

__all__ = [
    "HARDLINE_SHELL",
    "HITL_PROFILES",
    "READ_ONLY_SHELL_COMMANDS",
    "RUN_TOOL_NAME",
    "ApprovalRequired",
    "DiskBudget",
    "EffectPolicy",
    "HitlProfile",
    "PolicyAction",
    "PolicyDecision",
    "hitl_profile",
    "is_read_only_shell",
]

#: The shell gate the operator turns with one environment variable:
#: off denies every command, ask routes a non-read to an operator approval,
#: on allows commands outside the hardline floor (they still run inside the
#: platform sandbox, and without one the preset falls back to ask).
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

#: The tool whose arguments name a binary and an argv instead of a command line.
RUN_TOOL_NAME = "run_tool"

#: Commands whose plain form only reads. Deliberately small and boring: a name
#: that is not here asks, because its flags can write (sort -o), execute (awk
#: system(), sed e) or reach the network. A bio utility joins the set only with
#: its reading subcommands, and the output-flag check below still applies.
READ_ONLY_SHELL_COMMANDS = frozenset(
    {
        "bcftools",
        "bedtools",
        "cat",
        "cut",
        "df",
        "du",
        "grep",
        "head",
        "ls",
        "pwd",
        "rg",
        "samtools",
        "seqkit",
        "stat",
        "tail",
        "tree",
        "uname",
        "wc",
        "which",
    }
)

#: Shell syntax that makes a whole command line unprovable: redirection,
#: command substitution, expansion, escapes and line breaks. A pipe or an
#: and-list is split into stages first and judged stage by stage.
_UNSAFE_SHELL = ("$", "`", ">", "<", "\\", "\n", "\r", ";")

#: Flags that name an output file: a reader that writes is not a reader.
_OUTPUT_FLAGS = frozenset({"-o", "--output", "-O", "--out", "--outdir", "-out"})
_OUTPUT_PREFIXES = ("--output=", "--out=", "-out=")

#: Flags that run another program or load one: no classifier can see inside.
_UNSAFE_FLAG_PREFIXES = ("--pre", "--compress-program")

#: Tokens shlex emits for shell punctuation; a lone one means the command is
#: not a single plain call.
_SHELL_PUNCTUATION = frozenset("();<>|&")

#: Arguments that ask a tool for its version instead of doing work.
_VERSION_ARGS = frozenset({"--version", "-v", "-V", "version"})

#: The bio utilities whose *subcommands* decide whether they read or write:
#: `samtools view` prints, `samtools index` writes, and no output flag tells
#: the two apart. A subcommand outside its set asks, exactly like a flag.
_READ_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "samtools": frozenset(
        {
            "view",
            "flagstat",
            "idxstats",
            "stats",
            "head",
            "depth",
            "coverage",
            "mpileup",
            "quickcheck",
        }
    ),
    "bcftools": frozenset({"view", "stats", "query", "head", "gtcheck"}),
    "seqkit": frozenset({"stats", "head", "fx2tab", "seq", "grep", "sum", "translate", "subseq"}),
    "bedtools": frozenset(
        {
            "intersect",
            "sort",
            "merge",
            "subtract",
            "closest",
            "coverage",
            "genomecov",
            "bamtobed",
            "bedtobam",
            "map",
            "multicov",
            "jaccard",
            "reldist",
            "cluster",
            "window",
            "expand",
            "shift",
            "slop",
            "makewindows",
        }
    ),
}


def _read_only_stages(text: str) -> list[str] | None:
    """The stages of a command line whose every stage may be a plain read.

    A pipe or an and-list is the only compound form a read may use: each stage
    is judged on its own. The shell's other list operators stay refused -- ";"
    and a lone "&" separate a command this classifier never sees, "||" runs a
    fallback branch and "|&" a background pipe -- as do redirection, command
    substitution, expansion and an escape. An empty stage (a trailing or
    doubled separator) is refused too, because it hides a command.
    """
    if not text or any(char in text for char in _UNSAFE_SHELL):
        return None
    if "||" in text or "|&" in text:
        return None
    stages = [stage.strip() for stage in text.replace("&&", "|").split("|")]
    if any(not stage for stage in stages):
        return None
    return stages


def _is_read_only_command(text: str) -> bool:
    """True when one plain command is a known reader and names no output file."""
    try:
        tokens = shlex.split(text)
    except ValueError:
        return False
    if not tokens:
        return False
    # A lone bracket or separator token means this is not one plain call.
    if any(token and all(char in _SHELL_PUNCTUATION for char in token) for token in tokens):
        return False
    name, rest = tokens[0], tokens[1:]
    if name not in READ_ONLY_SHELL_COMMANDS:
        return False
    if name in _READ_SUBCOMMANDS:
        if not rest:
            return False
        if rest[0] in _VERSION_ARGS:
            return True
        if rest[0] not in _READ_SUBCOMMANDS[name]:
            return False
    if any(token.startswith(_UNSAFE_FLAG_PREFIXES) for token in rest):
        return False
    return not any(token in _OUTPUT_FLAGS or token.startswith(_OUTPUT_PREFIXES) for token in rest)


def is_read_only_shell(command: str) -> bool:
    """True when a command is a plain read: a known reader and no output flag.

    A pipe or an and-list is a read only when every stage is such a plain read:
    `grep -c x file | wc -l` reads the session's own files, while `grep x f |
    tee out` writes and `echo hi | sh` executes.

    A heuristic, not a proof. It never claims that an unknown command is safe:
    an unknown name, a shell metacharacter, an unparsable quoting or an output
    flag all answer False, which routes the call to the operator.
    """
    stages = _read_only_stages(command.strip())
    if stages is None:
        return False
    return all(_is_read_only_command(stage) for stage in stages)


def _shell_text(arguments: Mapping[str, Any]) -> str:
    """The command line of a shell-shaped call: a command, or a binary + argv.

    `run_tool` names a binary and its arguments instead of a command line; the
    floor and the read-only check must see the same text either way, so the two
    spellings are folded into one string here.
    """
    command = arguments.get("command")
    if isinstance(command, str) and command.strip():
        return command
    tool = arguments.get("tool")
    parts: list[str] = [tool] if isinstance(tool, str) and tool.strip() else []
    argv = arguments.get("args")
    if isinstance(argv, (list, tuple)):
        parts.extend(str(item) for item in argv)
    return " ".join(parts)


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
        ask_effects: Effects that need an operator approval. Empty by default:
            containment, not permission, is what bounds an autonomous run.
        deny_globs: Path globs that are always refused.
        allow_globs: Path globs that skip an otherwise-required approval.
        ask_tools: Tool names that always ask, regardless of their effect
            (Explore mode gates run_plan only when the operator asks for it).
        shell_mode: The LOOM_AGENT_SHELL gate: "off" denies every command,
            "ask" requests approval for every command that is not a plain read,
            "on" allows commands outside the hardline floor. None reads the
            environment at construction time; an unset variable counts as
            "ask".
        sandbox_available: Whether the platform wrapper (sandbox-exec/bwrap)
            can actually run a command. False means the free preset falls back
            to its ask gate; None means the caller did not probe the host, so
            the declared gate stands unchanged.
        risk_assessor: Optional untrusted-input-aware risk hook. It only adds
            findings and risk; a DENY from the floors is final.
    """

    workspace: Path
    ask_effects: frozenset[ToolEffect] = frozenset()
    deny_globs: tuple[str, ...] = ()
    allow_globs: tuple[str, ...] = ()
    ask_tools: frozenset[str] = frozenset()
    #: A grant the operator already gave for this exact call (the "session"
    #: choice of an approval). Only ever skips an ASK: floors and deny-globs are
    #: evaluated before it, so a grant cannot widen the hardline policy.
    grants: Callable[[str, Mapping[str, Any]], bool] | None = field(default=None)
    risk_assessor: Callable[[str, Mapping[str, Any]], str] | None = field(default=None)
    shell_mode: str | None = None
    sandbox_available: bool | None = None

    def __post_init__(self) -> None:
        self.workspace = Path(self.workspace).resolve()
        self.deny_globs = _globs(self.deny_globs)
        self.allow_globs = _globs(self.allow_globs)
        if self.shell_mode is None:
            self.shell_mode = (os.environ.get(SHELL_MODE_ENV, "") or "ask").strip().lower()
        if self.shell_mode not in SHELL_MODES:
            allowed = "/".join(SHELL_MODES)
            raise ValueError(f"{SHELL_MODE_ENV} must be one of {allowed}, got {self.shell_mode!r}")

    def check(
        self, spec: ToolSpec, arguments: Mapping[str, Any], justification: str | None = None
    ) -> PolicyDecision:
        """Classify one call; never executes anything."""
        denied = self._denied_path(arguments)
        if denied is not None:
            return denied

        # A model-supplied justification never widens the policy: only the
        # operator's grant (checked in _ask) turns an ASK into an ALLOW.
        del justification

        if spec.name in self.ask_tools:
            return self._ask(
                spec.name,
                arguments,
                risk="medium",
                findings=(f"{spec.name} requires operator approval in this mode",),
            )
        if spec.effect == ToolEffect.WRITE:
            return self._check_write(arguments, spec.name)
        if spec.effect == ToolEffect.SHELL:
            return self._check_shell(arguments, spec.name)
        if spec.effect == ToolEffect.NETWORK:
            return self._check_askable(spec.effect, arguments, risk="medium", tool=spec.name)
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

    def _check_write(self, arguments: Mapping[str, Any], tool: str) -> PolicyDecision:
        raw = arguments.get("path")
        if not isinstance(raw, str) or not raw:
            # A write without a path (skill_write names a skill, not a file) has
            # no target to check against the guards: ask the operator instead of
            # killing a legitimate effect. Hardline checks below stay final.
            return self._ask(
                tool,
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
                tool, arguments, risk="medium", findings=("write effect requires approval",)
            )
        return PolicyDecision(
            action=PolicyAction.ALLOW,
            risk="low",
            provenance="write inside the session workspace",
        )

    def _check_shell(self, arguments: Mapping[str, Any], tool: str) -> PolicyDecision:
        """The shell gate: floors, then the operator's switch, then containment."""
        text = _shell_text(arguments)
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
            if is_read_only_shell(text):
                return PolicyDecision(
                    action=PolicyAction.ALLOW,
                    risk="low",
                    provenance="read-only shell command",
                )
            return self._ask(tool, arguments, risk="high", findings=("shell requires approval",))
        return PolicyDecision(
            action=PolicyAction.ALLOW,
            risk="medium",
            provenance=f"shell runs inside the sandbox ({SHELL_MODE_ENV}=on)",
        )

    def _check_askable(
        self, effect: ToolEffect, arguments: Mapping[str, Any], *, risk: str, tool: str
    ) -> PolicyDecision:
        if effect in self.ask_effects:
            return self._ask(
                tool, arguments, risk=risk, findings=(f"{effect.value} requires approval",)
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
        """Ask for approval, unless the operator already granted this call class.

        The tool name, not the effect, keys the session grant: a grant covers a
        class of calls (a download source, the workspace shell, a workspace
        write), and looking it up by the effect name made every grant miss and
        asked the operator again for the same class. The findings still name the
        effect the operator is approving.
        """
        if self.grants is not None and self.grants(tool, arguments):
            return PolicyDecision(
                action=PolicyAction.ALLOW,
                risk=risk,
                findings=findings,
                provenance="granted for this session",
            )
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


@dataclass(frozen=True)
class HitlProfile:
    """One autonomy preset: what asks, what stops, what the budgets are.

    Floors are deliberately absent: HARDLINE_SHELL and the deny-globs run
    before every profile's gate, so no preset can widen them.

    Args:
        name: The preset name (free/smart/manual).
        ask_effects: Effects that still need an operator approval.
        ask_tools: Tool names that ask regardless of their effect (Explore
            gates run_plan only when the operator asks for the gate).
        guardrails: The failure ladder of a run under this profile.
        require_plan_approval: True when run_plan is gated.
        pause_each_step: Stop at every step boundary (the manual preset).
        shell_mode: The LOOM_AGENT_SHELL value the preset defaults to. An
            explicit environment value stays the final word: "off" is the
            operator's kill switch and no profile overrides it.
        step_budget_multiplier: Factor applied to the configured step budget.
        disk_budget_mb: Session cap on corpus plus downloads; 0 disables it.
        download_limit_mb: Session cap on downloads alone; 0 disables it.
    """

    name: str
    ask_effects: frozenset[ToolEffect]
    ask_tools: frozenset[str]
    guardrails: GuardrailConfig
    require_plan_approval: bool = False
    pause_each_step: bool = False
    shell_mode: str = "ask"
    step_budget_multiplier: int = 1
    disk_budget_mb: int = 0
    download_limit_mb: int = 0

    def policy(
        self,
        *,
        workspace: Path,
        ask_effects: frozenset[ToolEffect] | None = None,
        deny_globs: tuple[str, ...] = (),
        allow_globs: tuple[str, ...] = (),
        grants: Callable[[str, Mapping[str, Any]], bool] | None = None,
        risk_assessor: Callable[[str, Mapping[str, Any]], str] | None = None,
        sandbox_available: bool | None = None,
    ) -> EffectPolicy:
        """The session policy of this profile.

        ask_effects overrides the preset (the operator's LOOM_AGENT_ASK_EFFECTS);
        the free preset never asks, so it keeps its own empty set.

        sandbox_available is the caller's probe of the wrapper the shell tools
        will use. An unattended shell is safe only behind it: without a wrapper
        the gate falls back to "ask" instead of an unwrapped host process. An
        explicit LOOM_AGENT_SHELL stays the operator's word, as before.
        """
        explicit = os.environ.get(SHELL_MODE_ENV) or ""
        shell_mode = explicit or self.shell_mode
        if shell_mode == "on" and sandbox_available is False and not explicit:
            shell_mode = "ask"
        return EffectPolicy(
            workspace=workspace,
            ask_effects=self.ask_effects if ask_effects is None else ask_effects,
            ask_tools=self.ask_tools,
            deny_globs=deny_globs,
            allow_globs=allow_globs,
            grants=grants,
            risk_assessor=risk_assessor,
            shell_mode=shell_mode,
            sandbox_available=sandbox_available,
        )

    def step_budget(self, max_steps: int) -> int:
        """The session step budget under this profile (0 stays unlimited)."""
        return 0 if max_steps <= 0 else max_steps * self.step_budget_multiplier


HITL_PROFILES: dict[str, HitlProfile] = {
    # Auto's default: the agent works on its own. Containment does the
    # bounding -- the sandbox confines every process to the workspace, the
    # hardline floor stays final and the budgets cap the run -- so an effect
    # gate would only interrupt the work a human already asked for. The
    # operator can put a gate back with LOOM_AGENT_ASK_EFFECTS.
    "smart": HitlProfile(
        name="smart",
        ask_effects=frozenset(),
        ask_tools=frozenset(),
        guardrails=DEFAULT_GUARDRAILS,
        shell_mode="on",
    ),
    # The old "step by step" mode, now a preset of Auto: the drive pauses at
    # every step boundary, so the human sees each step before it happens.
    "manual": HitlProfile(
        name="manual",
        ask_effects=frozenset({ToolEffect.SHELL, ToolEffect.NETWORK}),
        ask_tools=frozenset(),
        guardrails=DEFAULT_GUARDRAILS,
        pause_each_step=True,
        shell_mode="ask",
    ),
    # Explore's default: no forced questions inside the workspace and the
    # session budgets; the floors and the disk caps do the containment.
    "free": HitlProfile(
        name="free",
        ask_effects=frozenset(),
        ask_tools=frozenset(),
        guardrails=FREE_GUARDRAILS,
        shell_mode="on",
        step_budget_multiplier=2,
    ),
}


def hitl_profile(
    name: str,
    *,
    require_plan_approval: bool | None = None,
    disk_budget_mb: int | None = None,
    download_limit_mb: int | None = None,
) -> HitlProfile:
    """The named preset with the operator's Explore overrides applied.

    The approval flag and the disk caps describe the Explore (free) envelope;
    the other presets keep their own gates and ignore them.
    """
    try:
        profile = HITL_PROFILES[name]
    except KeyError:
        known = sorted(HITL_PROFILES)
        raise ValueError(f"unknown HITL profile {name!r}: expected one of {known}") from None
    if profile.name != "free":
        return profile
    changes: dict[str, Any] = {}
    if require_plan_approval is not None:
        changes["require_plan_approval"] = require_plan_approval
        if require_plan_approval:
            changes["ask_tools"] = profile.ask_tools | {"run_plan"}
    if disk_budget_mb is not None:
        changes["disk_budget_mb"] = max(0, int(disk_budget_mb))
    if download_limit_mb is not None:
        changes["download_limit_mb"] = max(0, int(download_limit_mb))
    return replace(profile, **changes) if changes else profile


_MB = 1024 * 1024


@dataclass
class DiskBudget:
    """Session disk accounting for the free profile (spec §5.2).

    The corpus lives in the shared SQLite and downloads land in the workspace:
    both are session disk, so both count against disk_budget_mb.
    download_limit_mb is the separate, smaller cap of downloads alone -- a
    single raw dump must not be able to spend the whole session budget. 0 means
    "no cap" for either.

    corpus_bytes is a durable total (refreshed from the corpus store), while
    download_bytes accumulates one tool call at a time; a refused download is
    never counted.
    """

    disk_budget_mb: int = 0
    download_limit_mb: int = 0
    corpus_bytes: int = 0
    download_bytes: int = 0

    def __post_init__(self) -> None:
        self.disk_budget_mb = max(0, int(self.disk_budget_mb))
        self.download_limit_mb = max(0, int(self.download_limit_mb))
        self.corpus_bytes = max(0, int(self.corpus_bytes))
        self.download_bytes = max(0, int(self.download_bytes))

    @property
    def used_bytes(self) -> int:
        """Corpus plus downloads, the two halves of the session disk."""
        return self.corpus_bytes + self.download_bytes

    def set_corpus_bytes(self, size: int) -> None:
        """Replace the corpus half with the durable total (resume-safe)."""
        self.corpus_bytes = max(0, int(size))

    def add_download(self, size: int) -> None:
        """Count one written download; refuse it first with :meth:`refuse`."""
        self.download_bytes += max(0, int(size))

    def refuse(self, kind: str, size: int) -> str | None:
        """The refusal for charging size bytes of kind, or None.

        The caller charges only after the refusal is None, so a refused
        operation never moves the counter.
        """
        if kind not in {"corpus", "download"}:
            raise ValueError(f"unknown disk kind {kind!r}: expected corpus or download")
        size = max(0, int(size))
        if (
            kind == "download"
            and self.download_limit_mb
            and self.download_bytes + size > self.download_limit_mb * _MB
        ):
            return (
                "the session download budget is spent "
                f"({self.download_bytes // _MB} of {self.download_limit_mb} MB used)"
            )
        if self.disk_budget_mb and self.used_bytes + size > self.disk_budget_mb * _MB:
            return (
                "the session disk budget is spent "
                f"({self.used_bytes // _MB} of {self.disk_budget_mb} MB used)"
            )
        return None
