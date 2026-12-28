"""Merge-tree coverage lane for search_memory (agents-brain#4).

Derived index, rebuilt from markdown truth like ``index.py``: non-empty
content lines are level-0 leaves (content-hash deduped, mapped back to every
file:line they occur in); adjacent live nodes merge eagerly pair-wise with a
mechanical idf pick, children superseded but still descendable; every node
carries a subtree term-manifest and a [lo,hi) leaf-span.

Recall is the measured-winning arm from
``lolaplex-bench/agents_bench/stores/hybrid.py`` (trav+mfs: 1.000 hit /
.982 MRR on the 30k-turn MSC corpus): coverage-boundary seeding picks the
smallest subtree whose manifest covers every query term, then descends
children by manifest coverage (all-term first, top partial by overlap).

Env: ``AGENTS_MEMORY_MTREE`` ("1" default, "0" disables the lane),
``AGENTS_MEMORY_MTREE_TOPC`` (partial-coverage fanout, default 3).
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_WORD = re.compile(r"[a-z0-9]{2,}", re.IGNORECASE)
_LIVE = "doc_id NOT IN (SELECT doc_id FROM superseded)"

TOPC = int(os.environ.get("AGENTS_MEMORY_MTREE_TOPC", "3"))
SEED_CAP = 64
SUMMARY_CHARS = 280


def enabled() -> bool:
    return os.environ.get("AGENTS_MEMORY_MTREE", "1").strip().lower() not in (
        "0",
        "false",
        "off",
        "no",
    )


def _terms(text: str) -> List[str]:
    # >=3 chars, or 2-char tokens carrying a digit — keeps chain ids
    # (x1, v2) without admitting 'is'/'to' noise.
    return [
        t.lower()
        for t in _WORD.findall(text)
        if len(t) >= 3 or any(c.isdigit() for c in t)
    ]


def _pair_compress(lines: List[str]) -> str:
    """Two lines -> the higher-surprise one (merge blocks stay one line)."""
    import math
    from collections import Counter

    df = Counter(t for ln in lines for t in set(_WORD.findall(ln.lower())))
    n = len(lines)
    surprise = lambda ln: sum(
        math.log(n / df[t]) for t in set(_WORD.findall(ln.lower()))
    )
    return max(lines, key=surprise)[:SUMMARY_CHARS]


def mtree_path_for(fts_path: Path) -> Path:
    """The mtree db sibling for one plane's FTS db path."""
    return fts_path.with_name(fts_path.stem + ".mtree.sqlite")


def _connect(target_path: Path) -> sqlite3.Connection:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target_path), timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta(
            doc_id TEXT PRIMARY KEY, level INT, text TEXT);
        CREATE TABLE IF NOT EXISTS leaf_loc(
            doc_id TEXT, file_id TEXT, line_no INT);
        CREATE TABLE IF NOT EXISTS lineage(
            node_id TEXT, source_id TEXT);
        CREATE TABLE IF NOT EXISTS superseded(doc_id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS manifest(
            doc_id TEXT PRIMARY KEY, terms TEXT);
        CREATE TABLE IF NOT EXISTS span(
            doc_id TEXT PRIMARY KEY, lo INT, hi INT);
        -- Source signature, same contract as index.documents so
        -- _is_index_stale_for_sources works unmodified.
        CREATE TABLE IF NOT EXISTS documents(id TEXT PRIMARY KEY, mtime REAL);
        CREATE INDEX IF NOT EXISTS idx_lin ON lineage(node_id);
        CREATE INDEX IF NOT EXISTS idx_loc ON leaf_loc(doc_id);
        CREATE INDEX IF NOT EXISTS idx_span ON span(lo, hi);
        """
    )


def _drop_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        DROP TABLE IF EXISTS meta;
        DROP TABLE IF EXISTS leaf_loc;
        DROP TABLE IF EXISTS lineage;
        DROP TABLE IF EXISTS superseded;
        DROP TABLE IF EXISTS manifest;
        DROP TABLE IF EXISTS span;
        DROP TABLE IF EXISTS documents;
        """
    )


