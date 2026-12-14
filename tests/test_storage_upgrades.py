"""v1.4 storage upgrades: static embeddings, re-embed migration, SQL search,
verified snapshots + restore drill, and offsite SigV4 uploads."""

import gzip
import hashlib
import os
import sys

import duckdb
import httpx
import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import cmc_backup  # noqa: E402
from causal_memory_core import CausalMemoryCore  # noqa: E402
from cmc_embeddings import backend_for, default_similarity_threshold, embedder_dim  # noqa: E402


class _Hash:
    """Deterministic bag-of-words embedder with a declared dimension."""

    def __init__(self, dim):
        self.dim = dim

    def encode(self, text):
        texts = [text] if isinstance(text, str) else text
        out = []
        for t in texts:
            v = np.zeros(self.dim)
            for w in t.lower().split():
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % self.dim] += 1.0
            out.append(v)
        return out[0] if isinstance(text, str) else np.array(out)


def _core(path, dim=32, **kw):
    kw.setdefault("llm_client", None)
    os.environ["CMC_LLM_OPTIONAL"] = "true"
    return CausalMemoryCore(db_path=str(path), embedding_model=_Hash(dim), **kw)


# ------------------------------------------------------------- embeddings
def test_backend_selection(monkeypatch):
    monkeypatch.delenv("EMBEDDING_BACKEND", raising=False)
    assert backend_for("minishlab/blink-8M") == "model2vec"
    assert backend_for("all-MiniLM-L6-v2") == "sentence-transformers"
    monkeypatch.setenv("EMBEDDING_BACKEND", "model2vec")
    assert backend_for("anything") == "model2vec"
    assert default_similarity_threshold("minishlab/blink-8M") == 0.25


def test_embedder_dim_ignores_mocks():
    from unittest.mock import Mock
    assert embedder_dim(Mock()) is None
    assert embedder_dim(_Hash(7)) == 7


@pytest.mark.skipif(os.getenv("CMC_SKIP_MODEL_TESTS") == "1", reason="model download disabled")
def test_blink_end_to_end_relevance(tmp_path, monkeypatch):
    """Real default model: relevant queries anchor, off-topic ones do not."""
    model2vec = pytest.importorskip("model2vec")
    try:
        model = model2vec.StaticModel.from_pretrained("minishlab/blink-8M")
    except Exception as exc:  # offline CI
        pytest.skip(f"model unavailable: {exc}")
    monkeypatch.setenv("CMC_LLM_OPTIONAL", "true")
    core = CausalMemoryCore(db_path=str(tmp_path / "m.db"), embedding_model=model,
                            embedding_model_name="minishlab/blink-8M", llm_client=None)
    try:
        core.add_event("Deployed the payment service to production")
        core.add_event("Customers reported checkout failures after the payment deploy")
        core.add_event("Planted tomatoes in the garden")
        assert "checkout" in core.query("why did checkout break")
        assert "No relevant context" in core.query("recipe for chocolate cake")
    finally:
        core.close()


# -------------------------------------------------------------- migration
def test_reembed_migration_preserves_data(tmp_path):
    db = tmp_path / "m.db"
    core = _core(db, dim=16)
    core.add_event("alpha bravo charlie")
    core.add_event("alpha bravo delta")
    core.run_maintenance_sweep()
    core.conn.execute(
        "INSERT INTO events_archive (event_id, timestamp, effect_text, embedding, archived_at, "
        "archive_reason) VALUES (99, now(), 'archived text', ?, now(), 'test')", [[0.0] * 16])
    before = core.conn.execute(
        "SELECT event_id, effect_text, cause_id, vitality FROM events ORDER BY 1").fetchall()
    assert core.get_meta("embedding_model") == core.embedding_model_name
    core.close()

    core2 = _core(db, dim=24)  # "new model": different dimension
    try:
        assert core2.last_migration is not None
        assert core2.last_migration["reembedded"] == {"events": 2, "events_archive": 1}
        after = core2.conn.execute(
            "SELECT event_id, effect_text, cause_id, vitality FROM events ORDER BY 1").fetchall()
        assert after == before
        lens = core2.conn.execute(
            "SELECT DISTINCT len(embedding) FROM events UNION SELECT DISTINCT len(embedding) "
            "FROM events_archive").fetchall()
        assert lens == [(24,)]
        assert "alpha" in core2.query("alpha bravo charlie")
    finally:
        core2.close()

    core3 = _core(db, dim=24)  # idempotent: nothing to do on the next boot
    try:
        assert core3.last_migration is None
    finally:
        core3.close()


def test_model_name_change_triggers_migration(tmp_path):
    db = tmp_path / "m.db"
    _core(db, dim=8, embedding_model_name="model-a").close()
    core = _core(db, dim=8, embedding_model_name="model-b")
    try:
        assert core.last_migration["from_model"] == "model-a"
        assert core.get_meta("embedding_model") == "model-b"
    finally:
        core.close()


