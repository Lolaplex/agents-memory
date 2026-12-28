"""Optional plane-local dense embedding lane.

Disabled by default. The only mandatory implementation is stdlib HTTP against a
loopback OpenAI-compatible ``/v1/embeddings`` server; fastembed/numpy are
optional accelerators. Vector caches are disposable derived state beside the
owning plane's FTS index and are never synced.
"""
from __future__ import annotations

import array
import hashlib
import ipaddress
import json
import math
import os
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS vectors (
  id TEXT PRIMARY KEY,
  mtime REAL NOT NULL,
  size INTEGER NOT NULL,
  content_sha256 TEXT NOT NULL,
  model TEXT NOT NULL,
  dim INTEGER NOT NULL,
  vec BLOB NOT NULL
)
"""

_DIMS: dict[str, int] = {}


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def provider() -> str:
    return (_env("AGENTS_MEMORY_EMBED_PROVIDER", "off") or "off").lower()


def configured() -> bool:
    return provider() != "off"


def model_name() -> str:
    if provider() == "fastembed":
        return _env("AGENTS_MEMORY_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
    return _env("AGENTS_MEMORY_EMBED_MODEL", "nomic-embed-text")


def embed_url() -> str:
    return _env(
        "AGENTS_MEMORY_EMBED_URL", "http://127.0.0.1:11434/v1/embeddings"
    )


def _is_loopback_host(host: str) -> bool:
    host = (host or "").strip().lower().strip("[]")
    if host in {"localhost", "localhost.localdomain"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"invalid embedding endpoint URL: {url!r}")
    if _is_loopback_host(parsed.hostname):
        return
    if _env("AGENTS_MEMORY_EMBED_ALLOW_REMOTE") != "1":
        raise PermissionError(
            "refusing non-loopback embedding endpoint; set "
            "AGENTS_MEMORY_EMBED_ALLOW_REMOTE=1 to acknowledge remote text export"
        )


def cache_path_for_index(index_path: Path) -> Path:
    return Path(index_path).parent / "embeddings.sqlite"


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(_SCHEMA)
    return conn


def _pack(vec: Sequence[float]) -> bytes:
    arr = array.array("f", (float(x) for x in vec))
    if sys.byteorder == "big":
        arr.byteswap()
    return arr.tobytes()


def _unpack(blob: bytes) -> array.array:
    arr = array.array("f")
    arr.frombytes(blob)
    if sys.byteorder == "big":
        arr.byteswap()
    return arr


def _normalize(vec: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if not norm:
        return [0.0 for _ in vec]
    return [float(x) / norm for x in vec]


def embed_texts(texts: Sequence[str], *, provider_name: str = "", model: str = "", url: str = "") -> list[list[float]]:
    """Embed one batch or raise a loud provider/configuration error."""
    if not texts:
        return []
    kind = (provider_name or provider()).lower()
    chosen_model = model or model_name()
    if kind in {"", "off"}:
        raise RuntimeError("dense semantic lane requested but AGENTS_MEMORY_EMBED_PROVIDER is off")
    if kind == "local-http":
        endpoint = url or embed_url()
        validate_url(endpoint)
        body = json.dumps({"model": chosen_model, "input": list(texts)}).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30.0) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"embedding endpoint failed: {type(exc).__name__}: {exc}") from exc
        rows = payload.get("data")
        if not isinstance(rows, list) or len(rows) != len(texts):
            raise RuntimeError("embedding endpoint returned malformed or short data")
        if all(isinstance(row, dict) and isinstance(row.get("index"), int) for row in rows):
            rows = sorted(rows, key=lambda row: int(row["index"]))
        return [_normalize(row.get("embedding") or []) for row in rows]
    if kind == "fastembed":
        try:
            from fastembed import TextEmbedding  # type: ignore
        except ImportError as exc:
            raise RuntimeError("fastembed provider selected but fastembed is not installed") from exc
        embedder = TextEmbedding(model_name=chosen_model)
        return [_normalize(list(map(float, vec))) for vec in embedder.embed(list(texts))]
    raise ValueError(f"unsupported embedding provider: {kind!r}")


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return float(sum(float(x) * float(y) for x, y in zip(a, b)))


def rank_documents(
    query: str,
    rows: Iterable[tuple],
    cache_path: Path,
    *,
    limit: int = 60,
    embedder: Any = None,
) -> list[tuple[str, float]]:
    """Rank sqlite document rows by cached dense cosine similarity.

    ``rows`` uses index.py's document row shape:
    ``(id, title, headings, content, mtime, project, frontmatter_json)``.
    Vectors are refreshed only when content hash/model/size/mtime changed.
    """
    row_list = list(rows)
    if not row_list:
        return []
    embed = embedder or (lambda texts: embed_texts(texts))
    qvecs = embed([query])
    if not qvecs:
        return []
    qvec = qvecs[0]
    qdim = len(qvec)
    if not qdim:
        return []

    conn = _connect(Path(cache_path))
    try:
        stale: list[tuple[str, str, float, int, str]] = []
        fresh: dict[str, array.array] = {}
        model = model_name()
        for row in row_list:
            doc_id = str(row[0])
            content = str(row[3] or "")
            mtime = float(row[4] or 0.0)
            raw = content.encode("utf-8")
            size = len(raw)
            sha = hashlib.sha256(raw).hexdigest()
            got = conn.execute(
                "SELECT mtime,size,content_sha256,model,dim,vec FROM vectors WHERE id=?",
                (doc_id,),
            ).fetchone()
            if (
                got
                and int(got[1]) == size
                and str(got[2]) == sha
                and str(got[3]) == model
                and int(got[4]) == qdim
            ):
                if float(got[0]) != mtime:
                    with conn:
                        conn.execute(
                            "UPDATE vectors SET mtime=? WHERE id=?",
                            (mtime, doc_id),
                        )
                fresh[doc_id] = _unpack(bytes(got[5]))
            else:
                stale.append((doc_id, content, mtime, size, sha))

        if stale:
            batch_size = 128
            for start in range(0, len(stale), batch_size):
                batch = stale[start : start + batch_size]
                vectors = embed([item[1] for item in batch])
                if len(vectors) != len(batch):
                    raise RuntimeError("embedding provider returned wrong batch size")
                with conn:
                    conn.execute(
                        "DELETE FROM vectors WHERE id IN ({})".format(",".join("?" for _ in batch)),
                        [x[0] for x in batch],
                    )
                    for item, vec in zip(batch, vectors):
                        doc_id, _content, mtime, size, sha = item
                        conn.execute(
                            "INSERT OR REPLACE INTO vectors(id,mtime,size,content_sha256,model,dim,vec) VALUES(?,?,?,?,?,?,?)",
                            (doc_id, mtime, size, sha, model, len(vec), _pack(vec)),
                        )
                        if len(vec) == qdim:
                            arr = array.array("f", vec)
                            fresh[doc_id] = arr

        usable = [(doc_id, vec) for doc_id, vec in fresh.items() if len(vec) == qdim]
        scored: list[tuple[str, float]] = []
        try:
            import numpy as np  # type: ignore[import-not-found]
        except ImportError:
            np = None  # type: ignore[assignment]
        if np is not None and usable:
            mat = np.asarray([list(vec) for _doc_id, vec in usable], dtype=np.float32)
            qarr = np.asarray(qvec, dtype=np.float32)
            values = mat @ qarr
            scored = [
                (doc_id, float(values[idx]))
                for idx, (doc_id, _vec) in enumerate(usable)
            ]
        else:
            scored = [(doc_id, _cosine(qvec, vec)) for doc_id, vec in usable]
        scored.sort(key=lambda kv: (-kv[1], kv[0]))
        return scored[: max(1, limit)]
    finally:
        conn.close()


def semantic_lane_rows(target_path: Path, doc_rows: Iterable[tuple], query: str, limit: int) -> list[tuple[str, float]]:
    return rank_documents(query, doc_rows, cache_path_for_index(target_path), limit=limit)
