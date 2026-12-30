# Memory retrieval direction (agents-board #280)

Status: analysis complete, maintainer review pending. Evidence class: M
(file:line citations verified against agents-memory @ post-#273 dev).
Research output condensed from the explore run 2026-12-12.

## Lanes today

- **A: exact substring line-scan** — `store.py:2956-2993`. Whole query must
  appear verbatim on a single line. 2 hits/file cap, no ranking. Cheap,
  precise, owns the line-hash-id contract.
- **B: FTS5 fill** — `index.search_hybrid` (`index.py:330-397`), reached
  only when scope is user/all AND `fts.sqlite` pre-exists on disk
  (`store.py:3013-3014`). BM25 ranked. Snippet computed then discarded;
  hits re-mapped to first-term-line (`store.py:2878-2893`).
- **C: relations/backlinks** — `index.get_related` (`index.py:400-484`).
- **D: named-stores fan-out** — `stores/search.py` RRF k=60. Wired to
  nothing outside tests — orphan machinery.
- **E: project recall** — `get_project_memories` (`store.py:3385-3402`):
  unbounded whole-file concatenation.

## Measured weaknesses

- No recency signal anywhere (mtime stored, never read).
- Ranked lane silently absent: `search_memory` never triggers a build;
  in-process consumers never call `rebuild_index`. Cold index = exact-scan
  only.
- Workspace-plane memory on split hosts is never indexed
  (`rebuild_index` crawls USER_MEMORY + projects only, `index.py:172-218`).
- Decision 002 claims "FTS5 ∪ TF-IDF cosine → RRF, status: implemented" —
  no tf-idf/cosine code exists. Doc is a lie either way.
- FTS fill wrapped in bare `except Exception: pass` (`store.py:3051-3052`)
  — silent degradation.
- Token-budget blindness: unbounded project dump; MCP search_memory fixes
  limit=20, no caller control (`mcp_server.py:87`).
- `embeddings_db` stub exists with zero readers/writers.

## Ruling recommendation (steelman)

**No vector lane. Implement decision 002 properly plus plane-complete
indexing.** The repo's own bench evidence puts stdlib TF-IDF within
~0.627 MRR of local embedding stores; the measured gaps are all hygiene
gaps, cheap and testable. A vector lane violates stdlib-first/disposable-
cache culture, adds privacy-plane leak surface, and is justified later
only if a probe harness shows the fused FTS+TF-IDF ceiling being hit on
real queries.

## Replace/keep/remove

| Component | Verdict |
|---|---|
| Exact line-scan | keep |
| FTS5 index + rebuild | improve (plane-complete, build on demand) |
| search_memory hybrid merge | improve (scope gate, snippets, loud degradation) |
| TF-IDF lane (decision 002) | land or retract |
| Projection dedupe | keep |
| get_related/suggest_links | keep |
| stores/ fan-out | wire behind search_memory or delete |
| get_project_memories dump | improve (budget/sections) |
| embeddings_db stub | remove or document |

## Follow-up cards implied

1. Plane-complete FTS index (ws.memory indexed on split hosts).
2. Unconditional ranked lane (drop is_file gate + scope restriction,
   named degradation instead of except-pass).
3. Land-or-retract TF-IDF RRF with bench gate before re-marking 002.
4. Result quality: snippet usage, recency tie-break, MCP limit param.
5. Stores fan-out wire-or-delete decision.
6. get_project_memories token budget.
