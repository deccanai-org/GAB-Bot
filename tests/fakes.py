"""Stand-ins for the embedding model and the reranker: tests never download or load a real model.

Words are grouped into concepts. The fake embedder maps a text to the concepts it mentions, so two
texts about the same thing are close even when they share no word; the fake reranker scores a
passage by the concepts it shares with the question.
"""

from __future__ import annotations

import math

CONCEPTS = (
    {"password", "passcode", "pin", "login", "credential"},
    {"reset", "recovery", "recover", "lost", "forgot", "forgotten", "regain"},
    {"invoice", "billing", "payment", "receipt"},
    {"recording", "record", "screencast", "video"},
)
DIM = 384  # the size the sqlite-vec / pgvector indexes are built for


def _concepts(text: str) -> list[int]:
    words = {w.strip(".,?!\"'()").lower() for w in text.split()}
    return [i for i, group in enumerate(CONCEPTS) if words & group]


class FakeEmbedder:
    model_name = "fake-embedder"

    def __init__(self):
        self.embedded: list[str] = []  # every passage text embedded, to count the work done

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * DIM
        for index in _concepts(text):
            vector[index] = 1.0
        # a little text-specific noise keeps different texts from being identical vectors
        vector[10 + len(text) % 50] += 0.05
        norm = math.sqrt(sum(x * x for x in vector))
        return [x / norm for x in vector]

    def passages(self, texts):
        self.embedded.extend(texts)
        return [self._vector(t) for t in texts]

    def query(self, text):
        return self._vector(text)


class FakeReranker:
    model_name = "fake-reranker"

    def __init__(self):
        self.calls = 0

    def score(self, query, passages):
        self.calls += 1
        wanted = set(_concepts(query))
        words = {w.strip(".,?!").lower() for w in query.split() if len(w) > 3}

        def score(passage):
            if wanted & set(_concepts(passage)):
                return 8.0
            shared = sum(1 for w in words if w in passage.lower())
            return -9.0 + 12.0 * shared / max(1, len(words))  # a shared-words fallback

        return [score(p) for p in passages]


class BrokenEmbedder(FakeEmbedder):
    def query(self, text):
        raise RuntimeError("model crashed")
