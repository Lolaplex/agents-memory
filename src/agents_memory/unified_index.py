"""Unified incremental SQLite FTS5+trigram search index.

Disposable derived cache — source of truth is always the files on disk.
One database per memory plane (``user`` vs ``workspace``). Planes are never
mixed or cross-joined: a caller passes exactly the databases it is allowed
to read and merges happen in Python, not SQL.

Stdlib only: sqlite3 + pathlib.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = 1

INDEXED_SUFFIXES = {".md", ".txt", ".jsonl"}
SKIP_DIRS = {".git", ".index", "node_modules", "__pycache__"}

_RRF_K = 60


def get_db(db_path: Path) -> sqlite3.Connection:
    """Open (and if needed initialize) one plane-local index database."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        _init_schema(conn)
    except Exception:
        conn.close()
        raise
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS documents (
                id TEXT PRIMARY KEY,
                file_path TEXT NOT NULL,
                source_kind TEXT NOT NULL,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                mtime REAL NOT NULL,
                size INTEGER NOT NULL
            );
            """
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
                id UNINDEXED,
                title,
                content,
                tokenize='porter unicode61'
            );
            """
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS documents_trigram USING fts5(
                id UNINDEXED,
                title,
                content,
                tokenize='trigram'
            );
            """
        )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")


def _schema_ok(db_path: Path) -> bool:
    """True when the existing database matches the expected schema version."""
    try:
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            version = conn.execute("PRAGMA user_version;").fetchone()[0]
            if version != SCHEMA_VERSION:
                return False
            conn.execute("SELECT 1 FROM documents LIMIT 0;")
            conn.execute("SELECT 1 FROM documents_fts LIMIT 0;")
            conn.execute("SELECT 1 FROM documents_trigram LIMIT 0;")
        finally:
            conn.close()
        return True
    except (OSError, sqlite3.Error):
        return False


def _drop_index_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)


def _walk_sources(root: Path) -> List[Path]:
    """All indexable files under root, skipping noise directories."""
    out: List[Path] = []
    root = Path(root)
    if not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if path.suffix.lower() in INDEXED_SUFFIXES:
                out.append(path)
    return sorted(out)


def _extract_title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
    return fallback


def index_roots(
    db_path: Path,
    roots: List[Tuple[str, Path]],
    *,
    force: bool = False,
) -> Dict[str, Any]:
    """Incrementally refresh one plane index from ``(source_kind, root)`` pairs.

    Compares ``(mtime, size)`` against the documents table: only new/changed
    files are upserted and vanished ids deleted. A full rebuild happens only
    with ``force=True`` or when the schema is missing/corrupt.
    """
    t0 = time.perf_counter()
    db_path = Path(db_path)

    rebuild = force or not _schema_ok(db_path)
    if rebuild and db_path.exists():
        _drop_index_files(db_path)

    conn = get_db(db_path)
    try:
        # Snapshot of currently indexed state.
        stored: Dict[str, Tuple[float, int]] = {}
        if not rebuild:
            for doc_id, mtime, size in conn.execute(
                "SELECT id, mtime, size FROM documents"
            ).fetchall():
                stored[str(doc_id)] = (float(mtime), int(size))

        # Scan the filesystem truth.
        seen_ids: set[str] = set()
        to_upsert: List[Tuple[str, Path, str, float, int]] = []
        added = 0
        updated = 0
        for source_kind, root in roots:
            root = Path(root)
            for path in _walk_sources(root):
                try:
                    rel = path.relative_to(root)
                except ValueError:
                    continue
                doc_id = f"{source_kind}/{rel.as_posix()}"
                if doc_id in seen_ids:
                    continue
                seen_ids.add(doc_id)
                try:
                    st = path.stat()
                except OSError:
                    continue
                mtime, size = st.st_mtime, st.st_size
                if rebuild:
                    to_upsert.append((doc_id, path, source_kind, mtime, size))
                    added += 1
                elif doc_id not in stored:
                    to_upsert.append((doc_id, path, source_kind, mtime, size))
                    added += 1
                else:
                    old_mtime, old_size = stored[doc_id]
                    if abs(old_mtime - mtime) > 1e-6 or old_size != size:
                        to_upsert.append((doc_id, path, source_kind, mtime, size))
                        updated += 1

        removed_ids = [doc_id for doc_id in stored if doc_id not in seen_ids]

        with conn:
            if rebuild:
                conn.execute("DELETE FROM documents;")
                conn.execute("DELETE FROM documents_fts;")
                conn.execute("DELETE FROM documents_trigram;")
            for doc_id in removed_ids:
                conn.execute("DELETE FROM documents WHERE id = ?;", (doc_id,))
                conn.execute("DELETE FROM documents_fts WHERE id = ?;", (doc_id,))
                conn.execute("DELETE FROM documents_trigram WHERE id = ?;", (doc_id,))
            for doc_id, path, source_kind, mtime, size in to_upsert:
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                title = _extract_title(text, path.stem)
                conn.execute("DELETE FROM documents WHERE id = ?;", (doc_id,))
                conn.execute("DELETE FROM documents_fts WHERE id = ?;", (doc_id,))
                conn.execute("DELETE FROM documents_trigram WHERE id = ?;", (doc_id,))
                conn.execute(
                    """
                    INSERT INTO documents (id, file_path, source_kind, title, content, mtime, size)
                    VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (doc_id, str(path.resolve()), source_kind, title, text, mtime, size),
                )
                conn.execute(
                    "INSERT INTO documents_fts (id, title, content) VALUES (?, ?, ?);",
                    (doc_id, title, text),
                )
                conn.execute(
                    "INSERT INTO documents_trigram (id, title, content) VALUES (?, ?, ?);",
                    (doc_id, title, text),
                )

        indexed = conn.execute("SELECT COUNT(*) FROM documents;").fetchone()[0]
    finally:
        conn.close()

    duration_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "indexed": int(indexed),
        "added": added,
        "updated": updated,
        "removed": len(removed_ids),
        "duration_ms": round(duration_ms, 2),
    }


