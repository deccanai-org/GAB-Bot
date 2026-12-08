"""The semantic half of retrieval: one shared embedding model, a reranker, and the vector index.

* `models` loads the fastembed embedder (bge-small) and the cross-encoder reranker lazily, once
  per process. search.FaqSearch and the store's indexer use the same embedder object, so the
  model is in memory once. A model that cannot load is logged once and reported as None: retrieval
  then behaves exactly like the keyword-only version.
* `VectorIndex` holds the embedding of every live chunk of one KnowledgeBase. Embeddings come from
  the knowledge store's chunks table (the admin side wrote them when a document was published;
  sqlite-vec or pgvector answers the nearest-neighbour query) and only chunks the store does not
  have yet are embedded here, in memory.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

DEFAULT_EMBEDDER = "BAAI/bge-small-en-v1.5"
DEFAULT_RERANKER = "Xenova/ms-marco-MiniLM-L-6-v2"
PROJECT_ROOT = Path(__file__).resolve().parent.parent


class FastReranker:
    """fastembed's cross-encoder on the CPU. It reads (question, passage) pairs together, which is
    far better than embeddings at telling a real answer from a merely related passage."""

    def __init__(self, model_name: str, cache_dir: Path):
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        self.model_name = model_name
        self.model = TextCrossEncoder(
            model_name=model_name, cache_dir=str(cache_dir), threads=1, local_files_only=True
        )

    def score(self, query: str, passages: list[str]) -> list[float]:
        return [float(x) for x in self.model.rerank(query, passages, batch_size=8)]


class Models:
    """Process-wide, lazily loaded models. Tests call `install` with fakes or `disable`."""

    def __init__(self):
        self._lock = threading.Lock()
        self.reset()

    def reset(self, disabled: bool = False) -> None:
        self.disabled = disabled
        self.embedder_name = DEFAULT_EMBEDDER
        self.reranker_name = DEFAULT_RERANKER
        self.cache_dir = PROJECT_ROOT / "models"
        self._embedder = None
        self._reranker = None
        self._embedder_failed = False
        self._reranker_failed = False

    def configure(self, embedder: str, cache_dir: Path, reranker: str | None = None) -> None:
        with self._lock:
            if (embedder, Path(cache_dir)) != (self.embedder_name, self.cache_dir):
                self._embedder, self._embedder_failed = None, False
            self.embedder_name, self.cache_dir = embedder, Path(cache_dir)
            if reranker is not None and reranker != self.reranker_name:
                self.reranker_name = reranker
                self._reranker, self._reranker_failed = None, False

    def install(self, embedder=None, reranker=None) -> None:
        with self._lock:
            self.disabled = False
            self._embedder, self._reranker = embedder, reranker
            self._embedder_failed = embedder is None
            self._reranker_failed = reranker is None

    def embedder(self):
        with self._lock:
            if self._embedder is None and not self._embedder_failed and not self.disabled:
                from .search import FastEmbedder

                try:
                    self._embedder = FastEmbedder(self.embedder_name, self.cache_dir)
                except Exception:
                    self._embedder_failed = True
                    log.exception(
                        "Could not load the embedding model %s; retrieval uses keywords only",
                        self.embedder_name,
                    )
            return self._embedder

    def reranker(self):
        with self._lock:
            if self._reranker is None and not self._reranker_failed and not self.disabled:
                try:
                    self._reranker = FastReranker(self.reranker_name, self.cache_dir)
                except Exception:
                    self._reranker_failed = True
                    log.exception(
                        "Could not load the reranker %s; retrieval skips reranking",
                        self.reranker_name,
                    )
            return self._reranker


models = Models()


class VectorIndex:
    """Embeddings of the live chunks for one KnowledgeBase, and nearest-neighbour search."""

    NATIVE_K = 80

    def __init__(self, store=None):
        self.store = store
        self._lock = threading.Lock()
        self._signature: tuple | None = None
        self._model = ""
        self._live: dict[str, str] = {}  # chunk id -> content hash
        self._stored: set[str] = set()  # hashes the store holds (searched there)
        self._memory: dict[str, list[float]] = {}  # hash -> vector, for chunks searched here
        self._matrix = np.zeros((0, 0), dtype=np.float32)
        self._ids: list[str] = []
        self._native_ok = True

    def prepare(self, chunks) -> bool:
        """Make every live chunk searchable. False when there is no embedding model."""
        embedder = models.embedder()
        if embedder is None:
            return False
        signature = (embedder.model_name, tuple((c.id, c.hash) for c in chunks))
        with self._lock:
            if signature == self._signature:
                return True
            self._model = embedder.model_name
            self._live = {c.id: c.hash for c in chunks}
            hashes = {c.hash for c in chunks}
            self._stored = set()
            if self.store is not None:
                found = getattr(self.store, "stored_hashes", lambda *_: set())(self._model, hashes)
                self._stored = set(found) & hashes
            self._native_ok = bool(self._stored)
            self._fill_memory(chunks, embedder, hashes)
            self._signature = signature
        return True

    def _fill_memory(self, chunks, embedder, hashes) -> None:
        memory = {h: v for h, v in self._memory.items() if h in hashes and h not in self._stored}
        needed = {
            c.hash: c.text for c in chunks if c.hash not in memory and c.hash not in self._stored
        }
        if needed:
            vectors = embedder.passages(list(needed.values()))
            memory.update(zip(needed, vectors))
        self._memory = memory
        self._rebuild_matrix()

    def _rebuild_matrix(self) -> None:
        ids = [i for i, h in self._live.items() if h in self._memory]
        self._ids = ids
        self._matrix = (
            np.asarray([self._memory[self._live[i]] for i in ids], dtype=np.float32)
            if ids
            else np.zeros((0, 0), dtype=np.float32)
        )

    def _load_stored_into_memory(self) -> None:
        """No native vector search in this database: compare the stored embeddings here."""
        loaded = self.store.chunk_vectors(self._model, self._stored)
        self._memory.update(loaded)
        self._stored -= set(loaded)
        self._native_ok = False
        self._rebuild_matrix()

    def search(self, question: str, k: int = 40) -> list[tuple[str, float]]:
        """[(chunk id, cosine similarity)] best first, over the live chunks."""
        embedder = models.embedder()
        if embedder is None:
            return []
        query = np.asarray(embedder.query(question), dtype=np.float32)
        with self._lock:
            scores: dict[str, float] = {}
            if self._stored and self._native_ok:
                rows = self.store.nearest_chunks(self._model, query.tolist(), self.NATIVE_K)
                if rows is None:
                    self._load_stored_into_memory()
                else:
                    for row in rows:
                        ident = row["chunk_id"]
                        if self._live.get(ident) == row["content_hash"]:
                            scores[ident] = float(row["similarity"])
            if len(self._ids) and self._matrix.shape[1] == query.shape[0]:
                for ident, value in zip(self._ids, (self._matrix @ query).tolist()):
                    scores[ident] = value
        return sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:k]
