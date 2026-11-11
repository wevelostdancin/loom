"""Effect policy: floors, deny/allow globs and approval gates."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.agent.budget import Budget
from loom.agent.loop import ModelDecision, run_loop
from loom.agent.policy import (
    ApprovalRequired,
    EffectPolicy,
    PolicyAction,
    is_read_only_shell,
)
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec


class _Args(ToolArgs):
    path: str = "."
    command: str = ""


def _spec(effect: ToolEffect, name: str = "tool") -> ToolSpec:
    return ToolSpec(
        name=name,
        description="test",
        effect=effect,
        args_model=_Args,
        run=lambda args: ToolResult(ok=True, output="ran"),
    )


def test_reads_and_compute_are_allowed(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path)

    for effect in (ToolEffect.READ, ToolEffect.COMPUTE):
        decision = policy.check(_spec(effect), {})
        assert decision.action is PolicyAction.ALLOW


def test_a_write_inside_the_workspace_is_allowed_by_default(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path)

    decision = policy.check(_spec(ToolEffect.WRITE), {"path": "notes/report.md"})

    assert decision.action is PolicyAction.ALLOW
    assert "workspace" in decision.provenance


def test_an_absolute_or_escaping_write_is_a_hardline_deny(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path)

    for path in ("/etc/passwd", "../outside.txt"):
        decision = policy.check(_spec(ToolEffect.WRITE), {"path": path})
        assert decision.action is PolicyAction.DENY
        assert decision.risk == "high"


def test_a_deny_glob_wins_over_an_allow_glob(tmp_path: Path) -> None:
    policy = EffectPolicy(
        workspace=tmp_path,
        deny_globs=("*.env",),
        allow_globs=("*.env", "notes/*"),
        ask_effects=frozenset(),
    )

    denied = policy.check(_spec(ToolEffect.WRITE), {"path": "prod.env"})
    allowed = policy.check(_spec(ToolEffect.WRITE), {"path": "notes/report.md"})

    assert denied.action is PolicyAction.DENY
    assert "deny list" in denied.findings[0]
    assert allowed.action is PolicyAction.ALLOW


def test_a_database_search_and_a_download_are_both_free(tmp_path: Path) -> None:
    """Containment bounds the network, not a prompt per file.

    A search and a download into the workspace differ in nothing the policy
    can bound: the download lands inside the session workspace and is charged
    to the disk budget, and the sandbox has no way out. Asking a human for
    every reference file turned an autonomous run into a queue of prompts.
    """
    from loom.agent.tools.network import NetworkTools

    registry = ToolRegistry()
    NetworkTools(workspace=tmp_path).register(registry)
    policy = EffectPolicy(workspace=tmp_path)

    search = policy.check(registry.get("ncbi"), {"action": "search", "term": "CRISPR"})
    download = policy.check(
        registry.get("download"),
        {"source": "uniprot", "identifier": "P38398", "path": "brca1.fa"},
    )

    assert search.action is PolicyAction.ALLOW
    assert download.action is PolicyAction.ALLOW


def test_an_operator_can_put_the_network_gate_back(tmp_path: Path) -> None:
    """LOOM_AGENT_ASK_EFFECTS=network still asks: the preset is a default."""
    from loom.agent.tools.network import NetworkTools

    registry = ToolRegistry()
    NetworkTools(workspace=tmp_path).register(registry)
    policy = EffectPolicy(workspace=tmp_path, ask_effects=frozenset({ToolEffect.NETWORK}))

    download = policy.check(
        registry.get("download"),
        {"source": "uniprot", "identifier": "P38398", "path": "brca1.fa"},
    )

    assert download.action is PolicyAction.ASK
    assert "network" in download.findings[0]


def test_a_deny_glob_refuses_a_path_on_any_effect(tmp_path: Path) -> None:
    from loom.agent.tools.network import NetworkTools

    registry = ToolRegistry()
    NetworkTools(workspace=tmp_path).register(registry)
    policy = EffectPolicy(workspace=tmp_path, deny_globs=("*.fa",))

    download = policy.check(
        registry.get("download"),
        {"source": "uniprot", "identifier": "P38398", "path": "brca1.fa"},
    )
    read = policy.check(_spec(ToolEffect.READ), {"path": "brca1.fa"})

    assert download.action is PolicyAction.DENY
    assert "deny list" in download.findings[0]
    assert read.action is PolicyAction.DENY


def test_a_write_can_be_configured_to_ask(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path, ask_effects=frozenset({ToolEffect.WRITE}))

    decision = policy.check(_spec(ToolEffect.WRITE), {"path": "report.md"})

    assert decision.action is PolicyAction.ASK
    assert decision.risk == "medium"


def test_a_hardline_shell_command_is_denied_even_when_shell_asks(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path)

    decision = policy.check(_spec(ToolEffect.SHELL), {"command": "rm -rf /"})

    assert decision.action is PolicyAction.DENY
    assert "hardline" in decision.provenance


def test_the_hardline_floor_denies_every_form_of_wiping_root(tmp_path: Path) -> None:
    commands = (
        "rm -rf /",
        "rm -rf /*",
        "rm -r -f /",
        "rm -f -r /",
        "rm -fr /",
        "rm --recursive --force /",
        "rm --force --recursive /",
        "rm -r --force /",
        "find / -delete",
        "find / -exec rm -rf {} +",
        # Trailing arguments and compound commands must not hide the wipe.
        "rm -rf /; echo x",
        "rm -rf /* && true",
        "rm -rf / --no-preserve-root",
    )

    for shell_mode in ("off", "ask", "on"):
        policy = EffectPolicy(workspace=tmp_path, shell_mode=shell_mode)
        for command in commands:
            decision = policy.check(_spec(ToolEffect.SHELL), {"command": command})
            assert decision.action is PolicyAction.DENY, (shell_mode, command)
            assert "hardline" in decision.provenance, (shell_mode, command)


def test_a_local_recursive_rm_is_not_hardline(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path, shell_mode="on")

    for command in ("rm -rf ./build", "rm -rf /dev/shm/tmp", "rm -rf dir/ sub"):
        decision = policy.check(_spec(ToolEffect.SHELL), {"command": command})
        assert decision.action is PolicyAction.ALLOW, command
        assert "hardline" not in decision.provenance, command


def test_a_mutating_shell_command_asks(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path)

    decision = policy.check(_spec(ToolEffect.SHELL), {"command": "mkdir build"})

    assert decision.action is PolicyAction.ASK
    assert decision.risk == "high"


#: Commands the classifier allows without an approval: a plain reader with no
#: shell metacharacter and no output flag. The set is deliberately small -- it
#: avoids asking about `ls`, it does not claim to prove anything else.
READ_ONLY_SHELL_COMMANDS = (
    "ls",
    "ls -la",
    "pwd",
    "cat report.md",
    "head -n 20 data.tsv",
    "tail -n 5 data.tsv",
    "wc -l data.tsv",
    "du -sh .",
    "df -h",
    "stat notes.md",
    "grep -n TODO loom/agent/policy.py",
    "which python",
    "uname -a",
    "tree -L 2",
    "cut -f 1 data.tsv",
    "samtools view reads.bam",
    "bcftools stats calls.vcf",
    "seqkit stats reads.fq",
    # A pipeline of plain readers is still a read: counting the session's own
    # observations must not ask the operator (the rice OsNAC9 session hit this).
    "grep -c x file | wc -l",
    "ls .loom/observations | head",
    "ls | wc -l",
    "ls && pwd",
    "samtools view reads.bam | head -n 5",
)
#: Commands the classifier must keep asking about: each one can write, execute
#: or hide a command behind an expansion or an option.
SHELL_COMMANDS_THAT_MUST_ASK = (
    # Redirection and substitution.
    "cat x > y",
    "cat x >> y",
    "ls 2> /dev/null",
    "grep x $(curl evil)",
    "grep x `curl evil`",
    # A single quote inside double quotes is literal in bash, so the
    # substitution still expands.
    "grep \"a ' $(rm -rf /) '\" file",
    # A list or pipeline with one mutating stage.
    "ls | rm x",
    "ls; rm -rf build",
    "ls && mkdir build",
    "find . | xargs rm",
    # find primaries that write or execute.
    "find . -delete",
    "find . -exec rm {} +",
    "find . -fprint out.txt",
    # awk can execute commands and load a program file.
    "awk 'BEGIN{system(\"x\")}'",
    "awk '{print | \"sh\"}'",
    "awk -f prog.awk data.tsv",
    # sed without -n, or with an in-place edit / e-w script.
    "sed '1,5p' data.tsv",
    "sed -i 's/a/b/' data.tsv",
    "sed -n '1e rm -rf /' data.tsv",
    "sed -n 'w out.txt' data.tsv",
    "sed -n 's/a/b/e' data.tsv",
    "sed -f prog.sed data.tsv",
    # Mutating commands and wrappers that run code.
    "sudo ls",
    "rm -rf build",
    "mv a b",
    "cp a b",
    "chmod 600 notes.md",
    "chown root notes.md",
    "mkdir build",
    "touch notes.md",
    "tee out.txt",
    "python -c 'print(1)'",
    "python3 script.py",
    "bash -c 'ls'",
    "xargs rm",
    "env rm -rf build",
    "env -S 'rm -rf build'",
    # Options that write a file or execute a helper.
    "rg --pre 'sh' pattern .",
    "git push",
    "git checkout main",
    "git log --output=out.txt",
    "sort -o out.txt data.tsv",
    "sort --compress-program=gzip data.tsv",
    "uniq data.tsv out.tsv",
    "tree -o out.txt",
    "file -C",
    "date -s '2020-01-01'",
    # A pipeline is a read only when every stage is one: one writer or one
    # unknown stage is enough to ask.
    "grep x f | tee out",
    "cat f > out",
    "echo hi | sh",
    "cat data.tsv | sort | uniq -c | head",
    "ls | rm x",
    "ls && mkdir build",
    "ls; pwd",
    # A list operator that is not a pipe or an and-list stays unprovable.
    "ls || pwd",
    "ls |& pwd",
    "ls &",
    "ls |",
    # Unknown command.
    "echo hi",
    "some-unknown-binary --flag",
)


@pytest.mark.parametrize("command", READ_ONLY_SHELL_COMMANDS)
def test_a_provably_read_only_shell_command_is_allowed(tmp_path: Path, command: str) -> None:
    policy = EffectPolicy(workspace=tmp_path, shell_mode="ask")

    decision = policy.check(_spec(ToolEffect.SHELL), {"command": command})

    assert decision.action is PolicyAction.ALLOW
    assert decision.risk == "low"
    assert "read-only" in decision.provenance


@pytest.mark.parametrize("command", SHELL_COMMANDS_THAT_MUST_ASK)
def test_an_unprovable_shell_command_keeps_asking(tmp_path: Path, command: str) -> None:
    policy = EffectPolicy(workspace=tmp_path, shell_mode="ask")

    decision = policy.check(_spec(ToolEffect.SHELL), {"command": command})

    assert decision.action is PolicyAction.ASK, command


def test_shell_off_still_denies_a_read_only_command(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path, shell_mode="off")

    decision = policy.check(_spec(ToolEffect.SHELL), {"command": "ls -la"})

    assert decision.action is PolicyAction.DENY


def test_a_read_only_stage_does_not_soften_a_hardline_floor(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path, shell_mode="ask")

    for command in (
        "ls; rm -rf /",
        "find / -delete",
        "ls | cat > /dev/sda",
        # A hardline wipe behind a pipe is still a hardline wipe.
        "ls | rm -rf /",
        "cat f | rm -rf /*",
    ):
        decision = policy.check(_spec(ToolEffect.SHELL), {"command": command})
        assert decision.action is PolicyAction.DENY, command
        assert "hardline" in decision.provenance, command


def test_ask_tools_still_gates_a_read_only_command(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path, shell_mode="ask", ask_tools=frozenset({"bash"}))

    decision = policy.check(_spec(ToolEffect.SHELL, name="bash"), {"command": "ls"})

    assert decision.action is PolicyAction.ASK


def test_the_classifier_refuses_what_it_cannot_parse() -> None:
    for command in ("", "   ", "cat 'unterminated", "ls )"):
        assert not is_read_only_shell(command), command


#: Bio utilities whose reading subcommands must not stop an autonomous run.
BIO_READ_COMMANDS = (
    "samtools flagstat reads.bam",
    "samtools view reads.bam",
    "samtools --version",
    "bcftools stats calls.vcf",
    "seqkit stats reads.fq.gz",
    "bedtools intersect -a a.bed -b b.bed",
)

#: The same utilities when they write: index building, output flags, reports.
BIO_WRITE_COMMANDS = (
    "samtools index reads.bam",
    "samtools sort -o sorted.bam reads.bam",
    "samtools view -o out.bam reads.bam",
    "bcftools view -o out.vcf calls.vcf",
    "seqkit stats -o stats.tsv reads.fq",
    "bedtools getfasta -fo out.fa -fi ref.fa -bed regions.bed",
    "fastqc reads.fq",
)


@pytest.mark.parametrize("command", BIO_READ_COMMANDS)
def test_a_reading_bio_command_needs_no_approval(command: str) -> None:
    assert is_read_only_shell(command), command


@pytest.mark.parametrize("command", BIO_WRITE_COMMANDS)
def test_a_writing_bio_command_keeps_asking(command: str) -> None:
    assert not is_read_only_shell(command), command


def test_the_loop_denies_without_running_the_tool(tmp_path: Path) -> None:
    ran: list[bool] = []
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="write_file",
            description="write",
            effect=ToolEffect.WRITE,
            args_model=_Args,
            run=lambda args: ran.append(True) or ToolResult(ok=True, output="wrote"),
        )
    )
    decisions = iter(
        [
            ModelDecision(
                thought="write",
                tool="write_file",
                arguments={"path": "/etc/passwd"},
                tool_call_id="call_1",
            ),
            ModelDecision(thought="done", final="finished"),
        ]
    )
    journal: list[dict] = []

    run = run_loop(
        decide=lambda observations: next(decisions),
        registry=registry,
        budget=Budget(max_steps=5),
        journal=journal.append,
        policy=EffectPolicy(workspace=tmp_path),
        on_message=lambda group: None,
    )

    assert run.stop.value == "final"
    assert ran == []
    denied = next(row for row in journal if row.get("error_code") == "effect_denied")
    assert "denied by policy" in denied["observation"]


def test_a_shell_grant_covers_the_next_command(tmp_path: Path) -> None:
    """The operator's "session" choice on a bash call must not ask again.

    The grant is stored under the tool name ("bash:workspace"); the policy used
    to look it up by the effect name ("shell:call"), so every later command
    raised a new card.
    """
    from loom.server.runner_common import _grant_scope

    grants = {_grant_scope("bash", {"command": "mkdir build"})}
    policy = EffectPolicy(
        workspace=tmp_path,
        shell_mode="ask",
        grants=lambda tool, arguments: _grant_scope(tool, arguments) in grants,
    )

    first = policy.check(_spec(ToolEffect.SHELL, name="bash"), {"command": "mkdir build"})
    second = policy.check(_spec(ToolEffect.SHELL, name="bash"), {"command": "make all"})

    assert first.action is PolicyAction.ALLOW
    assert second.action is PolicyAction.ALLOW
    assert second.provenance == "granted for this session"


def test_a_write_grant_covers_the_next_write_but_not_another_tool(tmp_path: Path) -> None:
    from loom.server.runner_common import _grant_scope

    grants = {_grant_scope("write_file", {"path": "notes/report.md"})}
    policy = EffectPolicy(
        workspace=tmp_path,
        ask_effects=frozenset({ToolEffect.WRITE}),
        grants=lambda tool, arguments: _grant_scope(tool, arguments) in grants,
    )

    granted = policy.check(_spec(ToolEffect.WRITE, name="write_file"), {"path": "notes/report.md"})
    other = policy.check(_spec(ToolEffect.WRITE, name="skill_write"), {})

    assert granted.action is PolicyAction.ALLOW
    assert granted.provenance == "granted for this session"
    assert other.action is PolicyAction.ASK


def test_a_download_grant_covers_one_source_only(tmp_path: Path) -> None:
    from loom.server.runner_common import _grant_scope

    grants = {_grant_scope("download", {"source": "ncbi"})}
    policy = EffectPolicy(
        workspace=tmp_path,
        ask_effects=frozenset({ToolEffect.NETWORK}),
        grants=lambda tool, arguments: _grant_scope(tool, arguments) in grants,
    )

    same = policy.check(
        _spec(ToolEffect.NETWORK, name="download"),
        {"source": "ncbi", "url": "https://example.org/2"},
    )
    elsewhere = policy.check(
        _spec(ToolEffect.NETWORK, name="download"),
        {"source": "uniprot", "url": "https://example.org/3"},
    )

    assert same.action is PolicyAction.ALLOW
    assert elsewhere.action is PolicyAction.ASK


def test_a_grant_never_widens_the_hardline_floor(tmp_path: Path) -> None:
    from loom.server.runner_common import _grant_scope

    grants = {_grant_scope("bash", {"command": "rm -rf /"})}
    policy = EffectPolicy(
        workspace=tmp_path,
        shell_mode="ask",
        grants=lambda tool, arguments: _grant_scope(tool, arguments) in grants,
    )

    decision = policy.check(_spec(ToolEffect.SHELL, name="bash"), {"command": "rm -rf /"})

    assert decision.action is PolicyAction.DENY


def test_a_session_grant_skips_only_the_same_call(tmp_path: Path) -> None:
    """The "session" choice of an approval: this exact call runs without asking
    again; another call of the same tool still asks."""
    policy = EffectPolicy(
        workspace=tmp_path,
        ask_tools=frozenset({"tool"}),
        grants=lambda tool, arguments: (tool, arguments.get("path")) == ("tool", "a.txt"),
    )

    allowed = policy.check(_spec(ToolEffect.READ), {"path": "a.txt"})
    asked = policy.check(_spec(ToolEffect.READ), {"path": "b.txt"})

    assert allowed.action is PolicyAction.ALLOW
    assert allowed.provenance == "granted for this session"
    assert asked.action is PolicyAction.ASK


def test_a_gate_does_not_discard_the_parallel_calls_declared_before_it(
    tmp_path: Path,
) -> None:
    """A bash gate used to kill every sibling of the same model turn.

    The calls declared before the gated one were already collected for the next
    parallel group; they need no approval and are ordered before the pause, so
    they run. A live run lost literature/ncbi/glob calls exactly this way.
    """
    from loom.agent.loop import ToolCallArgs

    calls = {"read": 0, "write": 0}

    def read_run(args: _Args) -> ToolResult:
        calls["read"] += 1
        return ToolResult(ok=True, output="read the manifest")

    def write_run(args: _Args) -> ToolResult:
        calls["write"] += 1
        return ToolResult(ok=True, output="wrote")

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="read_file",
            description="read",
            effect=ToolEffect.READ,
            args_model=_Args,
            run=read_run,
            parallel_safe=True,
        )
    )
    registry.register(
        ToolSpec(
            name="write_file",
            description="write",
            effect=ToolEffect.WRITE,
            args_model=_Args,
            run=write_run,
        )
    )
    decision = ModelDecision(
        thought="read then write",
        tool="read_file",
        tool_calls=(
            ToolCallArgs(tool="read_file", arguments={"path": "a.txt"}, tool_call_id="c1"),
            ToolCallArgs(tool="write_file", arguments={"path": "report.md"}, tool_call_id="c2"),
        ),
    )
    answers: list[str] = []

    with pytest.raises(ApprovalRequired):
        run_loop(
            decide=lambda observations: decision,
            registry=registry,
            budget=Budget(max_steps=5),
            policy=EffectPolicy(workspace=tmp_path, ask_effects=frozenset({ToolEffect.WRITE})),
            on_message=lambda group: answers.extend(entry.content for entry in group),
            on_approval=lambda decided, verdict: {"call_id": decided.tool_call_id},
        )

    assert calls == {"read": 1, "write": 0}
    assert any("read the manifest" in text for text in answers)
    assert not any("read_file: not executed" in text for text in answers)


def test_the_loop_raises_approval_required_for_an_ask(tmp_path: Path) -> None:
    ran: list[bool] = []
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="write_file",
            description="write",
            effect=ToolEffect.WRITE,
            args_model=_Args,
            run=lambda args: ran.append(True) or ToolResult(ok=True, output="wrote"),
        )
    )
    decision = ModelDecision(
        thought="write",
        tool="write_file",
        arguments={"path": "report.md"},
        tool_call_id="call_1",
    )
    seen: list[dict] = []

    def approve(decided, verdict):
        seen.append({"tool": decided.tool, "risk": verdict.risk})
        return {"call_id": decided.tool_call_id, "tool": decided.tool}

    with pytest.raises(ApprovalRequired) as raised:
        run_loop(
            decide=lambda observations: decision,
            registry=registry,
            budget=Budget(max_steps=5),
            policy=EffectPolicy(workspace=tmp_path, ask_effects=frozenset({ToolEffect.WRITE})),
            on_approval=approve,
        )

    assert raised.value.payload["tool"] == "write_file"
    assert seen == [{"tool": "write_file", "risk": "medium"}]
    assert ran == []


# -- run_tool: the binary allowlist is the policy's (spec §7.3) ---------------


def _run_tool(tool: str, args: list[str]) -> dict:
    return {"tool": tool, "args": args, "timeout_s": 60, "memory_mb": 4096, "disk_mb": 1024}


def test_a_read_only_tool_invocation_needs_no_approval(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path, shell_mode="ask")

    for tool, args in (
        ("samtools", ["view", "reads.bam"]),
        ("bcftools", ["view", "variants.vcf"]),
        ("bedtools", ["intersect", "-a", "a.bed", "-b", "b.bed"]),
        ("seqkit", ["stats", "reads.fq.gz"]),
    ):
        decision = policy.check(_spec(ToolEffect.SHELL, name="run_tool"), _run_tool(tool, args))
        assert decision.action is PolicyAction.ALLOW, (tool, args)
        assert "read-only" in decision.provenance, (tool, args)


def test_a_writing_tool_form_keeps_asking(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path, shell_mode="ask")

    for tool, args in (
        ("samtools", ["sort", "-o", "out.bam", "in.bam"]),
        ("blastp", ["-query", "reads.fa", "-out", "hits.tsv"]),
        ("fastqc", ["reads.fq"]),
        ("makeblastdb", ["-in", "ref.fa", "-dbtype", "nucl"]),
    ):
        decision = policy.check(_spec(ToolEffect.SHELL, name="run_tool"), _run_tool(tool, args))
        assert decision.action is PolicyAction.ASK, (tool, args)


def test_a_searcher_is_never_a_silent_read(tmp_path: Path) -> None:
    """A searcher can egress or write outside an output flag: it asks like bash.

    Review round 1: `blastn -remote` sends the query to NCBI, `-query`/`-db`
    name any path and `minimap2 -d` writes an index, so an output-flag check
    cannot prove a read. The shell classifier already refuses these binaries;
    run_tool must not grant a privilege bash withholds for the same operation.
    """
    policy = EffectPolicy(workspace=tmp_path, shell_mode="ask")

    for tool, args in (
        ("blastn", ["-remote", "-query", "reads.fa", "-db", "nt"]),
        ("blastp", ["-query", "reads.fa", "-db", "nt"]),
        ("minimap2", ["-a", "ref.fa", "reads.fq"]),
        ("minimap2", ["-d", "ref.mmi", "ref.fa"]),
    ):
        decision = policy.check(_spec(ToolEffect.SHELL, name="run_tool"), _run_tool(tool, args))
        assert decision.action is PolicyAction.ASK, (tool, args)

    bash = policy.check(
        _spec(ToolEffect.SHELL, name="bash"),
        {"command": "blastn -remote -query reads.fa -db nt"},
    )
    assert bash.action is PolicyAction.ASK


def test_shell_on_lifts_the_tool_gate_too(tmp_path: Path) -> None:
    """LOOM_AGENT_SHELL=on means one thing for both gates (review round 1)."""
    policy = EffectPolicy(workspace=tmp_path, shell_mode="on")

    for tool, args in (
        ("fastqc", ["reads.fq"]),
        ("samtools", ["sort", "-o", "out.bam", "in.bam"]),
        ("makeblastdb", ["-in", "ref.fa", "-dbtype", "nucl"]),
    ):
        decision = policy.check(_spec(ToolEffect.SHELL, name="run_tool"), _run_tool(tool, args))
        assert decision.action is PolicyAction.ALLOW, (tool, args)
        assert "on" in decision.provenance, (tool, args)

    bash = policy.check(_spec(ToolEffect.SHELL, name="bash"), {"command": "fastqc reads.fq"})
    assert bash.action is PolicyAction.ALLOW


def test_a_hardline_floor_denies_a_tool_invocation(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path, shell_mode="on")

    decision = policy.check(
        _spec(ToolEffect.SHELL, name="run_tool"),
        _run_tool("samtools", ["view", "reads.bam; rm -rf /"]),
    )

    assert decision.action is PolicyAction.DENY
    assert "hardline" in decision.provenance


def test_shell_off_denies_a_tool_invocation_too(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path, shell_mode="off")

    decision = policy.check(
        _spec(ToolEffect.SHELL, name="run_tool"), _run_tool("seqkit", ["stats", "reads.fq"])
    )

    assert decision.action is PolicyAction.DENY


def test_a_read_only_command_with_an_output_flag_is_not_a_read() -> None:
    """`-outfmt 6` prints to stdout; `-o`/`--output` name a file and ask."""
    assert is_read_only_shell("samtools view -outfmt 6 reads.bam")
    assert is_read_only_shell("samtools view reads.bam")
    assert not is_read_only_shell("samtools view -o out.bam reads.bam")
    assert not is_read_only_shell("samtools view --output=out.bam reads.bam")
    # A preprocessor is a command this classifier cannot see.
    assert not is_read_only_shell("rg --pre sh pattern .")
    # An unknown name is never assumed safe.
    assert not is_read_only_shell("curl https://example.org")
    assert not is_read_only_shell("fastqc reads.fq")
