"""Unified cross-plane omnisearch contract tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents_memory import index, mcp_server, store
from agents_memory.omnisearch import omnisearch

ROOT = Path(__file__).resolve().parents[1]


class OmnisearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ws = self.root / "ws"
        self.memory = self.ws / "memory"
        self.traces = self.ws / "traces"
        self.docs = self.ws / "docs"
        for path in (self.memory / "notes", self.traces, self.docs / "stacks"):
            path.mkdir(parents=True, exist_ok=True)
        self.projects_md = self.memory / "PROJECTS.md"
        self.projects_md.write_text("# Projects\n", encoding="utf-8")
        (self.memory / "notes" / "omni.md").write_text(
            "# Omni Note\n\n## Omni Section\n- filler line\n- omnineedle memory token\n",
            encoding="utf-8",
        )
        event = {
            "type": "message",
            "session": "ses_omni",
            "event_id": "ev_omni",
            "ts": "2026-03-01T10:00:00Z",
            "metadata": {"role": "user", "content": "omnineedle trace token"},
        }
        (self.traces / "2026-03-01.jsonl").write_text(
            json.dumps(event) + "\n", encoding="utf-8"
        )
        (self.docs / "stacks" / "guide.md").write_text(
            "# Guide\n\n## Setup\n\nomnineedle docs token\n",
            encoding="utf-8",
        )
        self.index_dir = self.memory / ".index"
        self.fts = self.index_dir / "fts.sqlite"
        self.patches = [
            patch.object(store, "USER_MEMORY", self.memory),
            patch.object(store, "PROJECTS_MD", self.projects_md),
            patch.object(index, "USER_MEMORY", self.memory),
            patch.object(index, "PROJECTS_MD", self.projects_md),
            patch.object(index, "INDEX_DIR", self.index_dir),
            patch.object(index, "FTS_DB", self.fts),
            patch.dict(
                os.environ,
                {
                    "AGENTS_TRACES_DIR": str(self.traces),
                    "AGENTS_DOCS_PATH": str(self.docs),
                    "AGENTS_NO_UPDATE_CHECK": "1",
                },
                clear=False,
            ),
        ]
        for patcher in self.patches:
            patcher.start()
        store.clear_memory_cache()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def test_multi_plane_search_returns_fused_uniform_hits(self) -> None:
        result = omnisearch("omnineedle", limit=10)
        self.assertTrue(result["ok"])
        self.assertEqual(result["query"], "omnineedle")
        self.assertEqual(
            set(result["planes_searched"]), {"memory", "tree", "traces", "docs"}
        )
        planes = {hit["plane"] for hit in result["hits"]}
        self.assertEqual(planes, {"memory", "tree", "traces", "docs"})
        self.assertEqual(result["total"], len(result["hits"]))
        for hit in result["hits"]:
            self.assertEqual(
                set(hit), {"plane", "id", "title", "snippet", "score", "ref"}
            )
            self.assertTrue(hit["id"])
            self.assertTrue(hit["title"])
            self.assertTrue(hit["ref"])
            self.assertGreater(hit["score"], 0.0)
        scores = [hit["score"] for hit in result["hits"]]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_plane_filter_restricts_requested_planes(self) -> None:
        result = omnisearch("omnineedle", planes=["tree", "traces"], limit=10)
        self.assertEqual(result["planes_searched"], ["tree", "traces"])
        planes = {hit["plane"] for hit in result["hits"]}
        self.assertIn("tree", planes)
        self.assertIn("traces", planes)
        self.assertNotIn("memory", planes)
        self.assertNotIn("docs", planes)

    def test_empty_query_and_missing_optional_planes_are_clean(self) -> None:
        empty = omnisearch("   ")
        self.assertEqual(
            empty,
            {"ok": True, "query": "", "planes_searched": [], "total": 0, "hits": []},
        )

        sparse_ws = self.root / "sparse-ws"
        sparse_memory = sparse_ws / "memory"
        sparse_memory.mkdir(parents=True)
        (sparse_memory / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
        with (
            patch.object(store, "USER_MEMORY", sparse_memory),
            patch.object(store, "PROJECTS_MD", sparse_memory / "PROJECTS.md"),
            patch.object(index, "USER_MEMORY", sparse_memory),
            patch.object(index, "PROJECTS_MD", sparse_memory / "PROJECTS.md"),
            patch.dict(os.environ, {"AGENTS_TRACES_DIR": "", "AGENTS_DOCS_PATH": ""}),
        ):
            result = omnisearch("omnineedle", limit=10)
        self.assertTrue(result["ok"])
        self.assertIn("memory", result["planes_searched"])
        self.assertIn("tree", result["planes_searched"])
        self.assertNotIn("traces", result["planes_searched"])
        self.assertNotIn("docs", result["planes_searched"])
        self.assertEqual(result["hits"], [])

    def test_cli_json_and_mcp_end_to_end(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        env["AGENTS_MEMORY_DIR"] = str(self.memory)
        env["AGENTS_HOST_DIR"] = str(self.ws)
        env["AGENTS_NO_UPDATE_CHECK"] = "1"
        for key in (
            "AGENTS_WORKSPACE",
            "AGENTS_WORKSPACE_ROOT",
            "AGENTS_USER",
            "AGENTS_USER_DIR",
            "AGENTS_MEMORY_PATH",
        ):
            env.pop(key, None)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "agents_memory",
                "omnisearch",
                "omnineedle",
                "--json",
                "--limit",
                "10",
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
        self.assertTrue(payload["ok"])
        self.assertEqual(
            set(payload["planes_searched"]), {"memory", "tree", "traces", "docs"}
        )
        self.assertIn("memory", {hit["plane"] for hit in payload["hits"]})

        raw = mcp_server.omnisearch("omnineedle", limit=10)
        mcp_payload = json.loads(raw)
        self.assertTrue(mcp_payload["ok"])
        self.assertIn("traces", mcp_payload["planes_searched"])
        self.assertIn("docs", mcp_payload["planes_searched"])
        self.assertIn("traces", {hit["plane"] for hit in mcp_payload["hits"]})


if __name__ == "__main__":
    unittest.main()
