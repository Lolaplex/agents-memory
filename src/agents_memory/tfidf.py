"""Zero-dependency word + character n-gram TF-IDF cosine lane (klanker#341).

Pure Python stdlib. Built strictly per plane-local SQLite index database so
user-plane and workspace-plane bytes never mix on disk or in memory.
"""
from __future__ import annotations

import hashlib
import math
import re
import threading
from collections import Counter, OrderedDict
from collections.abc import Sequence
from typing import Any

_WORD_RE = re.compile(r"[a-z0-9äöüß]+", re.IGNORECASE)
# Minimum cosine similarity for TF-IDF-only hits: filters out incidental single
# 3-gram collisions (e.g. "-ing", "in-") while preserving real morphology and
# compound matches (which score ~0.15-0.65).
MIN_TFIDF_SCORE = 0.05
_CACHE_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple[str, str], StdlibTfIdfIndex] = OrderedDict()
_MAX_CACHE_ENTRIES = 16


def extract_features(text: str) -> Counter[str]:
    """Word tokens (weight 2) plus padded char 3..5-grams (weight 1) for len>=4."""
    words = _WORD_RE.findall((text or "").lower())
    counts: Counter[str] = Counter()
    for w in words:
        counts[f"w:{w}"] += 2
        if len(w) >= 4:
            padded = f"^{w}$"
            plen = len(padded)
            for n in (3, 4, 5):
                if plen >= n:
                    for idx in range(plen - n + 1):
                        counts[f"c{n}:{padded[idx : idx + n]}"] += 1
    return counts


class StdlibTfIdfIndex:
    """In-memory sublinear TF-IDF cosine index for one plane's document corpus."""

    def __init__(self, docs: Sequence[tuple[str, str]]) -> None:
        self._doc_vecs: dict[str, dict[str, float]] = {}
        self._doc_norms: dict[str, float] = {}
        self._idf: dict[str, float] = {}
        self._build(docs)

    def _build(self, docs: Sequence[tuple[str, str]]) -> None:
        n_docs = max(1, len(docs))
        df: Counter[str] = Counter()
        raw_tfs: dict[str, Counter[str]] = {}
        for doc_id, text in docs:
            tf = extract_features(text)
            raw_tfs[doc_id] = tf
            for feat in tf:
                df[feat] += 1
        self._idf = {
            feat: math.log((1.0 + n_docs) / (1.0 + count)) + 1.0
            for feat, count in df.items()
        }
        for doc_id, tf in raw_tfs.items():
            vec = {
                feat: (1.0 + math.log(val)) * self._idf[feat]
                for feat, val in tf.items()
            }
            norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
            self._doc_vecs[doc_id] = vec
            self._doc_norms[doc_id] = norm

    def search(
        self, query: str, limit: int = 20, *, min_score: float = MIN_TFIDF_SCORE
    ) -> list[tuple[str, float]]:
        q_tf = extract_features(query)
        q_vec = {
            feat: (1.0 + math.log(val)) * self._idf[feat]
            for feat, val in q_tf.items()
            if feat in self._idf
        }
        if not q_vec:
            return []
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0
        scored: list[tuple[float, str]] = []
        for doc_id, d_vec in self._doc_vecs.items():
            dot = 0.0
            word_hit = False
            ngram_hits = 0
            for feat, qv in q_vec.items():
                dv = d_vec.get(feat)
                if dv:
                    dot += qv * dv
                    if feat.startswith("w:"):
                        word_hit = True
                    else:
                        ngram_hits += 1
            if dot > 0.0 and (word_hit or ngram_hits >= 4):
                score = dot / (q_norm * self._doc_norms[doc_id])
                if score >= min_score:
                    scored.append((score, doc_id))
        scored.sort(key=lambda pair: (-pair[0], pair[1]))
        if scored:
            rel_floor = max(min_score, scored[0][0] * 0.25)
            scored = [(s, d) for s, d in scored if s >= rel_floor]
        return [(doc_id, score) for score, doc_id in scored[: max(1, limit)]]


def corpus_fingerprint(rows: Sequence[tuple[Any, ...]]) -> str:
    """Fast invalidation stamp over (id, mtime, content_len) for one plane."""
    h = hashlib.sha256()
    for row in rows:
        # row = (doc_id, title, headings, content, mtime, ...)
        h.update(str(row[0]).encode("utf-8"))
        h.update(b"\x00")
        h.update(f"{float(row[4] or 0.0):.6f}".encode("ascii"))
        h.update(b"\x00")
        h.update(str(len(str(row[3] or ""))).encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()[:24]


def get_cached_tfidf(
    cache_namespace: str, rows: Sequence[tuple[Any, ...]]
) -> StdlibTfIdfIndex:
    """Return a cached plane-local StdlibTfIdfIndex, rebuilding on any corpus change."""
    fp = corpus_fingerprint(rows)
    key = (cache_namespace, fp)
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            _CACHE.move_to_end(key)
            return hit
    docs = [
        (str(r[0]), f"{r[1] or ''}\n{r[2] or ''}\n{r[3] or ''}")
        for r in rows
    ]
    built = StdlibTfIdfIndex(docs)
    with _CACHE_LOCK:
        _CACHE[key] = built
        _CACHE.move_to_end(key)
        while len(_CACHE) > _MAX_CACHE_ENTRIES:
            _CACHE.popitem(last=False)
    return built


def clear_tfidf_cache() -> None:
    """Test hook: clear all cached plane-local TF-IDF indexes."""
    with _CACHE_LOCK:
        _CACHE.clear()


def build_tfidf_snippet(content: str, query: str, max_chars: int = 180) -> str:
    """Best-matching line snippet for a TF-IDF-only hit without an FTS5 snippet."""
    lines = [ln.strip() for ln in (content or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    q_feats = set(extract_features(query))
    best_line = lines[0]
    best_score = -1
    for ln in lines:
        if ln.startswith("---"):
            continue
        overlap = len(q_feats & set(extract_features(ln))) if q_feats else 0
        if overlap > best_score:
            best_score = overlap
            best_line = ln
    if len(best_line) > max_chars:
        return best_line[: max_chars - 3].rstrip() + "..."
    return best_line
