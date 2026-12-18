"""Shared in-memory transport for network-tool tests (no real sockets).

Both the public-database and the bio-base suites map URL fragments to fixture
bytes and record every request. They differ only in how an unmatched URL fails:
the network-tools suite wants a ``RuntimeError`` ("no fixture for …"), the
bio-bases suite wants an ``AssertionError`` ("unexpected network request …"),
which makes a stray fetch fail the test loudly. Both behaviours are preserved
by passing ``error_type``/``error_message`` at construction.
"""

from __future__ import annotations


class FakeTransport:
    """Map URL fragments to fixture bytes; record every request (no network)."""

    def __init__(
        self,
        routes: dict[str, bytes],
        *,
        error_type: type[Exception] = RuntimeError,
        error_message: str = "no fixture for {url}",
    ) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, bytes | None]] = []
        self._error_type = error_type
        self._error_message = error_message

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str = "",
    ) -> bytes:
        self.calls.append((method, url, body))
        for fragment, payload in self.routes.items():
            if fragment in url:
                return payload
        raise self._error_type(self._error_message.format(url=url, method=method))
