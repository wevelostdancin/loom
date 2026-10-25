"""MCP client for loom: stdio-only transport, async-first API.

Ported from Biomni's ``agent/a1.py`` (``add_mcp`` at lines 350-588 and
``create_mcp_server`` at line 1995) and restructured per tech-spec §2.3:

- stdio transport ONLY (HTTP/SSE transports are deferred to v2.0);
- async-first API: :meth:`McpClient.discover_tools` and
  :meth:`McpClient.call_tool` are coroutines;
- no ``nest_asyncio`` (banned, spike T0.1): sync entry points run the event
  loop in a fresh thread via :func:`_run_async_in_thread`, which also fixes
  the a1.py:434-435 bug where a task was created but never awaited;
- the tool registry is injected as a :class:`ToolRegistry` protocol instead
  of a hard dependency on a concrete registry class (a1.py:571 called
  ``ToolRegistry.register_tool`` directly).

Config format (YAML file or dict), compatible with
``tutorials/examples/add_mcp_server/mcp_config.yaml``::

    mcp_servers:
      pubmed:
        command: ["python", "-m", "some_mcp_server"]
        enabled: true
        env:
          API_TOKEN: "${API_TOKEN}"   # interpolated from the environment
        tools:                         # optional: manual tool list;
          - name: search_pubmed        # omitted => auto-discovery
            description: "Search PubMed"
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult

logger = logging.getLogger(__name__)


@runtime_checkable
class ToolRegistry(Protocol):
    """Minimal registry interface required by the MCP client.

    Decouples the client from any concrete registry implementation: any
    object with a compatible ``register_tool`` method can receive MCP tools.
    """

    def register_tool(self, name: str, fn: Callable[..., Any], description: str) -> None:
        """Register a callable tool under ``name``."""
        ...


@dataclass
class ToolInfo:
    """Metadata of a tool discovered on an MCP server."""

    name: str
    description: str
    input_schema: dict[str, Any]
    server_name: str


def _resolve_env_vars(env_vars: Mapping[str, Any]) -> dict[str, str]:
    """Interpolate ``${VAR}`` placeholders from the process environment."""
    resolved: dict[str, str] = {}
    for key, value in env_vars.items():
        if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
            resolved[key] = os.getenv(value[2:-1], "")
        else:
            resolved[key] = str(value)
    return resolved


def load_mcp_config(config: str | Path | Mapping[str, Any]) -> dict[str, Any]:
    """Normalize an MCP configuration from a YAML path or a mapping.

    Args:
        config: Path to a YAML file with an ``mcp_servers`` section, or a
            mapping with the same structure.

    Returns:
        Normalized configuration mapping with an ``mcp_servers`` key.

    Raises:
        FileNotFoundError: If a YAML path is given but the file does not exist.
        yaml.YAMLError: If the YAML file is malformed.
        TypeError: If the YAML top level is not a mapping.

    """
    if isinstance(config, Mapping):
        return dict(config)

    path = Path(config)
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise FileNotFoundError(f"MCP config file not found: {path}") from None
    try:
        loaded = yaml.safe_load(content)
    except yaml.YAMLError as e:
        raise yaml.YAMLError(f"Invalid YAML in MCP config: {e}") from e
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise TypeError(f"MCP config must be a mapping, got {type(loaded).__name__}: {path}")
    return loaded


def _server_params(server_name: str, server_cfg: Mapping[str, Any]) -> StdioServerParameters:
    """Build stdio server parameters from one server config entry."""
    cmd_list = server_cfg.get("command")
    if not cmd_list or not isinstance(cmd_list, list):
        raise ValueError(f"Invalid command configuration for MCP server '{server_name}'")
    cmd, *args = cmd_list
    env = _resolve_env_vars(server_cfg.get("env") or {})
    return StdioServerParameters(command=cmd, args=args, env=env or None)


#: A hung MCP server (accepted stdin, never answers) must not wedge the
#: caller: every request and the sync bridge are bounded by this default.
_DEFAULT_CALL_TIMEOUT_SECONDS = 60.0

#: Tool results longer than this are truncated before entering an LLM prompt.
_MAX_RESULT_CHARS = 200_000


def _extract_tool_result(result: CallToolResult) -> Any:
    """Extract a python value from an MCP ``CallToolResult``."""
    if result.is_error:
        texts = [getattr(item, "text", "") for item in result.content]
        raise RuntimeError("MCP tool error: " + "\n".join(t for t in texts if t))
    structured = result.structured_content
    if structured is not None:
        return structured
    parts = [getattr(item, "text", "") for item in result.content]
    parts = [p for p in parts if p]
    joined = "\n".join(parts) if parts else None
    if joined is not None and len(joined) > _MAX_RESULT_CHARS:
        return joined[:_MAX_RESULT_CHARS] + "\n[result truncated]"
    return joined


#: Upper bound on waiting for transport threads (anyio reader threads, MCP
#: server subprocess pumps) to finish their teardown after the coroutine
#: completes. Teardown normally takes milliseconds; the bound only guards
#: against a wedged transport hanging the sync caller forever.
_TRANSPORT_TEARDOWN_TIMEOUT_SECONDS = 5.0


def _join_transport_threads(threads_before: set[threading.Thread]) -> None:
    """Join the threads spawned while the coroutine was running.

    ``asyncio.run`` returns as soon as the coroutine completes, but stdio
    transport teardown (anyio reader threads pumping the MCP server's
    stdout/stderr, subprocess reaping) finishes asynchronously. Joining the
    newly spawned threads — bounded by
    ``_TRANSPORT_TEARDOWN_TIMEOUT_SECONDS`` — guarantees deterministic
    cleanup before the sync caller resumes, so no transport thread outlives
    the call and no teardown warning escalates into the caller's context.

    Args:
        threads_before: Thread snapshot taken before the coroutine ran.

    """
    deadline = time.monotonic() + _TRANSPORT_TEARDOWN_TIMEOUT_SECONDS
    for thread in threading.enumerate():
        if thread is threading.current_thread() or thread in threads_before:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        thread.join(remaining)


def _run_async_in_thread(
    coro: Coroutine[Any, Any, Any], timeout_s: float = _DEFAULT_CALL_TIMEOUT_SECONDS
) -> Any:
    """Run ``coro`` to completion in a fresh thread with its own event loop.

    ``asyncio.run`` inside a live event loop requires ``nest_asyncio``, which
    is banned in loom (spike T0.1). A fresh thread has no running loop, so
    plain ``asyncio.run`` works there. Unlike a1.py:434-435 (where a task was
    created but never awaited, losing the result) the coroutine is always
    awaited and its result — or exception — is propagated to the caller.

    After the coroutine completes, the threads spawned by the transport
    during the run are joined (see :func:`_join_transport_threads`) so the
    stdio teardown is deterministic before this function returns.

    Args:
        coro: Coroutine to execute.

    Returns:
        The coroutine's result.

    Raises:
        Exception: Whatever the coroutine raised (re-raised on the calling
            thread).

    """
    outcome: dict[str, Any] = {}

    def _runner() -> None:
        threads_before = set(threading.enumerate())
        try:
            outcome["result"] = asyncio.run(coro)
        except Exception as e:
            outcome["error"] = e
        _join_transport_threads(threads_before)

    # Daemon: a wedged server leaves the worker behind without blocking exit.
    thread = threading.Thread(target=_runner, name="loom-mcp-async-run", daemon=True)
    thread.start()
    thread.join(timeout_s)
    if thread.is_alive():
        raise TimeoutError(f"MCP call did not finish within {timeout_s}s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("result")


class McpClient:
    """Async-first MCP client over the stdio transport.

    Each tool call opens a fresh stdio connection to the server (stateless,
    same semantics as a1.py:415-444). Sync counterparts (``*_sync``) are
    provided for sync graph nodes; they run the event loop in a fresh thread
    and never require ``nest_asyncio``.

    Args:
        config: MCP configuration — a YAML file path or a mapping with an
            ``mcp_servers`` section (see module docstring).

    Raises:
        FileNotFoundError: If a YAML path is given but the file does not exist.
        yaml.YAMLError: If the YAML file is malformed.
        ValueError: If the config structure is invalid.

    """

    def __init__(
        self,
        config: str | Path | Mapping[str, Any] | None = None,
        timeout_s: float = _DEFAULT_CALL_TIMEOUT_SECONDS,
    ) -> None:
        self.timeout_s = timeout_s
        normalized = load_mcp_config(config or {})
        self._servers: dict[str, StdioServerParameters] = {}
        self._manual_tools: dict[str, list[dict[str, Any]]] = {}
        for server_name, server_cfg in (normalized.get("mcp_servers") or {}).items():
            if not server_cfg.get("enabled", True):
                continue
            self._servers[server_name] = _server_params(server_name, server_cfg)
            self._manual_tools[server_name] = server_cfg.get("tools") or []

    @property
    def server_names(self) -> list[str]:
        """Names of enabled MCP servers."""
        return list(self._servers)

    def server_params(self, server_name: str) -> StdioServerParameters:
        """Stdio parameters of an enabled server.

        Raises:
            KeyError: If the server is not configured or is disabled.

        """
        return self._servers[server_name]

    # --- async API ---------------------------------------------------------

    async def _list_tools(self, params: StdioServerParameters) -> list[ToolInfo]:
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await asyncio.wait_for(session.initialize(), self.timeout_s)
            tools_result = await asyncio.wait_for(session.list_tools(), self.timeout_s)
            tools = tools_result.tools
            return [
                ToolInfo(
                    name=tool.name,
                    description=tool.description or "",
                    input_schema=tool.input_schema or {},
                    server_name="",
                )
                for tool in tools
                if getattr(tool, "name", None)
            ]

    async def discover_tools(self, server_name: str | None = None) -> dict[str, list[ToolInfo]]:
        """Discover tools on one or all configured MCP servers.

        Args:
            server_name: Discover only on this server; ``None`` — on all.

        Returns:
            Mapping ``server name -> list of :class:`ToolInfo```. Servers
            where discovery fails are omitted.

        """
        names = [server_name] if server_name is not None else list(self._servers)
        discovered: dict[str, list[ToolInfo]] = {}
        for name in names:
            params = self._servers.get(name)
            if params is None:
                continue
            try:
                tools = await self._list_tools(params)
            except Exception as exc:
                logger.warning("MCP discovery failed for %s: %s", name, exc)
                continue
            discovered[name] = [
                ToolInfo(
                    name=t.name,
                    description=t.description,
                    input_schema=t.input_schema,
                    server_name=name,
                )
                for t in tools
            ]
        return discovered

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        """Call a tool on an MCP server over a fresh stdio connection.

        Args:
            server_name: Server name from the config.
            tool_name: Tool name as exposed by the server.
            arguments: Tool arguments.

        Returns:
            The tool result: structured content if the server provides it,
            otherwise the joined text content.

        Raises:
            KeyError: If the server is not configured or is disabled.
            RuntimeError: If the tool call fails on the server side.

        """
        params = self._servers[server_name]
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await asyncio.wait_for(session.initialize(), self.timeout_s)
            result = await asyncio.wait_for(
                session.call_tool(tool_name, arguments or {}), self.timeout_s
            )
            return _extract_tool_result(result)

    async def register_tools(
        self,
        registry: ToolRegistry,
        server_name: str | None = None,
    ) -> list[str]:
        """Discover tools and register async wrappers in ``registry``.

        For servers with a manual ``tools`` list in the config, the listed
        names/descriptions are used; otherwise tools are auto-discovered.

        Args:
            registry: Any object satisfying :class:`ToolRegistry`.
            server_name: Register tools of this server only; ``None`` — all.

        Returns:
            Names of the registered tools.

        """
        names = [server_name] if server_name is not None else list(self._servers)
        registered: list[str] = []
        for name in names:
            if name not in self._servers:
                continue
            manual = self._manual_tools.get(name) or []
            if manual:
                tool_specs = []
                for entry in manual:
                    tool_name = entry.get("name")
                    if not tool_name:
                        continue
                    tool_specs.append(
                        ToolInfo(
                            name=tool_name,
                            description=entry.get("description") or f"MCP tool: {tool_name}",
                            input_schema={"properties": entry.get("parameters") or {}},
                            server_name=name,
                        )
                    )
            else:
                tool_specs = (await self.discover_tools(name)).get(name, [])

            for spec in tool_specs:
                wrapper = self._make_async_wrapper(name, spec.name)
                registry.register_tool(name=spec.name, fn=wrapper, description=spec.description)
                registered.append(spec.name)
        return registered

    def _make_async_wrapper(
        self, server_name: str, tool_name: str
    ) -> Callable[..., Coroutine[Any, Any, Any]]:
        """Create an async wrapper calling the MCP tool with keyword args."""

        async def tool_wrapper(**kwargs: Any) -> Any:
            return await self.call_tool(server_name, tool_name, kwargs)

        tool_wrapper.__name__ = tool_name
        return tool_wrapper

    # --- sync API (fresh thread, no nest_asyncio) --------------------------

    def discover_tools_sync(self, server_name: str | None = None) -> dict[str, list[ToolInfo]]:
        """Sync counterpart of :meth:`discover_tools`."""
        return _run_async_in_thread(self.discover_tools(server_name), self.timeout_s)

    def call_tool_sync(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        """Sync counterpart of :meth:`call_tool`.

        Safe to call from a sync context even inside a live event loop
        (the loop runs in a separate thread).
        """
        return _run_async_in_thread(
            self.call_tool(server_name, tool_name, arguments), self.timeout_s
        )

    def register_tools_sync(
        self,
        registry: ToolRegistry,
        server_name: str | None = None,
    ) -> list[str]:
        """Sync counterpart of :meth:`register_tools`."""
        return _run_async_in_thread(self.register_tools(registry, server_name), self.timeout_s)


def create_mcp_server(tools: Mapping[str, Callable[..., Any]], name: str = "loom-tools") -> Any:
    """Create an MCP server exposing plain python functions as MCP tools.

    Ported from a1.py:1995-2059 (``create_mcp_server``): unlike the Biomni
    version, tools are passed directly as callables instead of being resolved
    through ``module2api`` schemas. Run the returned server with
    ``server.run()`` (stdio by default — the only transport loom supports).

    Args:
        tools: Mapping ``tool name -> callable``. Type hints of the callable
            are used to build the tool's input schema.
        name: Server name.

    Returns:
        An ``MCPServer`` instance (mcp >= 2 renamed FastMCP to MCPServer).

    """
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer(name=name)
    for tool_name, fn in tools.items():
        mcp.tool(name=tool_name)(fn)
    return mcp
