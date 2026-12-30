"""``find`` in the shape the search box of an app shows: memory, chats and documents."""
from __future__ import annotations

import re
from typing import Any


def omnisearch(query: str, *, limit: int = 20, project: str = "", workspace: Any = None, everywhere: bool = False) -> dict[str, Any]:
    """Search ``workspace``, else the ambient one, and all its registered projects.

    A shared workspace shows no project unless one is named.
    """
    from .find import available, find
    from .store import pinned_store, projects_for_agent

    query = str(query or "").strip()
    if not query:
        return {"ok": True, "query": "", "planes_searched": [], "total": 0, "hits": []}
    with pinned_store(workspace):
        planes = available()
        rows = find(query, project=projects_for_agent(project), kinds=planes, limit=max(1, int(limit or 20)), _everywhere=everywhere)
    hits = []
    for row in rows:
        snippet = " ".join(re.sub(r"</?b>", "", row["snippet"]).split())
        hit = {
            "plane": row["source"],
            "id": row["id"],
            "title": row["title"],
            "snippet": snippet if len(snippet) <= 240 else snippet[:239].rstrip() + "…",
            "score": row.get("score", 0.0),
            "ref": f"{row['file']}:{row['line']}" if row["source"] == "memory" else row["read_ref"],
        }
        if "workspace" in row:
            hit["workspace"] = row["workspace"]
        hits.append(hit)
    return {"ok": True, "query": query, "planes_searched": sorted(planes), "total": len(hits), "hits": hits}
