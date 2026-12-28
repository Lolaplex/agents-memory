"""The lane runner — one shared merge machine for every retrieval lane.

``Merge`` is the only place that knows about canonical entity dedupe,
deferral and the limit cut. Lanes are imperative collectors: ``collect``
pulls candidates from wherever it lives and calls ``merge.offer(...)``;
bookkeeping identical for every lane lives here exactly once.

Deferral levels (both existed implicitly before; now they are the API):

- ``"lane"`` — candidate held until the current lane's pass finishes, then
  fills remaining slots (FTS projection copies wait for their source doc).
- ``"pipeline"`` — candidate appended after ALL lanes (exact-scan overflow
  lines from a file that already produced a hit).
"""

from __future__ import annotations

import sys
from typing import Any, Protocol


class Lane(Protocol):
    """One stage of the waterfall.

    ``eager`` lanes are invoked even once the result is saturated (the
    ranked index lane always runs so a cold index self-heals on every
    query); non-eager lanes are skipped once ``merge.full``.
    """

    name: str
    eager: bool

    def collect(self, ctx: Any, merge: Merge) -> None: ...


class Merge:
    """Ordered fill + canonical dedupe shared by every lane in one query."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.hits: list[dict[str, Any]] = []
        self.seen: set[str] = set()
        self.lane_deferred: dict[str, dict[str, Any]] = {}
        self.pipeline_tail: list[dict[str, Any]] = []

    @property
    def full(self) -> bool:
        return len(self.hits) >= self.ctx.limit

    def _canon(self, hit: dict[str, Any]) -> str:
        from .. import store as _store

        return _store.canonical_entity_key(str(hit.get("file") or ""))

    def seen_canon(self, canon: str) -> bool:
        return canon in self.seen

    def known(self, canon: str) -> bool:
        """Already emitted OR already lane-deferred — lanes use this to skip
        paying map/lookup cost for canons that can no longer win a slot."""
        return canon in self.seen or canon in self.lane_deferred

    def offer(self, hit: dict[str, Any], *, defer: str | None = None) -> None:
        if defer == "pipeline":
            self.pipeline_tail.append(hit)
            return
        canon = self._canon(hit)
        if canon in self.seen:
            return
        if defer == "lane":
            self.lane_deferred.setdefault(canon, hit)
            return
        self.hits.append(hit)
        self.seen.add(canon)

    def flush_lane(self) -> None:
        """Fill slots from this lane's deferred candidates, then drop them."""
        deferred = self.lane_deferred
        self.lane_deferred = {}
        for canon, hit in deferred.items():
            if self.full:
                break
            if canon in self.seen:
                continue
            self.hits.append(hit)
            self.seen.add(canon)

    def finish(self) -> list[dict[str, Any]]:
        for hit in self.pipeline_tail:
            if self.full:
                break
            self.hits.append(hit)
        return self.hits


def run_waterfall(ctx: Any, lanes: list[Lane]) -> list[dict[str, Any]]:
    merge = Merge(ctx)
    for lane in lanes:
        if merge.full and not lane.eager:
            continue
        try:
            lane.collect(ctx, merge)
        except Exception as exc:  # noqa: BLE001 - lanes degrade, never kill search
            print(
                f"agents-memory: {lane.name} lane unavailable; continuing "
                f"({type(exc).__name__}: {exc})",
                file=sys.stderr,
            )
        merge.flush_lane()
    return merge.finish()
