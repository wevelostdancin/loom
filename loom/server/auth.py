"""Single-user password auth: scrypt hash file, signed login cookie, throttle.

The pilot deployment is one trusted person (docs/pilot.md), so there is no
user table: ``~/.loom/auth.json`` holds ``{"username", "salt", "hash"}`` with
the password only as a per-user salted ``hashlib.scrypt`` digest (stdlib, no
new dependency). The file is written 0600 and never echoed by the API.

A successful ``POST /auth/login`` sets an HttpOnly cookie of the form
``<expires_at>.<hex hmac>``; the HMAC key is the hex password hash, so
changing the password invalidates every outstanding cookie for free. Loopback
callers need no session at all (spec §3.2); the cookie only gates network
access, while ``LOOM_API_TOKEN`` stays the machine/bearer path.

Failed logins are throttled per source address with a sliding one-minute
window and an exponentially growing ``Retry-After``.

:class:`AuthState` is the live holder of the record: the app factory used to
capture ``load_auth(...)`` by value, so a password created or changed at runtime
(the first-run ``POST /auth/setup`` screen, ``POST /auth/password``) would not have
reached the auth dependency until a restart. Setup is reachable without a
credential by design, so it must be impossible once configured (exclusive file
creation plus an in-memory guard) and the setup window stays the operator's
responsibility: a port published before the first account exists is
unauthenticated.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from fastapi import Request

__all__ = [
    "MIN_PASSWORD_LENGTH",
    "AuthAlreadyConfigured",
    "AuthPasswordRejected",
    "AuthRecord",
    "AuthState",
    "AuthValidationError",
    "RateLimiter",
    "auth_configured",
    "is_loopback_address",
    "load_auth",
    "login_cookie_value",
    "make_record",
    "request_is_loopback",
    "save_auth",
    "verify_login_cookie",
    "verify_password",
]

#: scrypt work factors (RFC 7914 interactive-login profile, ~30 ms/attempt).
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32

#: Per-record salt length in bytes.
_SALT_BYTES = 16

#: Fixed salt of the dummy verification run for an unknown user: the login
#: handler must spend the same scrypt time whether the user exists or not.
_DUMMY_SALT = b"loom-auth-timing"

#: Login-cookie lifetime with "remember me" (30 days, spec §3.1).
REMEMBER_COOKIE_MAX_AGE_S = 30 * 24 * 3600

#: Signed lifetime of a session cookie (the browser drops it earlier on exit).
SESSION_LOGIN_MAX_AGE_S = 7 * 24 * 3600

#: Domain separator of the login-cookie HMAC.
_COOKIE_DOMAIN = "loom-login"

#: Rate-limit window and the cap of the exponential backoff (seconds).
_RATE_WINDOW_S = 60.0
_RATE_MAX_DELAY_S = 300

#: Hostnames that always resolve to the local machine.
_LOOPBACK_NAMES = frozenset({"localhost", "::1", "[::1]"})

#: Shortest password the setup and change-password endpoints accept. A typo in
#: a generated secret is worse than a short passphrase, so the floor is low but
#: not absent (an empty password would make the network login pointless).
MIN_PASSWORD_LENGTH = 8


@dataclass(frozen=True)
class AuthRecord:
    """The stored password record (no plaintext, ever)."""

    username: str
    salt: bytes
    hash: bytes


class AuthValidationError(Exception):
    """The request cannot produce a record (empty name, short password) -> 400."""


class AuthAlreadyConfigured(Exception):
    """A record exists, or the operation needs one that does not -> 409.

    Setup must never overwrite an account (it is reachable without a
    credential), and a password change needs an account to change.
    """


class AuthPasswordRejected(Exception):
    """The current password does not match the stored one -> 401."""


def _scrypt(password: str, salt: bytes) -> bytes:
    """Key derivation of one password/salt pair."""
    return hashlib.scrypt(
        password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_SCRYPT_DKLEN
    )


def make_record(username: str, password: str) -> AuthRecord:
    """Hash ``password`` with a fresh salt for ``username``."""
    salt = secrets.token_bytes(_SALT_BYTES)
    return AuthRecord(username=username, salt=salt, hash=_scrypt(password, salt))


def verify_password(record: AuthRecord | None, password: str) -> bool:
    """Constant-time password check.

    ``record is None`` (no user configured, or an unknown name) still runs one
    scrypt derivation over a fixed salt so the response time does not tell an
    attacker whether the account exists.
    """
    if record is None:
        _scrypt(password, _DUMMY_SALT)
        return False
    return hmac.compare_digest(_scrypt(password, record.salt), record.hash)


def load_auth(path: str | Path) -> AuthRecord | None:
    """Read the password file; ``None`` when absent.

    Raises:
        ValueError: The file exists but is not a usable record (fail closed:
            a broken auth file must never silently mean "open mode").

    """
    target = Path(path).expanduser()
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        payload = json.loads(raw)
        username = str(payload["username"])
        salt = bytes.fromhex(payload["salt"])
        digest = bytes.fromhex(payload["hash"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            f"{target} is not a valid loom password file ({exc}); "
            "rewrite it with `loom set-password`"
        ) from exc
    if not username or not salt or not digest:
        raise ValueError(
            f"{target} is not a valid loom password file; rewrite it with `loom set-password`"
        )
    return AuthRecord(username=username, salt=salt, hash=digest)


def _write_temp_record(target: Path, record: AuthRecord) -> str:
    """Write ``record`` to a fresh 0600 temp file next to ``target``.

    The caller decides how the temp file becomes the target: ``os.replace``
    overwrites (a password change), ``os.link`` refuses to (the first account).
    """
    payload = {
        "username": record.username,
        "salt": record.salt.hex(),
        "hash": record.hash.hex(),
        "updated_at": datetime.now(UTC).isoformat(),
    }
    handle_fd, temp_name = tempfile.mkstemp(prefix=".auth-", dir=str(target.parent))
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
            handle.write("\n")
        os.chmod(temp_name, 0o600)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise
    return temp_name


def save_auth(path: str | Path, record: AuthRecord) -> None:
    """Write the record atomically as a 0600 file (parent dir 0700)."""
    target = Path(path).expanduser()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp_name = _write_temp_record(target, record)
    try:
        os.replace(temp_name, target)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def _save_auth_exclusive(path: Path, record: AuthRecord) -> None:
    """Create the record file, refusing to replace one that appeared meanwhile.

    A temp file plus ``os.link`` is atomic (a reader sees the whole record or
    no file) and exclusive (the link fails when the target exists). That is
    what makes the unauthenticated setup endpoint unable to take over an
    account a concurrent process created between its check and its write.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp_name = _write_temp_record(path, record)
    try:
        os.link(temp_name, path)
    except FileExistsError as exc:
        raise AuthAlreadyConfigured(f"{path} already exists") from exc
    finally:
        Path(temp_name).unlink(missing_ok=True)


