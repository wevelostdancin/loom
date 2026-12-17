"""One execution path: only the execution layer may launch Nextflow (spec section 4).

The durable execution core has one launch site: NextflowStepRunner in
loom/execution/nextflow_runner.py, which calls the low-level
loom/runner/nextflow.py primitives. Every other production module must reach a
pipeline through a compiled plan and the PlanExecutor. A second launch path is
a regression no unit test would notice until it runs at 3 a.m., so this guard
reads the production import graph and the AST directly.

The guard is deliberately static: it checks the source tree, not a mocked
runtime, so a new direct caller fails here even if nothing executes it in CI.
The scan functions take a root so the guard can be probed with a synthetic
module tree; the tests below run it over the real checkout.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from loom.agent.tools.base import ToolDispatcher, ToolRegistry
from loom.agent.tools.pipeline import PipelineTools

#: Repository root (tests/ lives directly under it).
ROOT = Path(__file__).resolve().parents[1]
PRODUCTION = ROOT / "loom"

#: The one low-level module allowed to start a Nextflow process.
LOW_LEVEL = "loom.runner.nextflow"
#: The low-level package that re-exports the same primitives.
LOW_LEVEL_PACKAGE = "loom.runner"
#: The deleted legacy launch function module: nothing may import it again.
LEGACY_RUNNER = "loom.app.runner"
#: Modules allowed to import the low-level runner module itself: the execution
#: layer and the low-level package's own re-export.
ALLOWED_IMPORTERS = frozenset({"loom.execution.nextflow_runner", "loom.runner"})
#: Functions that launch a process outside the execution layer.
LAUNCH_SYMBOLS = frozenset({"run_pipeline", "default_runner_fn"})
#: The deleted DAG/chain executor API: no definition and no reference may remain.
LEGACY_CHAIN_API = frozenset({"run_dag", "run_chain", "resolve_outputs"})
#: Legacy launch modules removed by Task 6c.
DELETED_MODULES = (
    "loom/agent/launcher.py",
    "loom/agent/nextflow_worker.py",
    "loom/app/runner.py",
    "loom/healing/orchestration.py",
    "loom/chains/dag.py",
    "loom/chains/executor.py",
)


def production_modules(root: Path = ROOT) -> list[Path]:
    """Every production module under <root>/loom."""
    return sorted((root / "loom").rglob("*.py"))


def module_name(path: Path, root: Path = ROOT) -> str:
    """Dotted module name of a production file (its package for __init__)."""
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolve_relative(importer: str, is_package: bool, level: int, target: str | None) -> str:
    """Absolute module name of a relative import (from ..x import y)."""
    base = importer if is_package else importer.rpartition(".")[0]
    parts = base.split(".") if base else []
    climb = level - 1
    if climb:
        parts = parts[: len(parts) - climb]
    if target:
        parts = [*parts, *target.split(".")]
    return ".".join(part for part in parts if part)


def _reaches_low_level(module: str) -> bool:
    """Whether the module is the low-level runner module itself."""
    return module == LOW_LEVEL or module.startswith(LOW_LEVEL + ".")


def _reaches_legacy(module: str) -> bool:
    return module == LEGACY_RUNNER or module.startswith(LEGACY_RUNNER + ".")


def _hands_out_launcher(module: str) -> bool:
    """Whether importing the whole module can hand out a launch symbol.

    Covers the low-level module, its package (whose __all__ re-exports
    run_pipeline) and the deleted legacy module.
    """
    return (
        module in (LOW_LEVEL, LOW_LEVEL_PACKAGE)
        or module.startswith(LOW_LEVEL + ".")
        or _reaches_legacy(module)
    )


def _imported(importer: str, tree: ast.AST, is_package: bool) -> list[tuple[str, str | None, int]]:
    """Every (module, symbol, lineno) an import statement reaches."""
    found: list[tuple[str, str | None, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((alias.name, None, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = _resolve_relative(importer, is_package, node.level, node.module)
            for alias in node.names:
                found.append((module, alias.name, node.lineno))
    return found


def _bound_names(tree: ast.AST) -> dict[str, str]:
    """Local name -> dotted origin, for calls made through an alias."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                else:
                    head = alias.name.split(".")[0]
                    aliases[head] = head
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                # A relative import's origin is only needed to recognise a
                # launch symbol, and the import rule already refuses those.
                module = f".{module}" if module else "."
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{module}.{alias.name}"
    return aliases


def _dotted(node: ast.AST) -> str | None:
    """Dotted source text of a Name/Attribute chain, or None."""
    parts: list[str] = []
    current: ast.AST | None = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return ".".join(reversed(parts))


