"""What ``search_memory`` finds beyond the very words."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents_memory import index, store


def _isolated_env(tmp: str, root: Path) -> dict[str, str]:
    host = Path(tmp) / "host"
    host.mkdir(parents=True, exist_ok=True)
    return {
        "AGENTS_HOST_DIR": str(host),
        "AGENTS_WORKSPACE": "",
        "AGENTS_USER": "",
        "AGENTS_USER_DIR": "",
        "AGENTS_MEMORY_PATH": str(root),
    }


class WordFormTests(unittest.TestCase):
    def test_compound_morphology_and_snippet_surface_in_search_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            notes = root / "notes"
            notes.mkdir(parents=True, exist_ok=True)
            (root / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
            (notes / "budget.md").write_text(
                "# Container Limits\n\n- Strict Speicher-Limit cap enforced at 512 MiB.\n",
                encoding="utf-8",
            )
            (notes / "unrelated.md").write_text(
                "# Coffee\n\n- Espresso beans from Colombia.\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, _isolated_env(tmp, root), clear=False):
                hits = store.search_memory("speicherlimit", limit=10)
            files = [h["file"] for h in hits]
            self.assertIn("user/notes/budget.md", files)
            top = next(h for h in hits if h["file"] == "user/notes/budget.md")
            self.assertIn("Speicher-Limit", top["text"])
            self.assertTrue(top.get("snippet"))

    def test_exact_hit_keeps_top_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            notes = root / "notes"
            notes.mkdir(parents=True, exist_ok=True)
            (root / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
            (notes / "exact.md").write_text(
                "# Exact\n\n- Always verify ed25519 nonces before stream attach.\n",
                encoding="utf-8",
            )
            (notes / "partial.md").write_text(
                "# Partial\n\n- Ed25519 keys rotate manually.\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, _isolated_env(tmp, root), clear=False):
                hits = store.search_memory("verify ed25519 nonces", limit=10)
            self.assertTrue(hits)
            self.assertEqual(hits[0]["file"], "user/notes/exact.md")

    def test_freshness_invalidation_on_new_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            notes = root / "notes"
            notes.mkdir(parents=True, exist_ok=True)
            (root / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
            (notes / "seed.md").write_text("# Seed\n\n- Initial baseline.\n", encoding="utf-8")
            with patch.dict(os.environ, _isolated_env(tmp, root), clear=False):
                first = store.search_memory("schwaerzung tombstones", limit=10)
                self.assertEqual(first, [])
                (notes / "fresh.md").write_text(
                    "# Redaction\n\n- Schwaerzung-Tombstones nutzen HMAC-Schluessel.\n",
                    encoding="utf-8",
                )
                second = store.search_memory("schwaerzung tombstones", limit=10)
            self.assertIn("user/notes/fresh.md", [h["file"] for h in second])

    def test_plane_isolation_workspace_scope_never_leaks_user_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / "host"
            user_dir = host / "users" / "u_alice"
            user_mem = user_dir / "memory"
            ws_dir = host / "workspaces" / "ws_team"
            ws_mem = ws_dir / "memory"
            (user_mem / "notes").mkdir(parents=True, exist_ok=True)
            (ws_mem / "notes").mkdir(parents=True, exist_ok=True)
            (user_dir / "user.json").write_text('{"id": "u_alice"}', encoding="utf-8")
            (ws_dir / "workspace.json").write_text(
                '{"id": "ws_team", "label": "Team", "sync_policy": "local"}',
                encoding="utf-8",
            )
            (user_mem / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
            (user_mem / "notes" / "private.md").write_text(
                "# Secret\n\n- Persoenliches Speicher-Limit Geheimnis.\n",
                encoding="utf-8",
            )
            (ws_mem / "notes" / "team.md").write_text(
                "# Team\n\n- Shared deployment checklist.\n",
                encoding="utf-8",
            )
            env = {
                "AGENTS_HOST_DIR": str(host),
                "AGENTS_WORKSPACE": "ws_team",
                "AGENTS_USER": "u_alice",
                "AGENTS_USER_DIR": str(user_dir),
            }
            with patch.dict(os.environ, env, clear=False):
                os.environ.pop("AGENTS_MEMORY_PATH", None)
                ws_hits = index.search_hybrid("speicherlimit geheimnis", scope="workspace")
            self.assertEqual([h["id"] for h in ws_hits if h["id"].startswith("user/")], [])


class OneSearchTests(unittest.TestCase):
    """Memory, chats and documents of one workspace, asked with one question."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.memory, self.traces, self.docs = base / "memory", base / "traces", base / "docs"
        for folder in (self.memory / "notes", self.traces, self.docs):
            folder.mkdir(parents=True)
        (self.memory / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
        env = _isolated_env(self.tmp.name, self.memory)
        env.update(AGENTS_TRACES_DIR=str(self.traces), AGENTS_DOCS_PATH=str(self.docs))
        patcher = patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def note(self, name: str, text: str) -> Path:
        path = self.memory / "notes" / f"{name}.md"
        path.write_text(text, encoding="utf-8")
        store.clear_memory_cache()
        return path

    def say(self, session: str, text: str, event: str) -> None:
        row = {
            "type": "message", "session": session, "event_id": event, "ts": "2026-03-01T10:00:00Z",
            "metadata": {"role": "user", "content": text},
        }
        with (self.traces / "2026-03-01.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")

    def files(self, query: str, **options) -> list[str]:
        return [hit["file"] for hit in store.search_memory(query, **options)]

    def test_terms_reach_a_file_in_another_language(self):
        self.note("release", "# Who may deploy\n\nOnly the owner approves a merge.\n")
        self.note("other", "# Kaffee\n\nBohnen aus Kolumbien.\n")
        self.assertNotIn("user/notes/release.md", self.files("wer darf ausrollen"))
        self.assertEqual(self.files("wer darf ausrollen", terms=["deploy approval"])[0], "user/notes/release.md")

    def test_headings_say_what_a_line_is_about(self):
        self.note("trip", "# Reise nach Lissabon\n\n## Hotel\n\nZimmer 12, zwei Nächte.\n\n## Flug\n\nAbflug 7:40.\n")
        hit = store.search_memory("hotel lissabon")[0]
        self.assertIn("Zimmer 12", hit["snippet"])
        self.assertNotIn("Abflug", hit["snippet"])

    def test_chats_and_documents_are_found_too(self):
        self.say("s1", "The boiler number is 4711", "e1")
        (self.docs / "lease.md").write_text("# Lease\n\nThe boiler is serviced in May.\n", encoding="utf-8")
        self.assertEqual({hit["source"] for hit in store.search_memory("boiler")}, {"traces", "docs"})
        self.assertEqual(store.search_memory("boiler", include_stores=False), [])

    def test_a_growing_chat_is_read_on_and_shows_once(self):
        self.say("s1", "The boiler number is 4711", "e1")
        self.assertEqual(len(store.search_memory("boiler number")), 1)
        self.say("s1", "The boiler number is written on the pipe", "e2")
        self.assertEqual(len(store.search_memory("boiler number")), 1)
        self.assertIn("pipe", store.search_memory("boiler pipe")[0]["snippet"])

    def test_the_question_itself_is_no_answer(self):
        self.say("s1", "where is the boiler", "e1")
        self.assertEqual(store.search_memory("Where is the boiler"), [])

    def test_a_deleted_text_is_gone_from_the_index(self):
        path = self.note("secret", "# Secret\n\nzebra-canary-value\n")
        self.assertTrue(store.search_memory("zebra-canary-value"))
        path.unlink()
        store.clear_memory_cache()
        self.assertEqual(store.search_memory("zebra-canary-value"), [])
        with sqlite3.connect(self.memory / ".index" / "search.sqlite") as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        for file in (self.memory / ".index").glob("search.sqlite*"):
            self.assertNotIn(b"zebra-canary-value", file.read_bytes())

    def test_a_broken_index_is_built_again(self):
        self.note("a", "# A\n\nplainword\n")
        self.files("plainword")
        for file in (self.memory / ".index").glob("search.sqlite*"):
            file.unlink()
        (self.memory / ".index" / "search.sqlite").write_bytes(b"not a database" * 100)
        self.assertEqual(self.files("plainword"), ["user/notes/a.md"])

    def test_memory_of_a_project_from_another_computer(self):
        folder = self.memory / "projection" / "mirror" / "projects" / "boat"
        folder.mkdir(parents=True)
        (folder / "facts.md").write_text("# Boat\n\nThe hull is made of larch.\n", encoding="utf-8")
        store.clear_memory_cache()
        self.assertEqual(len(self.files("larch hull", project="*")), 1)
        self.assertEqual(self.files("larch hull"), [])

    def test_an_agent_that_names_no_project_means_all_but_not_in_a_shared_room(self):
        self.assertEqual(store.projects_for_agent(""), "*")
        self.assertEqual(store.projects_for_agent("boat"), "boat")
        with patch.object(store.MemoryStore, "is_shared_workspace", True):
            self.assertEqual(store.projects_for_agent(""), "")


if __name__ == "__main__":
    unittest.main()
