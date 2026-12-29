"""Local markdown memory MCP — reference implementation of abi/MCP.md."""
from __future__ import annotations

import functools
import json
import re
import sys

try:
    # Zero-dep stdlib shim (wave-24): preferred when agents-workspace>=0.3 is present.
    from agents_workspace.mcpserve import MCPServer as FastMCP
except ImportError:  # pragma: no cover - legacy fallback
    from mcp.server.fastmcp import FastMCP

from . import rules as rules_mod
from .receipt import MemoryReceipt, render_mcp_receipt
from .redact import annotate_success, redaction_notice
from .store import add_memory as store_add
from .store import auto_distill as store_auto_distill
from .store import delete_memory as store_delete
from .store import (
    ensure_memory_layout,
    ignore_slug,
    inject_into_repo,
    inventory_report,
    maybe_run_startup_noise_pass,
    parse_projects,
    projects_for_agent,
    staging_status_summary,
    sync_injection,
)
from .store import get_project_memories as store_get_project
from .store import read_memory_file as store_read_file
from .store import register_project as store_register
from .store import search_memory as store_search
from .store import write_memory_file as store_write_file

# No ensure_memory_layout() at import: the server must not create or rewrite
# host files before main() knows it is actually serving. Layout is ensured
# lazily by the write paths and once in main().

try:
    _IMPORT_INSTRUCTIONS = rules_mod.render_instructions()
except Exception:
    # An unreadable workspace must never crash module import; main()
    # re-renders via rules_mod.refresh_instructions(mcp) once serving.
    _IMPORT_INSTRUCTIONS = ""

mcp = FastMCP("agents-memory", instructions=_IMPORT_INSTRUCTIONS)


def _with_upgrade_notice(text: str) -> str:
    """Prepend PyPI update notices for the calling agent."""
    notices: list[str] = []
    try:
        from . import __version__
        from .updates import mcp_update_notice

        pypi = mcp_update_notice("agents-memory", __version__)
        if pypi:
            notices.append(pypi)
    except Exception:
        pass
    if not notices:
        return text
    prefix = "\n\n".join(notices)
    if any(text.startswith(n) for n in notices):
        return text
    return f"{prefix}\n\n{text}"


_original_add_tool = mcp.add_tool


def _add_tool(fn, *args, **kwargs):
    @functools.wraps(fn)
    def wrapped(*a, **kw):
        result = fn(*a, **kw)
        if isinstance(result, str):
            delivered = rules_mod.deliver_for_call(mcp, fn, a, kw, result)
            if fn.__name__ == "detect_import_sources":
                return delivered
            return _with_upgrade_notice(delivered)
        return result

    return _original_add_tool(wrapped, *args, **kwargs)


mcp.add_tool = _add_tool  # type: ignore[method-assign]


@mcp.tool()
def search_memory(
    query: str, terms: list[str] | None = None, project: str = "", scope: str = "", limit: int = 10
) -> str:
    """Find what is known: memory files, decisions of all projects, past chats and
    documents of this workspace. Use it before asking the user something they may
    have said before.

    query: the question or the name you look for.
    terms: ALWAYS pass 3 to 5 other wordings the file may use: synonyms, the
    English and the German word, likely file names. The search knows only words,
    you know what they mean. Example: query "wer darf deployen", terms
    ["deploy permission", "release workflow", "deployment rechte", "approve merge"].

    project: <slug> leaves out all other projects.
    scope: "workspace" is project/room memory with chats and documents; "user" is personal durable
    knowledge about the human; "project" only projects. A shared workspace never
    shows personal memory.
    """
    try:
        hits = store_search(query, project=projects_for_agent(project), scope=scope, limit=limit, terms=terms or [])
        if not hits:
            return f"No local memories for '{query}'" + (f" in {project}" if project else "") + ". Try other terms."
        lines = [f"Found {len(hits)} hits:"]
        for h in hits:
            what = " ".join(str(h.get("snippet") or h["text"]).split())
            when = f" ({h['ts'][:10]}, {h.get('role') or 'chat'})" if h.get("ts") else ""
            lines.append(f"- [{h['id']}]{when} {what}")
        return "\n".join(lines)
    except Exception as e:
        return f"Error searching local memory: {e}"


