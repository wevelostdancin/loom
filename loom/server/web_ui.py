# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""Browser-facing web UI: cookie auth, session browser API, SPA hosting (WP11).

The SPA in ``webapp/`` is a thin client over the same HTTP API the CLI uses:
it needs a handful of read endpoints the API did not have (session list,
session detail, bounded journal replay, artifacts, batches), a browser-friendly
auth path (``EventSource`` cannot send an ``Authorization`` header, so the
bearer token is exchanged for an HttpOnly cookie once), and static hosting.
Everything here is deliberately additive — the bearer-token API is unchanged.

Cookie format: ``<expires_at>.<hex hmac>``. The HMAC key is the configured
``LOOM_API_TOKEN``: revoking the token invalidates every outstanding cookie for
free, and no extra secret has to be stored. ``SameSite=Strict`` plus the
``Sec-Fetch-Site`` fence below keep the cookie out of cross-site requests.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import mimetypes
import os
import stat
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from loom.core.config import LoomConfig
from loom.core.hitl import interaction_type_of
from loom.provenance.artifacts import LocalStore
from loom.provenance.export import workspace_files
from loom.server.auth import (
    REMEMBER_COOKIE_MAX_AGE_S,
    SESSION_LOGIN_MAX_AGE_S,
    AuthAlreadyConfigured,
    AuthPasswordRejected,
    AuthRecord,
    AuthState,
    AuthValidationError,
    RateLimiter,
    login_cookie_value,
    request_is_loopback,
    verify_login_cookie,
    verify_password,
)
from loom.server.runner_service import SessionRunnerService, hitl_profile_name
from loom.store import AGENT_MODE_ALIASES, SESSION_STATUSES, SessionStore

__all__ = [
    "LOGIN_COOKIE",
    "SESSION_COOKIE",
    "build_private_router",
    "build_public_router",
    "install_spa",
    "make_cookie",
    "verify_cookie",
]

#: HttpOnly cookie carrying the browser session.
SESSION_COOKIE = "loom_session"

#: HttpOnly cookie carrying the password session (kept apart from the token
#: cookie so a deployment with both never has one overwrite the other).
LOGIN_COOKIE = "loom_login"

#: Largest integer SQLite can bind (``INTEGER`` is signed 64-bit).
MAX_SEQ = 9_223_372_036_854_775_807

#: Media types the workspace route serves inline: raster pictures a tool drew.
#: SVG is deliberately excluded: it can carry script, and an agent-authored
#: file must not execute on the app origin. Everything else is an attachment.
_WORKSPACE_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})

#: Cookie lifetime (7 days). The launch token itself never reaches the browser.
SESSION_COOKIE_MAX_AGE_S = 7 * 24 * 3600

#: Path prefixes owned by the JSON API; the SPA fallback must never shadow them
#: (an unknown ``/sessions/...`` must stay a JSON 404, not an HTML page).
_API_PREFIXES = (
    "api",
    "auth",
    "auth/",
    "sessions",
    "batch",
    "batches",
    "corpus",
    "pipelines",
    "health",
    "ready",
    "metrics",
    "docs",
    "redoc",
    "openapi.json",
    "inbox",
    "export",
    "data",
    "audit",
    "pilot",
    "share",
    "assistant",
    "system",
)


def _attachment_disposition(name: str) -> str:
    """A safe Content-Disposition for an agent-controlled filename.

    Starlette encodes headers as latin-1, so a Cyrillic name in the legacy
    quoted form raised UnicodeEncodeError (HTTP 500). The ASCII fallback keeps
    old clients working; RFC 5987 carries the real UTF-8 name.
    """
    ascii_name = name.encode("ascii", "ignore").decode("ascii") or "download"
    ascii_name = "".join(ch for ch in ascii_name if ch not in '"\\\r\n') or "download"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


def _open_workspace_file(root: Path, key: str) -> tuple[int, os.stat_result]:
    """Open one regular file below ``root`` without following a symlink.

    Checking a path and then opening it by name lets an agent swap the checked
    file for a symlink in between (TOCTOU). Walking the key one component at a
    time with ``O_NOFOLLOW`` and returning the descriptor makes the check and
    the read the same object: a symlink below the root is refused, and the
    route serves exactly the inode it validated.

    Raises:
        OSError: The key is missing, is a symlink, or is not a regular file.

    """
    parts = Path(key).parts
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"not a regular file: {key!r}")
    except BaseException:
        os.close(fd)
        raise
    return fd, info


