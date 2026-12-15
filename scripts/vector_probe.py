#!/usr/bin/env python3
"""Quantitative retrieval & vector-lane probe for agents-memory (board klanker#315).

Measures retrieval quality (Recall@k, MRR@k) and latency across five realistic
memory-search query classes over a deterministic 350-entry markdown corpus:

1. ``exact``        — verbatim multi-word phrase on one line
2. ``split``        — query terms separated across lines/sections in one file
3. ``morphology``   — inflections, German/English compounds, hyphenation drift
4. ``paraphrase``   — conceptual match with near-zero shared lexical stems
5. ``cross_lingual``— German query for English note (or vice versa)

Compares:
- Lane 0: Pre-Wave-1 exact line-scan baseline
- Lane 1: Live FTS5 pipeline (``agents_memory.store.search_memory``)
- Lane 2: Live FTS5 + stdlib word/char-ngram TF-IDF cosine fused via RRF (k=60)
- Lane 3: Dense vector lane (optional pluggable local OpenAI-compatible endpoint
          via ``--embed-url`` + ``--embed-model``, or ``fastembed`` if installed;
          otherwise honestly reported as ``unmeasured`` — never fabricated)

Also benchmarks the plane-local ``embeddings.sqlite`` float32 BLOB storage
footprint and brute-force cosine scan latency (stdlib ``array('f')`` and
``numpy`` when available) at 350, 1000, and 5000 documents.

Usage:
    PYTHONPATH=src python scripts/vector_probe.py
    PYTHONPATH=src python scripts/vector_probe.py --embed-url http://127.0.0.1:1234/v1/embeddings --embed-model text-embedding-nomic-embed-text-v1.5
"""
from __future__ import annotations

import argparse
import array
import json
import math
import os
import re
import sqlite3
import statistics
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agents_memory import index, store  # noqa: E402

_RRF_K = 60
_WORD_RE = re.compile(r"[a-z0-9äöüß]+", re.IGNORECASE)


@dataclass(frozen=True)
class ProbeCase:
    query: str
    relevant_file: str
    kind: str


@dataclass(frozen=True)
class ProbeCorpus:
    root: Path
    files: list[Path]
    doc_texts: dict[str, str]
    cases: list[ProbeCase]


# Generic engineering & personal-preference scenarios across the 5 failure modes.
# Zero personal data or host-specific paths; deterministic across platforms.
_MORPHOLOGY_PAIRS: list[tuple[str, str, str]] = [
    ("morph-01", "Container memory budget enforces strict Speicher-Limit caps at 512 MiB.", "speicherlimit container budget"),
    ("morph-02", "Authentication middleware validates Ed25519 challenge nonces before stream attach.", "authentifizieren ed25519 nonce"),
    ("morph-03", "Database compaction horizon stays zero under bounded full-history replication.", "kompaktierung datenbank horizon"),
    ("morph-04", "Re-indexing incremental markdown snapshots runs lazily on cache misses.", "neuindexierung markdown cache"),
    ("morph-05", "Workspace membership revocation tears down live SSE channels immediately.", "mitgliedschaft widerruf sse"),
    ("morph-06", "Encrypted secret vaults stay host-local inside the never-sync boundary.", "verschluesselte secrets hostlokal"),
    ("morph-07", "Background scheduler executes one-shot reminders strictly on the owning hub.", "zeitplan ausfuehrung einmalig"),
    ("morph-08", "SQLite WAL checkpointing serializes concurrent multi-thread store bootstraps.", "sqlite wal parallelitaet"),
    ("morph-09", "Redaction tombstones carry HMAC fingerprints keyed by fleet-shared generations.", "schwaerzung tombstones hmac"),
    ("morph-10", "Subprocess sandboxes strip infrastructure credentials before launching agent turns.", "sandbox umgebungsvariablen strippen"),
    ("morph-11", "Hybrid logical clocks clamp remote drift to sixty seconds against wall time.", "uhrzeit drift begrenzung hlc"),
    ("morph-12", "Directory junctions and NTFS reparse points are pruned during recursive walks.", "verzeichnis junction reparse"),
    ("morph-13", "Reciprocal rank fusion blends ranked lists without score calibration.", "rangfusion bewertungslisten"),
    ("morph-14", "Content-addressed blob caches evict oldest-mtime objects once over one GiB.", "blobcache verdraengung groesse"),
    ("morph-15", "Approval mirroring binds each granted tool invocation to its exact argument hash.", "genehmigung spiegelung argumenthash"),
]

