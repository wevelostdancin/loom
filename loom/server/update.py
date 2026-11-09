"""Git probes behind the update check (spec §2.1) and the update pipeline (spec §2.2).

The check never touches the working tree: ``git ls-remote`` asks the remote
for ``origin/main`` and, when that commit is not in the local object database
yet, ``git fetch origin main`` downloads it (``.git`` metadata only — no
merge, no checkout). The fetch is lazy, i.e. only on a hash mismatch, because
counting "N commits from <date>" needs the remote commit object (spec §2.1).
:class:`UpdateOps` is the seam tests replace on ``app.state.update_ops``;
:func:`check_for_update` adds the in-memory cache so the UI can poll without
hitting the network every time.

The pipeline half is what ``scripts/update.sh`` and ``POST /system/update``
run: :func:`preflight` refuses (fail-closed) a checkout that cannot be
fast-forwarded, :func:`backup_sqlite` snapshots the database through the SQLite
backup API and :func:`drain` waits for active runs before the restart.

No secrets are read or returned here: the payload is commit hashes and dates.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "UpdateCheck",
    "UpdateError",
    "UpdateOps",
    "UpdateStep",
    "backup_sqlite",
    "check_for_update",
    "drain",
    "parse_steps",
    "preflight",
    "update_env",
]


@dataclass(frozen=True)
class UpdateCheck:
    """Result of one update probe (the JSON contract of ``/system/update-check``)."""

    update_available: bool
    #: Commits between HEAD and the remote commit; None when the remote commit
    #: object could not be read even after the lazy fetch. Unknown is never
    #: reported as 0, which the UI would render as "0 commits from <date>".
    behind_count: int | None
    remote_commit: str | None
    local_commit: str | None
    remote_date: str | None
    checked_at: str
    ui_update_supported: bool


@dataclass
class UpdateOps:
    """Read-only git operations for the update check.

    Attributes:
        repo_root: Repository to inspect; None uses the process working
            directory (the checkout ``loom serve`` was started from).
        timeout_s: Per-command timeout; a hung remote must not hang the API.
        ui_update_supported: Whether the deployment can update itself from the
            UI (false in a container, where the button is replaced by a hint).

    """

    repo_root: Path | None = None
    timeout_s: float = 10.0
    ui_update_supported: bool = True
    #: ``(monotonic-free wall clock, result)`` of the last probe, filled by
    #: :func:`check_for_update`; not part of the dataclass equality contract.
    _cached: tuple[float, UpdateCheck] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def _run(self, *args: str) -> subprocess.CompletedProcess[str] | None:
        """Run one git command; any failure (missing binary, non-repo) is None."""
        try:
            completed = subprocess.run(
                ["git", *args],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if completed.returncode != 0:
            return None
        return completed

    def _git(self, *args: str) -> str | None:
        """Run one git command and return its trimmed output; failure is None."""
        completed = self._run(*args)
        if completed is None:
            return None
        return completed.stdout.strip() or None

    def local_head(self) -> str | None:
        """Full SHA of the checked-out commit; None outside a git checkout."""
        return self._git("rev-parse", "HEAD")

    def remote_head(self) -> str | None:
        """Full SHA advertised for ``origin/main``; None when unreachable."""
        output = self._git("ls-remote", "origin", "main")
        if output is None:
            return None
        parts = output.split()
        return parts[0] if parts else None

    def fetch_remote(self) -> bool:
        """Download ``origin/main`` into the local object database.

        Only ``.git`` metadata is written: no working-tree file, branch or
        index is touched, and nothing is merged or checked out. This is the
        lazy half of the probe — ``ls-remote`` advertises a hash, and the
        count/date the UI shows need the commit object itself (spec §2.1).
        """
        return self._run("fetch", "--quiet", "--no-tags", "origin", "main") is not None

    def _count_behind(self, remote: str) -> tuple[int, str | None] | None:
        """Count commits and read the date, or None when the object is absent."""
        raw = self._git("rev-list", "--count", f"HEAD..{remote}")
        if raw is None:
            return None
        try:
            count = int(raw)
        except ValueError:
            return None
        return count, self._git("show", "-s", "--format=%cs", remote)

    def behind_count(self, remote: str) -> tuple[int, str | None] | None:
        """Commits between the local HEAD and ``remote``, plus its commit date.

        ``git ls-remote`` advertises a hash without downloading the commit, so
        a first ``rev-list`` normally fails: the remote is then fetched lazily
        (metadata only) and the probe retried. None means the commit object is
        still unreadable (the fetch failed), i.e. the count is unknown — it is
        not reported as 0, which would contradict ``update_available``.
        """
        counted = self._count_behind(remote)
        if counted is None:
            self.fetch_remote()
            counted = self._count_behind(remote)
        return counted


def _now() -> float:
    """Wall clock; a seam so tests can exercise the cache without sleeping."""
    return time.time()


def check_for_update(ops: UpdateOps, interval_s: int, now: float | None = None) -> UpdateCheck:
    """Probe the remote unless a result younger than ``interval_s`` is cached.

    ``update_available`` means "the remote has commits this checkout lacks":
    the hash comparison triggers the probe, and the lazy fetch makes the count
    readable so a checkout merely *ahead* of origin is not reported as behind.
    When the count stays unreadable the payload reports it as None (unknown)
    instead of 0, so no field pair contradicts the banner text.

    Args:
        ops: Git operations (real or a test double).
        interval_s: Cache lifetime in seconds; 0 always re-probes.
        now: Clock override; None reads the wall clock.

    Returns:
        The current (or cached) :class:`UpdateCheck`.

    """
    moment = _now() if now is None else now
    if ops._cached is not None and interval_s > 0 and moment - ops._cached[0] < interval_s:
        return ops._cached[1]
    local = ops.local_head()
    remote = ops.remote_head()
    behind: int | None
    remote_date: str | None
    # A lazy fetch is only justified by a hash mismatch: when the checkout is
    # current the count is 0 by definition and no network round-trip is made.
    if local is not None and remote is not None and local != remote:
        counted = ops.behind_count(remote)
        if counted is None:
            # The remote commit could not be read: only the hash comparison is
            # known, so the count and the date stay unknown rather than 0/None.
            behind, remote_date = None, None
            update_available = True
        else:
            behind, remote_date = counted
            # A readable count is authoritative: a checkout *ahead* of origin
            # is not an available update, even though the hashes differ.
            update_available = behind > 0
    else:
        behind, remote_date = 0, None
        update_available = False
    result = UpdateCheck(
        update_available=update_available,
        behind_count=behind,
        remote_commit=remote,
        local_commit=local,
        remote_date=remote_date,
        checked_at=datetime.fromtimestamp(moment, tz=UTC).isoformat(),
        ui_update_supported=ops.ui_update_supported,
    )
    ops._cached = (moment, result)
    return result


# ---------------------------------------------------------------------------
# The managed update pipeline (spec §2.2): preflight, backup, drain
# ---------------------------------------------------------------------------


class UpdateError(Exception):
    """The update refused to run; the message is the operator's instruction."""


