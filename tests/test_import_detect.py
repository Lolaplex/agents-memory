"""Read-only universal import-source discovery tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agents_memory import mcp_server
from agents_memory.import_detect import detect_import_sources


class ImportDetectTests(unittest.TestCase):
    def test_detects_cursor_claude_antigravity_and_chatgpt_export(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            fixtures = {
                "cursor": (
                    home
                    / ".config"
                    / "Cursor"
                    / "User"
                    / "workspaceStorage"
                    / "workspace-one"
                    / "state.vscdb",
                    b"cursor-bytes",
                ),
                "claude_code": (
                    home / ".claude" / "projects" / "p" / "chat.jsonl",
                    b"claude-bytes",
                ),
                "antigravity": (
                    home
                    / ".gemini"
                    / "antigravity"
                    / "brain"
                    / "conversation-one"
                    / ".system_generated"
                    / "logs"
                    / "transcript.jsonl",
                    b"antigravity-bytes",
                ),
                "chatgpt_export": (
                    home / "Downloads" / "chatgpt-export" / "conversations.json",
                    b"chatgpt-bytes",
                ),
            }
            for path, payload in fixtures.values():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload)

            rows = detect_import_sources(home_dir=home)
            by_source = {row["source"]: row for row in rows}

            for source, (path, payload) in fixtures.items():
                row = by_source[source]
                self.assertTrue(row["available"], source)
                self.assertEqual(row["item_count"], 1, source)
                self.assertEqual(row["total_bytes"], len(payload), source)
                self.assertEqual(row["estimated_chats"], 1, source)
                self.assertEqual(row["sample_files"], [str(path)], source)
                self.assertTrue(
                    {
                        "source",
                        "label",
                        "available",
                        "path",
                        "item_count",
                        "total_bytes",
                        "estimated_chats",
                        "sample_files",
                    }.issubset(row.keys())
                )

            self.assertFalse(by_source["vscode"]["available"])
            self.assertFalse(by_source["codex"]["available"])

    def test_empty_home_returns_unavailable_rows_without_crashing(self):
        with tempfile.TemporaryDirectory() as td:
            rows = detect_import_sources(home_dir=Path(td))
        self.assertEqual(
            [row["source"] for row in rows],
            ["cursor", "claude_code", "antigravity", "vscode", "codex", "chatgpt_export"],
        )
        for row in rows:
            self.assertFalse(row["available"])
            self.assertEqual(row["item_count"], 0)
            self.assertEqual(row["total_bytes"], 0)
            self.assertEqual(row["estimated_chats"], 0)
            self.assertEqual(row["sample_files"], [])

    def test_cli_and_mcp_detect_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            transcript = home / ".claude" / "projects" / "p" / "chat.jsonl"
            transcript.parent.mkdir(parents=True, exist_ok=True)
            transcript.write_bytes(b"cli-mcp")
            extra = base / "exports"
            export = extra / "nested" / "conversations.json"
            export.parent.mkdir(parents=True, exist_ok=True)
            export.write_bytes(b"export")

            env = dict(os.environ)
            env["PYTHONPATH"] = str(SRC)
            env["AGENTS_NO_UPDATE_CHECK"] = "1"
            env["AGENTS_HOST_DIR"] = str(base / "host")
            env["AGENTS_WORKSPACE"] = "testing"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "agents_memory",
                    "ingest",
                    "detect",
                    "--json",
                    "--home-dir",
                    str(home),
                    "--extra-root",
                    str(extra),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse((base / "host").exists())
            cli_rows = json.loads(proc.stdout)
            cli_by_source = {row["source"]: row for row in cli_rows}
            self.assertTrue(cli_by_source["claude_code"]["available"])
            self.assertEqual(cli_by_source["claude_code"]["item_count"], 1)
            self.assertTrue(cli_by_source["chatgpt_export"]["available"])
            self.assertEqual(cli_by_source["chatgpt_export"]["sample_files"], [str(export)])

            self.assertIn("detect_import_sources", getattr(mcp_server.mcp, "_tools", {}))
            mcp_rows = json.loads(
                mcp_server.detect_import_sources(
                    home_dir=str(home), extra_roots=[str(extra)]
                )
            )
            mcp_by_source = {row["source"]: row for row in mcp_rows}
            self.assertTrue(mcp_by_source["claude_code"]["available"])
            self.assertTrue(mcp_by_source["chatgpt_export"]["available"])
            self.assertEqual(mcp_by_source["chatgpt_export"]["total_bytes"], len(b"export"))


if __name__ == "__main__":
    unittest.main()
