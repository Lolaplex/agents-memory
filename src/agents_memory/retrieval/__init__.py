"""Waterfall retrieval behind ``search_memory``.

One query walks an ordered list of lanes; each lane pushes hits into a
shared :class:`~agents_memory.retrieval.waterfall.Merge` that owns canonical
entity dedupe, two-level deferral and the limit cut. A failing lane prints
to stderr and the waterfall continues — lanes degrade, never kill search.

Lane order: :class:`~agents_memory.retrieval.lanes.ExactLane` (substring
scan, overflow deferred to pipeline end),
:class:`~agents_memory.retrieval.lanes.MtreeLane` (merge-tree coverage,
skipped when saturated), :class:`~agents_memory.retrieval.lanes.FtsLane`
(FTS5/TF-IDF/dense RRF fill, always invoked to keep derived indexes warm).
Cross-store plane fusion stays a post-stage in ``store`` — it merges
rankings, not candidates.
"""

from __future__ import annotations

from typing import Any

from .context import SearchContext, build_context
from .lanes import ExactLane, FtsLane, MtreeLane
from .waterfall import run_waterfall

__all__ = ["SearchContext", "build_context", "run_waterfall", "search_memory"]


def search_memory(
    query: str,
    project: str = "",
    limit: int = 20,
    scope: str = "",
    include_stores: bool = True,
) -> list[dict[str, Any]]:
    """The retrieval entry point — see ``store.search_memory`` for the contract."""
    ctx = build_context(query, project=project, limit=limit, scope=scope)
    hits = run_waterfall(ctx, [ExactLane(), MtreeLane(), FtsLane()])
    if include_stores:
        from .. import store as _store

        hits = _store._merge_plane_store_hits(
            ctx.query, hits, ctx.limit, scope=ctx.scope, project=ctx.token
        )
    return hits[: ctx.limit]
