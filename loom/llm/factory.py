"""LLM factory: create LangChain chat model instances for supported providers.

Providers are imported lazily so that the core package works without any
LLM extras installed; missing extras raise a clear ImportError pointing at
the corresponding `loom[llm-*]` extra.
"""

import importlib.metadata
import logging
import os
from typing import TYPE_CHECKING, Any, Literal, Optional, cast, get_args

from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import SecretStr

from loom.llm.cost import detect_provider

if TYPE_CHECKING:
    from loom.core.config import LoomConfig

logger = logging.getLogger(__name__)

SourceType = Literal[
    "OpenAI", "AzureOpenAI", "Anthropic", "Ollama", "Gemini", "Bedrock", "Groq", "Custom"
]
#: Source names accepted from configuration (`get_args` instead of the private
#: `__args__` attribute of the typing special form).
ALLOWED_SOURCES: frozenset[str] = frozenset(get_args(SourceType))


#: Inactivity budget for one model call. The provider SDK defaults (10 minutes
#: for the OpenAI and Anthropic clients) keep a session's turn open long after
#: a dead endpoint should have been noticed. The connect budget fails a
#: black-holed host in seconds; the read budget only fires when the provider
#: stops sending bytes, so a slow-but-alive completion still finishes. Loom
#: invokes models without streaming, so the read budget also covers the
#: generation itself: 300 s leaves room for a full 8k-token answer and still
#: halves the default wait before the agent gives up.
def _timeout_module() -> Any:
    """Pick the HTTP library the installed OpenAI SDK uses for timeout objects.

    ``openai>=3`` is backed by ``httpx2`` while older SDKs use ``httpx``; a
    timeout built with the other library is rejected by the SDK client.
    """
    try:
        openai_major = int(importlib.metadata.version("openai").split(".", 1)[0])
    except (importlib.metadata.PackageNotFoundError, ValueError):
        openai_major = 0
    if openai_major >= 3:
        try:
            import httpx2
        except ImportError:
            pass
        else:
            return httpx2
    import httpx

    return httpx


_LLM_TIMEOUT = _timeout_module().Timeout(300.0, connect=10.0)


def _as_source(value: str | None) -> SourceType | None:
    """Narrow an arbitrary config/env string to a validated :data:`SourceType`."""
    return cast(SourceType, value) if value in ALLOWED_SOURCES else None


def _secret(value: str | None) -> SecretStr | None:
    """Wrap a provider API key the way langchain clients expect it."""
    return SecretStr(value) if value else None


