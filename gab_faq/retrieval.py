"""Whole-approved-corpus retrieval with local synonyms and explicit evidence policy.

Keyword BM25 (curated synonyms, role and summary penalties, exact-title match) and vector cosine
similarity each rank the approved chunks; reciprocal rank fusion merges the two rankings and a
cross-encoder reranks the best of them. A paraphrase that shares no words with an entry can then
still be found, while an unrelated question still gets no evidence. Without the embedding model or
the reranker the keyword-only behaviour is used unchanged (see `LocalRetriever.retrieve`).
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
from dataclasses import dataclass

from .rag import models
from .search import split_entries, with_thread_context, words

log = logging.getLogger(__name__)

# Hybrid tuning, set on tests/eval (scripts/eval_hybrid.py).
RRF_K = 60  # reciprocal rank fusion damping
POOL = 20  # candidates the reranker reads
VECTOR_TOP = 30  # nearest chunks taken from the vector index
VECTOR_FLOOR = 0.30  # cosine below this is not a neighbour worth fusing
RERANK_CHARS = 1500  # passage text the reranker reads
# Cross-encoder logits (ms-marco-MiniLM): above RERANK_ACCEPT a passage answers the question on its
# own; between RERANK_FLOOR and RERANK_ACCEPT it counts only when the keywords agree.
RERANK_ACCEPT = -2.0
RERANK_FLOOR = -8.0
RERANK_MARGIN = 6.0  # keep candidates within this of the best reranker score
# The reranker does not know the asker's role or that a checklist entry sums up others; these
# subtract what the keyword score's role and summary penalties would have.
ROLE_PENALTY = 1.5
SUMMARY_PENALTY = 3.0

# Curated vocabulary mappings, not extra project facts. Expand both documents and queries.
SYNONYMS = (
    (
        "record recording recorded video screencast screencap footage obs clipchamp capture capturing captured",
        "record screen",
    ),
    ("artifact artifacts artefact artefacts deliverable deliverables output outputs", "artefact"),
    ("nudge nudges remind reminders retry retries attempts", "nudge"),
    ("refresh refreshed reload reloaded reopen reopened", "reload"),
    ("lag latency slow delays delay wait waiting", "latency wait"),
    ("1st first initial", "first"),
    ("2nd second", "second"),
    ("picker dropdown selection choose pick", "select model"),
    ("followup followups follow-up follow-ups", "follow prompt"),
    ("seed opening", "seed"),
    ("persona login email credential credentials", "account persona"),
    ("upload attach attachment submit submission", "upload submit"),
    ("score scores scoring rating ratings rate", "rating score"),
    ("link links url urls share sharing", "share link"),
    # "link chatgpt to my drive" means connecting it to Workspace, not sharing a chat link.
    (
        "connect connected connection plugin plugins workspace link linking linked drive",
        "connect workspace",
    ),
    ("erase remove delete deleted deleting wipe wiping wiped", "delete"),
    ("turn turns message messages", "turn"),
    # Found live: "an earlier chat" never matched "old conversation", "bad" never "unacceptable".
    ("chat chats", "conversation"),
    ("earlier previous prior past older", "old"),
    ("bad poor weak wrong rejected", "unacceptable"),
    # Phase 6.2 hard-refusal entry (U4): "the model refused to make a picture of kids".
    ("refuse refused refuses refusing refusal refusals punt punted punts", "refusal"),
    # Not "minor": rating entries say "minor issues", which must not pull in the refusal entry.
    ("kid kids child children", "children"),
    ("photo photos picture pictures", "photo"),
)


# Words too generic to steer the retry search on their own ("what's a GOOD pasta recipe").
GENERIC_TERMS = frozenset(
    words(
        "good best great nice bad make made need needed get got thing things stuff way help know "
        "use using used want like tell give take try see look today now able sure really already"
    )
)


def terms(text):
    result = words(text)
    raw = set(re.findall(r"[a-z0-9]+(?:-[a-z]+)?", text.lower()))
    for variants, canonical in SYNONYMS:
        if raw.intersection(variants.split()):
            result.extend(words(canonical))
    return result


def targeted_query(question, history=None):
    return " ".join(dict.fromkeys(terms(with_thread_context(question, history))))[:180]


# Terms that on their own show a question is about the GAB project.
GAB_TERMS_RE = re.compile(
    r"\b(?:gab|gigi|annotat\w*|qc|qm|task\w*|persona|debug|arte?facts?|turns?|rubrics?|seed|sxs"
    r"|gemini|chatgpt|reset|expiry|queue|cosmo|playground|throttl\w*)\b"
    r"|\bproduct\s*[ab]\b|\bphase\s*6",
    re.IGNORECASE,
)
# Evaluation and writing vocabulary: relevant to GAB work, but common elsewhere too ("score").
EVALUATION_TERMS_RE = re.compile(
    r"\b(?:justif\w*|ratings?|scor\w*|criteri\w*|dimensions?|evaluat\w*|preferences?|intent"
    r"|key\s+turn|nudg\w*|follow[\s-]?ups?|l[12]|taxonomy|screen|record\w*"
    r"|conversation\s+(?:json|context))\b",
    re.IGNORECASE,
)


def is_gab_question(question, history=None, *, broad=False):
    """Whether a question is about GAB work. A generic shared word such as "model" is not enough.

    broad=True also accepts evaluation and writing vocabulary: enough to let the model decide
    (it may still say "unrelated"), not enough to hand a question to staff on its own."""
    text = with_thread_context(question, history)
    return bool(GAB_TERMS_RE.search(text) or (broad and EVALUATION_TERMS_RE.search(text)))


@dataclass(frozen=True)
class Candidate:
    entry: object
    score: float
    coverage: float


@dataclass
class Evidence:
    candidates: list[Candidate]
    required_ids: set[str]
    problem: str = ""
    clarification: str = ""
    exact: bool = False


class LocalRetriever:
    def __init__(self, knowledge):
        self.knowledge = knowledge

    def targeted_query(self, question, role="unknown", history=None):
        """The one local retry after a miss: only the question's terms (and their curated
        synonyms) that occur in approved FAQ entry TITLES for this role, falling back to entry
        text. Incidental words ("still", "capture") otherwise dilute coverage and hide the entry
        whose title is about the actual subject ("screen recording")."""
        self.knowledge.reload_if_changed()
        entries = [
            entry
            for document in self.knowledge.documents_for(role)
            for entry in split_entries(document)
            if entry.audience != "qm" or role == "qm"
        ]
        wanted = [
            term
            for term in dict.fromkeys(terms(with_thread_context(question, history)))
            if term not in GENERIC_TERMS
        ]
        for field in ("title", "text"):
            vocabulary = {term for entry in entries for term in terms(getattr(entry, field))}
            kept = [term for term in wanted if term in vocabulary]
            if kept:
                return " ".join(kept)[:180]
        return ""

    def _hybrid(self, question, query, entries, ranked, exact_ids, role, limit):
        """Candidates from keywords + vectors fused and reranked, [] when none is relevant enough,
        or None when the models are unavailable (the caller then uses the keyword ranking)."""
        if models.embedder() is None or models.reranker() is None:
            return None
        try:
            return self._fuse(query, entries, ranked, exact_ids, role, limit)
        except Exception:
            log.exception("Hybrid retrieval failed; using keyword search only")
            return None

    def _fuse(self, query, entries, ranked, exact_ids, role, limit):
        by_id = {e.id: e for e in entries}
        vectors = self.knowledge.vectors
        if not vectors.prepare(self.knowledge.all_chunks()):
            return None
        near = [
            (ident, sim)
            for ident, sim in vectors.search(query, VECTOR_TOP * 2)
            if ident in by_id and sim >= VECTOR_FLOOR
        ][:VECTOR_TOP]
        fused: dict[str, float] = {}
        for rank, candidate in enumerate(ranked, 1):
            fused[candidate.entry.id] = 1 / (RRF_K + rank)
        for rank, (ident, _) in enumerate(near, 1):
            fused[ident] = fused.get(ident, 0) + 1 / (RRF_K + rank)
        for ident in exact_ids:
            fused[ident] = fused.get(ident, 0) + 1
        pool = sorted(fused, key=lambda ident: (-fused[ident], ident))[:POOL]
        if not pool:
            return []
        passages = [f"{by_id[i].title}" + chr(10) + by_id[i].body for i in pool]
        passages = [text[:RERANK_CHARS] for text in passages]
        scores = models.reranker().score(query, passages)
        lowered = query.lower()
        adjusted = {}
        for ident, value in zip(pool, scores):
            entry = by_id[ident]
            if (
                entry.audience in {"annotator", "qc"}
                and role in {"annotator", "qc"}
                and entry.audience != role
            ):
                value -= ROLE_PENALTY
            if entry.triggers and not any(t in lowered for t in entry.triggers):
                value -= SUMMARY_PENALTY
            adjusted[ident] = value
        order = sorted(pool, key=lambda i: (i not in exact_ids, -adjusted[i], -fused[i], i))
        top = adjusted[order[0]]
        keyword_ok = bool(ranked) and ranked[0].coverage >= 0.32
        if not exact_ids and top < RERANK_ACCEPT and not (keyword_ok and top >= RERANK_FLOOR):
            return []
        coverage = {c.entry.id: c.coverage for c in ranked}
        kept = [
            i
            for i in order
            if i in exact_ids or adjusted[i] >= max(top - RERANK_MARGIN, RERANK_FLOOR)
        ]
        return [
            Candidate(
                by_id[i],
                100 * (i in exact_ids) + 1 / (1 + math.exp(-max(-30.0, min(30.0, adjusted[i])))),
                1.0 if i in exact_ids else coverage.get(i, 0.0),
            )
            for i in kept[:limit]
        ]

    def retrieve(self, question, role="unknown", history=None, limit=6):
        # Reload failure is deliberately propagated: stale evidence must not look current.
        self.knowledge.reload_if_changed()
        visible = {d.path.name for d in self.knowledge.documents_for(role)}
        chunks = [c for c in self.knowledge.all_chunks() if c.doc in visible]
        all_entries = [c.entry for c in chunks if c.entry.audience != "qm" or role == "qm"]
        # Instruction-override attempts are refused before retrieval (policy.py); text here is data.
        ids = [entry.id for entry in all_entries]
        if len(ids) != len(set(ids)):
            return Evidence([], set(), "Duplicate FAQ IDs require source review")
        entries = [e for e in all_entries if e.status in {"current", "conflicting"}]
        index = {e.id: e for e in entries}
        superseded = {old for e in entries for old in e.supersedes}
        entries = [e for e in entries if e.id not in superseded]
        query = with_thread_context(question, history)
        q = Counter(terms(query))
        if not q or not entries:
            return Evidence([], set())
        docs = [Counter(terms(e.text)) for e in entries]
        df = Counter(t for doc in docs for t in doc)
        n = len(docs)
        avg = sum(sum(doc.values()) for doc in docs) / max(1, n)
        idf = {t: math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) for t in q}
        total = sum(idf.values())
        ranked = []

        def normalize(text):
            return " ".join(re.findall(r"[a-z0-9]+", text.lower()))

        exact_ids = {e.id for e in entries if normalize(e.title) == normalize(question)}
        for e, doc in zip(entries, docs):
            length = sum(doc.values())
            score = sum(
                idf[t] * doc[t] * 2.2 / (doc[t] + 1.2 * (0.25 + 0.75 * length / avg))
                for t in q
                if doc[t]
            )
            coverage = sum(idf[t] for t in q if doc[t]) / total if total else 0
            title_overlap = len(set(terms(e.title)) & set(q)) / max(1, len(set(q)))
            score *= 1 + 0.6 * title_overlap
            if (
                e.audience in {"annotator", "qc"}
                and role in {"annotator", "qc"}
                and e.audience != role
            ):
                score *= 0.75
            if e.triggers and not any(t in query.lower() for t in e.triggers):
                score *= 0.5
            if e.id in exact_ids:
                score += 100
                coverage = 1
            # An unknown question cannot be made relevant by filling unused prompt space.
            if score > 0 and coverage >= 0.18:
                ranked.append(Candidate(e, score, coverage))
        ranked.sort(key=lambda c: (-c.score, c.entry.id))
        selected = self._hybrid(question, query, entries, ranked, exact_ids, role, limit)
        if selected is None:  # no models, or they failed: keyword-only, exactly as before
            if not ranked or (ranked[0].coverage < 0.32 and not exact_ids):
                return Evidence([], set())
            best = ranked[0].score
            selected = [c for c in ranked if c.score >= best * 0.30][:limit]
        elif not selected:
            return Evidence([], set())
        best = selected[0].score
        required = set()
        visiting = set()

        def include(entry):
            if entry.id in visiting:
                raise ValueError("Cyclic required FAQ evidence")
            visiting.add(entry.id)
            for ident in entry.requires:
                if ident not in index or ident in superseded:
                    raise ValueError("Required current FAQ evidence is unavailable")
                if ident not in required:
                    required.add(ident)
                    include(index[ident])
            visiting.remove(entry.id)

        try:
            for candidate in list(selected):
                include(candidate.entry)
        except ValueError as error:
            return Evidence([], set(), str(error))
        present = {c.entry.id for c in selected}
        selected.extend(Candidate(index[ident], best, 1) for ident in sorted(required - present))
        claims = {}
        for candidate in selected:
            for key, value in candidate.entry.claims:
                claims.setdefault(key, set()).add(value)
        conflicts = sorted(key for key, values in claims.items() if len(values) > 1)
        for entry in entries:
            for key, value in entry.claims:
                if key in claims:
                    claims[key].add(value)
        conflicts = sorted(key for key, values in claims.items() if len(values) > 1)
        if conflicts or any(c.entry.status == "conflicting" for c in selected):
            return Evidence(
                [], set(), "Unresolved current-source conflict: " + ", ".join(conflicts)
            )
        return Evidence(selected, required, exact=bool(exact_ids))
