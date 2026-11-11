#!/usr/bin/env python3
"""Generate ``docs/api-index.md`` from the FastAPI route decorators in ``loom/server``.

Why AST instead of ``app.routes``: importing the app constructs the FastAPI
instance, reads configuration and touches the environment, so the index could
only be produced on a machine that can start the server. CI has the source tree
and nothing else, which is exactly what an AST walk needs.

The generator is deterministic: routes are sorted, no timestamps and no
absolute paths land in the file, so a stale index shows up as a plain diff.

Usage:
    python ci/check_api_docs.py            # regenerate docs/api-index.md
    python ci/check_api_docs.py --check    # exit 1 if the checked-in file is stale
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = REPO_ROOT / "loom" / "server"
OUTPUT_PATH = REPO_ROOT / "docs" / "api-index.md"

#: Decorator names that register a route on a FastAPI app or router.
ROUTE_METHODS = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options", "api_route", "websocket"}
)

#: Block statements whose bodies can hold another router or route.
_BLOCK_STATEMENTS = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)


@dataclass(frozen=True)
class Router:
    """A local ``APIRouter(...)`` binding: its path prefix and auth dependency."""

    prefix: str
    secured: bool


@dataclass(frozen=True)
class Route:
    """One route decorator resolved to the HTTP surface it publishes."""

    source: str
    method: str
    path: str
    handler: str
    summary: str
    auth: str


def _constant_string(node: ast.expr | None) -> str | None:
    """Return ``node`` when it is a string literal, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    """Return the value of keyword ``name`` in ``call`` (None when absent)."""
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _has_dependencies(call: ast.Call) -> bool:
    """Whether a decorator or router declares an auth dependency."""
    value = _keyword(call, "dependencies")
    if value is None:
        return False
    if isinstance(value, (ast.List, ast.Tuple)):
        return bool(value.elts)
    return not (isinstance(value, ast.Constant) and value.value is None)


