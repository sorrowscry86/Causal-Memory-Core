from __future__ import annotations

"""Causal Memory Core v1.4.0 — vitality-based forgetting, SQL vector search,
self-healing embedding migrations and verified snapshots."""

import atexit
import logging
import os
import sys
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from typing import Any, List, Optional, Tuple

import duckdb
import numpy as np

try:
    from cmc_embeddings import embedder_dim as _embedder_dim, load_embedder as _load_embedder
except ImportError:  # pragma: no cover - package-style import
    from src.cmc_embeddings import embedder_dim as _embedder_dim, load_embedder as _load_embedder

try:
    from cmc_judge import D1Judge, relationship_text as _d1_relationship
except ImportError:  # pragma: no cover - package-style import
    from src.cmc_judge import D1Judge, relationship_text as _d1_relationship

# Backwards-compatible factory name (tests patch ``SentenceTransformer``).
# Dispatches to model2vec or sentence-transformers by model name.
SentenceTransformer = _load_embedder

import threading

# vcL2L: prefer the real library (set VCL2L_DIR to its folder), otherwise fall
# back to the built-in make_ref so query_as_ref works in cloud deployments.
_VCL2L_DIR = os.getenv(
    "VCL2L_DIR", r"C:\Users\Wykeve\Projects\The Great Library\vcL2l"
)
if _VCL2L_DIR and os.path.isdir(_VCL2L_DIR) and _VCL2L_DIR not in sys.path:
    sys.path.insert(0, _VCL2L_DIR)
try:
    from vcl2l import make_ref as _make_ref, validate_chain as _validate_chain
    _VALIDATION_AVAILABLE = True
    VCL2L_MODE = "library"
except ImportError:
    _validate_chain = None
    _VALIDATION_AVAILABLE = False
    try:
        from vcl2l_compat import make_ref as _make_ref
    except ImportError:  # pragma: no cover - package-style import
        from src.vcl2l_compat import make_ref as _make_ref
    VCL2L_MODE = "builtin"

# Optional per-request agent attribution (set by the HTTP server).
import contextvars
CURRENT_AGENT: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "cmc_current_agent", default=None
)


logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    from config import Config
except ImportError:
    import config as config_mod
    Config = config_mod.Config  # type: ignore[misc]


@dataclass
class Event:
    event_id: int
    timestamp: datetime
    effect_text: str
    embedding: List[float]
    cause_id: Optional[int] = None
    relationship_text: Optional[str] = None