def _close_fd(fd: int) -> None:
    """Close a descriptor once; a double close must not fail the response."""
    with contextlib.suppress(OSError):
        os.close(fd)


def _file_chunks(fd: int, size: int = 64 * 1024) -> Iterator[bytes]:
    """Stream an open descriptor in bounded chunks (closed when it ends)."""
    try:
        while chunk := os.read(fd, size):
            yield chunk
    finally:
        _close_fd(fd)


def _signature(secret: str, expires_at: int) -> str:
    """Stable HMAC over the expiry stamp (and a domain separator)."""
    message = f"loom-session:{expires_at}".encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def make_cookie(
    secret: str, *, now: float | None = None, max_age: int = SESSION_COOKIE_MAX_AGE_S
) -> str:
    """Build a signed cookie value valid for ``max_age`` seconds.

    Args:
        secret: Signing key (the configured API token).
        now: Optional clock override for tests.
        max_age: Cookie lifetime in seconds.

    Returns:
        ``"<expires_at>.<signature>"``.

    """
    expires_at = int((now if now is not None else time.time()) + max_age)
    return f"{expires_at}.{_signature(secret, expires_at)}"


def verify_cookie(secret: str, value: str | None, *, now: float | None = None) -> bool:
    """Constant-time check of a cookie value against ``secret`` and the clock.

    Args:
        secret: Signing key (the configured API token).
        value: Raw cookie value (``None`` when absent).
        now: Optional clock override for tests.

    Returns:
        ``True`` only for a well-formed, unexpired, correctly signed value.

    """
    if not value or "." not in value:
        return False
    expires_raw, signature = value.split(".", 1)
    try:
        expires_at = int(expires_raw)
    except ValueError:
        return False
    if expires_at < (now if now is not None else time.time()):
        return False
    return tokens_equal(signature, _signature(secret, expires_at))


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------


class LoginRequest(BaseModel):
    """Body of ``POST /auth/session`` (the token field may be omitted)."""

    token: str = ""


class PasswordLoginRequest(BaseModel):
    """Body of ``POST /auth/login`` (username/password, optional remember)."""

    username: str = ""
    password: str = ""
    remember: bool = False


class SetupRequest(BaseModel):
    """Body of ``POST /auth/setup`` (the first-run account)."""

    username: str = ""
    password: str = ""


class PasswordChangeRequest(BaseModel):
    """Body of ``POST /auth/password`` (the settings dialog)."""

    current_password: str = ""
    new_password: str = ""


class SessionSummary(BaseModel):
    """One row of the session browser (``GET /sessions``)."""

    session_id: str
    status: str
    source: str | None = None
    batch_id: str | None = None
    task_text: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    pending_type: str | None = None
    has_report: bool = False
    #: Pilot trust contract: reproduce (authoritative) or explore.
    mode: str | None = None
    #: Run mode of the agent: auto or explore. A legacy ``manual`` row reads as
    #: auto, with the manual preset carried by ``hitl_profile`` (spec §3.2).
    agent_mode: str | None = None
    #: HITL preset of the run: free (Explore), smart (Auto default) or manual.
    hitl_profile: str | None = None
    actor: str | None = None
    pipeline_name: str | None = None
    data_dir: str | None = None


class SessionListResponse(BaseModel):
    """Paginated sessions plus the pre-paging total."""

    items: list[SessionSummary]
    total: int
    limit: int
    offset: int


class SessionDetailResponse(BaseModel):
    """Everything the run header needs, in one round trip."""

    session: SessionSummary
    analysis_yaml: str | None = None
    pending: dict[str, Any] | None = None
    verdict: dict[str, Any] | None = None
    cost: dict[str, Any] | None = None
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    event_count: int = 0
    last_seq: int = 0


class SessionStateResponse(BaseModel):
    """Cheap status poll used to resync a stale SSE connection."""

    session_id: str
    status: str
    updated_at: str | None = None
    last_seq: int
    event_count: int
    pending: dict[str, Any] | None = None
    verdict: dict[str, Any] | None = None


class SessionCancelResponse(BaseModel):
    """Result of ``POST /sessions/{session_id}/cancel`` (idempotent)."""

    session_id: str
    status: str


