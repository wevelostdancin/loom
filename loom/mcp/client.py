"""MCP client for loom: stdio-only transport, async-first API.

Ported from Biomni's ``agent/a1.py`` (``add_mcp`` at lines 350-588 and
``create_mcp_server`` at line 1995) and restructured per tech-spec §2.3:

- stdio transport ONLY (HTTP/SSE transports are deferred to v2.0);
- async-first API: :meth:`McpClient.discover_tools` and
  :meth:`McpClient.call_tool` are coroutines;
- no ``nest_asyncio`` (banned, spike T0.1): sync entry points own a
  background loop thread (see _SessionPool), which also fixes the
  a1.py:434-435 bug where a task was created but never awaited;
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
from collections.abc import Callable, Coroutine, Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import anyio
import yaml
from mcp import ClientSession, MCPError, StdioServerParameters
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


def _is_transport_failure(exc: BaseException) -> bool:
    """Whether the stdio transport died rather than the tool failing.

    A tool that fails on the server answers with an error result, not an
    exception, so an exception here means the channel itself is gone:
    retrying is safe and reconnecting is the only way out.
    """
    return isinstance(
        exc,
        (
            ConnectionError,
            BrokenPipeError,
            anyio.BrokenResourceError,
            anyio.ClosedResourceError,
            anyio.EndOfStream,
        ),
    ) or (isinstance(exc, MCPError) and "connection closed" in str(exc).lower())


class _SessionPool:
    """A background event loop that keeps one live session per MCP server.

    The old bridge ran asyncio.run in a fresh thread for every call: the server
    process was spawned, initialized and torn down each time, so a call cost
    1-3 s of cold start and the server forgot everything between two calls. The
    pool owns one loop thread for the client's lifetime and one ClientSession
    per server, opened on first use.
    """

    def __init__(self, servers: Mapping[str, StdioServerParameters], timeout_s: float) -> None:
        self._servers = dict(servers)
        self._timeout_s = timeout_s
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._sessions: dict[str, ClientSession] = {}
        self._stacks: dict[str, AsyncExitStack] = {}
        # One lock per server: a transport must be opened exactly once.
        self._open_locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()

    # -- lifecycle ------------------------------------------------------------

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """Start the loop thread once and return its loop."""
        with self._lock:
            if self._loop is not None and self._thread is not None and self._thread.is_alive():
                return self._loop
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def runner() -> None:
                asyncio.set_event_loop(loop)
                loop.call_soon(ready.set)
                loop.run_forever()

            thread = threading.Thread(target=runner, name="loom-mcp-loop", daemon=True)
            thread.start()
            ready.wait(timeout=self._timeout_s)
            self._loop = loop
            self._thread = thread
            return loop

    def _run(self, coro: Any, timeout: float | None = None) -> Any:
        """Run one coroutine on the pool loop and wait for its result."""
        loop = self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result(timeout if timeout is not None else self._timeout_s)

    def _session(self, server_name: str) -> ClientSession:
        """The live session of one server, opened on first use.

        Opening is serialized per server: without it two threads racing on the
        first call both spawn a transport, and the loser's AsyncExitStack is
        dropped on the floor — a live server process nobody can close.
        """
        with self._lock:
            session = self._sessions.get(server_name)
            if session is not None:
                return session
            open_lock = self._open_locks.setdefault(server_name, threading.Lock())
        with open_lock:
            # Another thread may have won the race while we waited for it.
            with self._lock:
                session = self._sessions.get(server_name)
                if session is not None:
                    return session
            params = self._servers[server_name]

            async def open_session() -> ClientSession:
                stack = AsyncExitStack()
                try:
                    reader, writer = await stack.enter_async_context(stdio_client(params))
                    session = await stack.enter_async_context(ClientSession(reader, writer))
                    await asyncio.wait_for(session.initialize(), self._timeout_s)
                except BaseException:
                    # AsyncExitStack is not a finalizer: a failed initialize
                    # would leave the server process running forever.
                    with suppress(Exception):
                        await stack.aclose()
                    raise
                with self._lock:
                    self._stacks[server_name] = stack
                    self._sessions[server_name] = session
                return session

            return self._run(open_session())

    def open_sessions(self) -> tuple[str, ...]:
        """Servers whose session is currently open (diagnostics)."""
        return tuple(sorted(self._sessions))

    # -- operations -----------------------------------------------------------

    def reset(self, server_name: str) -> None:
        """Drop one server's session so the next call reconnects.

        A killed server leaves a session that fails every call instantly, and
        keeping it would make the pool a permanent outage. Closing the stack
        reaps the transport; the next call opens a fresh one.
        """
        with self._lock:
            stack = self._stacks.pop(server_name, None)
            self._sessions.pop(server_name, None)
        if stack is None:
            return
        with suppress(Exception):
            self._run(stack.aclose())

    def _with_reconnect(self, server_name: str, operation: Any) -> Any:
        """Run one operation, reconnecting once when the transport is dead.

        Only a transport failure is retried: a tool that failed on the server
        answers normally, and re-running it could repeat a side effect.
        """
        session = self._session(server_name)
        try:
            return operation(session)
        except Exception as exc:
            if not _is_transport_failure(exc):
                raise
            logger.warning("MCP server %s: transport lost, reconnecting", server_name)
            self.reset(server_name)
            return operation(self._session(server_name))

    def list_tools(self, server_name: str) -> list[Any]:
        result = self._with_reconnect(
            server_name,
            lambda session: self._run(asyncio.wait_for(session.list_tools(), self._timeout_s)),
        )
        return list(result.tools)

    def call(self, server_name: str, tool_name: str, arguments: Mapping[str, Any]) -> Any:
        result = self._with_reconnect(
            server_name,
            lambda session: self._run(
                asyncio.wait_for(session.call_tool(tool_name, dict(arguments)), self._timeout_s)
            ),
        )
        return _extract_tool_result(result)

    def close(self) -> None:
        """Close every session and stop the loop thread (idempotent)."""
        loop, thread = self._loop, self._thread
        if loop is None or thread is None:
            return

        async def shutdown() -> None:
            for stack in list(self._stacks.values()):
                with suppress(Exception):
                    await stack.aclose()
            self._stacks.clear()
            self._sessions.clear()

        with suppress(Exception):
            asyncio.run_coroutine_threadsafe(shutdown(), loop).result(self._timeout_s)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=self._timeout_s)
        # Stopping a loop is not closing it: its self-pipe and selector stay
        # open, and every close/reuse cycle would leak one.
        with suppress(Exception):
            loop.close()
        with self._lock:
            self._loop = None
            self._thread = None


class McpClient:
    """Async-first MCP client over the stdio transport.

    The async API opens a fresh stdio connection per call (stateless, same
    semantics as a1.py:415-444). The sync API (``*_sync``) is the one agent
    tools use, and it keeps a persistent session per server on a background
    loop thread: a tool call is one round trip, not a process spawn, and the
    server keeps its state between calls. Call :meth:`close` to release them.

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
        # The persistent loop starts lazily, on the first sync call.
        self._pool: _SessionPool | None = None
        self._pool_lock = threading.Lock()
        normalized = load_mcp_config(config or {})
        self._servers: dict[str, StdioServerParameters] = {}
        self._manual_tools: dict[str, list[dict[str, Any]]] = {}
        for server_name, server_cfg in (normalized.get("mcp_servers") or {}).items():
            if not server_cfg.get("enabled", True):
                continue
            self._servers[server_name] = _server_params(server_name, server_cfg)
            self._manual_tools[server_name] = server_cfg.get("tools") or []

    @property
    def open_sessions(self) -> tuple[str, ...]:
        """Servers whose persistent session is open (diagnostics)."""
        pool = self._pool
        return pool.open_sessions() if pool is not None else ()

    def close(self) -> None:
        """Close the persistent sessions and stop the loop thread (idempotent)."""
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.close()

    def __enter__(self) -> McpClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __del__(self) -> None:  # pragma: no cover - defensive finalizer
        # The persistent loop is a daemon thread: without this, a caller that
        # forgets close() leaves the server subprocesses behind until exit.
        with suppress(Exception):
            self.close()

    def _sessions(self) -> _SessionPool:
        """The persistent pool, created on first use."""
        with self._pool_lock:
            if self._pool is None:
                self._pool = _SessionPool(self._servers, self.timeout_s)
            return self._pool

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
        """Sync counterpart of :meth:`discover_tools`, on the persistent session."""
        pool = self._sessions()
        names = [server_name] if server_name is not None else list(self._servers)
        discovered: dict[str, list[ToolInfo]] = {}
        for name in names:
            if name not in self._servers:
                continue
            try:
                tools = pool.list_tools(name)
            except Exception as exc:
                logger.warning("MCP discovery failed for %s: %s", name, exc)
                continue
            discovered[name] = [
                ToolInfo(
                    name=str(getattr(tool, "name", "")),
                    description=str(getattr(tool, "description", "") or ""),
                    input_schema=dict(getattr(tool, "input_schema", None) or {}),
                    server_name=name,
                )
                for tool in tools
                if getattr(tool, "name", None)
            ]
        return discovered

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
        return self._sessions().call(server_name, tool_name, arguments or {})

    def register_tools_sync(
        self,
        registry: ToolRegistry,
        server_name: str | None = None,
    ) -> list[str]:
        """Sync counterpart of :meth:`register_tools`, on the persistent session."""
        names = [server_name] if server_name is not None else list(self._servers)
        registered: list[str] = []
        for name in names:
            if name not in self._servers:
                continue
            manual = self._manual_tools.get(name) or []
            if manual:
                specs = [
                    ToolInfo(
                        name=str(entry.get("name")),
                        description=str(entry.get("description") or f"MCP tool: {entry['name']}"),
                        input_schema={"properties": entry.get("parameters") or {}},
                        server_name=name,
                    )
                    for entry in manual
                    if entry.get("name")
                ]
            else:
                specs = self.discover_tools_sync(name).get(name, [])
            for spec in specs:
                # The wrapper is sync too: a sync registry never awaits.
                wrapper = self._make_sync_wrapper(name, spec.name)
                registry.register_tool(name=spec.name, fn=wrapper, description=spec.description)
                registered.append(spec.name)
        return registered

    def _make_sync_wrapper(self, server_name: str, tool_name: str) -> Callable[..., Any]:
        """Create a sync wrapper calling the MCP tool with keyword args."""

        def tool_wrapper(**kwargs: Any) -> Any:
            return self.call_tool_sync(server_name, tool_name, kwargs)

        tool_wrapper.__name__ = tool_name
        return tool_wrapper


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