@mcp.tool()
def add_memory(
    fact_or_message: str,
    kind: str = "",
    name: str = "",
    project: str = "",
    collection: str = "",
    scope: str = "",
    force: bool = False,
) -> str:
    """File a durable fact in the right folder. Auto-syncs to all IDEs/CLIs.

    ``force=true`` is the explicit override for the rejected-value gate.

    PROACTIVE USAGE: ALWAYS call this tool immediately when the user establishes durable preferences,
    architecture decisions (ADRs), tool/package choices, styling conventions, or corrections.
    Do NOT wait for explicit user commands like 'save this'.

    kind=fact|concept|entity|workflow|project|note|scratch|research|plans|tasks|roadmap|waves|decision|proposed|implemented|rejected|staging
    plus name= (file stem). collection= for notes/ or a note class
    (feature, bug-fix, simplification, architecture, process, testing).
    scope: "workspace" is project/room memory (the default inside agent turns);
    "user" is personal durable preferences/facts about the human across workspaces.
    In user-less/shared turns there is no accessible user plane; do not write personal memory there.
    Sequential 001-topic.md: plans, tasks, waves, roadmap, decisions, lifecycle notes.
    kind=research is topical (input). project= alone writes <repo>/.agents/memory/facts.md (direct fact).
    Do not dump transcripts, emails, phones, tokens, or one-shot how-tos.
    Tokens, authorization credentials, key=value secrets, and PEM blocks are
    replaced with [redacted] before the write.
    Revise-in-place kinds (research, decision, adr, implemented) can be initialized with add_memory,
    but subsequent edits to an existing file MUST use write_memory_file.

    Success is the line `Saved to <id>` plus a JSON write receipt (id, path, sha256,
    bytes, written_at, verified, message) of the bytes read back from disk.
    A missing file, partial write, or readback mismatch is `Error saving memory: ...`
    and is not a save.
    """
    try:
        loc = store_add(
            fact_or_message,
            kind=kind,
            name=name,
            project=project,
            collection=collection,
            scope=scope,
            force=force,
        )
        if not isinstance(loc, MemoryReceipt):
            raise RuntimeError("add_memory returned no verified receipt")
        return render_mcp_receipt(
            loc, annotate_success(f"Saved to {loc}", loc.secrets_redacted)
        )
    except Exception as e:
        return f"Error saving memory: {e}"


@mcp.tool()
def read_memory_file(file_id: str) -> str:
    """Read the raw markdown or json content of any memory file or rule by file_id (e.g. 'user/USER.md', 'rules/user-rules.mdc', 'user/notes/preferences/memory-meta.md', 'project/customs/README.md')."""
    try:
        return store_read_file(file_id)
    except Exception as e:
        return f"Error reading memory file '{file_id}': {e}"


@mcp.tool()
def write_memory_file(file_id: str, content: str) -> str:
    """Write/overwrite any memory file or rule (e.g. 'user/USER.md', 'rules/user-rules.mdc', 'user/notes/preferences/note.md') and auto-sync immediately across all IDEs and CLIs.

    Success is the line `Saved and synced <id>` plus a JSON write receipt of the
    bytes read back from disk. A missing file, partial write, or readback
    mismatch is an error, not a save. Tokens, authorization credentials,
    key=value secrets, and PEM blocks are replaced with [redacted] before the write.
    """
    try:
        loc = store_write_file(file_id, content, auto_sync=None)
        if not isinstance(loc, MemoryReceipt):
            raise RuntimeError("write_memory_file returned no verified receipt")
        return render_mcp_receipt(
            loc, annotate_success(f"Saved and synced {loc}", loc.secrets_redacted)
        )
    except Exception as e:
        return f"Error writing memory file '{file_id}': {e}"


@mcp.tool()
def propose_rule(rule: str, project: str = "") -> str:
    """Propose one hard rule (one imperative line) for the user to approve.

    Lands in the user staging inbox (staging/rule-proposals.md). Never edits the
    rule files; the user applies it with `agents-memory rules add`. Use only when the
    user states a durable, always-on rule. Ordinary facts go to add_memory.
    Secret material in the rule is replaced with [redacted] before it is staged.
    """
    try:
        res = rules_mod.propose_rule(rule, project=project or None)
        usage = res["usage"]
        scope = f"project '{res['project']}'" if res["project"] else "global"
        message = (
            f"Proposed {scope} rule in {res['staged']} for user review "
            f"(current rules: {usage['lines']}/{usage['max_lines']} lines). "
            "The user applies it with `agents-memory rules add`."
        )
        n = int(res.get("secrets_redacted") or 0)
        if n:
            message += f" {redaction_notice(n)}."
        return message
    except Exception as e:
        return f"Error proposing rule: {e}"


@mcp.tool()
def auto_distill(limit: int = 50, discard_noise: bool = True) -> str:
    """Automatically classify and distill staging bullets (discard obvious noise/chatter, promote standard facts/preferences) and auto-sync immediately."""
    try:
        res = store_auto_distill(limit=limit, discard_noise=discard_noise, auto_sync=None)
        return json.dumps(res, indent=2, ensure_ascii=False)
    except Exception as e:
        return f"Error in auto_distill: {e}"