class JournalEvent(BaseModel):
    """One persisted session event, decoded for the browser."""

    seq: int
    kind: str
    payload: dict[str, Any]
    created_at: str | None = None


class JournalPage(BaseModel):
    """A bounded replay page (oldest first, ``has_more`` points forward)."""

    events: list[JournalEvent]
    last_seq: int
    has_more: bool


class ArtifactItem(BaseModel):
    """One artifact reference plus its on-disk presence and size."""

    kind: str
    key: str
    exists: bool
    size: int | None = None


class ArtifactListResponse(BaseModel):
    """All artifacts of a session."""

    items: list[ArtifactItem]


class BatchSummaryResponse(BaseModel):
    """Batch header with per-status counts."""

    batch_id: str
    total: int
    created_at: str | None = None
    counts: dict[str, int] = Field(default_factory=dict)


class BatchListResponse(BaseModel):
    """Recent batches, newest first."""

    items: list[BatchSummaryResponse]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def tokens_equal(left: str, right: str) -> bool:
    """Constant-time comparison that tolerates non-ASCII input.

    ``hmac.compare_digest`` raises ``TypeError`` for non-ASCII ``str`` values;
    a request header or a JSON body is untrusted, so a malformed value must be
    a plain "no", never a 500.
    """
    try:
        return hmac.compare_digest(left.encode(), right.encode())
    except (AttributeError, UnicodeError):
        return False


def _is_api_path(path: str) -> bool:
    """Whether ``path`` belongs to the JSON API (and must not fall back to HTML).

    Matching is segment-aware: ``/sessions/x/unknown`` is API, while a client
    route such as ``/sessions-overview`` is not. Without this, a typo in an API
    path would answer 200 with the SPA shell and hide the 404.
    """
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in _API_PREFIXES)


def _get_session(store: SessionStore, session_id: str) -> dict[str, Any]:
    """Return the session row or raise a JSON 404."""
    session = store.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"unknown session: {session_id}")
    return session


def _pending(store: SessionStore, session_id: str) -> dict[str, Any] | None:
    """Current HITL point with its JSON ``content`` decoded."""
    pending = store.get_pending(session_id)
    if pending is None:
        return None
    with_decoded = dict(pending)
    content = _decode_json(pending.get("content"))
    with_decoded["content"] = content
    with_decoded["interaction_type"] = interaction_type_of(str(pending["type"]), content).value
    return with_decoded


def _decode_json(raw: Any) -> Any:
    """Decode a JSON string, returning the raw value when it is not JSON."""
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _session_row(store: SessionStore, row: dict[str, Any]) -> dict[str, Any]:
    """A row with the legacy mode alias and the HITL preset resolved.

    ``manual`` is no longer a run mode: a stored legacy row reports auto plus
    the manual preset (spec §3.2), so a client never has to know the alias.
    """
    enriched = dict(row)
    enriched["agent_mode"] = AGENT_MODE_ALIASES.get(
        str(row.get("agent_mode") or "").strip().lower(), row.get("agent_mode")
    )
    enriched["hitl_profile"] = hitl_profile_name(store, row["session_id"], row)
    return enriched


def _summary(row: dict[str, Any]) -> SessionSummary:
    """Project a store row onto the browser-facing summary."""
    return SessionSummary(
        session_id=row["session_id"],
        status=row["status"],
        source=row.get("source"),
        batch_id=row.get("batch_id"),
        task_text=row.get("task_text"),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
        pending_type=row.get("pending_type"),
        has_report=bool(row.get("has_report")),
        mode=row.get("mode"),
        agent_mode=row.get("agent_mode"),
        hitl_profile=row.get("hitl_profile"),
        actor=row.get("actor"),
        pipeline_name=row.get("pipeline_name"),
        data_dir=row.get("data_dir"),
    )


def _verdict(store: SessionStore, session_id: str) -> dict[str, Any] | None:
    """Latest verdict row with decoded thresholds and metrics, or ``None``."""
    verdict = store.get_latest_verdict(session_id)
    if verdict is None:
        return None
    decoded = dict(verdict)
    decoded["thresholds"] = _decode_json(verdict.get("thresholds"))
    # Per-metric evidence for the inspector bullet charts; NULL when the run
    # computed no calibration metric, so the UI draws no fake evidence.
    decoded["metrics"] = _decode_json(verdict.get("metrics"))
    return decoded


