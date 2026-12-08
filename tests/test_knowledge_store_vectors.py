"""The chunks table: embeddings persisted in the knowledge store, searched with sqlite-vec when it
loads and by comparing stored vectors otherwise, readable from the bot's read-only connection."""

import pytest

from gab_faq.knowledge import KnowledgeBase
from gab_faq.knowledge_store import SqliteKnowledgeStore, StoreSource, open_store
from gab_faq.rag import VectorIndex, models
from gab_faq.retrieval import LocalRetriever

from .fakes import FakeEmbedder, FakeReranker

FAQ = (
    "---\ntitle: Account help\nupdated: 2026-12-01\n---\n"
    "A1. How do I reset my password?\nOpen settings and use the recovery option.\n"
    "A2. Where do I send the invoice?\nUse the billing portal.\n"
)
OTHER = (
    "---\ntitle: Other\nupdated: 2026-12-01\n---\nB1. Is recording needed?\nYes, record it all.\n"
)
REFERENCE = (
    "---\ntitle: Guide\nkind: reference\nsource_type: txt\nupdated: 2026-12-01\n---\n"
    "# Passwords\nUse the recovery link when a passcode is lost.\n"
)


@pytest.fixture
def store(tmp_path):
    store = SqliteKnowledgeStore(tmp_path / "k.db")
    store.embedder = FakeEmbedder()
    return store


def rows(store):
    return sorted((r["chunk_id"], r["doc"]) for r in store.chunk_rows())


def test_publishing_embeds_its_chunks_and_nothing_else(store):
    store.create_draft("a.md", FAQ, "nav")  # a draft is not searchable
    assert rows(store) == []
    store.publish("a.md", "nav")
    assert rows(store) == [("A1", "a.md"), ("A2", "a.md")]
    assert len(store.embedder.embedded) == 2


def test_only_changed_chunks_are_embedded_again(store):
    store.create_draft("a.md", FAQ, "nav", status="current")
    store.embedder.embedded.clear()
    store.save_text("a.md", FAQ.replace("billing portal", "billing page"), "nav")
    assert len(store.embedder.embedded) == 1 and "billing page" in store.embedder.embedded[0]
    store.embedder.embedded.clear()
    store.save_text("a.md", FAQ.replace("billing portal", "billing page"), "nav")  # no change
    assert store.embedder.embedded == []


def test_identical_text_in_another_document_reuses_the_embedding(store):
    store.create_draft("a.md", FAQ, "nav", status="current")
    store.embedder.embedded.clear()
    store.create_draft("c.md", FAQ.replace("A1", "C1").replace("A2", "C2"), "nav", status="current")
    assert store.embedder.embedded == []  # same text and section: stored vectors are reused
    assert {r[1] for r in rows(store)} == {"a.md", "c.md"}


def test_archive_and_delete_remove_the_chunks(store):
    store.create_draft("a.md", FAQ, "nav", status="current")
    store.create_draft("b.md", OTHER, "nav", status="current")
    store.archive("a.md", "nav")
    assert rows(store) == [("B1", "b.md")]
    store.delete("a.md", "nav")
    store.publish("b.md", "nav")
    assert rows(store) == [("B1", "b.md")]


def test_a_reference_document_is_indexed_as_chunks(store):
    store.create_draft("g.md", REFERENCE, "nav", status="current")
    assert rows(store) == [("g#c1", "g.md")]
    (row,) = store.chunk_rows()
    assert row["version_sha"] and row["model"] == "fake-embedder"


def test_a_new_model_replaces_the_old_embeddings(store):
    store.create_draft("a.md", FAQ, "nav", status="current")
    other = FakeEmbedder()
    other.model_name = "other-model"
    store.sync_chunks(other)
    assert {r["model"] for r in store.chunk_rows()} == {"other-model"}
    assert len(store.chunk_rows()) == 2


def test_the_read_only_connection_finds_the_nearest_chunk(tmp_path, store):
    store.create_draft("a.md", FAQ, "nav", status="current")
    reader = open_store(tmp_path / "k.db", readonly=True)
    query = store.embedder.query("I lost my passcode")
    hit = reader.nearest_chunks("fake-embedder", query, 5)
    if hit is None:
        pytest.skip("sqlite-vec cannot be loaded here: covered by the in-memory test below")
    assert hit[0]["chunk_id"] == "A1" and hit[0]["similarity"] > hit[1]["similarity"]
    assert reader.stored_hashes("fake-embedder", [r["content_hash"] for r in hit]) == {
        r["content_hash"] for r in hit
    }


def test_without_a_native_index_stored_vectors_are_compared_in_memory(tmp_path, store):
    store.create_draft("a.md", FAQ, "nav", status="current")
    reader = open_store(tmp_path / "k.db", readonly=True)
    reader._db.vec = False  # as if sqlite-vec were not installed
    assert reader.nearest_chunks("fake-embedder", store.embedder.query("x"), 3) is None
    models.install(store.embedder, FakeReranker())
    store.embedder.embedded.clear()
    kb = KnowledgeBase(tmp_path / "live", source=StoreSource(reader, tmp_path / "none"))
    index = VectorIndex(reader)
    assert index.prepare(kb.all_chunks())
    top = index.search("I lost my passcode", 3)
    assert top[0][0] == "A1"
    assert store.embedder.embedded == []  # nothing was embedded: the stored vectors were used


def test_a_chunk_the_store_does_not_have_yet_is_embedded_in_memory(tmp_path, store):
    store.create_draft("a.md", FAQ, "nav", status="current")
    reader = open_store(tmp_path / "k.db", readonly=True)
    writer = SqliteKnowledgeStore(tmp_path / "k.db")  # an admin that has not embedded (no model)
    writer.create_draft("b.md", OTHER, "nav", status="current")  # models are disabled: no vectors
    assert {r[0] for r in rows(store)} == {"A1", "A2"}
    models.install(store.embedder, FakeReranker())
    kb = KnowledgeBase(tmp_path / "live", source=StoreSource(reader, tmp_path / "none"))
    retriever = LocalRetriever(kb)
    found = [
        c.entry.id for c in retriever.retrieve("can I make a screencast", "annotator").candidates
    ]
    assert found[0] == "B1"  # found by a vector computed in memory
    assert [r[0] for r in rows(store)] == ["A1", "A2"]  # and the read-only side wrote nothing


def test_the_reindex_never_fails_a_publish(tmp_path):
    class Broken(FakeEmbedder):
        def passages(self, texts):
            raise RuntimeError("out of memory")

    store = SqliteKnowledgeStore(tmp_path / "k.db")
    store.embedder = Broken()
    store.create_draft("a.md", FAQ, "nav", status="current")
    assert store.get_document("a.md").status == "current" and store.chunk_rows() == []


def test_a_database_without_a_chunks_table_gives_empty_results(tmp_path, store):
    store.create_draft("a.md", FAQ, "nav", status="current")
    store._db.execute("DROP TABLE chunks")  # an old database, or a bot account without SELECT
    reader = open_store(tmp_path / "k.db", readonly=True)
    assert reader.chunk_vectors("fake-embedder", ["x"]) == {}
    assert reader.stored_hashes("fake-embedder", ["x"]) == set()
    assert reader.nearest_chunks("fake-embedder", [0.0] * 384, 3) is None
