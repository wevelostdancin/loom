"""Password login (spec §3): scrypt hashes, signed cookie, loopback open mode.

The single-user password lives in ``~/.loom/auth.json`` (``LOOM_AUTH_FILE``);
loopback callers stay in the old open mode, a network caller needs a session,
and machines keep using ``Authorization: Bearer``. Failed logins are throttled
per source address and never reveal whether the user exists.
"""

from __future__ import annotations

import getpass
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from loom.cli.main import app as cli_app
from loom.core.config import LoomConfig
from loom.server.api import create_app, require_secure_bind
from loom.server.auth import (
    AuthRecord,
    RateLimiter,
    auth_configured,
    is_loopback_address,
    load_auth,
    login_cookie_value,
    make_record,
    save_auth,
    verify_login_cookie,
    verify_password,
)
from loom.server.web_ui import LOGIN_COOKIE
from tests.support.fake_step_runner import graph_config, make_data_dir

PASSWORD = "correct horse battery staple"

#: A source address that is NOT loopback: it must present a session.
REMOTE = ("10.0.0.5", 4242)

#: A loopback source: the laptop itself, no login needed (spec §3.2).
LOCAL = ("127.0.0.1", 4242)

AppFactory = Callable[..., FastAPI]


@pytest.fixture()
def auth_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A configured single-user password file for the duration of one test."""
    path = tmp_path / "auth.json"
    save_auth(path, make_record("alice", PASSWORD))
    monkeypatch.setenv("LOOM_AUTH_FILE", str(path))
    return path


@pytest.fixture()
def make_auth_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, auth_file: Path
) -> Callable[..., FastAPI]:
    """Factory for apps whose DB/artifacts live in tmp and read ``auth_file``."""
    monkeypatch.setattr("loom.server.api.check_nextflow", lambda config: "24.04.0", raising=True)
    apps: list[FastAPI] = []

    def _factory(**overrides: object) -> FastAPI:
        make_data_dir(tmp_path)
        index = len(apps)
        config = graph_config(
            tmp_path,
            db_path=str(tmp_path / f"loom-{index}.db"),
            artifact_root=str(tmp_path / f"artifacts-{index}"),
            **overrides,
        )
        app = create_app(config)
        apps.append(app)
        return app

    yield _factory
    for app in apps:
        app.state.store.close()


# ---------------------------------------------------------------------------
# 1. Hash storage
# ---------------------------------------------------------------------------


def test_password_hash_roundtrip_and_wrong_password(tmp_path: Path) -> None:
    """auth.json round-trips the scrypt record and never stores the password."""
    path = tmp_path / "auth.json"
    record = make_record("alice", PASSWORD)
    save_auth(path, record)

    loaded = load_auth(path)
    assert loaded is not None
    assert loaded.username == "alice"
    assert verify_password(loaded, PASSWORD) is True
    assert verify_password(loaded, "not the password") is False
    assert verify_password(None, PASSWORD) is False
    assert PASSWORD not in path.read_text(encoding="utf-8")
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_load_auth_missing_file_is_none_and_corrupt_file_fails_closed(
    tmp_path: Path,
) -> None:
    """No file → not configured; a corrupt file is an error, not open mode."""
    assert load_auth(tmp_path / "absent.json") is None
    broken = tmp_path / "broken.json"
    broken.write_text('{"username": "alice"}', encoding="utf-8")
    with pytest.raises(ValueError):
        load_auth(broken)
    empty = tmp_path / "empty.json"
    empty.write_text('{"username": "alice", "salt": "00", "hash": ""}', encoding="utf-8")
    with pytest.raises(ValueError):
        load_auth(empty)
    assert auth_configured(tmp_path / "absent.json") is False
    # A corrupt file is doubt, not "no password": callers that would generate
    # or overwrite credentials must refuse instead.
    with pytest.raises(ValueError):
        auth_configured(broken)
    with pytest.raises(ValueError):
        auth_configured(empty)


def test_login_cookie_rejects_tampering_expiry_and_garbage(auth_file: Path) -> None:
    """The signed cookie is honoured only while intact and unexpired."""
    record = load_auth(auth_file)
    assert record is not None
    value = login_cookie_value(record, 1_100)
    assert verify_login_cookie(record, value, now=1_000) is True
    assert verify_login_cookie(record, value, now=1_100) is True
    assert verify_login_cookie(record, value, now=1_101) is False

    expires_raw, signature = value.split(".", 1)
    replacement = "0" if signature[0] != "0" else "1"
    tampered = f"{expires_raw}.{replacement}{signature[1:]}"
    assert verify_login_cookie(record, tampered, now=1_000) is False
    assert verify_login_cookie(record, f"{int(expires_raw) + 1}.{signature}", now=1_000) is False

    for garbage in (None, "", "garbage", "not.a.cookie", "123.", ".abc"):
        assert verify_login_cookie(record, garbage, now=1_000) is False
    # A raw non-ASCII cookie byte reaches the parser as a str; comparing it
    # must be a plain "no", never a TypeError (see ``tokens_equal``).
    assert verify_login_cookie(record, "9999999999.\xff", now=1_000) is False
    assert verify_login_cookie(record, "9999999999.\udcff", now=1_000) is False
    assert verify_login_cookie(None, value, now=1_000) is False


def test_loopback_address_parsing_fails_closed() -> None:
    """Only real loopback addresses count; everything else is remote."""
    assert is_loopback_address("127.0.0.1") is True
    assert is_loopback_address("127.8.9.10") is True
    assert is_loopback_address("::1") is True
    assert is_loopback_address("localhost") is True
    assert is_loopback_address("10.0.0.5") is False
    assert is_loopback_address("testclient") is False
    assert is_loopback_address(None) is False


def test_rate_limiter_backoff_grows_caps_and_resets() -> None:
    """The window admits five tries, then doubles the wait up to five minutes."""
    clock = [0.0]
    limiter = RateLimiter(now=lambda: clock[0])
    for _ in range(5):
        assert limiter.retry_after("10.0.0.5") is None
    delays = [limiter.retry_after("10.0.0.5") for _ in range(10)]
    assert delays[0] == 2
    assert delays[1] == 4
    assert delays[-1] == 300
    assert limiter.retry_after("10.0.0.6") is None  # other sources are separate

    clock[0] += 61.0  # the window slides: an old burst no longer counts
    assert limiter.retry_after("10.0.0.5") is None

    for _ in range(5):
        assert limiter.retry_after("10.0.0.7") is None
    assert limiter.retry_after("10.0.0.7") is not None
    limiter.reset("10.0.0.7")
    assert limiter.retry_after("10.0.0.7") is None


# ---------------------------------------------------------------------------
# 2. Login, cookie and /auth/me
# ---------------------------------------------------------------------------


def test_login_success_sets_cookie_and_me_reports_authenticated(
    make_auth_app: AppFactory,
) -> None:
    """remember=True sets a 30-day HttpOnly Lax cookie that authenticates."""
    client = TestClient(make_auth_app(), client=REMOTE)
    response = client.post(
        "/auth/login",
        json={"username": "alice", "password": PASSWORD, "remember": True},
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "open_mode": False}
    set_cookie = response.headers["set-cookie"]
    lowered = set_cookie.lower()
    assert f"{LOGIN_COOKIE}=" in set_cookie
    assert "httponly" in lowered
    assert "samesite=lax" in lowered
    assert "max-age=2592000" in lowered
    assert "path=/" in lowered

    me = client.get("/auth/me").json()
    assert me["authenticated"] is True
    assert me["auth_required"] is False
    assert me["open_mode"] is False
    assert me["username"] == "alice"


def test_login_without_remember_is_a_session_cookie(make_auth_app: AppFactory) -> None:
    """Without ``remember`` the cookie has no Max-Age (dies with the browser)."""
    client = TestClient(make_auth_app(), client=REMOTE)
    response = client.post("/auth/login", json={"username": "alice", "password": PASSWORD})
    assert response.status_code == 200
    assert "max-age" not in response.headers["set-cookie"].lower()


def test_unknown_user_and_wrong_password_are_indistinguishable(
    make_auth_app: AppFactory,
) -> None:
    """Both failures return the same status, body and header set."""
    client = TestClient(make_auth_app(), client=REMOTE)
    unknown = client.post("/auth/login", json={"username": "mallory", "password": PASSWORD})
    wrong = client.post("/auth/login", json={"username": "alice", "password": "nope"})

    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json() == wrong.json() == {"detail": "invalid credentials"}
    assert set(unknown.headers) == set(wrong.headers)
    assert "set-cookie" not in unknown.headers
    assert "set-cookie" not in wrong.headers


def test_rate_limit_after_five_attempts_returns_429_with_backoff(
    make_auth_app: AppFactory,
) -> None:
    """The 6th attempt in a minute is refused with a growing Retry-After."""
    clock = [1_000.0]
    app = make_auth_app()
    app.state.login_limiter = RateLimiter(now=lambda: clock[0])
    client = TestClient(app, client=REMOTE)

    for _ in range(5):
        attempt = client.post("/auth/login", json={"username": "alice", "password": "nope"})
        assert attempt.status_code == 401

    blocked = client.post("/auth/login", json={"username": "alice", "password": PASSWORD})
    assert blocked.status_code == 429
    assert blocked.json()["detail"] == "too many attempts"
    assert int(blocked.headers["retry-after"]) >= 2

    clock[0] += 1.0
    later = client.post("/auth/login", json={"username": "alice", "password": PASSWORD})
    assert later.status_code == 429
    assert int(later.headers["retry-after"]) > int(blocked.headers["retry-after"])


def test_remember_cookie_survives_server_restart(make_auth_app: AppFactory) -> None:
    """A remember cookie is signed by the stored hash, so a new app accepts it."""
    first = TestClient(make_auth_app(), client=REMOTE)
    response = first.post(
        "/auth/login",
        json={"username": "alice", "password": PASSWORD, "remember": True},
    )
    assert response.status_code == 200
    cookie = response.cookies[LOGIN_COOKIE]

    second = TestClient(make_auth_app(), client=REMOTE)
    second.cookies.set(LOGIN_COOKIE, cookie)
    assert second.get("/sessions").status_code == 200


def test_logout_clears_the_password_session(make_auth_app: AppFactory) -> None:
    """POST /auth/logout drops the login cookie too (idempotent)."""
    client = TestClient(make_auth_app(), client=REMOTE)
    client.post("/auth/login", json={"username": "alice", "password": PASSWORD})
    assert client.get("/sessions").status_code == 200
    assert client.post("/auth/logout").status_code == 200
    assert client.get("/sessions").status_code == 401


# ---------------------------------------------------------------------------
# 3. Loopback open mode, bearer access and bind safety
# ---------------------------------------------------------------------------


def test_loopback_requests_are_open_without_password(make_auth_app: AppFactory) -> None:
    """A loopback client needs no login even when a password is configured."""
    client = TestClient(make_auth_app(), client=LOCAL)
    me = client.get("/auth/me").json()
    assert me["open_mode"] is True
    assert me["authenticated"] is True
    assert me["auth_required"] is False
    assert me["username"] is None
    assert client.get("/sessions").status_code == 200


def test_non_loopback_requires_session(make_auth_app: AppFactory) -> None:
    """A network client is 401 until it logs in, then its cookie opens the API."""
    anonymous = TestClient(make_auth_app(), client=REMOTE)
    me = anonymous.get("/auth/me").json()
    assert me["open_mode"] is False
    assert me["authenticated"] is False
    assert me["auth_required"] is True
    assert anonymous.get("/sessions").status_code == 401

    login = anonymous.post("/auth/login", json={"username": "alice", "password": PASSWORD})
    assert login.status_code == 200
    assert anonymous.get("/sessions").status_code == 200


def test_bearer_token_still_works_for_machines(make_auth_app: AppFactory) -> None:
    """The bearer header keeps working next to password login."""
    token = "s" * 32
    client = TestClient(make_auth_app(api_token=token), client=REMOTE)
    assert client.get("/sessions").status_code == 401
    response = client.get("/sessions", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200


def test_non_ascii_login_cookie_is_a_plain_401_not_a_500(make_auth_app: AppFactory) -> None:
    """A malformed (non-ASCII) cookie fails closed on public and protected routes."""
    client = TestClient(make_auth_app(), client=REMOTE, raise_server_exceptions=False)
    headers = [(b"Cookie", b"loom_login=9999999999.\xff")]

    me = client.get("/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["authenticated"] is False
    assert me.json()["auth_required"] is True
    assert client.get("/sessions", headers=headers).status_code == 401


def test_require_secure_bind_accepts_password_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured password satisfies the non-loopback bind gate (spec §3.2)."""
    auth_path = tmp_path / "auth.json"
    save_auth(auth_path, make_record("alice", PASSWORD))
    monkeypatch.setenv("LOOM_AUTH_FILE", str(auth_path))
    require_secure_bind("0.0.0.0", LoomConfig())  # must not raise

    monkeypatch.setenv("LOOM_AUTH_FILE", str(tmp_path / "absent.json"))
    with pytest.raises(ValueError, match="LOOM_API_TOKEN"):
        require_secure_bind("0.0.0.0", LoomConfig())

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("LOOM_AUTH_FILE", str(corrupt))
    with pytest.raises(ValueError, match="not a valid loom password file"):
        require_secure_bind("0.0.0.0", LoomConfig())


