"""MCP integration for loom (tech-spec §2.3): stdio-only client."""

from loom.mcp.client import McpClient, ToolInfo, ToolRegistry, create_mcp_server, load_mcp_config

__all__ = [
    "McpClient",
    "ToolInfo",
    "ToolRegistry",
    "create_mcp_server",
    "load_mcp_config",
]
