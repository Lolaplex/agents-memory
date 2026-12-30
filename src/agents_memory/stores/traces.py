"""Traces store: agents-traces session logs as a workspace-plane source.

Reads append-only daily ``YYYY-MM-DD.jsonl`` files. ``message`` and ``frame``
events are searchable; content-addressed blobs below ``content/<sha2>/<sha>``
are hash-checked and resolved when small enough, otherwise hits stay honestly
truncated and carry ``read_ref``. Scans are bounded so retrieval stays fast.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .repo_docs import _terms

_MAX_FILES = 90  # ~3 months of daily logs unless date pruning narrows it
_MAX_LINES = 20_000
_MAX_BLOB_BYTES = 128 * 1024


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(c.get("text", c)) if isinstance(c, dict) else str(c) for c in content)
    return ""


def _valid_sha(value: str) -> bool:
    return len(value) == 64 and all(ch in "0123456789abcdef" for ch in value.lower())


class TracesStore:
    kind = "traces"
    plane = "workspace"
    project = ""

    def __init__(
        self,
        traces_root: Path | str,
        name: str = "traces",
        *,
        plane: str = "workspace",
        project: str = "",
    ) -> None:
        self.root = Path(traces_root)
        self.name = name
        self.plane = plane
        self.project = project

    def _files(self, since: str = "", until: str = "") -> list[Path]:
        if not self.root.is_dir():
            return []
        files = sorted(self.root.glob("????-??-??.jsonl"), reverse=True)
        if since:
            start = since[:10]
            files = [p for p in files if p.stem >= start]
        if until:
            end = until[:10]
            files = [p for p in files if p.stem <= end]
        return files[:_MAX_FILES]

    def _resolve_content(self, text: str, meta: dict[str, Any]) -> tuple[str, bool, str]:
        """Return ``(text, truncated, read_ref)`` for metadata.content."""
        truncated = bool(meta.get("truncated"))
        sha = str(meta.get("sha256") or meta.get("content_sha256") or "").lower()
        digest = str(meta.get("digest") or sha[:12] or "")
        read_ref = f"trace-content:{digest}" if digest else ""
        if not truncated or not sha or not _valid_sha(sha):
            return text, truncated, read_ref
        blob = self.root / "content" / sha[:2] / sha
        try:
            if not blob.is_file() or blob.stat().st_size > _MAX_BLOB_BYTES:
                return text, True, read_ref
            data = blob.read_bytes()
        except OSError:
            return text, True, read_ref
        if hashlib.sha256(data).hexdigest() != sha.lower():
            return text, True, read_ref
        try:
            return data.decode("utf-8"), False, read_ref
        except UnicodeDecodeError:
            return text, True, read_ref

    def search(
        self,
        query: str,
        limit: int = 20,
        *,
        since: str = "",
        until: str = "",
    ) -> list[dict[str, Any]]:
        q = query.lower().strip()
        terms = _terms(q)
        hits: list[tuple[float, dict[str, Any]]] = []
        scanned = 0
        for path in self._files(since=since, until=until):
            try:
                fh = path.open("r", encoding="utf-8", errors="replace")
            except OSError:
                continue
            with fh:
                for i, line in enumerate(fh, 1):
                    scanned += 1
                    if scanned > _MAX_LINES:
                        break
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    event_type = str(d.get("type") or "")
                    if event_type not in {"message", "frame"}:
                        continue
                    meta = d.get("metadata") if isinstance(d.get("metadata"), dict) else {}
                    inline = _content_text(meta.get("content"))
                    if not inline:
                        continue
                    text, truncated, content_ref = self._resolve_content(inline, meta)
                    tlow = text.lower()
                    score = (10.0 if q and q in tlow else 0.0) + sum(
                        1.0 for t in terms if t in tlow
                    )
                    if score <= 0:
                        continue
                    session = str(d.get("session") or "")
                    event_id = str(d.get("event_id") or "")
                    identity = event_id or f"{d.get('ts', '')}:{path.name}:{i}"
                    provenance = {
                        "origin_class": str(d.get("origin_class") or "first_party"),
                        "transport": str(d.get("transport") or "local"),
                        "sync_scope": str(d.get("sync_scope") or "none"),
                        "event_id": event_id,
                        "event_type": event_type,
                    }
                    if event_type == "frame" and isinstance(meta.get("summarized_from"), dict):
                        provenance["summarized_from"] = meta["summarized_from"]
                    hits.append((score, {
                        "id": f"trace:{session}:{identity}",
                        "store": self.name,
                        "source": "traces",
                        "plane": self.plane,
                        "project": "",
                        "file": path.name,
                        "line": i,
                        "text": text.strip()[:200],
                        "session": session,
                        "role": str(meta.get("role") or ""),
                        "ts": str(d.get("ts") or ""),
                        "truncated": truncated,
                        "read_ref": content_ref or f"trace:{path.name}:{i}",
                        "provenance": provenance,
                    }))
            if scanned > _MAX_LINES:
                break
        hits.sort(key=lambda x: -x[0])
        return [h for _, h in hits[: max(1, limit)]]

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "plane": self.plane,
            "project": "",
            "files": len(self._files()),
            "root": str(self.root),
        }
