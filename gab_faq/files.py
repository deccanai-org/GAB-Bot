"""Uploaded files -> the text of a knowledge document.

The type comes from the file's first bytes, never its name: a PDF starts with `%PDF-`, a DOCX is a
zip holding word/document.xml, anything else must be UTF-8 text. PDF and DOCX are read in a
separate credential-free process (admin/pdf_worker.py). A *reference* document keeps the extracted
text under a small front-matter header (`kind: reference`) and is searched as chunks (chunks.py);
a *faq* document is the numbered-entry markdown the bot has always answered from.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import yaml

from .admin.pdf_import import (
    SENTENCE_END,
    PdfImportError,
    body_line,
    clean_lines,
    draft_markdown,
    extract_pages_isolated,
    is_heading,
)
from .knowledge_store import StoreError
from .redact import sanitize_for_storage

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_DOCX_UNPACKED = 100 * 1024 * 1024  # a zip bomb is a few KB that unpacks to gigabytes


class FileError(StoreError):
    """The file cannot become a document; the message is safe to show the uploader."""


@dataclass(frozen=True)
class FileText:
    source_type: str  # "pdf" | "docx" | "txt" | "md"
    pages: list[str]  # one string per PDF page; the whole text for the others


def detect_type(data: bytes) -> str:
    """ "pdf", "docx" or "text" by content; FileError for anything else."""
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = set(archive.namelist())
                unpacked = sum(info.file_size for info in archive.infolist())
        except (zipfile.BadZipFile, OSError):
            raise FileError("File type not supported (a damaged zip file).") from None
        if "word/document.xml" in names:
            if unpacked > MAX_DOCX_UNPACKED:
                raise FileError("The DOCX unpacks to more than 100 MB.")
            return "docx"
        raise FileError("File type not supported: this zip is not a Word (.docx) document.")
    if b"\x00" in data[:8192]:
        raise FileError("File type not supported. Upload a PDF, DOCX, TXT or MD file.")
    return "text"


def read_file(data: bytes, filename: str = "") -> FileText:
    if not data:
        raise FileError("The file is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise FileError("The file is larger than 5 MB.")
    kind = detect_type(data)
    if kind in ("pdf", "docx"):
        try:
            pages = extract_pages_isolated(data, kind=kind)
        except PdfImportError as error:
            raise FileError(str(error)) from None
        return FileText(kind, pages)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise FileError("The text file is not UTF-8. Save it as UTF-8 and upload again.") from None
    if not text.strip():
        raise FileError("The file has no text.")
    return FileText("md" if filename.lower().endswith(".md") else "txt", [text])


def reference_body(pages: list[str], source_type: str) -> str:
    """The document text of a reference file. PDF lines lose page numbers and running headers and
    get markdown headings where a line looks like one; DOCX headings are already marked; text and
    markdown are kept as written."""
    if source_type in ("md", "txt", "docx"):
        return sanitize_for_storage("\n\n".join(pages).strip(), where="reference_text")
    safe = [sanitize_for_storage(page, where="pdf_page") for page in pages]
    out: list[str] = []
    previous = ""
    for line in clean_lines(safe):
        starts_paragraph = not previous or previous.endswith(SENTENCE_END) or is_heading(previous)
        out.append(f"## {line}" if starts_paragraph and is_heading(line) else body_line(line))
        previous = line
    return "\n".join(out)


FRONT = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)


def reference_markdown(
    title: str, filename: str, source_type: str, body: str, today: date | None = None
) -> str:
    """The stored text of a reference document: front matter, then the body. Markdown that already
    has a header keeps it, with `kind: reference` added."""
    today = today or date.today()
    meta: dict = {}
    found = FRONT.match(body)
    if found:
        try:
            parsed = yaml.safe_load(found.group(1))
        except yaml.YAMLError:
            parsed = None
        if isinstance(parsed, dict):
            meta, body = parsed, body[found.end() :]
    meta.pop("status", None)  # a file cannot publish itself; the store's lifecycle decides
    meta.pop("approved", None)
    meta.setdefault("title", title)
    meta.setdefault("audience", "all")
    meta.setdefault("updated", today.isoformat())
    meta.setdefault("source", f"{filename or 'upload'} (uploaded {today.isoformat()})")
    meta.update(kind="reference", source_type=source_type)
    header = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
    return f"---\n{header}---\n{body.strip()}\n"


def title_from(filename: str, fallback: str = "Untitled") -> str:
    # Discord turns spaces in uploaded file names into underscores: show them as spaces again.
    stem = " ".join(Path(filename).stem.replace("_", " ").split())
    return stem or fallback


def faq_markdown(
    title: str, filename: str, pages: list[str], taken_prefixes: set[str], source_type: str
) -> str:
    """Numbered-entry FAQ markdown from a file. A PDF or DOCX is drafted like the admin upload does;
    text and markdown are used as written, so the caller validates them as FAQ text."""
    if source_type in ("pdf", "docx"):
        return draft_markdown(title, filename, pages, taken_prefixes)
    return "\n\n".join(pages)


@dataclass(frozen=True)
class Prepared:
    text: str  # the document text to store
    kind: str  # "faq" | "reference"
    source_type: str
    pdf: bytes | None = None  # the original PDF, kept like the admin upload keeps it


def prepare_document(
    store, name: str, filename: str = "", kind: str | None = None, text=None, data=None, lock=None
) -> Prepared:
    """The document text for one upload (a `text` payload or the bytes of a file).

    kind "faq" must pass the FAQ rules (numbered entries). kind "reference" is always a reference
    document. With no kind, markdown that is valid FAQ text is a FAQ and anything else, including
    every PDF and DOCX, becomes a reference document instead of failing validation."""
    if kind not in (None, "faq", "reference"):
        raise FileError("kind must be faq or reference.")
    filename = Path(filename).name[:200]
    title = title_from(filename or name, name)
    if data is not None:
        with lock if lock is not None else _no_lock():
            file = read_file(data, filename)
    else:
        file = FileText("md" if not filename.lower().endswith(".txt") else "txt", [str(text)])
        if not file.pages[0].strip():
            raise FileError("The document has no text.")
    if kind == "faq" or (
        kind is None
        and file.source_type in ("md", "txt")
        and store.validate(name, file.pages[0]).ok
    ):
        text = faq_markdown(title, filename or name, file.pages, store.prefixes(), file.source_type)
        return Prepared(text, "faq", file.source_type, data if file.source_type == "pdf" else None)
    body = reference_body(file.pages, file.source_type)
    text = reference_markdown(title, filename, file.source_type, body)
    return Prepared(
        text, "reference", file.source_type, data if file.source_type == "pdf" else None
    )


class _no_lock:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False
