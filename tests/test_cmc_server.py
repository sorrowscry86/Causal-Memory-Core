"""Tests for the unified authenticated server (src/cmc_server.py)."""

import hashlib
import importlib
import json
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from starlette.testclient import TestClient  # noqa: E402

from cmc_auth import KeyRegistryError, generate_token, hash_token, parse_registry  # noqa: E402

READ_T, WRITE_T, ADMIN_T = (generate_token(n) for n in ("reader", "writer", "admin"))


class _Embedder:
    """Deterministic bag-of-words embedder so similar texts are similar."""

    def encode(self, text):
        vec = np.zeros(64)
        for word in text.lower().split():
            vec[int(hashlib.md5(word.encode()).hexdigest(), 16) % 64] += 1.0
        return vec


def _keys():
    return ",".join([
        f"reader:read:{hash_token(READ_T)}",
        f"writer:write:{hash_token(WRITE_T)}",
        f"admin:admin:{hash_token(ADMIN_T)}",
    ])


def _client(tmp_path, monkeypatch, keys):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "mem.duckdb"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.delenv("LIQUID_API_KEY", raising=False)
    monkeypatch.setenv("CMC_LLM_OPTIONAL", "true")
    monkeypatch.setenv("MAINTENANCE_INTERVAL_HOURS", "0")
    if keys is None:
        monkeypatch.delenv("CMC_AGENT_KEYS", raising=False)
    else:
        monkeypatch.setenv("CMC_AGENT_KEYS", keys)
    import mcp_server
    # Restore module globals the server mutates, so other test modules are unaffected.
    monkeypatch.setattr(mcp_server, "REQUIRE_AUTH", mcp_server.REQUIRE_AUTH)
    monkeypatch.setattr(mcp_server, "memory_core", mcp_server.memory_core)
    import cmc_server
    cmc_server = importlib.reload(cmc_server)
    real = cmc_server.CausalMemoryCore
    monkeypatch.setattr(cmc_server, "CausalMemoryCore",
                        lambda db_path: real(db_path=db_path, embedding_model=_Embedder()))
    return TestClient(cmc_server.asgi_app)


def _h(tok):
    return {"Authorization": f"Bearer {tok}"}


MCP_H = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _mcp(c, tok, method, params=None, id_=1):
    init = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "1"}}}
    c.post("/mcp", headers={**MCP_H, **_h(tok)}, json=init)
    r = c.post("/mcp", headers={**MCP_H, **_h(tok)},
               json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})
    return r


# ---------------------------------------------------------------- registry
def test_registry_rejects_malformed_entries():
    with pytest.raises(KeyRegistryError):
        parse_registry("bob:write")
    with pytest.raises(KeyRegistryError):
        parse_registry("bob:superuser:" + "a" * 64)
    with pytest.raises(KeyRegistryError):
        parse_registry("bob:read:" + "a" * 64 + ",bob:read:" + "b" * 64)
    assert parse_registry("  \n# comment\n") == {}


# ---------------------------------------------------------------- fail closed
def test_no_keys_fails_closed(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, None) as c:
        assert c.get("/health").json()["auth"].startswith("no agent keys")
        assert c.post("/query", json={"query": "x"}).status_code == 503
        assert c.post("/mcp", headers=MCP_H, json={}).status_code == 503


def test_malformed_keys_fail_closed(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, "broken-entry") as c:
        assert c.post("/query", headers=_h(ADMIN_T), json={"query": "x"}).status_code == 503
        assert "invalid" in c.get("/health").json()["auth"]


def test_bad_or_missing_token_rejected(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, _keys()) as c:
        assert c.post("/query", json={"query": "x"}).status_code == 401
        assert c.post("/query", headers=_h("cmc_nope"), json={"query": "x"}).status_code == 401
        assert c.post("/mcp", headers={**MCP_H, **_h("cmc_nope")}, json={}).status_code == 401
        assert c.get("/sse", headers=_h("cmc_nope")).status_code == 401


def test_health_is_public_and_leaks_no_secrets(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, _keys()) as c:
        r = c.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok" and body["causal_mode"] == "heuristic"
        assert "reader" not in json.dumps(body) and "writer" not in json.dumps(body)


# ---------------------------------------------------------------- REST roles
def test_rest_roles_and_roundtrip(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, _keys()) as c:
        ev = {"effect_text": "deployed the memory core to railway"}
        assert c.post("/events", headers=_h(READ_T), json=ev).status_code == 403
        r = c.post("/events", headers={"X-API-Key": WRITE_T}, json=ev)
        assert r.status_code == 200 and r.json()["stored"] is True
        q = c.post("/query", headers=_h(READ_T), json={"query": "memory core railway"})
        assert "deployed the memory core" in q.json()["narrative"]
        assert c.post("/maintenance", headers=_h(WRITE_T)).status_code == 403
        assert c.post("/maintenance", headers=_h(ADMIN_T)).status_code == 200
        s = c.get("/stats", headers=_h(READ_T)).json()
        assert s["total_events"] == 1 and s["events_by_agent"] == {"writer": 1}
        assert c.get("/whoami", headers=_h(WRITE_T)).json() == {"agent": "writer", "role": "write"}