@mcp.tool()
def get_staging_inbox(project: str = "", limit: int = 20) -> str:
    """Fetch un-distilled bullets from staging, grouped by source file.

    Each bullet includes file and source_path for distill_batch.
    """
    try:
        from .store import get_staging_inbox as store_get_inbox

        payload = store_get_inbox(project=project, limit=limit)
        if payload["total"] == 0:
            return "Staging inbox is empty (all caught up)."
        summary = staging_status_summary()
        if summary.get("nag"):
            payload["notice"] = summary["nag"]
        return json.dumps(payload, indent=2, ensure_ascii=False)
    except Exception as e:
        return f"Error reading staging inbox: {e}"


@mcp.tool()
def distill_batch(items_json: str) -> str:
    """Batch-process staging bullets into memory or discard them. Auto-syncs to all IDEs/CLIs.

    Pass a JSON array of objects:
    [{"bullet": "fact text", "kind": "note", "name": "stem", "project": "slug"},
     {"bullet": "throwaway chatter", "discard": true}]
    """
    try:
        from .store import distill_batch as store_distill_batch

        parsed = json.loads(items_json) if isinstance(items_json, str) else items_json
        if not isinstance(parsed, list):
            return "Error: expected a JSON list of items"
        result = store_distill_batch(parsed)
        return json.dumps(result, indent=2, ensure_ascii=False)
    except Exception as e:
        return f"Error in distill_batch: {e}"


@mcp.tool()
def get_project_memories(project: str, max_tokens: int = 6000) -> str:
    """Return the project link plus in-tree `.agents/memory` markdown, bounded by an approximate token budget.

    Whole file sections that do not fit are omitted and reported, never cut in half.
    CALL PROACTIVELY when starting work in a repository to load its architecture, facts, ADRs, and tasks.
    """
    try:
        return store_get_project(project, max_tokens=max_tokens)
    except Exception as e:
        return f"Error fetching project memories: {e}"


@mcp.tool()
def delete_memory(memory_id: str) -> str:
    """Delete a memory line by id from search_memory, e.g. user/notes/programming/chat-stores.md:3 or project/git-updater/staging/captured.md:12."""
    try:
        removed = store_delete(memory_id)
        return f"Deleted {memory_id}: {removed}"
    except Exception as e:
        return f"Error deleting memory: {e}"


@mcp.tool()
def list_projects() -> str:
    """List all tracked projects (slug, path, role, stack, status)."""
    rows = parse_projects()
    if not rows:
        return "No projects in PROJECTS.md"
    lines = [f"{len(rows)} projects:"]
    for p in rows:
        lines.append(f"- {p.slug} | {p.path} | {p.role} | {p.stack} | {p.status}")
    return "\n".join(lines)


@mcp.tool()
def inventory_projects() -> str:
    """Inventory: compare scan.json roots to PROJECTS.md. Returns unknown and missing folders."""
    try:
        return json.dumps(inventory_report(), indent=2, ensure_ascii=False)
    except Exception as e:
        return f"Error running inventory: {e}"


@mcp.tool()
def register_project(
    slug: str,
    path: str,
    role: str = "unclassified",
    stack: str = "—",
    status: str = "active",
) -> str:
    """Add or update a project in PROJECTS.md, write `<repo>/.agents/memory/` (link + folders), inject AGENTS.md+CLAUDE.md, sync."""
    from .store import host_sync_allowed, host_sync_refusal

    if not host_sync_allowed():
        return host_sync_refusal()
    try:
        p = store_register(slug, path, role=role, stack=stack, status=status)
        written, warnings = sync_injection(include_repos=True)
        extra = inject_into_repo(p)
        warn_txt = f" Warnings: {'; '.join(warnings)}" if warnings else ""
        return (
            f"Registered {p.slug} at {p.path}. "
            f"Synced {len(written)} files. Repo inject: {len(extra)} files.{warn_txt}"
        )
    except Exception as e:
        return f"Error registering project: {e}"


@mcp.tool()
def ignore_project(slug: str) -> str:
    """Stop listing this folder as unknown in inventory (scan.json ignore_slugs)."""
    from .store import host_sync_allowed, host_sync_refusal

    if not host_sync_allowed():
        return host_sync_refusal()
    try:
        ignore_slug(slug)
        return f"Ignored slug '{slug}'"
    except Exception as e:
        return f"Error ignoring project: {e}"