def test_auth_record_never_reaches_api_responses(make_auth_app: AppFactory) -> None:
    """The salt and hash stay on disk: no route echoes them."""
    app = make_auth_app()
    client = TestClient(app, client=LOCAL)
    body = client.get("/auth/me").text
    record: AuthRecord | None = app.state.auth_record
    assert record is not None
    assert record.hash.hex() not in body
    assert record.salt.hex() not in body
    assert PASSWORD not in body


# ---------------------------------------------------------------------------
# 4. CLI
# ---------------------------------------------------------------------------


def test_set_password_cli_writes_auth_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``loom set-password`` prompts twice (no echo) and writes a 0600 record."""
    target = tmp_path / "auth.json"
    monkeypatch.setenv("LOOM_AUTH_FILE", str(target))
    answers = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(answers))

    result = CliRunner().invoke(cli_app, ["set-password", "--username", "alice"])

    assert result.exit_code == 0, result.output
    record = load_auth(target)
    assert record is not None
    assert record.username == "alice"
    assert verify_password(record, PASSWORD) is True
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    assert PASSWORD not in result.output


def test_set_password_cli_rejects_a_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmation typo writes nothing and exits non-zero."""
    target = tmp_path / "auth.json"
    monkeypatch.setenv("LOOM_AUTH_FILE", str(target))
    answers = iter([PASSWORD, "different"])
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(answers))

    result = CliRunner().invoke(cli_app, ["set-password"])

    assert result.exit_code == 1
    assert not target.exists()


def test_serve_refuses_a_corrupt_auth_file_instead_of_overwriting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken auth.json is refused with instructions, not silently re-keyed."""
    target = tmp_path / "auth.json"
    target.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("LOOM_AUTH_FILE", str(target))
    # Reaching the server would mean the corrupt file was silently replaced.
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: pytest.fail("serve started"))

    result = CliRunner().invoke(cli_app, ["serve", "--no-worker"])

    assert result.exit_code == 1
    assert "not a valid loom password file" in result.output
    assert "loom set-password" in result.output
    assert target.read_text(encoding="utf-8") == "{not json"