# ------------------------------------------------------------- SQL search
def test_sql_search_ignores_wrong_dimension_rows(tmp_path):
    core = _core(tmp_path / "m.db", dim=8, similarity_threshold=0.1)
    try:
        core.add_event("server crashed overnight")
        core.conn.execute(
            "INSERT INTO events (event_id, timestamp, effect_text, embedding) "
            "VALUES (500, now(), 'stray', ?)", [[1.0, 0.0]])
        assert "crashed" in core.query("server crashed")
        core.conn.execute(
            "INSERT INTO events (event_id, timestamp, effect_text, embedding) "
            "VALUES (501, now(), 'zero', ?)", [[0.0] * 8])
        assert "crashed" in core.query("server crashed")  # NaN rows skipped
    finally:
        core.close()


# ---------------------------------------------------------------- backups
def test_backup_restore_drill_and_rotation(tmp_path, monkeypatch):
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    core = _core(tmp_path / "live.db")
    try:
        for i in range(5):
            core.add_event(f"event number {i} about deployments")
        results = [cmc_backup.run_backup(core, keep=2) for _ in range(3)]
        snaps = cmc_backup.list_snapshots(str(tmp_path / "backups"))
        assert len(snaps) <= 2
        assert results[-1]["counts"] == {"events": 5, "events_archive": 0}
        assert not [f for f in os.listdir(tmp_path / "backups") if f.startswith(".tmp")]

        restored = cmc_backup.restore_snapshot(snaps[-1], str(tmp_path / "restored.db"))
        con = duckdb.connect(restored, read_only=True)
        texts = [r[0] for r in con.execute("SELECT effect_text FROM events ORDER BY event_id").fetchall()]
        con.close()
        assert texts == [f"event number {i} about deployments" for i in range(5)]

        # restored file is a fully working memory core
        core.close()
        revived = _core(restored)
        assert "deployments" in revived.query("event number 3 about deployments")
        revived.close()
    finally:
        core.close()


def test_snapshot_refuses_overwrite(tmp_path):
    core = _core(tmp_path / "live.db")
    try:
        target = tmp_path / "exists.db"
        target.write_bytes(b"x")
        with pytest.raises(FileExistsError):
            core.snapshot_to(str(target))
    finally:
        core.close()


# --------------------------------------------------------------- offsite
def _target():
    return cmc_backup.S3Target(endpoint="https://t3.example.dev", bucket="bkt",
                               access_key="AKID", secret_key="SECRET")


def test_s3_from_env(monkeypatch):
    for k in ("BUCKET", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "ENDPOINT"):
        monkeypatch.delenv(f"BACKUP_S3_{k}", raising=False)
    assert cmc_backup.S3Target.from_env() is None
    monkeypatch.setenv("BACKUP_S3_BUCKET", "b")
    monkeypatch.setenv("BACKUP_S3_ACCESS_KEY_ID", "k")
    monkeypatch.setenv("BACKUP_S3_SECRET_ACCESS_KEY", "s")
    monkeypatch.setenv("BACKUP_S3_ENDPOINT", "https://e.dev/")
    t = cmc_backup.S3Target.from_env()
    assert t.endpoint == "https://e.dev" and t.region == "auto"


def test_s3_put_signs_and_retries(monkeypatch):
    calls = []

    def fake(method, url, content, headers, timeout):
        calls.append((method, url, headers))
        return httpx.Response(500 if len(calls) == 1 else 200, text="")

    monkeypatch.setattr(cmc_backup.httpx, "request", fake)
    monkeypatch.setattr(cmc_backup.time, "sleep", lambda s: None)
    _target().put("cmc/a b.gz", b"data")
    assert len(calls) == 2
    method, url, headers = calls[-1]
    assert method == "PUT" and url == "https://bkt.t3.example.dev/cmc/a%20b.gz"
    assert headers["x-amz-content-sha256"] == hashlib.sha256(b"data").hexdigest()
    assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKID/")
    assert "/auto/s3/aws4_request" in headers["Authorization"]


def test_s3_put_gives_up(monkeypatch):
    monkeypatch.setattr(cmc_backup.httpx, "request",
                        lambda *a, **k: httpx.Response(403, text="denied"))
    monkeypatch.setattr(cmc_backup.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="after 3 attempts"):
        _target().put("k", b"x")


def test_backup_with_offsite(tmp_path, monkeypatch):
    puts = {}
    monkeypatch.setattr(cmc_backup.S3Target, "put", lambda self, k, b, retries=3: puts.update({k: b}))
    core = _core(tmp_path / "live.db")
    try:
        core.add_event("offsite check")
        res = cmc_backup.run_backup(core, keep=3, s3=_target())
        assert res["offsite"]["key"] in puts and "cmc/latest.json" in puts
        assert gzip.decompress(puts[res["offsite"]["key"]])[:4]  # valid gzip
    finally:
        core.close()