_PARAPHRASE_PAIRS: list[tuple[str, str, str]] = [
    ("para-01", "OOM killer terminated worker pod after RSS crossed 512 MiB ceiling.", "why did the background container crash from running out of RAM"),
    ("para-02", "Privacy policy forbids shipping private notes to third-party cloud APIs.", "how do we prevent personal facts from leaving the local machine"),
    ("para-03", "Pull requests target dev exclusively and use squash merges with changelog entries.", "what git workflow rules apply when landing feature branches"),
    ("para-04", "Raw SQLite database files never travel over file sync; only op-log deltas replicate.", "why are db binaries excluded from folder synchronization"),
    ("para-05", "When a member laptop is unreachable, shared-room turns refuse loudly with 503 instead of dropping personal context.", "what happens if a participant device goes offline during a team chat"),
    ("para-06", "Prefer Python standard library primitives over heavy frameworks and keep edits minimal.", "coding philosophy regarding external dependencies and bloat"),
    ("para-07", "Compromised signing keys propagate a cutoff ord tombstone so newer frames fail verification fleet-wide.", "how to invalidate a stolen device identity across all nodes"),
    ("para-08", "Derived search caches live inside the same plane directory as their source markdown and are disposable.", "where are FTS indexes stored and can they be safely deleted"),
    ("para-09", "A failing test proving the defect must run before applying the fix and verify sensitivity.", "engineering discipline for confirming bug patches actually catch regressions"),
    ("para-10", "Large binary attachments stay outside the op-log and stream on demand by SHA-256 digest.", "how are screenshots and big files moved between paired machines"),
    ("para-11", "Ambient room chatter buffers quietly until the bot handle is explicitly addressed inline.", "when should the chat assistant stay silent versus reply in group channels"),
    ("para-12", "External webhook tokens are scrubbed and replaced with placeholder markers before hitting disk.", "safeguard stopping API keys from leaking into saved notes"),
    ("para-13", "Older unkeyed SHA-256 redaction records remain replayable alongside new keyed HMAC generations.", "backward compatibility strategy during tombstone key rollout"),
    ("para-14", "Every workspace receives a random hex identifier on bootstrap to prevent name collisions during pairing.", "how newly initialized nodes avoid clashing on default project names"),
    ("para-15", "Read-only pane previews should render without appending synthetic transactions to the audit log.", "separating view rendering from durable history writes"),
    ("para-16", "Stale projection copies lose ties to canonical source markdown at the deduplication choke point.", "conflict resolution rule between synced mirrors and original authored files"),
    ("para-17", "Each scheduled routine claims a minute stamp atomically so overlapping ticks never fire twice.", "duplicate execution guard for periodic background jobs"),
    ("para-18", "Browser automation defaults to headless Chromium over CDP without Node or Playwright overhead.", "preferred approach for scraping web pages and inspecting frontend layout"),
    ("para-19", "Rejected design notes freeze after creation so later tool calls cannot silently rewrite history.", "immutability policy for declined architecture proposals"),
    ("para-20", "Session leases expire after forty-five seconds so a crashed laptop never permanently deadlocks chat.", "recovery mechanism when an active turn host disconnects mid-reply"),
]

