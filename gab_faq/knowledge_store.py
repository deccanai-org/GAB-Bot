"""The knowledge database: FAQ documents the GAB PM manages in the admin UI (gab_faq.admin).

Two sides use it:

  * The admin UI writes drafts, publishes, archives, deletes and rolls back. It talks to a
    PostgreSQL database (PostgresKnowledgeStore) or, on one machine, a SQLite file.
  * The bot only reads it. StoreSource copies the published documents into a local folder and the
    existing KnowledgeBase reads that folder exactly as before (same parsing, approval policy,
    secret scan and search index). So a database problem can never make the bot worse than "keeps
    answering from the last good files, or from the documents built into the image".

Only documents whose status is "current" are served. A draft or an archived document never is.
Nothing is ever sent to Qwen unless the PM ticked that document's external-processing approval.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
import re
import shutil
import sqlite3
import struct
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from .chunks import chunks_of, text_hash
from .knowledge import FaqDocument, parse_text
from .redact import contains_secret, sanitize_for_storage
from .search import DIRECTIVE_RE, ENTRY_RE, HEADING_RE, split_entries
from .storage import atomic_write

log = logging.getLogger(__name__)

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\.md$")
STATUSES = ("draft", "current", "archived")
SUPPORT_FILES = ("entry-policy.yaml", "playground-videos.yaml", "answer-channels.json")
MAX_TEXT_BYTES = 1_000_000
MAX_PDF_BYTES = 25 * 1024 * 1024
VECTOR_DIM = 384  # bge-small-en-v1.5; the native vector indexes are built for this size only


class StoreError(ValueError):
    """A change the store refuses (invalid document, wrong status, unknown name)."""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_pdf(data: bytes) -> None:
    """Refuse anything that is not a PDF of acceptable size before it is read or stored."""
    if len(data) > MAX_PDF_BYTES:
        raise StoreError("The PDF is larger than 25 MB.")
    if not data.startswith(b"%PDF-"):
        raise StoreError("That file is not a PDF.")


def slugify(text: str, fallback: str = "document") -> str:
    """A safe document file name ("My FAQ v2.pdf" -> "my-faq-v2.md"). Only a real file extension
    is removed, so a version number survives ("Guide v6.1" -> "guide-v6-1.md")."""
    stem = re.sub(r"\.(pdf|md|txt|docx?|rtf)$", "", text.strip(), flags=re.IGNORECASE)
    slug = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")[:58].strip("-")
    return f"{slug or fallback}.md"


@dataclass(frozen=True)
class Validation:
    problems: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    entry_ids: tuple[str, ...] = ()
    title: str = ""
    audience: str = ""
    kind: str = "faq"

    @property
    def ok(self) -> bool:
        return not self.problems


def validate_document(
    name: str, text: str, other_entry_ids: dict[str, set[str]] | None = None
) -> Validation:
    """Everything that must be true before the bot may serve this text. `other_entry_ids` maps the
    other published documents to their entry IDs: IDs are global (entry-policy, videos and
    follow-ups refer to them), so two documents may not reuse one."""
    problems: list[str] = []
    warnings: list[str] = []
    if not NAME_RE.match(name):
        problems.append("The file name must be lowercase letters, digits and dashes, ending .md.")
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        problems.append("The document is larger than 1 MB.")
    if problems:
        return Validation(tuple(problems))
    if text.startswith("---") and text.count("---") < 2:
        return Validation(("The header at the top is not closed: add a second --- line.",))
    try:
        doc = parse_text(text, Path(name))
    except ValueError as error:
        return Validation((str(error),))
    except Exception:  # a malformed header must be a message, never a crash
        return Validation(("The header between the --- lines could not be read.",))
    if not doc.approved:
        problems.append(
            "The header marks this file as archived/superseded/draft or approved: false, so the "
            "bot would ignore it. Remove that line (use Archive in the UI instead)."
        )
    if contains_secret(doc.body):
        problems.append(
            "The text contains what looks like a password, token or API key. Remove it first."
        )
    try:
        entries = split_entries(replace(doc, approved=True))
    except ValueError as error:
        return Validation(tuple(problems) + (str(error),))
    ids = [e.id for e in entries]
    if doc.kind == "reference":
        if not doc.body.strip():
            problems.append("The document has no text.")
        return Validation(
            tuple(problems), tuple(warnings), (), doc.title, doc.audience, "reference"
        )
    if not entries:
        problems.append(
            "No numbered entries found. The bot answers from entries that start like "
            "'A1. How do I ...?' on their own line."
        )
    for ident in sorted({i for i in ids if ids.count(i) > 1}):
        problems.append(f"Entry ID {ident} appears more than once in this document.")
    for other, other_ids in sorted((other_entry_ids or {}).items()):
        clash = sorted(set(ids) & other_ids)
        if clash:
            problems.append(f"Entry ID(s) {', '.join(clash)} are already used in {other}.")
    outside = _lines_outside_entries(doc)
    if outside:
        warnings.append(
            f"{outside} line(s) sit outside a numbered entry. The bot ignores them: move them "
            "into an entry or delete them."
        )
    if not doc.updated:
        warnings.append("The header has no 'updated:' date.")
    return Validation(tuple(problems), tuple(warnings), tuple(ids), doc.title, doc.audience)


def _lines_outside_entries(doc: FaqDocument) -> int:
    seen_entry = False
    outside = 0
    for line in doc.body.splitlines():
        stripped = line.strip()
        if HEADING_RE.match(line):
            seen_entry = False
        elif ENTRY_RE.match(line):
            seen_entry = True
        elif stripped and not DIRECTIVE_RE.match(stripped) and not seen_entry:
            outside += 1
    return outside


@dataclass(frozen=True)
class StoredDocument:
    name: str
    status: str
    text: str
    external_processing_approved: bool
    source_sha256: str
    source_filename: str
    updated_at: str
    updated_by: str

    @property
    def title(self) -> str:
        try:
            return parse_text(self.text, Path(self.name)).title
        except Exception:
            return self.name

    def parsed(self) -> FaqDocument | None:
        try:
            return parse_text(self.text, Path(self.name))
        except Exception:
            return None

    @property
    def kind(self) -> str:
        doc = self.parsed()
        return doc.kind if doc else "faq"


# ---- database layer ------------------------------------------------------------------------------
# The store's logic (below) is written once, in plain SQL that SQLite and PostgreSQL both accept:
# `?` placeholders, ON CONFLICT upserts, integer 0/1 flags and ISO-8601 text timestamps. Only the
# few things that differ live in the two small classes here: connecting, DDL, transactions.


def _schema(auto_id: str, blob: str) -> tuple[str, ...]:
    return (
        "CREATE TABLE IF NOT EXISTS documents("
        "name TEXT PRIMARY KEY, "
        "status TEXT NOT NULL CHECK (status IN ('draft', 'current', 'archived')), "
        "text TEXT NOT NULL, external_processing_approved INTEGER NOT NULL DEFAULT 0, "
        "source_sha256 TEXT NOT NULL DEFAULT '', source_filename TEXT NOT NULL DEFAULT '', "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, updated_by TEXT NOT NULL)",
        f"CREATE TABLE IF NOT EXISTS versions(id {auto_id}, name TEXT NOT NULL, "
        "status TEXT NOT NULL, text TEXT NOT NULL, external_processing_approved INTEGER NOT NULL, "
        "at TEXT NOT NULL, by TEXT NOT NULL, note TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS versions_name ON versions(name, id)",
        f"CREATE TABLE IF NOT EXISTS pdfs(sha256 TEXT PRIMARY KEY, filename TEXT NOT NULL, "
        f"size INTEGER NOT NULL, data {blob} NOT NULL, uploaded_at TEXT NOT NULL, "
        "uploaded_by TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS support(name TEXT PRIMARY KEY, text TEXT NOT NULL, "
        "updated_at TEXT NOT NULL, updated_by TEXT NOT NULL)",
        f"CREATE TABLE IF NOT EXISTS audit(id {auto_id}, at TEXT NOT NULL, actor TEXT NOT NULL, "
        "action TEXT NOT NULL, target TEXT NOT NULL, detail TEXT NOT NULL)",
        f"CREATE TABLE IF NOT EXISTS chunks(id {auto_id}, doc TEXT NOT NULL, "
        "version_sha TEXT NOT NULL, chunk_id TEXT NOT NULL, text TEXT NOT NULL, "
        f"metadata TEXT NOT NULL, content_hash TEXT NOT NULL, model TEXT NOT NULL, "
        f"embedding {blob} NOT NULL)",
        "CREATE UNIQUE INDEX IF NOT EXISTS chunks_chunk ON chunks(chunk_id, model)",
        "CREATE INDEX IF NOT EXISTS chunks_hash ON chunks(content_hash, model)",
        "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value BIGINT NOT NULL)",
        "INSERT INTO meta(key, value) VALUES('revision', 0) ON CONFLICT(key) DO NOTHING",
    )


def pack_vector(vec) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def _literal(vec) -> str:
    return "[" + ",".join(f"{float(x):.7g}" for x in vec) + "]"


def unpack_vector(blob) -> list[float]:
    blob = bytes(blob)
    return list(struct.unpack(f"{len(blob) // 4}f", blob))


class _SqliteDb:
    """One SQLite file. Statements autocommit; `transaction()` is one atomic write.

    Vector search uses the sqlite-vec extension (a vec0 table, cosine distance) when it loads;
    otherwise `nearest` answers None and the caller compares the stored embeddings itself."""

    def __init__(self, path: Path, readonly: bool):
        if readonly:
            self._conn = sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro",
                uri=True,
                isolation_level=None,
                check_same_thread=False,
                timeout=5,
            )
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                path, isolation_level=None, check_same_thread=False, timeout=10
            )
        self.vec = self._load_vec()

    def _load_vec(self) -> bool:
        try:
            import sqlite_vec

            self._conn.enable_load_extension(True)
            try:
                sqlite_vec.load(self._conn)
            finally:
                self._conn.enable_load_extension(False)
            return True
        except Exception as error:  # missing package, or a Python built without extensions
            log.info("sqlite-vec is not available (%s); vectors are compared in memory", error)
            return False

    def init_schema(self) -> None:
        for statement in _schema("INTEGER PRIMARY KEY AUTOINCREMENT", "BLOB"):
            self._conn.execute(statement)
        if self.vec:
            try:
                self._conn.execute(
                    f"CREATE VIRTUAL TABLE IF NOT EXISTS chunk_vec USING vec0("
                    f"embedding float[{VECTOR_DIM}] distance_metric=cosine)"
                )
            except sqlite3.Error as error:
                log.warning("Could not create the sqlite-vec table (%s)", error)
                self.vec = False

    def set_vector(self, row_id: int, vec) -> None:
        if self.vec and len(vec) == VECTOR_DIM:
            self._conn.execute("DELETE FROM chunk_vec WHERE rowid=?", (row_id,))
            self._conn.execute(
                "INSERT INTO chunk_vec(rowid, embedding) VALUES(?, ?)", (row_id, pack_vector(vec))
            )

    def clear_vectors(self, row_ids: list[int]) -> None:
        if self.vec:
            for row_id in row_ids:
                self._conn.execute("DELETE FROM chunk_vec WHERE rowid=?", (row_id,))

    def nearest(self, model: str, vec, k: int) -> list[dict] | None:
        if not self.vec or len(vec) != VECTOR_DIM:
            return None
        try:
            return self.execute(
                "SELECT c.chunk_id, c.content_hash, 1 - v.distance AS similarity FROM "
                "(SELECT rowid, distance FROM chunk_vec WHERE embedding MATCH ? AND k = ?) v "
                "JOIN chunks c ON c.id = v.rowid WHERE c.model = ? ORDER BY v.distance",
                (pack_vector(vec), k, model),
            )
        except sqlite3.Error:
            return None  # no vec table in this file yet

    def execute(self, sql: str, args: tuple = ()) -> list[dict]:
        cursor = self._conn.execute(sql, args)
        if cursor.description is None:
            return []
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    @contextlib.contextmanager
    def transaction(self):
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def close(self) -> None:
        self._conn.close()


class _PostgresDb:
    """PostgreSQL through psycopg 3. One connection, reopened after it drops. Statements
    autocommit; `transaction()` is one atomic write that also takes an advisory lock, so two admin
    processes cannot interleave their check-then-write steps."""

    ADVISORY_LOCK = 727_001

    def __init__(self, url: str, readonly: bool):
        try:
            import psycopg
            from psycopg.conninfo import conninfo_to_dict
            from psycopg.rows import dict_row
        except ImportError as error:
            raise StoreError(
                "PostgreSQL support needs the psycopg package: pip install 'psycopg[binary]'"
            ) from error
        self._psycopg, self._dict_row = psycopg, dict_row
        params = conninfo_to_dict(url)
        # Fail fast instead of hanging a question; the bot's account can also never write.
        timeout_ms = 3000 if readonly else 30000
        options = f"-c statement_timeout={timeout_ms}"
        if readonly:
            options += " -c default_transaction_read_only=on"
        params["options"] = f"{params.get('options', '')} {options}".strip()
        params.setdefault("connect_timeout", "5")
        params.setdefault("application_name", "gab-faq-bot" if readonly else "gab-faq-admin")
        self._params = params
        self._conn = None
        self._in_transaction = False
        self._connection()  # an unreachable database is an error now, not at the first request

    def _connection(self):
        conn = self._conn
        if conn is None or conn.closed or conn.broken:
            self._conn = conn = self._psycopg.connect(
                **self._params, autocommit=True, row_factory=self._dict_row
            )
        return conn

    def _drop(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    def init_schema(self) -> None:
        with self.transaction():
            for statement in _schema("BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY", "BYTEA"):
                self.execute(statement)
        self._setup_pgvector()

    vec: bool | None = None  # None until known: pgvector may or may not be installed

    def _setup_pgvector(self) -> None:
        """pgvector: a vector(384) column with an HNSW cosine index. Where the extension cannot be
        created, say so once and let the caller compare stored embeddings in memory instead."""
        try:
            self.execute("CREATE EXTENSION IF NOT EXISTS vector")
            self.execute(f"ALTER TABLE chunks ADD COLUMN IF NOT EXISTS vec vector({VECTOR_DIM})")
            try:
                self.execute(
                    "CREATE INDEX IF NOT EXISTS chunks_vec_idx ON chunks "
                    "USING hnsw (vec vector_cosine_ops)"
                )
            except Exception:  # pgvector older than 0.5: an exact scan is still fine at this size
                log.info("pgvector has no HNSW index here; searches scan the chunks table")
            self.vec = True
        except Exception as error:
            self.vec = False
            log.warning(
                "pgvector is not available (%s); vectors are compared in memory", str(error)[:200]
            )

    def _has_vec(self) -> bool:
        if self.vec is None:
            try:
                self.vec = bool(
                    self.execute(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_name='chunks' AND column_name='vec'"
                    )
                )
            except Exception:
                return False
        return self.vec

    def set_vector(self, row_id: int, vec) -> None:
        if self.vec and len(vec) == VECTOR_DIM:
            self.execute("UPDATE chunks SET vec=?::vector WHERE id=?", (_literal(vec), row_id))

    def clear_vectors(self, row_ids: list[int]) -> None:
        """Nothing to do: the vector lives in the chunk's own row."""

    def nearest(self, model: str, vec, k: int) -> list[dict] | None:
        if len(vec) != VECTOR_DIM or not self._has_vec():
            return None
        try:
            literal = _literal(vec)
            return self.execute(
                "SELECT chunk_id, content_hash, 1 - (vec <=> ?::vector) AS similarity "
                "FROM chunks WHERE model=? AND vec IS NOT NULL "
                "ORDER BY vec <=> ?::vector LIMIT ?",
                (literal, model, literal, k),
            )
        except Exception:
            return None

    def execute(self, sql: str, args: tuple = ()) -> list[dict]:
        sql = sql.replace("?", "%s")
        for attempt in (1, 2):
            try:
                with self._connection().cursor() as cursor:
                    cursor.execute(sql, args)
                    return cursor.fetchall() if cursor.description else []
            except self._psycopg.OperationalError:
                self._drop()
                # Reads outside a transaction are safe to repeat once on a fresh connection.
                if attempt == 2 or self._in_transaction:
                    raise
        return []  # pragma: no cover

    @contextlib.contextmanager
    def transaction(self):
        conn = self._connection()
        self._in_transaction = True
        try:
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (self.ADVISORY_LOCK,))
                yield
        except self._psycopg.OperationalError:
            self._drop()
            raise
        finally:
            self._in_transaction = False

    def close(self) -> None:
        self._drop()