def _settle(conn: sqlite3.Connection) -> None:
    """Eager binary merging: while any level holds an unmerged aligned pair
    (two adjacent live rows at the lowest such level), merge it.

    Runs the pending()-settle order in memory and bulk-writes the result —
    same tree as the per-merge SQL scan, without the O(merges x rows) rescan.
    """
    lvl_rows = conn.execute(
        "SELECT doc_id, level, text FROM meta"
    ).fetchall()
    spans = {
        r[0]: (int(r[1]), int(r[2]))
        for r in conn.execute("SELECT doc_id, lo, hi FROM span")
    }
    mans = {
        r[0]: set(str(r[1]).split())
        for r in conn.execute("SELECT doc_id, terms FROM manifest")
    }
    texts = {str(d): str(t) for d, _l, t in lvl_rows}
    # Per-level live deques stay lo-ordered: pairs are consumed lowest-lo
    # first and merged nodes append at a strictly larger lo.
    from collections import deque

    levels: Dict[int, "deque[str]"] = {}
    for did, lvl, _txt in sorted(
        lvl_rows, key=lambda r: (int(r[1]), spans[r[0]][0])
    ):
        levels.setdefault(int(lvl), deque()).append(str(did))
    meta_rows: List[Tuple[str, int, str]] = []
    lineage_rows: List[Tuple[str, str]] = []
    superseded_ids: List[str] = []
    lvl = 0
    # Merges only ever create nodes at lvl+1, so a level that never
    # materialized means nothing above it can exist either.
    while levels.get(lvl) is not None:
        live = levels[lvl]
        while len(live) >= 2:
            d1, d2 = live.popleft(), live.popleft()
            lo = min(spans[d1][0], spans[d2][0])
            hi = max(spans[d1][1], spans[d2][1])
            summary = _pair_compress([texts[d1], texts[d2]])
            nid = hashlib.sha256((d1 + d2 + summary).encode()).hexdigest()
            meta_rows.append((nid, lvl + 1, summary))
            lineage_rows.extend(((nid, d1), (nid, d2)))
            superseded_ids.extend((d1, d2))
            texts[nid] = summary
            mans[nid] = set(_terms(summary)) | mans[d1] | mans[d2]
            spans[nid] = (lo, hi)
            levels.setdefault(lvl + 1, deque()).append(nid)
        lvl += 1
    conn.executemany(
        "INSERT OR IGNORE INTO meta (doc_id, level, text) VALUES (?,?,?)",
        meta_rows,
    )
    conn.executemany(
        "INSERT INTO lineage (node_id, source_id) VALUES (?,?)", lineage_rows
    )
    conn.executemany(
        "INSERT OR IGNORE INTO superseded (doc_id) VALUES (?)",
        [(d,) for d in superseded_ids],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO manifest (doc_id, terms) VALUES (?,?)",
        [(d, " ".join(sorted(ts))) for d, ts in mans.items()],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO span (doc_id, lo, hi) VALUES (?,?,?)",
        [(d, lo, hi) for d, (lo, hi) in spans.items()],
    )


