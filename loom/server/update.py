"""Git probes behind the update check (spec §2.1).

The check is read-only: ``git ls-remote`` asks the remote for ``origin/main``
and the working tree is never touched. :class:`UpdateOps` is the seam tests
replace on ``app.state.update_ops``; :func:`check_for_update` adds the
in-memory cache so the UI can poll without hitting the network every time.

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
    behind_count: int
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

    def _git(self, *args: str) -> str | None:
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

    def behind_count(self, remote: str) -> tuple[int, str | None]:
        """Commits between the local HEAD and ``remote``, plus its commit date.

        Both values need the remote commit object locally, which a plain
        ``ls-remote`` does not fetch: without it the count stays 0 and the date
        None, while ``update_available`` is still driven by the hash mismatch.
        """
        raw = self._git("rev-list", "--count", f"HEAD..{remote}")
        if raw is None:
            return 0, None
        try:
            count = int(raw)
        except ValueError:
            return 0, None
        return count, self._git("show", "-s", "--format=%cs", remote)


def _now() -> float:
    """Wall clock; a seam so tests can exercise the cache without sleeping."""
    return time.time()


def check_for_update(ops: UpdateOps, interval_s: int, now: float | None = None) -> UpdateCheck:
    """Probe the remote unless a result younger than ``interval_s`` is cached.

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
    behind, remote_date = ops.behind_count(remote) if remote is not None else (0, None)
    result = UpdateCheck(
        update_available=bool(local is not None and remote is not None and local != remote),
        behind_count=behind,
        remote_commit=remote,
        local_commit=local,
        remote_date=remote_date,
        checked_at=datetime.fromtimestamp(moment, tz=UTC).isoformat(),
        ui_update_supported=ops.ui_update_supported,
    )
    ops._cached = (moment, result)
    return result
