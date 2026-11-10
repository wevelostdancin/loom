"""The system prompts may name only tools the session actually has.

The prompts are sent on every turn, so a stale name costs a step per attempt:
the model calls a tool that does not exist and learns the real one from the
error (the dead `notebook_append` was exactly that). These tests pin the
prompt/tool contract: every tool a prompt mentions is a registered ToolSpec,
the dead name stays gone, and the three rules a closing investigation depends
on -- the statistics a hypothesis verdict requires, the critic review before
`manage_goal(action="complete")`, and the three-level pipeline escalation --
are present.
"""

from __future__ import annotations

import ast
import importlib
import re
from pathlib import Path

from loom.server.runner_common import (
    _AGENT_SYSTEM_PROMPT,
    _EXPLORE_ADDENDUM,
    _EXPLORE_SYSTEM_PROMPT,
    _SUBAGENT_SYSTEM_PROMPT,
)

PROMPTS: dict[str, str] = {
    "_AGENT_SYSTEM_PROMPT": _AGENT_SYSTEM_PROMPT,
    "_EXPLORE_ADDENDUM": _EXPLORE_ADDENDUM,
    "_EXPLORE_SYSTEM_PROMPT": _EXPLORE_SYSTEM_PROMPT,
    "_SUBAGENT_SYSTEM_PROMPT": _SUBAGENT_SYSTEM_PROMPT,
}

#: A tool call in prose: `name(`. The lookbehind skips `tools.<name>()` and any
#: dotted access, so only a bare call counts as a tool mention.
_CALL = re.compile(r"(?<![A-Za-z0-9_.])([a-z][a-z0-9_]*[a-z0-9])\(")
#: One bare tool name (a bullet head of the "Инструменты:" list).
_TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
#: A prose enumeration of tools: `a / b / c` (the subagent prompt's tool list).
_TOOL_LIST = re.compile(r"(?<![A-Za-z0-9_])([a-z][a-z0-9_]*)(?: / [a-z][a-z0-9_]*)+")

#: The loom package directory (tests/ and loom/ are siblings).
_LOOM = Path(__file__).resolve().parents[1] / "loom"


def _registered_tool_names() -> set[str]:
    """Every ToolSpec name the tool modules declare.

    A session registry is assembled in `agent_driver` from these declarations;
    building one for real needs a store, a config, a network client and a
    sandbox, so the names are read from the declarations themselves. A
    module-level name constant (`ENSURE_ENVIRONMENT`) is resolved against the
    module that declares it -- the same value `register` passes to ToolSpec.
    """
    names: set[str] = set()
    for path in sorted((_LOOM / "agent").rglob("*.py")):
        module_name = ".".join(path.relative_to(_LOOM.parent).with_suffix("").parts)
        module = importlib.import_module(module_name)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "ToolSpec"
            ):
                continue
            spec_name = next((kw.value for kw in node.keywords if kw.arg == "name"), None)
            if isinstance(spec_name, ast.Constant) and isinstance(spec_name.value, str):
                names.add(spec_name.value)
            elif isinstance(spec_name, ast.Name):
                names.add(str(getattr(module, spec_name.id)))
    return names


def _prompt_tool_mentions(text: str) -> set[str]:
    """Tool names a prompt mentions: call form anywhere, bare names in the tool list."""
    mentions = set(_CALL.findall(text))
    tool_list = text.split("Инструменты:", 1)
    if len(tool_list) == 2:
        block = tool_list[1].split("\nПравила:", 1)[0]
        for line in block.splitlines():
            if not line.startswith("- "):
                continue
            head = line[2:].split(" — ", 1)[0]
            for token in head.split(" / "):
                name = token.split("(", 1)[0].strip()
                if _TOOL_NAME.match(name):
                    mentions.add(name)
    return mentions


def test_prompts_name_only_registered_tools() -> None:
    registered = _registered_tool_names()
    assert registered, "the scan found no ToolSpec declarations"

    unknown = {
        prompt: sorted(mentions - registered)
        for prompt, text in PROMPTS.items()
        if (mentions := _prompt_tool_mentions(text)) - registered
    }
    assert unknown == {}


def test_no_prompt_mentions_the_dead_notebook_append() -> None:
    assert [name for name, text in PROMPTS.items() if "notebook_append" in text] == []


def test_subagent_prompt_lists_registered_tools() -> None:
    listed = {
        token
        for match in _TOOL_LIST.finditer(_SUBAGENT_SYSTEM_PROMPT)
        for token in match.group(0).split(" / ")
    }
    assert listed, "the subagent prompt enumerates no tools"
    assert listed <= _registered_tool_names()


def test_notebook_tools_are_documented_as_edit_and_verify() -> None:
    for name in ("notebook_create", "notebook_edit", "notebook_run", "notebook_read"):
        assert name in _AGENT_SYSTEM_PROMPT, name
    assert "notebook_verify" in _AGENT_SYSTEM_PROMPT
    assert "notebook_verify" in _EXPLORE_ADDENDUM


def test_data_and_literature_tools_are_documented() -> None:
    for marker in (
        "data_sources(",
        "geo_series",
        "sra_runs",
        "ena_fastq",
        "enrichment(",
        "enrichr",
        "string_network",
        'action="supplementary"',
        "workspace/suppl",
        'action="references"',
    ):
        assert marker in _AGENT_SYSTEM_PROMPT, marker


def test_a_hypothesis_verdict_requires_statistics() -> None:
    required = (
        "statistics",
        "evidence_ids",
        "test",
        "n",
        "effect_size",
        "p_value",
        "padj",
        "confounders_checked",
        "negative_control",
    )
    for field in required:
        pattern = rf"(?<![a-z_]){re.escape(field)}(?![a-z_])"
        assert re.search(pattern, _AGENT_SYSTEM_PROMPT), field


def test_explore_requires_a_critic_review_before_complete() -> None:
    assert 'mode="critic"' in _AGENT_SYSTEM_PROMPT
    assert "VERDICT" in _AGENT_SYSTEM_PROMPT
    assert 'delegate(mode="critic"' in _EXPLORE_ADDENDUM
    assert 'manage_goal action="complete"' in _EXPLORE_ADDENDUM


def test_pipeline_escalation_protocol_is_present() -> None:
    rules = _AGENT_SYSTEM_PROMPT.split("Правила:", 1)[1]
    for marker in (
        "пайплайн-эскалация",
        "(1)",
        "(2)",
        "(3)",
        "pin_reference(organism, assembly",
        "run_plan(proposal=",
        "ensure_environment(packages=",
        "script",
        "outputs",
        "run_tool",
        "notebook_verify",
        'corpus_add kind="algorithm"',
        'promote(target="pipeline"',
    ):
        assert marker in rules, marker
