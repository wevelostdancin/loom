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
    "RUN_TOOL_BINARIES",
    "RUN_TOOL_NAME",
    "ApprovalRequired",
    "DiskBudget",
    "EffectPolicy",
    "HitlProfile",
    "PolicyAction",
    "PolicyDecision",
    "hitl_profile",
    "is_read_only_shell",
    "is_read_only_tool",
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

#: Commands whose plain form only reads. The set is deliberately small and
#: explicit: anything not listed (python, bash, xargs, sudo, ...) keeps asking,
#: because its arguments can run code or write files.
READ_ONLY_SHELL_COMMANDS = frozenset(
    {
        "awk",
        "bcftools",
        "bedtools",
        "cat",
        "cut",
        "date",
        "df",
        "du",
        "env",
        "file",
        "find",
        "git",
        "grep",
        "head",
        "ls",
        "pwd",
        "rg",
        "samtools",
        "sed",
        "seqkit",
        "sort",
        "stat",
        "tail",
        "tree",
        "uname",
        "uniq",
        "wc",
        "which",
    }
)

#: The tool whose arguments name a binary and an argv instead of a command line.
RUN_TOOL_NAME = "run_tool"

#: Binaries the `run_tool` tool may start (spec §7.3): the bioinformatics
#: utilities whose reading subcommands the whitelists below already classify,
#: plus the searchers/aligners. The searchers are allowlisted but never count as
#: provable reads (see :func:`is_read_only_tool`): they stay a `bash` call under
#: the effect policy for anything not provably read-only.
RUN_TOOL_BINARIES = frozenset(
    {
        "bcftools",
        "bedtools",
        "blastn",
        "blastp",
        "blastx",
        "fastqc",
        "fasterq-dump",
        "fastq-dump",
        "makeblastdb",
        "minimap2",
        "samtools",
        "seqkit",
        "tblastn",
        "tblastx",
    }
)

#: Outside single quotes none of these is provably read-only: redirection
#: (`>`, `>>`, `2>`, `<`, `<<`, `<(cmd)`), command substitution
#: (`$(...)`), variable expansion (`find $X` can become `find -delete`),
#: escapes (a backslash-escaped quote hides the expansion from a quote scanner)
#: and line breaks (a second command).
_UNSAFE_SHELL = ("$", "`", ">", "<", "\\", "\n", "\r")

#: Separators a list or pipeline may use; every stage must still be read-only.
_SHELL_SEPARATORS = frozenset({"|", ";", "&&", "||", "&"})

#: Tokens shlex emits for shell punctuation; one that is not a separator above
#: (a subshell, `|&`, a stray bracket) makes the command unprovable.
_SHELL_PUNCTUATION = frozenset("();<>|&")

#: awk runs `system()` and pipes commands, while -f/-i/-l load a program or
#: library file this classifier cannot read.
_AWK_UNSAFE_SHORT = "filE"
_AWK_UNSAFE_LONG = ("--file", "--include", "--load", "--exec")
_AWK_UNSAFE_TEXT = ("system", "getline", "|", ">", "<")

#: sed's e command and the s///e|w flags execute or write, and -i/-f hide the
#: script or edit in place. A script that merely mentions e/E/w/W asks too:
#: proving which of those letters are commands is not worth the risk.
_SED_UNSAFE_SHORT = "efi"
_SED_UNSAFE_LONG = ("--in-place", "--file", "--expression")
_SED_UNSAFE_TEXT = re.compile(r"[eEwW]")

_GIT_READ_SUBCOMMANDS = frozenset({"status", "log", "diff", "show"})
_GIT_UNSAFE = ("--output", "-o", "--ext-diff", "--textconv")

_SORT_UNSAFE = ("-o", "--output", "--compress-program", "-T", "--temporary-directory")
_ENV_READ_ARGS = frozenset({"-0", "--null", "-i", "--ignore-environment"})


