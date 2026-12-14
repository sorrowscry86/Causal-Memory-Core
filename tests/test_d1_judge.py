"""Liquid d1 causal judge: decision bands, retries, breaker, fallback, reviews."""

import hashlib
import json
import os
import sys

import httpx
import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import cmc_judge  # noqa: E402
from causal_memory_core import CausalMemoryCore  # noqa: E402
from cmc_judge import D1Judge, Verdict  # noqa: E402


def _answer(probs, noul=0.9):
    return {"model": "d1.3-ultra", "usage": {"input_tokens": 100, "output_tokens": 0},
            "answers": {"caused": {"type": "noul", "noul": noul},
                        "which": {"type": "choice", "choice": max(probs, key=probs.get),
                                  "probabilities": probs, "confidence": 0.9}}}


def _judge(handler, **kw):
    kw.setdefault("retries", 1)
    return D1Judge("liquid_test", transport=httpx.MockTransport(handler), **kw)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(cmc_judge.time, "sleep", lambda s: None)


# ------------------------------------------------------------- the judge
def test_request_shape_and_link():
    seen = {}

    def h(req):
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json=_answer({"e1": 0.05, "e2": 0.9, "none": 0.05}))

    v = _judge(h).judge("tests failed", ["wrote code", "pushed a broken commit"])
    assert v.decision == "link" and v.cause_index == 1 and v.probability == 0.9
    body = seen["body"]
    assert seen["auth"] == "Bearer liquid_test" and body["model"] == "d1.3-ultra"
    state = json.loads(body["state"])
    assert state["new_event"] == "tests failed" and set(state["earlier_events"]) == {"e1", "e2"}
    assert set(body["questions"]["which"]["criteria"]) == {"e1", "e2", "none"}
    assert body["questions"]["caused"]["type"] == "noul"


@pytest.mark.parametrize("p,decision", [(0.81, "link"), (0.8, "link"), (0.79, "review"),
                                        (0.5, "review"), (0.49, "none")])
def test_decision_bands(p, decision):
    v = _judge(lambda r: httpx.Response(200, json=_answer({"e1": p, "none": 1 - p}))).judge(
        "b", ["a"])
    assert v.decision == decision


def test_none_wins_is_no_link():
    v = _judge(lambda r: httpx.Response(200, json=_answer({"e1": 0.1, "none": 0.9}))).judge(
        "b", ["a"])
    assert v.decision == "none"


def test_retries_5xx_then_succeeds():
    calls = []

    def h(req):
        calls.append(1)
        return (httpx.Response(503) if len(calls) == 1
                else httpx.Response(200, json=_answer({"e1": 0.95, "none": 0.05})))

    j = _judge(h)
    assert j.judge("b", ["a"]).decision == "link" and len(calls) == 2
    assert j.errors == 0 and j.last_error is None


def test_client_error_not_retried():
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(401, text="bad key")

    v = _judge(h, retries=3).judge("b", ["a"])
    assert v.decision == "error" and "401" in v.error and len(calls) == 1


def test_timeout_is_error():
    def h(req):
        raise httpx.ReadTimeout("slow", request=req)

    v = _judge(h).judge("b", ["a"])
    assert v.decision == "error" and "ReadTimeout" in v.error


def test_malformed_response_is_error():
    v = _judge(lambda r: httpx.Response(200, json={"answers": {}})).judge("b", ["a"])
    assert v.decision == "error"


def test_out_of_range_option_is_error():
    v = _judge(lambda r: httpx.Response(200, json=_answer({"e7": 0.99, "none": 0.01}))).judge(
        "b", ["a"])
    assert v.decision == "error"


def test_circuit_breaker_opens_and_recovers(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(cmc_judge.time, "time", lambda: now[0])
    ok = [False]

    def h(req):
        return (httpx.Response(200, json=_answer({"e1": 0.9, "none": 0.1})) if ok[0]
                else httpx.Response(500))

    j = _judge(h, retries=0, breaker_failures=2, breaker_cooldown_s=60)
    j.judge("b", ["a"])
    j.judge("b", ["a"])
    assert j.circuit_open
    assert "circuit open" in j.judge("b", ["a"]).error  # no network call while open
    ok[0] = True
    now[0] += 61
    assert not j.circuit_open and j.judge("b", ["a"]).decision == "link"
    assert j.status()["errors"] == 2


def test_requires_key():
    with pytest.raises(ValueError):
        D1Judge("")


# --------------------------------------------------------- core integration
class _Emb:
    dim = 32

    def encode(self, text):
        texts = [text] if isinstance(text, str) else text
        out = []
        for t in texts:
            v = np.zeros(self.dim)
            for w in t.lower().split():
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % self.dim] += 1.0
            out.append(v)
        return out[0] if isinstance(text, str) else np.array(out)