@mcp.tool()
def sync_local_agents_md(project_folder_path: str = "", project_slug: str = "") -> str:
    """Sync always-on memory into your Agent hosts. Optional: also inject one repo by path or slug."""
    from .store import host_sync_allowed, host_sync_refusal

    if not host_sync_allowed():
        return host_sync_refusal()
    try:
        written, warnings = sync_injection(include_repos=True)
        extra = []
        if project_slug:
            from .store import projects_by_slug

            p = projects_by_slug().get(project_slug)
            if p:
                extra = inject_into_repo(p)
        elif project_folder_path:
            from pathlib import Path as P

            from .store import Project
            from .store import inject_into_repo as inj

            slug = project_slug or P(project_folder_path).name
            extra = inj(
                Project(
                    slug=slug,
                    path=project_folder_path,
                    role="see PROJECTS.md",
                    stack="—",
                )
            )
        out = "Synced:\n" + "\n".join(written + extra)
        if warnings:
            out += "\nWarnings:\n" + "\n".join(f"- {w}" for w in warnings)
        return out
    except Exception as e:
        return f"Error syncing: {e}"


@mcp.tool()
def get_related(memory_id: str, limit: int = 5) -> str:
    """Follow explicit frontmatter relations (refs/supersedes/same_as) from a search hit id."""
    try:
        from .index import get_related as run_related
        res = run_related(memory_id, limit=limit)
        return json.dumps(res, indent=2)
    except Exception as e:
        return f"Error fetching related memories: {e}"


@mcp.tool()
def detect_import_sources(home_dir: str = "", extra_roots: list[str] | None = None) -> str:
    """Read-only discovery of local AI memory/chat import sources.

    Probes standard Cursor, Claude Code, Antigravity, VS Code/Copilot, Codex,
    and ChatGPT-export locations using directory metadata only. Import files are
    never opened or parsed and detection performs no writes. Returns a JSON list
    with source, label, available, path, item_count, total_bytes,
    estimated_chats, and sample_files. ``home_dir`` isolates probing to one
    user tree; ``extra_roots`` adds ChatGPT export scan folders.
    """
    try:
        from pathlib import Path

        from .import_detect import detect_import_sources as run_detect

        rows = run_detect(
            home_dir=Path(home_dir).expanduser() if home_dir else None,
            extra_roots=[Path(raw).expanduser() for raw in extra_roots or []],
        )
        return json.dumps(rows, indent=2, ensure_ascii=False)
    except Exception as e:
        return f"Error detecting import sources: {e}"


@mcp.tool()
def memory_zoom(
    node_id: str = "root",
    depth: int = 1,
    query: str = "",
    output_format: str = "json",
) -> str:
    """Read-only hierarchical zoom over local memory (root → domain → file → section/bullet).

    Node ids: ``root``, ``domain:projects``, ``file:projects/x/facts.md``,
    ``section:projects/x/facts.md#Heading``. ``query`` is a case-insensitive
    substring/token filter. Returns structured JSON by default; pass
    ``output_format='markdown'`` for a compact human-readable tree.
    """
    try:
        from .tree import default_memory_root, render_markdown
        from .tree import zoom as tree_zoom

        result = tree_zoom(
            default_memory_root(),
            node_id,
            depth=depth,
            query=query,
        )
        if output_format == "json":
            return json.dumps(result, indent=2, ensure_ascii=False)
        if output_format == "markdown":
            return render_markdown(result)
        raise ValueError("output_format must be 'json' or 'markdown'")
    except Exception as e:
        return f"Error zooming memory tree: {e}"


@mcp.tool()
def omnisearch(
    query: str,
    planes: list[str] | None = None,
    limit: int = 20,
    project: str = "",
    terms: list[str] | None = None,
) -> str:
    """``search_memory`` as JSON, for programs, with the outline of the memory.

    ``planes``: any of "memory", "tree", "traces" (chats), "docs". ``terms`` as in
    search_memory. Each hit has plane, id, title, snippet, score and ref.
    """
    try:
        from .omnisearch import omnisearch as run_omnisearch

        result = run_omnisearch(query, planes=planes or None, limit=limit, project=projects_for_agent(project), terms=terms or [])
        return json.dumps(result, indent=2, ensure_ascii=False)
    except Exception as e:
        return f"Error running omnisearch: {e}"


# Auto-trace all tool calls to ~/.agents/traces/ if agents-traces is installed
try:
    from agents_traces import auto_trace_mcp
    auto_trace_mcp(mcp)
except Exception:
    pass


def main() -> int:
    print("Starting local agents-memory MCP on stdio...", file=sys.stderr)
    try:
        ensure_memory_layout()
    except Exception:
        pass
    try:
        maybe_run_startup_noise_pass()
    except Exception:
        pass
    try:
        # Boot only verifies freshness: an unconditional rebuild_index()
        # re-reads the whole corpus before mcp.run() can answer
        # "initialize" — on large stores that outlives client handshake
        # timeouts. get_related already calls ensure_fresh_index()
        # per query, so a stale index still self-heals on first use.
        from .index import ensure_fresh_index
        ensure_fresh_index()
    except Exception:
        pass
    rules_mod.refresh_instructions(mcp)
    mcp.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