@dataclass(frozen=True)
class UpdateStep:
    """One step of ``scripts/update.sh`` as ``POST /system/update`` reports it."""

    name: str
    ok: bool
    log: str


_STEP = "::step "
_STEP_OK = "::step-ok "
_STEP_FAIL = "::step-fail "


def parse_steps(stdout: str) -> list[UpdateStep]:
    """Turn the script's ``::step`` markers into structured steps.

    The protocol is line based: ``::step <name>`` opens a step, every following
    line is its log, and ``::step-ok <name>`` / ``::step-fail <name> <reason>``
    closes it. An unterminated step (the script died mid-step) is reported as
    failed, so a crash is never mistaken for success.
    """
    steps: list[UpdateStep] = []
    current: str | None = None
    log: list[str] = []
    for raw in stdout.splitlines():
        line = raw.rstrip()
        if line.startswith(_STEP):
            current, log = line[len(_STEP) :].strip(), []
        elif line.startswith(_STEP_OK):
            steps.append(
                UpdateStep(name=line[len(_STEP_OK) :].strip(), ok=True, log="\n".join(log))
            )
            current, log = None, []
        elif line.startswith(_STEP_FAIL):
            name, _, reason = line[len(_STEP_FAIL) :].strip().partition(" ")
            if reason:
                log.append(reason)
            steps.append(UpdateStep(name=name, ok=False, log="\n".join(log)))
            current, log = None, []
        elif current is not None:
            log.append(line)
    if current is not None:
        steps.append(UpdateStep(name=current, ok=False, log="\n".join(log)))
    return steps