def _short_cluster_has(arg: str, letters: str) -> bool:
    """True when a short-option cluster (`-sf`, `-i.bak`) carries one letter."""
    return arg.startswith("-") and not arg.startswith("--") and bool(set(arg[1:]) & set(letters))


def _plain_args(_: Sequence[str]) -> bool:
    """Commands whose every argument is inert."""
    return True


def _find_args(args: Sequence[str]) -> bool:
    """find asks once a primary deletes, runs a command or writes a file."""
    unsafe = ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls")
    return not any(arg.startswith(flag) for arg in args for flag in unsafe)


def _awk_args(args: Sequence[str]) -> bool:
    """awk is read-only only without `system`, `getline`, a pipe or a program file."""
    if any(arg.startswith(_AWK_UNSAFE_LONG) for arg in args):
        return False
    if any(_short_cluster_has(arg, _AWK_UNSAFE_SHORT) for arg in args):
        return False
    return not any(marker in arg for arg in args for marker in _AWK_UNSAFE_TEXT)


def _sed_args(args: Sequence[str]) -> bool:
    """sed is read-only only with -n, no -i/-e/-f and no e/w in the script."""
    if not any(_short_cluster_has(arg, "n") or arg in ("--quiet", "--silent") for arg in args):
        return False
    if any(arg.startswith(_SED_UNSAFE_LONG) for arg in args):
        return False
    if any(_short_cluster_has(arg, _SED_UNSAFE_SHORT) for arg in args):
        return False
    script = next((arg for arg in args if not arg.startswith("-")), "")
    return _SED_UNSAFE_TEXT.search(script) is None


def _git_args(args: Sequence[str]) -> bool:
    """Only the read-only subcommands, and none of their output/exec options."""
    if not args or args[0] not in _GIT_READ_SUBCOMMANDS:
        return False
    return not any(arg.startswith(_GIT_UNSAFE) for arg in args[1:])


def _grep_args(args: Sequence[str]) -> bool:
    """grep reads; rg can run a preprocessor with --pre."""
    return not any(arg.startswith("--pre") for arg in args)


def _sort_args(args: Sequence[str]) -> bool:
    """sort writes with -o and executes with --compress-program."""
    return not any(arg.startswith(_SORT_UNSAFE) for arg in args)


def _uniq_args(args: Sequence[str]) -> bool:
    """A second positional argument is uniq's output file."""
    return sum(1 for arg in args if not arg.startswith("-")) <= 1


def _tree_args(args: Sequence[str]) -> bool:
    return not any(arg.startswith(("-o", "--output")) for arg in args)


def _file_args(args: Sequence[str]) -> bool:
    return not any(arg == "--compile" or _short_cluster_has(arg, "C") for arg in args)


def _date_args(args: Sequence[str]) -> bool:
    return not any(_short_cluster_has(arg, "s") or arg.startswith("--set") for arg in args)


def _env_args(args: Sequence[str]) -> bool:
    """env executes the command that follows its options."""
    return all(arg in _ENV_READ_ARGS for arg in args)


#: Short flags of the bio utilities that name an output file. They match only as
#: a whole token (`-o out`, `-out out`, `-out=out`): a prefix match turned
#: blastn's `-outfmt 6` into an output file and a plain search into a writer.
_BIO_OUTPUT_FLAGS = frozenset({"-o", "-out"})

#: Long flags (and their value-carrying spellings) that name an output file.
_BIO_OUTPUT_PREFIXES = ("-out=", "--output", "--out-file", "--outdir", "-fo")

#: Subcommands of the bio utilities that only read (they print to stdout).
_SAMTOOLS_READ = frozenset(
    {"flagstat", "idxstats", "stats", "quickcheck", "head", "view", "depth", "coverage", "mpileup"}
)
_BCFTOOLS_READ = frozenset({"stats", "head", "query", "view", "gtcheck"})
_SEQKIT_READ = frozenset({"stats", "head", "fx2tab", "seq", "grep", "sum", "translate", "subseq"})
_BEDTOOLS_READ = frozenset(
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
        "getfasta",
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
)


