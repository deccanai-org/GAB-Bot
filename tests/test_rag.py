"""Hybrid retrieval with fake models: a paraphrase is found, an unrelated question is not, and a
model that is missing or broken leaves the keyword-only behaviour untouched."""

import pytest

from gab_faq.knowledge import KnowledgeBase
from gab_faq.rag import models
from gab_faq.retrieval import LocalRetriever

from .fakes import BrokenEmbedder, FakeEmbedder, FakeReranker

FAQ = """---
title: Account help
audience: all
---
A1. How do I reset my password?
Open settings and choose the recovery option to receive an emailed link.
A2. Where do I send the invoice?
Use the billing portal and attach the receipt.
A3. Is screen recording needed?
Yes, record the whole task from start to finish.
"""

REFERENCE = """---
title: Style guide
kind: reference
audience: all
---
# Tone
Write short sentences and keep answers friendly.
"""


@pytest.fixture
def kb(tmp_path):
    (tmp_path / "account.md").write_text(FAQ, encoding="utf-8")
    return KnowledgeBase(tmp_path)


def ids(evidence):
    return [c.entry.id for c in evidence.candidates]


def test_a_paraphrase_with_no_shared_keywords_is_found(kb):
    question = "I lost my passcode and cannot get back in"
    assert ids(LocalRetriever(kb).retrieve(question, "annotator")) == []  # keywords alone miss it
    models.install(FakeEmbedder(), FakeReranker())
    assert ids(LocalRetriever(kb).retrieve(question, "annotator"))[0] == "A1"


def test_an_unrelated_question_still_gets_no_evidence(kb):
    models.install(FakeEmbedder(), FakeReranker())
    assert ids(LocalRetriever(kb).retrieve("what is the capital of france", "annotator")) == []


def test_a_related_but_wrong_passage_is_rejected_by_the_reranker(kb):
    class Strict(FakeReranker):
        def score(self, query, passages):
            return [-9.0] * len(passages)

    models.install(FakeEmbedder(), Strict())
    # vectors say "passcode ~ password"; the cross-encoder says no passage answers it
    assert ids(LocalRetriever(kb).retrieve("my passcode please", "annotator")) == []


def test_exact_title_still_wins(kb):
    models.install(FakeEmbedder(), FakeReranker())
    evidence = LocalRetriever(kb).retrieve("Where do I send the invoice?", "annotator")
    assert evidence.exact and ids(evidence)[0] == "A2"


def test_keyword_question_is_found_with_models_too(kb):
    models.install(FakeEmbedder(), FakeReranker())
    assert ids(LocalRetriever(kb).retrieve("do I record the screen", "annotator"))[0] == "A3"


@pytest.mark.parametrize("embedder,reranker", [(None, FakeReranker()), (FakeEmbedder(), None)])
def test_a_missing_model_means_keyword_only(kb, embedder, reranker):
    keyword_only = ids(LocalRetriever(kb).retrieve("do I record the screen", "annotator"))
    models.install(embedder, reranker)
    retriever = LocalRetriever(kb)
    assert ids(retriever.retrieve("do I record the screen", "annotator")) == keyword_only
    assert ids(retriever.retrieve("I lost my passcode and cannot get back in", "annotator")) == []


def test_a_model_that_breaks_at_query_time_falls_back_to_keywords(kb):
    models.install(BrokenEmbedder(), FakeReranker())
    assert ids(LocalRetriever(kb).retrieve("do I record the screen", "annotator"))[0] == "A3"


def test_a_published_reference_chunk_is_retrievable_and_marked_current(tmp_path):
    (tmp_path / "account.md").write_text(FAQ, encoding="utf-8")
    (tmp_path / "style.md").write_text(REFERENCE, encoding="utf-8")
    kb = KnowledgeBase(tmp_path)
    models.install(FakeEmbedder(), FakeReranker())
    evidence = LocalRetriever(kb).retrieve("how do I do a screencast", "annotator")
    assert ids(evidence)[0] == "A3"  # concept: recording
    keyword = LocalRetriever(kb).retrieve("keep answers friendly and short", "annotator")
    chunk = keyword.candidates[0].entry
    assert chunk.id == "style#c1" and chunk.status == "current" and "friendly" in chunk.body


def test_role_penalty_still_applies_with_models(tmp_path):
    text = (
        "---\ntitle: Roles\naudience: all\n---\n"
        "<!-- audience: annotator -->\nR1. Password reset for annotators\nUse the recovery link.\n"
        "<!-- audience: qc -->\nR2. Password reset for reviewers\nUse the recovery link too.\n"
    )
    (tmp_path / "roles.md").write_text(text, encoding="utf-8")
    kb = KnowledgeBase(tmp_path)
    models.install(FakeEmbedder(), FakeReranker())
    qc = LocalRetriever(kb).retrieve("I lost my passcode", "qc")
    assert ids(qc)[0] == "R2"
