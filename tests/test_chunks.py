from pathlib import Path

from gab_faq.chunks import (
    CHUNK_TOKENS,
    OVERLAP_TOKENS,
    chunks_of,
    estimate_tokens,
    sections,
    window,
)
from gab_faq.knowledge import parse_text

FAQ = """---
title: Notes
audience: qc
---
## Setup
<!-- audience: annotator -->
N1. How do I start?
Open the tool.
N2. How do I stop?
Close it.
"""


def reference(body: str, name: str = "guide.md"):
    text = f"---\ntitle: Guide\nkind: reference\naudience: all\n---\n{body}"
    return parse_text(text, Path(name))


def test_faq_entries_are_one_chunk_each_with_their_metadata():
    chunks = chunks_of(parse_text(FAQ, Path("notes.md")))
    assert [c.id for c in chunks] == ["N1", "N2"]
    first = chunks[0]
    assert first.doc == "notes.md" and first.metadata["audience"] == "annotator"
    assert first.metadata["status"] == "current"
    assert first.metadata["supersedes"] == [] and first.metadata["triggers"] == []
    assert first.text.startswith("Setup: N1") or first.text.startswith("Setup: How do I start?")
    assert first.hash != chunks[1].hash and len(first.hash) == 64


def test_a_reference_document_has_no_faq_entries_only_chunks():
    document = reference("# Intro\nSome text.\n")
    assert document.kind == "reference"
    from gab_faq.search import split_entries

    assert split_entries(document) == []
    (chunk,) = chunks_of(document)
    assert chunk.id == "guide#c1" and chunk.entry.status == "current"
    assert chunk.entry.title == "Intro" and chunk.entry.body == "Some text."


def test_sections_follow_headings_and_keep_the_path():
    found = sections("before\n# A\none\n## B\ntwo\n# C\nthree")
    assert found == [("", "before"), ("A", "one"), ("A > B", "two"), ("C", "three")]


def test_long_text_is_windowed_with_overlap():
    lines = [f"line {i} " + "word " * 30 for i in range(60)]
    pieces = window("\n".join(lines))
    assert len(pieces) > 4
    for piece in pieces:
        assert estimate_tokens(piece) <= CHUNK_TOKENS + 50
    # each piece starts with the end of the one before, within the overlap budget
    for before, after in zip(pieces, pieces[1:]):
        shared = [line for line in after.splitlines() if line in before.splitlines()]
        assert shared, "no overlap between consecutive chunks"
        assert estimate_tokens("\n".join(shared)) <= OVERLAP_TOKENS + 1
    covered = {line for piece in pieces for line in piece.splitlines()}
    assert covered == {line.rstrip() for line in lines}


def test_a_single_very_long_line_is_cut_into_word_runs():
    pieces = window(" ".join(["word"] * 2000))
    assert len(pieces) > 1 and all(estimate_tokens(p) <= CHUNK_TOKENS + 5 for p in pieces)


def test_chunk_ids_run_across_sections():
    body = "# A\n" + "\n".join("x " * 40 for _ in range(30)) + "\n# B\nshort"
    chunks = chunks_of(reference(body))
    assert [c.id for c in chunks] == [f"guide#c{i}" for i in range(1, len(chunks) + 1)]
    assert chunks[-1].entry.title == "B" and chunks[-1].entry.body == "short"


def test_the_same_text_has_the_same_hash():
    one, two = chunks_of(reference("# A\nsame")), chunks_of(reference("# A\nsame", "other.md"))
    assert one[0].hash == two[0].hash  # embeddings are reused across documents
