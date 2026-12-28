---
type: belief
id: frag-merge-tree-coverage-lane
provenance: 2026-12-28 — agents-brain#4 port; bench hybrid trav+mfs measured 1.000 hit / .982 MRR on the 30k-turn MSC corpus where plain FTS recall was the weak lane
ts: 2026-12-28
---

Coverage recall is a **deterministic lane behind `search_memory`**, not a
named store and not a second engine. The winning arm from
`lolaplex-bench/stores/hybrid.py` (traverse + manifest-seeded seeds) is
ported as `mtree.py`: a derived, plane-local SQLite index rebuilt from
markdown truth, gated by the same `documents`-signature staleness contract
as the FTS index.

Why a lane and not a store kind: the merge tree answers the *same* markdown
corpus the exact-scan and FTS lanes already cover — it is a different
*read* of the same truth, so fan-out registration would double-count it as
an independent source. Lanes fuse inside `search_memory` (exact substring
→ merge-tree coverage → bm25 fill), deduped by canonical file; stores fuse
across the plane boundary by RRF.

Structure: non-empty content lines are content-hash-deduped level-0 leaves
mapped back to every file:line; adjacent live leaves merge eagerly pairwise
(mechanical idf pick keeps the higher-surprise child as the merge block);
every node carries a subtree term-manifest and a `[lo,hi)` leaf-span.
Query = coverage-boundary seeding (smallest subtree whose manifest covers
every query term, nested candidates skipped) then manifest-guided descent —
all-term children first, then top partial-coverage children (default fanout
3, `AGENTS_MEMORY_MTREE_TOPC`).

Failure mode: the lane degrades, never kills search — any exception prints
to stderr and `search_memory` continues with the remaining lanes. The index
is disposable: rebuild follows the same mtime-signature staleness check as
`index.py`, and `AGENTS_MEMORY_MTREE=0` disables the lane entirely.