def test_idempotency_key_deduplicates(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, _keys()) as c:
        ev = {"effect_text": "retry-safe event", "idempotency_key": "job-42"}
        assert c.post("/events", headers=_h(WRITE_T), json=ev).json()["stored"] is True
        r = c.post("/events", headers=_h(WRITE_T), json=ev).json()
        assert r["stored"] is False and r["duplicate"] is True
        assert c.get("/stats", headers=_h(READ_T)).json()["total_events"] == 1


def test_query_as_ref_works_without_external_vcl2l(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, _keys()) as c:
        c.post("/events", headers=_h(WRITE_T), json={"effect_text": "staging deploy succeeded"})
        r = c.post("/query_as_ref", headers=_h(READ_T),
                   json={"query": "staging deploy", "ref_id": "CR-7"}).json()
        assert r["ref_id"] == "CR-7" and r["resolved"] is True


# ---------------------------------------------------------------- MCP roles
def _tool_names(resp):
    return {t["name"] for t in resp.json()["result"]["tools"]}


def test_mcp_tools_filtered_by_role(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, _keys()) as c:
        assert _tool_names(_mcp(c, READ_T, "tools/list")) == {"query", "query_as_ref"}
        assert _tool_names(_mcp(c, WRITE_T, "tools/list")) == {
            "query", "query_as_ref", "add_event", "add_event_chain"}
        assert "run_memory_maintenance" in _tool_names(_mcp(c, ADMIN_T, "tools/list"))


def test_mcp_call_enforces_roles_and_attributes_agent(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, _keys()) as c:
        denied = _mcp(c, READ_T, "tools/call", {"name": "add_event", "arguments": {"effect": "x"}})
        assert "forbidden" in denied.json()["result"]["content"][0]["text"]
        ok = _mcp(c, WRITE_T, "tools/call",
                  {"name": "add_event", "arguments": {"effect": "agent wrote via mcp"}})
        assert "Event logged" in ok.json()["result"]["content"][0]["text"]
        q = _mcp(c, READ_T, "tools/call",
                 {"name": "query", "arguments": {"query": "agent wrote via mcp"}})
        assert "agent wrote via mcp" in q.json()["result"]["content"][0]["text"]
        assert c.get("/stats", headers=_h(ADMIN_T)).json()["events_by_agent"] == {"writer": 1}


# ---------------------------------------------------------------- backups
def test_backup_endpoints_admin_only(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_INTERVAL_HOURS", "0")
    for k in ("BUCKET", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "ENDPOINT"):
        monkeypatch.delenv(f"BACKUP_S3_{k}", raising=False)
    with _client(tmp_path, monkeypatch, _keys()) as c:
        c.post("/events", headers=_h(WRITE_T), json={"effect_text": "backup me"})
        assert c.post("/backup", headers=_h(READ_T)).status_code == 403
        assert c.get("/backup/latest", headers=_h(WRITE_T)).status_code == 403
        assert c.get("/backup/latest", headers=_h(ADMIN_T)).status_code == 404
        r = c.post("/backup", headers=_h(ADMIN_T))
        assert r.status_code == 200 and r.json()["counts"]["events"] == 1
        dl = c.get("/backup/latest", headers=_h(ADMIN_T))
        assert dl.status_code == 200 and dl.content[:2] == b"\x1f\x8b"
        h = c.get("/health").json()
        assert h["last_backup_at"] and h["last_backup_error"] is None
        assert h["offsite_backup"] is False and "embedding_model" in h
        s = c.get("/stats", headers=_h(READ_T)).json()
        assert s["last_backup"]["counts"]["events"] == 1
    # bookkeeping survives a restart
    with _client(tmp_path, monkeypatch, _keys()) as c:
        assert c.get("/health").json()["last_backup_at"]


# ---------------------------------------------------------------- reviews
def test_review_endpoints(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, _keys()) as c:
        import cmc_server
        core = cmc_server.STATE.core
        core.add_event("first thing happened")
        core.add_event("second thing happened")
        core.conn.execute(
            "INSERT INTO causal_reviews (event_id, candidate_id, probability, model, status, "
            "created_at) VALUES (2, 1, 0.6, 'd1.3-ultra', 'pending', now())")
        r = c.get("/reviews", headers=_h(READ_T))
        assert r.status_code == 200 and r.json()["reviews"][0]["candidate_id"] == 1
        assert c.get("/reviews?status=bogus", headers=_h(READ_T)).status_code == 400
        body = {"event_id": 2, "candidate_id": 1, "accept": True}
        assert c.post("/reviews/resolve", headers=_h(WRITE_T), json=body).status_code == 403
        r = c.post("/reviews/resolve", headers=_h(ADMIN_T), json=body)
        assert r.status_code == 200 and r.json()["linked"] is True
        missing = {"event_id": 9, "candidate_id": 1, "accept": True}
        assert c.post("/reviews/resolve", headers=_h(ADMIN_T), json=missing).status_code == 404
        assert c.get("/stats", headers=_h(READ_T)).json()["pending_reviews"] == 0
        assert "judge" in c.get("/health").json()