_DOC_COLUMNS = (
    "name, status, text, external_processing_approved, source_sha256, source_filename, "
    "updated_at, updated_by"
)


def _reindexes(method):
    """After a change to the published documents, bring the vector index up to date. The index is
    an aid to search: a failure here is logged and must never undo or fail the change."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        result = method(self, *args, **kwargs)
        self.reindex()
        return result

    return wrapper


class KnowledgeStore:
    """The store, on top of a database layer. `readonly=True` is what the bot uses: it can never
    change a document (and, on PostgreSQL, its session is read-only too)."""

    def __init__(self, db, readonly: bool = False):
        self._db = db
        self.readonly = readonly
        self._lock = threading.RLock()
        self._versions_denied_logged = False
        # Embeds chunks for the vector index; None means the shared fastembed model (rag.py).
        self.embedder = None
        if not readonly:
            db.init_schema()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _tx(self):
        return self._db.transaction()

    # ---- reading -------------------------------------------------------------------------------
    def revision(self) -> int:
        with self._lock:
            rows = self._db.execute("SELECT value FROM meta WHERE key='revision'")
            return int(rows[0]["value"]) if rows else 0

    def _doc(self, row: dict) -> StoredDocument:
        return StoredDocument(
            row["name"],
            row["status"],
            row["text"],
            bool(row["external_processing_approved"]),
            row["source_sha256"],
            row["source_filename"],
            row["updated_at"],
            row["updated_by"],
        )

    def list_documents(self, status: str | None = None) -> list[StoredDocument]:
        with self._lock:
            sql = f"SELECT {_DOC_COLUMNS} FROM documents"
            args: tuple = ()
            if status:
                sql += " WHERE status=?"
                args = (status,)
            return [self._doc(r) for r in self._db.execute(sql + " ORDER BY name", args)]

    def get_document(self, name: str) -> StoredDocument | None:
        with self._lock:
            rows = self._db.execute(f"SELECT {_DOC_COLUMNS} FROM documents WHERE name=?", (name,))
            return self._doc(rows[0]) if rows else None

    def latest_version_text(self, name: str) -> str | None:
        """Body of the newest versions row for this document name, if any."""
        with self._lock:
            rows = self._db.execute(
                "SELECT text FROM versions WHERE name=? ORDER BY id DESC LIMIT 1", (name,)
            )
            return rows[0]["text"] if rows else None

    def published_for_answers(self) -> list[StoredDocument]:
        """FAQs the bot must answer from: status=current, body from the latest versions row
        when history exists (so a publish/rollback always wins over a stale documents.text)."""
        published = self.list_documents("current")
        try:
            latest_texts = {doc.name: self.latest_version_text(doc.name) for doc in published}
        except Exception as exc:
            # The bot's grants in docs/knowledge-admin.md leave out versions: serve documents.text.
            if "permission denied" not in str(exc).lower():
                raise
            if not self._versions_denied_logged:
                log.info("No SELECT on versions; serving documents.text")
                self._versions_denied_logged = True
            return published
        out: list[StoredDocument] = []
        for doc in published:
            latest = latest_texts[doc.name]
            if latest is not None and latest != doc.text:
                log.info(
                    "Using latest versions row for %s (documents.text was behind history)",
                    doc.name,
                )
                out.append(
                    StoredDocument(
                        doc.name,
                        doc.status,
                        latest,
                        doc.external_processing_approved,
                        doc.source_sha256,
                        doc.source_filename,
                        doc.updated_at,
                        doc.updated_by,
                    )
                )
            else:
                out.append(doc)
        return out

    def history(self, name: str, limit: int = 30) -> list[dict]:
        with self._lock:
            return self._db.execute(
                "SELECT id, status, external_processing_approved, at, by, note, length(text) "
                "AS size FROM versions WHERE name=? ORDER BY id DESC LIMIT ?",
                (name, limit),
            )

    def audit_log(self, limit: int = 100, target: str | None = None) -> list[dict]:
        with self._lock:
            sql, args = "SELECT at, actor, action, target, detail FROM audit", ()
            if target:
                sql, args = sql + " WHERE target=?", (target,)
            return self._db.execute(sql + " ORDER BY id DESC LIMIT ?", args + (limit,))

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._db.execute("SELECT status, COUNT(*) AS n FROM documents GROUP BY status")
        found = {row["status"]: int(row["n"]) for row in rows}
        return {status: found.get(status, 0) for status in STATUSES}

    def get_support(self, name: str) -> str | None:
        with self._lock:
            rows = self._db.execute("SELECT text FROM support WHERE name=?", (name,))
            return rows[0]["text"] if rows else None

    def list_pdfs(self, limit: int = 200) -> list[dict]:
        """The uploaded PDFs (name, size, who, when), newest first, without the file bytes."""
        with self._lock:
            return self._db.execute(
                "SELECT sha256, filename, size, uploaded_at, uploaded_by FROM pdfs "
                "ORDER BY uploaded_at DESC LIMIT ?",
                (limit,),
            )

    def get_pdf(self, sha256: str) -> tuple[str, bytes] | None:
        with self._lock:
            rows = self._db.execute("SELECT filename, data FROM pdfs WHERE sha256=?", (sha256,))
            return (rows[0]["filename"], bytes(rows[0]["data"])) if rows else None

    def entry_ids_of_current(self, except_name: str | None = None) -> dict[str, set[str]]:
        """Entry IDs of every published document (for the cross-document uniqueness check)."""
        result: dict[str, set[str]] = {}
        for doc in self.list_documents("current"):
            if doc.name == except_name:
                continue
            try:
                parsed = parse_text(doc.text, Path(doc.name))
                result[doc.name] = {e.id for e in split_entries(replace(parsed, approved=True))}
            except Exception:
                continue
        return result

    def prefixes(self) -> set[str]:
        """Entry-ID letter prefixes in use by any document (drafts and archived ones too), so a
        new draft can pick one that will not clash when published."""
        found: set[str] = set()
        for doc in self.list_documents():
            found.update(re.findall(r"(?m)^([A-Z]{1,3})\d+[a-z]?\.\s", doc.text))
        return found

    def validate(self, name: str, text: str) -> Validation:
        return validate_document(name, text, self.entry_ids_of_current(except_name=name))

    # ---- vector index (chunks table) -------------------------------------------------------------
    def chunk_vectors(self, model: str, hashes) -> dict[str, list[float]]:
        """The stored embeddings for these chunk content hashes. {} when there is no chunks table
        (an older database, or a bot account without SELECT on it): the caller embeds instead."""
        hashes = list(dict.fromkeys(hashes))
        found: dict[str, list[float]] = {}
        try:
            with self._lock:
                for start in range(0, len(hashes), 200):
                    part = hashes[start : start + 200]
                    marks = ",".join("?" * len(part))
                    for row in self._db.execute(
                        "SELECT content_hash, embedding FROM chunks "
                        f"WHERE model=? AND content_hash IN ({marks})",
                        (model, *part),
                    ):
                        found[row["content_hash"]] = unpack_vector(row["embedding"])
        except Exception as error:
            self._note_no_chunks(error)
        return found

    def stored_hashes(self, model: str, hashes) -> set[str]:
        """Which of these chunk content hashes already have a stored embedding."""
        hashes = list(dict.fromkeys(hashes))
        found: set[str] = set()
        try:
            with self._lock:
                for start in range(0, len(hashes), 200):
                    part = hashes[start : start + 200]
                    marks = ",".join("?" * len(part))
                    found.update(
                        row["content_hash"]
                        for row in self._db.execute(
                            f"SELECT DISTINCT content_hash FROM chunks WHERE model=? "
                            f"AND content_hash IN ({marks})",
                            (model, *part),
                        )
                    )
        except Exception as error:
            self._note_no_chunks(error)
        return found

    def nearest_chunks(self, model: str, vec, k: int) -> list[dict] | None:
        """The k stored chunks closest to `vec` by cosine similarity, using the database's own
        vector index (sqlite-vec or pgvector). None when it has none: compare in memory instead."""
        try:
            with self._lock:
                return self._db.nearest(model, vec, k)
        except Exception as error:
            self._note_no_chunks(error)
            return None

    def _note_no_chunks(self, error: Exception) -> None:
        if not getattr(self, "_chunks_denied_logged", False):
            log.info("Stored chunk vectors are not readable (%s); embedding in memory", error)
            self._chunks_denied_logged = True

    def chunk_rows(self) -> list[dict]:
        with self._lock:
            return self._db.execute(
                "SELECT doc, version_sha, chunk_id, content_hash, model FROM chunks ORDER BY id"
            )

    def reindex(self) -> int:
        """Embed what changed (writers only). Never raises; returns how many chunks were embedded."""
        if self.readonly:
            return 0
        try:
            from .rag import models

            embedder = self.embedder or models.embedder()
            return self.sync_chunks(embedder) if embedder else 0
        except Exception:
            log.exception("Vector index could not be updated; search keeps using what it has")
            return 0

    def sync_chunks(self, embedder) -> int:
        """Make the chunks table match the published documents: drop chunks of documents that
        are no longer live or whose text changed, embed only chunks whose text (and model) is new,
        and reuse the stored embedding of identical text."""
        self._writable()
        model = embedder.model_name
        wanted: dict[str, object] = {}
        for doc in self.published_for_answers():
            parsed = doc.parsed()
            if parsed is None or not validate_document(doc.name, doc.text).ok:
                continue
            for chunk in chunks_of(parsed, text_hash(doc.text)):
                wanted[chunk.id] = chunk
        with self._lock:
            rows = self._db.execute("SELECT id, chunk_id, content_hash, model FROM chunks")
        have = {(r["chunk_id"], r["model"]): r for r in rows}
        stale = [
            r["id"]
            for r in rows
            if r["model"] != model
            or r["chunk_id"] not in wanted
            or wanted[r["chunk_id"]].hash != r["content_hash"]
        ]
        stale_set = set(stale)
        fresh = [
            c
            for c in wanted.values()
            if (c.id, model) not in have or have[(c.id, model)]["id"] in stale_set
        ]
        reusable = self.chunk_vectors(model, [c.hash for c in fresh])
        missing = list({c.hash: c.text for c in fresh if c.hash not in reusable}.items())
        if missing:
            computed = embedder.passages([text for _, text in missing])
            reusable.update({digest: vec for (digest, _), vec in zip(missing, computed)})
        with self._lock, self._tx():
            self._db.clear_vectors(stale)
            for row_id in stale:
                self._db.execute("DELETE FROM chunks WHERE id=?", (row_id,))
            for chunk in fresh:
                vec = reusable[chunk.hash]
                self._db.execute(
                    "INSERT INTO chunks(doc, version_sha, chunk_id, text, metadata, content_hash, "
                    "model, embedding) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        chunk.doc,
                        chunk.version_sha,
                        chunk.id,
                        chunk.entry.body[:20000],
                        json.dumps(chunk.metadata),
                        chunk.hash,
                        model,
                        pack_vector(vec),
                    ),
                )
                row = self._db.execute(
                    "SELECT id FROM chunks WHERE chunk_id=? AND model=?", (chunk.id, model)
                )[0]
                self._db.set_vector(row["id"], vec)
            for chunk in wanted.values():  # same text, new document name or version
                row = have.get((chunk.id, model))
                if row and row["id"] not in stale_set:
                    self._db.execute(
                        "UPDATE chunks SET doc=?, version_sha=? WHERE id=?",
                        (chunk.doc, chunk.version_sha, row["id"]),
                    )
        return len(missing)

    # ---- admin sign-in sessions ------------------------------------------------------------------
    def session_version(self, person: str) -> int:
        """The current session version of an admin (Work OS `sub`); 0 until they first sign out."""
        with self._lock:
            rows = self._db.execute("SELECT value FROM meta WHERE key=?", (f"session:{person}",))
            return int(rows[0]["value"]) if rows else 0

    def end_sessions(self, person: str) -> None:
        """Sign an admin out everywhere: every session cookie issued before stops working."""
        self._writable()
        with self._lock, self._tx():
            self._db.execute(
                "INSERT INTO meta(key, value) VALUES(?, 1)"
                " ON CONFLICT(key) DO UPDATE SET value = meta.value + 1",
                (f"session:{person}",),
            )

    # ---- writing (admin UI only) ---------------------------------------------------------------
    def _writable(self) -> None:
        if self.readonly:
            raise StoreError("This store was opened read-only.")

    def _audit(self, actor: str, action: str, target: str, detail: str = "") -> None:
        self._db.execute(
            "INSERT INTO audit(at, actor, action, target, detail) VALUES(?,?,?,?,?)",
            (now_iso(), actor, action, target, detail[:500]),
        )

    def _bump(self) -> None:
        self._db.execute("UPDATE meta SET value = value + 1 WHERE key='revision'")

    def _snapshot(self, name: str, actor: str, note: str) -> None:
        doc = self.get_document(name)
        if doc is None:
            return
        self._db.execute(
            "INSERT INTO versions(name, status, text, external_processing_approved, at, by, "
            "note) VALUES(?,?,?,?,?,?,?)",
            (
                name,
                doc.status,
                doc.text,
                int(doc.external_processing_approved),
                now_iso(),
                actor,
                note,
            ),
        )

    def put_pdf(self, data: bytes, filename: str, actor: str) -> str:
        self._writable()
        check_pdf(data)
        digest = hashlib.sha256(data).hexdigest()
        with self._lock, self._tx():
            self._db.execute(
                "INSERT INTO pdfs(sha256, filename, size, data, uploaded_at, uploaded_by) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(sha256) DO NOTHING",
                (digest, Path(filename).name[:200], len(data), data, now_iso(), actor),
            )
            self._audit(actor, "upload-pdf", digest[:12], Path(filename).name)
        return digest

    @_reindexes
    def create_draft(
        self,
        name: str,
        text: str,
        actor: str,
        source_sha256: str = "",
        source_filename: str = "",
        status: str = "draft",
        external_processing_approved: bool = False,
    ) -> StoredDocument:
        self._writable()
        if not NAME_RE.match(name):
            raise StoreError("The file name must be lowercase letters, digits and dashes (.md).")
        if status not in ("draft", "current"):
            raise StoreError("A new document starts as a draft or is imported as current.")
        text = sanitize_for_storage(text, where=f"create_draft:{name}")
        if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            raise StoreError("The document is larger than 1 MB.")
        with self._lock, self._tx():
            if self.get_document(name):
                raise StoreError(f"{name} already exists.")
            stamp = now_iso()
            self._db.execute(
                f"INSERT INTO documents({_DOC_COLUMNS}, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    name,
                    status,
                    text,
                    int(bool(external_processing_approved)),
                    source_sha256,
                    source_filename[:200],
                    stamp,
                    actor,
                    stamp,
                ),
            )
            self._snapshot(name, actor, "created")
            self._audit(actor, "create", name, source_filename or status)
            if status == "current":
                self._bump()
        return self.get_document(name)  # type: ignore[return-value]

    def unique_name(self, wanted: str) -> str:
        stem = wanted[:-3]
        name, number = wanted, 2
        while self.get_document(name):
            name = f"{stem[:55]}-{number}.md"
            number += 1
        return name

    @_reindexes
    def save_text(self, name: str, text: str, actor: str, note: str = "edited") -> StoredDocument:
        """Save new text. A draft is saved as is (work in progress); a published document is
        validated first, so the bot can never be handed broken text."""
        self._writable()
        text = sanitize_for_storage(text, where=f"save_text:{name}")
        with self._lock, self._tx():
            doc = self._need(name)
            if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
                raise StoreError("The document is larger than 1 MB.")
            if doc.status == "current":
                check = self.validate(name, text)
                if not check.ok:
                    raise StoreError("Not saved: " + " ".join(check.problems))
            self._db.execute(
                "UPDATE documents SET text=?, updated_at=?, updated_by=? WHERE name=?",
                (text, now_iso(), actor, name),
            )
            self._snapshot(name, actor, note)
            self._audit(actor, "edit" if note == "edited" else note, name)
            if doc.status == "current":
                self._bump()
        return self.get_document(name)  # type: ignore[return-value]

    @_reindexes
    def publish(
        self, name: str, actor: str, external_processing_approved: bool = False
    ) -> StoredDocument:
        """Make a draft or archived document live. The Qwen approval is an explicit argument,
        never defaulted on."""
        self._writable()
        with self._lock, self._tx():
            doc = self._need(name)
            check = self.validate(name, doc.text)
            if not check.ok:
                raise StoreError("Cannot publish: " + " ".join(check.problems))
            self._db.execute(
                "UPDATE documents SET status='current', external_processing_approved=?, "
                "updated_at=?, updated_by=? WHERE name=?",
                (int(bool(external_processing_approved)), now_iso(), actor, name),
            )
            self._snapshot(name, actor, "published")
            self._audit(
                actor,
                "publish",
                name,
                "approved for Qwen" if external_processing_approved else "not sent to Qwen",
            )
            self._bump()
        return self.get_document(name)  # type: ignore[return-value]

    @_reindexes
    def set_external_approval(self, name: str, approved: bool, actor: str) -> StoredDocument:
        self._writable()
        with self._lock, self._tx():
            doc = self._need(name)
            self._db.execute(
                "UPDATE documents SET external_processing_approved=?, updated_at=?, "
                "updated_by=? WHERE name=?",
                (int(bool(approved)), now_iso(), actor, name),
            )
            self._snapshot(name, actor, "qwen approval " + ("on" if approved else "off"))
            self._audit(actor, "qwen-approval", name, "on" if approved else "off")
            if doc.status == "current":
                self._bump()
        return self.get_document(name)  # type: ignore[return-value]

    @_reindexes
    def archive(self, name: str, actor: str) -> StoredDocument:
        """Take a document out of the bot's answers. It stays here and can be restored."""
        self._writable()
        with self._lock, self._tx():
            doc = self._need(name)
            if doc.status != "current":
                raise StoreError(f"{name} is not published.")
            if len(self.list_documents("current")) <= 1:
                raise StoreError(
                    "This is the last published document. The bot needs at least one: publish "
                    "another first."
                )
            self._db.execute(
                "UPDATE documents SET status='archived', updated_at=?, updated_by=? WHERE name=?",
                (now_iso(), actor, name),
            )
            self._snapshot(name, actor, "archived")
            self._audit(actor, "archive", name)
            self._bump()
        return self.get_document(name)  # type: ignore[return-value]

    @_reindexes
    def delete(self, name: str, actor: str) -> None:
        """Permanently remove a draft or archived document (a published one must be archived
        first). Its saved versions and the audit trail stay."""
        self._writable()
        with self._lock, self._tx():
            doc = self._need(name)
            if doc.status == "current":
                raise StoreError("Archive a published document before deleting it.")
            self._snapshot(name, actor, "deleted")
            self._db.execute("DELETE FROM documents WHERE name=?", (name,))
            self._audit(actor, "delete", name)

    def rollback(self, name: str, version_id: int, actor: str) -> StoredDocument:
        self._writable()
        with self._lock:
            rows = self._db.execute(
                "SELECT text FROM versions WHERE id=? AND name=?", (version_id, name)
            )
        if not rows:
            raise StoreError("That version does not exist.")
        return self.save_text(name, rows[0]["text"], actor, note=f"restored version {version_id}")

    def set_support(self, name: str, text: str, actor: str) -> None:
        self._writable()
        if name not in SUPPORT_FILES:
            raise StoreError(f"Unknown support file {name}.")
        if name == "entry-policy.yaml":
            data = yaml.safe_load(text) or {}
            if not isinstance(data, dict):
                raise StoreError("entry-policy.yaml must contain a mapping.")
        if name == "answer-channels.json":
            try:
                data = json.loads(text)
            except ValueError:
                raise StoreError("answer-channels.json must be JSON.") from None
            if not isinstance(data, dict) or not isinstance(data.get("channels"), list):
                raise StoreError("answer-channels.json must hold a channels list.")
        with self._lock, self._tx():
            self._db.execute(
                "INSERT INTO support(name, text, updated_at, updated_by) VALUES(?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET text=excluded.text, "
                "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                (name, text, now_iso(), actor),
            )
            self._audit(actor, "support", name)
            self._bump()

    def _need(self, name: str) -> StoredDocument:
        doc = self.get_document(name)
        if not doc:
            raise StoreError(f"{name} does not exist.")
        return doc

    def import_directory(self, directory: Path, actor: str = "import") -> list[str]:
        """Load the built-in documents (knowledge/current/) as published documents, once. Names
        already in the store are left alone. The built-in approval flags are kept."""
        self._writable()
        directory = Path(directory)
        policy_path = directory / "entry-policy.yaml"
        policy = (
            yaml.safe_load(policy_path.read_text(encoding="utf-8")) if policy_path.exists() else {}
        ) or {}
        approvals = policy.get("documents", {}) if isinstance(policy, dict) else {}
        imported = []
        for path in sorted(directory.glob("*.md")):
            if self.get_document(path.name):
                continue
            text = path.read_text(encoding="utf-8")
            try:
                parsed = parse_text(text, path)
            except ValueError:
                continue
            if not parsed.approved:
                continue
            self.create_draft(
                path.name,
                text,
                actor,
                source_filename=path.name,
                status="current",
                external_processing_approved=(approvals.get(path.name) or {}).get(
                    "external_processing_approved"
                )
                is True,
            )
            imported.append(path.name)
        for name in SUPPORT_FILES:
            file = directory / name
            if file.exists() and self.get_support(name) is None:
                self.set_support(name, file.read_text(encoding="utf-8"), actor)
        return imported