def get_llm(
    model: str | None = None,
    temperature: float | None = None,
    stop_sequences: list[str] | None = None,
    source: SourceType | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    config: Optional["LoomConfig"] = None,
) -> BaseChatModel:
    """
    Get a language model instance based on the specified model name and source.
    This function supports models from OpenAI, Azure OpenAI, Anthropic, Ollama, Gemini, Bedrock, Groq, and custom model serving.
    Args:
        model (str): The model name to use
        temperature (float): Temperature setting for generation
        stop_sequences (list): Sequences that will stop generation
        source (str): Source provider: "OpenAI", "AzureOpenAI", "Anthropic", "Ollama", "Gemini", "Bedrock", "Groq", or "Custom"
                      If None, will attempt to auto-detect from model name
        base_url (str): The base URL for custom model serving (e.g., "http://localhost:8000/v1"), default is None
        api_key (str): The API key for the custom llm
        config (LoomConfig): Optional configuration object. If provided, unspecified parameters will use config values
    """
    # The settings dialog saves a runtime override beside the database; it wins
    # over the environment for this deployment, but never over an explicit
    # argument of the caller.
    if config is not None:
        try:
            from loom.llm.settings import load_llm_settings

            stored = load_llm_settings(config)
        except Exception:  # a settings read must never break a model build
            stored = None
        if stored is not None:
            model = model or stored.model
            source = source or _as_source(stored.source)
            base_url = base_url or stored.base_url
            api_key = api_key or stored.api_key
    # Use config values for any unspecified parameters
    if config is not None:
        if model is None:
            model = config.llm
        if temperature is None:
            temperature = config.temperature
        if source is None:
            source = _as_source(config.source)
        if base_url is None:
            base_url = config.base_url
        if api_key is None:
            api_key = config.api_key or "EMPTY"

    # The key the caller/config/settings really named, before the "EMPTY"
    # placeholder that local servers accept: providers whose SDK takes an
    # explicit key must receive this one instead of silently falling back to
    # whatever the environment holds.
    explicit_key = None if api_key in (None, "EMPTY") else api_key

    # Use defaults if still not specified
    if model is None:
        model = "claude-3-5-sonnet-20241022"
    if temperature is None:
        temperature = 0.7
    if api_key is None:
        api_key = "EMPTY"
    # Auto-detect source from model name if not specified
    if source is None:
        source = _as_source(os.getenv("LLM_SOURCE"))
        if source is None:
            # Single source of truth for the model-name prefix chain (T7.1):
            # detect_provider returns "Ollama" both for gpt-oss and for unknown
            # names, so gpt-oss is matched explicitly and unknown names fall
            # through to the Custom/Bedrock branches below.
            detected = detect_provider(model)
            if detected != "Ollama" or model.startswith("gpt-oss"):
                source = _as_source(detected)
            elif base_url is not None:
                source = "Custom"
            elif "/" in model or any(
                name in model.lower()
                for name in [
                    "llama",
                    "mistral",
                    "qwen",
                    "gemma",
                    "phi",
                    "dolphin",
                    "orca",
                    "vicuna",
                    "deepseek",
                ]
            ):
                source = "Ollama"
            elif model.startswith(
                (
                    "anthropic.claude-",
                    "amazon.titan-",
                    "meta.llama-",
                    "mistral.",
                    "cohere.",
                    "ai21.",
                    "us.",
                )
            ):
                source = "Bedrock"
            else:
                raise ValueError(
                    "Unable to determine model source. Please specify 'source' parameter."
                )

    # Create appropriate model based on source
    if source == "OpenAI":
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as e:
            raise ImportError(
                "langchain-openai package is required for OpenAI models. Install with: pip install 'loom[llm-openai]'"
            ) from e
        # Newer OpenAI models (e.g. gpt-5-*) require the Responses API. The
        # payload converter in langchain-openai already drops the parameters those
        # models reject (`stop`, and `temperature` for reasoning models) when the
        # Responses API is in use — see `_construct_responses_api_payload`. The
        # former private-API subclass (`_get_request_payload` override) was
        # removed in the post-review hardening pass (P1-4): pinning internal
        # methods breaks on any minor release of langchain-openai.
        if model.startswith("gpt-5"):
            return ChatOpenAI(
                model=model,
                temperature=1,  # ignored by the Responses payload for reasoning models
                use_responses_api=True,
                output_version="v0",
                timeout=_LLM_TIMEOUT,
            )
        return ChatOpenAI(
            model=model,
            temperature=temperature,
            stop_sequences=stop_sequences,
            # None keeps the SDK's OPENAI_API_KEY fallback.
            api_key=_secret(explicit_key),
            timeout=_LLM_TIMEOUT,
        )

    elif source == "AzureOpenAI":
        try:
            from langchain_openai import AzureChatOpenAI
        except ImportError as e:
            raise ImportError(
                "langchain-openai package is required for Azure OpenAI models. Install with: pip install 'loom[llm-openai]'"
            ) from e
        API_VERSION = "2024-12-01-preview"
        model = model.replace("azure-", "")
        # Canonical Azure env vars (T7.2), with a warned legacy fallback to the
        # generic OPENAI_* names for backwards compatibility.
        api_key = os.getenv("AZURE_OPENAI_API_KEY")
        if api_key is None:
            api_key = os.getenv("OPENAI_API_KEY")
            if api_key is not None:
                logger.warning(
                    "AZURE_OPENAI_API_KEY is not set; falling back to OPENAI_API_KEY "
                    "for Azure OpenAI credentials"
                )
        azure_endpoint = os.getenv("AZURE_OPENAI_ENDPOINT")
        if azure_endpoint is None:
            azure_endpoint = os.getenv("OPENAI_ENDPOINT")
            if azure_endpoint is not None:
                logger.warning(
                    "AZURE_OPENAI_ENDPOINT is not set; falling back to OPENAI_ENDPOINT "
                    "for the Azure OpenAI endpoint"
                )
        return AzureChatOpenAI(
            api_key=_secret(api_key),
            azure_endpoint=azure_endpoint,
            azure_deployment=model,
            api_version=API_VERSION,
            temperature=temperature,
            timeout=_LLM_TIMEOUT,
        )

    elif source == "Anthropic":
        try:
            from langchain_anthropic import ChatAnthropic
        except ImportError as e:
            raise ImportError(
                "langchain-anthropic package is required for Anthropic models. Install with: pip install 'loom[llm-anthropic]'"
            ) from e

        # langchain-anthropic 1.x builds its constructor from pydantic
        # aliases: the field names (model / max_tokens / stop_sequences) work
        # at runtime, but only the aliases below are visible to type checkers.
        extra: dict[str, Any] = {}
        if explicit_key:
            # A key typed in the settings dialog wins; without it the SDK keeps
            # reading ANTHROPIC_API_KEY as before.
            extra["api_key"] = _secret(explicit_key)
        return ChatAnthropic(
            model_name=model,
            temperature=temperature,
            max_tokens_to_sample=8192,
            stop=stop_sequences,
            # pydantic's generated signature marks this alias as required,
            # although the field defaults to None. This client takes a float,
            # not an httpx.Timeout: the SDK turns it into the whole-request
            # budget, so only the read component applies here.
            timeout=_LLM_TIMEOUT.read,
            **extra,
        )

    elif source == "Gemini":
        # Gemini is served through the OpenAI-compatible endpoint, so the
        # langchain-openai extra provides the client implementation.
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as e:
            raise ImportError(
                "langchain-openai package is required for Gemini models. Install with: pip install 'loom[llm-openai]'"
            ) from e
        return ChatOpenAI(
            model=model,
            temperature=temperature,
            api_key=_secret(explicit_key) or _secret(os.getenv("GEMINI_API_KEY")),
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            stop_sequences=stop_sequences,
            timeout=_LLM_TIMEOUT,
        )

    elif source == "Groq":
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as e:
            raise ImportError(
                "langchain-openai package is required for Groq models. Install with: pip install 'loom[llm-openai]'"
            ) from e
        return ChatOpenAI(
            model=model,
            temperature=temperature,
            api_key=_secret(explicit_key) or _secret(os.getenv("GROQ_API_KEY")),
            base_url="https://api.groq.com/openai/v1",
            stop_sequences=stop_sequences,
            timeout=_LLM_TIMEOUT,
        )

    elif source == "Ollama":
        try:
            from langchain_ollama import ChatOllama
        except ImportError as e:
            raise ImportError(
                "langchain-ollama package is required for Ollama models. Install with: pip install 'loom[llm-ollama]'"
            ) from e
        return ChatOllama(
            model=model,
            temperature=temperature,
        )

    elif source == "Bedrock":
        try:
            from langchain_aws import ChatBedrock
        except ImportError as e:
            raise ImportError(
                "langchain-aws package is required for Bedrock models. Install with: pip install 'loom[llm-bedrock]'"
            ) from e
        return ChatBedrock(
            model=model,
            temperature=temperature,
            stop_sequences=stop_sequences,
            region_name=os.getenv("AWS_REGION", "us-east-1"),
        )

    elif source == "Custom":
        # Custom LLM serving such as SGLang. Must expose an openai compatible API.
        if base_url is None:
            raise ValueError("base_url must be provided for customly served LLMs (source='Custom')")
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as e:
            raise ImportError(
                "langchain-openai package is required for custom models. Install with: pip install 'loom[llm-openai]'"
            ) from e
        return ChatOpenAI(
            model=model,
            temperature=temperature,
            max_completion_tokens=8192,
            stop_sequences=stop_sequences,
            base_url=base_url,
            api_key=SecretStr(api_key),
            timeout=_LLM_TIMEOUT,
        )

    else:
        raise ValueError(
            f"Invalid source: {source}. Valid options are 'OpenAI', 'AzureOpenAI', 'Anthropic', 'Gemini', 'Groq', 'Bedrock', 'Ollama', or 'Custom'"
        )