def _call_target(node: ast.Call, aliases: dict[str, str]) -> str | None:
    """The dotted origin of a call target, resolving a local alias once."""
    dotted = _dotted(node.func)
    if dotted is None:
        return None
    head, _, tail = dotted.partition(".")
    origin = aliases.get(head)
    if origin is None:
        return dotted
    return f"{origin}.{tail}" if tail else origin


def _dynamic_import_reaches_launcher(node: ast.Call) -> bool:
    """Whether a call imports the launcher module dynamically from a literal.

    __import__("loom.runner.nextflow") and
    importlib.import_module("loom.runner.nextflow") are static facts: the
    argument is a literal, so the guard reads it exactly like an import
    statement. A computed argument is out of a static guard's reach and is not
    guessed at.
    """
    func = node.func
    is_import = (isinstance(func, ast.Name) and func.id in {"__import__", "import_module"}) or (
        isinstance(func, ast.Attribute) and func.attr == "import_module"
    )
    if not is_import or not node.args:
        return False
    argument = node.args[0]
    if not isinstance(argument, ast.Constant) or not isinstance(argument.value, str):
        return False
    return _hands_out_launcher(argument.value)


def import_violations(root: Path = ROOT) -> list[str]:
    """Imports that hand a production module the launch path.

    The rule is the boundary, not a style: an outsider may import a named,
    non-launch primitive (the request model, the cancel helper, the readiness
    probe) — those cannot start a process. It may never import the runner
    module object (which would hand out run_pipeline), a launch symbol under any
    name, a star import of a module that re-exports one, or the deleted legacy
    module.
    """
    violations: list[str] = []
    for path in production_modules(root):
        importer = module_name(path, root)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        is_package = path.name == "__init__.py"
        for module, symbol, lineno in _imported(importer, tree, is_package):
            if _reaches_legacy(module):
                violations.append(f"{importer}:{lineno}: imports {LEGACY_RUNNER}")
                continue
            if importer in ALLOWED_IMPORTERS:
                continue
            if symbol in LAUNCH_SYMBOLS:
                # from loom.runner import run_pipeline / from X import run_pipeline
                violations.append(
                    f"{importer}:{lineno}: imports the launch function {symbol} from {module}"
                )
                continue
            if symbol == "*":
                # A star import hands out every public name, including
                # run_pipeline (the low-level module and the package __all__).
                if _hands_out_launcher(module):
                    violations.append(f"{importer}:{lineno}: star-imports {module}")
                continue
            if symbol is None and _reaches_low_level(module):
                violations.append(f"{importer}:{lineno}: imports the module {module}")
            elif symbol == "nextflow" and module == LOW_LEVEL_PACKAGE:
                # from loom.runner import nextflow hands out the whole module.
                violations.append(f"{importer}:{lineno}: imports the module {LOW_LEVEL}")
    return violations


def call_violations(root: Path = ROOT) -> list[str]:
    """Calls to a launch function reached through a module or symbol alias."""
    violations: list[str] = []
    for path in production_modules(root):
        importer = module_name(path, root)
        if importer in ALLOWED_IMPORTERS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases = _bound_names(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _dynamic_import_reaches_launcher(node):
                violations.append(f"{importer}:{node.lineno}: dynamically imports the runner")
                continue
            target = _call_target(node, aliases)
            if target is None:
                continue
            module, _, symbol = target.rpartition(".")
            if symbol not in LAUNCH_SYMBOLS:
                continue
            if _hands_out_launcher(module):
                # Covers the low-level module, its submodules, the loom.runner
                # package re-export and the deleted legacy module.
                violations.append(f"{importer}:{node.lineno}: calls {target}")
    return violations


def definitions(name: str, root: Path = ROOT) -> list[str]:
    """Modules defining a module-level function/class called name."""
    found: list[str] = []
    for path in production_modules(root):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and (
                node.name == name
            ):
                found.append(module_name(path, root))
    return found


def references(name: str, root: Path = ROOT) -> list[str]:
    """Modules mentioning name as a name, attribute or import."""
    found: list[str] = []
    for path in production_modules(root):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Name) and node.id == name) or (
                isinstance(node, ast.Attribute) and node.attr == name
            ):
                found.append(f"{module_name(path, root)}:{node.lineno}")
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if alias.name == name or alias.asname == name:
                        found.append(f"{module_name(path, root)}:{node.lineno}")
    return found


# --- the low-level runner has exactly one production caller -------------------


