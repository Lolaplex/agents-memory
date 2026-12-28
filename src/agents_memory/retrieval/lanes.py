"""The three memory-corpus lanes, in waterfall order.

Each lane is an imperative collector over the same :class:`SearchContext`;
dedupe, deferral and the limit cut all live in
:class:`~agents_memory.retrieval.waterfall.Merge` — lanes only decide what
to offer and when. Any lane may raise; the runner degrades it to a stderr
note and continues.
"""

from __future__ import annotations

import re
from typing import Any

from .context import SearchContext, entry_for
from .waterfall import Merge


class ExactLane:
    """Substring scan over the scoped file list — always runs.

    Per-file hits are capped (``EXACT_HITS_PER_FILE``); the first hit for a
    canonical entity wins its slot, overflow lines from the owning file are
    pipeline-deferred, and projection copies behind a claimed canonical key
    are dropped entirely.
    """

    name = "exact"
    eager = True

    def collect(self, ctx: SearchContext, merge: Merge) -> None:
        from .. import store as _store

        owners: dict[str, str] = {}
        for ident, path in ctx.scan:
            entry = entry_for(ctx, path)
            lines = _store._read_cached_lines(
                path, entry.mtime_ns if entry else None
            )
            n = 0
            for i, line in enumerate(lines, 1):
                if not ctx.q or ctx.q not in line.lower():
                    continue
                hit = _store._line_search_hit(ident, i, line)
                canon = _store.canonical_entity_key(ident)
                owner = owners.get(canon)
                if owner is None:
                    owners[canon] = ident
                    merge.offer(hit)
                elif owner == ident:
                    merge.offer(hit, defer="pipeline")
                # else: projection duplicate of a canonical entity already
                # represented — same logical note, dropped entirely.
                n += 1
                if n >= _store.EXACT_HITS_PER_FILE:
                    break


class MtreeLane:
    """Merge-tree coverage lane (agents-brain#4).

    Deterministic all-terms coverage over content-hash-deduped lines —
    surfaces the fact line even when bm25 ranking buries it. Index-backed,
    so it is skipped entirely once earlier lanes saturate the result.
    """

    name = "mtree"
    eager = False

    def collect(self, ctx: SearchContext, merge: Merge) -> None:
        from .. import mtree as _mtree
        from .. import store as _store

        if not _mtree.enabled():
            return
        _mtree.ensure_fresh_mtree()
        for rank_i, (fid, lno, text, snip, mtime) in enumerate(
            _mtree.mtree_search(
                ctx.query, scope=ctx.scope, token=ctx.token, limit=ctx.limit
            ),
            1,
        ):
            if merge.full:
                break
            if not _store._fts_doc_allowed(fid, ctx.scope, ctx.token):
                continue
            canon = _store.canonical_entity_key(fid)
            if merge.seen_canon(canon):
                continue
            hit = _store._line_search_hit(fid, lno, text)
            hit["snippet"] = snip
            hit["rank"] = rank_i
            hit["mtime"] = mtime
            merge.offer(hit)


class FtsLane:
    """Ranked fill — FTS5 ∪ TF-IDF ∪ dense, file-level RRF, mapped to lines.

    ``eager`` because ``search_hybrid`` must run on every query: it carries
    the ensure-fresh rebuild check for the derived indexes even when earlier
    lanes saturate the result.

    Projection copies (``canon != fid``) are lane-deferred — their source
    doc may still rank below and must win; copies whose source never
    surfaces fill after the source pass.
    """

    name = "fts"
    eager = True

    def collect(self, ctx: SearchContext, merge: Merge) -> None:
        from .. import index as _idx
        from .. import store as _store

        ranked = _idx.search_hybrid(
            ctx.query, project=ctx.token, limit=ctx.limit, scope=ctx.scope
        )
        for h in ranked:
            if merge.full:
                break
            fid = str(h.get("id") or "").strip()
            if not fid or not _store._fts_doc_allowed(fid, ctx.scope, ctx.token):
                continue
            canon = _store.canonical_entity_key(fid)
            if merge.known(canon):
                continue
            mapped = self._map_hit(fid, ctx.query, h)
            if mapped is None:
                continue
            merge.offer(mapped, defer="lane" if canon != fid else None)

    @staticmethod
    def _map_hit(
        fid: str, query: str, ranked_hit: dict[str, Any]
    ) -> dict[str, Any] | None:
        mapped = _fts_file_hit(fid, query)
        if mapped is None:
            return None
        for key in ("snippet", "rank", "mtime"):
            if key in ranked_hit:
                mapped[key] = ranked_hit[key]
        return mapped


def _fts_file_hit(fid: str, query: str) -> dict[str, Any] | None:
    """Map a ranked document id to a real line hit (word match, then char-ngram fallback)."""
    from .. import store as _store

    try:
        path = _store.resolve_memory_path(fid)
    except (FileNotFoundError, OSError, ValueError):
        return None
    if not path.is_file():
        return None
    terms = [t.lower() for t in re.findall(r"\w+", query)]
    if not terms:
        return None
    lines = _store._read_cached_lines(path)
    for i, line in enumerate(lines, 1):
        low = line.lower()
        if any(t in low for t in terms):
            return _store._line_search_hit(fid, i, line)
    # Hybrid TF-IDF fallback: morphology/compound or cross-lingual hits may match
    # via char n-grams rather than literal whole-word substrings. Pick the line
    # with the strongest n-gram overlap, else the first non-empty body line.
    from ..tfidf import extract_features

    q_feats = set(extract_features(query))
    best_idx = 0
    best_line = ""
    best_overlap = 0
    first_idx = 0
    first_line = ""
    in_fm = False
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if i == 1 and stripped == "---":
            in_fm = True
            continue
        if in_fm:
            if stripped == "---":
                in_fm = False
            continue
        if not stripped:
            continue
        if first_idx == 0:
            first_idx, first_line = i, line
        if q_feats:
            overlap = len(q_feats & set(extract_features(stripped)))
            if overlap > best_overlap:
                best_overlap = overlap
                best_idx, best_line = i, line
    if best_idx:
        return _store._line_search_hit(fid, best_idx, best_line)
    if first_idx:
        return _store._line_search_hit(fid, first_idx, first_line)
    return None
