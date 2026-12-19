# MCP surface (reference contract)

The Python server in this repository (`python -m agents_memory.mcp_server`, FastMCP) is the **reference implementation** of the agents-memory MCP contract. Other stacks may implement the same tools against the same on-disk layout ([`LAYOUT.md`](LAYOUT.md)).

Version: see [`VERSION`](VERSION).

## Tools

### `search_memory(query, project="", scope="", limit=20)`

Search local markdown. **Default (`project` omitted) searches memory planes, not every registered clone**: the legacy user store on unsplit hosts, or workspace+user memory on split solo hosts. An unqualified search must not leak every registered clone.

- `project=<slug>` — that clone's `<repo>/.agents/memory/` plus the selected memory plane(s).
- `project=*` (or `all`) — every registered clone plus the selected memory plane(s).
- `scope=workspace|user|project|all` — restrict the memory plane; shared workspaces expose only an explicitly declared actor plane, and ambient shared turns expose none.
- `limit` — maximum hits, default 20.

Exact substring first (at most two hits per file) with stable hash-anchored IDs (`<rel_path>:<line>#<hash8>`, e.g. `user/notes/programming/chat-stores.md:3#a1b2c3d4`), then ranked FTS5/TF-IDF fill from other files so one noisy exact file does not hide another. The FTS index builds on demand when missing or stale; when `AGENTS_MEMORY_EMBED_PROVIDER` enables dense embeddings, vectors form a third plane-local lane and are fused by canonical file-level reciprocal rank fusion. Ranked hits carry snippet/rank/mtime metadata in Python; MCP renders the snippet when present. Automatic workspace trace/docs adapters and configured stores are fused across sources by a second RRF level under strict plane visibility; every hit carries `source`, `store`, `plane`, `project`, and `provenance` metadata. Repo architecture: `get_project_memories(slug)` or pass `project=`. Does **not** search product chat/jsonl graves directly — trace adapters expose the bounded observability plane, while `chats-index.md` remains the pointer catalog.
Appends staging overflow notice if staging depth >= threshold.

### Optional dense retrieval lane

Dense embeddings are optional derived retrieval state, never source of truth. `AGENTS_MEMORY_EMBED_PROVIDER=off|local-http|fastembed` defaults to `off`; `local-http` uses the OpenAI-compatible `AGENTS_MEMORY_EMBED_URL` (default `http://127.0.0.1:11434/v1/embeddings`) and `AGENTS_MEMORY_EMBED_MODEL`. Non-loopback endpoints are refused unless `AGENTS_MEMORY_EMBED_ALLOW_REMOTE=1` explicitly acknowledges remote text export. Vectors live in the owning plane's disposable `.index/embeddings.sqlite`, keyed by document id with mtime/size/content SHA/model validation, and fuse as Lane C with FTS5 + TF-IDF by canonical file-level RRF. `semantic=True` without a configured provider is a loud error.

### `add_memory(fact_or_message, kind="", name="", project="", collection="", force=false)`

File a durable fact. See [`KINDS.md`](KINDS.md). Auto-syncs across all IDEs/CLIs. If the normalized fact is already present under the target plane's `notes/rejected/`, the write is refused with the rejecting file and line; `force=true` is the explicit reconsideration override and defaults to false. For revise-in-place kinds (`research`, `decision`, `adr`, `implemented`), `add_memory` initializes a new file, but rejects appending to an already existing file (`write_memory_file` must be used).