def _rebuild_mtree(target_path: Path, sources: List[Tuple[str, Path, str]]) -> Dict[str, Any]:
    """Rebuild one plane-local merge-tree db from markdown truth."""
    import time

    from .store import _read

    t0 = time.perf_counter()
    target_path = Path(target_path)
    try:
        conn = _connect(target_path)
    except sqlite3.DatabaseError:
        for suffix in ("", "-wal", "-shm"):
            Path(str(target_path) + suffix).unlink(missing_ok=True)
        conn = _connect(target_path)
    try:
        with conn:
            _drop_schema(conn)
            _init_schema(conn)

        seq = 0
        seen: set[str] = set()
        doc_mtimes: List[Tuple[str, float]] = []
        with conn:
            for src in sources:
                doc_id, path = src[0], src[1]
                mtime_ns = getattr(src, "mtime_ns", 0)
                try:
                    mtime = (mtime_ns / 1e9) if mtime_ns else path.stat().st_mtime
                    text = _read(path)
                except OSError:
                    continue
                doc_mtimes.append((doc_id, mtime))
                for i, ln in enumerate(text.splitlines(), 1):
                    line = ln.strip()
                    if not line:
                        continue
                    h = hashlib.sha256(line.encode()).hexdigest()
                    conn.execute(
                        "INSERT INTO leaf_loc (doc_id, file_id, line_no) "
                        "VALUES (?,?,?)",
                        (h, doc_id, i),
                    )
                    if h in seen:
                        continue
                    seen.add(h)
                    conn.execute(
                        "INSERT INTO meta (doc_id, level, text) VALUES (?,?,?)",
                        (h, 0, line),
                    )
                    conn.execute(
                        "INSERT INTO manifest (doc_id, terms) VALUES (?,?)",
                        (h, " ".join(sorted(set(_terms(line))))),
                    )
                    conn.execute(
                        "INSERT INTO span (doc_id, lo, hi) VALUES (?,?,?)",
                        (h, seq, seq + 1),
                    )
                    seq += 1
            _settle(conn)
            conn.executemany(
                "INSERT INTO documents (id, mtime) VALUES (?,?)", doc_mtimes
            )
    finally:
        conn.close()
    return {
        "indexed": seq,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "db_path": str(target_path),
    }


def ensure_fresh_mtree() -> bool:
    """Build missing/stale plane-local merge-tree indexes. True on rebuild."""
    from .index import (
        _default_index_planes,
        _is_index_stale_for_sources,
        iter_index_sources,
    )

    rebuilt = False
    for fts_path, plane in _default_index_planes():
        target = mtree_path_for(fts_path)
        sources = iter_index_sources(plane)
        if not _is_index_stale_for_sources(target, sources):
            continue
        reason = "missing" if not target.is_file() else "stale"
        result = _rebuild_mtree(target, sources)
        print(
            "agents-memory: built merge-tree index "
            f"({reason}, {result['indexed']} leaves in {result['duration_ms']} ms): "
            f"{target}",
            file=sys.stderr,
        )
        rebuilt = True
    return rebuilt


def _descend(conn: sqlite3.Connection, terms: set, node: Tuple) -> List[Tuple]:
    doc_id, _level, _text = node
    children = conn.execute(
        "SELECT m.doc_id, m.level, m.text FROM lineage l "
        "JOIN meta m ON m.doc_id = l.source_id WHERE l.node_id = ?",
        (doc_id,),
    ).fetchall()
    if not children:
        return [node]
    covers = {
        r[0]: set(str(r[1]).split())
        for r in conn.execute(
            f"SELECT doc_id, terms FROM manifest "
            f"WHERE doc_id IN ({','.join('?' * len(children))})",
            [c[0] for c in children],
        ).fetchall()
    }
    pick = lambda c: covers.get(c[0], set())
    # all-term coverage first: the side that keeps every query term narrows
    # the marker's span; any-term only as fallback.
    full = [c for c in children if terms <= pick(c)]
    partial = [
        c
        for c in sorted(
            (c for c in children if c not in full),
            key=lambda c: -len(terms & pick(c)),
        )[:TOPC]
        if terms & pick(c)
    ]
    scored = full + partial[: TOPC - len(full)]
    if not scored:
        return [node]
    out: List[Tuple] = []
    for c in scored:
        out.extend(_descend(conn, terms, c))
    return out


