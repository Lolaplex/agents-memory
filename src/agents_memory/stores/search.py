"""Fan-out search over named stores — RRF merge of per-store ranked lists.

Each store returns its own ranked hits; ranks fuse via reciprocal rank
fusion (k=60, the standard RRF constant) so no store needs
commensurate scores. Refusal/error stores surface as named rows, not
silence.
"""

from __future__ import annotations

from typing import Any

from .registry import list_stores

_RRF_K = 60


def rrf_merge(
    rankings: list[tuple[str, list[dict[str, Any]]]], limit: int = 20
) -> list[dict[str, Any]]:
    """RRF-merge ``(store name, ranked hits)`` lanes into one hit list."""
    limit = max(1, limit)
    rrf: dict[tuple, float] = {}
    best: dict[tuple, dict[str, Any]] = {}
    for store_name, hits in rankings:
        for rank, hit in enumerate(hits):
            # file/line coordinates are store-local, so provenance is part of
            # the identity key; otherwise two unrelated line-1 rows collapse.
            key = (store_name, hit.get("file"), hit.get("line"))
            rrf[key] = rrf.get(key, 0.0) + 1.0 / (_RRF_K + rank)
            merged = best.setdefault(key, dict(hit))
            merged.setdefault("store", store_name)
            if "id" not in merged:
                merged["id"] = (
                    f"store:{store_name}:{merged.get('file', '')}:{merged.get('line', 0)}"
                )
    ordered = sorted(rrf.items(), key=lambda kv: -kv[1])
    return [best[k] | {"rrf": round(score, 6)} for (k, score) in ordered[:limit]]


def _collect_store_rankings(
    query: str,
    store: str = "",
    limit: int = 20,
    skip_memory: bool = False,
) -> tuple[list[tuple[str, list[dict[str, Any]]]], list[dict[str, Any]]]:
    rankings: list[tuple[str, list[dict[str, Any]]]] = []
    rows: list[dict[str, Any]] = []
    for s in list_stores():
        name = getattr(s, "name", None) or s.get("name", "?")
        if store and name != store:
            continue
        if skip_memory and name == "memory":
            continue
        if isinstance(s, dict):  # refusal row from the registry
            rows.append({"store": name, "error": s.get("error", "refused")})
            continue
        try:
            hits = s.search(query, limit=limit)
        except Exception as e:  # a store that raises is a named refusal
            rows.append({"store": name, "error": f"{type(e).__name__}: {e}"})
            continue
        rows.append({"store": name, "hits": len(hits)})
        rankings.append((name, hits))
    return rankings, rows


def extra_store_rankings(
    query: str, limit: int = 20
) -> tuple[list[tuple[str, list[dict[str, Any]]]], list[dict[str, Any]]]:
    """Ranked lanes for configured non-memory stores plus their status rows."""
    return _collect_store_rankings(query, limit=limit, skip_memory=True)


def search_stores(query: str, store: str = "", limit: int = 20) -> dict[str, Any]:
    """Search one named store or fan out over all and RRF-merge.

    Returns {"hits": [...], "stores": [per-store status/failure rows]}.
    Each hit carries ``store`` (which store produced it).
    """
    limit = max(1, limit)
    rankings, rows = _collect_store_rankings(query, store=store, limit=limit)
    return {"hits": rrf_merge(rankings, limit=limit), "stores": rows}
