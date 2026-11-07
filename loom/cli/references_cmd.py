"""CLI for reference pinning: loom references pin / loom references verify (Task 9).

The references group keeps the historical bare invocation (entry list with an
exit-status gate, plus --hash and --verify registry lint) as its callback, so
existing scripts and CI keep working; pin and verify add checksum pinning on
top (docs/references-pinning.md).
"""

from __future__ import annotations

from pathlib import Path

import typer
import yaml

from loom.core.config import LoomConfig
from loom.references.pin import entry_name, pin_entry, select_entries, verify_entry
from loom.registry.references import (
    PLACEHOLDER_SHA256,
    ReferenceEntry,
    hash_tree,
    load_references,
)

references_app = typer.Typer(
    name="references",
    help="Pin and verify reference checksums (references/registry.yaml).",
    no_args_is_help=False,
)


def _resolve_registry_path(registry: Path | None) -> Path:
    """Same resolution as before: --registry, else config references_path."""
    path = registry
    if path is None:
        config_path = Path(LoomConfig().references_path)
        path = config_path / "registry.yaml" if config_path.is_dir() else config_path
    return path


def _load(path: Path) -> list[ReferenceEntry]:
    try:
        return load_references(path)
    except (OSError, yaml.YAMLError, ValueError) as exc:
        typer.echo(f"cannot load reference registry {path}: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@references_app.callback(invoke_without_command=True)
def references_root(
    ctx: typer.Context,
    registry: Path | None = typer.Option(
        None,
        "--registry",
        help="Path to the reference registry YAML (default: config references_path).",
    ),
    hash_dir: Path | None = typer.Option(
        None,
        "--hash",
        exists=True,
        file_okay=False,
        readable=True,
        help="Print the pinned sha256 of a reference directory and exit.",
    ),
    verify: bool = typer.Option(
        False,
        "--verify",
        help="Check every entry (pin, locator, params, duplicates) and exit 1 on problems.",
    ),
) -> None:
    """List reference-registry entries; hash a directory; verify the registry.

    Every entry is printed with its pin status: pinned (a real 64-hex
    sha256) or UNPINNED (the literal PLACEHOLDER). Exit 0 when all
    entries are pinned, 1 when at least one is unpinned or the registry
    cannot be loaded — CI gates on this.

    --hash DIR is the command a domain expert runs to fill sha256 for
    a reference kept as a directory. --verify additionally checks that a
    pinned entry has a locator and that params stay inside the root.
    """
    if ctx.invoked_subcommand is not None:
        return

    if hash_dir is not None:
        typer.echo(hash_tree(hash_dir))
        return

    path = _resolve_registry_path(registry)
    entries = _load(path)

    if verify:
        from loom.registry.references import verify_registry

        problems = verify_registry(entries)
        for problem in problems:
            typer.echo(f"PROBLEM  {problem}", err=True)
        if problems:
            raise typer.Exit(code=1)
        typer.echo(
            f"registry ok: {len(entries)} reference(s) pinned and located "
            "(http(s) locators are not probed)"
        )
        return

    unpinned: list[ReferenceEntry] = []
    for entry in entries:
        identity = f"{entry.organism}/{entry.assembly} ({entry.source} {entry.source_release})"
        if entry.sha256 == PLACEHOLDER_SHA256:
            unpinned.append(entry)
            typer.echo(f"UNPINNED  {identity}")
        else:
            typer.echo(f"pinned    {identity}")

    if unpinned:
        typer.echo(
            f"{len(unpinned)} of {len(entries)} reference(s) UNPINNED — "
            "fill the real sha256 in references/registry.yaml "
            "(domain-expert data task)",
            err=True,
        )
        raise typer.Exit(code=1)
    typer.echo(f"all {len(entries)} reference(s) pinned")
    if not entries:
        typer.echo("warning: the reference registry is empty", err=True)


@references_app.command("pin")
def pin(
    name: str | None = typer.Argument(
        None,
        help="Reference name 'organism/assembly' (see 'loom references'); omit only with --all.",
    ),
    all_: bool = typer.Option(False, "--all", help="Pin every registry entry."),
    file: Path | None = typer.Option(
        None,
        "--file",
        exists=True,
        help=(
            "Hash this local file or directory instead of downloading the locator "
            "(for reference archives an admin placed on the volume); also sets locator."
        ),
    ),
    registry: Path | None = typer.Option(
        None,
        "--registry",
        help="Path to the reference registry YAML (default: config references_path).",
    ),
) -> None:
    """Compute sha256 for a reference and write the pin into the registry.

    The source is the entry's locator (downloaded when it is an http(s) URL)
    or --file for data an admin placed on the volume. The pin's source and
    date are recorded next to the checksum (pinned_from / pinned_at).
    """
    path = _resolve_registry_path(registry)
    entries = _load(path)
    try:
        selected = select_entries(entries, name, all_=all_)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if file is not None and len(selected) > 1:
        typer.echo("--file pins a single reference; pass a name instead of --all", err=True)
        raise typer.Exit(code=1)

    failed = False
    for entry in selected:
        try:
            result = pin_entry(path, entry, file=file)
        except (OSError, ValueError) as exc:
            typer.echo(f"failed {entry_name(entry)} — {exc}", err=True)
            failed = True
            continue
        typer.echo(f"pinned {result.name} sha256={result.sha256} from {result.pinned_from}")
    if failed:
        raise typer.Exit(code=1)
    typer.echo(f"updated {path}")
    typer.echo("verify with: loom references verify")


@references_app.command("verify")
def verify(
    name: str | None = typer.Argument(
        None,
        help="Reference name 'organism/assembly'; omitted checks every entry.",
    ),
    registry: Path | None = typer.Option(
        None,
        "--registry",
        help="Path to the reference registry YAML (default: config references_path).",
    ),
) -> None:
    """Recompute checksums from the locators and compare with the pins.

    Exit 0 when every checked reference matches, 1 on any mismatch,
    unpinned entry or unreadable source.
    """
    path = _resolve_registry_path(registry)
    entries = _load(path)
    try:
        selected = entries if name is None else select_entries(entries, name, all_=False)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    failed = False
    for entry in selected:
        ok, message = verify_entry(entry)
        typer.echo(message, err=not ok)
        failed = failed or not ok
    if failed:
        raise typer.Exit(code=1)
    typer.echo(f"verified {len(selected)} reference(s)")
