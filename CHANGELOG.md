# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Removed
- One index, one search. The second index (`fts.sqlite`, `index.py`), the memory tree (`zoom`), the local viewer (`serve`, `web`), `related`, `rebuild-index` and the retrieval bench are gone. An old index is deleted at the next search.
- Nine MCP tools that nobody called: `auto_distill`, `get_staging_inbox`, `distill_batch`, `inventory_projects`, `ignore_project`, `get_related`, `detect_import_sources`, `memory_zoom`, `omnisearch`. The commands `distill`, `inventory` and `ingest detect` do their work.

### Added
- `distill --json` prints the whole staging inbox, `distill --batch` files or drops bullets from a JSON list.
- `AGENTS_SEARCH_WORKSPACES=all` extends memory, chat, and document search to the other non-shared workspaces of the host with `ws:<workspace>/` hit ids; `omnisearch(..., everywhere=True)` exposes the same fan-out to the owning app.

### Fixed
- The exact lane finds whole words only. "hi" was found in "this" and "history".

### Added
- One search over memory files, past chats and documents (`agents_memory.find`), behind `search_memory`, `omnisearch` and the CLI. The caller passes `terms`, other wordings also in another language (CLI: `--term`). See decision 003 for the measurements. `omnisearch(workspace=…)` searches another workspace than the ambient one.
- Added ABI conformance fixture `010-search-delete-roundtrip.json` covering add, search, delete, and post-delete absence roundtrip.

### Changed
- The MCP tool `search_memory` searches all registered projects unless one is named. In a shared workspace it searches none of them unless one is named.

### Removed
- The merge tree, TF-IDF and embedding lanes with `AGENTS_MEMORY_MTREE` and `AGENTS_MEMORY_EMBED_*`, the unused `agents_memory.unified_index`, and `scripts/vector_probe.py`.

## [1.5.0] - 2026-12-28

### Added
- Merge-tree coverage retrieval lane (`agents-brain#4`): `agents_memory.mtree` builds a plane-local eager merge tree over fact lines — coverage-boundary seeding descends the smallest subtrees whose manifest covers every query term to verbatim leaves. On a 30,240-note corpus it lifts `search_memory` recall from 0.20 to 0.997 hit-rate (0.971 adjusted MRR) at parity with the standalone benchmark arm. `AGENTS_MEMORY_MTREE=0` disables.

### Changed
- Retrieval refactored into named modules: `agents_memory.retrieval` (explicit waterfall — exact scan → merge-tree coverage → FTS5/TF-IDF/dense RRF fill — over a shared `SearchContext`), `agents_memory.placement` (memory placement as a named resolver table), and `agents_memory.paths` (the `file_id`/`resolve_memory_path` security boundary). `search_memory` is now ~10 lines of orchestration; ~250 lines of dead code removed.
- Ruff modernization across the package: PEP 585/604 annotations, import hygiene, and a `B006` mutable-default fix in `detect_import_sources` (no behavior change).
- `merge_agent_mcp` now delegates MCP registration to `agents_workspace.apps.set_connected`; the package's own JSONC/Zed merging copy is deleted and Zed tool permissions are no longer touched.

### Fixed
- Per-query corpus traversal (`agents-brain#6`): every `search_memory` re-walked and re-statted the whole store three times (~25s on 30k files). `agents_memory.sources` now serves one generation-keyed `CorpusSnapshot` from a single `os.scandir` walk shared by the index staleness check, merge-tree staleness check, scoped file lists, and the sig-validated line cache — warm queries answer in ~1.5–2.5s.
- MCP server boot blocked `initialize` behind an unconditional full-corpus `rebuild_index` (>120s handshake timeout on large stores). Boot now runs `ensure_fresh_index`, answering `initialize` in ~5s.