_CROSS_LINGUAL_PAIRS: list[tuple[str, str, str]] = [
    ("xling-01", "Redact bearer credentials and authorization headers before persisting diagnostic traces.", "keine passwoerter oder zugaenge im protokoll speichern"),
    ("xling-02", "Keep repository visibility private by default unless the maintainer explicitly asks to publish.", "projekte immer privat lassen niemals oeffentlich machen"),
    ("xling-03", "Every device mints an Ed25519 keypair under the host keys directory that never replicates.", "schluesselpaar pro geraet lokal erzeugen ohne synchronisierung"),
    ("xling-04", "Owner-fired one-shot alerts replicate as data rows so every phone and desktop displays them once.", "einmalige benachrichtigung auf dem server ausloesen und ueberall anzeigen"),
    ("xling-05", "Personal preferences follow the human across all their machines without leaking into team rooms.", "persoenliche einstellungen ueber geraete synchronisieren ohne fremde einsicht"),
    ("xling-06", "Alle neuen Konfigurationen muessen unter .devin liegen, nicht in Legacy-Verzeichnissen.", "where should new cli configuration and skills folders be created"),
    ("xling-07", "Niemals ohne explizite Freigabe force-pushen oder Datenbanktabellen loeschen.", "destructive operations requiring explicit user confirmation first"),
    ("xling-08", "Bei unbekannten Attributen im Sync wird der Ack zurueckgehalten bis Schema-Updates landen.", "how schema skew heals automatically through withheld acknowledgements"),
    ("xling-09", "Antworten kurz und direkt ohne Floskeln, zuerst die konkrete Entscheidung.", "communication style preference concise answer first no filler"),
    ("xling-10", "Vektor-Embeddings sind ableitbare Caches und gehoeren niemals in das Op-Log.", "should dense semantic vectors travel inside the replicated store log"),
    ("xling-11", "CalDAV calendar projection exposes events and tasks while preserving unmapped iCalendar properties.", "kalender termine ueber caldav einbinden ohne felder zu verlieren"),
    ("xling-12", "Signed frames bind workspace scope into the preimage to block cross-workspace replay.", "signierte nachrichten gegen wiederholung in anderen arbeitsbereichen schuetzen"),
    ("xling-13", "Token-Budget schneidet Projekt-Memory nur an ganzen Datei-Grenzen ab, nie mitten im Abschnitt.", "project memory truncation avoids slicing markdown sections mid-file"),
    ("xling-14", "Standalone IDE sessions fall back to host owner while container turns stay strictly planeless.", "unterschied zwischen lokalem editor und isoliertem container beim benutzerspeicher"),
    ("xling-15", "Die HLC-Uhr nutzt dreizehnstellige Millisekunden damit neue Eintraege lexikographisch gewinnen.", "lexicographic timestamp ordering rule for distributed clock keys"),
]


