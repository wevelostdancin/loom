"""CLI: loom provenance verify — check a crate without running Loom.

The point of an external contract is that the receiver of a package can check
it with a single command and a plain exit code, in CI or by hand.
"""

from __future__ import annotations

import json
from pathlib import Path

import typer

from loom.provenance.crate_check import check_crate

provenance_app = typer.Typer(
    name="provenance",
    help="Verify an exported RO-Crate (descriptor, root dataset, declared parts).",
    no_args_is_help=True,
)


@provenance_app.command("verify")
def verify(
    # exists=False on purpose: a machine consumer with --json must get a JSON
    # report and exit 1 for a missing path, not typer's exit 2 on stderr.
    path: Path = typer.Argument(
        ...,
        help="Crate directory or its ro-crate-metadata.json.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable report."),
) -> None:
    """Check a RO-Crate and exit non-zero when it does not verify."""
    report = check_crate(path)
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "ok": report.ok,
                    "path": report.path,
                    "entities": report.entities,
                    "parts": report.parts,
                    "missing": list(report.missing),
                    "problems": [
                        {"code": problem.code, "detail": problem.detail}
                        for problem in report.problems
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        state = "ok" if report.ok else "FAILED"
        typer.echo(
            f"{state}: {report.path} ({report.entities} entities, {report.parts} declared part(s))"
        )
        for problem in report.problems:
            typer.echo(f"  {problem.code}: {problem.detail}")
    if not report.ok:
        raise typer.Exit(1)
