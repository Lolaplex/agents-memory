"""Store protocol — the plane-aware adapter seam.

One contract for every backing source: search() returns hit dicts with
``file``/``line``/``text`` keys plus stable ``id``, ``store``, ``plane``,
``project``, and optional provenance/read references. ``plane`` is strict:
``user``, ``workspace``, or ``project``. Project adapters are always bound
to one registered project slug.
"""

from __future__ import annotations

from typing import Any, Protocol


class SourceAdapter(Protocol):
    name: str
    kind: str
    plane: str  # user | workspace | project
    project: str  # registered slug, or empty

    def search(
        self,
        query: str,
        limit: int = 20,
        *,
        since: str = "",
        until: str = "",
    ) -> list[dict[str, Any]]:
        """Return up to ``limit`` hits for ``query``, best first."""
        ...

    def status(self) -> dict[str, Any]:
        """Health/counts for `stores list` and sense surfaces."""
        ...


# Backward-compatible name used by the first stores seam.
Store = SourceAdapter