def _callable_name(node: ast.expr) -> str:
    """Last name of a call target: ``APIRouter``, ``router.get``, ..."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _router_bindings(body: Iterable[ast.stmt]) -> dict[str, Router]:
    """Collect ``x = APIRouter(prefix=..., dependencies=...)`` bindings."""
    routers: dict[str, Router] = {}
    for statement in body:
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets, value = [statement.target], statement.value
        else:
            continue
        if not isinstance(value, ast.Call) or _callable_name(value.func) != "APIRouter":
            continue
        prefix = _constant_string(_keyword(value, "prefix")) or ""
        router = Router(prefix=prefix, secured=_has_dependencies(value))
        for target in targets:
            if isinstance(target, ast.Name):
                routers[target.id] = router
    return routers


def _child_bodies(statement: ast.stmt) -> list[list[ast.stmt]]:
    """Bodies nested inside a block statement (branches, handlers, finally)."""
    bodies: list[list[ast.stmt]] = []
    if isinstance(statement, _BLOCK_STATEMENTS):
        bodies.append(statement.body)
        orelse = getattr(statement, "orelse", [])
        if orelse:
            bodies.append(orelse)
    if isinstance(statement, ast.Try):
        bodies.extend(handler.body for handler in statement.handlers)
        if statement.finalbody:
            bodies.append(statement.finalbody)
    return bodies


def _method_of(decorator: ast.Call, attribute: str) -> str:
    """HTTP method for a route decorator; ``api_route`` reads ``methods=[...]``."""
    if attribute == "websocket":
        return "WS"
    if attribute == "api_route":
        methods = _keyword(decorator, "methods")
        if isinstance(methods, (ast.List, ast.Tuple)) and methods.elts:
            first = _constant_string(methods.elts[0])
            if first is not None:
                return first.upper()
        return "GET"
    return attribute.upper()


def _join(prefix: str, path: str) -> str:
    """Mount a route path under its router prefix the way FastAPI does."""
    if not prefix:
        return path
    return prefix.rstrip("/") + "/" + path.lstrip("/")


def _summary(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """First line of the handler docstring, stripped; "" when undocumented."""
    docstring = ast.get_docstring(node, clean=True)
    if not docstring:
        return ""
    return docstring.splitlines()[0].strip()


def _routes_in_function(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    scope: dict[str, Router],
    source: str,
    routes: list[Route],
    unattributed: list[str],
) -> None:
    """Resolve every route decorator on ``node`` against the enclosing scope."""
    for decorator in node.decorator_list:
        if not isinstance(decorator, ast.Call):
            continue
        func = decorator.func
        if not isinstance(func, ast.Attribute) or func.attr not in ROUTE_METHODS:
            continue
        if not isinstance(func.value, ast.Name):
            unattributed.append(
                f"{source}:{decorator.lineno}: @<expression>.{func.attr} receiver is not a name"
            )
            continue
        path = _constant_string(decorator.args[0]) if decorator.args else None
        if path is None:
            unattributed.append(
                f"{source}:{decorator.lineno}: @{func.value.id}.{func.attr} has no literal path"
            )
            continue
        router = scope.get(func.value.id)
        secured = _has_dependencies(decorator) or (router is not None and router.secured)
        routes.append(
            Route(
                source=source,
                method=_method_of(decorator, func.attr),
                path=_join(router.prefix if router is not None else "", path),
                handler=node.name,
                summary=_summary(node),
                auth="secure" if secured else "open",
            )
        )


def _walk_body(
    body: list[ast.stmt],
    scope: dict[str, Router],
    source: str,
    routes: list[Route],
    unattributed: list[str],
) -> None:
    """Recurse through a module/function body, widening the router scope."""
    local_scope = {**scope, **_router_bindings(body)}
    for statement in body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _routes_in_function(statement, local_scope, source, routes, unattributed)
            _walk_body(statement.body, local_scope, source, routes, unattributed)
        elif isinstance(statement, ast.ClassDef):
            _walk_body(statement.body, local_scope, source, routes, unattributed)
        else:
            for child in _child_bodies(statement):
                _walk_body(child, local_scope, source, routes, unattributed)


def collect_routes() -> tuple[list[Route], list[str]]:
    """Parse every ``loom/server/*.py`` module and return routes + warnings."""
    routes: list[Route] = []
    unattributed: list[str] = []
    for path in sorted(SERVER_DIR.glob("*.py")):
        source = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=source)
        _walk_body(tree.body, {}, source, routes, unattributed)
    routes.sort(key=lambda route: (route.source, route.path, route.method))
    return routes, unattributed


def _escape(cell: str) -> str:
    """Keep a summary inside its markdown table cell."""
    return cell.replace("|", "\\|").replace("\n", " ").strip()


def render(routes: list[Route]) -> str:
    """Render the deterministic markdown index for ``routes``."""
    by_source: dict[str, list[Route]] = {}
    for route in routes:
        by_source.setdefault(route.source, []).append(route)
    lines = [
        "# API route index",
        "",
        "Generated by `ci/check_api_docs.py` from the route decorators in `loom/server/` — do not",
        "edit by hand. Regenerate with `python ci/check_api_docs.py`; CI runs",
        "`python ci/check_api_docs.py --check`, which fails when this file is stale.",
        "",
        "`docs/api.md` is the curated narrative reference (request/response shapes, auth flow and",
        "examples for the routes that matter most). This file is the exhaustive inventory, kept so",
        "drift between the two surfaces as a diff instead of as a client bug report.",
        "",
        "Auth: `secure` means the route carries the bearer/cookie dependency — on the decorator",
        "(`dependencies=secure`) or on the router it is mounted on; `open` means no dependency is",
        "attached. The `/auth/*` routes are open on purpose: they establish the session.",
        "",
        f"**{len(routes)} routes in {len(by_source)} modules.**",
    ]
    for source, source_routes in by_source.items():
        lines.extend(
            [
                "",
                f"## `{source}` — {len(source_routes)} routes",
                "",
                "| Method | Path | Handler | Summary | Auth |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for route in source_routes:
            summary = _escape(route.summary) or "(no docstring)"
            lines.append(
                f"| {route.method} | `{route.path}` | `{route.handler}` | "
                f"{summary} | {route.auth} |"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    """Regenerate the index, or verify it with ``--check``."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 when docs/api-index.md differs from the generated index",
    )
    args = parser.parse_args(argv[1:])
    routes, unattributed = collect_routes()
    for warning in unattributed:
        print(f"WARNING: {warning}", file=sys.stderr)
    expected = render(routes)
    relative = OUTPUT_PATH.relative_to(REPO_ROOT).as_posix()
    if args.check:
        if not OUTPUT_PATH.is_file():
            print(f"STALE: {relative} does not exist; run python ci/check_api_docs.py")
            return 1
        actual = OUTPUT_PATH.read_text(encoding="utf-8")
        if actual != expected:
            print(
                f"STALE: {relative} is out of date with loom/server; "
                "run python ci/check_api_docs.py and commit the result"
            )
            return 1
        print(f"OK: {relative} is up to date ({len(routes)} routes)")
        return 0
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(expected, encoding="utf-8")
    print(f"wrote {relative} ({len(routes)} routes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
