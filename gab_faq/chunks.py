"""The units retrieval searches: FAQ entries (one chunk each) and slices of reference documents.

A reference document is an uploaded file's text (PDF, DOCX, plain text, markdown that is not in FAQ
format). It is split by heading, then into windows of about CHUNK_TOKENS tokens that overlap by
OVERLAP_TOKENS, so a long guide never has to be sent to the model whole: only the matching chunks.
Chunks are `Entry` objects with the id `<document>#c<n>`, so everything downstream that handles
FAQ entries (evidence packing, source ids, answers) handles them unchanged.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from .knowledge import FaqDocument
from .search import HEADING_RE, Entry, split_entries

CHUNK_TOKENS = 350
OVERLAP_TOKENS = 50


@dataclass(frozen=True)
class Chunk:
    entry: Entry
    text: str  # what gets embedded
    hash: str  # sha256 of `text`: an embedding is reused while the text is unchanged
    doc: str
    version_sha: str
    metadata: dict = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.entry.id


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def estimate_tokens(text: str) -> int:
    # Planning estimate for English prose, like model_context.estimated_input_tokens.
    return sum(1 + len(word) // 6 for word in text.split())


def _units(text: str) -> list[tuple[str, int]]:
    """Lines, with any line longer than a chunk cut into word runs, each with its token count."""
    units: list[tuple[str, int]] = []
    for line in text.splitlines():
        line = line.rstrip()
        if not line.strip():
            continue
        tokens = estimate_tokens(line)
        if tokens <= CHUNK_TOKENS:
            units.append((line, tokens))
            continue
        run: list[str] = []
        count = 0
        for word in line.split():
            run.append(word)
            count += 1 + len(word) // 6
            if count >= CHUNK_TOKENS // 2:
                units.append((" ".join(run), count))
                run, count = [], 0
        if run:
            units.append((" ".join(run), count))
    return units


def window(text: str) -> list[str]:
    """`text` cut into chunks of about CHUNK_TOKENS, each starting with the last OVERLAP_TOKENS
    of the one before. Cuts fall between lines (or word runs for a very long line)."""
    units = _units(text)
    pieces: list[str] = []
    start = 0
    while start < len(units):
        end, total = start, 0
        while end < len(units) and (end == start or total + units[end][1] <= CHUNK_TOKENS):
            total += units[end][1]
            end += 1
        pieces.append("\n".join(u[0] for u in units[start:end]))
        if end >= len(units):
            break
        back, carried = end, 0
        while back > start + 1 and carried + units[back - 1][1] <= OVERLAP_TOKENS:
            back -= 1
            carried += units[back][1]
        start = max(back, start + 1)
    return pieces


def sections(body: str) -> list[tuple[str, str]]:
    """(heading path, text) for each part of the body between headings. Text before the first
    heading has an empty path."""
    found: list[tuple[str, list[str]]] = []
    path: list[tuple[int, str]] = []
    current: list[str] = []
    label = ""

    def flush():
        if any(line.strip() for line in current):
            found.append((label, list(current)))
        current.clear()

    for line in body.splitlines():
        heading = HEADING_RE.match(line)
        if heading:
            flush()
            level = len(line) - len(line.lstrip("#"))
            path = [(lvl, title) for lvl, title in path if lvl < level]
            path.append((level, heading.group(1).strip()))
            label = " > ".join(title for _, title in path)
        else:
            current.append(line)
    flush()
    return [(label, "\n".join(lines)) for label, lines in found]


def reference_chunks(doc: FaqDocument, version_sha: str = "") -> list[Chunk]:
    name = doc.path.name
    stem = name[:-3] if name.endswith(".md") else name
    version_sha = version_sha or text_hash(doc.body)
    chunks: list[Chunk] = []
    for label, text in sections(doc.body):
        for piece in window(text):
            number = len(chunks) + 1
            title = label or doc.title
            entry = Entry(
                f"{stem}#c{number}",
                title,
                piece,
                label,
                doc.audience,
                doc.title,
                (),
                (),
                str(doc.path),
                f"{doc.source}; {name}:chunk-{number}",
                doc.version or doc.updated,
                doc.updated,
                "current",
                (),
                (),
                (),
                (),
                doc.external_processing_approved,
            )
            embedded = f"{doc.title} - {title}\n{piece}" if label else f"{doc.title}\n{piece}"
            chunks.append(
                Chunk(entry, embedded, text_hash(embedded), name, version_sha, _meta(entry))
            )
    return chunks


def _meta(entry: Entry) -> dict:
    return {
        "audience": entry.audience,
        "status": entry.status,
        "supersedes": list(entry.supersedes),
        "triggers": list(entry.triggers),
    }


def faq_chunks(doc: FaqDocument, version_sha: str = "") -> list[Chunk]:
    version_sha = version_sha or text_hash(doc.body)
    chunks = []
    for entry in split_entries(doc):
        text = f"{entry.section}: {entry.text}" if entry.section else entry.text
        chunks.append(Chunk(entry, text, text_hash(text), doc.path.name, version_sha, _meta(entry)))
    return chunks


def chunks_of(doc: FaqDocument, version_sha: str = "") -> list[Chunk]:
    if doc.kind == "reference":
        return reference_chunks(doc, version_sha)
    return faq_chunks(doc, version_sha)
