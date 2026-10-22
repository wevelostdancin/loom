"""HTTP client for the Gradio demo (WP8, plan §2 WP8; tech-spec §9.3).

The web UI never imports the loom core: every piece of state comes from the
HTTP API ([loom/server/api.py](../loom/server/api.py)) through this thin
httpx wrapper. No gradio here either — the module is importable (and
testable) in environments without the ``web`` extra.

Base URL: ``LOOM_API_URL`` env var, default ``http://127.0.0.1:8000``
(:func:`api_url_from_env`); ``loom ui --api-url`` overrides both. Bearer token:
``LOOM_API_TOKEN`` env var (:func:`api_token_from_env`) or the ``token``
argument; every request then carries ``Authorization: Bearer <token>``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from typing import Any

import httpx

__all__ = [
    "API_TOKEN_ENV",
    "API_URL_ENV",
    "DEFAULT_API_URL",
    "ApiError",
    "LoomApiClient",
    "api_token_from_env",
    "api_url_from_env",
]

#: Env variable holding the API base URL.
API_URL_ENV = "LOOM_API_URL"

#: Env variable holding the bearer token protecting the API (same one the
#: server reads); empty/whitespace means "no auth".
API_TOKEN_ENV = "LOOM_API_TOKEN"

#: Default API base URL (local ``loom serve``).
DEFAULT_API_URL = "http://127.0.0.1:8000"

#: Per-request timeout for regular (non-stream) calls.
_TIMEOUT_S = 30.0


class ApiError(RuntimeError):
    """Non-2xx API response or unreachable API; the message carries the detail."""


def api_url_from_env(env: Mapping[str, str] | None = None) -> str:
    """Resolve the API base URL from ``LOOM_API_URL`` (default fallback).

    Args:
        env: Environment mapping; ``None`` → ``os.environ`` (kept injectable
            for tests).

    Returns:
        The configured base URL or :data:`DEFAULT_API_URL`.

    Examples:
        >>> api_url_from_env({}) == DEFAULT_API_URL
        True
        >>> api_url_from_env({"LOOM_API_URL": "http://localhost:9000"})
        'http://localhost:9000'

    """
    source = os.environ if env is None else env
    return source.get(API_URL_ENV, DEFAULT_API_URL)


def api_token_from_env(env: Mapping[str, str] | None = None) -> str | None:
    """Resolve the API bearer token from ``LOOM_API_TOKEN``.

    Args:
        env: Environment mapping; ``None`` → ``os.environ`` (kept injectable
            for tests).

    Returns:
        The stripped token, or ``None`` when unset/empty (no auth).

    Examples:
        >>> api_token_from_env({}) is None
        True
        >>> api_token_from_env({"LOOM_API_TOKEN": "  s3cret  "})
        's3cret'

    """
    source = os.environ if env is None else env
    token = source.get(API_TOKEN_ENV, "").strip()
    return token or None


class LoomApiClient:
    """Synchronous httpx client for the Loom HTTP API (§9.3).

    Args:
        base_url: API base URL (ignored when ``client`` is injected).
        client: Pre-built ``httpx.Client`` (tests inject one bound to an
            ASGI transport); a default one is created otherwise.
        token: API bearer token; ``None`` → :func:`api_token_from_env`
            (``LOOM_API_TOKEN``). Empty/whitespace → no auth.

    When a token is present, every request carries
    ``Authorization: Bearer <token>``. The header is passed **per request**
    (``headers=`` on each call), never merged into a shared/injected client's
    default headers — otherwise a token configured for one instance would leak
    into every other consumer of the same injected ``httpx.Client``. This works
    for owned and injected clients alike (including SSE streaming).

    """

    def __init__(
        self,
        base_url: str = DEFAULT_API_URL,
        client: httpx.Client | None = None,
        token: str | None = None,
    ) -> None:
        resolved = api_token_from_env() if token is None else token.strip()
        # Request-scoped auth: never mutate an injected client's shared headers.
        self._auth_headers: dict[str, str] = (
            {"Authorization": f"Bearer {resolved}"} if resolved else {}
        )
        self._client = client or httpx.Client(
            base_url=base_url, timeout=_TIMEOUT_S, headers=dict(self._auth_headers)
        )

    def close(self) -> None:
        """Release the underlying connection pool."""
        self._client.close()

    # -- sessions ------------------------------------------------------------

    def create_session(
        self, *, task_text: str | None = None, analysis_yaml: str | None = None
    ) -> str:
        """``POST /sessions`` → new interactive session id (§9.3)."""
        payload: dict[str, Any] = {}
        if task_text is not None:
            payload["task_text"] = task_text
        if analysis_yaml is not None:
            payload["analysis_yaml"] = analysis_yaml
        data = self._request("POST", "/sessions", json=payload).json()
        return str(data["session_id"])

    def submit_task(
        self,
        session_id: str,
        *,
        task_text: str | None = None,
        analysis_yaml: str | None = None,
    ) -> None:
        """``POST /sessions/{id}/task`` — start the graph run (WP2, §4)."""
        payload: dict[str, Any] = {}
        if task_text is not None:
            payload["task_text"] = task_text
        if analysis_yaml is not None:
            payload["analysis_yaml"] = analysis_yaml
        self._request("POST", f"/sessions/{session_id}/task", json=payload)

    def pending(self, session_id: str) -> dict[str, Any] | None:
        """``GET .../pending`` → the pending HITL point or ``None`` (§4)."""
        data = self._request("GET", f"/sessions/{session_id}/pending").json()
        pending = data.get("pending")
        return dict(pending) if isinstance(pending, dict) else None

    def approve(
        self, session_id: str, hitl_type: str, content: Mapping[str, Any] | None = None
    ) -> None:
        """``POST .../approve`` — resume the graph from the checkpoint (§4)."""
        self._request(
            "POST",
            f"/sessions/{session_id}/approve",
            json={"type": hitl_type, "content": dict(content or {})},
        )

    def reject(self, session_id: str, hitl_type: str, comment: str) -> None:
        """``POST .../reject`` — comment becomes a HumanMessage (§4)."""
        self._request(
            "POST",
            f"/sessions/{session_id}/reject",
            json={"type": hitl_type, "comment": comment},
        )

    # -- provenance / cost -----------------------------------------------------

    def report(self, session_id: str) -> str | None:
        """``GET .../report`` → Markdown report; ``None`` on honest 404 (WP5)."""
        response = self._raw("GET", f"/sessions/{session_id}/report")
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise ApiError(f"HTTP {response.status_code} .../report: {_detail(response)}")
        return response.text

    def cost(self, session_id: str) -> dict[str, Any]:
        """``GET .../cost`` → cost aggregate (WP6, §11 ``costs`` table)."""
        return dict(self._request("GET", f"/sessions/{session_id}/cost").json())

    # -- events (WP3, §8) ------------------------------------------------------

    def stream_events(self, session_id: str, last_event_id: int | None = None) -> Iterator[str]:
        """Yield raw text chunks of the SSE event stream (replay + live, §8).

        Args:
            session_id: Session identifier.
            last_event_id: ``Last-Event-ID`` cursor (replay starts after it);
                ``None`` → full replay.

        Yields:
            Raw chunks (possibly splitting event blocks — feed them to
            :class:`web.ui_logic.SseParser`). The server closes the stream
            once the session reaches a terminal status.

        Raises:
            ApiError: Unknown session (404) or transport failure.

        """
        headers = dict(self._auth_headers)
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        try:
            with self._client.stream(
                "GET", f"/sessions/{session_id}/events", headers=headers or None
            ) as response:
                if response.status_code == 404:
                    raise ApiError(f"HTTP 404 .../events: unknown session {session_id}")
                if response.status_code >= 400:
                    raise ApiError(f"HTTP {response.status_code} .../events: stream refused")
                yield from response.iter_text()
        except httpx.HTTPError as exc:
            raise ApiError(f"event stream failed for {session_id}: {exc}") from exc

    # -- batch (WP7, §9.1) -----------------------------------------------------

    def create_batch(self, analysis_yamls: list[str]) -> dict[str, Any]:
        """``POST /batch`` → ``{batch_id, session_ids}`` (§9.1)."""
        return dict(self._request("POST", "/batch", json={"analysis_yamls": analysis_yamls}).json())

    def batch_status(self, batch_id: str) -> dict[str, Any]:
        """``GET /batch/{id}`` → ``{batch_id, total, counts}`` (§9.1)."""
        return dict(self._request("GET", f"/batch/{batch_id}").json())

    def batch_items(self, batch_id: str) -> dict[str, Any]:
        """``GET /batch/{id}/items`` → ``{batch_id, items: [...]}`` (§9.1)."""
        return dict(self._request("GET", f"/batch/{batch_id}/items").json())

    def cancel_batch(self, batch_id: str) -> dict[str, Any]:
        """``POST /batch/{id}/cancel`` → ``{batch_id, cancelled}`` (§9.1)."""
        return dict(self._request("POST", f"/batch/{batch_id}/cancel").json())

    # -- registry ----------------------------------------------------------------

    def pipelines(self) -> dict[str, Any]:
        """``GET /pipelines`` → registry listing (§9.3)."""
        return dict(self._request("GET", "/pipelines").json())

    # -- internals -----------------------------------------------------------------

    def _request(self, method: str, path: str, *, json: Any = None) -> httpx.Response:
        """Perform a request, mapping transport/HTTP errors to :class:`ApiError`."""
        response = self._raw(method, path, json=json)
        if response.status_code >= 400:
            raise ApiError(f"HTTP {response.status_code} {path}: {_detail(response)}")
        return response

    def _raw(self, method: str, path: str, *, json: Any = None) -> httpx.Response:
        """Perform a request without status mapping (caller decides on 404s)."""
        try:
            return self._client.request(method, path, json=json, headers=self._auth_headers or None)
        except httpx.HTTPError as exc:
            raise ApiError(f"API unreachable ({path}): {exc}") from exc


def _detail(response: httpx.Response) -> str:
    """Extract the error detail from an API response (FastAPI ``detail``)."""
    try:
        body: Any = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(body, dict) and "detail" in body:
        return str(body["detail"])
    return str(body)[:200]
