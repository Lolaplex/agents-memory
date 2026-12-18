"""Hierarchical zoomable memory tree contract tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents_memory import mcp_server, store
from agents_memory.tree import build_tree, zoom

ROOT = Path(__file__).resolve().parents[1]


class MemoryTreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "concepts").mkdir()
        (self.root / "projects" / "klanker").mkdir(parents=True)
        (self.root / "decisions").mkdir()
        (self.root / "workflows").mkdir()
        (self.root / "rules").mkdir()
        (self.root / "USER.md").write_text(
            "# User\n\nName: Test\n",
            encoding="utf-8",
        )
        (self.root / "concepts" / "cache-law.md").write_text(
            "---\n"
            "title: Cache Law\n"
            "summary: Indexes are rebuildable caches\n"
            "---\n"
            "# Cache Law\n"
            "\n"
            "## Rebuild\n"
            "- rebuild from truth\n"
            "- cache is disposable\n"
            "\n"
            "## Query\n"
            "query remembers exact refs\n",
            encoding="utf-8",
        )
        (self.root / "projects" / "klanker" / "facts.md").write_text(
            "# Klanker Facts\n"
            "\n"
            "## Zoom\n"
            "- hierarchical memory zoom\n"
            "- token filter finds zoom\n",
            encoding="utf-8",
        )
        (self.root / "decisions" / "001-indexes.md").write_text(
            "# Indexes\n\n- indexes stay disposable\n",
            encoding="utf-8",
        )
        (self.root / "workflows" / "ship.md").write_text(
            "# Ship\n\n- verify before merge\n",
            encoding="utf-8",
        )
        (self.root / "rules" / "hard.md").write_text(
            "# Hard Rules\n\n- never leak secrets\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _file_node(self, tree: dict, domain: str, file_id: str) -> dict:
        domain_node = next(
            child for child in tree["children"] if child["id"] == f"domain:{domain}"
        )
        return next(
            child for child in domain_node["children"] if child["file_id"] == file_id
        )

    def test_build_tree_levels_counts_and_summaries(self) -> None:
        compact = build_tree(self.root)
        self.assertEqual(compact["id"], "root")
        self.assertEqual(compact["level"], 0)
        self.assertEqual(compact["child_count"], 6)
        self.assertIn("6 files", compact["summary"])
        domain = next(child for child in compact["children"] if child["id"] == "domain:concepts")
        self.assertEqual(domain["level"], 1)
        self.assertEqual(domain["child_count"], 1)
        compact_file = domain["children"][0]
        self.assertEqual(compact_file["level"], 2)
        self.assertEqual(compact_file["children"], [])
        self.assertGreater(compact_file["child_count"], 0)

        tree = build_tree(self.root, max_depth=3)
        file_node = self._file_node(tree, "concepts", "concepts/cache-law.md")
        self.assertEqual(file_node["label"], "Cache Law")
        self.assertEqual(file_node["title"], "Cache Law")
        self.assertEqual(file_node["summary"], "Indexes are rebuildable caches")
        self.assertEqual(file_node["line_count"], 12)
        self.assertEqual(file_node["child_count"], 5)
        self.assertEqual({child["level"] for child in file_node["children"]}, {3})
        refs = {child["ref"] for child in file_node["children"]}
        self.assertIn("concepts/cache-law.md:7", refs)
        self.assertIn("concepts/cache-law.md:8", refs)
        rebuild = next(
            child for child in file_node["children"] if child["label"] == "Rebuild"
        )
        self.assertEqual(rebuild["summary"], "rebuild from truth")
        self.assertEqual(rebuild["file_id"], "concepts/cache-law.md")

    def test_zoom_drilldown_and_query_filter(self) -> None:
        root_view = zoom(self.root, depth=1)
        self.assertEqual(root_view["id"], "root")
        self.assertIn("domain:projects", {child["id"] for child in root_view["children"]})
        self.assertTrue(all(child["level"] == 1 for child in root_view["children"]))

        domain_view = zoom(self.root, "domain:projects", depth=1)
        self.assertEqual(domain_view["child_count"], 1)
        file_id = "projects/klanker/facts.md"
        self.assertEqual(domain_view["children"][0]["id"], f"file:{file_id}")

        file_view = zoom(self.root, f"file:{file_id}", depth=1)
        child_ids = {child["id"] for child in file_view["children"]}
        section_id = f"section:{file_id}#Zoom"
        self.assertIn(section_id, child_ids)
        self.assertIn(f"bullet:{file_id}:4", child_ids)

        section_view = zoom(self.root, section_id, depth=1)
        self.assertEqual(section_view["id"], section_id)
        self.assertEqual(section_view["ref"], f"{file_id}:3")
        self.assertEqual(section_view["summary"], "hierarchical memory zoom")

        filtered = zoom(self.root, f"file:{file_id}", depth=1, query="token")
        self.assertEqual([child["id"] for child in filtered["children"]], [f"bullet:{file_id}:5"])

    def test_traversal_and_unknown_nodes_fail_loudly(self) -> None:
        for node_id in (
            "file:../secret.md",
            "file:concepts/../../secret.md",
            "file:..\\secret.md",
            "file:/tmp/secret.md",
            "section:../secret.md#Leak",
        ):
            with self.subTest(node_id=node_id):
                with self.assertRaises(ValueError):
                    zoom(self.root, node_id)
        for node_id in (
            "domain:missing",
            "file:missing.md",
            "section:concepts/cache-law.md#Missing",
            "not-a-node",
        ):
            with self.subTest(node_id=node_id):
                with self.assertRaises(KeyError):
                    zoom(self.root, node_id)
        with self.assertRaises(ValueError):
            build_tree(self.root / "missing")

    def test_cli_json_help_json_and_mcp_end_to_end(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        env["AGENTS_MEMORY_DIR"] = str(self.root)
        env["AGENTS_HOST_DIR"] = str(self.root / "host")
        env["AGENTS_NO_UPDATE_CHECK"] = "1"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "agents_memory",
                "zoom",
                "file:concepts/cache-law.md",
                "--depth",
                "1",
                "--json",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["id"], "file:concepts/cache-law.md")
        self.assertEqual(payload["file_id"], "concepts/cache-law.md")
        self.assertEqual(payload["line_count"], 12)
        self.assertTrue(payload["children"])

        help_proc = subprocess.run(
            [sys.executable, "-m", "agents_memory", "help-json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        help_payload = json.loads(help_proc.stdout)
        self.assertIn("zoom", help_payload["commands"])
        zoom_flags = {
            flag
            for option in help_payload["commands"]["zoom"]["options"]
            for flag in option["flags"]
        }
        self.assertTrue({"--depth", "--query", "--json"} <= zoom_flags)

        with patch.object(store, "USER_MEMORY", self.root):
            raw = mcp_server.memory_zoom(
                "domain:concepts",
                depth=1,
                query="cache",
            )
        mcp_payload = json.loads(raw)
        self.assertEqual(mcp_payload["id"], "domain:concepts")
        self.assertEqual(mcp_payload["children"][0]["id"], "file:concepts/cache-law.md")

        with patch.object(store, "USER_MEMORY", self.root):
            error = mcp_server.memory_zoom("file:../secret.md")
        self.assertIn("Error zooming memory tree:", error)


if __name__ == "__main__":
    unittest.main()