def _bio_args(allowed: frozenset[str]) -> Callable[[Sequence[str]], bool]:
    """A bio utility reads only with a reading subcommand and no output flag.

    The whitelist is deliberately narrow: index building, sorting into a file
    and every other writer stays an ASK. A bare --version is always a read.
    """

    def check(args: Sequence[str]) -> bool:
        if len(args) == 1 and args[0] in {"--version", "-v", "version"}:
            return True
        if not args or args[0] not in allowed:
            return False
        return not any(
            arg in _BIO_OUTPUT_FLAGS or arg.startswith(_BIO_OUTPUT_PREFIXES) for arg in args
        )

    return check


_READ_ONLY_ARGS: dict[str, Callable[[Sequence[str]], bool]] = {
    "awk": _awk_args,
    "bcftools": _bio_args(_BCFTOOLS_READ),
    "bedtools": _bio_args(_BEDTOOLS_READ),
    "samtools": _bio_args(_SAMTOOLS_READ),
    "seqkit": _bio_args(_SEQKIT_READ),
    "date": _date_args,
    "env": _env_args,
    "file": _file_args,
    "find": _find_args,
    "git": _git_args,
    "grep": _grep_args,
    "rg": _grep_args,
    "sed": _sed_args,
    "sort": _sort_args,
    "tree": _tree_args,
    "uniq": _uniq_args,
}


def is_read_only_tool(tool: str, args: Sequence[str]) -> bool:
    """True only when one `run_tool` invocation is provably read-only.

    The proof is the shell classifier's: the binary must be on the run_tool
    allowlist *and* on READ_ONLY_SHELL_COMMANDS, where an argument whitelist
    decides. The searchers and aligners are deliberately absent from that set --
    `blastn -remote` sends the query to NCBI, `-query`/`-db` name any path, and
    `minimap2 -d` writes an index -- so an output-flag check cannot prove them
    read-only. run_tool therefore asks for exactly what bash asks for and never
    grants a read the shell gate refuses.
    """
    if tool not in RUN_TOOL_BINARIES or tool not in READ_ONLY_SHELL_COMMANDS:
        return False
    return _READ_ONLY_ARGS.get(tool, _plain_args)(list(args))


def _strip_single_quoted(text: str) -> str | None:
    """The text outside single quotes, or None when a quote is never closed.

    Bash expands and parses nothing inside single quotes, so
    `awk '{print $1}'` stays literal while the same `$` outside quotes is an
    expansion. Double quotes are tracked as well: a single quote inside them is
    literal, so `grep "a ' $(curl evil) '"` must not lose its substitution.
    """
    out: list[str] = []
    index = 0
    quote = ""
    while index < len(text):
        char = text[index]
        if quote == "'":
            if char == "'":
                quote = ""
            index += 1
            continue
        if char == "\\" and index + 1 < len(text):
            out.append(char)
            out.append(text[index + 1])
            index += 2
            continue
        if char == "'" and not quote:
            quote = "'"
            index += 1
            continue
        if char == '"':
            quote = "" if quote else '"'
            out.append(char)
            index += 1
            continue
        out.append(char)
        index += 1
    if quote:
        return None
    return "".join(out)


def _shell_stages(text: str) -> list[list[str]] | None:
    """Split a command into pipeline/list stages; None when it is unparsable."""
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars="();<>|&")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return None
    stages: list[list[str]] = [[]]
    for token in tokens:
        if token in _SHELL_SEPARATORS:
            stages.append([])
        elif token and all(char in _SHELL_PUNCTUATION for char in token):
            return None
        else:
            stages[-1].append(token)
    return stages


def _read_only_stage(tokens: Sequence[str]) -> bool:
    if not tokens:
        return False
    name = tokens[0]
    if name not in READ_ONLY_SHELL_COMMANDS:
        return False
    return _READ_ONLY_ARGS.get(name, _plain_args)(tokens[1:])


