"""Readiness report: can this machine run a real paper test?

``loom reproduce --dry-run`` judges a *manifest*; it cannot know that the
machine has no Nextflow, no Docker daemon, or a reference cache it may not
write. ``loom doctor`` answers that separate question before a multi-hour run
is attempted, and names the exact fix for each missing piece.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import yaml

from loom.core.config import LoomConfig
from loom.registry.references import load_references, verify_registry
from loom.reproduce.plan import build_plan

#: ``ok`` — works, ``warn`` — the run may still work but something is missing,
#: ``fail`` — a real run cannot succeed.
Status = Literal["ok", "warn", "fail"]

#: Minimum Python the project declares.
MIN_PYTHON = (3, 11)

#: Seconds a probe binary may take before it is treated as broken.
PROBE_TIMEOUT_S = 15


@dataclass(frozen=True)
class Check:
    """One readiness probe."""

    name: str
    status: Status
    detail: str
    hint: str = ""


def _probe(argv: list[str]) -> tuple[bool, str]:
    """Run a version probe; return (worked, first non-empty line of output)."""
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    output = (completed.stdout or completed.stderr).strip().splitlines()
    return completed.returncode == 0, output[0] if output else ""


def check_python() -> Check:
    """The interpreter must satisfy ``requires-python``."""
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if tuple(sys.version_info[:2]) >= MIN_PYTHON:
        return Check("python", "ok", version)
    return Check(
        "python",
        "fail",
        version,
        f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required",
    )


def check_nextflow(config: LoomConfig) -> Check:
    """Nextflow must be installed and executable: nothing runs without it."""
    binary = config.nextflow.nextflow_path or shutil.which("nextflow") or "nextflow"
    if not Path(binary).exists() and shutil.which(binary) is None:
        return Check(
            "nextflow",
            "fail",
            f"not found: {binary}",
            "install Nextflow (curl -s https://get.nextflow.io | bash) or set LOOM_NEXTFLOW_PATH",
        )
    worked, line = _probe([binary, "-version"])
    if not worked:
        return Check("nextflow", "fail", f"{binary}: {line}", "the launcher failed; check Java")
    profile = config.nextflow.profile or "default"
    extra = f", config: {config.nextflow.config_file}" if config.nextflow.config_file else ""
    return Check("nextflow", "ok", f"{line or binary} (profile: {profile}{extra})")


def check_java() -> Check:
    """Nextflow is a Java launcher; a missing JVM is discovered too late."""
    binary = shutil.which("java")
    if binary is None:
        return Check(
            "java",
            "warn",
            "java not on PATH",
            "Nextflow needs Java 17+; install a JRE or set NXF_JAVA_HOME",
        )
    worked, line = _probe([binary, "-version"])
    return Check("java", "ok" if worked else "warn", line or binary)


def check_docker(config: LoomConfig) -> Check:
    """A ``docker`` profile needs a client *and* a running daemon."""
    profile = config.nextflow.profile
    if "docker" not in profile:
        return Check("docker", "ok", f"not needed for profile '{profile}'")
    binary = shutil.which("docker")
    if binary is None:
        return Check(
            "docker",
            "fail",
            f"docker client not found (profile '{profile}')",
            "install Docker, or run with --profile singularity/conda",
        )
    worked, line = _probe([binary, "info"])
    if not worked:
        return Check(
            "docker",
            "fail",
            "docker daemon is not reachable",
            "start Docker (Docker Desktop / `sudo systemctl start docker`)",
        )
    return Check("docker", "ok", line or binary)


def check_registry(config: LoomConfig) -> Check:
    """Every reference a paper needs must be pinned and located."""
    # Same resolution as the pre-flight: a directory means <dir>/registry.yaml.
    path = Path(config.references_path)
    if path.is_dir():
        path = path / "registry.yaml"
    if not path.is_file():
        return Check(
            "references",
            "warn",
            f"no reference registry at {path}",
            "copy references/registry.yaml and fill locator + sha256",
        )
    try:
        entries = load_references(path)
    except (OSError, ValueError) as exc:
        return Check("references", "fail", f"{path}: {exc}")
    if not entries:
        return Check("references", "warn", f"{path} is empty", "add the genomes your papers use")
    problems = verify_registry(entries)
    if problems:
        return Check(
            "references",
            "fail",
            f"{len(problems)} problem(s): {problems[0]}",
            f"run `loom references --verify --registry {path}` for the full list",
        )
    return Check("references", "ok", f"{len(entries)} reference(s) pinned and located")


def check_instruments(registry_path: str | Path = "instruments/registry.yaml") -> Check:
    """The pinned instrument containers from ``instruments/registry.yaml``.

    Doctor does not pull images, but it can say which of the pinned containers
    a real run would need and how to get them (``docker pull``). A missing
    docker client is not a blocker — Nextflow pulls on demand — so everything
    below ``ok`` here is a warning.
    """
    path = Path(registry_path)
    if not path.is_file():
        return Check(
            "instruments",
            "warn",
            f"no instrument registry at {path}",
            "add instruments/registry.yaml (see docs/instruments.md)",
        )
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        entries = payload.get("instruments", []) if isinstance(payload, dict) else []
        containers = [(str(item["name"]), str(item["container"])) for item in entries]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return Check("instruments", "fail", f"{path}: {exc}", "fix instruments/registry.yaml")
    if not containers:
        return Check("instruments", "warn", f"{path} lists no instruments", "add the pinned tools")
    if shutil.which("docker") is None:
        return Check(
            "instruments",
            "warn",
            f"docker unavailable: {len(containers)} image(s) not verified",
            "install Docker to pre-pull the instrument images",
        )
    states: list[str] = []
    missing: list[str] = []
    for name, image in containers:
        worked, _line = _probe(["docker", "image", "inspect", image])
        states.append(f"{name}: {'present' if worked else 'missing'}")
        if not worked:
            missing.append(image)
    hint = "; ".join(f"docker pull {image}" for image in missing)
    return Check("instruments", "warn" if missing else "ok", "; ".join(states), hint)


def check_reference_cache(config: LoomConfig) -> Check:
    """The cache is written on first use; an unwritable path fails mid-run."""
    cache = Path(config.reference_cache_dir)
    try:
        cache.mkdir(parents=True, exist_ok=True)
        probe = cache / ".doctor-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return Check("reference_cache", "fail", f"{cache}: {exc}", "set LOOM_REFERENCE_CACHE")
    return Check("reference_cache", "ok", str(cache))


def check_papers(config: LoomConfig, papers_dir: Path | None = None) -> Check:
    """How many paper manifests would pass the pre-flight right now."""
    root = papers_dir or Path("papers")
    manifests = sorted(root.glob("*/paper.yaml"))
    if not manifests:
        return Check(
            "papers",
            "warn",
            f"no manifests under {root}",
            "start from papers/_template/ or `loom pipeline new`",
        )
    ready: list[str] = []
    blocked: list[str] = []
    for manifest in manifests:
        try:
            plan = build_plan(manifest, config=config)
        except (OSError, ValueError) as exc:
            blocked.append(f"{manifest.parent.name}: {exc}")
            continue
        (ready if plan.ready else blocked).append(manifest.parent.name)
    if not ready:
        return Check(
            "papers",
            "warn",
            f"0/{len(manifests)} ready: {', '.join(blocked)}",
            "run `loom reproduce <paper.yaml> --dry-run` to see the FAIL rows",
        )
    return Check("papers", "ok", f"{len(ready)}/{len(manifests)} ready: {', '.join(ready)}")


def check_webapp(config: LoomConfig) -> Check:
    """The launcher opens the SPA at ``/``; without a build that page is a 503."""
    index = Path(config.webapp_dist) / "index.html"
    if index.is_file():
        return Check("webapp", "ok", str(index))
    return Check(
        "webapp",
        "fail",
        f"no built SPA at {index}",
        "build it: `cd webapp && npm ci && npm run build`",
    )


def check_sandbox() -> Check:
    """The agent shell is fail-closed without the platform sandbox (spec §5)."""
    if sys.platform == "darwin":
        binary = shutil.which("sandbox-exec")
        if binary is None:
            return Check(
                "sandbox",
                "fail",
                "sandbox-exec not found",
                "macOS ships it at /usr/bin/sandbox-exec; reinstall the system tools",
            )
        return Check("sandbox", "ok", binary)
    if sys.platform.startswith("linux"):
        binary = shutil.which("bwrap")
        if binary is None:
            return Check(
                "sandbox",
                "warn",
                "bwrap not found",
                "install bubblewrap (`apt install bubblewrap`); without it the agent "
                "shell stays fail-closed, or use the container backend",
            )
        return Check("sandbox", "ok", binary)
    return Check(
        "sandbox",
        "warn",
        f"no platform sandbox on {sys.platform}",
        "run loom inside WSL2 or Docker Desktop (spec §5)",
    )


def _git_checkout_root() -> Path:
    """Repository checkout that hosts this code, else the cwd (tool install)."""
    candidate = Path(__file__).resolve().parents[1]
    return candidate if (candidate / ".git").exists() else Path.cwd()


#: scp-like ``user@host:path``: no ``/`` before the host and no ``/`` or ``:``
#: in it, so a local path that happens to contain ``@`` is not mistaken for
#: userinfo (``/Volumes/Backup@2026/loom.git``). A greedy user part keeps the
#: whole userinfo out of the report even if it carries an extra ``@``.
_SCP_LIKE_REMOTE = re.compile(r"^[^/:]*@(?P<host_path>[^/:]+:.*)$")


def _redact_remote(remote: str) -> str:
    """Drop userinfo from a git remote before it reaches text or ``--json``.

    A remote may carry a token (``https://<token>@host/...``); ``loom doctor``
    prints its detail to the terminal and to CI logs, so the userinfo half of
    the URL must never survive. Host, port and path stay readable; a plain
    filesystem path is reported verbatim.
    """
    remote = remote.strip()
    try:
        parsed = urlsplit(remote)
    except ValueError:
        # A malformed URL must not crash the readiness report.
        return "<unparseable remote>"
    if parsed.scheme:
        netloc = parsed.netloc.rsplit("@", 1)[-1]
        return urlunsplit(parsed._replace(netloc=netloc))
    # scp-like ``user@host:path`` has no scheme for urllib to parse.
    match = _SCP_LIKE_REMOTE.match(remote)
    if match is not None:
        return match.group("host_path")
    return remote


def check_git_checkout(root: Path | None = None) -> Check:
    """Updates pull from origin; a checkout without one cannot be updated (§2)."""
    checkout = root if root is not None else _git_checkout_root()
    worked, remote = _probe(["git", "-C", str(checkout), "remote", "get-url", "origin"])
    if not worked or not remote:
        return Check(
            "git",
            "warn",
            f"no origin remote at {checkout}",
            "one-button updates need a clone with origin; reinstall with `uv tool install .`",
        )
    worked, head = _probe(["git", "-C", str(checkout), "rev-parse", "--short", "HEAD"])
    if not worked:
        return Check(
            "git",
            "fail",
            f"{checkout}: {head}",
            "the checkout is not a usable git repository",
        )
    return Check("git", "ok", f"{checkout} @ {head} (origin: {_redact_remote(remote)})")


def check_auth(config: LoomConfig) -> Check:
    """Login is configured when auth.json exists or a bearer token is set (§3)."""
    from loom.server.auth import auth_configured  # lazy: keeps `loom --version` light

    try:
        configured = auth_configured(config.auth_file)
    except ValueError as exc:
        return Check(
            "auth",
            "fail",
            f"corrupt auth file: {exc}",
            "re-run `loom set-password` (serve refuses a corrupt file, fail closed)",
        )
    if configured:
        return Check("auth", "ok", f"password login: {Path(config.auth_file).expanduser()}")
    if config.api_token:
        return Check("auth", "ok", "bearer token: LOOM_API_TOKEN is set")
    return Check(
        "auth",
        "warn",
        "no password and no token: loopback-only open mode",
        "set one with `loom set-password` (browser) or LOOM_API_TOKEN (machines)",
    )


def run_checks(config: LoomConfig, papers_dir: Path | None = None) -> list[Check]:
    """Run every readiness probe in a deterministic order."""
    return [
        check_python(),
        check_nextflow(config),
        check_java(),
        check_docker(config),
        check_registry(config),
        check_instruments(),
        check_reference_cache(config),
        check_papers(config, papers_dir),
        check_webapp(config),
        check_sandbox(),
        check_git_checkout(),
        check_auth(config),
    ]


def as_dict(checks: list[Check]) -> dict[str, object]:
    """JSON-ready view: ``{"ok": bool, "checks": [...]}``."""
    return {
        "ok": all(check.status != "fail" for check in checks),
        "checks": [asdict(check) for check in checks],
    }


__all__ = [
    "Check",
    "Status",
    "as_dict",
    "check_auth",
    "check_docker",
    "check_git_checkout",
    "check_instruments",
    "check_java",
    "check_nextflow",
    "check_papers",
    "check_python",
    "check_reference_cache",
    "check_registry",
    "check_sandbox",
    "check_webapp",
    "run_checks",
]
