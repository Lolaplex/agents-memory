"""Smoke tests for the #315 vector-lane quantitative probe harness."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import vector_probe  # noqa: E402


class RunProbeSmokeTests(unittest.TestCase):
    def test_run_probe_100_entries_shape_and_lane_ordering(self) -> None:
        out = vector_probe.run_probe(entries=100, limit=10)
        for key in (
            "lane_0_exact_baseline",
            "lane_1_live_fts5",
            "lane_2_fts5_plus_tfidf_rrf",
            "lane_3_fts5_tfidf_dense_rrf",
            "embeddings_sqlite_footprint",
        ):
            self.assertIn(key, out, key)
        l0 = out["lane_0_exact_baseline"]["recall_at_limit"]
        l1 = out["lane_1_live_fts5"]["recall_at_limit"]
        l2 = out["lane_2_fts5_plus_tfidf_rrf"]["recall_at_limit"]
        self.assertGreaterEqual(l2, l1)
        self.assertGreater(l1, l0)

    def test_lane3_unmeasured_without_embed_url(self) -> None:
        out = vector_probe.run_probe(entries=100, limit=10)
        lane3 = out["lane_3_fts5_tfidf_dense_rrf"]
        self.assertEqual(lane3.get("status"), "unmeasured")
        self.assertIn("reason", lane3)


class RrfFuseByFileTests(unittest.TestCase):
    def test_cross_lane_duplicate_file_outscores_single_lane_hit_at_same_rank(self) -> None:
        lane_a = [{"file": "x.md"}, {"file": "y.md"}]
        lane_b = [{"file": "y.md"}, {"file": "z.md"}]
        fused = vector_probe.rrf_fuse_by_file([lane_a, lane_b], limit=10)
        scores = {row["file"]: row["rrf"] for row in fused}
        # y sits at rank 1 in lane A and rank 0 in lane B: it must outscore
        # x, which sits at the BETTER rank 0 but in only one lane.
        self.assertGreater(scores["y.md"], scores["x.md"])
        self.assertEqual(fused[0]["file"], "y.md")

    def test_duplicate_file_within_one_lane_counts_once(self) -> None:
        lane = [{"file": "x.md"}, {"file": "x.md"}, {"file": "y.md"}]
        fused = vector_probe.rrf_fuse_by_file([lane], limit=10)
        scores = {row["file"]: row["rrf"] for row in fused}
        # x ranks 0 once (its duplicate must not double-count), y ranks 1.
        self.assertAlmostEqual(scores["x.md"], 1.0 / 60.0, places=5)
        self.assertAlmostEqual(scores["y.md"], 1.0 / 61.0, places=5)


if __name__ == "__main__":
    unittest.main()
