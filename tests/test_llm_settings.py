"""Runtime provider settings saved from the settings dialog.

The deployment default lives in the environment; the dialog writes one small
JSON file beside the sqlite database, and `get_llm` prefers it over the env.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from loom.core.config import LoomConfig
from loom.llm.factory import get_llm
from loom.llm.settings import (
    LlmSettings,
    llm_settings_path,
    load_llm_settings,
    mask_key,
    save_llm_settings,
)
from loom.server.api import create_app


def _config(tmp_path) -> LoomConfig:
    return LoomConfig(db_path=str(tmp_path / "loom.db"))


def test_round_trip_lives_beside_the_database(tmp_path) -> None:
    config = _config(tmp_path)
    assert load_llm_settings(config) is None

    settings = LlmSettings(
        source="Custom",
        model="dialog-model",
        base_url="https://example.test/v1",
        api_key="secret-key-1234",
    )
    save_llm_settings(config, settings)

    path = tmp_path / "llm_settings.json"
    assert llm_settings_path(config) == path
    assert load_llm_settings(config) == settings
    # The file carries a secret: only the service user may read it.
    assert path.stat().st_mode & 0o777 == 0o600


def test_corrupt_file_is_not_fatal(tmp_path) -> None:
    (tmp_path / "llm_settings.json").write_text("{not json", encoding="utf-8")
    assert load_llm_settings(_config(tmp_path)) is None


def test_empty_file_is_not_an_override(tmp_path) -> None:
    (tmp_path / "llm_settings.json").write_text("{}", encoding="utf-8")
    assert load_llm_settings(_config(tmp_path)) is None


def test_mask_key_keeps_only_the_tail() -> None:
    assert mask_key(None) == ""
    assert mask_key("abc") == "…"
    assert mask_key("sk-1234567890abcd") == "…abcd"


def test_get_llm_prefers_the_saved_override(tmp_path) -> None:
    pytest.importorskip("langchain_openai")
    config = _config(tmp_path)
    save_llm_settings(
        config,
        LlmSettings(
            source="Custom",
            model="dialog-model",
            base_url="https://example.test/v1",
            api_key="sk-dialog",
        ),
    )

    llm = get_llm(config=config)

    assert llm.model_name == "dialog-model"
    assert llm.openai_api_base == "https://example.test/v1"
    assert llm.openai_api_key.get_secret_value() == "sk-dialog"


@pytest.fixture()
def client(tmp_path) -> TestClient:
    return TestClient(create_app(_config(tmp_path)))


def test_get_settings_returns_the_effective_provider(client: TestClient) -> None:
    body = client.get("/settings/llm").json()

    assert body["model"] == "claude-sonnet-4-6"  # deployment default
    assert body["source"] == ""
    assert body["api_key_set"] is False
    assert body["api_key_hint"] == ""
    assert "Custom" in body["providers"]
    assert "api_key" not in body  # the secret never leaves the server


def test_put_settings_persists_and_masks_the_key(client: TestClient, tmp_path) -> None:
    response = client.put(
        "/settings/llm",
        json={
            "source": "Custom",
            "model": "dialog-model",
            "base_url": "https://example.test/v1",
            "api_key": "sk-live-9f1c",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "Custom"
    assert body["model"] == "dialog-model"
    assert body["api_key_set"] is True
    assert body["api_key_hint"] == "…9f1c"
    assert client.get("/settings/llm").json() == body
    assert load_llm_settings(_config(tmp_path)) is not None


def test_put_without_a_key_keeps_the_stored_one(client: TestClient) -> None:
    client.put(
        "/settings/llm",
        json={
            "source": "Custom",
            "model": "m1",
            "base_url": "https://a.test/v1",
            "api_key": "sk-keep",
        },
    )
    body = client.put(
        "/settings/llm",
        json={"source": "Custom", "model": "m2", "base_url": "https://a.test/v1"},
    ).json()

    assert body["model"] == "m2"
    assert body["api_key_set"] is True
    assert body["api_key_hint"] == "…keep"


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ({"source": "Bogus"}, "unknown provider"),
        ({"base_url": "ftp://example.test/v1"}, "base_url"),
    ],
)
def test_put_rejects_invalid_settings(client: TestClient, payload: dict, match: str) -> None:
    response = client.put("/settings/llm", json=payload)

    assert response.status_code == 422
    assert match in response.json()["detail"]
