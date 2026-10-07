# loom.mcp — NOT wired into the graph

**Status: isolated, unplugged.** `loom.mcp` is *not* imported anywhere in the
execution path (`loom/core/`, `loom/server/`, `loom/app/`) and must stay that
way until v2.0. A CI guard (`ci/check_mcp_isolation.py`, wired into
`ci/regression.yml`) fails the build if any of those packages imports
`loom.mcp`.

## Why it is isolated

- **v2.0 lab equipment.** MCP integration is planned for the v2.0
  "lab equipment" milestone (tech-spec §2.3): letting loom call instruments
  and external tool servers over MCP. It is not part of the v1.0 scope and
  must not become a dependency of the core execution path.
- **stdio only.** The client speaks the MCP protocol over stdio — no network
  transports (SSE/HTTP) are implemented or planned for v1.x.
- **Not an agent tool-calling layer.** Do not use `loom.mcp` as a framework
  for LLM tool-calling inside the graph. Loom's plan/interpret steps are
  LLM-driven with strict JSON contracts; MCP is strictly an *external
  equipment* boundary, not an internal orchestration mechanism.

## The `create_mcp_server` export use case

`loom.mcp` exports `create_mcp_server`, which exposes loom's pipeline
tooling (registry lookups, run status, etc.) as an MCP server over stdio so
that external MCP hosts — Cursor, Claude Desktop — can drive loom as a set
of tools. That is the only supported entry point for this package:

```python
from loom.mcp import create_mcp_server

server = create_mcp_server()  # stdio server for Cursor / Claude Desktop
```

Everything else in `loom.mcp` (`McpClient`, `ToolRegistry`, `load_mcp_config`)
serves that same external-integration use case and is exercised only by its
own tests (`tests/test_mcp_client.py`).
