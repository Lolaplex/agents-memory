"""Rejected-value gate regression tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents_memory import store
from agents_memory.ingest_common import append_staging_bullets


class RejectedValueGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.user = self.root / "user"
        self.repo = self.root / "repo"
        self.user.mkdir(parents=True)
        self.repo.mkdir(parents=True)
        self.projects_md = self.user / "PROJECTS.md"
        self.projects_md.write_text(
            "# Projects\n\n"
            "| slug | path | role | stack | status |\n"
            "|------|------|------|-------|--------|\n"
            f"| demo | `{self.repo}` | test | py | active |\n",
            encoding="utf-8",
        )
        self.patches = [
            patch.object(store, "USER_MEMORY", self.user),
            patch.object(store, "PROJECTS_MD", self.projects_md),
            patch.object(store, "ORPHANS", self.user / "orphans"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def seed_user_rejection(self, text: str = "Use cloud vector DBs.") -> Path:
        path = self.user / "notes" / "rejected" / "architecture" / "cloud-vector-dbs.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# Cloud vector DBs\n\n- {text}\n", encoding="utf-8")
        return path

    def test_exact_rejected_value_refused_and_cites_note(self) -> None:
        rejected = self.seed_user_rejection()
        with self.assertRaises(ValueError) as ctx:
            store.add_memory(
                "Use cloud vector DBs.",
                kind="note",
                name="architecture",
                collection="architecture",
                auto_sync=False,
            )
        msg = str(ctx.exception)
        self.assertIn("already exists in rejected memory", msg)
        self.assertIn("user/notes/rejected/architecture/cloud-vector-dbs.md:", msg)
        self.assertIn(str(rejected.name), msg)

    def test_normalized_case_whitespace_punctuation_refused(self) -> None:
        self.seed_user_rejection("Use cloud vector DBs!")
        with self.assertRaises(ValueError):
            store.add_memory(
                "use   CLOUD vector-dbs",
                kind="note",
                name="architecture",
                collection="architecture",
                auto_sync=False,
            )

    def test_non_matching_write_allowed(self) -> None:
        self.seed_user_rejection()
        loc = store.add_memory(
            "Use local vector caches only.",
            kind="note",
            name="architecture",
            collection="architecture",
            auto_sync=False,
        )
        self.assertTrue(store.resolve_memory_path(loc).is_file())

    def test_force_true_is_explicit_override(self) -> None:
        self.seed_user_rejection()
        loc = store.add_memory(
            "Use cloud vector DBs.",
            kind="note",
            name="architecture",
            collection="architecture",
            auto_sync=False,
            force=True,
        )
        self.assertIn("Use cloud vector DBs.", store.read_memory_file(loc))

    def test_project_rejection_is_project_local(self) -> None:
        project_file = (
            self.repo / ".agents" / "memory" / "notes" / "rejected" / "feature" / "cloud.md"
        )
        project_file.parent.mkdir(parents=True, exist_ok=True)
        project_file.write_text("# Cloud\n\n- Use cloud vector DBs.\n", encoding="utf-8")

        # User-plane memory may still carry the same legitimate fact.
        loc = store.add_memory(
            "Use cloud vector DBs.",
            kind="note",
            name="architecture",
            collection="architecture",
            auto_sync=False,
        )
        self.assertTrue(str(loc).startswith("user/"))

        # The same fact is refused only when targeting the rejecting project plane.
        with self.assertRaises(ValueError):
            store.add_memory("Use cloud vector DBs.", project="demo", auto_sync=False)

    def test_distill_batch_reports_rejected_error_and_keeps_staging(self) -> None:
        self.seed_user_rejection()
        staging = self.user / "staging" / "captured.md"
        staging.parent.mkdir(parents=True, exist_ok=True)
        staging.write_text("# Staging\n\n- Use cloud vector DBs.\n", encoding="utf-8")
        res = store.distill_batch(
            [
                {
                    "bullet": "Use cloud vector DBs.",
                    "kind": "note",
                    "name": "architecture",
                    "collection": "architecture",
                    "source_path": "user/staging/captured.md",
                }
            ],
            auto_sync=False,
        )
        self.assertEqual(res["promoted"], 0)
        self.assertTrue(res["errors"])
        self.assertIn("rejected memory", res["errors"][0])
        self.assertIn("Use cloud vector DBs.", staging.read_text(encoding="utf-8"))

    def test_ingest_staging_extraction_fails_loudly(self) -> None:
        self.seed_user_rejection()
        with self.assertRaises(ValueError) as ctx:
            append_staging_bullets("chat-test", "Chat Test", ["Use cloud vector DBs."], force=False)
        self.assertIn("rejected memory", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
