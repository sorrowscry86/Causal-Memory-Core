#!/bin/bash
# Unified server: REST + MCP (Streamable HTTP at /mcp, SSE at /sse), per-agent auth.
# SERVICE_TYPE is no longer needed; kept for backward compatibility.
exec python -m src.cmc_server
