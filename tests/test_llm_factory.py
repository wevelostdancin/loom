"""Tests for loom.llm.factory.get_llm() error paths.

No real API calls are made: provider classes are replaced with fakes and
missing extras are simulated, so even the positive branches run offline.
"""

import importlib.metadata
import sys
import types
from typing import Any

import pytest

from loom.llm import factory as llm_factory
from loom.llm.factory import ALLOWED_SOURCES, get_llm


def _fake_anthropic_module(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Route the factory's lazy ``langchain_anthropic`` import to a fake class.

    Returns the list recording every ``ChatAnthropic(...)`` construction, so a
    test can prove the positive ``get_llm`` branch really ran — with no network
    and regardless of whether the extra is installed (no "skip on success").
    """
    calls: list[dict[str, Any]] = []

    class FakeChatAnthropic:
        def __init__(self, **kwargs: Any) -> None:
            calls.append(kwargs)

    module = types.ModuleType("langchain_anthropic")
    module.ChatAnthropic = FakeChatAnthropic  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "langchain_anthropic", module)
    return calls


class TestUnknownSource:
    def test_invalid_source_raises_value_error(self):
        with pytest.raises(ValueError, match="Invalid source"):
            get_llm(model="my-model-1", source="NotAProvider")  # type: ignore[arg-type]

    def test_unknown_source_error_lists_valid_options(self):
        with pytest.raises(ValueError, match=r"OpenAI.*Anthropic|Anthropic.*OpenAI"):
            get_llm(model="my-model-1", source="Bogus")  # type: ignore[arg-type]


class TestAutoDetection:
    def test_undetectable_model_raises_clear_error(self):
        with pytest.raises(ValueError, match="Unable to determine model source"):
            get_llm(model="totally-unknown-model-xyz")

    def test_azure_model_auto_detects_azure_openai(self, monkeypatch):
        """`azure-*` routes to AzureOpenAI via detect_provider (T7.1).

        Construction is offline: fake credentials/endpoint are injected so the
        test never needs real Azure access. When the extra is missing the
        factory raises the extra-hint ImportError instead.
        """
        monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
        monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
        try:
            llm = get_llm(model="azure-my-deployment")
        except ImportError as e:
            assert "loom[llm-openai]" in str(e)
        else:
            from langchain_openai import AzureChatOpenAI

            assert isinstance(llm, AzureChatOpenAI)

    def test_gpt_oss_routes_to_ollama_not_openai(self):
        """`gpt-oss*` must hit the Ollama branch before the `gpt-` prefix (T7.1)."""
        with pytest.raises(ImportError, match=r"loom\[llm-ollama\]"):
            get_llm(model="gpt-oss-20b")

    def test_env_source_used_when_valid(self, monkeypatch):
        """LLM_SOURCE drives selection: the fake provider proves the branch ran."""
        calls = _fake_anthropic_module(monkeypatch)
        monkeypatch.setenv("LLM_SOURCE", "Anthropic")

        get_llm(model="totally-unknown-model-xyz")

        assert len(calls) == 1
        assert calls[0]["model_name"] == "totally-unknown-model-xyz"

    def test_allowed_sources_contains_providers(self):
        assert {
            "OpenAI",
            "Anthropic",
            "Ollama",
            "Gemini",
            "Bedrock",
            "Groq",
            "Custom",
            "AzureOpenAI",
        } <= ALLOWED_SOURCES


class TestCustomSource:
    def test_custom_requires_base_url(self):
        """Custom branch must fail fast when base_url is missing — before any
        provider package import."""
        with pytest.raises(ValueError, match="base_url must be provided"):
            get_llm(model="my-model", source="Custom", base_url=None)

    def test_custom_with_base_url_builds_client(self):
        """ChatOpenAI construction is offline; skip if the extra is missing."""
        pytest.importorskip("langchain_openai")
        llm = get_llm(
            model="my-model", source="Custom", base_url="http://localhost:8000/v1", api_key="EMPTY"
        )

        assert llm is not None


class TestMissingExtras:
    def test_anthropic_missing_extra_message(self, monkeypatch):
        """Force the import to fail even when the extra is installed in CI."""
        monkeypatch.setitem(sys.modules, "langchain_anthropic", None)
        with pytest.raises(ImportError, match=r"loom\[llm-anthropic\]"):
            get_llm(model="claude-3-5-sonnet-20241022")

    def test_openai_missing_extra_message(self, monkeypatch):
        """Force the import to fail even when the extra is installed in CI."""
        monkeypatch.setitem(sys.modules, "langchain_openai", None)
        with pytest.raises(ImportError, match=r"loom\[llm-openai\]"):
            get_llm(model="gpt-4o")

    def test_ollama_missing_extra_message(self):
        try:
            import langchain_ollama  # noqa: F401

            pytest.skip("langchain-ollama is installed")
        except ImportError:
            pass
        with pytest.raises(ImportError, match=r"loom\[llm-ollama\]"):
            get_llm(model="llama3")


class TestConfigIntegration:
    def test_config_supplies_model_and_source(self, monkeypatch):
        """Config fills model/source and reaches the real provider branch."""
        from loom.core.config import LoomConfig

        calls = _fake_anthropic_module(monkeypatch)
        # A saved settings override must not shadow the config under test.
        monkeypatch.setattr("loom.llm.settings.load_llm_settings", lambda config: None)
        config = LoomConfig(llm="claude-3-5-sonnet-20241022", source="Anthropic")

        get_llm(config=config)

        assert len(calls) == 1
        assert calls[0]["model_name"] == "claude-3-5-sonnet-20241022"


class TestGpt5ResponsesApi:
    """gpt-5* must use the Responses API without patching private methods (P1-4)."""

    def test_gpt5_uses_responses_api(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        llm = get_llm("gpt-5-mini")
        assert type(llm).__name__ == "ChatOpenAI"  # no private-API subclass
        assert llm.use_responses_api is True
        assert llm.output_version == "v0"

    def test_gpt5_payload_drops_stop_and_temperature(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        from langchain_core.messages import HumanMessage

        llm = get_llm("gpt-5-mini", stop_sequences=["STOP"])
        payload = llm._get_request_payload([HumanMessage(content="hi")])
        # langchain-openai converts the request to the Responses format itself.
        assert "input" in payload
        assert "stop" not in payload
        assert "temperature" not in payload

    def test_classic_model_keeps_stop_sequences(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        from langchain_core.messages import HumanMessage

        llm = get_llm("gpt-4o", stop_sequences=["STOP"])
        payload = llm._get_request_payload([HumanMessage(content="hi")])
        assert payload.get("stop") == ["STOP"]


class TestCallTimeout:
    """A dead provider must not hold a turn for the SDK's 10-minute default.

    Loom invokes models without streaming, so the read budget is the whole
    generation; these assertions pin the two numbers the factory promises.
    """

    def test_openai_client_carries_an_inactivity_timeout(self, monkeypatch):
        pytest.importorskip("langchain_openai")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

        timeout = get_llm("gpt-4o").request_timeout

        assert timeout.read == 300.0
        assert timeout.connect == 10.0

    def test_timeout_module_uses_httpx2_for_openai_v3(self, monkeypatch):
        pytest.importorskip("httpx2")
        monkeypatch.setattr(importlib.metadata, "version", lambda name: "3.73.0")

        assert llm_factory._timeout_module().__name__ == "httpx2"

    def test_timeout_module_uses_httpx_for_older_openai(self, monkeypatch):
        monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.9.0")

        assert llm_factory._timeout_module().__name__ == "httpx"

    def test_timeout_module_falls_back_when_openai_metadata_is_missing(self, monkeypatch):
        def missing(name: str) -> str:
            raise importlib.metadata.PackageNotFoundError(name)

        monkeypatch.setattr(importlib.metadata, "version", missing)

        assert llm_factory._timeout_module().__name__ == "httpx"

    def test_timeout_module_falls_back_on_unparseable_openai_version(self, monkeypatch):
        monkeypatch.setattr(importlib.metadata, "version", lambda name: "dev")

        assert llm_factory._timeout_module().__name__ == "httpx"

    def test_timeout_module_falls_back_when_httpx2_is_unavailable(self, monkeypatch):
        monkeypatch.setattr(importlib.metadata, "version", lambda name: "3.73.0")
        monkeypatch.setitem(sys.modules, "httpx2", None)

        assert llm_factory._timeout_module().__name__ == "httpx"

    def test_anthropic_client_carries_a_request_budget(self, monkeypatch):
        pytest.importorskip("langchain_anthropic")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")

        llm = get_llm("claude-3-5-sonnet-20241022", source="Anthropic")

        # This client takes a float, not a timeout object (see the factory).
        assert llm.default_request_timeout == 300.0
