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
from .store import delete_memory as store_delete
from .store import (
    ensure_memory_layout,
    inject_into_repo,
    maybe_run_startup_noise_pass,
    parse_projects,
    projects_for_agent,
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
    have said before. In the main chat, ids starting with ws: come from other workspaces.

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
    rules_mod.refresh_instructions(mcp)
    mcp.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