def test_no_production_module_outside_the_execution_layer_imports_the_runner() -> None:
    """A second launch path must not exist: the guard is the import graph."""
    assert import_violations() == []


def test_no_production_module_calls_a_launch_function_through_an_alias() -> None:
    """An aliased import (as launch) must not hide a direct launch."""
    assert call_violations() == []


def test_the_low_level_definition_module_is_the_only_place_run_pipeline_lives() -> None:
    """loom/runner/nextflow.py stays the one low-level definition module."""
    assert definitions("run_pipeline") == ["loom.runner.nextflow"]
    # The legacy launch function is deleted, not re-homed somewhere else.
    assert definitions("default_runner_fn") == []


# --- the deleted legacy execution code --------------------------------------


@pytest.mark.parametrize("relative", DELETED_MODULES)
def test_the_legacy_execution_modules_are_deleted(relative: str) -> None:
    """Task 6c removes the launcher, the worker and the legacy runners."""
    assert not (ROOT / relative).exists(), f"{relative} is dead production code"


@pytest.mark.slow
def test_the_legacy_dag_chain_api_has_no_definition_and_no_reference() -> None:
    """run_dag/run_chain/resolve_outputs must not come back."""
    for name in sorted(LEGACY_CHAIN_API):
        assert definitions(name) == [], f"{name} is defined again"
        assert references(name) == [], f"{name} is referenced again"


# --- the agent registry exposes the plan tools, not the legacy ones ----------


def _agent_tools() -> ToolRegistry:
    """The plan tools as the runner service registers them (no execution here)."""
    registry = ToolRegistry()
    PipelineTools(plan_service=object()).register(registry)  # type: ignore[arg-type]
    return registry


def test_the_agent_registry_exposes_run_plan_and_read_run() -> None:
    names = {spec["name"] for spec in _agent_tools().specs()}

    assert names == {"run_plan", "read_run"}


def test_the_agent_registry_no_longer_exposes_the_legacy_run_tools() -> None:
    registry = _agent_tools()

    for legacy in ("run_pipeline", "wait_run", "read_logs"):
        with pytest.raises(KeyError):
            registry.get(legacy)


def test_run_plan_takes_only_a_plan_proposal() -> None:
    """The tool surface cannot smuggle a plan field or a legacy launch argument."""
    spec = _agent_tools().get("run_plan")

    properties = spec.args_model.model_json_schema()["properties"]

    # background is a scheduling flag, not a plan field: it cannot change what
    # the plan is, only whether the turn waits for it.
    assert set(properties) == {"proposal", "background"}
    assert properties["background"]["type"] == "boolean"
    # A legacy caller's arguments are refused outright.
    result = ToolDispatcher().run(spec, {"pipeline": "qc-fastq", "params": {}})
    assert result.ok is False
    assert result.error_code == "invalid_arguments"


#: subprocess entry points that start a process (the argv is the first argument).
_SUBPROCESS_LAUNCHERS = frozenset({"run", "Popen", "call", "check_call", "check_output"})


def _literal_mentions_nextflow(node: ast.AST) -> bool:
    """Whether an argument expression literally names the nextflow binary."""
    return any(
        isinstance(child, ast.Constant)
        and isinstance(child.value, str)
        and "nextflow" in child.value.lower()
        for child in ast.walk(node)
    )


