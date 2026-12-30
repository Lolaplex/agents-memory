# Cross-platform notes

Read this before installing on a new OS or sharing a conforming implementation.

## Instruction files (`AGENTS.md` / `CLAUDE.md`)

| Platform | Git clone of a conforming repo | Installed homes after sync |
|----------|--------------------------------|----------------------------|
| **macOS / Linux** | `CLAUDE.md` git-symlink works | symlink → hardlink → copy |
| **Windows + Developer Mode** | symlink works after clone | same |
| **Windows without symlink privilege** | `CLAUDE.md` may be a **9-byte stub** (`AGENTS.md`) — run sync | hardlink to `~/.agents/AGENTS.md` (no drift) |
| **exFAT / network drives** | stub risk as above | may fall back to **copy** — sync prints `WARN`; edits to AGENTS.md alone |

Binding order: **symlink → hardlink → copy**. Copy is last resort and can drift if you edit only one file.

`~/.claude/AGENTS.md` gets the memory block spliced on sync. A foreign `~/.claude/CLAUDE.md` (another tool) **keeps its body**; the same block is appended. Host `AGENTS.md` files are real files, not binds to `~/.agents/AGENTS.md`.

## Paths (not Windows-only)

- Live store: `<ws>/memory` via `Path.home()` — works everywhere.
- Zed config: `%APPDATA%/Zed` on Windows, `$XDG_CONFIG_HOME/zed` or `~/.config/zed` elsewhere.
- VS Code Copilot chats: `%APPDATA%/Code/...` on Windows, `~/.config/Code/...` on Linux.
- Antigravity brains (under `~/.gemini/`, not `%APPDATA%/Antigravity`): `antigravity/brain/`, `antigravity-ide/brain/`, and/or `antigravity-cli/brain/` — list every root that exists on that machine.
- Open AI: GDPR export via `openai-export` in `ingest.json`; live Codex rollouts `~/.codex/sessions/`; ChatGPT desktop LevelDB under `%LOCALAPPDATA%/Packages/OpenAI.ChatGPT-Desktop_*/`; product memory at `~/.codex/memories/` and ChatGPT `/memories` — see [`INGEST.md`](INGEST.md).
- `scan.json` roots: use paths that exist on **that** machine (absolute or `~/...`).

## Chat ingest (reference implementation)

The Python reference ships `python -m agents_memory ingest` with machine-specific paths (your Agent transcript folders, VS Code, OpenAI export zip). On another machine, edit those paths or rely on MCP `add_memory` after manual distill. Ingest is **not** part of the core ABI — only the resulting `chats-index.md` shape is.

## Memory mutability (all platforms)

| Kind | How it changes |
|------|----------------|
| `staging/`, `scratch/` | Append inbox bullets → distill → delete |
| `plans/` `tasks/` `waves/` `roadmap/` | New `001-` file per tranche; edit current plan/tasks in place; archive old plan |
| `research/` | Revise topical file when input changes |
| `notes/implemented/` | **Revise in place** when shipped code changes |
| `notes/rejected/` | Frozen |
| `decisions/` | Revise contract in place; new number when superseding |
| `concepts/` `entities/` `workflows/` | One home per idea; edit or append deliberately |

`add_memory` appends. For revise-in-place kinds, edit the markdown file when updating facts — do not only stack bullets.

The freeze policy signal is the **path**, not frontmatter: files under `notes/rejected/` are immutable after creation. `status: rejected` is descriptive schema-valid metadata only; it does not freeze files outside `notes/rejected/` and cannot be removed or ignored to unfreeze a file inside it. Public mutation APIs must pass through the verified persistence choke point rather than writing memory markdown directly.
