"""Fan-out search over named stores — RRF merge of per-store ranked lists.

Each source returns its own ranked hits; ranks fuse via reciprocal rank
fusion (k=60) so no source needs commensurate scores. The merge key is
``(store, hit identity)``: external coordinate systems are incompatible,
while repeated identity within one source dedupes correctly.
"""

from __future__ import annotations

import inspect
from typing import Any

from .registry import list_stores, store_visible, user_plane_legally_visible

_RRF_K = 60


def _hit_identity(hit: dict[str, Any]) -> str:
    ident = str(hit.get("id") or "").strip()
    if ident:
        return ident
    return f"{hit.get('file', '')}:{hit.get('line', 0)}"


def rrf_merge(
    rankings: list[tuple[str, list[dict[str, Any]]]], limit: int = 20
) -> list[dict[str, Any]]:
    """RRF-merge ``(store name, ranked hits)`` lanes into one hit list."""
    limit = max(1, limit)
    rrf: dict[tuple[str, str], float] = {}
    best: dict[tuple[str, str], dict[str, Any]] = {}
    for store_name, hits in rankings:
        seen_in_lane: set[str] = set()
        rank = 0
        for hit in hits:
            identity = _hit_identity(hit)
            if identity in seen_in_lane:
                continue
            seen_in_lane.add(identity)
            key = (store_name, identity)
            rrf[key] = rrf.get(key, 0.0) + 1.0 / (_RRF_K + rank)
            rank += 1
            merged = best.setdefault(key, dict(hit))
            merged.setdefault("store", store_name)
            merged.setdefault("source", store_name)
            merged.setdefault("id", f"store:{store_name}:{identity}")
    ordered = sorted(rrf.items(), key=lambda kv: -kv[1])
    return [best[k] | {"rrf": round(score, 6)} for (k, score) in ordered[:limit]]


def _search_adapter(
    source: Any,
    query: str,
    *,
    limit: int,
    since: str = "",
    until: str = "",
) -> list[dict[str, Any]]:
    """Call one adapter, tolerating pre-plane adapters without date kwargs."""
    try:
        params = inspect.signature(source.search).parameters
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if accepts_kwargs or "since" in params or "until" in params:
            return source.search(query, limit=limit, since=since, until=until)
    except (TypeError, ValueError):
        pass
    return source.search(query, limit=limit)


def _collect_store_rankings(
    query: str,
    store: str = "",
    limit: int = 20,
    skip_memory: bool = False,
    *,
    scope: str = "",
    project: str = "",
    user_visible: bool | None = None,
    since: str = "",
    until: str = "",
) -> tuple[list[tuple[str, list[dict[str, Any]]]], list[dict[str, Any]]]:
    rankings: list[tuple[str, list[dict[str, Any]]]] = []
    rows: list[dict[str, Any]] = []
    if user_visible is None:
        user_visible = user_plane_legally_visible()
    for s in list_stores():
        name = getattr(s, "name", None) or s.get("name", "?")
        if store and name != store:
            continue
        if skip_memory and name in ("memory", "workspace-traces", "workspace-docs"):
            continue  # these are in the search index
        if not store and not store_visible(
            s, scope=scope, project=project, user_visible=user_visible
        ):
            continue
        if isinstance(s, dict):  # refusal row from the registry
            rows.append({"store": name, "error": s.get("error", "refused")})
            continue
        try:
            hits = _search_adapter(s, query, limit=limit, since=since, until=until)
        except Exception as e:  # a store that raises is a named refusal
            rows.append({"store": name, "error": f"{type(e).__name__}: {e}"})
            continue
        plane = str(getattr(s, "plane", "") or "")
        source_project = str(getattr(s, "project", "") or "")
        for hit in hits:
            hit.setdefault("store", name)
            hit.setdefault("source", name)
            hit.setdefault("plane", plane)
            hit.setdefault("project", source_project)
            hit.setdefault("provenance", {})
        rows.append({"store": name, "hits": len(hits)})
        rankings.append((name, hits))
    return rankings, rows


def extra_store_rankings(
    query: str,
    limit: int = 20,
    *,
    scope: str = "",
    project: str = "",
    user_visible: bool | None = None,
    since: str = "",
    until: str = "",
) -> tuple[list[tuple[str, list[dict[str, Any]]]], list[dict[str, Any]]]:
    """Ranked lanes for visible non-memory sources plus status rows."""
    return _collect_store_rankings(
        query,
        limit=limit,
        skip_memory=True,
        scope=scope,
        project=project,
        user_visible=user_visible,
        since=since,
        until=until,
    )


def search_stores(query: str, store: str = "", limit: int = 20) -> dict[str, Any]:
    """Search one named store or fan out over all and RRF-merge.

    Returns {"hits": [...], "stores": [per-store status/failure rows]}.
    Each hit carries ``store`` (which store produced it).
    """
    limit = max(1, limit)
    rankings, rows = _collect_store_rankings(query, store=store, limit=limit)
    return {"hits": rrf_merge(rankings, limit=limit), "stores": rows}
