"""Retrieval hygiene: cold indexes, ranked-lane quality, and bounded project context."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents_memory import store


class ColdIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.user = self.root / "user"
        self.user.mkdir()
        self.projects_md = self.user / "PROJECTS.md"
        self.projects_md.write_text("# Projects\n", encoding="utf-8")
        self.index_dir = self.user / ".index"
        self.fts = self.index_dir / "search.sqlite"
        self.patches = [
            patch.object(store, "USER_MEMORY", self.user),
            patch.object(store, "PROJECTS_MD", self.projects_md),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(self._stop_patches)
        store.clear_memory_cache()
        self.addCleanup(store.clear_memory_cache)

    def _stop_patches(self) -> None:
        for p in reversed(self.patches):
            p.stop()

    def test_cold_index_builds_on_demand_and_finds_split_terms(self) -> None:
        notes = self.user / "notes"
        notes.mkdir()
        (notes / "split.md").write_text(
            "# Split\n\nalpha-cold-token appears here.\nbeta-cold-token appears later.\n",
            encoding="utf-8",
        )
        self.assertFalse(self.fts.exists())

        hits = store.search_memory("alpha-cold-token beta-cold-token")

        self.assertTrue(self.fts.with_name("search.sqlite").is_file())
        self.assertIn("user/notes/split.md", {h["file"] for h in hits})

    def test_corrupt_index_is_rebuilt_from_markdown(self) -> None:
        notes = self.user / "notes"
        notes.mkdir()
        (notes / "recover.md").write_text(
            "# Recover\n\ncorruptalpha-token first\ncorruptbeta-token second\n",
            encoding="utf-8",
        )
        self.index_dir.mkdir(parents=True)
        self.fts.write_bytes(b"not a sqlite database")

        hits = store.search_memory("corruptalpha-token corruptbeta-token")

        self.assertIn("user/notes/recover.md", {h["file"] for h in hits})

    def test_project_memory_cold_index_finds_split_terms(self) -> None:
        repo = self.root / "repo"
        mem = repo / ".agents" / "memory"
        mem.mkdir(parents=True)
        (mem / "decision.md").write_text(
            "# Decision\n\nprojectalpha-token first\nprojectbeta-token second\n",
            encoding="utf-8",
        )
        self.projects_md.write_text(
            "# Projects\n\n"
            "| slug | path | role | stack | status |\n"
            "|------|------|------|-------|--------|\n"
            f"| demo | `{repo}` | test | py | active |\n",
            encoding="utf-8",
        )
        store.clear_memory_cache()

        hits = store.search_memory(
            "projectalpha-token projectbeta-token", project="demo", scope="project"
        )

        self.assertIn("project/demo/decision.md", {h["file"] for h in hits})

    def test_stale_index_rebuilds_after_external_edit(self) -> None:
        notes = self.user / "notes"
        notes.mkdir()
        target = notes / "fresh.md"
        target.write_text("# Fresh\n\ninitial text\n", encoding="utf-8")
        store.search_memory("fill the index")
        target.write_text(
            "# Fresh\n\nstalealpha-token first\nstalebeta-token second\n",
            encoding="utf-8",
        )
        stat = target.stat()
        os.utime(target, (stat.st_atime, stat.st_mtime + 5))
        store.clear_memory_cache()

        hits = store.search_memory("stalealpha-token stalebeta-token")

        self.assertIn("user/notes/fresh.md", {h["file"] for h in hits})

    def test_fts_hits_carry_snippet_and_rank(self) -> None:
        notes = self.user / "notes"
        notes.mkdir()
        (notes / "quality.md").write_text(
            "# Quality\n\nsnipalpha-token first line\nsnipbeta-token second line\n",
            encoding="utf-8",
        )
        hits = store.search_memory("snipalpha-token snipbeta-token")
        hit = next(h for h in hits if h["file"] == "user/notes/quality.md")
        self.assertIn("snippet", hit)
        self.assertIn("snipalpha-token", hit["snippet"])
        self.assertIn("rank", hit)

    def test_a_short_word_is_not_found_inside_other_words(self) -> None:
        notes = self.user / "notes"
        notes.mkdir()
        (notes / "a.md").write_text("# History\n\nThis machine was the third one in a while.\n", encoding="utf-8")
        (notes / "b.md").write_text("# Greeting\n\nThe bot says hi in the morning.\n", encoding="utf-8")
        self.assertEqual([h["file"] for h in store.search_memory("hi")], ["user/notes/b.md"])

    def test_the_index_of_older_versions_goes_away(self) -> None:
        # It held the text of every note, also of deleted ones.
        self.index_dir.mkdir(parents=True)
        for name in ("fts.sqlite", "fts.sqlite-wal"):
            (self.index_dir / name).write_bytes(b"old")
        store.search_memory("anything")
        self.assertEqual(list(self.index_dir.glob("fts.*")), [])

    def test_recency_is_the_tie_break_as_tie_break(self) -> None:
        notes = self.user / "notes"
        notes.mkdir()
        old = notes / "old.md"
        new = notes / "new.md"
        body = "# Tie\n\nrecency-tie-token identical body\n"
        old.write_text(body, encoding="utf-8")
        new.write_text(body, encoding="utf-8")
        os.utime(old, (1_700_000_000, 1_700_000_000))
        os.utime(new, (1_700_000_100, 1_700_000_100))
        store.search_memory("fill the index")

        hits = store.search_memory("recency-tie-token")

        self.assertGreaterEqual(len(hits), 2)
        self.assertEqual(hits[0]["file"], "user/notes/new.md")
        self.assertGreater(hits[0]["score"] + 1, hits[1]["score"])


class ProjectMemoryBudgetTests(unittest.TestCase):
    def test_budget_omits_whole_sections_and_reports_them(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            user = root / "user"
            repo = root / "repo"
            mem = repo / ".agents" / "memory"
            mem.mkdir(parents=True)
            user.mkdir()
            projects_md = user / "PROJECTS.md"
            projects_md.write_text(
                "# Projects\n\n"
                "| slug | path | role | stack | status |\n"
                "|------|------|------|-------|--------|\n"
                f"| demo | `{repo}` | test | py | active |\n",
                encoding="utf-8",
            )
            (mem / "small.md").write_text("# Small\n\nshort fact\n", encoding="utf-8")
            (mem / "big.md").write_text(
                "# Big\n\n" + ("very long project memory line\n" * 100),
                encoding="utf-8",
            )
            patches = [
                patch.object(store, "USER_MEMORY", user),
                patch.object(store, "PROJECTS_MD", projects_md),
            ]
            for p in patches:
                p.start()
            try:
                out = store.get_project_memories("demo", max_tokens=300)
            finally:
                for p in reversed(patches):
                    p.stop()

        self.assertIn("## Elided memory sections", out)
        self.assertIn("project/demo/big.md", out)
        self.assertNotIn("\n## project/demo/big.md\n", out)
        self.assertNotIn("very long project memory line", out)


if __name__ == "__main__":
    unittest.main()