def _cost_summary(store: SessionStore, session_id: str) -> dict[str, Any]:
    """Cost aggregate in the same shape as ``GET /sessions/{id}/cost``.

    The store returns ``by_provider`` as a dict; the API (and therefore the
    SPA) expects a sorted list of provider rows. Keeping one normaliser here
    means the detail payload can never disagree with the dedicated endpoint.
    """
    summary = store.get_cost_summary(session_id)
    providers = summary.get("by_provider") or {}
    return {
        "session_id": session_id,
        "by_provider": [
            {"llm_provider": provider, **aggregate}
            for provider, aggregate in sorted(providers.items())
        ],
        "total_compute_seconds": summary.get("total_compute_seconds", 0.0),
    }


def _artifact_rows(
    store: SessionStore, artifacts: LocalStore, session_id: str
) -> list[ArtifactItem]:
    """Artifact references decorated with existence and size.

    The table only holds the files the platform registered (report, trace,
    crate). The run's plots, notebooks and logs live in its workspace and are
    listed too: "Артефакты" used to show a report while every figure the agent
    drew was invisible without a terminal.
    """
    items: list[ArtifactItem] = []
    for row in store.get_artifacts(session_id):
        key = str(row["minio_key"])
        exists = artifacts.exists(key)
        size: int | None = None
        if exists:
            path = artifacts.local_path(key)
            if path is not None:
                try:
                    size = path.stat().st_size
                except OSError:
                    size = None
        items.append(ArtifactItem(kind=str(row["kind"]), key=key, exists=exists, size=size))
    session_root = artifacts.local_path(session_id)
    workspace = artifacts.local_path(f"{session_id}/workspace")
    if workspace is not None and not workspace.is_symlink():
        # The walk is a generator sorted per directory: a session that wrote
        # thousands of files does not materialise the whole tree first.
        seen = {item.key for item in items}
        for relative, resolved in workspace_files(workspace, session_root=session_root):
            if len(items) >= 500:
                break
            if relative in seen:
                continue
            seen.add(relative)
            try:
                size = resolved.stat().st_size
            except OSError:
                continue
            items.append(ArtifactItem(kind="workspace", key=relative, exists=True, size=size))
    return items


# ---------------------------------------------------------------------------
# Routers
# ---------------------------------------------------------------------------


