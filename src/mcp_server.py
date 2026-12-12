#!/usr/bin/env python3
"""
MCP Server for the Causal Memory Core
Exposes memory.add_event and memory.query tools via the Model Context Protocol
Supports dual transports: stdio for local usage and Starlette/uvicorn SSE for cloud deployments (Railway, etc.).
"""

import asyncio
import logging
import os
from typing import Optional

# MCP SDK imports
from mcp.server.models import InitializationOptions
import mcp.types as types
from mcp.server import NotificationOptions, Server
from mcp.server.stdio import stdio_server

try:
    from mcp.server.sse import SseServerTransport
    from starlette.applications import Starlette
    from starlette.responses import Response
    from starlette.requests import Request
    import uvicorn
except ImportError:  # pragma: no cover - optional SSE deps
    SseServerTransport = None  # type: ignore[assignment,misc]
    Starlette = None  # type: ignore[assignment,misc]
    Response = None  # type: ignore[assignment,misc]
    Request = None  # type: ignore[assignment,misc]
    Route = None
    uvicorn = None  # type: ignore[assignment]

from causal_memory_core import CausalMemoryCore
from config import Config

try:
    from cmc_auth import CURRENT_PRINCIPAL, TOOL_ROLES
except ImportError:  # pragma: no cover
    from src.cmc_auth import CURRENT_PRINCIPAL, TOOL_ROLES

# When served over HTTP (cmc_server), every tool call must carry an
# authenticated principal. stdio (local, single-user) leaves this False.
REQUIRE_AUTH = False


def _principal():
    """Authenticated agent for the current call (contextvar, then request scope)."""
    agent = CURRENT_PRINCIPAL.get()
    if agent is not None:
        return agent
    try:
        req = server.request_context.request
        if req is not None:
            return req.scope.get("state", {}).get("cmc_agent")
    except Exception:
        pass
    return None

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("causal-memory-mcp")

# Create server instance
server = Server(Config.MCP_SERVER_NAME, version=Config.MCP_SERVER_VERSION)

# Global memory core instance
memory_core = None

