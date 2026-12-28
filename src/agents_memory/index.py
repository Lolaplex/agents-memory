"""Disposable full-text search index and hybrid retrieval cache.

Source of truth is always markdown on disk.
Derived indexes live in the plane of the memory they scan (gitignored) and are
rebuildable in one command: user/project memory in USER_MEMORY/.index/ and,
on split hosts, workspace memory in <ws>/memory/.index/.
USER_MEMORY follows AGENTS_MEMORY_PATH, else the resolved memory plane.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import store
from .walksafe import _walk_files
from .store import (
    SEARCH_ALL,
    Project,
    _read,
    parse_projects,
    resolve_search_project,
)

# Deprecated import-time constants, resolved per call through the env store.
_INDEX_ATTRS = {
    "INDEX_DIR": "index_dir",
    "FTS_DB": "fts_db",
    "EMBEDDINGS_DB": "embeddings_db",
}
_STORE_PASSTHROUGH = {"USER_MEMORY", "CHRONICLE_DIR", "PROJECTS_MD"}


def __getattr__(name: str):
    attr = _INDEX_ATTRS.get(name)
    if attr is not None:
        return getattr(store.memory_store(), attr)
    if name in _STORE_PASSTHROUGH:
        return getattr(store, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _attr(name: str) -> Any:
    """Module-level path value: a set/patched attr wins, else env resolution."""
    return getattr(sys.modules[__name__], name)


def default_fts_path() -> Path:
    """The effective FTS path, honoring test/debug module attr overrides.

    ``FTS_DB`` wins when explicitly set. Otherwise derive from ``INDEX_DIR`` so
    patching only the directory keeps working; with no overrides both resolve
    dynamically to the current memory plane.
    """
    module_dict = sys.modules[__name__].__dict__
    if "FTS_DB" in module_dict:
        return Path(module_dict["FTS_DB"])
    if "INDEX_DIR" in module_dict:
        return Path(module_dict["INDEX_DIR"]) / "fts.sqlite"
    return Path(_attr("USER_MEMORY")) / ".index" / "fts.sqlite"


def workspace_fts_path() -> Path:
    """Workspace-plane FTS path. Meaningful as a distinct index on split hosts."""
    return store.memory_store().workspace_memory / ".index" / "fts.sqlite"


def has_split_workspace_index() -> bool:
    """True when workspace memory needs its own plane-local FTS database."""
    ms = store.memory_store()
    if not ms.has_split_user_plane:
        return False
    try:
        return ms.workspace_memory.resolve() != Path(_attr("USER_MEMORY")).resolve()
    except OSError:
        return ms.workspace_memory != Path(_attr("USER_MEMORY"))


def ensure_index_dir(db_path: Optional[Path] = None) -> Path:
    """Ensure one index dir exists and is gitignored.

    The dir follows the database being opened: the user-plane index for user
    memory, the workspace-plane index for workspace memory, or an explicit
    test/debug override. Never create the other plane's cache as a side effect.
    """
    target = (db_path or default_fts_path()).parent
    target.mkdir(parents=True, exist_ok=True)
    gi = target / ".gitignore"
    if not gi.exists():
        gi.write_text("*\n", encoding="utf-8")
    return target


def get_db(db_path: Optional[Path] = None) -> sqlite3.Connection:
    target_path = db_path or default_fts_path()
    ensure_index_dir(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target_path), timeout=10.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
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
                project TEXT NOT NULL,
                title TEXT NOT NULL,
                headings TEXT,
                frontmatter_json TEXT,
                content TEXT NOT NULL,
                mtime REAL NOT NULL
            );
            """
        )
        # FTS5 virtual table
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
                id,
                title,
                headings,
                content,
                tokenize='porter unicode61'
            );
            """
        )


def parse_frontmatter_and_content(text: str) -> Tuple[Dict[str, Any], str, str, List[str]]:
    """Parse YAML frontmatter, title, headings, and clean body text."""
    frontmatter: Dict[str, Any] = {}
    content = text
    title = ""
    headings: List[str] = []

    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            fm_text = parts[1]
            content = parts[2]
            # Simple line-based YAML parser for zero-dep guarantee
            cur_key: Optional[str] = None
            for line in fm_text.splitlines():
                line_str = line.strip()
                if not line_str or line_str.startswith("#"):
                    continue
                if line_str.startswith("- ") and cur_key:
                    val = line_str[2:].strip().strip("\"'")
                    if not isinstance(frontmatter.get(cur_key), list):
                        frontmatter[cur_key] = []
                    frontmatter[cur_key].append(val)
                elif ":" in line_str:
                    k, v = line_str.split(":", 1)
                    k = k.strip()
                    v = v.strip().strip("\"'")
                    cur_key = k
                    if v:
                        frontmatter[k] = v
                    else:
                        frontmatter[k] = []

    # Extract wikilinks from content into refs
    wikilinks = re.findall(r"\[\[([^\]\|#]+)(?:[\|#][^\]]*)?\]\]", content)
    if wikilinks:
        refs = frontmatter.setdefault("refs", [])
        if isinstance(refs, list):
            for wl in wikilinks:
                wl_clean = wl.strip()
                if wl_clean and wl_clean not in refs:
                    refs.append(wl_clean)

    # Title extraction
    title = str(frontmatter.get("title") or "")
    for line in content.splitlines():
        line_str = line.strip()
        if not title and line_str.startswith("# "):
            title = line_str[2:].strip()
        elif line_str.startswith("## ") or line_str.startswith("### "):
            headings.append(line_str.lstrip("#").strip())

    if not title:
        title = "Untitled"

    return frontmatter, title, content.strip(), headings


def _add_index_source(
    out: List[Tuple[str, Path, str]],
    seen: set[str],
    root: Path,
    prefix: str,
    project: str = "",
) -> None:
    """Append markdown index sources under one plane root."""
    if not root.is_dir():
        return
    for path in sorted(_walk_files(root, ".md")):
        if not path.is_file():
            continue
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        parts = rel.parts
        if ".index" in parts or "export" in parts or "mirror" in parts:
            continue
        rel_posix = rel.as_posix()
        doc_id = f"{prefix}/{rel_posix}"
        if doc_id in seen:
            continue
        seen.add(doc_id)
        out.append((doc_id, path, project))


def _planeless_shared_workspace() -> bool:
    return store._planeless_shared_workspace(store.memory_store())


def _user_project_sources() -> List[Tuple[str, Path, str]]:
    """User-plane plus registered project memory sources."""
    sources: List[Tuple[str, Path, str]] = []
    seen: set[str] = set()
    if not _planeless_shared_workspace():
        _add_index_source(sources, seen, Path(_attr("USER_MEMORY")), "user")
    for proj in parse_projects():
        if store.path_in_nonactive_user_plane(proj.memory_dir):
            continue
        _add_index_source(
            sources, seen, proj.memory_dir, f"project/{proj.slug}", proj.slug
        )
    return sources


def _workspace_sources() -> List[Tuple[str, Path, str]]:
    """Workspace-plane memory sources on split or planeless shared hosts."""
    if not has_split_workspace_index() and not _planeless_shared_workspace():
        return []
    sources: List[Tuple[str, Path, str]] = []
    seen: set[str] = set()
    _add_index_source(
        sources, seen, store.memory_store().workspace_memory, "workspace"
    )
    return sources


def iter_index_sources(plane: str = "all"):
    """Markdown sources for an FTS index as ``(doc_id, path, project)``.

    Plane is encoded in the document id: ``user/``, ``workspace/``, or
    ``project/<slug>/``. ``plane='user'`` is the private user/project index,
    ``plane='workspace'`` the workspace-plane index, and ``'all'`` is the
    legacy explicit-database view used by tests and direct callers.

    Served from the shared corpus snapshot (``sources.corpus_snapshot``) —
    one filesystem walk per generation feeds this, the exact-scan file list,
    and the merge-tree staleness check (agents-brain#6).
    """
    from . import sources

    return sources.iter_index_sources(plane)


def _default_index_planes() -> List[Tuple[Path, str]]:
    """Plane-local production indexes: primary first, workspace second."""
    primary_plane = "workspace" if _planeless_shared_workspace() else "user"
    planes = [(default_fts_path(), primary_plane)]
    if has_split_workspace_index():
        workspace_path = workspace_fts_path()
        if workspace_path != planes[0][0]:
            planes.append((workspace_path, "workspace"))
    return planes


def _is_index_stale_for_sources(
    target_path: Path, sources: List[Tuple[str, Path, str]]
) -> bool:
    if not target_path.is_file():
        return True
    expected: Dict[str, float] = {}
    for src in sources:
        doc_id, path = src[0], src[1]
        mtime_ns = getattr(src, "mtime_ns", 0)
        if mtime_ns:
            expected[doc_id] = mtime_ns / 1e9
            continue
        try:
            expected[doc_id] = path.stat().st_mtime
        except OSError:
            continue
    try:
        conn = sqlite3.connect(str(target_path), timeout=10.0)
        try:
            rows = conn.execute("SELECT id, mtime FROM documents").fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return True
    stored = {str(doc_id): float(mtime) for doc_id, mtime in rows}
    if set(stored) != set(expected):
        return True
    return any(abs(stored[doc_id] - expected[doc_id]) > 1e-6 for doc_id in expected)


def is_index_stale(db_path: Optional[Path] = None) -> bool:
    """True when the relevant FTS db does not mirror its plane's source set."""
    if db_path is not None:
        return _is_index_stale_for_sources(Path(db_path), iter_index_sources())
    return any(
        _is_index_stale_for_sources(target, iter_index_sources(plane))
        for target, plane in _default_index_planes()
    )


def ensure_fresh_index(db_path: Optional[Path] = None) -> bool:
    """Build missing/stale plane-local FTS indexes. True when anything rebuilt."""
    if db_path is not None:
        target_path = Path(db_path)
        if not _is_index_stale_for_sources(target_path, iter_index_sources()):
            return False
        reason = "missing" if not target_path.is_file() else "stale"
        result = _rebuild_index_file(target_path, iter_index_sources())
        print(
            "agents-memory: built FTS index "
            f"({reason}, {result['indexed']} documents in {result['duration_ms']} ms): "
            f"{target_path}",
            file=sys.stderr,
        )
        return True

    rebuilt = False
    for target_path, plane in _default_index_planes():
        sources = iter_index_sources(plane)
        if not _is_index_stale_for_sources(target_path, sources):
            continue
        reason = "missing" if not target_path.is_file() else "stale"
        result = _rebuild_index_file(target_path, sources)
        print(
            "agents-memory: built FTS index "
            f"({reason}, {result['indexed']} documents in {result['duration_ms']} ms): "
            f"{target_path}",
            file=sys.stderr,
        )
        rebuilt = True
    return rebuilt


def _rebuild_index_file(
    target_path: Path, sources: List[Tuple[str, Path, str]]
) -> Dict[str, Any]:
    """Rebuild one plane-local SQLite FTS database from markdown truth."""
    t0 = time.perf_counter()
    target_path = Path(target_path)
    try:
        conn = get_db(target_path)
    except sqlite3.DatabaseError:
        # The index is a disposable derived cache. A corrupt file is not a
        # terminal failure: remove it once and recreate from markdown truth.
        for suffix in ("", "-wal", "-shm"):
            Path(str(target_path) + suffix).unlink(missing_ok=True)
        conn = get_db(target_path)

    try:
        records: List[Tuple[str, str, str, str, str, str, str, float]] = []
        for src in sources:
            doc_id, path, project = src[0], src[1], src[2]
            mtime_ns = getattr(src, "mtime_ns", 0)
            try:
                mtime = (mtime_ns / 1e9) if mtime_ns else path.stat().st_mtime
                text = _read(path)
            except OSError:
                continue
            fm, title, body, headings = parse_frontmatter_and_content(text)
            records.append((
                doc_id,
                str(path.resolve()),
                project,
                title,
                " | ".join(headings),
                json.dumps(fm),
                body,
                mtime,
            ))

        with conn:
            conn.execute("DELETE FROM documents;")
            conn.execute("DELETE FROM documents_fts;")
            conn.executemany(
                """
                INSERT INTO documents (id, file_path, project, title, headings, frontmatter_json, content, mtime)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                records,
            )
            conn.executemany(
                """
                INSERT INTO documents_fts (id, title, headings, content)
                VALUES (?, ?, ?, ?);
                """,
                [(r[0], r[3], r[4], r[6]) for r in records],
            )
    finally:
        conn.close()
    duration_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "indexed": len(records),
        "duration_ms": round(duration_ms, 2),
        "db_path": str(target_path),
    }


def rebuild_index(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Rebuild plane-local FTS indexes from user, workspace, and project memory.

    An explicit ``db_path`` keeps the legacy single-database behavior and
    receives every visible source. Production use (no explicit path) writes one
    derived index per memory plane so workspace content never lands in the
    private user-plane cache and user content never lands in a workspace tree.
    """
    t0 = time.perf_counter()
    if db_path is not None:
        return _rebuild_index_file(Path(db_path), iter_index_sources())

    results: List[Dict[str, Any]] = []
    primary = default_fts_path()
    for target_path, plane in _default_index_planes():
        results.append(_rebuild_index_file(target_path, iter_index_sources(plane)))
    duration_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "indexed": sum(int(r["indexed"]) for r in results),
        "duration_ms": round(duration_ms, 2),
        "db_path": str(primary),
        "indexes": results,
    }


def _doc_id_parts(doc_id: str) -> Tuple[str, str]:
    """(project, kind) for a doc id — 'user/x' -> ('', 'user'), 'project/s/x' -> ('s', 'project')."""
    head, _, rest = doc_id.partition("/")
    if head == "project":
        return (rest.partition("/")[0], "project")
    return ("", head)


def _db_path_for_doc_id(doc_id: str) -> Path:
    """Plane-local database for one indexed document id."""
    _proj, kind = _doc_id_parts(doc_id)
    if kind == "workspace" and has_split_workspace_index():
        return workspace_fts_path()
    return default_fts_path()


def upsert_document(path: Path, db_path: Optional[Path] = None) -> bool:
    """Refresh one file's index rows after a write. False when not indexable.

    Only ``user/``, ``workspace/``, and ``project/`` doc ids are indexed —
    rules, host files and absolute paths outside the store are skipped,
    exactly as ``rebuild_index`` scopes them.
    """
    doc_id = store.file_id(path)
    proj, kind = _doc_id_parts(doc_id)
    if kind not in ("user", "workspace", "project"):
        return False
    if kind == "project" and _planeless_shared_workspace():
        # Planeless shared hosts have no private user/project index file; the
        # primary cache is workspace-plane-only and project memory remains
        # exact-scan searchable rather than leaking into that shared cache.
        return False
    if store.path_in_nonactive_user_plane(path):
        return False
    try:
        rel_parts = Path(doc_id.split("/", 1)[1]).parts
    except (IndexError, ValueError):
        rel_parts = ()
    if ".index" in rel_parts or "export" in rel_parts:
        return False
    if not path.is_file():
        return False
    target_path = Path(db_path) if db_path is not None else _db_path_for_doc_id(doc_id)
    if not target_path.is_file():
        # Never mint a partial 1-doc index: a missing db must stay missing so
        # the next search/get_related rebuilds the full index from disk
        # instead of blinding itself to all pre-existing files.
        return False
    conn = get_db(target_path)
    try:
        try:
            mtime = path.stat().st_mtime
            text = _read(path)
        except OSError:
            return False
        fm, title, body, headings = parse_frontmatter_and_content(text)
        with conn:
            conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
            conn.execute("DELETE FROM documents_fts WHERE id = ?", (doc_id,))
            conn.execute(
                """
                INSERT INTO documents (id, file_path, project, title, headings, frontmatter_json, content, mtime)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (doc_id, str(path.resolve()), proj, title,
                 " | ".join(headings), json.dumps(fm), body, mtime),
            )
            conn.execute(
                """
                INSERT INTO documents_fts (id, title, headings, content)
                VALUES (?, ?, ?, ?);
                """,
                (doc_id, title, " | ".join(headings), body),
            )
        return True
    finally:
        conn.close()


def remove_document(doc_id: str, db_path: Optional[Path] = None) -> bool:
    """Delete one file's index rows after the file is gone. Idempotent."""
    proj, kind = _doc_id_parts(doc_id)
    if kind not in ("user", "workspace", "project"):
        return False
    target_path = Path(db_path) if db_path is not None else _db_path_for_doc_id(doc_id)
    if not target_path.is_file():
        return False
    conn = get_db(target_path)
    try:
        with conn:
            cur = conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
            conn.execute("DELETE FROM documents_fts WHERE id = ?", (doc_id,))
        return bool(cur.rowcount)
    finally:
        conn.close()


def _scope_filter_sql(scope: str, token: str) -> Tuple[str, List[Any]]:
    """SQL plane/project filter matching ``store._scoped_search_files``."""
    plane_clauses: List[str] = []
    params: List[Any] = []
    if scope == "all":
        return "", params

    def add_project() -> None:
        if token == SEARCH_ALL:
            plane_clauses.append("d.id LIKE 'project/%'")
        elif token:
            plane_clauses.append("(d.id LIKE 'project/%' AND d.project = ?)")
            params.append(token)

    if scope == "project":
        plane_clauses.append("d.id LIKE 'project/%'")
        if token and token != SEARCH_ALL:
            plane_clauses[-1] = "(d.id LIKE 'project/%' AND d.project = ?)"
            params.append(token)
    else:
        if scope in ("", "user"):
            plane_clauses.append("d.id LIKE 'user/%'")
        if scope in ("", "workspace"):
            plane_clauses.append("d.id LIKE 'workspace/%'")
        if token:
            add_project()

    if not plane_clauses:
        return "", params
    return " AND (" + " OR ".join(plane_clauses) + ")", params


def _plane_for_target_path(target_path: Path) -> str:
    """The production plane owning one index path, or 'all' for explicit paths."""
    def norm(p: Path) -> str:
        return os.path.normcase(os.path.abspath(str(p)))

    for candidate, plane in _default_index_planes():
        if norm(candidate) == norm(target_path):
            return plane
    return "all"


def search_hybrid(
    query: str,
    semantic: Optional[bool] = None,
    project: str = "",
    limit: int = 20,
    db_path: Optional[Path] = None,
    scope: str = "",
) -> List[Dict[str, Any]]:
    """Ranked FTS search across indexed markdown files.

    Results carry the FTS snippet, rank, and stored mtime. ``scope`` uses the
    same plane vocabulary as ``store.search_memory``; filtering is by document
    id prefix. On split hosts the user/project and workspace indexes are
    separate plane-local databases whose ranked rows are merged at this query
    choke point.
    """
    if not query.strip():
        return []

    scope = (scope or "").strip().lower()
    if scope not in {"", "workspace", "user", "project", "all"}:
        raise ValueError(f"invalid search scope: {scope!r}")
    clean_terms = re.findall(r"\w+", query)
    if not clean_terms:
        return []

    try:
        from . import embeddings as _embeddings
    except ImportError:  # pragma: no cover - same-package import is stable
        _embeddings = None
    provider_on = bool(_embeddings is not None and _embeddings.configured())
    if semantic is True and not provider_on:
        raise RuntimeError(
            "semantic=True requested but dense embeddings are disabled; set "
            "AGENTS_MEMORY_EMBED_PROVIDER=local-http or fastembed"
        )
    dense_active = provider_on if semantic is None else bool(semantic and provider_on)

    token = resolve_search_project(project)
    if db_path is not None:
        target_paths = [Path(db_path)]
        ensure_fresh_index(target_paths[0])
    else:
        planes = _default_index_planes()
        primary = planes[0][0]
        workspace = planes[1][0] if len(planes) > 1 else None
        if workspace is not None and scope == "workspace" and not token:
            target_paths = [workspace]
        elif workspace is not None and scope in {"", "all", "workspace"}:
            # Default/all search spans both planes; project tokens may add
            # project rows, which live in the user-plane index.
            target_paths = [primary, workspace]
        else:
            target_paths = [primary]
        ensure_fresh_index()

    # Match exact phrase or individual words. FTS5's bm25 rank is ascending;
    # stored mtime is the deterministic recency tie-break for equally ranked rows.
    # Lane 2 (klanker#341): plane-local stdlib word+char-ngram TF-IDF cosine,
    # fused with FTS5 via canonical file-level Reciprocal Rank Fusion (k=60).
    fts_query = ' OR '.join(f'"{t}"' for t in clean_terms)
    cand_limit = max(limit * 3, 60)

    sql = """
        SELECT d.id, d.title, d.project, d.frontmatter_json,
               snippet(documents_fts, 3, '<b>', '</b>', '...', 15) as snip,
               rank, d.mtime
        FROM documents_fts
        JOIN documents d ON documents_fts.id = d.id
        WHERE documents_fts MATCH ?
    """
    params: List[Any] = [fts_query]
    scope_sql, scope_params = _scope_filter_sql(scope, token)
    sql += scope_sql
    params.extend(scope_params)
    sql += " ORDER BY rank, d.mtime DESC LIMIT ?"
    params.append(cand_limit)

    tfidf_sql = (
        "SELECT d.id, d.title, d.headings, d.content, d.mtime, d.project, d.frontmatter_json"
        " FROM documents d WHERE 1=1"
        + scope_sql
        + " ORDER BY d.id"
    )

    from .tfidf import build_tfidf_snippet, get_cached_tfidf

    def _query_plane(conn: sqlite3.Connection) -> Tuple[List[tuple], List[tuple]]:
        cur = conn.cursor()
        cur.execute(sql, params)
        fts_rows = cur.fetchall()
        cur.execute(tfidf_sql, scope_params)
        doc_rows = cur.fetchall()
        return fts_rows, doc_rows

    fts_by_id: Dict[str, tuple] = {}
    doc_meta_by_id: Dict[str, tuple] = {}
    tfidf_by_id: Dict[str, float] = {}
    dense_by_id: Dict[str, float] = {}

    for target_path in target_paths:
        fts_rows: List[tuple] = []
        doc_rows: List[tuple] = []
        for attempt in range(2):
            conn = get_db(target_path)
            try:
                fts_rows, doc_rows = _query_plane(conn)
            except sqlite3.OperationalError as exc:
                conn.close()
                if attempt == 1:
                    raise
                # Corrupt or incompatible derived cache: rebuild once, loudly,
                # in the plane that owns this database.
                print(
                    "agents-memory: FTS query failed; rebuilding derived index "
                    f"({type(exc).__name__}: {exc})",
                    file=sys.stderr,
                )
                plane = _plane_for_target_path(target_path)
                _rebuild_index_file(target_path, iter_index_sources(plane))
                continue
            conn.close()
            break

        for row in fts_rows:
            doc_id = str(row[0])
            prior = fts_by_id.get(doc_id)
            if prior is None or float(row[5]) < float(prior[5]):
                fts_by_id[doc_id] = row

        if doc_rows:
            for drow in doc_rows:
                doc_meta_by_id[str(drow[0])] = drow
            cache_ns = f"{os.path.normcase(os.path.abspath(str(target_path)))}|{scope}|{token}"
            tfidf_idx = get_cached_tfidf(cache_ns, doc_rows)
            for doc_id, score in tfidf_idx.search(query, limit=cand_limit):
                prev = tfidf_by_id.get(doc_id)
                if prev is None or score > prev:
                    tfidf_by_id[doc_id] = score

            if dense_active and _embeddings is not None:
                dense_rows = _embeddings.semantic_lane_rows(
                    target_path, doc_rows, query, cand_limit
                )
                for doc_id, score in dense_rows:
                    prev = dense_by_id.get(doc_id)
                    if prev is None or score > prev:
                        dense_by_id[doc_id] = score

    # Build ordered lane rankings across queried planes.
    fts_ordered = sorted(
        fts_by_id.values(),
        key=lambda row: (float(row[5]), -float(row[6] or 0), str(row[0])),
    )[:cand_limit]
    tfidf_ordered = sorted(
        tfidf_by_id.items(),
        key=lambda kv: (
            -kv[1],
            -float((doc_meta_by_id.get(kv[0]) or (None, None, None, None, 0.0))[4] or 0.0),
            kv[0],
        ),
    )[:cand_limit]
    dense_ordered = sorted(
        dense_by_id.items(),
        key=lambda kv: (
            -kv[1],
            -float((doc_meta_by_id.get(kv[0]) or (None, None, None, None, 0.0))[4] or 0.0),
            kv[0],
        ),
    )[:cand_limit]

    # Canonical file-level RRF (k=60): fuse FTS5 + TF-IDF + optional Dense by
    # canonical entity key,
    # keeping source documents over projection copies when both surface.
    rrf_k = 60.0
    rrf_scores: Dict[str, float] = {}
    chosen_id: Dict[str, str] = {}

    def _register(doc_id: str, rank_1based: int) -> None:
        canon = store.canonical_entity_key(doc_id)
        rrf_scores[canon] = rrf_scores.get(canon, 0.0) + 1.0 / (rrf_k + rank_1based)
        cur_id = chosen_id.get(canon)
        if cur_id is None or (cur_id != canon and doc_id == canon):
            chosen_id[canon] = doc_id

    for idx_pos, row in enumerate(fts_ordered, 1):
        _register(str(row[0]), idx_pos)
    for idx_pos, (doc_id, _score) in enumerate(tfidf_ordered, 1):
        _register(doc_id, idx_pos)
    for idx_pos, (doc_id, _score) in enumerate(dense_ordered, 1):
        _register(doc_id, idx_pos)

    def _mtime_for(doc_id: str) -> float:
        frow = fts_by_id.get(doc_id)
        if frow is not None:
            return float(frow[6] or 0.0)
        drow = doc_meta_by_id.get(doc_id)
        if drow is not None:
            return float(drow[4] or 0.0)
        return 0.0

    fused_canons = sorted(
        rrf_scores.keys(),
        key=lambda c: (-rrf_scores[c], -_mtime_for(chosen_id[c]), chosen_id[c]),
    )[: max(1, limit)]

    hits: List[Dict[str, Any]] = []
    for canon in fused_canons:
        doc_id = chosen_id[canon]
        score = rrf_scores[canon]
        frow = fts_by_id.get(doc_id)
        if frow is not None:
            _id, title, proj, fm_json, snip, _bm25, mtime = frow
        else:
            drow = doc_meta_by_id.get(doc_id)
            if drow is None:
                continue
            _id, title, _headings, content, mtime, proj, fm_json = drow
            snip = build_tfidf_snippet(str(content or ""), query)
        fm = json.loads(fm_json) if fm_json else {}
        hits.append({
            "id": doc_id,
            "title": title,
            "project": proj,
            "snippet": snip,
            "rank": -round(score, 8),
            "mtime": mtime,
            "frontmatter": fm,
        })
    return hits


def get_related(
    memory_id: str,
    limit: int = 5,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Retrieve explicit relations (refs/supersedes/same_as/backlinks) and content-related documents."""
    clean_id = memory_id.strip()
    if clean_id.startswith("memory:"):
        clean_id = clean_id[len("memory:") :].strip()
    doc_lookup = clean_id.split("#")[0].split(":")[0].strip() or clean_id

    if db_path is not None:
        target_path = Path(db_path)
        ensure_fresh_index(target_path)
    else:
        ensure_fresh_index()
        target_path = _db_path_for_doc_id(doc_lookup)

    conn = get_db(target_path)
    cur = conn.cursor()
    cur.execute(
        "SELECT id, title, project, frontmatter_json, headings, content FROM documents WHERE id = ? OR id = ? OR id LIKE ?",
        (doc_lookup, memory_id, f"%{doc_lookup}%"),
    )
    row = cur.fetchone()
    if not row:
        conn.close()
        return {"id": memory_id, "explicit_relations": {}, "related_documents": []}

    doc_id, title, proj, fm_json, headings_str, content = row
    fm = json.loads(fm_json) if fm_json else {}

    # 1. Backlink discovery across documents table
    stem = Path(doc_id).stem
    cur.execute(
        """
        SELECT d.id, d.title FROM documents d
        WHERE d.id != ? AND (
            d.frontmatter_json LIKE ? OR d.content LIKE ? OR d.content LIKE ?
        ) LIMIT 20
        """,
        (doc_id, f"%{doc_id}%", f"%[[{doc_id}]]%", f"%[[{stem}]]%"),
    )
    backlinks = [{"id": r[0], "title": r[1]} for r in cur.fetchall()]

    explicit = {
        "refs": fm.get("refs") or [],
        "backlinks": backlinks,
        "supersedes": fm.get("supersedes") or "",
        "same_as": fm.get("same_as") or "",
        "at_project": fm.get("at_project") or "",
    }

    # 2. Distinctive search terms for content overlap (avoid generic stop words like facts/notes)
    generic_terms = {
        "facts", "fact", "readme", "note", "notes", "project", "projects",
        "untitled", "index", "rules", "preferences", "preference", "global",
        "the", "and", "for", "with", "from", "that", "this", "file", "memory",
    }
    raw_terms = re.findall(r"\w+", f"{title} {headings_str or ''}")
    clean_terms = [t for t in raw_terms if len(t) > 2 and t.lower() not in generic_terms]
    if not clean_terms:
        content_words = re.findall(r"\w+", content[:600])
        clean_terms = [t for t in content_words if len(t) > 3 and t.lower() not in generic_terms]

    related: List[Dict[str, Any]] = []
    if clean_terms:
        fts_query = " OR ".join(f'"{t}"' for t in clean_terms[:6])
        cur.execute(
            """
            SELECT d.id, d.title, snippet(documents_fts, 3, '<b>', '</b>', '...', 12) as snip
            FROM documents_fts
            JOIN documents d ON documents_fts.id = d.id
            WHERE documents_fts MATCH ? AND d.id != ?
            ORDER BY rank LIMIT ?
            """,
            (fts_query, doc_id, limit),
        )
        for r in cur.fetchall():
            related.append({"id": r[0], "title": r[1], "snippet": r[2]})

    conn.close()
    return {
        "id": doc_id,
        "title": title,
        "explicit_relations": explicit,
        "related_documents": related,
    }


def suggest_links(
    from_id: str,
    limit: int = 5,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Propose candidate typed relation links for human review.
    Human accepts via add_memory with explicit refs or editing YAML frontmatter.
    """
    rel = get_related(from_id, limit=limit, db_path=db_path)
    suggestions: List[Dict[str, Any]] = []
    existing_refs = set(rel.get("explicit_relations", {}).get("refs", []))
    backlink_ids = {b.get("id") for b in rel.get("explicit_relations", {}).get("backlinks", []) if isinstance(b, dict)}

    for doc in rel.get("related_documents", []):
        doc_id = doc.get("id")
        if not doc_id or doc_id == from_id or doc_id in existing_refs or doc_id in backlink_ids:
            continue
        suggestions.append({
            "from": from_id,
            "target": doc_id,
            "proposed_relation": "refs",
            "reason": f"Content overlap with '{doc.get('title')}'",
            "snippet": doc.get("snippet", ""),
        })

    return suggestions[:limit]
