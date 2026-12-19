"""Machine runner for ``abi/conformance`` fixtures.

Fixtures are implementation-facing JSON contracts. The reference runner executes
each case against a temporary memory plane; third-party implementations can use
the same JSON as a behavior checklist even when their harness differs.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import frontmatter, store


class AbiConformanceFailure(AssertionError):
    pass


def _fail(case: str, step: int, message: str) -> None:
    raise AbiConformanceFailure(f"{case} step {step}: {message}")


def _load_cases(fixture_dir: Path) -> list[tuple[Path, dict[str, Any]]]:
    rows: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(fixture_dir.glob("*.json")):
        rows.append((path, json.loads(path.read_text(encoding="utf-8"))))
    return rows


def _write_projects(memory: Path, repo: Path, projects: list[dict[str, str]]) -> None:
    lines = [
        "# Projects",
        "",
        "| slug | path | role | stack | status |",
        "|---|---|---|---|---|",
    ]
    for row in projects:
        lines.append(
            "| {slug} | `{path}` | {role} | {stack} | {status} |".format(
                slug=row.get("slug", ""),
                path=row.get("path", str(repo)),
                role=row.get("role", ""),
                stack=row.get("stack", ""),
                status=row.get("status", "active"),
            )
        )
    (memory / "PROJECTS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _materialize_tree(memory: Path, repo: Path, tree: dict[str, str]) -> None:
    for rel, content in tree.items():
        if rel.startswith("repo/"):
            path = repo / rel[len("repo/"):]
        elif rel.startswith("memory/"):
            path = memory / rel[len("memory/"):]
        else:
            path = memory / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _tool_names() -> list[str]:
    from . import mcp_server

    obj = mcp_server.mcp
    names: set[str] = set()
    for attr in ("_tools", "tools"):
        tools = getattr(obj, attr, None)
        if isinstance(tools, dict):
            names.update(str(k) for k in tools)
    if not names:
        # FastMCP versions differ in registry privacy; fall back to decorated
        # module functions which are the public contract names in this repo.
        for name in (
            "search_memory", "add_memory", "read_memory_file", "write_memory_file",
            "propose_rule", "auto_distill", "get_staging_inbox", "distill_batch",
            "get_project_memories", "delete_memory", "list_projects",
            "inventory_projects", "register_project", "ignore_project",
            "sync_local_agents_md", "get_related", "detect_import_sources",
            "memory_zoom", "omnisearch",
        ):
            if callable(getattr(mcp_server, name, None)):
                names.add(name)
    return sorted(names)


def _assert_error(step: dict[str, Any], exc: BaseException, case: str, idx: int) -> bool:
    want = str(step.get("expect_error_contains") or "")
    if not want:
        return False
    if want not in str(exc):
        _fail(case, idx, f"error {exc!r} does not contain {want!r}")
    return True


def run_case(case_path: Path, case: dict[str, Any], *, verbose: bool = False) -> dict[str, Any]:
    name = str(case.get("name") or case_path.stem)
    with tempfile.TemporaryDirectory(prefix="agents-memory-abi-") as td:
        base = Path(td)
        host = base / "host"
        memory = host / "users" / "u_abi" / "memory"
        repo = base / "repo"
        memory.mkdir(parents=True, exist_ok=True)
        repo.mkdir(parents=True, exist_ok=True)
        _materialize_tree(memory, repo, case.get("tree") or {})
        projects = case.get("projects") or []
        if projects or not (memory / "PROJECTS.md").exists():
            _write_projects(memory, repo, projects)

        env = {
            "AGENTS_HOST_DIR": str(host),
            "AGENTS_WORKSPACE": "",
            "AGENTS_USER": "u_abi",
            "AGENTS_USER_DIR": str(host / "users" / "u_abi"),
            "AGENTS_MEMORY_PATH": str(memory),
        }
        with patch.dict(os.environ, env, clear=False):
            store.clear_memory_cache()
            for idx, step in enumerate(case.get("steps") or [], 1):
                op = step.get("op")
                try:
                    if op == "scan_no_dump":
                        bad = []
                        for root in (memory, repo):
                            if not root.exists():
                                continue
                            for path in root.rglob("*.md"):
                                if path.name.lower() in {"facts.md", "memory.md"}:
                                    bad.append(str(path))
                        if bad:
                            _fail(name, idx, "dump files present: " + ", ".join(bad))
                    elif op == "add_memory":
                        kwargs = dict(step.get("args") or {})
                        kwargs.setdefault("auto_sync", False)
                        try:
                            loc = store.add_memory(str(step.get("text") or ""), **kwargs)
                            step["_last_id"] = str(loc)
                        except Exception as exc:
                            if not _assert_error(step, exc, name, idx):
                                raise
                        else:
                            if step.get("expect_error_contains"):
                                _fail(name, idx, "operation unexpectedly succeeded")
                    elif op == "write_memory_file":
                        try:
                            store.write_memory_file(
                                str(step.get("file") or ""),
                                str(step.get("content") or ""),
                                auto_sync=False,
                            )
                        except Exception as exc:
                            if not _assert_error(step, exc, name, idx):
                                raise
                        else:
                            if step.get("expect_error_contains"):
                                _fail(name, idx, "operation unexpectedly succeeded")
                    elif op == "delete_memory":
                        try:
                            store.delete_memory(str(step.get("id") or ""), auto_sync=False)
                        except Exception as exc:
                            if not _assert_error(step, exc, name, idx):
                                raise
                        else:
                            if step.get("expect_error_contains"):
                                _fail(name, idx, "operation unexpectedly succeeded")
                    elif op == "assert_file":
                        rel = str(step.get("path") or "")
                        root = repo if rel.startswith("repo/") else memory
                        clean = rel[len("repo/"):] if rel.startswith("repo/") else rel
                        clean = clean[len("memory/"):] if clean.startswith("memory/") else clean
                        path = root / clean
                        if not path.is_file():
                            _fail(name, idx, f"missing file {rel}")
                        text = path.read_text(encoding="utf-8")
                        for needle in step.get("contains") or []:
                            if str(needle) not in text:
                                _fail(name, idx, f"{rel} does not contain {needle!r}")
                        for needle in step.get("not_contains") or []:
                            if str(needle) in text:
                                _fail(name, idx, f"{rel} unexpectedly contains {needle!r}")
                    elif op == "assert_missing":
                        rel = str(step.get("path") or "")
                        root = repo if rel.startswith("repo/") else memory
                        clean = rel[len("repo/"):] if rel.startswith("repo/") else rel
                        if (root / clean).exists():
                            _fail(name, idx, f"unexpected path exists {rel}")
                    elif op == "search":
                        hits = store.search_memory(
                            str(step.get("query") or ""),
                            project=str(step.get("project") or ""),
                            scope=str(step.get("scope") or ""),
                            limit=int(step.get("limit") or 20),
                            include_stores=False,
                        )
                        files = [str(h.get("file") or "") for h in hits]
                        for want in step.get("expect_files") or []:
                            if want not in files:
                                _fail(name, idx, f"search lacks {want}; got {files}")
                        for deny in step.get("deny_files") or []:
                            if deny in files:
                                _fail(name, idx, f"search leaked {deny}; got {files}")
                        required_keys = step.get("require_hit_keys") or []
                        if hits and required_keys:
                            missing = [key for key in required_keys if key not in hits[0]]
                            if missing:
                                _fail(name, idx, f"hit shape missing keys {missing}")
                    elif op == "lint_frontmatter":
                        issues = frontmatter.lint_frontmatter_text(str(step.get("content") or ""))
                        valid = not issues
                        if valid != bool(step.get("expect_valid", True)):
                            _fail(name, idx, f"frontmatter validity mismatch; issues={issues}")
                    elif op == "mcp_tools":
                        want = sorted(step.get("expect_tools") or [])
                        got = _tool_names()
                        missing = [x for x in want if x not in got]
                        if missing:
                            _fail(name, idx, f"MCP tools missing {missing}; got {got}")
                    else:
                        _fail(name, idx, f"unknown op {op!r}")
                except AbiConformanceFailure:
                    raise
                except Exception as exc:
                    _fail(name, idx, f"unexpected {type(exc).__name__}: {exc}")
            store.clear_memory_cache()
    return {"name": name, "ok": True, "steps": len(case.get("steps") or [])}


def run_fixture_dir(fixture_dir: str | Path, *, verbose: bool = False) -> dict[str, Any]:
    root = Path(fixture_dir)
    cases = _load_cases(root)
    if not cases:
        raise AbiConformanceFailure(f"no JSON conformance cases in {root}")
    results = []
    failures = []
    for path, case in cases:
        try:
            results.append(run_case(path, case, verbose=verbose))
        except Exception as exc:
            failures.append({"case": str(case.get("name") or path.stem), "error": str(exc)})
    return {
        "ok": not failures,
        "passed": len(results),
        "failed": len(failures),
        "results": results,
        "failures": failures,
    }


def default_fixture_dir() -> Path:
    repo_fixtures = Path(__file__).resolve().parent.parent.parent / "abi" / "conformance"
    if repo_fixtures.is_dir():
        return repo_fixtures
    return Path(__file__).resolve().parent / "bundled" / "abi" / "conformance"


def main(argv: list[str] | None = None) -> int:
    args = list(argv or [])
    fixture_dir = Path(args[0]) if args else default_fixture_dir()
    try:
        report = run_fixture_dir(fixture_dir, verbose="--verbose" in args)
    except Exception as exc:
        print(f"abi-check failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1
