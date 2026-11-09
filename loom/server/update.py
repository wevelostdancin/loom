"""Git probes behind the update check (spec §2.1).

The check never touches the working tree: ``git ls-remote`` asks the remote
for ``origin/main`` and, when that commit is not in the local object database
yet, ``git fetch origin main`` downloads it (``.git`` metadata only — no
merge, no checkout). The fetch is lazy, i.e. only on a hash mismatch, because
counting "N commits from <date>" needs the remote commit object (spec §2.1).
:class:`UpdateOps` is the seam tests replace on ``app.state.update_ops``;
:func:`check_for_update` adds the in-memory cache so the UI can poll without
hitting the network every time.

No secrets are read or returned here: the payload is commit hashes and dates.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

__all__ = ["UpdateCheck", "UpdateOps", "check_for_update"]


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