### Added
- Unified cross-plane omnisearch (`agents-memory#371`): `agents_memory.omnisearch` searches memory exact/FTS/hybrid retrieval, hierarchical tree domain/file/section nodes, local workspace JSONL traces, and workspace markdown docs, then fuses the plane lanes with reciprocal rank fusion (`k=60`) into uniform `plane`/`id`/`title`/`snippet`/`score`/`ref` hits. CLI `omnisearch QUERY [--planes memory,tree,traces,docs] [--limit N] [--project SLUG] [--json]` and read-only MCP `omnisearch` expose the same backend; missing optional trace/docs directories are skipped cleanly.
- Universal import-source discovery (`agents-memory#360`): `agents_memory.import_detect` probes Cursor, Claude Code, Antigravity, VS Code/Copilot, Codex, and ChatGPT exports across Windows, macOS, and Linux data layouts using directory metadata only. CLI `ingest detect [--json]` and MCP `detect_import_sources` report availability, probe path, artifact counts, total bytes, estimated chats, and sample files without opening transcript content or writing caches/state.
- Hierarchical zoomable memory tree (`agents-memory#359`): `agents_memory.tree` builds deterministic root → domain → file → section/bullet projections with frontmatter titles, one-line summaries, line counts, and exact `<file_id>:<line>` refs. CLI `zoom` and MCP `memory_zoom` expose read-only depth-limited zoom with substring/token filtering and loud unknown-node/path-traversal failures.
- Cross-process advisory write locking for memory read-modify-write paths (`agents-memory#8`): Windows `msvcrt` / POSIX `fcntl` lockfiles live in the owning plane's disposable `.index/`, serialize threads and processes, and prevent lost bullets/corrupted staging files without any mandatory dependency.
- Rejected-value write gate (`agents-memory#7`): normalized rejected-note bullets refuse exact case/whitespace/punctuation-equivalent re-adds with the rejecting file and line in the error. `add_memory(..., force=True)`, CLI `--force`, and MCP `force` are the explicit reconsideration escape; promotion/distill and ingest staging writes surface the refusal instead of silently re-adding rejected facts.
- Plane-pure multi-source retrieval behind `search_memory` (`agents-memory#15`): automatic workspace trace and docs adapters plus registered-project repo-docs adapters fuse with memory through a second cross-store RRF level. Hits carry stable source ids plus `source`, `store`, `plane`, `project`, and provenance metadata; workspace traces support date pruning, frame/message scanning, bounded budgets, content-blob resolution, truncation markers, read references, and origin/transport/sync/event provenance.
- Optional local dense embedding lane (`klanker#342`): `AGENTS_MEMORY_EMBED_PROVIDER=local-http|fastembed` enables batch embeddings through a local OpenAI-compatible endpoint or fastembed, cached as unit-normalized float32 vectors in plane-local disposable `.index/embeddings.sqlite` with mtime/size/content-SHA/model validation. Dense similarity fuses with FTS5 and TF-IDF by canonical file-level RRF; numpy accelerates cosine scans when installed with a stdlib fallback.
- Machine-runnable ABI conformance fixtures in `abi/conformance/` plus `python -m agents_memory abi-check` and pytest coverage (`agents-memory#9`). Cases cover dump-file bans, staging lifecycle, revise-in-place append refusal, rejected freeze/value gate, closed frontmatter schema, project scoping, stable hit shape, and MCP tool names.
- Agent-created fenced memory files now emit `provenance: agent`; ingest entity cards emit `provenance: import`. Existing human provenance, `pin_kind`, and `checked_at` are preserved without rewriting human files merely to inject metadata.
- Hybrid FTS5 + stdlib word/char-ngram TF-IDF retrieval lane with canonical file-level RRF (`k=60`) inside `index.search_hybrid` (`klanker#341`): lifts morphology/compound and cross-lingual recall while remaining 100% pure stdlib, strictly plane-local, and automatically invalidated on any file change. `_fts_file_hit` now maps char-ngram-matched documents cleanly to their best matching line instead of dropping hits without exact whole-word overlap.
- `--help-json` emits `cordis_expose: true` so agents-harness auto-mounts this package's commands as Cordis tools when no checked-in manifest exists (#32/#34).
- Plane-complete build-on-demand FTS indexing: split hosts keep separate plane-local user/project and workspace indexes, merged only at query time; missing or stale derived indexes rebuild with one stderr build line.
- MCP `search_memory` accepts `limit` (default 20), and FTS-backed hits carry snippet, rank, and stored mtime metadata.
- `get_project_memories` accepts an approximate token budget (default 6000), omits oversize file sections whole, and reports the elided sections.
- `scripts/retrieval_bench.py` provides a deterministic few-hundred-entry recall bench comparing the legacy cold-index exact scan with the live retrieval pipeline.
- `scripts/vector_probe.py` quantitative retrieval and vector-lane probe (#315): Recall@k/MRR@k and latency across five realistic memory-search query classes (exact, split, morphology, paraphrase, cross-lingual) over a deterministic corpus, comparing the pre-Wave-1 exact baseline, live FTS5, FTS5+stdlib-TF-IDF fused via file-level RRF, and an optional dense-vector lane through a local OpenAI-compatible embedding endpoint (honestly `unmeasured` when no local runtime is configured — never fabricated), plus a plane-local `embeddings.sqlite` float32 footprint and brute-force cosine scan benchmark. Design write-up in `docs/research/vector-lane-design.md`.
- Configured non-memory stores are split by owning plane (`stores.json` in user versus workspace memory) and fuse only when legally visible: user scope uses the active user plane, workspace scope uses workspace memory/traces/docs, project scope uses that project's memory/repo docs, and shared-room turns never activate non-active or ambient user planes.

### Security
- Non-loopback dense embedding endpoints are refused unless `AGENTS_MEMORY_EMBED_ALLOW_REMOTE=1` explicitly acknowledges remote export of memory text. The provider default remains `off`, vector caches stay plane-local/gitignored, and `semantic=True` with no configured provider fails loudly instead of being silently ignored.
- Configured retrieval stores can no longer re-export another user's private plane: workspace-visible store paths inside `<host>/users/` are refused outright, and user-private configured stores may reference only the active actor's user plane. Automatic workspace trace/docs adapters never activate roots inside any user plane, even when domain overrides point there.
- Project registrations rooted inside a non-active user plane are not memory-accessible: registration, direct reads/writes, exact scans, FTS indexing/upserts, project memory aggregation, and repo-doc adapters refuse or skip them instead of treating registration as a cross-user re-export side channel.
- Shared workspaces honor only an explicitly resolved, locally initialized actor plane from `AGENTS_USER` / `AGENTS_USER_DIR`: mismatched, missing, or uninitialized planes fail closed, ambient shared and container turns resolve no user plane, and memory/rules access is confined to the active actor plane rather than every `<host>/users/<uid>` tree.
- Plane-local FTS indexing follows the declared actor plane in shared workspaces. The active actor and workspace corpora build separate indexes, inactive user planes are never scanned, and private user bytes are never copied into the workspace index.
- Recursive memory, staging, ingest, catalog, and indexing scans prune symlinks, Windows junctions, and other reparse points instead of following them to out-of-tree files.
- Memory writes replace secrets with `[redacted]` before disk and keep the surrounding text. Covered: common vendor token shapes, `Authorization` / `Proxy-Authorization` credentials, `key=value` secrets, URL userinfo, and PEM blocks that contain key material. Fixed-prefix tokens such as `ghp_` do not require a digit. Extra Python regexes come from `<memory>/redact.json` (`extra_patterns`) or `AGENTS_MEMORY_REDACT_PATTERNS`. Patterns with nested or ambiguous quantifiers are rejected. Extra patterns run on the whole write, in chunks of 8192 characters that overlap by 200 characters so a match start near the edge is still seen. That overlap is not a match-length cap. A match that reaches the end of a chunk is matched again at that start on the full text, and the whole span is replaced once. If a chunk scan or re-match times out, redaction fails closed through EOF so secrets in later windows cannot leak. When the `regex` module is installed, each chunk and that re-match also have a short match timeout. The same pass runs for the library, CLI, and MCP write tools. Redaction is used instead of rejecting the write so a fact that accidentally includes a secret is still stored. `secrets_redacted` is on the receipt object only; the receipt JSON schema is unchanged. Sync is unchanged.
- Aligned `sk-` token redaction with the canonical cross-repo pattern, including `sk-proj-`, `sk-or-v<N>-`, `sk-live-`, and Anthropic key shapes while preserving documentation stems such as `sk-implementation`.
- Files under `notes/rejected/` are frozen after creation: appends, overwrites, line edits, and deletion now raise `ValueError` instead of mutating a rejected note. Creating a new rejected note remains allowed.
- `AGENTS_MEMORY_REDACT_PATTERNS` accepts only a JSON array of strings (the same shape as `AGENTS_TRACE_REDACT_EXTRA`). A line list, or a string split on `;;`, is no longer applied. That value is ignored, and one stderr notice is printed. The notice does not include the pattern text.

### Changed
- Memory secret redaction now delegates built-in credential detection and bounded extra-pattern scanning to the canonical `agents_workspace.redact` engine (`agents-memory#17`). The memory adapter keeps ownership of `<memory>/redact.json` / `AGENTS_MEMORY_REDACT_PATTERNS` provenance, config caching, ordinary-prose canary rejection, pattern-safety stderr notices, fail-closed timeout behavior, redaction counts, and success-line annotations.
- The mutability contract is now explicit in the ABI and store internals: `notes/rejected/` is the sole freeze-policy signal, while `status: rejected` frontmatter is descriptive linted metadata rather than a bypassable policy side-channel. Public memory mutation paths are documented to funnel through the verified persistence choke point.
- `scripts/vector_probe.py` now measures the live `agents_memory.embeddings` provider, cache, and Lane-C RRF path against a local HTTP embedding server instead of relying on a probe-side vector reimplementation.
- Search batch file-id resolution now resolves plane and project roots once per query instead of once per markdown file.
- Dropped the deprecated `store.AGENTS_HOME` import-time alias (`ws.dir` stays reachable via `store.HOME`); tombstones resolve through `memory_store().home`.

### Changed
- `.mailmap` maps legacy `Klix`/`Felix Kempf` author names to `Klix927` (no history rewrite; display only).

### Changed
- README + abi/LAYOUT.md describe the workspace store `<ws>/memory` and `<ws>/rules`; no `~/.agents` paths outside migration notes.

### Changed
- Hard rules merged into `<ws>/rules/HARD.md` next to the always-on `*.mdc` files; `memory/` is knowledge only. Legacy `<user store>/rules/HARD.md` is still read for one release (DeprecationWarning). `<repo>/.agents` project store stays.
- Skills and host infra paths resolve via the workspace contract: `skills_dir()` returns `ws.skills` only (no host-wide skills, no `~/.agents/skills`); `mirror_skills_to_zed` copies editor skills into the workspace skills dir; `host_paths.json` lives at `<host>/host_paths.json`; canonical `AGENTS.md`/`CLAUDE.md` inject targets anchor at `<host>/` while editor targets stay in user home. Update-check cache lives at `<host>/cache/updates/`.
- Memory paths (`USER_MEMORY`, `AGENTS_HOME`, `AGENTS_RULES`, `INDEX_DIR`, `FTS_DB`, and the other store path globals) are no longer frozen at import time. `store`, `index`, `viewer`, and the ingest modules now resolve the workspace per call through `agents_workspace.Workspace.from_env()`, so two workspaces in one process write separate memory trees and separate `.index` databases. The module-level names remain as compatibility attributes (per-workspace values via module `__getattr__`); setting or patching them still overrides the dynamic value.

### Added
- `add_memory` and `write_memory_file` (Python, MCP, and CLI) return a verified write receipt after reading the persisted file back: stable id and path, SHA-256 of the raw bytes, byte count, and a UTC timestamp. The Python value is still the memory id string. MCP and CLI keep the `Saved to` / `Saved and synced` / `Wrote` line and add the receipt JSON.

### Fixed
- Tests run in a throwaway home. A local test run used to rewrite the MCP configs, rules and skills of every agent installed on the machine.
- Without agents-workspace installed, memory is read from and written to the owner's folder (`users/<uid>/`) instead of starting a second, blank profile in `<host>/memory`.
- Planeless shared-workspace turns now label, scan, and index `<ws>/memory` as workspace memory instead of relabeling it as private user memory; ambient shared turns still build no user-plane index or cache.
- Cold or stale FTS indexes no longer reduce `search_memory` to exact one-line substring matching: the ranked lane is rebuilt on demand, exact-only fallback after an index failure is reported on stderr instead of silent, and ranked rows are plane-gated before resolution.
- FTS tie ranks use stored file mtime as a recency tie-break, and computed FTS snippets are propagated instead of discarded.
- A corrupt `~/.agents/memory/active_skills.json` is no longer overwritten with an empty config. `load_active_skills_config()` leaves the file untouched, returns the in-memory default, and prints one stderr warning with the path and parse error. `skills enable` and `skills disable` refuse to update a corrupt file until it is fixed or deleted.
- A memory add, overwrite, append, line delete, or staging removal that does not leave the full text on disk raises `MemoryWriteVerificationError`. MCP and CLI report that as an error and do not print a success line.

## [1.3.0] - 2026-10-21

### Changed
- Decoupled multi-device cloud synchronization into the dedicated [`agents-sync`](https://github.com/Lolaplex/agents-sync) package. Legacy `remote` subcommands have been removed in favor of stack-wide synchronization (memory, skills, docs, rules, traces, identity). `agents-sync` is required for multi-device sync and cloud/VPS agent systems.

### Added
- Manage active always-on skills and inject hard rules from `rules/HARD.md`.

### Security
- Bearer tokens in legacy remote CLI hidden before module extraction.

## [1.2.0] - 2026-10-06

### Added
- Vault epoch (`.epoch`). `remote bump-epoch` and `remote push --replace` increment it. A push from an older epoch is HTTP 409. A 1.2 client replace-pulls and parks baseline-diverged edits in `staging/epoch-questions.md` instead of pushing them; it does not retry the push. `sync_mcp` does this on startup pull and on push.
- Minimum client version (`AGENTS_MEMORY_MIN_CLIENT_VERSION` / `remote serve --min-client-version`). Writers without `X-Agents-Memory-Version`, or below the minimum, get HTTP 426 with an update command (`AGENTS_MEMORY_UPDATE_HINT`). Reads stay open. A 1.2 client shows the sentence on MCP results and stops pushing until updated.
- `agents-memory remote pull --replace` and `remote connect --replace`: back up the local store, then make synced files match the remote snapshot exactly (no table union). Keeps machine-local files (`remote_config.json`, `.index/`, host paths).
- Deletion tombstones (`.tombstones.json`): whole-file deletes, `PROJECTS.md` slug removals, project-tree prefixes, and deleted bullets survive merge. A newer re-add wins. Tombstones expire after 90 days. A 1.1 client that pushes stale content does not resurrect them on a new server.
- Remote sync deletion propagation: deletions tracked in `.deleted.json`, sent to server in merge payload, unlinked, and recorded as server tombstones (`.tombstones.json`), preventing zombie file resurrection on subsequent pulls.
- Atomic REST endpoint `DELETE /api/v1/file?path=...` in remote server and `remote_delete_file()` in client.
- Direct file deletion via `delete_memory_file` and CLI `delete <file_id>` allowing entire memory or rule files to be cleanly removed and synced.
- Hard rules from the vault: `rules/HARD.md` plus an optional `projects/<slug>/RULES.md` overlay, rendered by one function into a `<memory_rules>` block. It feeds the MCP `instructions` (with a hint to load project memories), the first tool result of each MCP session (a project's overlay once on its first project-scoped call, deduplicated by content hash), `agents-memory context [--project X] [--format md|json]`, and the synced `AGENTS.md` / agent rule.
- Rule budget: 30 lines and 2000 characters globally, 10 lines per project (`AGENTS_MEMORY_RULES_MAX_LINES`, `AGENTS_MEMORY_RULES_MAX_CHARS`, `AGENTS_MEMORY_RULES_PROJECT_MAX_LINES`). Over-budget writes are rejected with a request to consolidate.
- MCP `propose_rule` stages rule proposals in `staging/rule-proposals.md`; `auto_distill` leaves them alone. `agents-memory rules show|add|edit|remove|set|check` is the only write path to the rule files; vault write/add/delete refuse them.
- CLI (and MCP, when present) check PyPI at most once per day for a newer release and print one stderr / tool-response line (`uv tool upgrade …`). Disabled with `AGENTS_NO_UPDATE_CHECK=1` or when `CI` is set; offline/timeout stays silent.

### Changed
- Remote merge semantics: singleton documents (`USER.md`, `CLAUDE.md`, `AGENTS.md`, and `user-rules.mdc`) use Last-Write-Wins (LWW) document overwrite instead of bullet-union merging to avoid bloated repeated headers across syncs.
- The default update hint for too-old clients installs from PyPI (`uv tool install --upgrade agents-memory`, or `pip install --upgrade agents-memory`). The memory-sync skill heading and inventory help text are in English.

### Fixed
- Stale clients after `remote push --replace` or `remote bump-epoch` no longer resurrect files the cleanup removed. HTTP 409 (and a pull that sees a newer epoch) replace-pulls, then writes each locally changed or added file into `staging/epoch-questions.md` for `get_staging_inbox`. Those bytes are not pushed. Deletions since `.sync-baseline.json` are not tombstoned on the new epoch. Re-add with add/write, which pushes on the new epoch. Same-epoch merge is unchanged. The 409 body no longer says to retry the write.
- Adopting a snapshot (`pull --replace`, or the automatic epoch replace) dropped unsent `.deleted.json` entries. The next push was turning those old deletions into tombstones and deleting files the snapshot had just restored.
- `remote connect` rewrote `remote_config.json` without the vault epoch the sync just stored, so the next push was stale again. Connect now saves that epoch, and a later save for the same URL keeps epoch, `last_sync`, and `upgrade_required`.
- Remote sync reporting in `agents-memory remote pull`, `push`, and `connect`: summary metrics now aggregate user, rules, and repository mirrors rather than querying a non-existent flat report structure.
- `Last Sync` tracking in `agents-memory remote status`: `remote_config.json`'s `last_sync` and `updated_at` timestamps now refresh on every successful snapshot pull and push merge.
- The sync bundle routed every user-store file under `rules/` (such as `rules/HARD.md`) to `~/.agents/rules`, so it never reached other devices and a replace-pull deleted it. Only `rules/*.mdc` maps to agent rules now. Rule files merge last-write-wins.

## [1.1.1] - 2026-09-26

### Added
- Stable hash-anchored memory IDs in `search_memory` and `delete_memory` (`<path>:<line>#<hash8>`, pure `<path>#<hash8>`, and uniform `memory:` prefix) with shift-tolerant resolution.
- Search evals: unqualified search stays in the user store, `project=a` never leaks project b, and secrets scrubbed on `add_memory` do not come back from search.
- Multi-device cross-platform relative path canonicalization for remote sync merge and store.

### Fixed
- Line-decay and off-by-one errors when deleting multiple items from the same file: `delete_memory` now verifies and resolves content-hash anchors across line shifts, preventing silent deletion of wrong lines.
- Flaky foreign path collision in multi-device sync test on Windows dev hosts.

### Changed
- Strict mutability contract for revise-in-place kinds: `add_memory` raises `ValueError` if attempting to append bullets to an already existing revise-in-place file (`research`, `decision`, `adr`, `implemented`), directing caller to `write_memory_file`.
- `search_memory` with no `project=` searches the user store only. Pass `project=<slug>` for that clone plus user facts, or `project=*` for every registered clone. CLI infers a clone from cwd; MCP does not.
- Hybrid search keeps at most two exact hits per file, then FTS5-fills other files, so one noisy exact match no longer hides the rest. FTS fill uses real line+hash ids (no `:0`).
- CI runs only on pull requests to `main`.

### Removed
- GitHub Release is no longer cut automatically on `v*.*.*` tags (manual `gh release create` from CHANGELOG instead).

## [1.1.0] - 2026-09-08

### Added
- Multi-device **cloud mirror sync**. `agents-memory remote serve` hosts an authenticated bundle; `connect` / `disconnect` / `sync --push` keep each workstation’s markdown as the working copy and merge across machines. Writes (ingest, distill, `add_memory`) auto-push. Chat graves, the FTS index, and `remote_config.json` stay local. See [`abi/REMOTE.md`](abi/REMOTE.md).
- Optional extra project root (`remote attach`): pull a snapshot into a registered clone’s `.agents/memory` without replacing `USER.md` or switching MCP. Speaks a DID snapshot ABI; not the personal mirror.
- Ranked **hybrid search** inside `search_memory`: exact substring first, then FTS5 fill so a weak exact hit does not hide other files. CLI `rebuild-index` rebuilds the disposable cache (MCP start already does).
- Typed **relations** (`get_related`) over frontmatter `refs` / `supersedes` / `same_as`.
- Distill loop: `get_staging_inbox` grouped by source, `distill_batch`, `auto_distill`, and tiered staging nags in always-on inject.
- Direct file tools: MCP `read_memory_file` / `write_memory_file` and CLI `read` / `add` / `search` / `projects`.
- Closed YAML frontmatter schema and `agents-memory check` (stubs, duplicates, dangling refs, index staleness, sandbox leaks).
- `AGENTS_HOME` so a sandbox vault cannot touch live `~/.agents/memory`.
- Compact always-on inject (one line per project; detail via MCP).
- Ingest extract fixtures for all six source kinds. Catalog writes titles and paths only (`chats-index.md`); bodies stay in product folders.
- vand `source.yml` so install and verify are catalogued.
- CLI `--help-json` and a Cordis-oriented `search` verb.
- GitHub Actions: CI on pull requests to `dev`/`main` (Ubuntu, Python 3.12), GitHub Releases on `v*.*.*` tags without automated PyPI, Discord webhooks for CI failure and feature/release notices.
- CLI vault CRUD mirrors MCP: `write`, `delete`, `related` (plus aliases `put` / `rm` / `rels`).
- `--help-json` ships a full `commands` catalog (every top-level verb + aliases), not only `sync`/`inventory`.

### Changed
- Conversation bodies belong to **agents-traces**. This package keeps catalog pointers. Session reads are not markdown memory.
- `sync --init` **splices** host `AGENTS.md` between HTML comment markers instead of replacing the file.
- MCP clerk is **15 tools**: the 14 after prune plus `get_related`. FTS lives inside `search_memory`, not a second search verb.
- README uses the organization 4:1 hero asset.
- Copyright and package authors are Lolaplex.
- Package / GitHub description: product one-liner (MCP + cross-agent vault), not ABI/reference-impl jargon.
- README “Where it runs”: honest support tiers (universal MCP/CLI floor, sync autowire, chat ingest) — no fake parity for Aider/Continue/Goose.
- README: MCP tools section before CLI; CLI framed as ops/install/batch, vault CRUD as MCP mirrors.
- README agent-setup tip: require clone path or GitHub URL so the agent follows `AGENTS.md` (package name `agents-memory`, not `agent-memory`).
- Root `--help` groups vault CRUD, projects/inject, staging/ingest, and ops; documents aliases and deprecations.
- `ingest-chats` is an explicit alias of `ingest catalog`.
- `connect` / `disconnect` documented as `remote` aliases (still work top-level).
- Dynamic remote configuration resolution in `agents_memory.remote.client` for strict test environment isolation.

### Deprecated
- `extract-openai` → prefer `ingest extract` (openai-export source). Wrapper still runs with a stderr notice.

### Removed
- MCP tools for ingest (`ingest_catalog`, `ingest_extract`, `ingest_status`), session reads (`session_snap`, `session_grep`, `session_tail`), and baton/chronicle (`get_baton`, `set_baton`, `append_chronicle`). Use CLI ingest, [agents-traces](https://github.com/Lolaplex/agents-traces), and on-disk ritual/chronicle files instead.
- Extra MCP verbs that duplicated the clerk: `search_hybrid` (folded into `search_memory`), `rebuild_index` (MCP start / CLI), `promote_bullet` (`distill_batch` covers one or many), `suggest_links`, `check_memory_freshness`.
- Automated PyPI publish from CI. Releases are GitHub assets plus local twine when you want PyPI.
- Personal-host pinning in the remote SSE DNS-rebinding guard.
- Root `requirements.txt` (duplicate of `pyproject.toml`; install via `pip install -e .`).
- Redundant `source.yaml` at repository root in favor of standard `source.yml`.
- Legacy hardcoded rule prefix filter in store rule purger.
- Synthetic personal name references in remote test suites.
- Root `ROADMAP.md` (stale package backlog). Non-goals stay in [`abi/WHY.md`](abi/WHY.md).
- `deploy/` Docker, compose, and systemd templates. Host the mirror with `agents-memory remote serve`.

### Fixed
- Staging and path resolution for child and moved repositories (`inventory --repair-moved`).
- Remote SSE hang, streaming auth, JSON merge, status schema, file scanner, and CLI syntax.
- CI: SSE tests no longer open infinite streams; job timeouts; Discord notify uses curl (Cloudflare blocks urllib).
- Search CLI usage message; Starlette TestClient via httpx.
- CLI `write` with empty piped stdin exits 2 and does not overwrite the target file.
- CI runs `scripts/sync_bundled.py --check` before pytest so wheel `abi/` drift fails fast.

### Security
- Secret blacklist and scrubbing on memory writes; `.env*`, SSH keys, and PEM files are ignored.
- Remote serve uses token auth (TLS when configured).
- Extra-root attach signs through `agents-keys` (secret stays in that process), not in-process crypto.
- Closed frontmatter rejects unknown keys so foreign envelopes cannot land in the vault.

## [1.0.2] - 2026-08-31

### Fixed
- Staging and file path resolution for child repositories.

## [1.0.1] - 2026-08-20

### Added
- Initial vendor integration and `source.yaml` for dependency pinning.

## [1.0.0] - 2026-08-19

### Added
- Initial release of local markdown memory and FastMCP server.

[Unreleased]: https://github.com/Lolaplex/agents-memory/compare/v1.5.0...HEAD
[1.5.0]: https://github.com/Lolaplex/agents-memory/compare/v1.3.0...v1.5.0
[1.3.0]: https://github.com/Lolaplex/agents-memory/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/Lolaplex/agents-memory/compare/v1.1.1...v1.2.0
[1.1.1]: https://github.com/Lolaplex/agents-memory/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/Lolaplex/agents-memory/compare/v1.0.2...v1.1.0
[1.0.2]: https://github.com/Lolaplex/agents-memory/compare/v1.0.1...v1.0.2
[1.0.1]: https://github.com/Lolaplex/agents-memory/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/Lolaplex/agents-memory/releases/tag/v1.0.0
