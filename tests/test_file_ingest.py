"""Work OS faq_doc_upload with files (contract v2): PDF, DOCX and text become FAQ or reference
documents with the same draft/publish/archive/delete lifecycle."""

import base64
import io
import zipfile

import pytest
from docx import Document

from gab_faq.files import MAX_FILE_BYTES, FileError, detect_type, read_file, reference_markdown

from .test_admin import make_pdf
from .test_workos_faq_docs import GOOD, action, make, tick_docs
from .test_workos_outbox import batch, item, poll

GUIDE = [
    "Account Guide",
    "Use the test account from the tasking window.",
    "Never use a personal account for tasks.",
]


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def docx_bytes() -> bytes:
    document = Document()
    document.add_heading("Recording rules", level=1)
    document.add_paragraph("Record the whole task from start to finish.")
    document.add_heading("Exports", level=2)
    document.add_paragraph("Export the video as mp4.", style="List Bullet")
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text, table.rows[0].cells[1].text = "Format", "mp4"
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def upload(tmp_path, name="g.md", **payload):
    base = {"name": name, "actor_name": "Nav", "actor_id": "1", "request_id": "r"}
    bridge, api, sq = make(tmp_path, batch(item(1, "faq_doc_upload", {**base, **payload})))
    poll(bridge)
    return bridge, api, sq


def failure(api):
    ((delivered, failed),) = api.acks
    assert delivered == []
    return failed[0]["error"]


def test_types_come_from_the_bytes_not_the_name():
    assert detect_type(make_pdf(GUIDE)) == "pdf"
    assert detect_type(docx_bytes()) == "docx"
    assert detect_type("plain é text".encode()) == "text"
    for bad in (b"\x00\x01\x02binary", b"PK\x03\x04 not really a zip"):
        with pytest.raises(FileError, match="not supported"):
            detect_type(bad)


def test_a_zip_that_is_not_a_docx_is_refused():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("hello.txt", "hi")
    with pytest.raises(FileError, match="not a Word"):
        detect_type(out.getvalue())


def test_size_and_emptiness_are_checked():
    with pytest.raises(FileError, match="larger than 5 MB"):
        read_file(b"x" * (MAX_FILE_BYTES + 1))
    with pytest.raises(FileError, match="empty"):
        read_file(b"")
    with pytest.raises(FileError, match="UTF-8"):
        read_file(b"\xff\xfe\xfa not utf8 \xc3")


def test_pdf_upload_becomes_a_reference_document(tmp_path):
    bridge, api, sq = upload(
        tmp_path, content_b64=b64(make_pdf(GUIDE)), filename="Account Guide.pdf", publish=True
    )
    assert api.acks == [([1], [])]
    doc = sq.get_document("g.md")
    assert doc.status == "current" and doc.kind == "reference"
    assert doc.source_filename == "Account Guide.pdf" and doc.source_sha256
    parsed = doc.parsed()
    assert parsed.source_type == "pdf" and "tasking window" in parsed.body
    assert sq.list_pdfs()[0]["filename"] == "Account Guide.pdf"
    tick_docs(bridge)
    (row,) = api.docs[-1]["documents"]
    assert (row["kind"], row["source_type"], row["entries"]) == ("reference", "pdf", 0)
    assert row["chunks"] >= 1


def test_docx_upload_keeps_headings_lists_and_tables(tmp_path):
    bridge, api, sq = upload(tmp_path, content_b64=b64(docx_bytes()), filename="rules.docx")
    assert api.acks == [([1], [])]
    doc = sq.get_document("g.md")
    assert doc.status == "draft" and doc.kind == "reference"
    body = doc.parsed().body
    assert "# Recording rules" in body and "## Exports" in body
    assert "- Export the video as mp4." in body and "Format | mp4" in body
    assert doc.parsed().source_type == "docx"


def test_text_upload_of_non_faq_markdown_becomes_reference(tmp_path):
    bridge, api, sq = upload(tmp_path, text="# Style\nWrite short sentences.\n", filename="s.md")
    assert api.acks == [([1], [])]
    doc = sq.get_document("g.md")
    assert doc.kind == "reference" and doc.parsed().source_type == "md"
    tick_docs(bridge)
    assert api.docs[-1]["documents"][0]["chunks"] == 1