class SqliteKnowledgeStore(KnowledgeStore):
    """A single SQLite file: fine for one machine, not shareable between two pods."""

    def __init__(self, path: Path, readonly: bool = False):
        self.path = Path(path)
        super().__init__(_SqliteDb(self.path, readonly), readonly)


class PostgresKnowledgeStore(KnowledgeStore):
    """PostgreSQL, for the cluster: the admin UI and the bot share it over the network."""

    def __init__(self, url: str, readonly: bool = False):
        super().__init__(_PostgresDb(url, readonly), readonly)


def is_postgres_url(location) -> bool:
    return str(location).startswith(("postgres://", "postgresql://"))


def open_store(location, readonly: bool = False) -> KnowledgeStore:
    """A SQLite file path, or a postgresql:// URL."""
    if is_postgres_url(location):
        return PostgresKnowledgeStore(str(location), readonly)
    return SqliteKnowledgeStore(Path(location), readonly)


def redact_location(location) -> str:
    """The database address that is safe to print or log: no password, no query string."""
    text = str(location)
    if not is_postgres_url(text):
        return text
    try:
        parts = urlsplit(text)
        user = f"{parts.username}@" if parts.username else ""
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme}://{user}{parts.hostname or ''}{port}{parts.path}"
    except ValueError:
        return f"{text.split('://', 1)[0]}://(unreadable address)"


