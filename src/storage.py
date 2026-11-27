"""SQLite evidence store: versions, passages, company mapping, FTS index, source status."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .schemas import EvidencePassage, Mode, ProcessedDocument, SourceStatus

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS document_versions (
    version_id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    source_url TEXT NOT NULL,
    final_url TEXT NOT NULL,
    title TEXT NOT NULL,
    publisher TEXT NOT NULL,
    source_type TEXT NOT NULL,
    published_date TEXT,
    date_precision TEXT NOT NULL,
    date_source TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    language TEXT NOT NULL,
    warnings TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_versions_source ON document_versions(source_id, active);
CREATE TABLE IF NOT EXISTS passages (
    evidence_id TEXT PRIMARY KEY,
    version_id TEXT NOT NULL REFERENCES document_versions(version_id),
    ordinal INTEGER NOT NULL,
    text TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    page INTEGER,
    section TEXT,
    attributed_org TEXT,
    origin_group TEXT
);
CREATE TABLE IF NOT EXISTS passage_companies (
    evidence_id TEXT NOT NULL REFERENCES passages(evidence_id),
    company_id TEXT NOT NULL,
    PRIMARY KEY (evidence_id, company_id)
);
CREATE INDEX IF NOT EXISTS idx_pc_company ON passage_companies(company_id);
CREATE TABLE IF NOT EXISTS source_status (
    source_id TEXT PRIMARY KEY,
    last_attempt_at TEXT,
    last_success_at TEXT,
    status TEXT NOT NULL,
    warning TEXT,
    version_id TEXT,
    etag TEXT,
    last_modified TEXT
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def version_key(cfg, content_hash: str) -> str:
    """Version identity = content bytes + the reviewed extraction/attribution config."""
    fp = cfg.model_dump_json(include={"approved_scope", "company_ids", "date_hint", "attributed_org",
                                      "publisher", "source_type", "language", "origin_group"})
    return hashlib.sha256((content_hash + fp).encode()).hexdigest()


def text_hash(text: str) -> str:
    norm = re.sub(r"\W+", " ", text.lower()).strip()
    return hashlib.sha256(norm.encode()).hexdigest()[:16]


class Store:
    def __init__(self, path: Path | str, mode: Mode):
        self.path = Path(path)
        self.mode = mode
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._init()

    def close(self) -> None:
        self.conn.close()

    # -------------------------------------------------------------- schema
    def _init(self) -> None:
        self.conn.executescript(_SCHEMA)
        row = self.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None:
            self.conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            self.conn.execute("INSERT INTO meta VALUES ('mode', ?)", (self.mode,))
        elif int(row[0]) != SCHEMA_VERSION:
            raise RuntimeError(f"Unsupported schema version {row[0]} in {self.path}; expected {SCHEMA_VERSION}")
        stored_mode = self.conn.execute("SELECT value FROM meta WHERE key='mode'").fetchone()[0]
        if stored_mode != self.mode:
            raise RuntimeError(f"Database {self.path} belongs to mode '{stored_mode}', not '{self.mode}'")
        try:
            self.conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS passages_fts USING fts5("
                "evidence_id UNINDEXED, text, title, tokenize='unicode61 remove_diacritics 2')"
            )
            self.fts = True
        except sqlite3.OperationalError:
            self.fts = False  # documented fallback: LIKE matching in retrieve.py
        self.conn.commit()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # -------------------------------------------------------------- writes
    def active_version(self, source_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM document_versions WHERE source_id=? AND active=1", (source_id,)
        ).fetchone()

    def commit_processed_document(self, doc: ProcessedDocument) -> tuple[str, bool]:
        """Publish a version + passages + index atomically. Returns (version_id, is_new)."""
        cfg, f = doc.config, doc.fetched
        vkey = version_key(cfg, f.content_hash)
        version_id = f"{cfg.source_id}@{vkey[:12]}"
        current = self.active_version(cfg.source_id)
        if current is not None and current["version_id"] == version_id:
            return version_id, False
        existing = self.conn.execute(
            "SELECT version_id FROM document_versions WHERE version_id=?", (version_id,)
        ).fetchone()
        with self.tx() as c:
            c.execute("UPDATE document_versions SET active=0 WHERE source_id=?", (cfg.source_id,))
            if existing:  # content reverted to an older known version: reactivate it
                c.execute("UPDATE document_versions SET active=1 WHERE version_id=?", (version_id,))
                return version_id, True
            c.execute(
                "INSERT INTO document_versions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                (
                    version_id, cfg.source_id, cfg.source_id, self.mode, cfg.url, f.final_url,
                    doc.title, cfg.publisher, cfg.source_type, doc.published_date,
                    doc.date_precision, doc.date_source, f.retrieved_at.isoformat(),
                    f.content_hash, doc.language, json.dumps(doc.warnings),
                ),
            )
            for i, s in enumerate(doc.sections):
                eid = f"{cfg.source_id}@{vkey[:8]}#{i:03d}"
                c.execute(
                    "INSERT INTO passages VALUES (?,?,?,?,?,?,?,?,?)",
                    (eid, version_id, i, s.text, text_hash(s.text), s.page, s.section,
                     cfg.attributed_org, cfg.origin_group),
                )
                for cid in cfg.company_ids:
                    c.execute("INSERT INTO passage_companies VALUES (?,?)", (eid, cid))
                if self.fts:
                    c.execute("INSERT INTO passages_fts VALUES (?,?,?)", (eid, s.text, doc.title))
        return version_id, True

    def record_status(self, source_id: str, status: str, *, success: bool, warning: str | None = None,
                      version_id: str | None = None, etag: str | None = None,
                      last_modified: str | None = None, at: datetime | None = None) -> None:
        at = at or utcnow()
        prev = self.conn.execute("SELECT * FROM source_status WHERE source_id=?", (source_id,)).fetchone()
        last_success = at.isoformat() if success else (prev["last_success_at"] if prev else None)
        version = version_id or (prev["version_id"] if prev else None)
        etag = etag if success else (prev["etag"] if prev else None)
        last_modified = last_modified if success else (prev["last_modified"] if prev else None)
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO source_status VALUES (?,?,?,?,?,?,?,?)",
                (source_id, at.isoformat(), last_success, status, warning, version, etag, last_modified),
            )

    # -------------------------------------------------------------- reads
    def validators(self, source_id: str) -> tuple[str | None, str | None]:
        row = self.conn.execute(
            "SELECT etag, last_modified FROM source_status WHERE source_id=?", (source_id,)
        ).fetchone()
        return (row["etag"], row["last_modified"]) if row else (None, None)

    def source_statuses(self) -> dict[str, SourceStatus]:
        out = {}
        for r in self.conn.execute("SELECT * FROM source_status"):
            out[r["source_id"]] = SourceStatus(
                source_id=r["source_id"], mode=self.mode, status=r["status"], warning=r["warning"],
                last_attempt_at=r["last_attempt_at"], last_success_at=r["last_success_at"],
                version_id=r["version_id"],
            )
        return out

    _PASSAGE_SELECT = """
        SELECT p.*, v.document_id, v.source_id, v.title, v.publisher, v.source_type,
               COALESCE(v.final_url, v.source_url) AS url, v.published_date, v.date_precision,
               v.date_source, v.retrieved_at, v.language, v.mode, v.active,
               (SELECT group_concat(company_id, '|') FROM passage_companies pc
                 WHERE pc.evidence_id = p.evidence_id) AS company_ids
        FROM passages p JOIN document_versions v ON v.version_id = p.version_id
    """

    def _to_passage(self, r: sqlite3.Row) -> EvidencePassage:
        return EvidencePassage(
            evidence_id=r["evidence_id"], document_id=r["document_id"], version_id=r["version_id"],
            source_id=r["source_id"], company_ids=(r["company_ids"] or "").split("|") if r["company_ids"] else [],
            mode=r["mode"], title=r["title"], publisher=r["publisher"], source_type=r["source_type"],
            source_url=r["url"], published_date=r["published_date"], date_precision=r["date_precision"],
            date_source=r["date_source"], retrieved_at=r["retrieved_at"], language=r["language"],
            text=r["text"], page=r["page"], section=r["section"], attributed_org=r["attributed_org"],
            origin_group=r["origin_group"], text_hash=r["text_hash"],
        )

    def get_passages(self, evidence_ids: list[str]) -> dict[str, EvidencePassage]:
        if not evidence_ids:
            return {}
        q = self._PASSAGE_SELECT + f" WHERE p.evidence_id IN ({','.join('?' * len(evidence_ids))})"
        return {r["evidence_id"]: self._to_passage(r) for r in self.conn.execute(q, evidence_ids)}

    def search(self, fts_query: str | None, like_terms: list[str], company_id: str | None,
               exclude_company: str | None = None, limit: int = 60) -> list[tuple[EvidencePassage, float]]:
        """Active passages for a company (or mentions excluding a company), ranked by relevance."""
        where = ["v.active = 1", "v.mode = ?"]
        params: list = [self.mode]
        if company_id:
            where.append("p.evidence_id IN (SELECT evidence_id FROM passage_companies WHERE company_id = ?)")
            params.append(company_id)
        if exclude_company:
            where.append("p.evidence_id NOT IN (SELECT evidence_id FROM passage_companies WHERE company_id = ?)")
            params.append(exclude_company)
        if self.fts and fts_query:
            q = (
                "SELECT x.*, f.rank AS score FROM passages_fts f JOIN ("
                + self._PASSAGE_SELECT + " WHERE " + " AND ".join(where)
                + ") x ON x.evidence_id = f.evidence_id WHERE passages_fts MATCH ? ORDER BY f.rank LIMIT ?"
            )
            rows = self.conn.execute(q, [*params, fts_query, limit]).fetchall()
            return [(self._to_passage(r), float(r["score"])) for r in rows]
        # Fallback: LIKE matching, scored by number of matching terms.
        rows = self.conn.execute(self._PASSAGE_SELECT + " WHERE " + " AND ".join(where), params).fetchall()
        scored = []
        for r in rows:
            low = r["text"].lower()
            hits = sum(1 for t in like_terms if t in low)
            if hits:
                scored.append((self._to_passage(r), -float(hits)))
        scored.sort(key=lambda x: x[1])
        return scored[:limit]

    def count_company_passages(self, company_id: str) -> int:
        return self.conn.execute(
            "SELECT count(*) FROM passages p JOIN document_versions v ON v.version_id=p.version_id "
            "JOIN passage_companies pc ON pc.evidence_id=p.evidence_id "
            "WHERE v.active=1 AND pc.company_id=?", (company_id,)
        ).fetchone()[0]

    def version_count(self, source_id: str) -> int:
        return self.conn.execute(
            "SELECT count(*) FROM document_versions WHERE source_id=?", (source_id,)
        ).fetchone()[0]
