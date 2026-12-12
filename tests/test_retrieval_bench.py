"""Smoke-test the reusable retrieval bench harness on a small corpus."""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path


def _load_bench():
    path = Path(__file__).resolve().parent.parent / "scripts" / "retrieval_bench.py"
    spec = importlib.util.spec_from_file_location("retrieval_bench", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


class RetrievalBenchTests(unittest.TestCase):
    def test_small_corpus_reproduces_split_query_recall_gap(self) -> None:
        bench = _load_bench()
        with tempfile.TemporaryDirectory() as td:
            corpus = bench.generate_corpus(
                Path(td) / "memory", entries=30, exact_queries=2, split_queries=2
            )
            exact_hits, exact_lat = bench.run_exact_scan_baseline(corpus, limit=10)
            fixed_hits, fixed_lat = bench.run_fixed_pipeline(corpus, limit=10)
            exact = bench.evaluate(corpus, exact_hits, exact_lat, 10)
            fixed = bench.evaluate(corpus, fixed_hits, fixed_lat, 10)

        self.assertEqual(exact["recall_by_kind"]["split"], 0.0)
        self.assertEqual(fixed["recall_by_kind"]["split"], 1.0)
        self.assertEqual(fixed["recall_at_limit"], 1.0)


if __name__ == "__main__":
    unittest.main()