class StoreSource:
    """Keeps the bot's local FAQ folder equal to the database's published documents.

    `sync` never raises. If the database is unreachable the folder is left as it is (and filled
    from `baked_dir`, the documents built into the image, if it is empty); a document that fails
    validation is skipped and its previous file kept.
    """

    def __init__(
        self,
        store,
        baked_dir: Path,
        poll_seconds: float = 5.0,
        retry_seconds: float = 30.0,
        clock=time.monotonic,
    ):
        self.store = store
        self.baked_dir = Path(baked_dir)
        self.poll_seconds = poll_seconds
        self.retry_seconds = retry_seconds
        self._clock = clock
        self._revision: int | None = None
        self._next_check = 0.0
        self._failing = False

    def sync(self, live_dir: Path) -> bool:
        if self._clock() < self._next_check:
            return False
        try:
            changed = self._sync(Path(live_dir))
        except Exception:
            if not self._failing:
                log.exception("Knowledge database unavailable; the bot keeps its current FAQ")
            self._failing = True
            self._next_check = self._clock() + self.retry_seconds
            return self._seed_if_empty(Path(live_dir))
        if self._failing:
            log.info("Knowledge database is reachable again")
        self._failing = False
        self._next_check = self._clock() + self.poll_seconds
        return changed

    def _seed_if_empty(self, live_dir: Path) -> bool:
        if any(live_dir.glob("*.md")) or not self.baked_dir.is_dir():
            return False
        live_dir.mkdir(parents=True, exist_ok=True)
        for source in list(self.baked_dir.glob("*.md")) + [
            self.baked_dir / n for n in SUPPORT_FILES if (self.baked_dir / n).exists()
        ]:
            shutil.copy2(source, live_dir / source.name)
        log.warning("Serving the FAQ built into the image (no published documents available)")
        return True

    def _sync(self, live_dir: Path) -> bool:
        revision = self.store.revision()
        if revision == self._revision and any(live_dir.glob("*.md")):
            return False
        # Prefer latest versions.* body for each published name (versioning source of truth).
        published = (
            self.store.published_for_answers()
            if hasattr(self.store, "published_for_answers")
            else self.store.list_documents("current")
        )
        if not published:
            self._revision = revision
            return self._seed_if_empty(live_dir)
        live_dir.mkdir(parents=True, exist_ok=True)
        valid: dict[str, StoredDocument] = {}
        ids: dict[str, set[str]] = {}
        for doc in published:
            check = validate_document(doc.name, doc.text, ids)
            if not check.ok:
                log.error("Published document %s is invalid and was skipped: %s", doc.name, check)
                continue
            valid[doc.name] = doc
            ids[doc.name] = set(check.entry_ids)
        if not valid:
            log.error("No published document passed validation; the bot keeps its current FAQ")
            self._revision = revision
            return False
        changed = False
        for doc in valid.values():
            changed |= _write_if_different(live_dir / doc.name, doc.text)
        for stale in live_dir.glob("*.md"):
            if stale.name not in valid and not _skipped_but_present(stale.name, published):
                stale.unlink()
                changed = True
        policy = yaml.safe_load(self.store.get_support("entry-policy.yaml") or "") or {}
        if not isinstance(policy, dict):
            policy = {}
        policy["documents"] = {
            name: {"external_processing_approved": doc.external_processing_approved}
            for name, doc in valid.items()
        }
        changed |= _write_if_different(
            live_dir / "entry-policy.yaml",
            yaml.safe_dump(policy, sort_keys=False, allow_unicode=True, width=1000),
        )
        videos = self.store.get_support("playground-videos.yaml")
        if videos is None and (self.baked_dir / "playground-videos.yaml").exists():
            videos = (self.baked_dir / "playground-videos.yaml").read_text(encoding="utf-8")
        if videos is not None:
            changed |= _write_if_different(live_dir / "playground-videos.yaml", videos)
        self._revision = revision
        return changed


def _skipped_but_present(name: str, published: list[StoredDocument]) -> bool:
    """A published document that failed validation keeps its previous file (last good)."""
    return any(d.name == name for d in published)


def _write_if_different(path: Path, text: str) -> bool:
    """Rewriting identical text would change the file time and make the bot rebuild its index."""
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    atomic_write(path, text)
    return True


class ReconnectingStore:
    """Opens the store on first use, and again after any database failure, so a database that is
    missing or down when the bot starts is not a startup error and a dropped connection heals
    itself (StoreSource.sync handles the exception and keeps the last good files)."""

    def __init__(self, factory):
        self._factory = factory
        self._store = None

    def _forget(self) -> None:
        store, self._store = self._store, None
        if store is not None:
            with contextlib.suppress(Exception):
                store.close()

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        if self._store is None:
            self._store = self._factory()
        attribute = getattr(self._store, name)
        if not callable(attribute):
            return attribute

        def call(*args, **kwargs):
            try:
                return attribute(*args, **kwargs)
            except StoreError:
                raise
            except Exception:
                self._forget()
                raise

        return call