def auth_configured(path: str | Path) -> bool:
    """Whether a usable password file exists; absence is the only "no".

    Raises:
        ValueError: The file exists but is corrupt. Swallowing it would let a
            caller treat a broken auth file as "no password" and overwrite it
            with generated credentials, so doubt must stay an error.

    """
    return load_auth(path) is not None


class AuthState:
    """Live holder of the password record behind ``config.auth_file``.

    The app factory used to capture ``load_auth(...)`` by value, so a first-run
    setup or a later password change would only take effect after a restart.
    The routers, the auth dependency and the CLI read this object instead. A
    mutation writes the file first and publishes the new record only after the
    write succeeded, so the process never authenticates against a record that
    is not on disk. Access is serialised with a lock because uvicorn runs sync
    request handlers in a thread pool.

    The file wins over the cached copy. A forgotten password is reset with
    ``docker compose exec api loom set-password`` (or ``loom set-password`` on a
    native install) — a separate process writing the file — and the running API
    must honour it immediately, or the old password would keep working until a
    restart. Every read therefore compares the file's ``st_mtime_ns``/``st_size``
    with the stamp of the copy it holds and reloads when they differ; a missing
    file is a legitimate "no account" state (setup is offered again), and a
    corrupt one raises (fail closed) exactly as at startup. One ``stat`` per
    request is negligible next to the scrypt runs on the same paths.
    """

    def __init__(self, path: str | Path, record: AuthRecord | None = None) -> None:
        self._path = Path(path).expanduser()
        self._record = record
        self._stamp: tuple[int, int] | None = self._file_stamp()
        self._lock = threading.Lock()

    def _file_stamp(self) -> tuple[int, int] | None:
        """Modification identity of the file; ``None`` when it is absent."""
        try:
            info = self._path.stat()
        except OSError:
            # A missing (or unreadable) file is a legitimate state, not an
            # error: the account was deleted or was never created.
            return None
        return (info.st_mtime_ns, info.st_size)

    def _refresh_locked(self) -> AuthRecord | None:
        """Reload when the file changed since the last read; caller holds the lock.

        Raises:
            ValueError: The file changed into something unusable; the cached
                record and stamp are kept, so the failure repeats instead of
                silently authenticating against a half-written file.

        """
        stamp = self._file_stamp()
        if stamp != self._stamp:
            self._record = load_auth(self._path)
            self._stamp = stamp
        return self._record

    @classmethod
    def load(cls, path: str | Path) -> AuthState:
        """Read the record once; a corrupt file raises here (fail closed)."""
        return cls(path, load_auth(path))

    @property
    def path(self) -> Path:
        """The password file this holder owns."""
        return self._path

    @property
    def record(self) -> AuthRecord | None:
        """The current record; ``None`` while no account is configured.

        Re-reads the file when another process changed it (see the class
        docstring): the file is the source of truth, not this cache.
        """
        with self._lock:
            return self._refresh_locked()

    def reload(self) -> AuthRecord | None:
        """Re-read the file, e.g. after an external ``loom set-password``.

        Raises:
            ValueError: The file exists but is corrupt (same contract as
                :func:`load_auth`); the in-memory record then stays unchanged.

        """
        with self._lock:
            self._record = load_auth(self._path)
            self._stamp = self._file_stamp()
            return self._record

    def configure(self, username: str, password: str) -> AuthRecord:
        """Create the one account; never overwrites an existing record.

        Raises:
            AuthValidationError: Empty username or a password shorter than
                :data:`MIN_PASSWORD_LENGTH`.
            AuthAlreadyConfigured: A record exists in memory or on disk.

        """
        account = username.strip()
        if not account:
            raise AuthValidationError("username must not be empty")
        if len(password) < MIN_PASSWORD_LENGTH:
            raise AuthValidationError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
        with self._lock:
            # Check the file, not only the cache: another process may have
            # created the account since this holder last looked.
            if self._refresh_locked() is not None:
                raise AuthAlreadyConfigured("a password account is already configured")
            record = make_record(account, password)
            _save_auth_exclusive(self._path, record)
            self._record = record
            self._stamp = self._file_stamp()
            return record

    def change_password(self, current_password: str, new_password: str) -> AuthRecord:
        """Verify the current password, then store a freshly salted new one.

        Raises:
            AuthAlreadyConfigured: No account is configured (nothing to change).
            AuthValidationError: The new password is too short.
            AuthPasswordRejected: The current password does not match.

        """
        with self._lock:
            record = self._refresh_locked()
            if record is None:
                raise AuthAlreadyConfigured("password login is not configured")
            if len(new_password) < MIN_PASSWORD_LENGTH:
                raise AuthValidationError(
                    f"password must be at least {MIN_PASSWORD_LENGTH} characters"
                )
            if not verify_password(record, current_password):
                raise AuthPasswordRejected("invalid current password")
            updated = make_record(record.username, new_password)
            save_auth(self._path, updated)
            self._record = updated
            self._stamp = self._file_stamp()
            return updated