def build_public_router(config: LoomConfig, auth: AuthState) -> APIRouter:
    """Routes reachable without an established session (login, setup, state probe).

    Args:
        config: Application config; ``api_token`` decides open vs token mode and
            ``setup_allowed`` scopes the first-run setup mode.
        auth: Live holder of the password record. Reading it per request is what
            makes a runtime setup or password change take effect without a
            restart (the factory used to freeze the record at create_app time).

    Returns:
        Router with ``GET /auth/me``, ``POST /auth/login``, ``POST /auth/setup``,
        ``POST /auth/password``, ``POST /auth/session`` and ``POST /auth/logout``.

    """
    router = APIRouter(tags=["web"])

    def _throttle(request: Request) -> tuple[RateLimiter, str]:
        """Count one credential attempt for its source address.

        Returns the limiter and the key so a success can reset the window; an
        over-limit attempt is a 429 with the growing ``Retry-After``.
        """
        limiter: RateLimiter = request.app.state.login_limiter
        source = request.client.host if request.client is not None else "unknown"
        retry_after = limiter.retry_after(source)
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail="too many attempts",
                headers={"Retry-After": str(retry_after)},
            )
        return limiter, source

    def _issue_login_cookie(
        request: Request, response: Response, record: AuthRecord, *, remember: bool
    ) -> None:
        """Set the signed HttpOnly login cookie for ``record``.

        A session cookie (no Max-Age) dies with the browser; "remember me" keeps
        it for 30 days (spec §3.1). Setup and a password change always use the
        session form: the caller is at the keyboard right now.
        """
        max_age = REMEMBER_COOKIE_MAX_AGE_S if remember else SESSION_LOGIN_MAX_AGE_S
        response.set_cookie(
            LOGIN_COOKIE,
            login_cookie_value(record, int(time.time()) + max_age),
            max_age=max_age if remember else None,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
            path="/",
        )

    @router.get("/auth/me")
    def auth_me(request: Request) -> dict[str, Any]:
        """Report whether the caller is authenticated and whether a login is needed."""
        record = auth.record
        # Spec §3.2: the laptop itself (loopback) never needs a password. A
        # deployment with no credential at all used to be open to every caller,
        # which only the bind gate made safe. Setup mode is the one state where
        # a credential-less non-loopback caller is reachable by design, so only
        # there does it read as "not set up yet" instead of open; the
        # LOOM_ALLOW_INSECURE_BIND opt-out keeps its documented open contract.
        loopback = request_is_loopback(request)
        no_credential = config.api_token is None and record is None
        open_mode = loopback or (no_credential and not config.setup_allowed)
        login_ok = verify_login_cookie(record, request.cookies.get(LOGIN_COOKIE))
        token_ok = config.api_token is not None and verify_cookie(
            config.api_token, request.cookies.get(SESSION_COOKIE)
        )
        authenticated = open_mode or login_ok or token_ok
        return {
            "ok": True,
            "authenticated": authenticated,
            "open_mode": open_mode,
            "auth_required": not open_mode and not authenticated,
            # The SPA offers the first-run screen while this is true and the
            # "change password" dialog while ``password_login`` is true.
            "setup_required": no_credential and not open_mode,
            "password_login": record is not None,
            "username": record.username if login_ok and record is not None else None,
            "cookie": SESSION_COOKIE,
            # Explicit pilot contract: one trusted user, not an admin role.
            "mode": "pilot_single_user",
            "actor": config.actor,
        }

    @router.post("/auth/login")
    def auth_password_login(
        request: Request, response: Response, payload: PasswordLoginRequest | None = None
    ) -> dict[str, Any]:
        """Password login: signed HttpOnly cookie, throttled per source address.

        The answer for an unknown user and for a wrong password is identical
        (status, body and headers), and an unknown user still pays for one
        scrypt run, so the response does not reveal whether the account exists.
        """
        limiter, source = _throttle(request)
        username = payload.username if payload is not None else ""
        password = payload.password if payload is not None else ""
        record = auth.record
        known = record is not None and tokens_equal(record.username, username)
        if not verify_password(record if known else None, password) or record is None:
            raise HTTPException(status_code=401, detail="invalid credentials")
        limiter.reset(source)
        remember = payload is not None and payload.remember
        _issue_login_cookie(request, response, record, remember=remember)
        return {"ok": True, "open_mode": False}

    @router.post("/auth/setup", status_code=201)
    def auth_setup(
        request: Request, response: Response, payload: SetupRequest | None = None
    ) -> dict[str, Any]:
        """Create the one password account from the first-run screen.

        This route is reachable without a credential by design — the very first
        visit has none — so it must be impossible once configured: a password
        account or an API token answers 409, and the file itself is created
        exclusively, so a race between two callers cannot overwrite an account
        either. The setup window is the operator's responsibility: a port
        published before the first account exists is unauthenticated, which is
        why compose publishes it on host loopback only.
        """
        limiter, source = _throttle(request)
        if config.api_token is not None or auth.record is not None:
            raise HTTPException(status_code=409, detail="authentication is already configured")
        username = payload.username if payload is not None else ""
        password = payload.password if payload is not None else ""
        try:
            record = auth.configure(username, password)
        except AuthValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except AuthAlreadyConfigured as exc:
            raise HTTPException(
                status_code=409, detail="authentication is already configured"
            ) from exc
        limiter.reset(source)
        _issue_login_cookie(request, response, record, remember=False)
        return {"ok": True, "username": record.username}

    @router.post("/auth/password")
    def auth_change_password(
        request: Request,
        response: Response,
        payload: PasswordChangeRequest | None = None,
    ) -> dict[str, Any]:
        """Change the password; a fresh cookie replaces the now-dead session.

        The login cookie is signed with the stored hash, so every cookie issued
        before the change stops verifying for free; the caller gets a new one so
        the browser that made the change stays signed in.
        """
        limiter, source = _throttle(request)
        if auth.record is None:
            raise HTTPException(status_code=409, detail="password login is not configured")
        current = payload.current_password if payload is not None else ""
        new = payload.new_password if payload is not None else ""
        try:
            record = auth.change_password(current, new)
        except AuthValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except AuthAlreadyConfigured as exc:
            raise HTTPException(status_code=409, detail="password login is not configured") from exc
        except AuthPasswordRejected as exc:
            raise HTTPException(status_code=401, detail="invalid current password") from exc
        limiter.reset(source)
        _issue_login_cookie(request, response, record, remember=False)
        return {"ok": True}

    @router.post("/auth/session")
    def auth_login(
        request: Request, response: Response, payload: LoginRequest | None = None
    ) -> dict[str, Any]:
        """Exchange the launch token for an HttpOnly cookie.

        In open mode (no ``LOOM_API_TOKEN`` configured) the call succeeds even
        with no body — the server is already unauthenticated by design.
        """
        if config.api_token is None:
            return {"ok": True, "open_mode": True}
        token = payload.token if payload is not None else ""
        if not tokens_equal(token, config.api_token):
            raise HTTPException(status_code=401, detail="invalid token")
        response.set_cookie(
            SESSION_COOKIE,
            make_cookie(config.api_token),
            max_age=SESSION_COOKIE_MAX_AGE_S,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
        return {"ok": True, "open_mode": False}

    @router.post("/auth/logout")
    def auth_logout(response: Response) -> dict[str, Any]:
        """Drop the session cookie (idempotent); both auth cookies are cleared."""
        response.delete_cookie(SESSION_COOKIE, path="/")
        response.delete_cookie(LOGIN_COOKIE, path="/")
        return {"ok": True}

    return router


def build_private_router(
    config: LoomConfig,
    store: SessionStore,
    artifacts: LocalStore,
    verify: Callable[..., Any],
    service: SessionRunnerService | None = None,
) -> APIRouter:
    """Read endpoints the SPA needs, guarded by the shared auth dependency.

    Args:
        config: Application config (unused today, kept for future flags).
        store: Durable session store.
        artifacts: Artifact store backing ``/artifacts``.
        verify: Auth dependency from the app factory — bearer **or** cookie.
        service: Session runner service used by the cancel action; None →
            resolved from ``request.app.state.service`` at call time (keeps
            routers built by older call sites working).

    Returns:
        Router with the session browser, journal, artifacts, batches and
        ``POST /sessions/{session_id}/cancel``.

    """
    router = APIRouter(tags=["web"], dependencies=[Depends(verify)])

    @router.get("/sessions", response_model=SessionListResponse)
    def list_sessions(
        status: str | None = Query(default=None),
        q: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=30, ge=1, le=100),
        offset: int = Query(default=0, ge=0, le=MAX_SEQ),
    ) -> SessionListResponse:
        """Session browser page with optional status and substring filters."""
        if status is not None and status not in SESSION_STATUSES:
            raise HTTPException(status_code=422, detail=f"unknown status: {status}")
        rows, total = store.list_sessions_page(status=status, query=q, limit=limit, offset=offset)
        return SessionListResponse(
            items=[_summary(_session_row(store, row)) for row in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    @router.get("/sessions/{session_id}", response_model=SessionDetailResponse)
    def session_detail(session_id: str) -> SessionDetailResponse:
        """Session header, pending gate, verdict, cost and artifacts in one call."""
        row = _get_session(store, session_id)
        stats = store.get_event_stats(session_id)
        pending = _pending(store, session_id)
        items = _artifact_rows(store, artifacts, session_id)
        return SessionDetailResponse(
            session=_summary(
                _session_row(
                    store,
                    {
                        **row,
                        "pending_type": pending["type"] if pending else None,
                        "has_report": any(item.kind == "report" for item in items),
                    },
                )
            ),
            analysis_yaml=row.get("analysis_yaml"),
            pending=pending,
            verdict=_verdict(store, session_id),
            cost=_cost_summary(store, session_id),
            artifacts=[item.model_dump() for item in items],
            event_count=stats["event_count"],
            last_seq=stats["last_seq"],
        )

    @router.get("/sessions/{session_id}/state", response_model=SessionStateResponse)
    def session_state(session_id: str) -> SessionStateResponse:
        """Cheap status/last-seq poll for reconnecting clients."""
        row = _get_session(store, session_id)
        stats = store.get_event_stats(session_id)
        return SessionStateResponse(
            session_id=session_id,
            status=row["status"],
            updated_at=row.get("updated_at"),
            last_seq=stats["last_seq"],
            event_count=stats["event_count"],
            pending=_pending(store, session_id),
            verdict=_verdict(store, session_id),
        )

    @router.post("/sessions/{session_id}/cancel", response_model=SessionCancelResponse)
    def cancel_session(session_id: str, request: Request) -> SessionCancelResponse:
        """Cancel a session; terminal sessions are returned unchanged (idempotent).

        Delegates to :meth:`SessionRunnerService.cancel_session`, which moves
        pending/waiting/running sessions to ``cancelled`` (SIGTERM for a live
        Nextflow run) and returns ``done``/``failed``/``cancelled`` untouched.
        The service publishes the terminal SSE event itself; nothing is
        duplicated here.
        """
        _get_session(store, session_id)
        runner = service if service is not None else request.app.state.service
        try:
            status = runner.cancel_session(session_id)
        except ValueError:  # deleted between the 404 check and the service call
            raise HTTPException(status_code=404, detail=f"unknown session: {session_id}") from None
        store.add_audit(config.actor, "session.cancel", session_id, f"status={status}")
        return SessionCancelResponse(session_id=session_id, status=status)

    @router.get("/sessions/{session_id}/journal", response_model=JournalPage)
    def session_journal(
        session_id: str,
        after: int = Query(default=0, ge=0, le=MAX_SEQ),
        limit: int = Query(default=500, ge=1, le=2000),
    ) -> JournalPage:
        """Bounded event replay, oldest first (the SPA folds it into UI state)."""
        _get_session(store, session_id)
        rows, has_more = store.get_events_page(session_id, after_seq=after, limit=limit)
        stats = store.get_event_stats(session_id)
        return JournalPage(
            events=[
                JournalEvent(
                    seq=row["seq"],
                    kind=row["kind"],
                    payload=_decode_json(row["payload"]),
                    created_at=row.get("created_at"),
                )
                for row in rows
            ],
            last_seq=stats["last_seq"],
            has_more=has_more,
        )

    @router.get("/sessions/{session_id}/verdict")
    def session_verdict(session_id: str) -> dict[str, Any]:
        """Structured verdict or a 404 while the run has not produced one."""
        _get_session(store, session_id)
        verdict = _verdict(store, session_id)
        if verdict is None:
            raise HTTPException(status_code=404, detail="verdict is not computed yet")
        return verdict

    @router.get("/sessions/{session_id}/artifacts", response_model=ArtifactListResponse)
    def session_artifacts(session_id: str) -> ArtifactListResponse:
        """Artifact references with size and on-disk presence."""
        _get_session(store, session_id)
        return ArtifactListResponse(items=_artifact_rows(store, artifacts, session_id))

    @router.get("/sessions/{session_id}/artifacts/{key:path}")
    def artifact_download(session_id: str, key: str) -> Response:
        """Stream one artifact, restricted to keys under ``runs/{session_id}/``.

        The key is matched against the artifact table as well as the path
        prefix, so a crafted ``..`` cannot escape either the store root (the
        LocalStore rejects it) or the session boundary (the table does).
        """
        _get_session(store, session_id)
        expected_prefix = f"runs/{session_id}/"
        known = {str(row["minio_key"]) for row in store.get_artifacts(session_id)}
        if not key.startswith(expected_prefix) or key not in known:
            raise HTTPException(status_code=404, detail="unknown artifact")
        path = artifacts.local_path(key)
        if path is None or not path.is_file():
            raise HTTPException(status_code=404, detail="artifact is not available")
        # A symlink planted next to real artifacts must not turn a download
        # into an arbitrary file read; serving the resolved path is only safe
        # while it stays inside the session directory.
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(path.parent.resolve(strict=True))
        except (OSError, ValueError):
            raise HTTPException(status_code=404, detail="artifact is not available") from None
        media_type = mimetypes.guess_type(key)[0] or "application/octet-stream"
        return FileResponse(
            resolved,
            media_type=media_type,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.get("/sessions/{session_id}/workspace/{key:path}")
    def workspace_image(session_id: str, key: str) -> Response:
        """Serve one file from the session workspace (a plot, log or output).

        Plots land in <artifact_root>/<session_id>/workspace/plots/plot-N.png and
        the journal names them workspace-relative (plots/plot-1.png), so the
        transcript asks for exactly that key. Images render inline; every other
        type is an attachment. An absolute key, a ".." segment or a symlink below
        the workspace root is a 404: the file is opened once with O_NOFOLLOW and
        served from that descriptor, never read by name after the checks.
        """
        _get_session(store, session_id)
        if not key or Path(key).is_absolute() or ".." in Path(key).parts:
            raise HTTPException(status_code=404, detail="unknown workspace file")
        session_root = (Path(config.artifact_root) / session_id).resolve()
        workspace = session_root / "workspace"
        # A symlinked workspace root would make every file look "inside" it;
        # reject the root itself before resolving anything under it.
        if workspace.is_symlink():
            raise HTTPException(status_code=404, detail="workspace file is not available")
        try:
            workspace_root = workspace.resolve(strict=True)
            workspace_root.relative_to(session_root)
            fd, info = _open_workspace_file(workspace_root, key)
        except (OSError, ValueError):
            raise HTTPException(status_code=404, detail="workspace file is not available") from None
        name = Path(key).name
        media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            # Even a direct navigation to an agent-written document is sandboxed.
            "Content-Security-Policy": "sandbox",
            "Content-Length": str(info.st_size),
        }
        if media_type not in _WORKSPACE_IMAGE_TYPES:
            # A log, notebook, SVG or table is a download, not an inline
            # document: never let agent-authored markup run on the app origin.
            headers["Content-Disposition"] = _attachment_disposition(name)
        return StreamingResponse(
            _file_chunks(fd),
            media_type=media_type,
            headers=headers,
            background=BackgroundTask(_close_fd, fd),
        )

    @router.get("/batches", response_model=BatchListResponse)
    def list_batches(limit: int = Query(default=20, ge=1, le=100)) -> BatchListResponse:
        """Recent batches with per-status counts."""
        return BatchListResponse(
            items=[BatchSummaryResponse(**row) for row in store.list_batches(limit=limit)]
        )

    return router


# ---------------------------------------------------------------------------
# SPA hosting
# ---------------------------------------------------------------------------


class _ImmutableStaticFiles(StaticFiles):
    """Static files under Vite's content-hashed names, cached for a year."""

    async def get_response(self, path: str, scope: Any) -> Any:
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def install_spa(app: Any, dist: Path) -> None:
    """Serve the built SPA and its fallback routes from ``dist``.

    Registered after every API route, so the catch-all only sees paths the API
    did not claim. The index is never cached (it names hashed assets); assets
    are immutable by Vite's content hash.

    Args:
        app: FastAPI application (typed loosely to keep this module import-light).
        dist: Build output directory (``webapp/dist``).

    """
    index = dist / "index.html"
    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", _ImmutableStaticFiles(directory=assets), name="webapp-assets")

    def _index_response() -> Response:
        if not index.is_file():
            return JSONResponse(
                status_code=503,
                content={
                    "detail": (
                        "web UI is not built: run `npm --prefix webapp ci && "
                        "npm --prefix webapp run build`"
                    )
                },
            )
        return FileResponse(
            index,
            media_type="text/html",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "same-origin",
            },
        )

    def _file_inside_dist(relative: str) -> Path | None:
        if not relative or "\x00" in relative:
            return None
        try:
            candidate = (dist / relative).resolve()
            candidate.relative_to(dist.resolve())
        except (OSError, ValueError):
            return None
        return candidate if candidate.is_file() else None

    @app.get("/", include_in_schema=False)
    def spa_root() -> Response:
        """Serve the shell; the token is bootstrapped client-side via the URL fragment."""
        return _index_response()

    @app.get("/{path:path}", include_in_schema=False)
    def spa_fallback(path: str) -> Response:
        """Serve a real file when present, otherwise the SPA shell for GETs."""
        if "\x00" in path:
            raise HTTPException(status_code=404, detail="not found")
        stripped = path.rstrip("/")
        if stripped != path and _is_api_path(stripped):
            # The catch-all would otherwise turn ``/health/`` into a 404 where
            # Starlette used to redirect to ``/health``.
            return RedirectResponse(url=f"/{stripped}", status_code=307)
        if _is_api_path(path):
            raise HTTPException(status_code=404, detail="not found")
        file = _file_inside_dist(path)
        if file is not None:
            media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
            return FileResponse(
                file,
                media_type=media_type,
                headers={"Cache-Control": "public, max-age=3600"},
            )
        if "." in path.rsplit("/", 1)[-1]:
            raise HTTPException(status_code=404, detail="not found")
        return _index_response()
