"""Embedding backends for the Causal Memory Core.

Two backends, chosen by model name (override with ``EMBEDDING_BACKEND``):

* ``model2vec`` (default) - static embeddings such as ``minishlab/blink-8M``.
  No PyTorch, ~150 MB RSS, sub-second load, microsecond encodes.
* ``sentence-transformers`` - any transformer model (``all-MiniLM-L6-v2``...).
  Optional dependency; only imported when selected.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

logger = logging.getLogger(__name__)

STATIC_PREFIXES = ("minishlab/",)


def backend_for(model_name: str) -> str:
    forced = os.getenv("EMBEDDING_BACKEND", "").strip().lower()
    if forced in ("model2vec", "sentence-transformers"):
        return forced
    return "model2vec" if model_name.startswith(STATIC_PREFIXES) else "sentence-transformers"


def load_embedder(model_name: str) -> Any:
    """Return an object with ``encode(text_or_list)`` for ``model_name``."""
    backend = backend_for(model_name)
    if backend == "model2vec":
        from model2vec import StaticModel

        model = StaticModel.from_pretrained(model_name)
        logger.info("Embedder: model2vec %s (dim %s)", model_name, getattr(model, "dim", "?"))
        return model
    try:
        from sentence_transformers import SentenceTransformer as _ST
    except ImportError as exc:  # pragma: no cover - depends on install
        raise RuntimeError(
            f"EMBEDDING_MODEL={model_name!r} needs sentence-transformers "
            "(pip install sentence-transformers), or use a minishlab/* model"
        ) from exc
    logger.info("Embedder: sentence-transformers %s", model_name)
    return _ST(model_name)


def embedder_dim(embedder: Any) -> Optional[int]:
    """Best-effort output dimension; ``None`` for mocks/unknown objects."""
    dim = getattr(embedder, "dim", None)
    if isinstance(dim, int) and not isinstance(dim, bool):
        return dim
    fn = getattr(embedder, "get_sentence_embedding_dimension", None)
    if callable(fn):
        try:
            value = fn()
        except Exception:
            return None
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def default_similarity_threshold(model_name: str) -> float:
    """Calibrated query-anchor threshold per backend.

    Benchmarked on the CMC workflow set: blink-8M scores real matches
    0.26-0.70 and off-topic queries 0.08-0.12, so 0.25 separates them.
    MiniLM keeps its historical 0.5.
    """
    return 0.25 if backend_for(model_name) == "model2vec" else 0.5
