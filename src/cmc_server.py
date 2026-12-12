"""Unified, authenticated HTTP server for the hosted Causal Memory Core.

One process, one DuckDB file, every transport:

* ``/mcp``                 MCP Streamable HTTP (modern clients)
* ``/sse`` + ``/messages/``  MCP legacy SSE (older clients)
* ``/events``, ``/query``, ``/query_as_ref``, ``/event_chain``,
  ``/maintenance``, ``/stats``, ``/whoami``   REST
* ``/health``              public liveness/readiness (no secrets)

Every route except ``/`` and ``/health`` needs a per-agent token (see
``cmc_auth``). With no tokens configured the server fails closed.

Run: ``python -m src.cmc_server`` (honours ``PORT``/``HOST``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import time
from collections import defaultdict, deque
from typing import Optional

_SRC = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_SRC)
for _p in (_SRC, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# The hosted server degrades to heuristic linking instead of refusing to boot
# when no LLM key is present; /health reports the mode explicitly.
os.environ.setdefault("CMC_LLM_OPTIONAL", "true")

import uvicorn  # noqa: E402
from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

import mcp_server  # noqa: E402
from causal_memory_core import CURRENT_AGENT, VCL2L_MODE, CausalMemoryCore  # noqa: E402
from cmc_auth import (  # noqa: E402
    CURRENT_PRINCIPAL,
    Agent,
    Authenticator,
    KeyRegistryError,
    extract_token,
)
from config import Config  # noqa: E402

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("cmc-server")

VERSION = Config.MCP_SERVER_VERSION
PUBLIC_PATHS = {"/", "/health"}
MCP_PATHS = ("/mcp", "/sse", "/messages")


class _State:
    core: Optional[CausalMemoryCore] = None
    auth: Optional[Authenticator] = None
    auth_error: Optional[str] = None
    started_at: float = time.time()
    last_maintenance: Optional[dict] = None
    last_maintenance_at: Optional[float] = None
    last_maintenance_error: Optional[str] = None


STATE = _State()


# --------------------------------------------------------------------------
# Rate limiting (per agent; Railway's proxy hides client IPs)
# --------------------------------------------------------------------------
class _RateLimiter:
    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        if self.per_minute <= 0:
            return True
        now = time.monotonic()
        q = self._hits[key]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= self.per_minute:
            return False
        q.append(now)
        return True


RATE = _RateLimiter(int(os.getenv("CMC_RATE_LIMIT_PER_MIN", "300")))


def _load_auth() -> None:
    try:
        STATE.auth = Authenticator.from_env()
        STATE.auth_error = None
        if not STATE.auth.configured:
            STATE.auth_error = "no agent keys configured (set CMC_AGENT_KEYS)"
            logger.error("AUTH NOT CONFIGURED: all protected routes will return 503")
        else:
            logger.info("Auth ready for %d agent(s): %s",
                        len(STATE.auth.agent_names), ", ".join(STATE.auth.agent_names))
    except KeyRegistryError as exc:
        STATE.auth = None
        STATE.auth_error = f"CMC_AGENT_KEYS invalid: {exc}"
        logger.error("AUTH CONFIG INVALID (%s): failing closed", exc)


def _authenticate(headers) -> tuple[Optional[Agent], Optional[tuple[int, str]]]:
    if STATE.auth is None or not STATE.auth.configured:
        return None, (503, STATE.auth_error or "auth unavailable")
    agent = STATE.auth.authenticate(extract_token(headers))
    if agent is None:
        return None, (401, "invalid or missing token")
    if not RATE.allow(agent.name):
        return None, (429, "rate limit exceeded")
    return agent, None


# --------------------------------------------------------------------------
# Background maintenance (self-healing: vitality decay + archiving)
# --------------------------------------------------------------------------
async def _maintenance_loop() -> None:
    interval_h = float(os.getenv("MAINTENANCE_INTERVAL_HOURS", Config.MAINTENANCE_INTERVAL_HOURS))
    if interval_h <= 0:
        return
    while True:
        await asyncio.sleep(interval_h * 3600)
        if STATE.core is None:
            continue
        try:
            STATE.last_maintenance = await asyncio.to_thread(_core().run_maintenance_sweep)
            STATE.last_maintenance_at = time.time()
            STATE.last_maintenance_error = None
            logger.info("Scheduled maintenance: %s", STATE.last_maintenance)
        except Exception as exc:  # keep looping; surface on /health
            STATE.last_maintenance_error = str(exc)
            logger.exception("Scheduled maintenance failed")


# --------------------------------------------------------------------------
# MCP transports
# --------------------------------------------------------------------------
from mcp.server.sse import SseServerTransport  # noqa: E402
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager  # noqa: E402

mcp_server.REQUIRE_AUTH = True
SESSION_MANAGER = StreamableHTTPSessionManager(
    app=mcp_server.server, stateless=True, json_response=True
)
SSE = SseServerTransport("/messages/")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    _load_auth()
    db_path = os.getenv("DB_PATH", Config.DB_PATH)
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    logger.info("Opening memory at %s", db_path)
    core = await asyncio.to_thread(CausalMemoryCore, db_path)
    STATE.core = core
    mcp_server.memory_core = core
    logger.info("Memory core ready (causal mode: %s, vcL2L: %s)", core.llm_mode, VCL2L_MODE)
    maint = asyncio.create_task(_maintenance_loop())
    async with SESSION_MANAGER.run():
        try:
            yield
        finally:
            maint.cancel()
            if STATE.core:
                STATE.core.close()


# --------------------------------------------------------------------------
# REST API
# --------------------------------------------------------------------------
app = FastAPI(
    title="Causal Memory Core",
    version=VERSION,
    lifespan=lifespan,
    docs_url=None if os.getenv("CMC_DISABLE_DOCS", "true").lower() == "true" else "/docs",
    redoc_url=None,
    openapi_url=None if os.getenv("CMC_DISABLE_DOCS", "true").lower() == "true" else "/openapi.json",
)

_origins = [o.strip() for o in os.getenv("CMC_CORS_ORIGINS", "").split(",") if o.strip()]
if _origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "X-API-Key", "Content-Type", "Mcp-Session-Id",
                       "Mcp-Protocol-Version"],
    )


def _core() -> CausalMemoryCore:
    core = STATE.core
    if core is None:
        raise HTTPException(status_code=503, detail="memory core not ready")
    return core


def _require(request: Request, role: str) -> Agent:
    agent: Optional[Agent] = request.scope.get("state", {}).get("cmc_agent")
    if agent is None:  # should not happen: middleware guards all non-public paths
        raise HTTPException(status_code=401, detail="unauthorized")
    if not agent.can(role):
        raise HTTPException(status_code=403,
                            detail=f"agent '{agent.name}' has role '{agent.role}', needs '{role}'")
    if STATE.core is None:
        raise HTTPException(status_code=503, detail="memory core not ready")
    return agent


class EventIn(BaseModel):
    effect_text: str = Field(..., min_length=1, max_length=10000)
    idempotency_key: Optional[str] = Field(None, max_length=200)


class QueryIn(BaseModel):
    query: str = Field(..., min_length=1, max_length=1000)


class QueryRefIn(QueryIn):
    ref_id: str = Field("CR-001", min_length=1, max_length=64)


class ChainIn(BaseModel):
    chain: dict


@app.get("/")
async def root():
    return {
        "name": "Causal Memory Core",
        "version": VERSION,
        "mcp": {"streamable_http": "/mcp", "sse": "/sse"},
        "auth": "Authorization: Bearer <agent token>  (or X-API-Key)",
        "health": "/health",
    }


@app.get("/health")
async def health():
    core = STATE.core
    db_ok = core is not None and core.ping()
    auth_ok = STATE.auth is not None and STATE.auth.configured
    body = {
        "status": "ok" if (db_ok and auth_ok) else "degraded",
        "version": VERSION,
        "database": "ok" if db_ok else "unavailable",
        "auth": "configured" if auth_ok else (STATE.auth_error or "unavailable"),
        "causal_mode": core.llm_mode if core is not None else None,
        "vcl2l": VCL2L_MODE,
        "uptime_s": int(time.time() - STATE.started_at),
        "last_maintenance_error": STATE.last_maintenance_error,
    }
    # 503 when the DB is down so Railway restarts/rolls back; auth problems
    # keep the container up (fail-closed) but are reported loudly.
    return JSONResponse(body, status_code=200 if db_ok else 503)


@app.get("/whoami")
async def whoami(request: Request):
    agent = _require(request, "read")
    return {"agent": agent.name, "role": agent.role}


@app.post("/events")
async def add_event(request: Request, body: EventIn):
    agent = _require(request, "write")
    try:
        stored = await asyncio.to_thread(_core().add_event_once, body.effect_text,
                                         body.idempotency_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"success": True, "stored": stored, "duplicate": not stored, "agent": agent.name}


@app.post("/query")
async def query(request: Request, body: QueryIn):
    _require(request, "read")
    try:
        narrative = await asyncio.to_thread(_core().query, body.query)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"success": True, "narrative": narrative}


@app.post("/query_as_ref")
async def query_as_ref(request: Request, body: QueryRefIn):
    _require(request, "read")
    return await asyncio.to_thread(_core().query_as_ref, body.query, body.ref_id)


@app.post("/event_chain")
async def event_chain(request: Request, body: ChainIn):
    _require(request, "write")
    result = await asyncio.to_thread(_core().add_event_chain, body.chain)
    if isinstance(result, dict) and result.get("error"):
        return JSONResponse(result, status_code=400)
    return result


@app.post("/maintenance")
async def maintenance(request: Request):
    _require(request, "admin")
    result = await asyncio.to_thread(_core().run_maintenance_sweep)
    STATE.last_maintenance, STATE.last_maintenance_at = result, time.time()
    return result


@app.get("/stats")
async def stats(request: Request):
    _require(request, "read")
    data = await asyncio.to_thread(_core().stats)
    data.update({
        "causal_mode": _core().llm_mode,
        "last_maintenance": STATE.last_maintenance,
        "last_maintenance_at": STATE.last_maintenance_at,
        "agents_configured": STATE.auth.agent_names if STATE.auth else [],
    })
    return data


# --------------------------------------------------------------------------
# Top-level ASGI app: auth gate + MCP routing in front of FastAPI
# --------------------------------------------------------------------------
async def _send_json(send, status: int, payload: dict, extra_headers=None) -> None:
    body = json.dumps(payload).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    if status == 401:
        headers.append((b"www-authenticate", b'Bearer realm="cmc"'))
    headers.extend(extra_headers or [])
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class CMCApp:
    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        path = scope.get("path", "")
        if scope.get("method") == "OPTIONS" or path in PUBLIC_PATHS:
            return await self.inner(scope, receive, send)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        agent, err = _authenticate(headers)
        if err:
            if err[0] == 401:
                logger.warning("Rejected request to %s: %s", path, err[1])
            return await _send_json(send, err[0], {"error": err[1]})

        scope.setdefault("state", {})["cmc_agent"] = agent
        p_tok = CURRENT_PRINCIPAL.set(agent)
        a_tok = CURRENT_AGENT.set(agent.name)
        try:
            if path in ("/mcp", "/mcp/"):
                return await SESSION_MANAGER.handle_request(scope, receive, send)
            if path == "/sse":
                async with SSE.connect_sse(scope, receive, send) as (r, w):
                    await mcp_server.server.run(r, w, mcp_server._build_initialization_options())
                return
            if path.startswith("/messages"):
                return await SSE.handle_post_message(scope, receive, send)
            return await self.inner(scope, receive, send)
        finally:
            CURRENT_AGENT.reset(a_tok)
            CURRENT_PRINCIPAL.reset(p_tok)


asgi_app = CMCApp(app)


def main() -> None:
    port = int(os.getenv("PORT", "8000"))
    host = os.getenv("HOST", "0.0.0.0")
    uvicorn.run(asgi_app, host=host, port=port, proxy_headers=True,
                forwarded_allow_ips="*", log_level="info")


if __name__ == "__main__":
    main()
