"""Tests for loom.mcp.client (tech-spec §2.3, step 6).

The MCP server under test is created in-process with ``create_mcp_server``
and executed as a subprocess over the stdio transport — the only transport
loom supports. Sync wrappers are exercised from a sync pytest context and
from inside a live event loop (the a1.py:434-435 bug scenario) without
``nest_asyncio``.
"""

import asyncio
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from loom.mcp.client import McpClient, ToolRegistry, create_mcp_server, load_mcp_config

PROJECT_ROOT = Path(__file__).resolve().parents[1]

SERVER_SCRIPT = f'''
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})

from loom.mcp.client import create_mcp_server


def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


def echo(text: str) -> str:
    """Return the text in upper case."""
    return text.upper()


create_mcp_server({{"add": add, "echo": echo}}, name="loom-test-tools").run()
'''


class FakeRegistry:
    """Minimal ToolRegistry stand-in recording register_tool calls."""

    def __init__(self) -> None:
        self.tools: dict[str, tuple] = {}

    def register_tool(self, name: str, fn, description: str) -> None:
        self.tools[name] = (fn, description)


@pytest.fixture
def server_config(tmp_path):
    """Config dict pointing at a test MCP server run over stdio."""
    script = tmp_path / "loom_test_mcp_server.py"
    script.write_text(SERVER_SCRIPT, encoding="utf-8")
    return {
        "mcp_servers": {
            "test": {
                "command": [sys.executable, str(script)],
                "enabled": True,
            }
        }
    }


# --- config handling --------------------------------------------------------


def test_load_mcp_config_from_yaml_file(tmp_path):
    yaml_file = tmp_path / "mcp.yaml"
    yaml_file.write_text(
        "mcp_servers:\n  test:\n    command: [echo, hi]\n    enabled: true\n",
        encoding="utf-8",
    )
    config = load_mcp_config(yaml_file)
    assert config["mcp_servers"]["test"]["command"] == ["echo", "hi"]


def test_disabled_server_is_skipped():
    config = {"mcp_servers": {"off": {"command": ["true"], "enabled": False}}}
    client = McpClient(config)
    assert client.server_names == []


def test_env_interpolation(monkeypatch):
    monkeypatch.setenv("LOOM_TEST_TOKEN", "secret-token")
    config = {"mcp_servers": {"s": {"command": ["true"], "env": {"TOKEN": "${LOOM_TEST_TOKEN}"}}}}
    client = McpClient(config)
    assert client.server_params("s").env["TOKEN"] == "secret-token"


def test_invalid_command_raises():
    config = {"mcp_servers": {"bad": {"command": "not-a-list"}}}
    with pytest.raises(ValueError, match="Invalid command configuration"):
        McpClient(config)


# --- registry protocol ------------------------------------------------------


def test_fake_registry_satisfies_protocol():
    assert isinstance(FakeRegistry(), ToolRegistry)


# --- async API over stdio ---------------------------------------------------


@pytest.mark.asyncio
async def test_discover_tools_over_stdio(server_config):
    client = McpClient(server_config)
    discovered = await client.discover_tools("test")
    names = {tool.name for tool in discovered["test"]}
    assert {"add", "echo"} <= names


@pytest.mark.asyncio
async def test_discover_tools_warns_and_skips_on_failure(caplog):
    """An unreachable server is omitted and a warning is logged (T7.4a)."""
    config = {
        "mcp_servers": {
            "broken": {"command": ["no-such-binary-loom-t7"], "enabled": True},
        }
    }
    client = McpClient(config)
    with caplog.at_level(logging.WARNING, logger="loom.mcp.client"):
        discovered = await client.discover_tools("broken")
    assert discovered == {}
    assert any(
        "MCP discovery failed for broken" in record.getMessage() for record in caplog.records
    )


@pytest.mark.asyncio
async def test_call_tool_over_stdio(server_config):
    client = McpClient(server_config)
    result = await client.call_tool("test", "echo", {"text": "hello"})
    assert "HELLO" in str(result)


@pytest.mark.asyncio
async def test_register_tools_with_protocol_registry(server_config):
    registry = FakeRegistry()
    client = McpClient(server_config)
    registered = await client.register_tools(registry)
    assert set(registered) >= {"add", "echo"}
    fn, description = registry.tools["echo"]
    assert description
    result = await fn(text="abc")
    assert "ABC" in str(result)


@pytest.mark.asyncio
async def test_register_tools_uses_manual_tool_list(server_config):
    server_config["mcp_servers"]["test"]["tools"] = [
        {"name": "add", "description": "Manual add tool"}
    ]
    registry = FakeRegistry()
    client = McpClient(server_config)
    registered = await client.register_tools(registry)
    assert registered == ["add"]
    assert "Manual add tool" in registry.tools["add"][1]


# --- sync API (no nest_asyncio) ---------------------------------------------


def test_sync_call_tool_from_sync_context(server_config):
    """Sync wrapper works from a plain sync context (no running loop)."""
    client = McpClient(server_config)
    result = client.call_tool_sync("test", "echo", {"text": "hello"})
    assert "HELLO" in str(result)