def _cookie_signature(record: AuthRecord, expires_at: int) -> str:
    """HMAC over the expiry, keyed by the stored password hash."""
    message = f"{_COOKIE_DOMAIN}:{expires_at}".encode()
    return hmac.new(record.hash.hex().encode(), message, hashlib.sha256).hexdigest()


def login_cookie_value(record: AuthRecord, expires_at: int) -> str:
    """Signed cookie value ``"<expires_at>.<signature>"``."""
    return f"{int(expires_at)}.{_cookie_signature(record, int(expires_at))}"


def verify_login_cookie(
    record: AuthRecord | None, value: str | None, *, now: float | None = None
) -> bool:
    """Whether ``value`` is a well-formed, unexpired cookie of ``record``."""
    if record is None or not value or "." not in value:
        return False
    expires_raw, signature = value.split(".", 1)
    try:
        expires_at = int(expires_raw)
    except ValueError:
        return False
    if expires_at < (now if now is not None else time.time()):
        return False
    try:
        # Compare bytes: ``hmac.compare_digest`` raises TypeError on non-ASCII
        # str, and a cookie is untrusted input (a malformed value must be a
        # plain "no", never a 500 — same contract as ``tokens_equal``).
        return hmac.compare_digest(
            signature.encode(), _cookie_signature(record, expires_at).encode()
        )
    except (AttributeError, UnicodeError):
        return False


def is_loopback_address(host: str | None) -> bool:
    """Whether a peer address is loopback; unknown values fail closed."""
    normalized = (host or "").strip().lower()
    if normalized in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(normalized.strip("[]")).is_loopback
    except ValueError:
        return False


def request_is_loopback(request: Request) -> bool:
    """Whether the request came from the local machine (no login needed)."""
    client = request.client
    return client is not None and is_loopback_address(client.host)


class RateLimiter:
    """Per-source login throttle: ``max_per_minute`` tries, then back off.

    ``now`` is injectable so tests drive the clock instead of sleeping.
    """

    def __init__(self, max_per_minute: int = 5, *, now: Callable[[], float] | None = None) -> None:
        self.max_per_minute = max_per_minute
        self._now = now or time.time
        self._attempts: dict[str, list[float]] = {}

    def retry_after(self, key: str) -> int | None:
        """Record one attempt; return seconds to wait when over the limit.

        ``None`` means the attempt is allowed. Once the one-minute window
        holds ``max_per_minute`` attempts the delay doubles per extra attempt
        (2 s, 4 s, …) up to five minutes, so guessing slows down quickly
        without locking the operator out for hours.
        """
        now = self._now()
        window = [stamp for stamp in self._attempts.get(key, []) if now - stamp < _RATE_WINDOW_S]
        self._attempts[key] = window
        window.append(now)
        if len(window) <= self.max_per_minute:
            return None
        return min(_RATE_MAX_DELAY_S, 2 ** (len(window) - self.max_per_minute))

    def reset(self, key: str) -> None:
        """Forget the history of ``key`` (a successful login)."""
        self._attempts.pop(key, None)
