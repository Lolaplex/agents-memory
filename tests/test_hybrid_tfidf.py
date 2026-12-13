"""Tests for stdlib word/char-ngram TF-IDF + canonical RRF hybrid lane (klanker#341)."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents_memory import index, store
from agents_memory.tfidf import clear_tfidf_cache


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


class TestHybridTfIdfLane(unittest.TestCase):
    def setUp(self):
        clear_tfidf_cache()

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

    def test_plane_isolation_workspace_scope_never_leaks_user_tfidf(self):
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


if __name__ == "__main__":
    unittest.main()