def _run_git(repo: Path, *args: str, timeout_s: float = 60.0) -> subprocess.CompletedProcess[str]:
    """Run one git command in ``repo``; a spawn failure is an UpdateError."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(f"cannot run git ({exc}): update manually") from exc


def preflight(repo: Path) -> None:
    """Refuse to update unless the checkout is clean and fast-forwardable.

    Fail-closed (spec §2.2.1): every doubt is a refusal with an instruction and
    nothing is touched. The only write is ``git fetch origin main``, which
    updates ``.git`` metadata — no working-tree file, branch or index changes.

    Args:
        repo: The checkout to update.

    Raises:
        UpdateError: Not a checkout, no ``origin``, detached HEAD, uncommitted
            changes, unreachable remote, or a diverged branch.

    """
    repo = Path(repo)
    if _run_git(repo, "rev-parse", "--git-dir").returncode != 0:
        raise UpdateError(f"{repo} is not a git checkout: update manually (clone again)")
    if _run_git(repo, "remote", "get-url", "origin").returncode != 0:
        raise UpdateError(f"{repo} has no 'origin' remote: add it or update manually")
    if _run_git(repo, "symbolic-ref", "-q", "HEAD").returncode != 0:
        raise UpdateError("HEAD is detached: check out a branch, then update manually")
    status = _run_git(repo, "status", "--porcelain")
    if status.returncode != 0:
        raise UpdateError("cannot read the working tree status: update manually")
    if status.stdout.strip():
        raise UpdateError(
            "the working tree has uncommitted changes: commit or stash them, "
            "then update manually (nothing was touched)"
        )
    if _run_git(repo, "fetch", "--quiet", "--no-tags", "origin", "main").returncode != 0:
        raise UpdateError(
            "cannot fetch origin/main (network, credentials or a missing branch): update manually"
        )
    local = _run_git(repo, "rev-parse", "HEAD").stdout.strip()
    remote = _run_git(repo, "rev-parse", "FETCH_HEAD").stdout.strip()
    if not local or not remote:
        raise UpdateError("cannot resolve HEAD or origin/main: update manually")
    if local == remote:
        return
    merge_base = _run_git(repo, "merge-base", "HEAD", "FETCH_HEAD")
    base = merge_base.stdout.strip() if merge_base.returncode == 0 else ""
    if base not in {local, remote}:
        raise UpdateError(
            "the local branch and origin/main have diverged: update manually "
            "(this pipeline never merges or rebases)"
        )


def _backup_path(backups_dir: Path) -> Path:
    """A unique ``loom-YYYYmmdd-HHMMSS.db`` path (UTC stamp)."""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    candidate = backups_dir / f"loom-{stamp}.db"
    index = 1
    while candidate.exists() or candidate.with_suffix(".meta").exists():
        candidate = backups_dir / f"loom-{stamp}_{index}.db"
        index += 1
    return candidate


def _rotate(backups_dir: Path, keep: int, protect: Path) -> None:
    """Keep the ``keep`` newest snapshots (name order is time order).

    ``protect`` — the snapshot just written — always survives: a rotated-out
    name is reused within the same second, and the fresh copy must never be the
    one deleted.
    """
    if keep <= 0:
        return
    ordered = sorted(backups_dir.glob("loom-*.db"), key=lambda path: (path == protect, path.name))
    for old in ordered[:-keep]:
        old.unlink(missing_ok=True)
        old.with_suffix(".meta").unlink(missing_ok=True)


def backup_sqlite(db: Path, backups_dir: Path, keep: int = 5) -> Path:
    """Snapshot the SQLite database and rotate the oldest copies out.

    The copy is made through :meth:`sqlite3.Connection.backup`, not a file copy,
    so it stays consistent while the server keeps writing (WAL). The schema
    version travels next to the copy in a ``.meta`` file, so a restore knows
    what the snapshot holds.

    Args:
        db: Database to snapshot.
        backups_dir: Destination directory (created when missing).
        keep: How many snapshots to retain; 0 or less disables rotation.

    Returns:
        The snapshot path.

    Raises:
        UpdateError: The database is missing or cannot be copied.

    """
    db = Path(db)
    backups_dir = Path(backups_dir)
    if not db.is_file():
        # Fail closed: without a snapshot of the live database the update must
        # not proceed, and a missing file means the path is not the live one.
        raise UpdateError(
            f"no database at {db.resolve()}: point the update pipeline at the "
            "database the server uses (LOOM_DB_PATH); nothing was updated"
        )
    target = _backup_path(backups_dir)
    backups_dir.mkdir(parents=True, exist_ok=True)
    try:
        source = sqlite3.connect(db, timeout=30.0)
        try:
            destination = sqlite3.connect(target)
            try:
                source.backup(destination)
                destination.commit()
                try:
                    row = destination.execute(
                        "SELECT version FROM schema_version WHERE id = 1"
                    ).fetchone()
                except sqlite3.Error:
                    # A database without the version table is still worth
                    # copying: the snapshot is valid, only its version is unknown.
                    row = None
            finally:
                destination.close()
        finally:
            source.close()
    except sqlite3.Error as exc:
        raise UpdateError(f"cannot back up {db}: {exc}") from exc
    meta = {"schema_version": int(row[0]) if row is not None else None, "database": str(db)}
    target.with_suffix(".meta").write_text(json.dumps(meta, indent=2) + "\n")
    _rotate(backups_dir, keep, target)
    return target


def drain(service: Any, timeout_s: float, *, poll_s: float = 0.1) -> int:
    """Wait for active sessions, cancelling whatever runs at the deadline.

    Args:
        service: Session runner service (``active_session_ids`` and
            ``cancel_session`` — the normal cancel path, not a kill).
        timeout_s: How long to wait before cancelling; 0 cancels immediately.
        poll_s: Poll interval while waiting.

    Returns:
        How many sessions had to be cancelled at the deadline (0 = clean drain).

    """
    deadline = time.monotonic() + max(timeout_s, 0.0)
    while True:
        active = list(service.active_session_ids())
        if not active:
            return 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            for session_id in active:
                service.cancel_session(session_id)
            return len(active)
        time.sleep(min(poll_s, remaining))


def update_env(db_path: str, backups_dir: str) -> dict[str, str]:
    """Environment for ``scripts/update.sh``: the paths the caller really uses.

    The script changes into the checkout before it touches anything, so a
    relative database path would resolve against the wrong directory, and a
    caller that lets the child fall back to its own defaults may snapshot a
    different database than the one it serves. Both callers (``POST
    /system/update`` and ``loom update``) therefore hand the child their own
    absolute paths; the script refuses to guess when they are missing.

    Args:
        db_path: The live database (``LoomConfig.db_path``).
        backups_dir: Where the snapshots go (``LoomConfig.backups_dir``).

    Returns:
        The inherited environment with both paths pinned absolute.

    """
    return {
        **os.environ,
        "LOOM_DB_PATH": os.path.abspath(db_path),
        "LOOM_BACKUPS_DIR": os.path.abspath(backups_dir),
    }