class _FakeJudge:
    model = "fake-d1"

    def __init__(self, verdict):
        self.verdict = verdict
        self.seen = []

    def judge(self, new_text, candidates):
        self.seen.append((new_text, list(candidates)))
        return self.verdict


def _core(tmp_path, judge, **kw):
    os.environ["CMC_LLM_OPTIONAL"] = "true"
    return CausalMemoryCore(db_path=str(tmp_path / "m.db"), embedding_model=_Emb(),
                            causal_judge=judge, **kw)


def _rows(core):
    return core.conn.execute(
        "SELECT event_id, cause_id, relationship_text, causal_confidence, causal_judge "
        "FROM events ORDER BY event_id").fetchall()


def test_core_links_on_d1_verdict(tmp_path):
    j = _FakeJudge(Verdict("link", cause_index=0, probability=0.93, model="fake-d1"))
    core = _core(tmp_path, j)
    try:
        assert core.llm_mode == "d1"
        core.add_event("deploy the payment service")
        core.add_event("payment service deploy broke checkout")
        rows = _rows(core)
        assert rows[1][1] == rows[0][0] and rows[1][3] == 0.93 and rows[1][4] == "fake-d1"
        assert "p=0.93" in rows[1][2]
        assert "Initially, deploy the payment service" in core.query("payment service deploy broke checkout")
    finally:
        core.close()


def test_core_review_band_queues_without_linking(tmp_path):
    j = _FakeJudge(Verdict("review", cause_index=0, probability=0.6, p_none=0.3,
                           p_caused=0.55, model="fake-d1"))
    core = _core(tmp_path, j)
    try:
        core.add_event("deploy the payment service")
        core.add_event("payment service deploy broke checkout")
        assert _rows(core)[1][1] is None
        pending = core.list_reviews()
        assert len(pending) == 1 and pending[0]["probability"] == 0.6
        assert core.stats()["pending_reviews"] == 1
        res = core.resolve_review(pending[0]["event_id"], pending[0]["candidate_id"], True, "wykeve")
        assert res == {"status": "accepted", "changed": True, "linked": True}
        assert _rows(core)[1][1] == pending[0]["candidate_id"]
        assert "confirmed by wykeve" in _rows(core)[1][2]
        again = core.resolve_review(pending[0]["event_id"], pending[0]["candidate_id"], False)
        assert again["changed"] is False  # idempotent
        assert core.stats()["pending_reviews"] == 0
    finally:
        core.close()


def test_core_none_verdict_does_not_soft_link(tmp_path):
    core = _core(tmp_path, _FakeJudge(Verdict("none", model="fake-d1")))
    try:
        core.add_event("same words here")
        core.add_event("same words here again")  # high similarity, but judge said no
        assert _rows(core)[1][1] is None
    finally:
        core.close()


def test_core_judge_error_falls_back_to_heuristic(tmp_path):
    core = _core(tmp_path, _FakeJudge(Verdict("error", error="boom", model="fake-d1")))
    try:
        core.add_event("alpha bravo charlie delta")
        core.add_event("alpha bravo charlie delta echo")  # sim > 0.85
        row = _rows(core)[1]
        assert row[1] is not None and row[4] == "heuristic"
    finally:
        core.close()


def test_mode_selection(tmp_path, monkeypatch):
    monkeypatch.setenv("CMC_LLM_OPTIONAL", "true")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("LIQUID_API_KEY", "liquid_x")
    monkeypatch.setenv("CAUSAL_JUDGE", "auto")
    c = CausalMemoryCore(db_path=str(tmp_path / "a.db"), embedding_model=_Emb())
    assert c.llm_mode == "d1" and isinstance(c.judge, D1Judge)
    c.close()
    monkeypatch.setenv("CAUSAL_JUDGE", "heuristic")
    c = CausalMemoryCore(db_path=str(tmp_path / "b.db"), embedding_model=_Emb())
    assert c.llm_mode == "heuristic"
    c.close()
    monkeypatch.delenv("LIQUID_API_KEY")
    monkeypatch.setenv("CAUSAL_JUDGE", "d1")
    with pytest.raises(ValueError):
        CausalMemoryCore(db_path=str(tmp_path / "c.db"), embedding_model=_Emb())


def test_archive_keeps_judge_columns(tmp_path):
    j = _FakeJudge(Verdict("link", cause_index=0, probability=0.9, model="fake-d1"))
    core = _core(tmp_path, j)
    try:
        core.add_event("first step")
        core.add_event("first step done second")
        core.conn.execute("UPDATE events SET vitality = 0.01")
        core.run_maintenance_sweep()
        rows = core.conn.execute(
            "SELECT causal_confidence, causal_judge FROM events_archive ORDER BY event_id").fetchall()
        assert rows[1] == (0.9, "fake-d1")
    finally:
        core.close()