Success is a verified write receipt ([below](#write-receipts)). The first line stays `Saved to <id>`. The Python return value is still that stable id.

### `read_memory_file(file_id)`

Read the raw text of any memory or rule file by id (e.g. `user/USER.md`, `rules/user-rules.mdc`, `user/notes/...`, `project/<slug>/...`).

### `write_memory_file(file_id, content)`

Write or overwrite any memory or rule file and automatically trigger sync to all IDEs/CLIs.

Success is a verified write receipt ([below](#write-receipts)). The first line stays `Saved and synced <id>`. The Python return value is still that stable id.

`add_memory`, `write_memory_file`, and `propose_rule` replace tokens, authorization credentials, `key=value` secrets, and PEM blocks with `[redacted]` before anything is stored. The rest of the text stays. Extra patterns: `<memory>/redact.json` key `extra_patterns`, or `AGENTS_MEMORY_REDACT_PATTERNS`. See [`HYGIENE.md`](HYGIENE.md). The success line gains `(N secrets replaced with [redacted])` only when a replacement happened. The receipt JSON schema does not change.

### Write receipts

`add_memory` and `write_memory_file` (and the CLI `add` / `write` mirrors) read the file back after the write. They return a receipt only when those bytes match the text that was written. A missing file, a partial write, or a read-back mismatch is an error. The tool result then starts with `Error saving memory:` or `Error writing memory file` and does not include a success line.

The Python object is a `str` of the stable memory id, so existing comparisons and `Saved to {loc}` formatting keep working. Structured fields are attributes and `as_dict()`:

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | string | `agents_memory.write_receipt.v1` |
| `id` | string | Stable memory id (`user/...`, `project/<slug>/...`, `rules/...`) |
| `path` | string | Same stable id, not a host filesystem path |
| `sha256` | string | Lowercase hex SHA-256 of the raw persisted bytes |
| `bytes` | int | Length of those raw bytes |
| `written_at` | string | UTC time the read-back succeeded, `YYYY-MM-DDTHH:MM:SSZ` |
| `verified` | bool | Always `true` on a returned receipt |

MCP and CLI print the legacy line, then one JSON object with those fields plus `message` (the same legacy line). Content is compared exactly, or after normalizing `CR`/`CRLF` to `LF` when that is the only difference. `sha256` and `bytes` always describe the raw file. A line delete and a staging-bullet removal use the same read-back check and raise on mismatch; their existing return text is unchanged.

### `propose_rule(rule, project="")`

Append one hard-rule proposal (one imperative line) to `staging/rule-proposals.md` as `[rule @ global]` or `[rule @ project:<slug>]`. It shows up in `get_staging_inbox`; `auto_distill` leaves it alone. The rule files are never written by this tool. The user applies a proposal with `agents-memory rules add` (which also removes the staged bullet).

### `get_staging_inbox(project="", limit=20)`

Return un-distilled staging bullets **grouped by source file** (ingest id, project staging, or user inbox).
JSON shape: `{ "total", "shown", "groups": [{ "source", "file", "ingest_id", "project", "bullets": [...] }] }`.
Each bullet includes `source_path` for `distill_batch`.

### `distill_batch(items_json)`

Batch promote or discard staging bullets. JSON array of objects:

- Promote: `{ "bullet", "kind", "name", "project?", "collection?", "source_path?" }`
- Discard: `{ "bullet", "discard": true, "source_path?" }`

Returns `{ promoted, discarded, remaining_staging_count, errors }`. Auto-syncs after batch.

### `auto_distill(limit=50, discard_noise=true)`

Automatically triage staging inbox: discards obvious chat chatter/questions/noise and categorizes standard preferences/facts. Auto-syncs.

### `get_project_memories(project, max_tokens=6000)`

Return the project link README plus in-tree `.agents/memory` markdown for one slug, bounded by a dependency-free approximate token budget. Whole file sections that would cross the budget are omitted and named in an elision report; sections are never cut in half.

### `delete_memory(memory_id)`

Delete one bullet line by id from a prior `search_memory` result.
Supports stable hash-anchored IDs (`user/notes/foo.md:3#a1b2c3d4`), pure hash IDs (`user/notes/foo.md#a1b2c3d4`), uniform prefix (`memory:...`), and legacy line IDs (`...:3`).
Uses shift-tolerant content-hash matching if prior deletions moved line positions, and raises clean errors without silent line corruption. Auto-syncs.

### `list_projects()`

List rows from `PROJECTS.md` (slug, path, role, stack, status).

### `inventory_projects()`

Compare `scan.json` roots to `PROJECTS.md`. JSON: unknown folders, missing paths, etc.

### `register_project(slug, path, role="", stack="", status="")`

Add or update `PROJECTS.md`, create `<repo>/.agents/memory/` tree, write project link, inject AGENTS/CLAUDE, sync.

### `ignore_project(slug)`

Add slug to `scan.json` `ignore_slugs` so inventory skips it.

### `sync_local_agents_md(project_folder_path="", project_slug="")`

Rewrite always-on injection (your Agent hosts, `~/.agents/`, registered repo `.agents/`). Optional single-repo inject by path or slug.

### `get_related(memory_id, limit=5)`

Follow explicit frontmatter relations (`refs`, `supersedes`, `same_as`, `at_project`) from a `search_memory` hit id.

### `detect_import_sources(home_dir="", extra_roots=[])`

Read-only discovery of local AI memory and chat-history import sources. Probes standard Cursor, Claude Code, Antigravity, VS Code/Copilot, Codex, and ChatGPT-export locations across Windows, macOS, and Linux home/application-data layouts. Detection uses directory iteration plus `stat` metadata only: import files are never opened or parsed, content and secrets are never exposed, and no files or caches are written.

Returns a JSON list in fixed source order. Each row has `source`, `label`, `available`, `path`, `item_count`, `total_bytes`, `estimated_chats`, and `sample_files` (at most five artifact paths). `path` is the first probe root containing artifacts, or the first candidate root when unavailable. `item_count` counts importable artifact files; `estimated_chats` is a conservative metadata-only estimate. `home_dir` isolates probing to one user tree; `extra_roots` adds folders scanned recursively for ChatGPT `conversations*.json` exports.

### `memory_zoom(node_id="root", depth=1, query="", output_format="json")`

Read-only hierarchical zoom over the active memory root: root summary → domain/category → file/topic → section/bullet. Node ids are `root`, `domain:<name>`, `file:<relative-path>`, `section:<relative-path>#<heading>`, and `bullet:<relative-path>:<line>`. File nodes carry title, one-line summary, and line count; section/bullet nodes carry exact `<file_id>:<line>` refs. `depth` controls descendant expansion, `query` filters descendants case-insensitively, and `output_format` is `json` or `markdown`. Unknown node ids and path traversal fail loudly.

### `omnisearch(query, planes=None, limit=20, project="")`

Read-only unified cross-plane search. Available planes are `memory` (the existing exact + FTS/hybrid memory retrieval), `tree` (matching domain/file/section nodes from the hierarchical memory tree), `traces` (fast substring/token matching over local `<ws>/traces/*.jsonl`), and `docs` (fast markdown-section matching over `<ws>/docs/**/*.md`, using `agents_docs` when installed). Omitting `planes` searches all available planes; missing trace/docs directories are skipped cleanly. `project` scopes the memory plane like `search_memory`.

Each plane contributes a ranked lane. Lanes fuse with reciprocal rank fusion (`k=60`) into one JSON result:

```json
{
  "ok": true,
  "query": "needle",
  "planes_searched": ["memory", "tree", "traces", "docs"],
  "total": 4,
  "hits": [
    {"plane": "memory", "id": "user/notes/x.md:3#abcdef12", "title": "x", "snippet": "needle", "score": 0.01639344, "ref": "user/notes/x.md:3"}
  ]
}
```

Every hit has the uniform shape `plane`, `id`, `title`, `snippet`, `score`, `ref`. Empty or whitespace-only queries return `ok: true`, an empty `planes_searched` list, `total: 0`, and no hits.

## Hard rules

Source: `rules/HARD.md` in the user store (global) and `projects/<slug>/RULES.md` (overlay). One rule per non-empty line; headings and HTML comments are ignored. Missing files mean no rules.

- **Render**: one function produces `<memory_rules>…</memory_rules>` (global, optional `<project name="slug">` overlay). The same output feeds every surface below, `agents-memory context [--project X] [--format md|json]`, and the synced always-on files (`~/.agents/AGENTS.md`, agent rule; repo `.agents/AGENTS.md` gets the project overlay).
- **`instructions`**: the server's MCP `initialize` instructions are the global block plus one hint to call `get_project_memories` at session start. Without rules, only the hint.
- **Piggyback**: the first string result in an MCP session is prefixed with the global block and a blank line. A call with `project=` / `project_slug=` adds that project's overlay once. Blocks are deduplicated per session by content hash, so an edited rule file is delivered again. The rest of the result is unchanged.
- **Budget**: global 30 rule lines and 2000 characters, project 10 lines (`AGENTS_MEMORY_RULES_MAX_LINES`, `AGENTS_MEMORY_RULES_MAX_CHARS`, `AGENTS_MEMORY_RULES_PROJECT_MAX_LINES`). A write over budget is rejected with a request to consolidate; a file that is already over budget may only shrink.
- **Writes**: `write_memory_file`, `add_memory`, and `delete_memory` refuse the rule files. Agents use `propose_rule`; the user edits with `agents-memory rules show|add|edit|remove|set|check`.
- **Sync**: `rules/HARD.md` syncs as user-store content (only `rules/*.mdc` maps to `<ws>/rules`). Rule files merge last-write-wins, not as a bullet union.

## Related surfaces (not this MCP)

- **CLI vault CRUD**: `search` / `add` / `read` / `write` / `delete` / `related` mirror these tools for humans and scripts.
- **Ingest** (`detect` / `catalog` / `extract` / `status`): CLI `python -m agents_memory ingest`. Chat graves stay on the workstation.
- **Index rebuild**: CLI `python -m agents_memory rebuild-index` (MCP start already rebuilds).
- **Session reads** (`session_snap` / `session_grep` / `session_tail`): [agents-traces](https://github.com/Lolaplex/agents-traces).
- **Cloud mirror**: moved to the `agents-sync` package (`connect` / `status` / `sync` / `push` / `pull` / `serve`). MCP tools still read and write **local** markdown; the bundle is push/pull only.

## Non-goals

- No embedding database as source of truth, no LLM on write (no auto-promote without `kind` + `name`).
- Optional search indexes must be rebuildable from markdown; markdown wins.
- This MCP does not scrape product jsonl and does not own conversation bodies.
- `distill_batch` stays MCP/skill-shaped (JSON batch); CLI only peeks (`distill`) or runs `distill --auto`.