# Involuntary Memory Protocol - System Prompt Injection
MEMORY_MANDATE = """
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🧠 INVOLUNTARY MEMORY PROTOCOL ACTIVE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
You are bound by the Involuntary Memory Protocol:

1. CONTEXT BEFORE THOUGHT: Query memory before formulating responses
2. RECORD EVERY ACTION: Log significant actions after completion
3. NEVER OPERATE BLIND: If memory unavailable, notify user

Use add_event() after actions. Use query() before responding to complex requests.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

@server.list_tools()
async def handle_list_tools() -> list[types.Tool]:
    """List the tools the caller is allowed to use."""
    tools = _all_tools()
    if not REQUIRE_AUTH:
        return tools
    agent = _principal()
    if agent is None:
        return []
    return [t for t in tools if agent.can(TOOL_ROLES.get(t.name, "admin"))]


def _all_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="add_event",
            description="[INVOLUNTARY MEMORY PROTOCOL] Add a new event to the causal memory system. You MUST call this after completing any significant action. The system will automatically determine causal relationships with previous events using semantic similarity and LLM reasoning, creating links that enable narrative chain reconstruction.",
            inputSchema={
                "type": "object",
                "properties": {
                    "effect": {
                        "type": "string",
                        "description": "Description of the event that occurred (the effect). Should be a clear, concise statement from the agent's perspective. The system will analyze this against recent events to detect causal relationships."
                    },
                    "idempotency_key": {
                        "type": "string",
                        "description": "Optional. Reuse the same key when retrying so the event is stored only once."
                    }
                },
                "required": ["effect"]
            }
        ),
        types.Tool(
            name="query",
            description="[INVOLUNTARY MEMORY PROTOCOL] Query the causal memory for context. You MUST call this before formulating responses to complex requests. Returns the complete causal narrative leading to relevant events.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The query to search for in memory. Can be a question, topic, or description of an event. The system will return the complete causal narrative leading to the most relevant event."
                    }
                },
                "required": ["query"]
            }
        ),
        types.Tool(
            name="run_memory_maintenance",
            description="Trigger a memory maintenance sweep. Applies vitality decay to all live events, archives events below the vitality threshold, and returns memory health statistics.",
            inputSchema={
                "type": "object",
                "properties": {},
                "required": []
            }
        ),
        types.Tool(
            name="query_as_ref",
            description="Query the causal memory and return the result wrapped as a vcL2L CONTEXT_REF ref dict suitable for embedding in a vcL2L chain. Returns an error dict if no relevant context is found.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The query to search for in memory."
                    },
                    "ref_id": {
                        "type": "string",
                        "description": "Identifier for the ref dict (default: CR-001).",
                        "default": "CR-001"
                    }
                },
                "required": ["query"]
            }
        ),
        types.Tool(
            name="add_event_chain",
            description="Accept a vcL2L wire-format chain dict, extract the key learning step from the REASONING_TRACE frame, and store it as a causal memory event.",
            inputSchema={
                "type": "object",
                "properties": {
                    "chain": {
                        "type": "object",
                        "description": "A vcL2L wire-format chain dict with a 'frames' key."
                    }
                },
                "required": ["chain"]
            }
        ),
    ]

@server.call_tool()
async def handle_call_tool(name: str, arguments: Optional[dict]) -> list[types.TextContent]:
    """Handle tool calls"""
    global memory_core
    
    # Initialize memory core if not already done
    if memory_core is None:
        try:
            memory_core = CausalMemoryCore()
            logger.info("Causal Memory Core initialized successfully")
        except Exception as e:
            logger.error(f"Error initializing Causal Memory Core: {e}")
            return [types.TextContent(
                type="text",
                text=f"Error initializing Causal Memory Core: {str(e)}"
            )]
    
    if arguments is None:
        arguments = {}

    if REQUIRE_AUTH:
        agent = _principal()
        required = TOOL_ROLES.get(name, "admin")
        if agent is None:
            return [types.TextContent(type="text", text="Error: unauthorized (no valid CMC token)")]
        if not agent.can(required):
            return [types.TextContent(
                type="text",
                text=f"Error: forbidden — agent '{agent.name}' has role '{agent.role}', tool '{name}' needs '{required}'",
            )]
    
    try:
        if name == "add_event":
            effect = arguments.get("effect")
            if not effect:
                return [types.TextContent(
                    type="text",
                    text="Error: 'effect' parameter is required"
                )]
            
            idem = arguments.get("idempotency_key")
            if idem:
                stored = memory_core.add_event_once(effect, idem)
            else:
                memory_core.add_event(effect)
                stored = True
            if not stored:
                return [types.TextContent(
                    type="text",
                    text=f"✓ Duplicate ignored (idempotency_key already used): {effect}",
                )]
            logger.info("Added event to memory (%d chars)", len(effect))
            return [types.TextContent(
                type="text",
                text=f"✓ Event logged to Causal Memory: {effect}\n\n[Remember: Query memory before your next complex response]"
            )]
            
        elif name == "query":
            query = arguments.get("query")
            if not query:
                return [types.TextContent(
                    type="text",
                    text="Error: 'query' parameter is required"
                )]
            
            context = memory_core.get_context(query)
            logger.info(f"Retrieved context for query: {query}")
            
            # Inject memory mandate reminder with context
            response_with_mandate = f"{context}\n\n{MEMORY_MANDATE}"
            
            return [types.TextContent(
                type="text",
                text=response_with_mandate
            )]
            
        elif name == "run_memory_maintenance":
            result = memory_core.run_maintenance_sweep()
            return [types.TextContent(
                type="text",
                text=(
                    f"Memory maintenance complete.\n"
                    f"Scanned: {result['scanned']} events\n"
                    f"Updated: {result['updated']} events\n"
                    f"Archived: {result['archived']} events\n"
                    f"Live count: {result['live_count']}\n"
                    f"Vitality — min: {result['vitality_min']}, "
                    f"max: {result['vitality_max']}, "
                    f"mean: {result['vitality_mean']}"
                )
            )]

        elif name == "query_as_ref":
            import json as _json
            query = arguments.get("query")
            if not query:
                return [types.TextContent(
                    type="text",
                    text="Error: 'query' parameter is required"
                )]
            ref_id = arguments.get("ref_id", "CR-001")
            result = memory_core.query_as_ref(query, ref_id)
            logger.info(f"query_as_ref: {result}")
            return [types.TextContent(
                type="text",
                text=_json.dumps(result, default=str)
            )]

        elif name == "add_event_chain":
            import json as _json
            chain_wire = arguments.get("chain")
            if chain_wire is None:
                return [types.TextContent(
                    type="text",
                    text="Error: 'chain' parameter is required"
                )]
            result = memory_core.add_event_chain(chain_wire)
            logger.info(f"add_event_chain: {result}")
            return [types.TextContent(
                type="text",
                text=_json.dumps(result, default=str)
            )]

        else:
            return [types.TextContent(
                type="text",
                text=f"Unknown tool: {name}"
            )]
            
    except Exception as e:
        logger.error(f"Error executing {name}: {e}")
        return [types.TextContent(
            type="text",
            text=f"Error executing {name}: {str(e)}"
        )]

def _build_initialization_options() -> InitializationOptions:
    return InitializationOptions(
        server_name=Config.MCP_SERVER_NAME,
        server_version=Config.MCP_SERVER_VERSION,
        capabilities=server.get_capabilities(
            notification_options=NotificationOptions(),
            experimental_capabilities={},
        ),
    )


async def _run_stdio_server() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            _build_initialization_options(),
        )


async def _run_sse_server(port: str) -> None:
    if Starlette is None or SseServerTransport is None or uvicorn is None or Response is None or Request is None:
        raise RuntimeError("SSE deployment requires starlette+uvicorn+mcp.server.sse dependencies")

    app = Starlette(debug=False)
    sse = SseServerTransport("/messages")

    async def handle_sse(request: Request):
        async with sse.connect_sse(request.scope, request.receive, request._send) as streams:
            await server.run(
                streams[0],
                streams[1],
                _build_initialization_options(),
            )

    async def handle_messages(request: Request):
        await sse.handle_post_message(request.scope, request.receive, request._send)

    async def handle_health(request: Request) -> Response:
        return Response("Causal Memory Core MCP Active 🧠", media_type="text/plain")

    app.add_route("/sse", handle_sse, methods=["GET"])
    app.add_route("/messages", handle_messages, methods=["POST"])
    app.add_route("/", handle_health, methods=["GET"])
    app.add_route("/health", handle_health, methods=["GET"])

    config = uvicorn.Config(app, host="0.0.0.0", port=int(port), log_level="info")
    server_instance = uvicorn.Server(config)
    await server_instance.serve()


async def main():
    """Main entry point for the MCP server"""
    http_port = os.getenv("PORT")
    if http_port:
        if Starlette is None or uvicorn is None or SseServerTransport is None:
            logger.error(
                "PORT is set but SSE dependencies (starlette, uvicorn, mcp.server.sse) are missing."
            )
            raise RuntimeError("Missing SSE dependencies for cloud deployment")
        logger.info("Detected PORT=%s, starting SSE server", http_port)
        await _run_sse_server(http_port)
    else:
        logger.info("Starting stdio server (no PORT detected)")
        await _run_stdio_server()

if __name__ == "__main__":
    asyncio.run(main())
