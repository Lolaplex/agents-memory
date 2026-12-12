#!/usr/bin/env python3
"""Reproducible retrieval bench for agents-memory.

Builds a deterministic synthetic markdown corpus (default: 320 files), plants
exact-line and split-line queries, then compares the pre-fix cold-index exact
scan with the live ``store.search_memory`` pipeline. The exact-scan baseline is
implemented here so the before/after comparison remains available after the
retrieval pipeline changes again (including a future vector lane).

Usage from a checkout:

    PYTHONPATH=src python scripts/retrieval_bench.py
    PYTHONPATH=src python scripts/retrieval_bench.py --entries 320 --limit 20
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agents_memory import index, store  # noqa: E402


@dataclass(frozen=True)
class PlantedQuery:
    query: str
    relevant_file: str
    kind: str


@dataclass(frozen=True)
class Corpus:
    root: Path
    files: list[Path]
    queries: list[PlantedQuery]


def generate_corpus(
    root: Path,
    entries: int = 320,
    exact_queries: int = 15,
    split_queries: int = 15,
) -> Corpus:
    """Create a deterministic few-hundred-entry markdown corpus.

    Every file contains the common term ``retrieval``. Exact probes put the
    complete query on one line; split probes separate the common term and the
    rare probe token across different lines. That separation is the cold-index
    failure mode this bench measures.
    """
    planted = exact_queries + split_queries
    if entries < planted:
        raise ValueError("entries must cover all planted queries")
    root.mkdir(parents=True, exist_ok=True)
    notes = root / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    (root / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")

    files: list[Path] = []
    queries: list[PlantedQuery] = []
    for i in range(entries):
        path = notes / f"entry-{i:03d}.md"
        rel_id = f"user/notes/{path.name}"
        lines = [
            f"# Synthetic entry {i:03d}",
            "",
            f"- retrieval filler fact {i % 11} about ordinary agent memory.",
            f"- noise token group{i % 7} line {i % 5}.",
        ]
        if i < exact_queries:
            query = f"retrieval exactprobe{i:02d}"
            lines.append(f"- {query} is the planted exact-line answer.")
            queries.append(PlantedQuery(query, rel_id, "exact"))
        elif i < planted:
            probe = i - exact_queries
            query = f"retrieval splitprobe{probe:02d}"
            lines.append("- retrieval carries only the common half of the query.")
            lines.append(f"- splitprobe{probe:02d} carries the rare second half.")
            queries.append(PlantedQuery(query, rel_id, "split"))
        else:
            lines.append(f"- additional deterministic filler {i:03d}.")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        files.append(path)
    return Corpus(root=root, files=files, queries=queries)


def _old_exact_hits(corpus: Corpus, query: str, limit: int) -> list[dict]:
    """The pre-fix cold-index lane: whole query verbatim on one line."""
    q = query.lower().strip()
    exact: list[dict] = []
    for path in corpus.files:
        per_file = 0
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line_no, line in enumerate(lines, 1):
            if not q or q not in line.lower():
                continue
            exact.append({
                "file": f"user/notes/{path.name}",
                "line": line_no,
                "text": line.strip(),
            })
            per_file += 1
            if per_file >= 2:
                break

    # Pre-merge shape of the old implementation: first hit per file, extras last.
    first: list[dict] = []
    extras: list[dict] = []
    seen: set[str] = set()
    for hit in exact:
        if hit["file"] in seen:
            extras.append(hit)
        else:
            seen.add(hit["file"])
            first.append(hit)
    return (first + extras)[: max(1, limit)]


def run_exact_scan_baseline(corpus: Corpus, limit: int = 20) -> tuple[dict[str, list[dict]], list[float]]:
    hits: dict[str, list[dict]] = {}
    latencies: list[float] = []
    for planted in corpus.queries:
        t0 = time.perf_counter()
        hits[planted.query] = _old_exact_hits(corpus, planted.query, limit)
        latencies.append((time.perf_counter() - t0) * 1000.0)
    return hits, latencies


def run_fixed_pipeline(corpus: Corpus, limit: int = 20) -> tuple[dict[str, list[dict]], list[float]]:
    """Run the live pipeline against the corpus with test-store overrides."""
    index_dir = corpus.root / ".index"
    fts = index_dir / "fts.sqlite"
    patches = [
        patch.object(store, "USER_MEMORY", corpus.root),
        patch.object(store, "PROJECTS_MD", corpus.root / "PROJECTS.md"),
        patch.object(index, "USER_MEMORY", corpus.root),
        patch.object(index, "INDEX_DIR", index_dir),
        patch.object(index, "FTS_DB", fts),
    ]
    for p in patches:
        p.start()
    hits: dict[str, list[dict]] = {}
    latencies: list[float] = []
    try:
        store.clear_memory_cache()
        for planted in corpus.queries:
            t0 = time.perf_counter()
            hits[planted.query] = store.search_memory(
                planted.query, limit=limit, include_stores=False
            )
            latencies.append((time.perf_counter() - t0) * 1000.0)
    finally:
        store.clear_memory_cache()
        for p in reversed(patches):
            p.stop()
    return hits, latencies


def evaluate(
    corpus: Corpus, hits_by_query: dict[str, list[dict]], latencies: list[float], limit: int
) -> dict:
    """Recall@k and MRR@k against the single planted relevant file per query."""
    ranks: dict[str, int | None] = {}
    per_kind: dict[str, list[bool]] = {"exact": [], "split": []}
    for planted in corpus.queries:
        files = [str(h.get("file", "")) for h in hits_by_query.get(planted.query, [])]
        try:
            rank = files.index(planted.relevant_file) + 1
        except ValueError:
            rank = None
        ranks[planted.query] = rank
        per_kind.setdefault(planted.kind, []).append(rank is not None and rank <= limit)

    found = [r for r in ranks.values() if r is not None and r <= limit]
    reciprocal = sum(1.0 / r for r in found)
    total = max(1, len(corpus.queries))
    by_kind = {
        kind: round(sum(vals) / max(1, len(vals)), 4)
        for kind, vals in sorted(per_kind.items())
    }
    return {
        "recall_at_limit": round(len(found) / total, 4),
        "mrr_at_limit": round(reciprocal / total, 4),
        "recall_by_kind": by_kind,
        "mean_latency_ms": round(statistics.fmean(latencies), 3) if latencies else 0.0,
        "median_latency_ms": round(statistics.median(latencies), 3) if latencies else 0.0,
        "queries": len(corpus.queries),
    }


def run_benchmark(
    entries: int = 320,
    exact_queries: int = 15,
    split_queries: int = 15,
    limit: int = 20,
) -> dict:
    """Generate the corpus and compare exact-scan baseline vs live pipeline."""
    with tempfile.TemporaryDirectory(prefix="agents-memory-bench-") as td:
        corpus = generate_corpus(
            Path(td) / "memory",
            entries=entries,
            exact_queries=exact_queries,
            split_queries=split_queries,
        )
        exact_hits, exact_lat = run_exact_scan_baseline(corpus, limit=limit)
        fixed_hits, fixed_lat = run_fixed_pipeline(corpus, limit=limit)
        return {
            "config": {
                "entries": entries,
                "exact_queries": exact_queries,
                "split_queries": split_queries,
                "limit": limit,
                "corpus_version": "deterministic-generation-v1",
            },
            "exact_scan_baseline": evaluate(corpus, exact_hits, exact_lat, limit),
            "fixed_pipeline": evaluate(corpus, fixed_hits, fixed_lat, limit),
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entries", type=int, default=320)
    parser.add_argument("--exact-queries", type=int, default=15)
    parser.add_argument("--split-queries", type=int, default=15)
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    result = run_benchmark(
        entries=args.entries,
        exact_queries=args.exact_queries,
        split_queries=args.split_queries,
        limit=args.limit,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