def process_launch_violations(root: Path = ROOT) -> list[str]:
    """A module that starts Nextflow itself instead of going through the layer.

    The import and symbol rules above only catch code that names the launcher
    API. A module that reaches for the binary directly
    (``subprocess.run(["nextflow", "run", ...])`` or ``os.system("nextflow")``)
    starts a pipeline with no plan, no ledger and no output verification, and
    used to pass every guard (2026-11-12 audit). The argv is a literal, so a
    static scan reads it exactly; a computed argv is out of a static guard's
    reach and is not guessed at.
    """
    violations: list[str] = []
    for path in production_modules(root):
        importer = module_name(path, root)
        if importer in ALLOWED_IMPORTERS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases = _bound_names(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target = _call_target(node, aliases)
            if target is None:
                continue
            module, _, symbol = target.rpartition(".")
            launches = (
                (module == "subprocess" and symbol in _SUBPROCESS_LAUNCHERS)
                or (
                    module == "os"
                    and symbol in {"system", "popen", "execv", "execve", "execvp", "execvpe"}
                )
                or (
                    module == "asyncio"
                    and symbol in {"create_subprocess_exec", "create_subprocess_shell"}
                )
            )
            if not launches or not node.args:
                continue
            if _literal_mentions_nextflow(node.args[0]):
                violations.append(f"{importer}:{node.lineno}: launches nextflow through {target}")
    return violations


# --- the guard itself: a synthetic module must not slip through --------------


def _probe_tree(tmp_path: Path, source: str) -> Path:
    """A throwaway tree with one module under loom/, scanned like the real one."""
    root = tmp_path / "tree"
    module = root / "loom" / "probe.py"
    module.parent.mkdir(parents=True)
    module.write_text(source, encoding="utf-8")
    return root


@pytest.mark.parametrize(
    "source",
    [
        "from loom.runner.nextflow import *\n",
        "from loom.runner import *\n",
        "from loom.app.runner import *\n",
    ],
)
def test_a_star_import_of_the_launcher_is_a_violation(tmp_path: Path, source: str) -> None:
    """A star import hands out run_pipeline without ever naming it."""
    assert import_violations(_probe_tree(tmp_path, source)) != []


@pytest.mark.parametrize(
    "source",
    [
        'import importlib\nimportlib.import_module("loom.runner.nextflow")\n',
        'from importlib import import_module\nimport_module("loom.runner.nextflow")\n',
        '__import__("loom.runner.nextflow")\n',
    ],
)
def test_a_dynamic_import_of_the_launcher_is_a_violation(tmp_path: Path, source: str) -> None:
    """A literal dynamic import is a static fact the guard can read."""
    assert call_violations(_probe_tree(tmp_path, source)) != []


def test_a_named_non_launch_import_stays_allowed(tmp_path: Path) -> None:
    """The ruled boundary: a named non-launch primitive cannot start a process."""
    root = _probe_tree(
        tmp_path,
        "from loom.runner.nextflow import PipelineRunRequest, check_nextflow\n",
    )

    assert import_violations(root) == []
    assert call_violations(root) == []


def test_an_ordinary_module_has_no_violations(tmp_path: Path) -> None:
    """The guard does not fire on a module that only uses the execution layer."""
    root = _probe_tree(tmp_path, "from loom.execution.service import PlanService\n")

    assert import_violations(root) == []
    assert call_violations(root) == []


@pytest.mark.parametrize(
    "source",
    [
        "import loom.runner\nloom.runner.run_pipeline(None, None)\n",
        "import loom.runner as runner\nrunner.run_pipeline(None, None)\n",
    ],
)
def test_a_call_through_the_package_reexport_is_a_violation(tmp_path: Path, source: str) -> None:
    """loom.runner re-exports run_pipeline: a package attribute call must fail."""
    assert call_violations(_probe_tree(tmp_path, source)) != []


# --- the behavioural rule: no direct subprocess launch of Nextflow ----------


def test_no_production_module_launches_nextflow_outside_the_execution_layer() -> None:
    """The one launch site is a behaviour, not a symbol name.

    The import/symbol guards above catch a module that names run_pipeline. They
    do not catch ``subprocess.run(["nextflow", ...])``, which starts a pipeline
    with no plan, no ledger and no verified outputs (2026-11-12 audit). This
    scan closes that hole over the real checkout.
    """
    assert process_launch_violations() == []


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess\nsubprocess.run(['nextflow', 'run', 'main.nf'])\n",
        "import subprocess as sp\nsp.Popen(['nextflow', 'run'])\n",
        "from subprocess import run as spawn\nspawn(['/usr/bin/nextflow', '-version'])\n",
        "import os\nos.system('nextflow run main.nf')\n",
    ],
)
def test_a_direct_nextflow_launch_is_a_violation(tmp_path: Path, source: str) -> None:
    """Every alias shape of a direct launch is a static fact the guard reads."""
    assert process_launch_violations(_probe_tree(tmp_path, source)) != []


def test_a_non_nextflow_subprocess_call_stays_allowed(tmp_path: Path) -> None:
    """The rule is about Nextflow, not about subprocess itself."""
    root = _probe_tree(
        tmp_path,
        "import subprocess\nsubprocess.run(['samtools', 'flagstat', 'in.bam'])\n",
    )

    assert process_launch_violations(root) == []


@pytest.mark.parametrize(
    "source",
    [
        "import os\nos.execv('/usr/bin/nextflow', ['nextflow', 'run'])\n",
        "import asyncio\nasync def f():\n    await asyncio.create_subprocess_exec('nextflow', 'run')\n",
    ],
)
def test_a_low_level_nextflow_launch_is_a_violation(tmp_path: Path, source: str) -> None:
    """os.exec* and asyncio subprocess helpers are launch paths too."""
    assert process_launch_violations(_probe_tree(tmp_path, source)) != []