def _fts_words(query: str, terms: Optional[List[str]]) -> str:
    """Build a safe FTS5 word-query string (OR over tokens) from query+terms."""
    tokens: List[str] = []
    for piece in [query] + list(terms or []):
        for tok in re.findall(r"[\w]+", piece or "", flags=re.UNICODE):
            tokens.append(tok)
    seen: set[str] = set()
    unique: List[str] = []
    for tok in tokens:
        low = tok.lower()
        if low not in seen:
            seen.add(low)
            unique.append(tok)
    if not unique:
        return ""
    return " OR ".join(f'"{tok}"' for tok in unique)


def _trigram_query(query: str, terms: Optional[List[str]]) -> str:
    """Trigram FTS5 query for substrings/compounds (needs >= 3 chars)."""
    parts: List[str] = []
    for piece in [query] + list(terms or []):
        for tok in re.findall(r"[\w]+", piece or "", flags=re.UNICODE):
            if len(tok) >= 3:
                parts.append(f'"{tok}"')
    return " OR ".join(dict.fromkeys(parts))


def _run_fts(
    conn: sqlite3.Connection, table: str, match: str, limit: int
) -> List[Tuple[str, float]]:
    """(id, bm25-ish score) rows from one FTS table; lower bm25 = better."""
    if not match:
        return []
    try:
        rows = conn.execute(
            f"""
            SELECT id, bm25({table}) AS score
            FROM {table}
            WHERE {table} MATCH ?
            ORDER BY score
            LIMIT ?;
            """,
            (match, limit),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [(str(r[0]), float(r[1])) for r in rows]


def _rrf_merge(
    rankings: List[List[Tuple[str, Any]]], *, k: int = _RRF_K
) -> Dict[str, float]:
    """Reciprocal rank fusion over several ranked ``(key, payload)`` lists."""
    scores: Dict[str, float] = {}
    for ranking in rankings:
        for rank, (key, _payload) in enumerate(ranking, start=1):
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
    return scores


def search_db(
    db_path: Path,
    query: str,
    *,
    terms: Optional[List[str]] = None,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    """Hybrid word+trigram FTS5 search in one plane database, RRF-fused."""
    db_path = Path(db_path)
    if not db_path.is_file():
        return []
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        conn.execute("PRAGMA busy_timeout=10000;")
        word_match = _fts_words(query, terms)
        tri_match = _trigram_query(query, terms)
        word_rows = _run_fts(conn, "documents_fts", word_match, limit)
        tri_rows = _run_fts(conn, "documents_trigram", tri_match, limit)
        fused = _rrf_merge([word_rows, tri_rows])
        if not fused:
            return []
        ordered = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)[:limit]
        out: List[Dict[str, Any]] = []
        for doc_id, score in ordered:
            row = conn.execute(
                "SELECT file_path, source_kind, title, content FROM documents WHERE id = ?;",
                (doc_id,),
            ).fetchone()
            if row is None:
                continue
            file_path, source_kind, title, content = row
            snippet = _make_snippet(str(content), query, terms)
            out.append(
                {
                    "id": doc_id,
                    "file_path": str(file_path),
                    "source_kind": str(source_kind),
                    "title": str(title),
                    "snippet": snippet,
                    "score": round(float(score), 6),
                }
            )
        return out
    finally:
        conn.close()


def _make_snippet(
    content: str, query: str, terms: Optional[List[str]], width: int = 200
) -> str:
    """Short content window around the first query/term hit."""
    haystack = content.lower()
    pos = -1
    needles = re.findall(r"[\w]+", query or "", flags=re.UNICODE)
    for term in terms or []:
        needles.extend(re.findall(r"[\w]+", term, flags=re.UNICODE))
    for needle in needles:
        pos = haystack.find(needle.lower())
        if pos != -1:
            break
    if pos == -1:
        return content[:width].strip()
    start = max(0, pos - width // 2)
    end = min(len(content), start + width)
    snippet = content[start:end].strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(content):
        snippet = snippet + "…"
    return snippet


def search_planes(
    plane_dbs: Dict[str, Path],
    query: str,
    *,
    terms: Optional[List[str]] = None,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    """Search only the explicitly passed plane databases, fused in Python.

    Each database is opened separately — no cross-joins — and hits are tagged
    with their ``plane`` before reciprocal-rank fusion. A caller in a shared
    workspace passes only ``{"workspace": ws_db}`` so the user-plane database
    is never opened.
    """
    per_plane: List[List[Tuple[str, Dict[str, Any]]]] = []
    hits_by_key: Dict[str, Dict[str, Any]] = {}
    for plane, db_path in plane_dbs.items():
        rows = search_db(Path(db_path), query, terms=terms, limit=limit)
        ranking: List[Tuple[str, Dict[str, Any]]] = []
        for row in rows:
            key = f"{plane}:{row['id']}"
            row = dict(row)
            row["plane"] = plane
            hits_by_key[key] = row
            ranking.append((key, row))
        per_plane.append(ranking)

    fused = _rrf_merge(per_plane)
    ordered = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    out: List[Dict[str, Any]] = []
    for key, score in ordered:
        hit = dict(hits_by_key[key])
        hit["score"] = round(float(score), 6)
        out.append(hit)
    return out