def test_text_upload_with_faq_format_stays_a_faq(tmp_path):
    bridge, api, sq = upload(tmp_path, text=GOOD, filename="notes.md")
    doc = sq.get_document("g.md")
    assert doc.kind == "faq" and doc.text == GOOD
    tick_docs(bridge)
    row = api.docs[-1]["documents"][0]
    assert (row["kind"], row["entries"], row["chunks"]) == ("faq", 1, 1)


def test_explicit_kind_reference_wins_even_for_faq_text(tmp_path):
    bridge, api, sq = upload(tmp_path, text=GOOD, kind="reference", filename="notes.txt")
    doc = sq.get_document("g.md")
    assert doc.kind == "reference" and doc.parsed().source_type == "txt"


def test_a_header_in_the_file_cannot_publish_it(tmp_path):
    text = "---\ntitle: T\nstatus: current\napproved: true\n---\nSome prose.\n"
    bridge, api, sq = upload(tmp_path, text=text, kind="reference")
    assert sq.get_document("g.md").kind == "reference"
    assert sq.get_document("g.md").status == "draft"


def test_pdf_with_kind_faq_is_drafted_like_the_admin_upload(tmp_path):
    lines = ["Which account do I use?", "Use the test account.", "What if login fails?", "Ask QM."]
    bridge, api, sq = upload(
        tmp_path, content_b64=b64(make_pdf(lines)), filename="faq.pdf", kind="faq"
    )
    assert api.acks == [([1], [])]
    doc = sq.get_document("g.md")
    assert doc.kind == "faq" and sq.validate("g.md", doc.text).entry_ids


@pytest.mark.parametrize(
    "payload,message",
    [
        ({"content_b64": b64(make_pdf([]))}, "no selectable text"),
        ({"content_b64": b64(b"\x00\x01\x02 not a document")}, "not supported"),
        ({"content_b64": b64(b"%PDF-1.4 garbage that is not really a pdf")}, "could not be read"),
        ({"content_b64": "!!! not base64 !!!"}, "not valid base64"),
        ({"content_b64": b64(b"x" * (MAX_FILE_BYTES + 10))}, "larger than 5 MB"),
        ({"content_b64": b64(b"hello"), "text": "hello"}, "exactly one of"),
        ({}, "exactly one of"),
        ({"text": "no entries", "kind": "faq"}, "No numbered entries"),
        ({"text": GOOD, "kind": "report"}, "kind must be faq or reference"),
        ({"text": "   \n"}, "no text"),
    ],
)
def test_bad_uploads_fail_with_a_readable_reason(tmp_path, payload, message):
    bridge, api, sq = upload(tmp_path, filename="x.pdf", **payload)
    assert message in failure(api)
    assert sq.get_document("g.md") is None
    assert bridge.tickets.cursor("workos:outbox") == 1  # not retried


def test_a_docx_with_no_text_is_refused(tmp_path):
    out = io.BytesIO()
    Document().save(out)
    bridge, api, sq = upload(tmp_path, content_b64=b64(out.getvalue()), filename="empty.docx")
    assert "DOCX has no text" in failure(api)


def test_the_name_comes_from_the_filename_when_none_is_sent(tmp_path):
    bridge, api, sq = upload(tmp_path, name="", text="# T\nprose", filename="My Guide v2.txt")
    assert api.acks == [([1], [])]
    assert sq.get_document("my-guide-v2.md") is not None


def test_reference_documents_follow_the_same_lifecycle_and_audit(tmp_path):
    bridge, api, sq = make(
        tmp_path,
        batch(
            action(1, "g.md", "upload", text="# T\nprose one", filename="g.txt", publish=True),
            action(2, "h.md", "upload", text="# U\nprose two", filename="h.txt", publish=True),
            action(3, "g.md", "archive"),
            action(4, "g.md", "delete"),
        ),
    )
    poll(bridge)
    assert api.acks == [([1, 2, 3, 4], [])]
    assert sq.get_document("g.md") is None and sq.get_document("h.md").status == "current"
    actions = [r["action"] for r in sq.audit_log(20)]
    assert {"create", "publish", "archive", "delete"} <= set(actions)
    assert {r["actor"] for r in sq.audit_log(20)} == {"workos:Nav"}


def test_reference_markdown_keeps_an_existing_header():
    text = reference_markdown("T", "a.md", "md", "---\ntitle: Mine\naudience: qc\n---\nbody")
    assert "title: Mine" in text and "audience: qc" in text and "kind: reference" in text
