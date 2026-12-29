import sys
from pathlib import Path

# Bootstrap src/ on sys.path if invoked without editable install
_SRC_DIR = str(Path(__file__).resolve().parent.parent)
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

USAGE = """Usage: python -m agents_memory COMMAND [args]

Vault CRUD (MCP mirror):
  search QUERY [--project SLUG|--all]  User-store search; pass --project for a clone
  add TEXT [--kind ...]     File a durable fact/note
  read FILE_ID              Raw markdown / rule file
  write FILE_ID [--file P]  Overwrite file (TEXT args, --file, or stdin)
  delete MEMORY_ID          Drop one search hit line (file.md:N)
  related MEMORY_ID         Follow frontmatter refs/supersedes/same_as
  zoom [NODE_ID]            Hierarchical memory tree (--depth N --query Q --json)
  omnisearch QUERY          Cross-plane memory/tree/traces/docs search (--json)

Hard rules (rules/HARD.md, projects/<slug>/RULES.md):
  context [--project SLUG] [--format md|json]  Rendered <memory_rules> block
  rules show|add|edit|remove|set|check [--project SLUG]  User edits (agents propose via MCP)

Always-on skills (~/.agents/skills/, active_skills.json):
  skills list|enable|disable   Manage always-on skills

Projects / inject:
  sync [--init]             Rewrite always-on injection
  inventory [...]           Disk vs PROJECTS.md (--register / --ignore / --repair-moved)
  projects [SLUG]           List projects, or dump one project's memory

Staging / ingest (CLI-owned):
  distill [--auto]          Staging inbox peek, or auto_distill
  ingest catalog|detect|extract|run|status
  consolidate               Move clone leaks into ~/.agents/memory

Ops:
  check                     Mechanical store health (read-only, no LLM)
  abi-check [DIR]           Run versioned ABI conformance fixtures
  rebuild-index             Rebuild disposable FTS5 cache
  serve [PORT]              Local memory browser (default 8765)
  web [DIR]                 Static HTML export
  reset --yes               Clear local memory caches / temp state
  mcp                       stdio MCP clerk (always local markdown)
  help-json                 Machine-readable CLI + injection spec

Aliases: init→sync --init | cat|get→read | save→add | put→write |
  list-projects→projects | ingest-chats→ingest catalog | index→rebuild-index | clean→reset
Deprecated: extract-openai → use ingest extract (openai-export source)
"""


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if not args or args[0] in ("-h", "--help", "help"):
        print(USAGE, end="")
        return 0 if args else 2
    if args[0] in ("-v", "--version", "version"):
        from . import __version__

        print(f"agents-memory {__version__}")
        return 0
    if args[0] in ("--help-json", "help-json"):
        from .cli_help import main as help_main

        return help_main(["--help-json"])
    cmd, rest = args[0], args[1:]
    read_only_detect = cmd == "ingest" and rest[:1] == ["detect"]
    if cmd != "mcp" and not read_only_detect:
        try:
            from . import __version__
            from .updates import check_for_updates

            check_for_updates("agents-memory", __version__)
        except Exception:
            pass
    if cmd == "init":
        from .sync import main as run

        return run(["--init", *rest])
    if cmd == "sync":
        from .sync import main as run

        return run(rest)
    if cmd == "inventory":
        from .inventory import main as run

        return run(rest)
    if cmd == "ingest":
        from .ingest import main as run

        return run(rest)
    if cmd == "distill":
        from .store import auto_distill_noise_pass, get_staging_inbox

        if "--auto" in rest or "-a" in rest:
            res = auto_distill_noise_pass(max_rounds=10, batch_size=100, auto_sync=True)
            print(
                f"Auto-distill result: {res['promoted']} promoted, {res['discarded']} discarded in {res['rounds']} rounds, {res['remaining_staging_count']} remaining."
            )
            if res.get("errors"):
                for err in res["errors"]:
                    print(f"  Error: {err}")
            return 0

        inbox = get_staging_inbox(limit=15)
        if inbox["total"] == 0:
            print("Staging inbox is empty (all caught up).")
            return 0
        print(f"Staging inbox: {inbox['total']} bullets ({inbox['shown']} shown)")
        for group in inbox["groups"]:
            label = group.get("source") or group.get("file")
            extra = ""
            if group.get("truncated"):
                extra = f" (showing {group['count']} of {group['count']}+)"
            print(f"\n## {label}{extra}")
            for item in group["bullets"]:
                title = item.get("title") or ""
                prefix = f"[{title}] " if title else ""
                print(f"- {prefix}{item.get('text') or item.get('bullet')}")
        print(
            "\nTo distill, tell your Agent: 'run memory-distill' or use the memory-distill skill (or: python -m agents_memory distill --auto)."
        )
        return 0
    if cmd in ("ingest-chats", "ingest_chats"):
        from .ingest import main as run

        return run(["catalog", *rest])
    if cmd == "abi-check":
        from .abi_check import main as run

        return run(rest)
    if cmd == "consolidate":
        from .consolidate import main as run

        return run()
    if cmd in ("extract-openai", "extract_openai"):
        print(
            "DEPRECATED: use `python -m agents_memory ingest extract` "
            "(openai-export source). extract-openai remains a thin wrapper.",
            file=sys.stderr,
        )
        from .extract_openai import main as run

        return run(rest)
    if cmd == "check":
        from .check import main as run_check

        return run_check(rest)
    if cmd == "serve":
        from .viewer import serve_viewer

        port = int(rest[0]) if rest and rest[0].isdigit() else 8765
        serve_viewer(port=port)
        return 0
    if cmd == "web":
        from .viewer import export_static_web

        out_dir = Path(rest[0]) if rest else None
        res = export_static_web(dest_dir=out_dir)
        print(
            f"Exported static memory website: {res['files']} files to {res['export_dir']}"
        )
        return 0
    if cmd in ("rebuild-index", "rebuild_index", "index"):
        from .index import rebuild_index

        res = rebuild_index()
        print(
            f"Indexed {res['indexed']} markdown documents in {res['duration_ms']}ms -> {res['db_path']}"
        )
        return 0
    if cmd in ("read", "cat", "get"):
        from .store import read_memory_file

        if not rest:
            print("usage: python -m agents_memory read FILE_ID", file=sys.stderr)
            return 2
        file_id = rest[0].strip()
        try:
            content = read_memory_file(file_id)
            print(content)
            return 0
        except Exception as e:
            print(f"Error reading memory file '{file_id}': {e}", file=sys.stderr)
            return 1
    if cmd in ("write", "put"):
        import argparse

        parser = argparse.ArgumentParser(prog="agents_memory write")
        parser.add_argument("file_id", help="Memory file id (e.g. user/USER.md)")
        parser.add_argument(
            "text",
            nargs="*",
            help="Content as argv (or use --file / stdin)",
        )
        parser.add_argument(
            "--file",
            "-f",
            dest="from_file",
            default="",
            help="Read content from path (- = stdin)",
        )
        try:
            ns = parser.parse_args(rest)
        except SystemExit:
            return 2
        write_usage = (
            "usage: python -m agents_memory write FILE_ID [--file PATH | TEXT...]"
        )
        if ns.from_file:
            if ns.from_file == "-":
                content = sys.stdin.read()
            else:
                content = Path(ns.from_file).expanduser().read_text(encoding="utf-8")
        elif ns.text:
            content = " ".join(ns.text)
        elif not sys.stdin.isatty():
            content = sys.stdin.read()
            if content == "":
                print(write_usage, file=sys.stderr)
                return 2
        else:
            print(write_usage, file=sys.stderr)
            return 2
        from .receipt import MemoryReceipt, render_mcp_receipt
        from .redact import annotate_success
        from .store import write_memory_file

        try:
            loc = write_memory_file(ns.file_id.strip(), content)
            if not isinstance(loc, MemoryReceipt):
                print(
                    f"Error writing memory file '{ns.file_id}': no verified receipt",
                    file=sys.stderr,
                )
                return 1
            print(render_mcp_receipt(loc, annotate_success(f"Wrote {loc}", loc.secrets_redacted)))
            return 0
        except Exception as e:
            print(f"Error writing memory file '{ns.file_id}': {e}", file=sys.stderr)
            return 1
    if cmd in ("delete", "rm"):
        from .store import delete_memory

        if not rest:
            print(
                "usage: python -m agents_memory delete MEMORY_ID_OR_FILE  "
                "(e.g. user/notes/foo.md:3 or user/notes/foo.md)",
                file=sys.stderr,
            )
            return 2
        memory_id = rest[0].strip()
        try:
            removed = delete_memory(memory_id)
            print(f"Deleted {memory_id}: {removed}")
            return 0
        except Exception as e:
            print(f"Error deleting memory '{memory_id}': {e}", file=sys.stderr)
            return 1
    if cmd in ("related", "rels"):
        import argparse
        import json

        parser = argparse.ArgumentParser(prog="agents_memory related")
        parser.add_argument("memory_id", help="Search hit id or document id")
        parser.add_argument("--limit", "-n", type=int, default=5)
        try:
            ns = parser.parse_args(rest)
        except SystemExit:
            return 2
        from .index import get_related

        try:
            res = get_related(ns.memory_id.strip(), limit=ns.limit)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        except Exception as e:
            print(f"Error fetching related for '{ns.memory_id}': {e}", file=sys.stderr)
            return 1
    if cmd == "zoom":
        import json

        from .cli_help import build_zoom_parser

        parser = build_zoom_parser()
        try:
            ns = parser.parse_args(rest)
        except SystemExit:
            return 2
        from .tree import default_memory_root, render_markdown
        from .tree import zoom as memory_tree_zoom

        try:
            result = memory_tree_zoom(
                default_memory_root(),
                ns.node_id,
                depth=ns.depth,
                query=ns.query,
            )
        except Exception as e:
            message = e.args[0] if e.args else str(e)
            print(f"Error zooming memory tree: {message}", file=sys.stderr)
            return 1
        if ns.json_output:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print(render_markdown(result))
        return 0
    if cmd == "omnisearch":
        import json

        from .cli_help import build_omnisearch_parser

        parser = build_omnisearch_parser()
        try:
            ns = parser.parse_args(rest)
        except SystemExit:
            return 2
        from .omnisearch import omnisearch as run_omnisearch

        planes = [part.strip() for part in ns.planes.split(",") if part.strip()]
        try:
            result = run_omnisearch(
                " ".join(ns.query),
                planes=planes or None,
                limit=ns.limit,
                project=ns.project,
            )
        except Exception as e:
            message = e.args[0] if e.args else str(e)
            print(f"Error running omnisearch: {message}", file=sys.stderr)
            return 1
        if ns.json_output:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            if not result["hits"]:
                print(f"No omnisearch hits for '{result['query']}'")
                return 0
            print(f"{result['total']} omnisearch hits:")
            for hit in result["hits"]:
                print(f"- [{hit['plane']}] {hit['title']} `{hit['id']}`")
                if hit.get("snippet"):
                    print(f"  {hit['snippet']}")
                if hit.get("ref"):
                    print(f"  ref: {hit['ref']}")
        return 0
    if cmd in ("projects", "list-projects", "list_projects"):
        from .store import get_project_memories, parse_projects

        if rest and not rest[0].startswith("-"):
            slug = rest[0].strip()
            try:
                print(get_project_memories(slug))
                return 0
            except Exception as e:
                print(f"Error reading project '{slug}': {e}", file=sys.stderr)
                return 1
        rows = parse_projects()
        if "--json" in rest:
            import json

            print(
                json.dumps(
                    [
                        {
                            "slug": p.slug,
                            "path": p.path,
                            "role": p.role,
                            "stack": p.stack,
                            "status": p.status,
                        }
                        for p in rows
                    ],
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        if not rows:
            print("No projects in PROJECTS.md")
            return 0
        for p in rows:
            print(f"{p.slug}\t{p.path}\t{p.role}\t{p.stack}\t{p.status}")
        return 0
    if cmd in ("add", "save"):
        import argparse

        parser = argparse.ArgumentParser(prog="agents_memory add")
        parser.add_argument("fact", help="Fact or memory text to save")
        parser.add_argument("--kind", "-k", default="", help="Kind (note, fact, concept, workflow, etc.)")
        parser.add_argument("--name", "-n", default="", help="File name/stem")
        parser.add_argument("--project", "-p", default="", help="Project slug")
        parser.add_argument("--collection", "-c", default="", help="Collection name")
        parser.add_argument("--scope", default="", help="Store plane: workspace|user|project")
        parser.add_argument("--force", action="store_true", help="Explicitly override the rejected-value gate")
        try:
            ns = parser.parse_args(rest)
        except SystemExit:
            return 2
        from .receipt import MemoryReceipt, render_mcp_receipt
        from .redact import annotate_success
        from .store import add_memory

        try:
            loc = add_memory(
                ns.fact,
                kind=ns.kind,
                name=ns.name,
                project=ns.project,
                collection=ns.collection,
                scope=ns.scope,
                force=ns.force,
            )
            if not isinstance(loc, MemoryReceipt):
                print("Error saving memory: no verified receipt", file=sys.stderr)
                return 1
            print(render_mcp_receipt(loc, annotate_success(f"Saved to {loc}", loc.secrets_redacted)))
            return 0
        except Exception as e:
            print(f"Error saving memory: {e}", file=sys.stderr)
            return 1
    if cmd == "search":
        import argparse

        from .store import project_slug_for_cwd, search_memory

        parser = argparse.ArgumentParser(prog="agents_memory search")
        parser.add_argument("query", nargs="+", help="Search string")
        parser.add_argument(
            "--project",
            "-p",
            default=None,
            help="Clone slug (plus user store). Omit to infer cwd, else user store only.",
        )
        parser.add_argument(
            "--all",
            action="store_true",
            help="Search every registered clone plus the user store.",
        )
        parser.add_argument("--scope", default="", help="Store plane: workspace|user|project|all")
        parser.add_argument("--term", action="append", default=[], help="Another wording the file may use. Repeatable.")
        try:
            ns = parser.parse_args(rest)
        except SystemExit:
            return 2
        if ns.all:
            proj = "*"
        elif ns.project is not None:
            proj = ns.project.strip()
        else:
            proj = project_slug_for_cwd()
        hits = search_memory(" ".join(ns.query), project=proj, scope=ns.scope, terms=ns.term)
        for hit in hits:
            print(f"{hit.get('id', '?')} {hit.get('text', '')}")
        return 0
    if cmd in ("reset", "clean"):
        if "--yes" not in rest and "-y" not in rest:
            print(
                "WARNING: This will clear local memory caches and temporary state. Pass --yes to confirm."
            )
            return 1
        from .store import clear_memory_cache

        clear_memory_cache()
        print("Memory state and cache reset successfully.")
        return 0
    if cmd == "context":
        from .rules_cli import context_main

        return context_main(rest)
    if cmd == "rules":
        from .rules_cli import rules_main

        return rules_main(rest)
    if cmd == "skills":
        from .skills import skills_main

        return skills_main(rest)
    if cmd in ("mcp", "mcp-server", "mcp_server"):
        from .mcp_server import main as run

        return run()
    print(f"unknown command: {cmd}\n{USAGE}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
