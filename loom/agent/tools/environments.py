"""Dynamic environments: isolated pixi/conda envs with a recorded lock file.

The base venv deliberately carries no bioinformatics CLIs (mafft, iqtree2,
fastp, bwa, salmon, scanpy): they are heavy, version-sensitive and often need
bioconda. This tool lets the agent ask for an isolated environment built from
conda-forge + bioconda and records the manager's lock file, so a run's
provenance can name the exact package set instead of "whatever was installed".

The environment path is a pure function of (manager, sorted packages), so the
same request is idempotent across sessions and restarts; the optional name is
only a human label (a breadcrumb next to the env), never part of the path.
Commands are argv lists, never shell lines: a package name stays one literal
argument.

Whether a manager exists is a runtime fact: with none installed the tool
returns a structured environment_manager_missing refusal instead of failing the
session. The manager runner is injectable so tests (and alternative backends)
never install a real package.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec

__all__ = [
    "DEFAULT_TIMEOUT_S",
    "ENVIRONMENT_CREATE_FAILED",
    "ENVIRONMENT_LOCK_MISSING",
    "ENVIRONMENT_MANAGER_MISSING",
    "ENVIRONMENT_NOT_FOUND",
    "MANAGER_ORDER",
    "EnsureEnvironmentArgs",
    "EnvLockArgs",
    "EnvironmentTools",
    "environment_bin",
    "environment_prefix",
    "environment_process_env",
    "list_environments",
    "resolve_env_argument",
    "resolve_environment",
]

logger = logging.getLogger(__name__)

#: Managers in preference order: pixi locks best, conda family is the fallback.
MANAGER_ORDER = ("pixi", "micromamba", "mamba", "conda")

ENSURE_ENVIRONMENT = "ensure_environment"
ENV_LOCK = "env_lock"

#: No manager binary on PATH: an actionable refusal, not a crash.
ENVIRONMENT_MANAGER_MISSING = "environment_manager_missing"
#: The manager ran and failed (or claimed success without creating the env).
ENVIRONMENT_CREATE_FAILED = "environment_create_failed"
#: The requested environment directory does not exist under env_root.
ENVIRONMENT_NOT_FOUND = "environment_not_found"
#: The environment exists but has no lock file to record yet.
ENVIRONMENT_LOCK_MISSING = "environment_lock_missing"

#: How long one manager command may take (a conda solve is slow but bounded).
DEFAULT_TIMEOUT_S = 900

#: Safety bound on one manager command's echoed output. The tool returns the
#: manager's full log (conda/pixi diagnostics are the point of the call); only
#: a pathological payload is cut, and the cut is named in the text.
MAX_OUTPUT_CHARS = 1_000_000

#: One conda package spec: no leading dash, no whitespace, no shell metacharacters.
#: The argv construction already prevents shell injection; this also prevents a
#: package name from being read as a manager flag ("--yes").
PACKAGE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._+:!<>=~*-]*$"

#: The label breadcrumb written next to an environment that was given a name.
LABEL_FILE = ".loom-env.json"

#: (argv, cwd) -> (exit code, captured output). Injected so tests never install.
Runner = Callable[[list[str], Path], tuple[int, str]]

PackageSpec = Annotated[
    str,
    Field(min_length=1, max_length=100, pattern=PACKAGE_PATTERN),
]


#: Sub-directories of an environment that hold its executables, in order.
#: conda, micromamba and mamba create a top-level bin/; pixi keeps the solved
#: environment under .pixi/envs/<name>/ and the project manifest at the root.
_ENV_PREFIXES = ("", ".pixi/envs/default")


def environment_prefix(env_dir: str | Path) -> Path:
    """The prefix directory of one environment (the parent of its bin).

    Raises:
        ValueError: The directory holds no solved environment yet.
    """
    root = Path(env_dir)
    for relative in _ENV_PREFIXES:
        candidate = root / relative if relative else root
        if (candidate / "bin").is_dir():
            return candidate
    raise ValueError(
        f"environment {root.name!r} has no bin/ yet: finish its creation with the manager"
    )


def environment_bin(env_dir: str | Path) -> Path:
    """The bin directory that makes an environment executables reachable."""
    return environment_prefix(env_dir) / "bin"


def resolve_environment(env_root: str | Path, name: str) -> Path:
    """One environment directory under env_root; traversal is refused.

    The name is a directory name, never a path: an absolute path or one with
    separators would let a tool argument read (and run) an arbitrary prefix on
    the host, which is exactly the boundary the sandbox exists to keep.

    Raises:
        ValueError: The name is not a plain directory name, or no such
            environment exists under the root.
    """
    root = Path(env_root).expanduser().resolve(strict=False)
    raw = str(name or "").strip()
    if not raw:
        raise ValueError("an environment name is required")
    candidate = Path(raw)
    if candidate.is_absolute() or len(candidate.parts) != 1 or raw in {".", ".."}:
        raise ValueError(f"{raw!r} is not an environment name")
    target = (root / candidate).resolve(strict=False)
    if target == root or root not in target.parents:
        raise ValueError(f"{raw!r} is not under the environment root {root}")
    if not target.is_dir():
        raise ValueError(f"no environment {raw!r} under {root}")
    return target


def environment_process_env(
    env_dir: str | Path, base: Mapping[str, str] | None = None
) -> dict[str, str]:
    """A process environment whose PATH and CONDA_PREFIX point at env_dir.

    A conda prefix is not usable by activation alone when the caller is not a
    shell: bin/ on PATH is what makes samtools resolve, and CONDA_PREFIX is
    what lets the packaged scripts find their own libraries.

    ``base=None`` is an empty environment, never ``os.environ``: agent tools
    pass the sandbox allowlist explicitly, and implicit inheritance would
    reintroduce the server's keys and tokens into an agent process (S1).
    """
    prefix = environment_prefix(env_dir)
    values = dict(base) if base is not None else {}
    current = values.get("PATH", "")
    bin_dir = str(prefix / "bin")
    values["PATH"] = f"{bin_dir}{os.pathsep}{current}" if current else bin_dir
    values["CONDA_PREFIX"] = str(prefix)
    return values


def list_environments(env_root: str | Path) -> list[dict[str, Any]]:
    """Every environment under env_root with the packages it declares.

    A read-only inventory for env_info: the agent must see what it already
    built instead of asking for a second environment with the same packages.
    """
    root = Path(env_root).expanduser()
    if not root.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        try:
            prefix = environment_prefix(entry)
        except ValueError:
            continue
        label: dict[str, Any] = {}
        try:
            raw = json.loads((entry / LABEL_FILE).read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                label = raw
        except (OSError, json.JSONDecodeError):
            label = {}
        found.append(
            {
                "name": entry.name,
                "label": label.get("name"),
                "packages": list(label.get("packages") or []),
                "path": str(entry),
                "prefix": str(prefix),
            }
        )
    return found


def resolve_env_argument(
    env_root: str | Path | None, raw: object
) -> tuple[Path | None, str | None]:
    """The (environment directory, error) of a tool optional env argument.

    Shared by run_tool and bash so both refuse the same names for the same
    reasons: an empty argument means "the base environment", a traversal
    attempt or an unknown name is an actionable error, never a silent fallback
    to the base environment.
    """
    name = str(raw or "").strip()
    if not name:
        return None, None
    if env_root is None:
        return None, "this session has no environment root; call ensure_environment first"
    try:
        env_dir = resolve_environment(env_root, name)
        environment_prefix(env_dir)
    except ValueError as exc:
        return None, str(exc)
    return env_dir, None


class EnsureEnvironmentArgs(ToolArgs):
    """A package set to install; the optional name is only a human label."""

    packages: list[PackageSpec] = Field(
        min_length=1,
        max_length=50,
        description=(
            "Conda/bioconda package specs, e.g. ['mafft', 'iqtree2'] or ['salmon=1.10']. "
            "The environment is keyed by the sorted set, so order does not matter."
        ),
    )
    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Optional human label for the environment (never changes its path).",
    )


class EnvLockArgs(ToolArgs):
    """The environment whose lock file should be recorded."""

    name: str = Field(
        min_length=1,
        max_length=200,
        description=(
            "Environment directory name (the env-... slug from ensure_environment) "
            "or a path inside the environment root."
        ),
    )


class EnvironmentTools:
    """ensure_environment + env_lock, bound to one workspace and env root."""

    def __init__(
        self,
        workspace: Path,
        env_root: Path,
        manager: str | None = None,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        runner: Runner | None = None,
        on_ready: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        workspace_root = Path(workspace).resolve()
        raw_root = Path(env_root)
        # A relative env_root is a workspace-relative path; an absolute one may
        # live on a shared volume, so it is not forced inside the workspace.
        self._env_root = (
            raw_root if raw_root.is_absolute() else workspace_root / raw_root
        ).resolve()
        if manager is not None and manager not in MANAGER_ORDER:
            raise ValueError(
                f"unknown environment manager {manager!r}: expected one of {', '.join(MANAGER_ORDER)}"
            )
        self._manager = manager or _detect_manager()
        self._manager_bin = (
            (shutil.which(self._manager) or self._manager) if self._manager else None
        )
        self._timeout_s = max(1, int(timeout_s))
        self._runner: Runner = runner if runner is not None else self._run_manager
        # Provenance seam: the caller records the environment (path, packages,
        # lock digest) as a session fact, so a report names the exact package
        # set a run used instead of "whatever the base image had".
        self._on_ready = on_ready

    def register(self, registry: ToolRegistry) -> None:
        """Publish both tools: creating an env and recording its lock file."""
        registry.register(
            ToolSpec(
                name=ENSURE_ENVIRONMENT,
                description=(
                    "Create (or reuse) an isolated conda/pixi environment from conda-forge + "
                    "bioconda for bioinformatics CLIs that the base environment lacks "
                    "(mafft, iqtree2, fastp, bwa, salmon, scanpy, ...). Returns the environment "
                    "path and the lock file with its sha256 for provenance. Repeating the same "
                    "package set reuses the existing environment."
                ),
                effect=ToolEffect.COMPUTE,
                args_model=EnsureEnvironmentArgs,
                run=self.ensure_environment,
                parallel_safe=False,
            )
        )
        registry.register(
            ToolSpec(
                name=ENV_LOCK,
                description=(
                    "Report the lock file (pixi.lock or conda-meta/history) of an environment "
                    "created by ensure_environment, with its sha256: record it in provenance "
                    "instead of listing packages by hand."
                ),
                effect=ToolEffect.COMPUTE,
                args_model=EnvLockArgs,
                run=self.env_lock,
                parallel_safe=False,
            )
        )

    def ensure_environment(self, args: Mapping[str, Any]) -> ToolResult:
        """Create the deterministic environment for a package set, or reuse it."""
        packages = sorted({str(item).strip() for item in args.get("packages") or []} - {""})
        if not packages:
            return ToolResult(ok=False, error="ensure_environment: packages must not be empty")
        label = _label(args.get("name"))
        if self._manager is None or self._manager_bin is None:
            return ToolResult(
                ok=False,
                error_code=ENVIRONMENT_MANAGER_MISSING,
                error=(
                    "ensure_environment: no environment manager found on PATH "
                    f"({' -> '.join(MANAGER_ORDER)}). Install pixi or micromamba, or use bash "
                    "for an environment this host already provides."
                ),
                data={"packages": packages},
            )
        env_dir = self._env_root / self._slug(packages)
        try:
            self._env_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return ToolResult(
                ok=False,
                error_code=ENVIRONMENT_CREATE_FAILED,
                error=f"ensure_environment: cannot create {self._env_root}: {exc}",
                data={"packages": packages},
            )
        if env_dir.is_dir():
            # Reuse is idempotent, but a label supplied later is still recorded:
            # the breadcrumb is metadata, not part of the environment identity.
            self._write_label(env_dir, packages, label)
            return self._ready(env_dir, packages, label, reused=True)
        for argv in self._create_commands(env_dir, packages):
            code, output = self._runner(argv, self._env_root)
            if code != 0:
                return ToolResult(
                    ok=False,
                    error_code=ENVIRONMENT_CREATE_FAILED,
                    error=(
                        f"ensure_environment: {argv[0]} exited {code} for {env_dir.name}"
                        f"\n{_echo(output)}"
                    ).rstrip(),
                    data={
                        "path": str(env_dir),
                        "manager": self._manager,
                        "packages": packages,
                        "argv": argv,
                    },
                )
        if not env_dir.is_dir():
            return ToolResult(
                ok=False,
                error_code=ENVIRONMENT_CREATE_FAILED,
                error=(
                    f"ensure_environment: {self._manager} reported success but created no "
                    f"environment at {env_dir}"
                ),
                data={"path": str(env_dir), "manager": self._manager, "packages": packages},
            )
        self._write_label(env_dir, packages, label)
        return self._ready(env_dir, packages, label, reused=False)

    def env_lock(self, args: Mapping[str, Any]) -> ToolResult:
        """The lock file of one environment, with its sha256, as JSON."""
        raw = str(args.get("name") or "").strip()
        if not raw:
            return ToolResult(ok=False, error="env_lock: name is required")
        env_dir = self._resolve_env(raw)
        if env_dir is None:
            return ToolResult(
                ok=False,
                error_code=ENVIRONMENT_NOT_FOUND,
                error=f"env_lock: no environment {raw!r} under {self._env_root}",
            )
        lock = self._lock_path(env_dir)
        if lock is None:
            return ToolResult(
                ok=False,
                error_code=ENVIRONMENT_LOCK_MISSING,
                error=(
                    f"env_lock: {env_dir.name} has no lock file yet (pixi.lock or "
                    "conda-meta/history); finish the environment creation first"
                ),
                data={"name": env_dir.name, "path": str(env_dir)},
            )
        digest = _sha256(lock)
        data: dict[str, Any] = {
            "name": env_dir.name,
            "path": str(env_dir),
            "lock_path": str(lock),
            "lock_sha256": digest,
        }
        return ToolResult(
            ok=True,
            output=json.dumps(data, ensure_ascii=False),
            summary=f"env_lock: {env_dir.name} sha256:{digest[:12] if digest else 'unreadable'}",
            data=data,
        )

    def _slug(self, packages: Sequence[str]) -> str:
        """Deterministic directory name: env-<sha256(manager + sorted packages)[:12]>."""
        key = "\0".join([self._manager or "", *sorted(packages)])
        return f"env-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:12]}"

    def _create_commands(self, env_dir: Path, packages: list[str]) -> list[list[str]]:
        """The manager argv for one environment (pixi needs init, then add)."""
        manager = self._manager_bin or ""
        channels = ["-c", "conda-forge", "-c", "bioconda"]
        if self._manager == "pixi":
            # pixi has no "create -p": a project directory holds the env and the
            # lock, so init + add in that directory is the equivalent.
            return [
                [manager, "init", str(env_dir)],
                [
                    manager,
                    "add",
                    "--manifest-path",
                    str(env_dir / "pixi.toml"),
                    *channels,
                    *packages,
                ],
            ]
        return [[manager, "create", "-y", "-p", str(env_dir), *channels, *packages]]

    def _lock_path(self, env_dir: Path) -> Path | None:
        """The provenance lock of an environment: pixi.lock, else conda-meta/history."""
        for candidate in (env_dir / "pixi.lock", env_dir / "conda-meta" / "history"):
            if candidate.is_file():
                return candidate
        return None

    def _resolve_env(self, raw: str) -> Path | None:
        """Resolve an env name or path, refusing anything outside env_root."""
        try:
            candidate = Path(raw).expanduser()
        except RuntimeError:  # an unknown ~user is not an environment name
            return None
        target = (candidate if candidate.is_absolute() else self._env_root / candidate).resolve()
        if target == self._env_root or self._env_root not in target.parents:
            return None
        return target if target.is_dir() else None

    def _ready(
        self,
        env_dir: Path,
        packages: list[str],
        label: str | None,
        *,
        reused: bool,
    ) -> ToolResult:
        """The successful result of an existing environment, lock included."""
        lock = self._lock_path(env_dir)
        digest = _sha256(lock) if lock is not None else None
        data: dict[str, Any] = {
            "path": str(env_dir),
            "manager": self._manager,
            "packages": packages,
            "lock_path": str(lock) if lock is not None else None,
            "lock_sha256": digest,
            "name": label,
        }
        if self._on_ready is not None:
            try:
                self._on_ready(dict(data))
            except Exception:  # recording is best-effort, never the tool outcome
                logger.warning("cannot record environment %s for provenance", env_dir.name)
        verb = "reused" if reused else "created"
        output = f"{verb} environment {env_dir.name} at {env_dir} (manager {self._manager})"
        if lock is not None:
            output += f"\nlock: {lock} sha256:{digest or 'unreadable'}"
        else:
            output += "\nlock: no lock file yet; run the manager to completion for provenance"
        return ToolResult(
            ok=True,
            output=output,
            summary=(
                f"ensure_environment: {env_dir.name} "
                f"({self._manager}, {len(packages)} packages, {verb})"
            ),
            data=data,
        )

    def _write_label(self, env_dir: Path, packages: list[str], label: str | None) -> None:
        """Record the human label and package set next to the env (a breadcrumb)."""
        if label is None:
            return
        payload = {"name": label, "manager": self._manager, "packages": packages}
        try:
            (env_dir / LABEL_FILE).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        except OSError:
            logger.warning("cannot write the environment label for %s", env_dir)

    def _run_manager(self, argv: list[str], cwd: Path) -> tuple[int, str]:
        """Run one manager command with the instance timeout (the default runner)."""
        try:
            completed = subprocess.run(
                argv,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=self._timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return 124, f"timed out after {self._timeout_s}s: {' '.join(argv)}"
        except OSError as exc:
            return 127, f"cannot start {argv[0]}: {exc}"
        output = (completed.stdout or "") + (completed.stderr or "")
        return completed.returncode, output


def _detect_manager() -> str | None:
    """First installed manager in preference order, or None when the host has none."""
    for name in MANAGER_ORDER:
        if shutil.which(name) is not None:
            return name
    return None


def _echo(output: str) -> str:
    """The manager's full output, or a cut that names itself at the safety bound."""
    if len(output) <= MAX_OUTPUT_CHARS:
        return output
    return (
        output[:MAX_OUTPUT_CHARS]
        + f"\n… [manager output cut at {MAX_OUTPUT_CHARS:,} characters; the source wrote more]"
    )


def _label(raw: Any) -> str | None:
    """A human label collapsed to one short token, or None when unusable."""
    text = str(raw or "").strip()
    if not text:
        return None
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")[:48]
    return cleaned or None


def _sha256(path: Path) -> str | None:
    """Hex sha256 of one file, or None when it cannot be read."""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()