def is_read_only_shell(command: str) -> bool:
    """True only when every stage of `command` is provably read-only.

    Conservative by construction: redirection, command substitution, variable
    expansion, escapes, subshells, an unknown command or a stage that can write
    or execute returns False, so the caller keeps asking. A pipeline or a
    `;`/`&&`/`||` list is read-only only when every stage is.
    """
    text = command.strip()
    if not text:
        return False
    unquoted = _strip_single_quoted(text)
    if unquoted is None or any(char in unquoted for char in _UNSAFE_SHELL):
        return False
    stages = _shell_stages(text)
    if stages is None:
        return False
    live = [stage for stage in stages if stage]
    return bool(live) and all(_read_only_stage(stage) for stage in live)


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
            every command, "ask" (the default) requests operator approval for
            every command that is not provably read-only (see
            is_read_only_shell), "on" allows commands outside the hardline
            floor. None reads the environment at construction time; an unset
            variable counts as "ask" (spec §3.2).
        sandbox_available: Whether the platform wrapper (sandbox-exec/bwrap)
            can actually run a command. False means no shell effect may run
            unwrapped without an approval: the free preset falls back to its
            ask gate (spec §5). None means the caller did not probe the host,
            so the declared gate stands unchanged.
        risk_assessor: Optional untrusted-input-aware risk hook. It only adds
            findings and risk; a DENY from the floors is final.
    """

    workspace: Path
    ask_effects: frozenset[ToolEffect] = frozenset({ToolEffect.SHELL, ToolEffect.NETWORK})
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
            raise ValueError(
                f"{SHELL_MODE_ENV} must be one of {'/'.join(SHELL_MODES)}, got {self.shell_mode!r}"
            )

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
            return self._check_write(arguments)
        if spec.effect == ToolEffect.SHELL:
            return self._check_shell(arguments, tool=spec.name)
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

    def _check_shell(self, arguments: Mapping[str, Any], *, tool: str = "") -> PolicyDecision:
        if tool == RUN_TOOL_NAME:
            # run_tool names a binary and an argv instead of a command line.
            return self._check_run_tool(arguments)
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
            if is_read_only_shell(text):
                return PolicyDecision(
                    action=PolicyAction.ALLOW,
                    risk="low",
                    provenance="read-only shell command",
                )
            return self._ask("shell", arguments, risk="high", findings=("shell requires approval",))
        return PolicyDecision(
            action=PolicyAction.ALLOW,
            risk="medium",
            provenance=f"shell is allowlisted ({SHELL_MODE_ENV}=on)",
        )

    def _check_run_tool(self, arguments: Mapping[str, Any]) -> PolicyDecision:
        """The run_tool gate: the same order as the bash gate, over an argv.

        Floors first, then LOOM_AGENT_SHELL (off denies, on allows -- the
        operator's switch lifts both gates on the same operation), then a
        provable read, then the free profile where the allowlist is the gate.
        The tool itself refuses a binary outside RUN_TOOL_BINARIES with
        error_code="tool_not_allowed", so an unknown name only needs the
        operator when the shell effect is gated in this profile.
        """
        binary = arguments.get("tool")
        name = binary if isinstance(binary, str) else ""
        raw_args = arguments.get("args")
        argv = [str(item) for item in raw_args] if isinstance(raw_args, (list, tuple)) else []
        command = " ".join([name, *argv]).strip()
        for pattern in HARDLINE_SHELL:
            if re.search(pattern, command):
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
                findings=(f"command execution is disabled ({SHELL_MODE_ENV}=off)",),
                provenance=f"{SHELL_MODE_ENV}=off",
            )
        if is_read_only_tool(name, argv):
            return PolicyDecision(
                action=PolicyAction.ALLOW,
                risk="low",
                provenance="read-only tool invocation",
            )
        if self.shell_mode == "on":
            return PolicyDecision(
                action=PolicyAction.ALLOW,
                risk="medium",
                provenance=f"shell is allowlisted ({SHELL_MODE_ENV}=on)",
            )
        if ToolEffect.SHELL not in self.ask_effects:
            # The free profile: the allowlist is the gate, and a binary outside
            # it is refused by the tool, not approved by the operator. That
            # gate is only free behind a working platform sandbox: without one
            # the binary would run unwrapped on the host (spec §5).
            if self.sandbox_available is False:
                return self._ask(
                    RUN_TOOL_NAME,
                    arguments,
                    risk="high",
                    findings=("run_tool has no platform sandbox on this host",),
                )
            return PolicyDecision(
                action=PolicyAction.ALLOW,
                risk="medium",
                findings=(f"{name or 'run_tool'} runs under the run_tool allowlist",),
                provenance="run_tool is not gated in this profile",
            )
        return self._ask(
            RUN_TOOL_NAME,
            arguments,
            risk="medium",
            findings=("run_tool invocation requires approval",),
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

    The profiles replace the per-effect knobs the operator used to tune by
    hand (spec §5.4). Floors are deliberately absent: ``HARDLINE_SHELL`` and
    the deny-globs run before every profile's gate, so no preset can widen
    them.

    Args:
        name: The preset name (``free``/``smart``/``manual``).
        ask_effects: Effects that still need an operator approval.
        ask_tools: Tool names that ask regardless of their effect (Explore
            gates ``run_plan`` only when the operator asks for the gate).
        guardrails: The failure ladder of a run under this profile.
        require_plan_approval: True when ``run_plan`` is gated.
        pause_each_step: Stop at every step boundary (the manual preset).
        shell_mode: The ``LOOM_AGENT_SHELL`` value the preset defaults to. An
            explicit environment value stays the final word: ``off`` is the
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

        ``ask_effects`` overrides the preset (the operator's
        ``LOOM_AGENT_ASK_EFFECTS`` for the asking profiles); the free preset
        never asks, so it keeps its own empty set.

        ``sandbox_available`` is the caller's probe of the wrapper the shell
        tools will use. The free preset's no-question shell is safe only behind
        it: without a wrapper the shell gate falls back to "ask" instead of an
        unwrapped host process (spec §5). An explicit ``LOOM_AGENT_SHELL``
        stays the operator's word, as before.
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
    # Auto's default: the agent works on its own and the operator is asked for
    # the two effects with external reach (shell and network).
    "smart": HitlProfile(
        name="smart",
        ask_effects=frozenset({ToolEffect.SHELL, ToolEffect.NETWORK}),
        ask_tools=frozenset(),
        guardrails=DEFAULT_GUARDRAILS,
    ),
    # The old "step by step" mode, now a preset of Auto: same gates as smart,
    # but the drive pauses at every step boundary.
    "manual": HitlProfile(
        name="manual",
        ask_effects=frozenset({ToolEffect.SHELL, ToolEffect.NETWORK}),
        ask_tools=frozenset(),
        guardrails=DEFAULT_GUARDRAILS,
        pause_each_step=True,
    ),
    # Explore's default (spec §5.2): no forced questions inside the workspace
    # and the session budgets; the floors and the disk caps do the containment.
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
        raise ValueError(
            f"unknown HITL profile {name!r}: expected one of {sorted(HITL_PROFILES)}"
        ) from None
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
    both are session disk, so both count against ``disk_budget_mb``.
    ``download_limit_mb`` is the separate, smaller cap of downloads alone — a
    single raw dump must not be able to spend the whole session budget. 0 means
    "no cap" for either.

    ``corpus_bytes`` is a durable total (refreshed from the corpus store), while
    ``download_bytes`` accumulates one tool call at a time; a refused download
    is never counted.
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
        """The refusal for charging ``size`` bytes of ``kind``, or None.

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
