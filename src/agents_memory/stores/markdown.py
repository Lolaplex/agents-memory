"""The default store: the markdown memory corpus.

Delegates to the existing ``search_memory`` path (exact substring, then
ranked FTS5 fill). The corpus root comes from the workspace, not from
this module — the store never resolves global state at import time.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..walksafe import _walk_files


class MarkdownStore:
    kind = "markdown"
    plane = "user"
    project = ""

    def __init__(self, mem_root: Path, name: str = "memory", *, plane: str = "user") -> None:
        self.root = Path(mem_root)
        self.name = name
        self.plane = plane

    def search(
        self,
        query: str,
        limit: int = 20,
        *,
        since: str = "",
        until: str = "",
    ) -> list[dict[str, Any]]:
        from ..store import search_memory

        return search_memory(query, limit=limit, include_stores=False)

    def status(self) -> dict[str, Any]:
        n = sum(1 for _ in _walk_files(self.root, ".md")) if self.root.is_dir() else 0
        return {
            "name": self.name,
            "kind": self.kind,
            "plane": self.plane,
            "project": self.project,
            "files": n,
            "root": str(self.root),
        }
