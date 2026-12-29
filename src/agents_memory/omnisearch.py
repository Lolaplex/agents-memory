"""Unified cross-plane omnisearch over memory, tree, traces, and docs."""
from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

PLANES = ("memory", "tree", "traces", "docs")
_RRF_K = 60.0
_SNIPPET_LIMIT = 240


def _tokens(query: str) -> list[str]:
    return re.findall(r"\w+", query.casefold())


def _clip(text: Any, limit: int = _SNIPPET_LIMIT) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    clean = re.sub(r"</?b>", "", clean)
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)].rstrip() + "…"


def _normalize_planes(planes: Iterable[str] | str | None) -> list[str]:
    if planes is None:
        return list(PLANES)
    if isinstance(planes, str):
        raw: Iterable[str] = planes.split(",")
    else:
        raw = planes
    out: list[str] = []
    invalid: list[str] = []
    for item in raw:
        for part in str(item).split(","):
            name = part.strip().casefold()
            if not name:
                continue
            if name not in PLANES:
                invalid.append(name)
                continue
            if name not in out:
                out.append(name)
    if invalid:
        unknown = ", ".join(sorted(set(invalid)))
        raise ValueError(f"unknown omnisearch plane(s): {unknown}")
    return out


def _found(query: str, *, planes: list[str], terms: Iterable[str], limit: int, project: str) -> list[dict[str, Any]]:
    from .find import find

    hits = []
    for row in find(query, terms=terms, project=project, kinds=planes, limit=limit):
        plane = "memory" if row["source"] == "memory" else row["source"]
        hits.append({
            "plane": plane,
            "id": row["id"],
            "title": row["title"],
            "snippet": _clip(row["snippet"]),
            "score": row["score"],
            "ref": f"{row['file']}:{row['line']}" if plane == "memory" else row["read_ref"],
        })
    return hits


def _tree_matches(node: dict[str, Any], query: str, tokens: list[str]) -> bool:
    from .tree import _matches

    return _matches(node, query, tokens)


def _tree_lane(query: str, *, limit: int) -> list[dict[str, Any]]:
    from .tree import default_memory_root, zoom

    view = zoom(default_memory_root(), "root", depth=3, query=query)
    tokens = [token.casefold() for token in query.split() if token.strip()]
    target_kinds = {"domain", "file", "section"}
    nodes: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    matched_ids: set[str] = set()

    def index_nodes(node: dict[str, Any]) -> None:
        ident = str(node.get("id") or "")
        if ident:
            by_id[ident] = node
        nodes.append(node)
        for child in node.get("children", []):
            index_nodes(child)

    for child in view.get("children", []):
        index_nodes(child)

    for node in nodes:
        kind = str(node.get("kind") or "")
        ident = str(node.get("id") or "")
        if not ident:
            continue
        if kind in target_kinds and _tree_matches(node, query, tokens):
            matched_ids.add(ident)
        elif kind == "bullet" and _tree_matches(node, query, tokens):
            parent_section = str(node.get("parent_section") or "")
            if parent_section in by_id:
                matched_ids.add(parent_section)
            else:
                file_id = str(node.get("file_id") or "")
                file_node_id = f"file:{file_id}"
                if file_node_id in by_id:
                    matched_ids.add(file_node_id)

    hits: list[dict[str, Any]] = []
    for node in nodes:
        if len(hits) >= max(1, limit):
            break
        kind = str(node.get("kind") or "")
        ident = str(node.get("id") or "")
        if kind not in target_kinds or ident not in matched_ids:
            continue
        label = str(node.get("label") or ident)
        hits.append({
            "plane": "tree",
            "id": ident,
            "title": label,
            "snippet": _clip(node.get("summary") or label),
            "score": 0.0,
            "ref": str(node.get("ref") or ident),
        })
    return hits


def _fuse(lanes: list[tuple[str, list[dict[str, Any]]]]) -> list[dict[str, Any]]:
    scores: dict[tuple[str, str], float] = {}
    best: dict[tuple[str, str], dict[str, Any]] = {}
    for plane, rows in lanes:
        seen_in_lane: set[str] = set()
        rank = 0
        for row in rows:
            ident = str(row.get("id") or row.get("ref") or row.get("title") or "")
            if not ident or ident in seen_in_lane:
                continue
            seen_in_lane.add(ident)
            rank += 1
            key = (plane, ident)
            scores[key] = scores.get(key, 0.0) + 1.0 / (_RRF_K + rank)
            best.setdefault(key, dict(row))

    plane_order = {plane: idx for idx, plane in enumerate(PLANES)}
    ordered = sorted(
        scores,
        key=lambda key: (-scores[key], plane_order.get(key[0], len(PLANES)), key[1]),
    )
    hits: list[dict[str, Any]] = []
    for key in ordered:
        row = best[key]
        hits.append({
            "plane": row.get("plane") or key[0],
            "id": str(row.get("id") or key[1]),
            "title": str(row.get("title") or row.get("id") or key[1]),
            "snippet": str(row.get("snippet") or ""),
            "score": round(scores[key], 8),
            "ref": str(row.get("ref") or row.get("id") or key[1]),
        })
    return hits


def omnisearch(
    query: str,
    *,
    planes: list[str] | None = None,
    limit: int = 20,
    project: str = "",
    terms: Iterable[str] = (),
    workspace: Any = None,
) -> dict[str, Any]:
    """Memory, chats and documents from one index, and the outline of memory.

    ``workspace`` searches there, else in the ambient workspace. Without a
    ``project`` all registered ones are searched, except in a shared workspace.
    """
    from .store import pinned_store, projects_for_agent

    with pinned_store(workspace):
        return _omnisearch(query, planes=planes, limit=limit, project=projects_for_agent(project), terms=terms)


def _omnisearch(
    query: str, *, planes: list[str] | None, limit: int, project: str, terms: Iterable[str]
) -> dict[str, Any]:
    from .find import available
    from .tree import default_memory_root

    q = str(query or "").strip()
    selected = _normalize_planes(planes)
    if not q or not selected:
        return {"ok": True, "query": q, "planes_searched": [], "total": 0, "hits": []}
    limit = max(1, int(limit or 20))
    there = available()
    selected = [plane for plane in selected if plane == "tree" or plane in there]
    asked = [plane for plane in selected if plane != "tree"]
    hits: list[dict[str, Any]] = []
    if asked:
        hits = _found(q, planes=asked, terms=terms, limit=limit, project=str(project or "").strip())
    if "tree" in selected:
        if Path(default_memory_root()).is_dir():
            tree = _tree_lane(q, limit=limit)
            hits = _fuse([("found", hits), ("tree", tree)]) if hits else _fuse([("tree", tree)])
        else:
            selected.remove("tree")
    return {"ok": True, "query": q, "planes_searched": selected, "total": len(hits), "hits": hits[:limit]}