def _plane_targets(scope: str, token: str) -> List[Path]:
    """Plane db paths for one query — mirrors search_hybrid's selection."""
    from .index import _default_index_planes

    scope = (scope or "").strip().lower()
    planes = _default_index_planes()
    primary = planes[0][0]
    workspace = planes[1][0] if len(planes) > 1 else None
    if workspace is not None and scope == "workspace" and not token:
        fts_paths = [workspace]
    elif workspace is not None and scope in {"", "all", "workspace"}:
        fts_paths = [primary, workspace]
    else:
        fts_paths = [primary]
    return [mtree_path_for(p) for p in fts_paths]


def _snippet_for(line: str, terms: set) -> str:
    """Bold the query-term occurrences, same <b> marker contract as FTS5
    snippets — consumers read hit['snippet'] lane-agnostically."""
    out = line.strip()
    spans: List[Tuple[int, int]] = []
    for t in terms:
        for m in re.finditer(re.escape(t), out, re.IGNORECASE):
            spans.append((m.start(), m.end()))
    spans.sort()
    merged: List[Tuple[int, int]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    parts: List[str] = []
    pos = 0
    for s, e in merged:
        parts.append(out[pos:s])
        parts.append("<b>" + out[s:e] + "</b>")
        pos = e
    parts.append(out[pos:])
    return "".join(parts)


def mtree_search(
    query: str,
    *,
    scope: str = "",
    token: str = "",
    limit: int = 10,
) -> List[Tuple[str, int, str, str, float]]:
    """Coverage-complete hits as ``(file_id, line_no, text, snippet, mtime)``.

    Coverage-boundary seeding: smallest subtree whose manifest covers every
    query term, nested candidates skipped; then manifest-guided descent to
    leaves, mapped back to their file:line locations.
    """
    terms = sorted(set(_terms(query)))
    if not terms:
        return []
    k = max(1, limit)
    hits: List[Tuple[str, int, str, str, float]] = []
    seen_loc: set[Tuple[str, int]] = set()
    for target in _plane_targets(scope, token):
        if not target.is_file():
            continue
        conn = _connect(target)
        try:
            wh = " AND ".join(
                "instr(' '||f.terms||' ', ' '||?||' ') > 0" for _ in terms
            )
            cands = conn.execute(
                f"SELECT m.doc_id, m.level, m.text, s.lo, s.hi "
                f"FROM meta m JOIN manifest f ON f.doc_id = m.doc_id "
                f"JOIN span s ON s.doc_id = m.doc_id "
                f"WHERE {wh} ORDER BY (s.hi - s.lo) LIMIT ?",
                (*terms, SEED_CAP),
            ).fetchall()
            seeds: List[Tuple] = []
            for did, lvl, txt, lo, hi in cands:
                if any(lo >= s_lo and hi <= s_hi for *_, s_lo, s_hi in seeds):
                    continue
                seeds.append((did, lvl, txt, lo, hi))
                if len(seeds) >= max(k, TOPC):
                    break
            leaves: List[Tuple] = []
            for seed in seeds:
                if len(leaves) >= k:
                    break
                leaves.extend(_descend(conn, set(terms), seed[:3]))
            mtimes = {
                str(r[0]): float(r[1])
                for r in conn.execute("SELECT id, mtime FROM documents")
            }
            for doc_id, _lvl, _text in leaves[:k]:
                for fid, lno in conn.execute(
                    "SELECT file_id, line_no FROM leaf_loc WHERE doc_id=? "
                    "ORDER BY file_id LIKE 'user/projection/%' OR "
                    "file_id LIKE 'workspace/projection/%', file_id, line_no",
                    (doc_id,),
                ).fetchall():
                    key = (str(fid), int(lno))
                    if key in seen_loc:
                        continue
                    seen_loc.add(key)
                    text = str(_text)
                    hits.append(
                        (
                            str(fid),
                            int(lno),
                            text,
                            _snippet_for(text, set(terms)),
                            mtimes.get(str(fid), 0.0),
                        )
                    )
                    if len(hits) >= k:
                        break
                if len(hits) >= k:
                    break
        finally:
            conn.close()
    return hits[:k]
