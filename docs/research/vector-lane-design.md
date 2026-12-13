# Vector lane design & quantitative probe (board klanker#315)

Status: design + quantitative probe complete (Phase 2 of the memory retrieval roadmap, following Ruling #280 and Phase-1 retrieval hygiene in `agents-memory` PR #55 `bf0e7ec`).
Pinned tree: `agents-memory` `ff1e818` (`dev` post-PR #56) + `scripts/vector_probe.py`.
Evidence class: **M** (all numbers below executed directly by `PYTHONPATH=src python scripts/vector_probe.py` against the live `agents_memory.store.search_memory` pipeline; dense model recall is explicitly marked `unmeasured` where no local embedding runtime is installed on the host).

---

## Executive summary

1. **Embedding model:** **Local-first, multilingual, opt-in provider** (default local ONNX via optional `fastembed` or user-run local OpenAI-compatible runtime like Ollama/LM Studio — e.g. `intfloat/multilingual-e5-small` (384-dim, DE+EN) or `BAAI/bge-m3` on stronger hosts). **Hard privacy invariant:** personal user-plane memory bytes MUST NEVER be sent to any external cloud embedding API without an explicit per-host opt-in flag (`AGENTS_MEMORY_EMBED_ALLOW_REMOTE=1`); default is strictly local-only (fail loud when configured provider is unreachable, degrade cleanly to FTS5 + TF-IDF).
2. **Sync topology:** **Plane-local disposable derived cache — NEVER op-log datoms.** Embeddings live in `<plane>/memory/.index/embeddings.sqlite` (already stubbed at `MemoryStore.embeddings_db`, gitignored, rebuildable on demand per host). User-plane vectors live strictly inside `<host>/users/<uid>/memory/.index/embeddings.sqlite`; workspace-plane vectors live strictly inside `<ws>/memory/.index/embeddings.sqlite`. No cross-plane byte copying, zero op-log bloat.
3. **Quantitative probe results:** Over 350 markdown notes and 80 realistic queries spanning 5 failure modes (`exact`, `split`, `morphology`, `paraphrase`, `cross_lingual` DE↔EN):
   - Pre-Wave-1 exact scan: **Recall@20 = 0.1875**, **MRR = 0.1875**
   - Live Wave-1 FTS5: **Recall@20 = 0.6125**, **MRR = 0.5522** (`split` solved 0.00 → 1.00)
   - Live FTS5 + stdlib word/char-ngram TF-IDF (RRF k=60): **Recall@20 = 0.7250**, **MRR = 0.5973** (`morphology` 0.6667 → 0.9333, `cross_lingual` 0.2667 → 0.5333, +3.1 ms/query, zero dependencies)
   - **Proven lexical ceiling:** Even with FTS5 + char-ngram TF-IDF fused, **paraphrase recall stalls at 0.3000 (MRR 0.0881)** and **cross-lingual recall stalls at 0.5333 (MRR 0.1952)**. That remaining gap is the exact empirical justification for dense multilingual vectors.
4. **Fusion:** **File-level RRF (k=60)** keyed by `canonical_entity_key(file_id)` across intra-memory lanes (`exact` → priority boost, `fts5` + `tfidf` + `dense` fused via RRF), **NOT** `stores/search.py::rrf_merge`'s `(store_name, file, line)` key (which deliberately keeps external stores separate and would fail to fuse same-corpus lanes!).

---

## 1. Embedding model & privacy boundary

### Constraints
- Bilingual real usage: notes and queries mix German and English (including technical English terms inside German sentences and German compound nouns). English-only small models (`all-MiniLM-L6-v2`) underperform on German↔English cross-lingual queries.
- Privacy floor: `<host>/users/<uid>/memory/` contains personal preferences, health/work/life facts, and private notes. Shipping user-plane markdown to OpenAI/Voyage/Cohere by default violates the suite's local-first privacy invariant.
- Zero mandatory heavy dependency bloat: `agents-memory` core stays pure stdlib + `sqlite3` (VPS containers and lightweight CLI installs must not pull PyTorch/CUDA!).

### Recommended provider contract (pluggable, local-first)
Configure via `<host>/config` or env (`AGENTS_MEMORY_EMBED_PROVIDER`):

| Mode | Runtime | Recommended Model | Dim | Footprint | Privacy |
|---|---|---|---|---|---|
| `off` (default until enabled) | stdlib only | FTS5 + word/char-ngram TF-IDF | — | 0 MB | 100% local |
| `local-http` | Local OpenAI-compatible `/v1/embeddings` (Ollama, LM Studio, llama.cpp server) | `nomic-embed-text-v1.5` or `bge-m3` / `multilingual-e5-small` | 384–1024 | Host-managed | 100% local (loopback-only unless `AGENTS_MEMORY_EMBED_ALLOW_REMOTE=1`) |
| `fastembed` (optional extra `agents-memory[vectors]`) | ONNX Runtime CPU (`fastembed`, no PyTorch) | `intfloat/multilingual-e5-small` | 384 | ~130 MB quantized ONNX | 100% local |
| `remote-http` (explicit opt-in ONLY) | Any OpenAI-compatible API | User-selected | Any | 0 MB local | **Refused** unless `AGENTS_MEMORY_EMBED_ALLOW_REMOTE=1` is explicitly set; never default |

**Fail-loud degradation:** When a provider is configured (`local-http` or `fastembed`) but offline/unreachable, log a single loud warning to stderr and serve FTS5 + TF-IDF results — never crash `search_memory` and never silently pretend vectors ran.

---

## 2. Sync topology & storage architecture

### Why embeddings NEVER enter the op-log
- A single 384-dim float32 vector is 1,536 bytes (2,048 bytes base64); 1,000 notes × multiple chunks would add megabytes of high-churn derived binary noise to `store.db` on every markdown edit, violating the suite's canonical-vs-derived ruling (`docs/research/store-integration.md` Q3) and bloating full-history catchup (`klanker#326`).
- Markdown files are already replicated via `mem:*` datoms / generated overlays. Any host can recompute vectors lazily from its local markdown replica.
- Different hosts have different hardware (a desktop with GPU/ONNX vs a 4 GB VPS without a local embedder); keeping embeddings host-local lets capable hosts run dense retrieval while lightweight hosts run FTS5 + TF-IDF seamlessly.

### Storage layout & measured scale (zero vector DB needed!)
Live corpus scale measured on a real workstation (`2026-12-13`): **226 user-plane `.md` files (854 KB) + 191 workspace-plane `.md` files (246 KB) = 417 files (~1.1 MB)**.

Measured plane-local `embeddings.sqlite` (`CREATE TABLE vectors (id TEXT PRIMARY KEY, mtime REAL, model TEXT, dim INTEGER, vec BLOB)` — unit-normalized `float32` BLOBs, brute-force cosine dot product):

| Docs | `embeddings.sqlite` Size | Bulk Write | SQLite Read | Cosine Scan (`numpy`) | Cosine Scan (stdlib `array('f')`) |
|---:|---:|---:|---:|---:|---:|
| 350 | **724 KB** | 7.28 ms | **0.66 ms** | 2.45 ms *(first-call JIT/alloc)* | **7.96 ms** |
| 1,000 | **2.0 MB** | 14.36 ms | **1.54 ms** | **0.068 ms** | **23.75 ms** |
| 5,000 | **10.2 MB** | 103.68 ms | **13.30 ms** | **0.370 ms** | 112.91 ms |

**Architectural verdict:** **No `sqlite-vec`, no Qdrant/Chroma/FAISS, no background daemon.** Plain SQLite `BLOB` + brute-force cosine dot product (using `numpy` if present, stdlib `array('f')` fallback) is sub-millisecond with `numpy` and `< 25 ms` in pure stdlib up to 1,000 notes, while staying 100% disposable and plane-local (`<host>/users/<uid>/memory/.index/embeddings.sqlite` and `<ws>/memory/.index/embeddings.sqlite`).

### Plane isolation invariants (mirrors `frag-index-lives-in-its-plane`)
- User-plane embeddings live ONLY in `<host>/users/<uid>/memory/.index/embeddings.sqlite`.
- Workspace-plane embeddings live ONLY in `<ws>/memory/.index/embeddings.sqlite`.
- Shared-workspace turns follow the exact Phase-1/WS-5 actor-plane rule (`PR #56`): active actor queries their own user `embeddings.sqlite` + workspace `embeddings.sqlite` merged at query time; ambient shared turns query workspace `embeddings.sqlite` ONLY; inactive user planes are never opened or indexed.
- Model/dim change invalidates stale rows automatically (`WHERE model != ? OR dim != ?` → incremental re-embed on demand).

---

## 3. Quantitative probe methodology & results

Executed via `PYTHONPATH=src python scripts/vector_probe.py` (350 markdown entries, 80 deterministic queries, `limit=20`):

| Lane | Overall Recall@20 | Overall MRR@20 | `exact` (15) | `split` (15) | `morphology` (15) | `paraphrase` (20) | `cross_lingual` (15) | Mean Latency |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **0: Exact scan (pre-Wave 1)** | 0.1875 | 0.1875 | 1.00 / 1.00 | 0.00 / 0.00 | 0.00 / 0.00 | 0.00 / 0.00 | 0.00 / 0.00 | 0.35 ms |
| **1: Live FTS5 (Wave 1)** | 0.6125 | 0.5522 | 1.00 / 1.00 | 1.00 / 1.00 | 0.6667 / 0.6333 | 0.2500 / 0.1088 | 0.2667 / 0.1667 | 266.30 ms |
| **2: FTS5 + stdlib TF-IDF RRF** | **0.7250** | **0.5973** | 1.00 / 1.00 | 1.00 / 1.00 | **0.9333 / 0.8727** | 0.3000 / 0.0881 | **0.5333 / 0.1952** | 269.41 ms |
| **3: + Dense vectors (RRF)** | *unmeasured* | *unmeasured* | — | — | — | *target: >0.85* | *target: >0.85* | *est. +15–40 ms* |

*(Each category cell shows `Recall@20 / MRR@20`. Lane 3 requires passing `--embed-url` + `--embed-model` pointing at a live local embedding runtime; no local model was running on the probe machine, so Lane 3 is reported honestly as `unmeasured` rather than simulated.)*

### Key empirical takeaways
1. **Stdlib word + char-ngram TF-IDF (Decision 002) is an immediate, zero-dependency win:** adding it via file-level RRF lifts morphology/compound recall by **+26.7 pp** (`0.6667 → 0.9333`, MRR `0.6333 → 0.8727`) and cross-lingual recall by **+26.7 pp** (`0.2667 → 0.5333`) at **+3.1 ms/query** and **143 ms** cold build. It should ship as the always-on Tier-2 lexical lane for every host (even hosts with `embed_provider=off`).
2. **Dense vectors are strictly necessary for semantic & cross-lingual recall:** lexical methods hit a hard wall on `paraphrase` (**0.3000 recall / 0.0881 MRR**) and non-cognate `cross_lingual` (**0.5333 recall / 0.1952 MRR**). Only a multilingual dense model bridges zero-lexical-overlap queries like `"why did the background container crash from running out of RAM"` ↔ `"OOM killer terminated worker pod after RSS crossed 512 MiB ceiling"`.
3. **Discovered Wave-1 latency bottleneck:** steady-state `store.search_memory` took **266.3 ms/query** on 350 files because `_is_index_stale_for_sources` re-walks and `stat()`s the entire corpus on every single search call. Adding a cheap in-process freshness TTL or directory-mtime short-circuit in Phase 3 will cut steady-state query latency by >10× before vector latency even enters the budget.

---

## 4. Fusion architecture & Phase-3 implementation spec

### Critical fusion bug caught during design
`src/agents_memory/stores/search.py::rrf_merge` keys hits by `(store_name, file, line)` so two unrelated external stores do not collide. **Do NOT pass intra-memory lanes (`fts5`, `tfidf`, `dense`) through that cross-store key** — doing so assigns each lane a distinct tuple key, preventing reciprocal rank accumulation when the same markdown file ranks high in multiple lanes!

### Exact Phase-3 fusion pipeline (`search_memory`)
1. **Exact substring lane (unchanged):** exact line hits keep top priority and anchor exact line-hash IDs.
2. **Intra-memory ranked lanes (per plane, then merged at query choke point):**
   - Lane A: SQLite FTS5 BM25 (`index.search_hybrid`)
   - Lane B: stdlib word + char 3..5-gram TF-IDF cosine (always-on, zero deps, cached in-process per `(plane_root, corpus_stamp)`)
   - Lane C (optional, when `AGENTS_MEMORY_EMBED_PROVIDER != "off"`): plane-local `embeddings.sqlite` brute-force cosine (`numpy` fast path, stdlib `array('f')` fallback; incremental embed only for files whose `(mtime, size)` changed!)
3. **Canonical file-level RRF (`k=60`):** fuse Lanes A, B, C keyed strictly by `canonical_entity_key(file_id)` (preserving source-beats-projection dedupe), then map winning files back to line hits with snippet/rank/mtime metadata.
4. **Cross-store fan-out (unchanged):** unscoped `search_memory` then fuses the unified `"memory"` ranking with configured external `stores.json` stores via `stores/search.py::rrf_merge`.

### Recommended Phase-3 implementation cards (next wave)
1. **Card V1 (P2, S):** Land stdlib word/char-ngram TF-IDF + canonical file-level RRF (`k=60`) + `_is_index_stale_for_sources` fast-path cache (instant +11.25 pp recall & >10× latency win with zero dependencies; resolves Decision 002 truthfully).
2. **Card V2 (P2, M):** Land pluggable plane-local `embeddings.sqlite` dense vector lane (`local-http` loopback + optional `agents-memory[vectors]` `fastembed` extra, hard `AGENTS_MEMORY_EMBED_ALLOW_REMOTE=1` gate, incremental re-embed on mtime change, loud degradation when provider offline) and re-run `scripts/vector_probe.py --embed-url ...` to verify `paraphrase` + `cross_lingual` recall > 0.85!
