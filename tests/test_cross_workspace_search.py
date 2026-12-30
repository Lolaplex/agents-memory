"""Opt-in search across the other own workspaces of one host."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents_workspace import Host

from agents_memory import store
from agents_memory.omnisearch import omnisearch


class CrossWorkspaceSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.host = Host(root / "host")
        self.user = self.host.ensure_owner_user(env={})
        self.current = self.host.create("ws_current", env={})
        self.other = self.host.create("ws_other", env={})
        self.shared = self.host.create("ws_shared", env={})
        self.host.update_workspace("ws_shared", sync_policy="shared")

        for ws in (self.current, self.other, self.shared):
            (ws.memory / "notes").mkdir(parents=True, exist_ok=True)
            (ws.memory / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
        (self.user.memory).mkdir(parents=True, exist_ok=True)
        (self.user.memory / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")

        (self.other.memory / "notes" / "only-other.md").write_text(
            "# Other\n\nzephyrlumen memory token\n", encoding="utf-8"
        )
        (self.other.traces).mkdir(parents=True, exist_ok=True)
        event = {
            "type": "message",
            "session": "ses_other",
            "event_id": "ev_other",
            "ts": "2026-03-01T10:00:00Z",
            "metadata": {"role": "user", "content": "zephyrlumen chat token"},
        }
        (self.other.traces / "2026-03-01.jsonl").write_text(
            json.dumps(event) + "\n", encoding="utf-8"
        )
        (self.other.dir / "docs" / "stacks").mkdir(parents=True, exist_ok=True)
        (self.other.dir / "docs" / "stacks" / "guide.md").write_text(
            "# Guide\n\nzephyrlumen docs token\n", encoding="utf-8"
        )
        (self.shared.memory / "notes" / "shared-only.md").write_text(
            "# Shared\n\nsharedlumen secret token\n", encoding="utf-8"
        )

        same = "# Same\n\ncommonneedle identical line\n"
        (self.current.memory / "notes" / "same.md").write_text(same, encoding="utf-8")
        (self.other.memory / "notes" / "same.md").write_text(same, encoding="utf-8")

        env = self.current.env(base={}, role="turn")
        self.env_patch = patch.dict(os.environ, env, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self._clear_caches()
        self.addCleanup(self._clear_caches)

    def _clear_caches(self) -> None:
        store._STORES.clear()
        store.clear_memory_cache()

    def _search(self, query: str, *, everywhere: bool = False, **kwargs):
        if everywhere:
            os.environ["AGENTS_SEARCH_WORKSPACES"] = "all"
        else:
            os.environ.pop("AGENTS_SEARCH_WORKSPACES", None)
        self._clear_caches()
        return store.search_memory(query, **kwargs)

    def test_other_workspace_needs_the_env_var_and_then_file_and_chat_are_readably_found(self):
        self.assertEqual(self._search("zephyrlumen"), [])

        hits = self._search("zephyrlumen", everywhere=True, limit=20)
        sources = {hit["source"] for hit in hits}
        self.assertIn("memory", sources)
        self.assertIn("traces", sources)
        self.assertIn("docs", sources)

        memory = next(hit for hit in hits if hit["source"] == "memory")
        self.assertEqual(memory["workspace"], "ws_other")
        self.assertEqual(memory["file"], "ws:ws_other/workspace/notes/only-other.md")
        self.assertTrue(memory["id"].startswith("ws:ws_other/workspace/notes/only-other.md:"))
        self.assertIn("zephyrlumen", store.read_memory_file(memory["file"]))
        self.assertIn("zephyrlumen", store.read_memory_file(memory["id"]))

        chat = next(hit for hit in hits if hit["source"] == "traces")
        self.assertEqual(chat["workspace"], "ws_other")
        self.assertEqual(chat["file"], "ws:ws_other/2026-03-01.jsonl")
        self.assertTrue(chat["read_ref"].startswith("ws:ws_other/trace:"))

        doc = next(hit for hit in hits if hit["source"] == "docs")
        self.assertEqual(doc["workspace"], "ws_other")
        self.assertEqual(doc["file"], "ws:ws_other/stacks/guide.md")
        self.assertTrue(doc["read_ref"].startswith("ws:ws_other/docs:"))

        for scope in ("workspace", "all"):
            scoped = self._search("zephyrlumen", everywhere=True, scope=scope, limit=20)
            self.assertIn("ws:ws_other/workspace/notes/only-other.md", [hit["file"] for hit in scoped])
        personal = self._search("zephyrlumen", everywhere=True, scope="user", limit=20)
        self.assertNotIn("ws:ws_other/workspace/notes/only-other.md", [hit["file"] for hit in personal])

    def test_shared_workspace_is_never_included(self):
        self.assertEqual(self._search("sharedlumen", everywhere=True), [])

    def test_same_file_name_in_two_workspaces_is_two_results_current_first(self):
        hits = self._search("commonneedle", everywhere=True, limit=20)
        memory = [
            hit for hit in hits
            if hit["source"] == "memory" and hit["file"].endswith("notes/same.md")
        ]
        self.assertEqual(len(memory), 2)
        self.assertEqual(memory[0]["file"], "workspace/notes/same.md")
        self.assertEqual(memory[0]["workspace"], "ws_current")
        self.assertEqual(memory[1]["file"], "ws:ws_other/workspace/notes/same.md")
        self.assertEqual(memory[1]["workspace"], "ws_other")

    def test_writing_a_foreign_workspace_id_is_refused(self):
        hits = self._search("zephyrlumen", everywhere=True, limit=20)
        memory = next(hit for hit in hits if hit["source"] == "memory")
        before = (self.other.memory / "notes" / "only-other.md").read_text(encoding="utf-8")
        with self.assertRaises((PermissionError, ValueError)):
            store.write_memory_file(memory["file"], "overwrite attempt", auto_sync=False)
        self.assertEqual(
            (self.other.memory / "notes" / "only-other.md").read_text(encoding="utf-8"),
            before,
        )

    def test_omnisearch_everywhere_without_the_env_var(self):
        os.environ.pop("AGENTS_SEARCH_WORKSPACES", None)
        self.assertEqual(omnisearch("zephyrlumen")["hits"], [])
        result = omnisearch("zephyrlumen", everywhere=True)
        self.assertTrue(result["hits"])
        self.assertTrue(all("workspace" in hit for hit in result["hits"]))
        self.assertIn("ws_other", {hit["workspace"] for hit in result["hits"]})


if __name__ == "__main__":
    unittest.main()