@pytest.mark.asyncio
async def test_sync_call_tool_inside_running_loop(server_config):
    """a1.py:434-435 bug scenario: sync call inside a live event loop.

    In Biomni this returned an un-awaited task (result lost); in loom the
    loop runs in a fresh thread and the result is returned synchronously.
    """
    client = McpClient(server_config)
    result = client.call_tool_sync("test", "echo", {"text": "hello"})
    assert "HELLO" in str(result)


def test_sync_discover_and_register(server_config):
    client = McpClient(server_config)
    discovered = client.discover_tools_sync("test")
    assert {"add", "echo"} <= {tool.name for tool in discovered["test"]}

    registry = FakeRegistry()
    registered = client.register_tools_sync(registry)
    assert set(registered) >= {"add", "echo"}


def test_sync_call_tool_threads_return_to_baseline(server_config):
    """The persistent session releases its threads on close().

    A sync call no longer tears the transport down per call (that was the
    cold start the pool removed); the contract is that close() returns the
    process to its baseline thread count.
    """
    client = McpClient(server_config)
    baseline = threading.active_count()

    result = client.call_tool_sync("test", "echo", {"text": "hello"})
    assert "HELLO" in str(result)

    discovered = client.discover_tools_sync("test")
    assert {"add", "echo"} <= {tool.name for tool in discovered["test"]}

    client.close()

    # Allow the loop thread to finish after close() stopped it.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and threading.active_count() > baseline:
        time.sleep(0.05)
    assert threading.active_count() <= baseline


def test_sync_call_tool_no_resource_warning_escalation(server_config, tmp_path):
    """A sync MCP session under ``-W error::ResourceWarning`` exits cleanly.

    The persistent session must be closed explicitly: close() tears the
    stdio transport down deterministically, so no unclosed stream/pipe
    ResourceWarning is raised at exit (escalated to an error by ``-W``).
    """
    checker = tmp_path / "loom_check_resource_warning.py"
    checker.write_text(
        f"""
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})

from loom.mcp.client import McpClient

config = {{"mcp_servers": {{"test": {{"command": {server_config["mcp_servers"]["test"]["command"]!r}, "enabled": True}}}}}}
client = McpClient(config)
result = client.call_tool_sync("test", "echo", {{"text": "hello"}})
assert "HELLO" in str(result)
discovered = client.discover_tools_sync("test")
assert {{"add", "echo"}} <= {{tool.name for tool in discovered["test"]}}
client.close()
print("OK")
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error::ResourceWarning", str(checker)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "OK" in proc.stdout


# --- create_mcp_server ------------------------------------------------------


def test_create_mcp_server_returns_server_with_tools():
    def add(a: int, b: int) -> int:
        """Add two integers."""
        return a + b

    server = create_mcp_server({"add": add}, name="unit-test")
    tools = asyncio.run(server.list_tools())
    assert [tool.name for tool in tools] == ["add"]


def test_sync_calls_reuse_one_persistent_session(server_config):
    """Two calls share one live server session: no spawn per call."""
    client = McpClient(server_config)
    try:
        assert client.open_sessions == ()

        client.call_tool_sync("test", "echo", {"text": "one"})
        client.call_tool_sync("test", "echo", {"text": "two"})

        # One session, not two: the second call reused it.
        assert client.open_sessions == ("test",)
    finally:
        client.close()

    assert client.open_sessions == ()


def test_close_is_idempotent(server_config):
    client = McpClient(server_config)
    client.call_tool_sync("test", "echo", {"text": "x"})

    client.close()
    client.close()

    assert client.open_sessions == ()


def test_close_actually_closes_the_event_loop(server_config):
    """Stopping a loop is not closing it: the selector and self-pipe leak."""
    client = McpClient(server_config)
    client.call_tool_sync("test", "echo", {"text": "x"})
    pool = client._pool
    assert pool is not None
    loop = pool._loop
    assert loop is not None

    client.close()

    assert loop.is_closed()


def test_the_client_is_a_context_manager(server_config):
    with McpClient(server_config) as client:
        result = client.call_tool_sync("test", "echo", {"text": "hello"})
        assert "HELLO" in str(result)
        assert client.open_sessions == ("test",)

    assert client.open_sessions == ()


def test_reset_drops_a_dead_session_so_the_next_call_reconnects(server_config):
    """A killed server must not become a permanent outage."""
    client = McpClient(server_config)
    try:
        client.call_tool_sync("test", "echo", {"text": "one"})
        pool = client._pool
        assert pool is not None

        pool.reset("test")

        assert client.open_sessions == ()
        assert "TWO" in str(client.call_tool_sync("test", "echo", {"text": "two"}))
        assert client.open_sessions == ("test",)
    finally:
        client.close()


def test_the_two_registration_paths_install_matching_wrapper_shapes(server_config):
    """Each entry point installs wrappers it can actually call."""
    import inspect

    sync_registry = FakeRegistry()
    McpClient(server_config).register_tools_sync(sync_registry)
    assert not inspect.iscoroutinefunction(sync_registry.tools["echo"][0])

    async_registry = FakeRegistry()
    asyncio.run(McpClient(server_config).register_tools(async_registry))
    assert inspect.iscoroutinefunction(async_registry.tools["echo"][0])
