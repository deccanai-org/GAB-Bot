"""Gigi's knowledge documents in Work OS: the report, and the four faq_doc_* outbox actions, on a
real SQLite knowledge store. Work OS and Discord are stand-ins."""

import hashlib

from gab_faq.knowledge_store import SqliteKnowledgeStore
from gab_faq.knowledge_updates import DocumentOps
from gab_faq.workos import WorkOSError

from .test_workos_outbox import Api, Clock, batch, bridge_for, item, poll, run

GOOD = "---\ntitle: Notes\nupdated: 2026-11-18\n---\nN1. What now?\nPublish it.\n"
OTHER = "---\ntitle: Other\nupdated: 2026-11-18\n---\nO1. Why?\nBecause.\n"


class DocsApi(Api):
    def __init__(self, *batches, **kw):
        super().__init__(*batches, **kw)
        self.docs, self.docs_fails = [], []

    async def faq_documents(self, body):
        if self.docs_fails:
            raise self.docs_fails.pop(0)
        self.docs.append(body)


def make(tmp_path, *batches, store=True):
    api = DocsApi(*batches)
    bridge = bridge_for(tmp_path / "t", api)
    sq = SqliteKnowledgeStore(tmp_path / "k.db")
    if store:
        bridge.docs = DocumentOps(sq)
    return bridge, api, sq


def action(id, name, kind, **extra):
    payload = {"name": name, "actor_name": "Nav", "actor_id": "1", "request_id": "r"}
    return item(id, f"faq_doc_{kind}", {**payload, **extra})


def tick_docs(bridge):
    run(bridge.report_docs_if_due())


def test_report_body_shape(tmp_path):
    bridge, api, sq = make(tmp_path)
    sq.create_draft("a.md", GOOD, "nav", source_filename="a.pdf")
    sq.create_draft("b.md", OTHER, "nav", status="current")
    tick_docs(bridge)
    (body,) = api.docs
    assert body["revision"] == 1
    a, b = body["documents"]
    assert a["name"] == "a.md" and a["title"] == "Notes" and a["status"] == "draft"
    assert a["entries"] == 1 and a["updated_by"] == "nav" and a["source_filename"] == "a.pdf"
    assert a["sha256"] == hashlib.sha256(GOOD.encode()).hexdigest() and a["updated_at"]
    assert b["status"] == "current"


def test_reported_again_after_a_change_but_not_otherwise(tmp_path):
    bridge, api, sq = make(tmp_path)
    tick_docs(bridge)
    tick_docs(bridge)
    assert len(api.docs) == 1
    sq.create_draft("a.md", GOOD, "nav")  # a draft: revision stays, the audit trail moves
    tick_docs(bridge)
    assert len(api.docs) == 2
    sq.publish("a.md", "nav")
    tick_docs(bridge)
    assert [d["revision"] for d in api.docs] == [0, 0, 1]


def test_reported_every_30_minutes_and_retried_after_a_failure(tmp_path):
    clock = Clock()
    api = DocsApi()
    bridge = bridge_for(tmp_path / "t", api, clock=clock)
    bridge.docs = DocumentOps(SqliteKnowledgeStore(tmp_path / "k.db"))
    api.docs_fails = [WorkOSError("down")]
    tick_docs(bridge)
    assert api.docs == []
    tick_docs(bridge)
    assert len(api.docs) == 1
    clock.now += 31 * 60
    tick_docs(bridge)
    assert len(api.docs) == 2


def test_no_store_means_no_report(tmp_path):
    bridge, api, _ = make(tmp_path, store=False)
    tick_docs(bridge)
    assert api.docs == []


def test_upload_creates_a_draft_then_publishes_with_the_workos_actor(tmp_path):
    bridge, api, sq = make(
        tmp_path,
        batch(
            action(1, "n.md", "upload", text=GOOD, publish=False),
            action(2, "o.md", "upload", text=OTHER, publish=True),
        ),
    )
    poll(bridge)
    assert api.acks == [([1, 2], [])]
    assert sq.get_document("n.md").status == "draft"
    assert sq.get_document("o.md").status == "current"
    assert sq.get_document("o.md").updated_by == "workos:Nav"
    assert sq.revision() == 1


def test_upload_over_an_existing_document_replaces_its_text(tmp_path):
    bridge, api, sq = make(tmp_path, batch(action(1, "n.md", "upload", text=OTHER)))
    sq.create_draft("n.md", GOOD, "nav")
    poll(bridge)
    assert api.acks == [([1], [])] and "Why?" in sq.get_document("n.md").text


def test_publish_archive_and_delete_apply(tmp_path):
    bridge, api, sq = make(
        tmp_path,
        batch(
            action(1, "n.md", "publish"),
            action(2, "o.md", "archive"),
            action(3, "o.md", "delete"),
        ),
    )
    sq.create_draft("n.md", GOOD, "nav")
    sq.create_draft("o.md", OTHER, "nav", status="current")
    poll(bridge)
    assert api.acks == [([1, 2, 3], [])]
    assert sq.get_document("n.md").status == "current"
    assert sq.get_document("o.md") is None
    assert [r["actor"] for r in sq.audit_log(3)] == ["workos:Nav"] * 3


def test_invalid_upload_fails_with_the_reason_and_is_not_retried(tmp_path):
    payload = {
        "name": "n.md",
        "actor_name": "Nav",
        "actor_id": "1",
        "request_id": "r",
        "text": "---"
        + chr(10)
        + "title: X"
        + chr(10)
        + "---"
        + chr(10)
        + "no entries here"
        + chr(10),
        "kind": "faq",  # without a kind, non-FAQ markdown becomes a reference document
    }
    bridge, api, sq = make(tmp_path, batch(item(1, "faq_doc_upload", payload)))
    poll(bridge)
    ((delivered, failed),) = api.acks
    assert delivered == [] and failed[0]["id"] == 1 and "No numbered entries" in failed[0]["error"]
    assert sq.get_document("n.md") is None
    assert bridge.tickets.cursor("workos:outbox") == 1  # moved past it: no retry


def test_delete_of_a_current_document_is_refused(tmp_path):
    bridge, api, sq = make(tmp_path, batch(action(1, "n.md", "delete")))
    sq.create_draft("n.md", GOOD, "nav", status="current")
    poll(bridge)
    ((_, failed),) = api.acks
    assert "Archive a published document" in failed[0]["error"]
    assert sq.get_document("n.md").status == "current"
    assert bridge.tickets.cursor("workos:outbox") == 1


def test_unknown_document_is_a_readable_failure(tmp_path):
    bridge, api, _ = make(tmp_path, batch(action(1, "nope.md", "archive")))
    poll(bridge)
    ((_, failed),) = api.acks
    assert failed[0]["error"]


def test_actions_fail_clearly_when_the_store_is_not_configured(tmp_path):
    bridge, api, _ = make(tmp_path, batch(action(1, "n.md", "publish")), store=False)
    poll(bridge)
    assert api.acks == [([], [{"id": 1, "error": "Gigi's knowledge store is not configured"}])]
    assert bridge.tickets.cursor("workos:outbox") == 1
