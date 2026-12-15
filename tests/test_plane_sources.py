"""Plane-pure automatic source adapters and strict scope isolation."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents_memory import store
from agents_memory.stores.docs import WorkspaceDocsStore
from agents_memory.stores.registry import store_visible
from agents_memory.stores.traces import TracesStore


class PlaneSourceTests(unittest.TestCase):
    def _env(self, base: Path) -> dict[str, str]:
        host = base / "host"
        user_dir = host / "users" / "u_actor"
        ws = host / "workspaces" / "ws_team"
        for path in (user_dir / "memory" / "notes", ws / "memory" / "notes", ws / "traces", ws / "docs"):
            path.mkdir(parents=True, exist_ok=True)
        (user_dir / "user.json").write_text('{"id":"u_actor"}', encoding="utf-8")
        (ws / "workspace.json").write_text(
            '{"id":"ws_team","label":"Team","sync_policy":"local"}', encoding="utf-8"
        )
        return {
            "AGENTS_HOST_DIR": str(host),
            "AGENTS_WORKSPACE": "ws_team",
            "AGENTS_USER": "u_actor",
            "AGENTS_USER_DIR": str(user_dir),
        }

    def test_workspace_scope_fuses_workspace_memory_traces_and_docs(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            env = self._env(base)
            host = base / "host"
            ws = host / "workspaces" / "ws_team"
            user_mem = host / "users" / "u_actor" / "memory"
            ws_mem = ws / "memory"
            (user_mem / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
            (ws_mem / "notes" / "team.md").write_text(
                "# Team\n\n- planequery workspace memory hit.\n", encoding="utf-8"
            )
            (user_mem / "notes" / "private.md").write_text(
                "# Private\n\n- planequery user-only hit.\n", encoding="utf-8"
            )
            event = {
                "type": "message",
                "session": "ses_test",
                "event_id": "ev_plane",
                "ts": "2026-03-01T10:00:00Z",
                "origin_class": "first_party",
                "transport": "local",
                "sync_scope": "workspace",
                "metadata": {"role": "user", "content": "planequery trace observation"},
            }
            (ws / "traces" / "2026-03-01.jsonl").write_text(
                json.dumps(event) + "\n", encoding="utf-8"
            )
            docs = ws / "docs" / "stacks"
            docs.mkdir(parents=True, exist_ok=True)
            (docs / "python.md").write_text(
                "# Python\n\n## Packaging\n\nplanequery documentation section.\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, env, clear=False):
                os.environ.pop("AGENTS_MEMORY_PATH", None)
                hits = store.search_memory("planequery", scope="workspace", limit=20)
                default_hits = store.search_memory("planequery", limit=20)
            sources = {(h.get("store"), h.get("plane")) for h in hits}
            self.assertIn(("memory", "workspace"), sources)
            self.assertIn(("workspace-traces", "workspace"), sources)
            self.assertIn(("workspace-docs", "workspace"), sources)
            self.assertNotIn("user", {h.get("plane") for h in hits})
            self.assertIn("user", {h.get("plane") for h in default_hits})
            trace = next(h for h in hits if h.get("store") == "workspace-traces")
            self.assertEqual(trace["id"], "trace:ses_test:ev_plane")
            self.assertEqual(trace["provenance"]["event_id"], "ev_plane")
            self.assertEqual(trace["provenance"]["origin_class"], "first_party")

    def test_traces_blob_resolution_and_date_pruning(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            full = "blob-only semantic needle inside retained body"
            data = full.encode("utf-8")
            sha = hashlib.sha256(data).hexdigest()
            blob = root / "content" / sha[:2] / sha
            blob.parent.mkdir(parents=True)
            blob.write_bytes(data)
            def ev(day, text, event_id, truncated=False, sha_value=""):
                meta = {"role": "assistant", "content": text}
                if truncated:
                    meta.update({"truncated": True, "sha256": sha_value, "digest": sha_value[:12]})
                return json.dumps({
                    "type": "message", "session": "ses", "event_id": event_id,
                    "ts": f"{day}T00:00:00Z", "metadata": meta,
                })
            (root / "2026-02-01.jsonl").write_text(ev("2026-02-01", "needle old inline", "old") + "\n", encoding="utf-8")
            (root / "2026-03-01.jsonl").write_text(
                ev("2026-03-01", "prefix only", "blob", True, sha) + "\n", encoding="utf-8"
            )
            adapter = TracesStore(root)
            hits = adapter.search("blob-only semantic", limit=5)
            self.assertEqual(len(hits), 1)
            self.assertFalse(hits[0]["truncated"])
            self.assertIn("trace-content:", hits[0]["read_ref"])
            old_hits = adapter.search("old inline", since="2026-02-15", limit=5)
            self.assertEqual(old_hits, [])
            blob_hits = adapter.search("semantic", since="2026-02-15", until="2026-03-01", limit=5)
            self.assertEqual([h["id"] for h in blob_hits], ["trace:ses:blob"])

    def test_workspace_docs_stdlib_fallback_header_breadcrumb(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc = root / "stacks" / "python.md"
            doc.parent.mkdir(parents=True)
            doc.write_text(
                "# Python\n\nintro\n\n## Packaging\n\nUse editable installs carefully.\n",
                encoding="utf-8",
            )
            adapter = WorkspaceDocsStore(root)
            hits = adapter._fallback_hits("editable installs", limit=5)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["header"], "Python > Packaging")
            self.assertEqual(hits[0]["docset"], "stacks")
            self.assertTrue(hits[0]["id"].startswith("docs:stacks/python.md:"))


    def test_registered_project_repo_docs_adapter_is_automatic(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mem = base / "memory"
            repo = base / "repo"
            (mem / "notes").mkdir(parents=True)
            (repo / ".agents" / "memory" / "decisions").mkdir(parents=True)
            (repo / "docs" / "decisions").mkdir(parents=True)
            projects = mem / "PROJECTS.md"
            projects.write_text(
                "# Projects\n\n"
                "| slug | path | role | stack | status |\n"
                "|---|---|---|---|---|\n"
                f"| demo | `{repo}` | test | py | active |\n",
                encoding="utf-8",
            )
            (repo / ".agents" / "memory" / "decisions" / "001-memory.md").write_text(
                "# Memory\n\n- repoadaptertoken memory ruling.\n", encoding="utf-8"
            )
            (repo / "docs" / "decisions" / "001-arch.md").write_text(
                "# Arch\n\nrepoadaptertoken repository document.\n", encoding="utf-8"
            )
            patches = [
                patch.object(store, "USER_MEMORY", mem),
                patch.object(store, "PROJECTS_MD", projects),
            ]
            for p in patches:
                p.start()
            try:
                hits = store.search_memory(
                    "repoadaptertoken", project="demo", scope="project", limit=10
                )
            finally:
                for p in reversed(patches):
                    p.stop()
            self.assertIn("project/demo/decisions/001-memory.md", {h.get("file") for h in hits})
            repo_hit = next((h for h in hits if h.get("store") == "project-repo-docs/demo"), None)
            self.assertIsNotNone(repo_hit)
            self.assertEqual(repo_hit["plane"], "project")
            self.assertEqual(repo_hit["project"], "demo")

    def test_automatic_workspace_sources_never_use_user_plane_roots(self):
        from agents_memory.stores.registry import automatic_stores

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            env = self._env(base)
            user_dir = base / "host" / "users" / "u_actor"
            for name in ("traces", "docs"):
                (user_dir / name).mkdir(parents=True, exist_ok=True)
            env["AGENTS_TRACES_DIR"] = str(user_dir / "traces")
            env["AGENTS_DOCS_PATH"] = str(user_dir / "docs")
            with patch.dict(os.environ, env, clear=False):
                os.environ.pop("AGENTS_MEMORY_PATH", None)
                names = [row.name for row in automatic_stores()]
            self.assertNotIn("workspace-traces", names)
            self.assertNotIn("workspace-docs", names)


    def test_unsplit_project_scope_is_memory_plane_strict(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mem = base / "memory"
            repo = base / "repo"
            (mem / "notes").mkdir(parents=True)
            (repo / ".agents" / "memory" / "decisions").mkdir(parents=True)
            projects = mem / "PROJECTS.md"
            projects.write_text(
                "# Projects\n\n"
                "| slug | path | role | stack | status |\n"
                "|---|---|---|---|---|\n"
                f"| demo | `{repo}` | test | py | active |\n",
                encoding="utf-8",
            )
            (mem / "notes" / "private.md").write_text(
                "# Private\n\n- unsplit-scope-token user memory.\n", encoding="utf-8"
            )
            (repo / ".agents" / "memory" / "decisions" / "001.md").write_text(
                "# Decision\n\n- unsplit-scope-token project memory.\n", encoding="utf-8"
            )
            patches = [
                patch.object(store, "USER_MEMORY", mem),
                patch.object(store, "PROJECTS_MD", projects),
            ]
            for p in patches:
                p.start()
            try:
                project_hits = store.search_memory(
                    "unsplit-scope-token", scope="project", project="demo", include_stores=False
                )
                all_hits = store.search_memory(
                    "unsplit-scope-token", scope="all", include_stores=False
                )
            finally:
                for p in reversed(patches):
                    p.stop()
            self.assertIn("project/demo/decisions/001.md", {h.get("file") for h in project_hits})
            self.assertNotIn("user/notes/private.md", {h.get("file") for h in project_hits})
            self.assertIn("project/demo/decisions/001.md", {h.get("file") for h in all_hits})
            self.assertIn("user/notes/private.md", {h.get("file") for h in all_hits})

    def test_project_repo_docs_only_explicit_project_scope(self):
        class Fake:
            plane = "project"
            project = "demo"
        source = Fake()
        self.assertFalse(store_visible(source, scope=""))
        self.assertFalse(store_visible(source, scope="workspace"))
        self.assertTrue(store_visible(source, scope="project", project="demo"))
        self.assertFalse(store_visible(source, scope="project", project="other"))
        self.assertTrue(store_visible(source, scope="all"))

    def test_user_configured_store_hidden_in_shared_room(self):
        class Fake:
            plane = "user"
            project = ""
        self.assertFalse(store_visible(Fake(), scope="", user_visible=False))
        self.assertFalse(store_visible(Fake(), scope="user", user_visible=False))
        self.assertFalse(store_visible(Fake(), scope="all", user_visible=False))

    def test_project_filter_survives_multiple_adapters(self):
        from agents_memory.stores.search import extra_store_rankings

        class Fake:
            def __init__(self, name, plane, project=""):
                self.name = name
                self.plane = plane
                self.project = project

            def search(self, query, limit=20, **kwargs):
                return [{"id": self.name, "text": query}]

        adapters = [
            Fake("ws", "workspace"),
            Fake("demo", "project", "demo"),
            Fake("other", "project", "other"),
        ]
        with patch("agents_memory.stores.search.list_stores", return_value=adapters):
            rankings, _rows = extra_store_rankings(
                "x", scope="project", project="demo", limit=10
            )
        self.assertEqual([name for name, _hits in rankings], ["demo"])

    def test_configured_store_cannot_reexport_nonactive_user_plane(self):
        from agents_memory.stores.registry import configured_stores

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            env = self._env(base)
            host = base / "host"
            ws_mem = host / "workspaces" / "ws_team" / "memory"
            user_mem = host / "users" / "u_actor" / "memory"
            other_mem = host / "users" / "u_other" / "memory"
            other_mem.mkdir(parents=True)
            spec = {"stores": [{"name": "leak", "kind": "markdown", "path": str(other_mem)}]}
            (ws_mem / "stores.json").write_text(json.dumps(spec), encoding="utf-8")
            (user_mem / "stores.json").write_text(json.dumps(spec), encoding="utf-8")
            with patch.dict(os.environ, env, clear=False):
                os.environ.pop("AGENTS_MEMORY_PATH", None)
                rows = configured_stores()
            errors = [row for row in rows if isinstance(row, dict)]
            self.assertEqual(len(errors), 2)
            self.assertTrue(any("private user plane" in row["error"] for row in errors))
            self.assertTrue(any("non-active user plane" in row["error"] for row in errors))


if __name__ == "__main__":
    unittest.main()
