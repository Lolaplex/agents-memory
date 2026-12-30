"""Runner coverage for versioned ABI conformance fixtures."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents_memory.abi_check import default_fixture_dir, run_fixture_dir


class AbiConformanceTests(unittest.TestCase):
    def test_reference_fixture_suite_is_green(self):
        report = run_fixture_dir(default_fixture_dir())
        self.assertTrue(report["ok"], report.get("failures"))
        self.assertGreaterEqual(report["passed"], 10)
        self.assertEqual(report["failed"], 0)

    def test_provenance_emission_and_pin_preservation(self):
        from agents_memory import store
        from agents_memory.ingest_common import write_entity_card

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            host = base / "host"
            user_dir = host / "users" / "u_abi"
            mem = user_dir / "memory"
            mem.mkdir(parents=True, exist_ok=True)
            env = {
                "AGENTS_HOST_DIR": str(host),
                "AGENTS_WORKSPACE": "",
                "AGENTS_USER": "u_abi",
                "AGENTS_USER_DIR": str(user_dir),
                "AGENTS_MEMORY_PATH": str(mem),
            }
            with patch.dict(os.environ, env, clear=False):
                store.write_memory_file(
                    "user/notes/provenance.md",
                    "---\ntitle: Provenance\n---\n\n# Provenance\n",
                    auto_sync=False,
                )
                created = (mem / "notes" / "provenance.md").read_text(encoding="utf-8")
                self.assertIn("provenance: agent", created)

                pinned = (
                    "---\ntitle: Pinned\nprovenance: human\npin_kind: correction\n"
                    "checked_at: 2026-01-02\n---\n\n# Pinned\n"
                )
                (mem / "notes" / "pinned.md").write_text(pinned, encoding="utf-8")
                store.write_memory_file("user/notes/pinned.md", pinned, auto_sync=False)
                self.assertEqual((mem / "notes" / "pinned.md").read_text(encoding="utf-8"), pinned)

                rewritten_without_pins = "---\ntitle: Pinned\n---\n\n# Pinned\n\nUpdated body.\n"
                store.write_memory_file(
                    "user/notes/pinned.md", rewritten_without_pins, auto_sync=False
                )
                rewritten = (mem / "notes" / "pinned.md").read_text(encoding="utf-8")
                self.assertIn("provenance: human", rewritten)
                self.assertIn("pin_kind: correction", rewritten)
                self.assertIn("checked_at: 2026-01-02", rewritten)
                self.assertIn("Updated body.", rewritten)

                card = write_entity_card({"id": "chat-test", "label": "Chat Test", "kind": "test"}, [], 0)
                self.assertIn("provenance: import", card.read_text(encoding="utf-8"))

    def test_cli_abi_check(self):
        proc = subprocess.run(
            [sys.executable, "-m", "agents_memory", "abi-check"],
            cwd=Path(__file__).resolve().parent.parent,
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn('"ok": true', proc.stdout)
        self.assertIn('"passed": 10', proc.stdout)


if __name__ == "__main__":
    unittest.main()
