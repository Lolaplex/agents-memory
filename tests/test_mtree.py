"""Tests for the merge-tree coverage lane (agents-brain#4)."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents_memory import mtree, store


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


class TestMtreeLane(unittest.TestCase):
    def test_coverage_complete_hit_surfaces_marker_line(self):
        """Marker leaf containing all query terms is found even when the
        file-level bm25 winner is a different document."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            notes = root / "notes"
            notes.mkdir(parents=True, exist_ok=True)
            (root / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
            (notes / "marker.md").write_text(
                "# Notes\n\n"
                "- alpha: lantern nine carries sigil 44c through relay seven.\n"
                "- ordinary filler about lunch and weather.\n",
                encoding="utf-8",
            )
            for i in range(8):
                (notes / f"noise-{i}.md").write_text(
                    f"# Noise {i}\n\n"
                    "- lantern lantern lantern alpha relay relay plans plans.\n",
                    encoding="utf-8",
                )
            with patch.dict(os.environ, _isolated_env(tmp, root), clear=False):
                hits = store.search_memory(
                    "lantern nine sigil 44c relay", limit=5
                )
            self.assertIn("user/notes/marker.md", [h["file"] for h in hits])
            marker = next(h for h in hits if h["file"] == "user/notes/marker.md")
            self.assertIn("sigil 44c", marker["text"])

    def test_stale_tree_rebuilds_and_finds_new_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            notes = root / "notes"
            notes.mkdir(parents=True, exist_ok=True)
            (root / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
            (notes / "seed.md").write_text("# Seed\n\n- baseline.\n", encoding="utf-8")
            with patch.dict(os.environ, _isolated_env(tmp, root), clear=False):
                self.assertEqual(
                    store.search_memory("schwaerzung tombstones", limit=5), []
                )
                (notes / "fresh.md").write_text(
                    "# Redaction\n\n"
                    "- Schwaerzung-Tombstones nutzen HMAC-Schluessel.\n",
                    encoding="utf-8",
                )
                hits = store.search_memory("schwaerzung tombstones", limit=5)
            self.assertIn("user/notes/fresh.md", [h["file"] for h in hits])

    def test_disabled_env_skips_lane(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            root.mkdir(parents=True, exist_ok=True)
            (root / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
            env = _isolated_env(tmp, root)
            env["AGENTS_MEMORY_MTREE"] = "0"
            with patch.dict(os.environ, env, clear=False):
                self.assertFalse(mtree.enabled())

    def test_multi_location_leaf_maps_back(self):
        """Same line in two files: one deduped leaf, both locations recorded."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            notes = root / "notes"
            notes.mkdir(parents=True, exist_ok=True)
            (root / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
            shared = "- twin-fact: beacon 9x holds the crimson dock.\n"
            (notes / "a.md").write_text("# A\n\n" + shared, encoding="utf-8")
            (notes / "b.md").write_text("# B\n\n" + shared, encoding="utf-8")
            with patch.dict(os.environ, _isolated_env(tmp, root), clear=False):
                hits = store.search_memory(
                    "twin-fact beacon 9x crimson dock", limit=5
                )
            files = {h["file"] for h in hits}
            self.assertIn("user/notes/a.md", files)
            self.assertIn("user/notes/b.md", files)

    def test_internal_node_text_is_summary_not_leaf(self):
        """Merge nodes never return as hits — only leaf locations map."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            notes = root / "notes"
            notes.mkdir(parents=True, exist_ok=True)
            (root / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
            (notes / "m.md").write_text(
                "# M\n\n- kx beacon teal sigil holds dock three.\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, _isolated_env(tmp, root), clear=False):
                hits = store.search_memory("kx beacon teal sigil dock", limit=5)
            for h in hits:
                self.assertTrue(str(h["file"]).endswith(".md"))


if __name__ == "__main__":
    unittest.main()