def build_corpus(root: Path, total_entries: int = 350) -> ProbeCorpus:
    """Create a realistic 350-entry markdown corpus covering all 5 query classes."""
    root.mkdir(parents=True, exist_ok=True)
    notes = root / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    (root / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")

    files: list[Path] = []
    doc_texts: dict[str, str] = {}
    cases: list[ProbeCase] = []

    def _add(stem: str, title: str, body_lines: list[str]) -> str:
        path = notes / f"{stem}.md"
        text = f"# {title}\n\n" + "\n".join(body_lines) + "\n"
        path.write_text(text, encoding="utf-8")
        fid = f"user/notes/{path.name}"
        files.append(path)
        doc_texts[fid] = text
        return fid

    # 1. Exact phrase probes (15)
    for i in range(15):
        phrase = f"architecture invariant exactkey{i:02d}"
        fid = _add(
            f"exact-{i:02d}",
            f"Exact note {i:02d}",
            [
                f"- Operational baseline entry {i:02d} in distributed workspace sync.",
                f"- Recorded rule: {phrase} must hold across restarts.",
                "- Filler detail covering routine telemetry and build hygiene.",
            ],
        )
        cases.append(ProbeCase(phrase, fid, "exact"))

    # 2. Split-line probes (15)
    for i in range(15):
        token = f"splitanchor{i:02d}"
        fid = _add(
            f"split-{i:02d}",
            f"Split note {i:02d}",
            [
                "- Distributed replication subsystem audit note.",
                "- Section A discusses operational architecture invariants under load.",
                "",
                "## Follow-up",
                f"- Section B records {token} as the verification marker.",
            ],
        )
        cases.append(ProbeCase(f"architecture {token}", fid, "split"))

    # 3. Morphology / compound probes (15)
    for stem, body, query in _MORPHOLOGY_PAIRS:
        fid = _add(stem, f"Note {stem}", [f"- {body}", "- Category: system behavior note."])
        cases.append(ProbeCase(query, fid, "morphology"))

    # 4. Paraphrase / semantic probes (20)
    for stem, body, query in _PARAPHRASE_PAIRS:
        fid = _add(stem, f"Note {stem}", [f"- {body}", "- Recorded during architecture review."])
        cases.append(ProbeCase(query, fid, "paraphrase"))

    # 5. Cross-lingual DE<->EN probes (15)
    for stem, body, query in _CROSS_LINGUAL_PAIRS:
        fid = _add(stem, f"Note {stem}", [f"- {body}", "- Durable team guideline."])
        cases.append(ProbeCase(query, fid, "cross_lingual"))

    # Distractor notes to reach realistic ~350-entry corpus scale with shared vocabulary
    topics = (
        "sync worker retry loop and backoff interval",
        "sqlite WAL checkpointing and lock contention",
        "workspace policy validation and share invites",
        "markdown frontmatter parsing and snippet ranking",
        "container isolation and environment scrubbing",
        "schedule ticker locking and notification delivery",
        "pairing nonce verification and key rotation",
        "project memory budget and section elision",
    )
    distractors = max(0, total_entries - len(files))
    for i in range(distractors):
        topic = topics[i % len(topics)]
        _add(
            f"filler-{i:03d}",
            f"Engineering log {i:03d}",
            [
                f"- Routine observation {i:03d} on {topic}.",
                f"- Architecture note about distributed state handling variant {i % 19}.",
                f"- Follow-up checklist item {i % 13} for release hygiene and testing.",
            ],
        )

    return ProbeCorpus(root=root, files=files, doc_texts=doc_texts, cases=cases)


def _exact_baseline_search(corpus: ProbeCorpus, query: str, limit: int) -> list[dict[str, Any]]:
    q = query.lower().strip()
    hits: list[dict[str, Any]] = []
    seen: set[str] = set()
    for fid, text in corpus.doc_texts.items():
        if fid in seen:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if q and q in line.lower():
                hits.append({"file": fid, "line": lineno, "text": line.strip()})
                seen.add(fid)
                break
        if len(hits) >= limit:
            break
    return hits


class _StdlibTfIdfIndex:
    """Zero-dependency word + character 3..5-gram TF-IDF cosine lane (Decision 002 probe)."""

    def __init__(self, doc_texts: dict[str, str]) -> None:
        self._doc_vecs: dict[str, dict[str, float]] = {}
        self._doc_norms: dict[str, float] = {}
        self._idf: dict[str, float] = {}
        self._build(doc_texts)

    @staticmethod
    def _features(text: str) -> Counter[str]:
        words = _WORD_RE.findall(text.lower())
        counts: Counter[str] = Counter()
        for w in words:
            counts[f"w:{w}"] += 2
            if len(w) >= 4:
                padded = f"^{w}$"
                for n in (3, 4, 5):
                    if len(padded) >= n:
                        for idx in range(len(padded) - n + 1):
                            counts[f"c{n}:{padded[idx:idx+n]}"] += 1
        return counts

    def _build(self, doc_texts: dict[str, str]) -> None:
        n_docs = max(1, len(doc_texts))
        df: Counter[str] = Counter()
        raw_tfs: dict[str, Counter[str]] = {}
        for fid, text in doc_texts.items():
            tf = self._features(text)
            raw_tfs[fid] = tf
            for feat in tf:
                df[feat] += 1
        self._idf = {
            feat: math.log((1.0 + n_docs) / (1.0 + count)) + 1.0
            for feat, count in df.items()
        }
        for fid, tf in raw_tfs.items():
            vec = {
                feat: (1.0 + math.log(val)) * self._idf[feat]
                for feat, val in tf.items()
            }
            norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
            self._doc_vecs[fid] = vec
            self._doc_norms[fid] = norm

    def search(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        q_tf = self._features(query)
        q_vec = {
            feat: (1.0 + math.log(val)) * self._idf[feat]
            for feat, val in q_tf.items()
            if feat in self._idf
        }
        if not q_vec:
            return []
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0
        scored: list[tuple[float, str]] = []
        for fid, d_vec in self._doc_vecs.items():
            dot = sum(qv * d_vec.get(feat, 0.0) for feat, qv in q_vec.items())
            if dot > 0.0:
                scored.append((dot / (q_norm * self._doc_norms[fid]), fid))
        scored.sort(reverse=True)
        return [{"file": fid, "score": round(score, 6)} for score, fid in scored[:limit]]


def rrf_fuse_by_file(
    lanes: list[list[dict[str, Any]]], limit: int = 20, k: int = _RRF_K
) -> list[dict[str, Any]]:
    """Same-corpus multi-lane RRF keyed strictly by canonical file identity.

    Unlike ``stores/search.py::rrf_merge`` (which keys by ``(store_name, file,
    line)`` to separate unrelated external stores), same-corpus retrieval lanes
    MUST fuse on ``file`` so a document found by both FTS and TF-IDF/vectors
    accumulates reciprocal rank across lanes.
    """
    scores: dict[str, float] = {}
    exemplar: dict[str, dict[str, Any]] = {}
    for lane in lanes:
        seen_in_lane: set[str] = set()
        rank = 0
        for hit in lane:
            fid = str(hit.get("file") or "")
            if not fid or fid in seen_in_lane:
                continue
            seen_in_lane.add(fid)
            scores[fid] = scores.get(fid, 0.0) + 1.0 / (k + rank)
            exemplar.setdefault(fid, dict(hit))
            rank += 1
    ordered = sorted(scores.items(), key=lambda kv: -kv[1])
    return [exemplar[fid] | {"rrf": round(sc, 6)} for fid, sc in ordered[:limit]]


def _embed_via_http(url: str, model: str, texts: list[str]) -> list[list[float]]:
    payload = json.dumps({"model": model, "input": texts}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    rows = sorted(data["data"], key=lambda r: int(r.get("index", 0)))
    return [list(map(float, row["embedding"])) for row in rows]


def _cosine_dense(q: list[float], docs: dict[str, list[float]], limit: int) -> list[dict[str, Any]]:
    qn = math.sqrt(sum(x * x for x in q)) or 1.0
    scored: list[tuple[float, str]] = []
    for fid, vec in docs.items():
        dn = math.sqrt(sum(x * x for x in vec)) or 1.0
        dot = sum(a * b for a, b in zip(q, vec))
        scored.append((dot / (qn * dn), fid))
    scored.sort(reverse=True)
    return [{"file": fid, "score": round(sc, 6)} for sc, fid in scored[:limit]]


def benchmark_embeddings_sqlite(dim: int = 384, counts: tuple[int, ...] = (350, 1000, 5000)) -> dict[str, Any]:
    """Measure real plane-local ``embeddings.sqlite`` storage & brute-force scan latency."""
    try:
        import numpy as np  # type: ignore[import-not-found]
    except ImportError:
        np = None

    results: dict[str, Any] = {"dim": dim, "numpy_available": np is not None, "scales": {}}
    q_arr = array.array("f", [((i * 17) % 97 - 48) / 48.0 for i in range(dim)])
    q_norm = math.sqrt(sum(x * x for x in q_arr)) or 1.0
    q_unit = array.array("f", (x / q_norm for x in q_arr))

    with tempfile.TemporaryDirectory(prefix="agents-memory-vec-scale-") as td:
        for n in counts:
            db_path = Path(td) / f"emb_{n}.sqlite"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE vectors (id TEXT PRIMARY KEY, mtime REAL, model TEXT, dim INTEGER, vec BLOB)"
            )
            rows = []
            for d in range(n):
                vals = array.array("f", [(((d + 1) * (i + 3)) % 89 - 44) / 44.0 for i in range(dim)])
                vn = math.sqrt(sum(x * x for x in vals)) or 1.0
                unit = array.array("f", (x / vn for x in vals))
                rows.append((f"user/notes/doc-{d:04d}.md", 1700000000.0, "probe-384", dim, unit.tobytes()))
            t_w0 = time.perf_counter()
            conn.executemany("INSERT INTO vectors VALUES (?, ?, ?, ?, ?)", rows)
            conn.commit()
            write_ms = (time.perf_counter() - t_w0) * 1000.0

            t_r0 = time.perf_counter()
            fetched = conn.execute("SELECT id, vec FROM vectors").fetchall()
            load_ms = (time.perf_counter() - t_r0) * 1000.0

            # Pure stdlib float32 cosine scan
            t_s0 = time.perf_counter()
            best_stdlib: list[tuple[float, str]] = []
            q_list = list(q_unit)
            for doc_id, blob in fetched:
                vec = array.array("f")
                vec.frombytes(blob)
                dot = sum(a * b for a, b in zip(q_list, vec))
                best_stdlib.append((dot, doc_id))
            best_stdlib.sort(reverse=True)
            stdlib_scan_ms = (time.perf_counter() - t_s0) * 1000.0

            entry: dict[str, Any] = {
                "docs": n,
                "db_size_kb": round(db_path.stat().st_size / 1024.0, 1),
                "write_ms": round(write_ms, 2),
                "sqlite_load_ms": round(load_ms, 2),
                "stdlib_scan_ms": round(stdlib_scan_ms, 2),
            }
            if np is not None:
                mat = np.frombuffer(b"".join(blob for _id, blob in fetched), dtype=np.float32).reshape(n, dim)
                qv = np.frombuffer(q_unit.tobytes(), dtype=np.float32)
                t_n0 = time.perf_counter()
                scores = mat @ qv
                _top = np.argpartition(scores, -min(20, n))[-min(20, n):]
                numpy_scan_ms = (time.perf_counter() - t_n0) * 1000.0
                entry["numpy_scan_ms"] = round(numpy_scan_ms, 3)

            conn.close()
            results["scales"][str(n)] = entry
    return results


def evaluate(
    corpus: ProbeCorpus, hits_by_query: dict[str, list[dict[str, Any]]], latencies: list[float], limit: int
) -> dict[str, Any]:
    ranks: list[int | None] = []
    by_kind: dict[str, list[int | None]] = {}
    for case in corpus.cases:
        files = [str(h.get("file") or "") for h in hits_by_query.get(case.query, [])]
        try:
            rank: int | None = files.index(case.relevant_file) + 1
        except ValueError:
            rank = None
        ranks.append(rank)
        by_kind.setdefault(case.kind, []).append(rank)

    def _stats(rs: list[int | None]) -> dict[str, float]:
        n = max(1, len(rs))
        found = [r for r in rs if r is not None and r <= limit]
        return {
            "recall": round(len(found) / n, 4),
            "mrr": round(sum(1.0 / r for r in found) / n, 4),
        }

    overall = _stats(ranks)
    return {
        "recall_at_limit": overall["recall"],
        "mrr_at_limit": overall["mrr"],
        "by_kind": {kind: _stats(rs) for kind, rs in sorted(by_kind.items())},
        "mean_latency_ms": round(statistics.fmean(latencies), 3) if latencies else 0.0,
        "median_latency_ms": round(statistics.median(latencies), 3) if latencies else 0.0,
        "queries": len(corpus.cases),
    }


def run_probe(
    *,
    entries: int = 350,
    limit: int = 20,
    embed_url: str = "",
    embed_model: str = "",
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="agents-memory-vector-probe-") as td:
        corpus = build_corpus(Path(td) / "memory", total_entries=entries)

        # Lane 0: Pre-Wave-1 exact substring baseline
        l0_hits: dict[str, list[dict[str, Any]]] = {}
        l0_lat: list[float] = []
        for case in corpus.cases:
            t0 = time.perf_counter()
            l0_hits[case.query] = _exact_baseline_search(corpus, case.query, limit)
            l0_lat.append((time.perf_counter() - t0) * 1000.0)

        # Lane 1: Live FTS5 pipeline (Wave-1)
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
        l1_hits: dict[str, list[dict[str, Any]]] = {}
        l1_lat: list[float] = []
        try:
            store.clear_memory_cache()
            # Warm FTS build separately so query latency reflects steady state,
            # while still recording cold build cost explicitly.
            t_fts_build = time.perf_counter()
            index.rebuild_index()
            fts_build_ms = round((time.perf_counter() - t_fts_build) * 1000.0, 2)
            for case in corpus.cases:
                t0 = time.perf_counter()
                l1_hits[case.query] = store.search_memory(
                    case.query, limit=limit, include_stores=False
                )
                l1_lat.append((time.perf_counter() - t0) * 1000.0)
        finally:
            store.clear_memory_cache()
            for p in reversed(patches):
                p.stop()

        # Lane 2: Live FTS5 + stdlib word/char-ngram TF-IDF cosine via file-level RRF
        t_tfidf_build = time.perf_counter()
        tfidf = _StdlibTfIdfIndex(corpus.doc_texts)
        tfidf_build_ms = round((time.perf_counter() - t_tfidf_build) * 1000.0, 2)
        l2_hits: dict[str, list[dict[str, Any]]] = {}
        l2_lat: list[float] = []
        for idx_i, case in enumerate(corpus.cases):
            t0 = time.perf_counter()
            tf_lane = tfidf.search(case.query, limit=limit)
            l2_hits[case.query] = rrf_fuse_by_file([l1_hits[case.query], tf_lane], limit=limit)
            l2_lat.append(l1_lat[idx_i] + (time.perf_counter() - t0) * 1000.0)

        out: dict[str, Any] = {
            "config": {
                "entries": len(corpus.files),
                "queries": len(corpus.cases),
                "limit": limit,
                "fts_cold_build_ms": fts_build_ms,
                "tfidf_cold_build_ms": tfidf_build_ms,
            },
            "lane_0_exact_baseline": evaluate(corpus, l0_hits, l0_lat, limit),
            "lane_1_live_fts5": evaluate(corpus, l1_hits, l1_lat, limit),
            "lane_2_fts5_plus_tfidf_rrf": evaluate(corpus, l2_hits, l2_lat, limit),
            "embeddings_sqlite_footprint": benchmark_embeddings_sqlite(),
        }

        # Lane 3: Optional live ``agents_memory.embeddings`` lane against a
        # caller-supplied local OpenAI-compatible server. This intentionally
        # exercises the production cache + provider gate + Lane-C RRF path,
        # not a probe-side reimplementation.
        if embed_url and embed_model:
            patches = [
                patch.object(store, "USER_MEMORY", corpus.root),
                patch.object(store, "PROJECTS_MD", corpus.root / "PROJECTS.md"),
                patch.object(index, "USER_MEMORY", corpus.root),
                patch.object(index, "INDEX_DIR", index_dir),
                patch.object(index, "FTS_DB", fts),
                patch.dict(os.environ, {
                    "AGENTS_MEMORY_EMBED_PROVIDER": "local-http",
                    "AGENTS_MEMORY_EMBED_URL": embed_url,
                    "AGENTS_MEMORY_EMBED_MODEL": embed_model,
                }),
            ]
            for p in patches:
                p.start()
            l3_hits: dict[str, list[dict[str, Any]]] = {}
            l3_lat: list[float] = []
            try:
                t_eb0 = time.perf_counter()
                index.search_hybrid(corpus.cases[0].query, semantic=True, db_path=fts, limit=limit)
                embed_build_ms = round((time.perf_counter() - t_eb0) * 1000.0, 2)
                for case in corpus.cases:
                    t0 = time.perf_counter()
                    raw = index.search_hybrid(case.query, semantic=True, db_path=fts, limit=limit)
                    l3_hits[case.query] = [dict(h, file=str(h.get("id") or "")) for h in raw]
                    l3_lat.append((time.perf_counter() - t0) * 1000.0)
            finally:
                for p in reversed(patches):
                    p.stop()
            out["lane_3_fts5_tfidf_dense_rrf"] = {
                "model": embed_model,
                "embed_build_ms": embed_build_ms,
                "cache": str(index_dir / "embeddings.sqlite"),
                **evaluate(corpus, l3_hits, l3_lat, limit),
            }
        else:
            out["lane_3_fts5_tfidf_dense_rrf"] = {
                "status": "unmeasured",
                "reason": "no local embedding runtime configured (pass --embed-url and --embed-model to measure the live embeddings.py lane against a local server without sending private memory to cloud APIs)",
            }
        return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entries", type=int, default=350)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--embed-url", default="")
    parser.add_argument("--embed-model", default="")
    args = parser.parse_args(argv)
    print(json.dumps(
        run_probe(
            entries=args.entries,
            limit=args.limit,
            embed_url=args.embed_url,
            embed_model=args.embed_model,
        ),
        indent=2,
        sort_keys=True,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