class CausalMemoryCore:
    def __init__(
        self,
        db_path: Optional[str] = None,
        llm_client: Any | None = None,
        embedding_model: Any | None = None,
        embedding_model_name: Optional[str] = None,
        similarity_threshold: Optional[float] = None,
        max_potential_causes: Optional[int] = None,
        time_decay_hours: Optional[int] = None,
        max_consequence_depth: Optional[int] = None,
        embedding_cache_size: int = 1000,
        causal_judge: Any | None = None,
    ) -> None:
        self.config = Config()
        self.db_path = db_path or self.config.DB_PATH
        self.embedding_model_name = embedding_model_name or self.config.EMBEDDING_MODEL
        self.similarity_threshold = (
            similarity_threshold if similarity_threshold is not None
            else self.config.SIMILARITY_THRESHOLD
        )
        # An explicit threshold keeps the legacy single-threshold behaviour.
        self.cause_candidate_threshold = (
            similarity_threshold if similarity_threshold is not None
            else getattr(self.config, 'CAUSE_CANDIDATE_THRESHOLD', self.similarity_threshold)
        )
        self.soft_link_threshold = getattr(self.config, 'SOFT_LINK_THRESHOLD', 0.85)
        self.last_migration: Optional[dict] = None
        self.max_potential_causes = (
            max_potential_causes if max_potential_causes is not None
            else self.config.MAX_POTENTIAL_CAUSES
        )
        self.time_decay_hours = (
            time_decay_hours if time_decay_hours is not None
            else self.config.TIME_DECAY_HOURS
        )
        self.max_consequence_depth = (
            max_consequence_depth if max_consequence_depth is not None
            else getattr(self.config, 'MAX_CONSEQUENCE_DEPTH', 2)
        )
        self.llm_model = self.config.LLM_MODEL
        self.llm_temperature = self.config.LLM_TEMPERATURE

        self._embedding_cache: OrderedDict[str, List[float]] = OrderedDict()
        self._embedding_cache_size = embedding_cache_size

        # One shared DuckDB connection; serialize access across threads.
        self._lock = threading.RLock()
        self.conn: duckdb.DuckDBPyConnection = duckdb.connect(self.db_path)
        self._initialize_database()

        # Causal judge selection (CAUSAL_JUDGE = auto | d1 | llm | heuristic):
        #   "d1"        Liquid d1 decision model, calibrated probabilities
        #   "llm"       OpenAI-compatible chat model
        #   "heuristic" semantic soft-links only
        self.judge: Any = causal_judge
        self.llm = llm_client
        mode = os.getenv("CAUSAL_JUDGE", "auto").strip().lower()
        if self.judge is None and self.llm is None:
            liquid_key = os.getenv("LIQUID_API_KEY", "").strip()
            if mode in ("auto", "d1") and liquid_key:
                self.judge = D1Judge(liquid_key)
            elif mode == "d1":
                raise ValueError("CAUSAL_JUDGE=d1 requires LIQUID_API_KEY")
            elif mode in ("auto", "llm"):
                self.llm = self._initialize_llm()
        self.llm_mode = "d1" if self.judge else ("llm" if self.llm else "heuristic")
        self.embedder = embedding_model or self._initialize_embedder()
        self._reconcile_embeddings()

        atexit.register(self.close)

    def _initialize_database(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                event_id INTEGER PRIMARY KEY,
                timestamp TIMESTAMP NOT NULL,
                effect_text VARCHAR NOT NULL,
                embedding DOUBLE[] NOT NULL,
                cause_id INTEGER,
                relationship_text VARCHAR
            )
            """
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events(timestamp)")
        try:
            self.conn.execute("CREATE SEQUENCE IF NOT EXISTS events_seq START 1")
        except Exception:
            pass
        self.conn.execute("CREATE TABLE IF NOT EXISTS _events_seq (val INTEGER)")
        if not self.conn.execute("SELECT COUNT(*) FROM _events_seq").fetchone()[0]:  # type: ignore[index]
            self.conn.execute("INSERT INTO _events_seq VALUES (1)")
        # Key/value metadata (embedding model, backup/maintenance bookkeeping).
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS _cmc_meta (key VARCHAR PRIMARY KEY, value VARCHAR)"
        )

        # Vitality columns — idempotent via IF NOT EXISTS
        # DuckDB does not support ADD COLUMN with NOT NULL/DEFAULT constraints,
        # so we add nullable columns and back-fill defaults separately.
        for col, col_type in [
            ("vitality", "DOUBLE"),
            ("access_count", "INTEGER"),
            ("last_accessed", "TIMESTAMP"),
            ("expires_at", "TIMESTAMP"),
            ("agent", "VARCHAR"),
            ("causal_confidence", "DOUBLE"),
            ("causal_judge", "VARCHAR"),
        ]:
            try:
                self.conn.execute(f"ALTER TABLE events ADD COLUMN IF NOT EXISTS {col} {col_type}")
            except Exception:
                pass
        # Apply defaults for any rows that have NULLs in the new columns
        self.conn.execute("UPDATE events SET vitality = 1.0 WHERE vitality IS NULL")
        self.conn.execute("UPDATE events SET access_count = 0 WHERE access_count IS NULL")

        # Back-fill rows inserted before this migration
        max_ttl = self.config.MAX_TTL_HOURS
        self.conn.execute(f"""
            UPDATE events SET
                last_accessed = timestamp,
                expires_at = timestamp + INTERVAL '{max_ttl} hours'
            WHERE last_accessed IS NULL
        """)

        # Archive table — events go here when vitality expires
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS events_archive (
                event_id INTEGER PRIMARY KEY,
                timestamp TIMESTAMP NOT NULL,
                effect_text VARCHAR NOT NULL,
                embedding DOUBLE[] NOT NULL,
                cause_id INTEGER,
                relationship_text VARCHAR,
                vitality DOUBLE NOT NULL DEFAULT 1.0,
                access_count INTEGER NOT NULL DEFAULT 0,
                last_accessed TIMESTAMP,
                expires_at TIMESTAMP,
                archived_at TIMESTAMP NOT NULL,
                archive_reason VARCHAR NOT NULL
            )
        """)
        for col, col_type in [("agent", "VARCHAR"), ("causal_confidence", "DOUBLE"),
                              ("causal_judge", "VARCHAR")]:
            try:
                self.conn.execute(
                    f"ALTER TABLE events_archive ADD COLUMN IF NOT EXISTS {col} {col_type}")
            except Exception:
                pass
        # Uncertain judge verdicts wait here instead of becoming silent links.
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS causal_reviews (
                event_id INTEGER NOT NULL,
                candidate_id INTEGER NOT NULL,
                probability DOUBLE NOT NULL,
                p_none DOUBLE,
                p_caused DOUBLE,
                model VARCHAR,
                status VARCHAR NOT NULL DEFAULT 'pending',
                created_at TIMESTAMP NOT NULL,
                resolved_at TIMESTAMP,
                resolved_by VARCHAR,
                PRIMARY KEY (event_id, candidate_id)
            )
        """)

    def _initialize_llm(self):
        api_key = os.getenv("OPENAI_API_KEY")
        base_url = os.getenv("OPENAI_BASE_URL")
        if base_url:
            try:
                from openai import OpenAI as OpenAIClient
                return OpenAIClient(base_url=base_url, api_key=api_key or "not-needed")
            except Exception:
                logger.warning("Failed to instantiate OpenAI v1 client with base_url, falling back.")
        if not api_key:
            if os.getenv("CMC_LLM_OPTIONAL", "").strip().lower() in ("1", "true", "yes"):
                logger.warning(
                    "OPENAI_API_KEY not set: running in HEURISTIC mode "
                    "(semantic soft-links only, no LLM causal judgments)."
                )
                return None
            raise ValueError("OPENAI_API_KEY must be set to issue causal judgments")
        try:
            import openai as _openai
            _openai.api_key = api_key
            if base_url and hasattr(_openai, "base_url"):
                try:
                    setattr(_openai, "base_url", base_url)
                except Exception:
                    pass
            return _openai
        except Exception:
            from openai import OpenAI as OpenAIClient
            return OpenAIClient(api_key=api_key)

    def _initialize_embedder(self) -> Any:
        return SentenceTransformer(self.embedding_model_name)

    # ------------------------------------------------------------------
    # Metadata + self-healing embedding migration
    # ------------------------------------------------------------------
    def get_meta(self, key: str) -> Optional[str]:
        with self._lock:
            row = self.conn.execute("SELECT value FROM _cmc_meta WHERE key = ?", [key]).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: Optional[str]) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM _cmc_meta WHERE key = ?", [key])
            if value is not None:
                self.conn.execute("INSERT INTO _cmc_meta VALUES (?, ?)", [key, str(value)])

    def _encode_many(self, texts: List[str]) -> List[List[float]]:
        out: List[List[float]] = []
        batch = 256
        for i in range(0, len(texts), batch):
            chunk = texts[i:i + batch]
            vecs = self.embedder.encode(chunk)
            for v in vecs:
                out.append(v.tolist() if hasattr(v, "tolist") else list(v))
        return out

    def _reconcile_embeddings(self) -> None:
        """Re-embed stored rows when the embedding model/dimension changed.

        Detection: stored model name in ``_cmc_meta`` differs, or any row's
        vector length differs from the live model. Healing: re-encode the
        stored text in place (live + archive) in one transaction; text,
        links, vitality and history are untouched. Skipped for test doubles
        whose dimension cannot be determined.
        """
        dim = _embedder_dim(self.embedder)
        if dim is None:
            return
        with self._lock:
            stored_model = self.get_meta("embedding_model")
            mismatched = 0
            for table in ("events", "events_archive"):
                mismatched += self.conn.execute(  # type: ignore[index]
                    f"SELECT COUNT(*) FROM {table} WHERE len(embedding) <> ?", [dim]
                ).fetchone()[0]
            model_changed = stored_model is not None and stored_model != self.embedding_model_name
            if not mismatched and not model_changed:
                if stored_model is None:
                    self.set_meta("embedding_model", self.embedding_model_name)
                    self.set_meta("embedding_dim", str(dim))
                return
            started = datetime.now(timezone.utc)
            counts = {}
            self.conn.execute("BEGIN TRANSACTION")
            try:
                for table in ("events", "events_archive"):
                    rows = self.conn.execute(
                        f"SELECT event_id, effect_text FROM {table} ORDER BY event_id"
                    ).fetchall()
                    vectors = self._encode_many([r[1] for r in rows]) if rows else []
                    for (event_id, _), vec in zip(rows, vectors):
                        self.conn.execute(
                            f"UPDATE {table} SET embedding = ? WHERE event_id = ?", [vec, event_id]
                        )
                    counts[table] = len(rows)
                self.conn.execute("DELETE FROM _cmc_meta WHERE key IN ('embedding_model', 'embedding_dim')")
                self.conn.execute("INSERT INTO _cmc_meta VALUES ('embedding_model', ?)", [self.embedding_model_name])
                self.conn.execute("INSERT INTO _cmc_meta VALUES ('embedding_dim', ?)", [str(dim)])
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                logger.exception("Embedding migration failed; data left unchanged")
                raise
            self._embedding_cache.clear()
            self.last_migration = {
                "from_model": stored_model or "unknown (legacy)",
                "to_model": self.embedding_model_name,
                "dim": dim,
                "reembedded": counts,
                "at": started.isoformat(),
            }
            self.set_meta("last_migration", str(self.last_migration))
            logger.warning("Embedding migration complete: %s", self.last_migration)

    def _get_cached_embedding(self, text: str) -> List[float]:
        if text in self._embedding_cache:
            self._embedding_cache.move_to_end(text)
            return self._embedding_cache[text]
        encoded = self.embedder.encode(text)
        embedding = encoded.tolist() if hasattr(encoded, "tolist") else list(encoded)
        self._embedding_cache[text] = embedding
        if len(self._embedding_cache) > self._embedding_cache_size:
            self._embedding_cache.popitem(last=False)
        return embedding

    def add_event(self, effect_text: str) -> None:
        self._add_event(effect_text, None)

    def _add_event(self, effect_text: str, idem_key: Optional[str]) -> bool:
        """Three-phase write so slow causal judges never hold the core lock.

        1. Under the lock: dedupe check, embed, snapshot candidate causes.
        2. Without the lock: ask the judge (d1 / LLM network calls).
        3. Under the lock: re-check dedupe, drop candidates archived meanwhile,
           insert the event, queue any review, record the idempotency key.
        """
        if not effect_text or not effect_text.strip():
            raise ValueError("effect_text cannot be empty")
        with self._lock:
            if idem_key and self._idem_seen(idem_key):
                return False
            embedding = self._get_cached_embedding(effect_text)
            potential_causes = self._find_potential_causes(embedding, effect_text)

        cause_id, relationship_text, confidence, judge_name, review = \
            self._decide_cause(effect_text, potential_causes)

        with self._lock:
            if idem_key and self._idem_seen(idem_key):
                return False
            wanted = [i for i in (cause_id, review[0] if review else None) if i is not None]
            live = {r[0] for r in self.conn.execute(
                "SELECT event_id FROM events WHERE event_id IN (SELECT UNNEST(?))",
                [wanted]).fetchall()} if wanted else set()
            if cause_id is not None and cause_id not in live:
                logger.info("Cause %s archived during judging; storing event unlinked", cause_id)
                cause_id = relationship_text = confidence = judge_name = None
            if review is not None and review[0] not in live:
                review = None
            event_id = self._insert_event(effect_text, embedding, cause_id, relationship_text,
                                          confidence, judge_name)
            if review is not None:
                candidate_id, v = review
                self.conn.execute(
                    "INSERT INTO causal_reviews (event_id, candidate_id, probability, p_none, "
                    "p_caused, model, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
                    [event_id, candidate_id, v.probability, v.p_none, v.p_caused, v.model,
                     datetime.now(timezone.utc)],
                )
            if cause_id is not None:
                self._apply_causal_boost(cause_id)
            if idem_key:
                self.conn.execute("INSERT INTO _idempotency VALUES (?, ?, ?)",
                                  [idem_key, CURRENT_AGENT.get(), datetime.now(timezone.utc)])
        return True

    def _decide_cause(self, effect_text: str, potential_causes: List[Tuple[Event, float]]):
        """Pick a cause from the candidate snapshot. May do network I/O; no DB access."""
        cause_id: Optional[int] = None
        relationship_text: Optional[str] = None
        confidence: Optional[float] = None
        judge_name: Optional[str] = None
        review = None

        verdict = None
        if self.judge is not None and potential_causes:
            verdict = self.judge.judge(effect_text, [c.effect_text for c, _ in potential_causes])
            if verdict.decision == "link":
                cause_id = potential_causes[verdict.cause_index][0].event_id
                confidence, judge_name = verdict.probability, verdict.model
                relationship_text = _d1_relationship(verdict.model, verdict.probability)
            elif verdict.decision == "review":
                review = (potential_causes[verdict.cause_index][0].event_id, verdict)

        if cause_id is None and (verdict is None or verdict.decision == "error"):
            # LLM judge, or heuristic fallback (no judge / judge unavailable).
            for cause, score in potential_causes:
                relationship = self._judge_causality(cause, effect_text) if verdict is None else None
                if relationship:
                    cause_id, relationship_text, judge_name = cause.event_id, relationship, self.llm_model
                    break
                if score >= self.soft_link_threshold:
                    cause_id = cause.event_id
                    relationship_text = "Sequential workflow step detected via high semantic correlation"
                    confidence, judge_name = score, "heuristic"
                    logger.info("Soft link enforced (score %.3f) for event %s", score, cause.event_id)
                    break
        return cause_id, relationship_text, confidence, judge_name, review

    def list_reviews(self, status: str = "pending", limit: int = 50) -> List[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT r.event_id, e.effect_text, r.candidate_id, c.effect_text, r.probability, "
                "r.p_none, r.p_caused, r.model, r.status, r.created_at "
                "FROM causal_reviews r LEFT JOIN events e ON e.event_id = r.event_id "
                "LEFT JOIN events c ON c.event_id = r.candidate_id "
                "WHERE r.status = ? ORDER BY r.created_at DESC LIMIT ?",
                [status, limit],
            ).fetchall()
        keys = ("event_id", "event_text", "candidate_id", "candidate_text", "probability",
                "p_none", "p_caused", "model", "status", "created_at")
        return [dict(zip(keys, r)) | {"created_at": str(r[9])} for r in rows]

    def resolve_review(self, event_id: int, candidate_id: int, accept: bool,
                       resolved_by: Optional[str] = None) -> dict:
        """Accept (link) or reject a queued causal verdict. Idempotent per pair."""
        with self._lock:
            row = self.conn.execute(
                "SELECT status, probability, model FROM causal_reviews "
                "WHERE event_id = ? AND candidate_id = ?", [event_id, candidate_id]).fetchone()
            if not row:
                raise KeyError("review not found")
            if row[0] != "pending":
                return {"status": row[0], "changed": False}
            linked = False
            if accept:
                current = self.conn.execute(
                    "SELECT cause_id FROM events WHERE event_id = ?", [event_id]).fetchone()
                exists = self.conn.execute(
                    "SELECT 1 FROM events WHERE event_id = ?", [candidate_id]).fetchone()
                if not current or not exists:
                    raise KeyError("event or candidate no longer live")
                if current[0] is None:
                    self.conn.execute(
                        "UPDATE events SET cause_id = ?, relationship_text = ?, "
                        "causal_confidence = ?, causal_judge = ? WHERE event_id = ?",
                        [candidate_id, f"confirmed by {resolved_by or 'reviewer'}; "
                         f"{row[2]} p={row[1]:.2f}", row[1], f"review:{row[2]}", event_id])
                    self._apply_causal_boost(candidate_id)
                    linked = True
            status = "accepted" if accept else "rejected"
            self.conn.execute(
                "UPDATE causal_reviews SET status = ?, resolved_at = ?, resolved_by = ? "
                "WHERE event_id = ? AND candidate_id = ?",
                [status, datetime.now(timezone.utc), resolved_by, event_id, candidate_id])
        return {"status": status, "changed": True, "linked": linked}

    def query(self, query_text: str) -> str:
        if not query_text or not query_text.strip():
            raise ValueError("query_text cannot be empty")
        query_embedding = self._get_cached_embedding(query_text)
        anchor = self._find_most_relevant_event(query_embedding)
        if not anchor:
            return "No relevant context found in memory."
        chain = self._build_causal_chain(anchor)

        consequences: List[Event] = []
        frontier = anchor
        for _ in range(self.max_consequence_depth):
            row = self.conn.execute(
                "SELECT event_id, timestamp, effect_text, embedding, cause_id, relationship_text "
                "FROM events WHERE cause_id = ? ORDER BY timestamp ASC LIMIT 1",
                [frontier.event_id],
            ).fetchone()
            if not row:
                break
            child = Event(*row)
            if child.event_id in {ev.event_id for ev in chain}:
                break
            consequences.append(child)
            frontier = child

        full_chain = chain + consequences
        self._apply_access_boost([ev.event_id for ev in full_chain])
        return self._format_chain_as_narrative(full_chain)

    def get_context(self, query_text: str) -> str:
        return self.query(query_text)

    def _find_potential_causes(
        self,
        embedding: List[float],
        effect_text: str,
    ) -> List[tuple[Event, float]]:
        """Shortlist recent events by cosine similarity, computed in DuckDB."""
        threshold_time = datetime.now(timezone.utc) - timedelta(hours=self.time_decay_hours)
        rows = self.conn.execute(
            """
            WITH recent AS (
                SELECT event_id, timestamp, effect_text, embedding, cause_id, relationship_text
                FROM events WHERE timestamp > ? ORDER BY timestamp DESC LIMIT 50
            ), scored AS (
                SELECT *, list_cosine_similarity(embedding, ?::DOUBLE[]) AS sim
                FROM recent WHERE len(embedding) = ? AND effect_text <> ?
            )
            SELECT event_id, timestamp, effect_text, embedding, cause_id, relationship_text, sim
            FROM scored
            WHERE sim IS NOT NULL AND NOT isnan(sim) AND sim >= ?
            ORDER BY round(sim, 9) DESC, timestamp DESC, event_id ASC
            LIMIT ?
            """,
            [threshold_time, list(embedding), len(embedding), effect_text,
             self.cause_candidate_threshold, self.max_potential_causes],
        ).fetchall()
        return [(Event(*row[:6]), float(row[6])) for row in rows]

    def _judge_causality(self, cause_event: Event, effect_text: str) -> Optional[str]:
        if not self.llm:
            return None
        prompt = (
            "Consider these two sequential events:\n"
            f"1. \"{cause_event.effect_text}\"\n"
            f"2. \"{effect_text}\"\n\n"
            "Are these steps part of the same workflow? If so, describe the causal link in one sentence. "
            "If not, respond with 'No.'"
        )
        try:
            response = self.llm.chat.completions.create(
                model=self.llm_model,
                messages=[{"role": "user", "content": prompt}],
                temperature=self.llm_temperature,
                max_tokens=120,
            )
            text = str(response.choices[0].message.content).strip()
            if text.lower().startswith("no"):
                return None
            return text
        except Exception as exc:
            logger.warning("LLM causality check failed: %s", exc)
            return None

    def _reserve_event_id(self) -> int:
        row = self.conn.execute("SELECT val FROM _events_seq").fetchone()
        if row:
            next_id = row[0]
            self.conn.execute("UPDATE _events_seq SET val = val + 1")
            return next_id
        next_id = int(datetime.now(timezone.utc).timestamp() * 1000)
        self.conn.execute("INSERT INTO _events_seq VALUES (?)", [next_id + 1])
        return next_id

    def _insert_event(
        self,
        effect_text: str,
        embedding: List[float],
        cause_id: Optional[int],
        relationship_text: Optional[str],
        causal_confidence: Optional[float] = None,
        causal_judge: Optional[str] = None,
    ) -> int:
        event_id = self._reserve_event_id()
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(hours=self.config.MAX_TTL_HOURS)
        self.conn.execute(
            "INSERT INTO events "
            "(event_id, timestamp, effect_text, embedding, cause_id, relationship_text, "
            "vitality, access_count, last_accessed, expires_at, agent, "
            "causal_confidence, causal_judge) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [event_id, now, effect_text, embedding, cause_id, relationship_text,
             1.0, 0, now, expires_at, CURRENT_AGENT.get(), causal_confidence, causal_judge],
        )
        return event_id

    def _apply_causal_boost(self, event_id: int) -> None:
        row = self.conn.execute(
            "SELECT vitality FROM events WHERE event_id = ?", [event_id]
        ).fetchone()
        if not row:
            return
        current_vitality = row[0] if row[0] is not None else 1.0
        new_vitality = min(1.0, current_vitality + self.config.CAUSAL_BOOST)
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(hours=new_vitality * self.config.MAX_TTL_HOURS)
        self.conn.execute(
            "UPDATE events SET vitality = ?, expires_at = ? WHERE event_id = ?",
            [new_vitality, expires_at, event_id],
        )

    def _apply_access_boost(self, event_ids: List[int]) -> None:
        if not event_ids:
            return
        now = datetime.now(timezone.utc)
        for event_id in event_ids:
            row = self.conn.execute(
                "SELECT vitality FROM events WHERE event_id = ?", [event_id]
            ).fetchone()
            if not row:
                continue
            current_vitality = row[0] if row[0] is not None else 1.0
            new_vitality = min(1.0, current_vitality + self.config.ACCESS_BOOST)
            expires_at = now + timedelta(hours=new_vitality * self.config.MAX_TTL_HOURS)
            self.conn.execute(
                "UPDATE events SET vitality = ?, access_count = access_count + 1, "
                "last_accessed = ?, expires_at = ? WHERE event_id = ?",
                [new_vitality, now, expires_at, event_id],
            )

    def run_maintenance_sweep(self) -> dict:
        now = datetime.now(timezone.utc)
        rows = self.conn.execute(
            "SELECT event_id, vitality, last_accessed, timestamp FROM events"
        ).fetchall()

        updates: List[tuple] = []
        to_archive: List[int] = []

        for event_id, vitality, last_accessed, timestamp in rows:
            reference = last_accessed or timestamp
            if reference.tzinfo is None:
                # DuckDB returns TIMESTAMP as naive local time; convert to UTC-aware before delta
                reference = reference.astimezone(timezone.utc)
            hours_elapsed = (now - reference).total_seconds() / 3600
            current_vitality = vitality if vitality is not None else 1.0
            new_vitality = current_vitality * math.exp(-self.config.DECAY_RATE * hours_elapsed)
            new_expires_at = now + timedelta(hours=new_vitality * self.config.MAX_TTL_HOURS)

            if new_vitality < self.config.ARCHIVE_THRESHOLD:
                to_archive.append(event_id)
            else:
                updates.append((new_vitality, new_expires_at, event_id))

        for new_vitality, new_expires_at, event_id in updates:
            self.conn.execute(
                "UPDATE events SET vitality = ?, expires_at = ? WHERE event_id = ?",
                [new_vitality, new_expires_at, event_id],
            )

        for event_id in to_archive:
            self.conn.execute(
                "INSERT INTO events_archive "
                "(event_id, timestamp, effect_text, embedding, cause_id, relationship_text, "
                "vitality, access_count, last_accessed, expires_at, archived_at, archive_reason, agent, "
                "causal_confidence, causal_judge) "
                "SELECT event_id, timestamp, effect_text, embedding, cause_id, relationship_text, "
                "vitality, access_count, last_accessed, expires_at, ?, 'vitality_expired', agent, "
                "causal_confidence, causal_judge "
                "FROM events WHERE event_id = ?",
                [now, event_id],
            )
            self.conn.execute("DELETE FROM events WHERE event_id = ?", [event_id])

        stats = self.conn.execute(
            "SELECT MIN(vitality), MAX(vitality), AVG(vitality), COUNT(*) FROM events"
        ).fetchone()

        live_count = stats[3]  # type: ignore[index]
        return {
            "scanned": len(rows),
            "updated": len(updates),
            "archived": len(to_archive),
            "live_count": live_count,
            "vitality_min": round(stats[0], 4) if live_count > 0 else None,  # type: ignore[index]
            "vitality_max": round(stats[1], 4) if live_count > 0 else None,  # type: ignore[index]
            "vitality_mean": round(stats[2], 4) if live_count > 0 else None,  # type: ignore[index]
        }

    def _get_event_by_id(self, event_id: int) -> Optional[Event]:
        row = self.conn.execute(
            "SELECT event_id, timestamp, effect_text, embedding, cause_id, relationship_text "
            "FROM events WHERE event_id = ?",
            [event_id],
        ).fetchone()
        return Event(*row) if row else None

    def _find_most_relevant_event(self, embedding: List[float]) -> Optional[Event]:
        """Best anchor by similarity x vitality, ranked inside DuckDB."""
        row = self.conn.execute(
            """
            WITH scored AS (
                SELECT event_id, timestamp, effect_text, embedding, cause_id, relationship_text,
                       list_cosine_similarity(embedding, ?::DOUBLE[]) AS sim,
                       COALESCE(vitality, 1.0) AS vit
                FROM events WHERE len(embedding) = ?
            )
            SELECT event_id, timestamp, effect_text, embedding, cause_id, relationship_text,
                   sim * (0.7 + 0.3 * vit) AS score
            FROM scored
            WHERE sim IS NOT NULL AND NOT isnan(sim)
            ORDER BY round(score, 9) DESC, timestamp DESC, event_id DESC
            LIMIT 1
            """,
            [list(embedding), len(embedding)],
        ).fetchone()
        if row and float(row[6]) >= self.similarity_threshold:
            return Event(*row[:6])
        return None

    def _build_causal_chain(self, anchor: Event) -> List[Event]:
        chain: List[Event] = [anchor]
        visited = {anchor.event_id}
        current = anchor
        while current.cause_id is not None:
            cause = self._get_event_by_id(current.cause_id)
            if not cause or cause.event_id in visited:
                break
            chain.insert(0, cause)
            visited.add(cause.event_id)
            current = cause
        return chain

    def _format_chain_as_narrative(self, chain: List[Event]) -> str:
        if not chain:
            return "No causal chain found."

        def clause(text: str) -> str:
            return text.strip().rstrip(".").rstrip()

        narrative = f"Initially, {clause(chain[0].effect_text)}."
        periodic = []
        for idx, event in enumerate(chain[1:], start=1):
            rel = f" ({event.relationship_text})" if event.relationship_text else ""
            if idx == 1:
                periodic.append(f"This led to {clause(event.effect_text)}{rel}.")
            else:
                periodic.append(f"Which in turn caused {clause(event.effect_text)}{rel}.")
        if periodic:
            narrative += " " + " ".join(periodic)
        return narrative

    def query_as_ref(self, query_text: str, ref_id: str = "CR-001") -> dict:
        """Query memory and wrap the result as a vcL2L CONTEXT_REF ref dict.

        Returns an error dict if no context is found or if the vcL2L library is
        unavailable, otherwise returns the make_ref() dict.
        """
        result = self.query(query_text)
        no_context_phrases = ("No relevant context", "No causal chain")
        if not result or any(phrase in result for phrase in no_context_phrases):
            return {"error": "no_context", "message": result}
        if _make_ref is None:
            return {"error": "vcl2l_unavailable", "message": "vcL2L library could not be imported"}
        return _make_ref(ref_id, "tool_output", result[:256], resolved=True, staleness="fresh")

    def add_event_chain(self, chain_wire: dict) -> dict:
        """Accept a vcL2L wire-format chain, extract the key learning step, and
        store it as a causal memory event.

        Returns a result dict with keys ``event_id``, ``extracted_text``, and
        ``chain_id`` on success, or an error dict on failure.
        """
        if not isinstance(chain_wire, dict) or "frames" not in chain_wire:
            return {"error": "invalid_chain", "message": "chain_wire must be a dict with a 'frames' key"}

        if _VALIDATION_AVAILABLE and _validate_chain is not None:
            ok, errors = _validate_chain(chain_wire)
            if not ok:
                return {"error": "invalid_chain", "message": str(errors)}

        frames = chain_wire["frames"]
        reasoning_frame = next(
            (f for f in frames if f.get("opcode") == "REASONING_TRACE"), None
        )
        if reasoning_frame is None:
            return {
                "error": "missing_reasoning_trace",
                "message": "chain must contain REASONING_TRACE frame",
            }

        steps = reasoning_frame.get("steps", [])
        # Prefer a step flagged "learning", fall back to first step
        learning_step = next(
            (s for s in steps if "learning" in s.get("flags", [])), None
        )
        chosen_step = learning_step if learning_step is not None else (steps[0] if steps else None)
        if chosen_step is None:
            return {"error": "missing_reasoning_trace", "message": "REASONING_TRACE frame has no steps"}

        # Schema field is "output"; accept "description" as a fallback for
        # hand-crafted chains that pre-date the strict schema enforcement.
        event_text = chosen_step.get("output") or chosen_step.get("description", "")
        self.add_event(event_text)

        chain_id = chain_wire.get("_chain_id", "unknown")
        return {"event_id": None, "extracted_text": event_text, "chain_id": chain_id}

    def add_event_once(self, effect_text: str, idempotency_key: Optional[str] = None) -> bool:
        """Add an event unless ``idempotency_key`` was already used.

        Returns True if the event was stored, False if it was a duplicate
        retry. Without a key this behaves exactly like ``add_event``.
        """
        if not idempotency_key:
            self.add_event(effect_text)
            return True
        key = str(idempotency_key).strip()[:200]
        if not key:
            raise ValueError("idempotency_key cannot be blank")
        return self._add_event(effect_text, f"{CURRENT_AGENT.get() or ''}:{key}")

    def _idem_seen(self, scoped: str) -> bool:
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS _idempotency ("
            "key VARCHAR PRIMARY KEY, agent VARCHAR, created_at TIMESTAMP NOT NULL)"
        )
        return self.conn.execute(
            "SELECT 1 FROM _idempotency WHERE key = ?", [scoped]).fetchone() is not None

    def stats(self) -> dict:
        """Counts and vitality summary for health/monitoring."""
        with self._lock:
            total = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]  # type: ignore[index]
            linked = self.conn.execute(  # type: ignore[index]
                "SELECT COUNT(*) FROM events WHERE cause_id IS NOT NULL"
            ).fetchone()[0]
            archived = self.conn.execute("SELECT COUNT(*) FROM events_archive").fetchone()[0]  # type: ignore[index]
            pending = self.conn.execute(  # type: ignore[index]
                "SELECT COUNT(*) FROM causal_reviews WHERE status = 'pending'").fetchone()[0]
            agents = self.conn.execute(
                "SELECT COALESCE(agent, '(unattributed)'), COUNT(*) FROM events "
                "GROUP BY 1 ORDER BY 2 DESC"
            ).fetchall()
        return {
            "total_events": total,
            "linked_events": linked,
            "orphan_events": total - linked,
            "archived_events": archived,
            "embedding_model": self.embedding_model_name,
            "events_by_agent": {a: n for a, n in agents},
            "pending_reviews": pending,
        }

    def ping(self) -> bool:
        """Cheap database liveness probe."""
        try:
            with self._lock:
                return self.conn.execute("SELECT 1").fetchone()[0] == 1  # type: ignore[index]
        except Exception:
            return False

    def snapshot_to(self, dest_path: str) -> dict:
        """Write a consistent, standalone copy of the database to ``dest_path``.

        Uses ``COPY FROM DATABASE`` under the core lock, so the snapshot is
        transactionally consistent while the live DB stays open.
        """
        if os.path.exists(dest_path):
            raise FileExistsError(dest_path)
        alias = "cmc_snap"
        with self._lock:
            self.conn.execute("CHECKPOINT")
            current = self.conn.execute("SELECT current_database()").fetchone()[0]  # type: ignore[index]
            self.conn.execute(f"ATTACH '{dest_path}' AS {alias}")
            try:
                self.conn.execute(f'COPY FROM DATABASE "{current}" TO {alias}')
                counts = {
                    t: self.conn.execute(f"SELECT COUNT(*) FROM {alias}.{t}").fetchone()[0]  # type: ignore[index]
                    for t in ("events", "events_archive")
                }
                live = {
                    t: self.conn.execute(f'SELECT COUNT(*) FROM "{current}".{t}').fetchone()[0]  # type: ignore[index]
                    for t in ("events", "events_archive")
                }
            finally:
                self.conn.execute(f"DETACH {alias}")
        if counts != live:
            raise RuntimeError(f"snapshot verification failed: snapshot {counts} != live {live}")
        return {"path": dest_path, "counts": counts, "bytes": os.path.getsize(dest_path)}

    def close(self) -> None:
        try:
            self.conn.execute("CHECKPOINT")
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass

    def __del__(self):
        self.close()


def _locked(fn):
    import functools

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        lock = getattr(self, "_lock", None)
        if lock is None:
            return fn(self, *args, **kwargs)
        with lock:
            return fn(self, *args, **kwargs)
    return wrapper


# add_event / add_event_chain lock internally (judge calls run outside the lock).
for _name in ("query", "run_maintenance_sweep", "query_as_ref"):
    setattr(CausalMemoryCore, _name, _locked(getattr(CausalMemoryCore, _name)))
