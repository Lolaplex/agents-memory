"""Unified cross-plane omnisearch over memory, tree, traces, and docs."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

PLANES = ("memory", "tree", "traces", "docs")
_RRF_K = 60.0
_MAX_TRACE_FILES = 90
_MAX_TRACE_LINES = 20_000
_SNIPPET_LIMIT = 240


def _tokens(query: str) -> list[str]:
    return re.findall(r"\w+", query.casefold())


def _clip(text: Any, limit: int = _SNIPPET_LIMIT) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    clean = re.sub(r"</?b>", "", clean)
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)].rstrip() + "…"


def _term_score(text: str, query: str) -> float:
    needle = query.casefold().strip()
    if not needle:
        return 0.0
    haystack = text.casefold()
    score = 10.0 if needle in haystack else 0.0
    score += sum(1.0 for term in _tokens(query) if term in haystack)
    return score


def _normalize_planes(planes: Iterable[str] | str | None) -> list[str]:
    if planes is None:
        return list(PLANES)
    if isinstance(planes, str):
        raw: Iterable[str] = planes.split(",")
    else:
        raw = planes
    out: list[str] = []
    invalid: list[str] = []
    for item in raw:
        for part in str(item).split(","):
            name = part.strip().casefold()
            if not name:
                continue
            if name not in PLANES:
                invalid.append(name)
                continue
            if name not in out:
                out.append(name)
    if invalid:
        unknown = ", ".join(sorted(set(invalid)))
        raise ValueError(f"unknown omnisearch plane(s): {unknown}")
    return out


def _memory_lane(query: str, *, limit: int, project: str) -> list[dict[str, Any]]:
    from .store import search_memory

    rows = search_memory(
        query,
        project=project,
        limit=max(1, limit),
        include_stores=False,
    )
    hits: list[dict[str, Any]] = []
    for row in rows:
        file_id = str(row.get("file") or "")
        line = int(row.get("line") or 0)
        ident = str(row.get("id") or file_id)
        stem = Path(file_id).stem.replace("-", " ").replace("_", " ") if file_id else ""
        title = str(row.get("title") or stem or "memory")
        ref = f"{file_id}:{line}" if file_id and line else ident
        hits.append({
            "plane": "memory",
            "id": ident,
            "title": title,
            "snippet": _clip(row.get("snippet") or row.get("text") or ""),
            "score": 0.0,
            "ref": ref,
        })
    return hits


def _tree_matches(node: dict[str, Any], query: str, tokens: list[str]) -> bool:
    from .tree import _matches

    return _matches(node, query, tokens)


def _tree_lane(query: str, *, limit: int) -> list[dict[str, Any]]:
    from .tree import default_memory_root, zoom

    view = zoom(default_memory_root(), "root", depth=3, query=query)
    tokens = [token.casefold() for token in query.split() if token.strip()]
    target_kinds = {"domain", "file", "section"}
    nodes: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    matched_ids: set[str] = set()

    def index_nodes(node: dict[str, Any]) -> None:
        ident = str(node.get("id") or "")
        if ident:
            by_id[ident] = node
        nodes.append(node)
        for child in node.get("children", []):
            index_nodes(child)

    for child in view.get("children", []):
        index_nodes(child)

    for node in nodes:
        kind = str(node.get("kind") or "")
        ident = str(node.get("id") or "")
        if not ident:
            continue
        if kind in target_kinds and _tree_matches(node, query, tokens):
            matched_ids.add(ident)
        elif kind == "bullet" and _tree_matches(node, query, tokens):
            parent_section = str(node.get("parent_section") or "")
            if parent_section in by_id:
                matched_ids.add(parent_section)
            else:
                file_id = str(node.get("file_id") or "")
                file_node_id = f"file:{file_id}"
                if file_node_id in by_id:
                    matched_ids.add(file_node_id)

    hits: list[dict[str, Any]] = []
    for node in nodes:
        if len(hits) >= max(1, limit):
            break
        kind = str(node.get("kind") or "")
        ident = str(node.get("id") or "")
        if kind not in target_kinds or ident not in matched_ids:
            continue
        label = str(node.get("label") or ident)
        hits.append({
            "plane": "tree",
            "id": ident,
            "title": label,
            "snippet": _clip(node.get("summary") or label),
            "score": 0.0,
            "ref": str(node.get("ref") or ident),
        })
    return hits


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item))
        return " ".join(part for part in parts if part)
    return ""


def _trace_text(event: Any, raw: str) -> str:
    if not isinstance(event, dict):
        return raw.strip()
    meta = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    for value in (
        meta.get("content"),
        event.get("content"),
        event.get("text"),
        event.get("message"),
    ):
        text = _content_text(value)
        if text:
            return text
    return raw.strip()


def _traces_lane(query: str, *, limit: int, root: Path) -> list[dict[str, Any]]:
    scored: list[tuple[float, int, int, dict[str, Any]]] = []
    scanned = 0
    files = sorted(
        root.glob("*.jsonl"), key=lambda path: path.name, reverse=True
    )[:_MAX_TRACE_FILES]
    for file_pos, path in enumerate(files):
        try:
            fh = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line_no, raw in enumerate(fh, 1):
                scanned += 1
                if scanned > _MAX_TRACE_LINES:
                    break
                line = raw.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    event = None
                text = _trace_text(event, line)
                score = _term_score(line if event is not None else text, query)
                if score <= 0 and event is not None:
                    score = _term_score(text, query)
                if score <= 0:
                    continue
                session = ""
                event_id = ""
                ts = ""
                if isinstance(event, dict):
                    session = str(event.get("session") or "")
                    event_id = str(event.get("event_id") or "")
                    ts = str(event.get("ts") or "")
                identity = event_id or f"{path.name}:{line_no}"
                if session:
                    ident = f"trace:{session}:{identity}"
                elif event_id:
                    ident = f"trace:{identity}"
                else:
                    ident = f"trace:{path.name}:{line_no}"
                title_bits = [bit for bit in (session, event_id or ts or path.name) if bit]
                hit = {
                    "plane": "traces",
                    "id": ident,
                    "title": " / ".join(title_bits) or f"{path.name}:{line_no}",
                    "snippet": _clip(text),
                    "score": 0.0,
                    "ref": f"trace:{path.name}:{line_no}",
                }
                scored.append((score, file_pos, line_no, hit))
        if scanned > _MAX_TRACE_LINES:
            break
    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [hit for _score, _file_pos, _line_no, hit in scored[: max(1, limit)]]


def _docs_lane(query: str, *, limit: int, root: Path) -> list[dict[str, Any]]:
    from .stores.docs import WorkspaceDocsStore

    adapter = WorkspaceDocsStore(root)
    try:
        rows = adapter.search(query, limit=max(1, limit))
    except Exception:
        rows = adapter._fallback_hits(query, max(1, limit))
    hits: list[dict[str, Any]] = []
    for row in rows:
        file_id = str(row.get("file") or "")
        line = int(row.get("line") or 0)
        ident = str(row.get("id") or f"docs:{file_id}:{line}")
        title = str(row.get("header") or (Path(file_id).stem if file_id else "docs"))
        ref = str(row.get("read_ref") or (f"{file_id}:{line}" if file_id else ident))
        hits.append({
            "plane": "docs",
            "id": ident,
            "title": title,
            "snippet": _clip(row.get("snippet") or row.get("text") or ""),
            "score": 0.0,
            "ref": ref,
        })
    return hits


def _resolved(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError):
        return path.expanduser().absolute()


def _detached_memory_root(ms: Any, memory_root: Path) -> bool:
    try:
        mem = _resolved(memory_root)
        return mem not in {
            _resolved(Path(ms.user_memory)),
            _resolved(Path(ms.workspace_memory)),
        }
    except Exception:
        return False


def _inside_user_plane(path: Path, ms: Any) -> bool:
    try:
        from .stores.registry import _inside_any_user_plane

        return bool(_inside_any_user_plane(path, ms))
    except Exception:
        return False


def _optional_plane_root(kind: str, memory_root: Path) -> Path | None:
    from .store import memory_store

    ms = memory_store()
    env_name = "AGENTS_TRACES_DIR" if kind == "traces" else "AGENTS_DOCS_PATH"
    explicit = (os.environ.get(env_name) or "").strip()
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    else:
        if memory_root.name == "memory":
            candidates.append(memory_root.parent / kind)
        candidates.append(memory_root / kind)
        if not _detached_memory_root(ms, memory_root):
            if kind == "traces":
                ws_traces = getattr(getattr(ms, "ws", None), "traces", None)
                if ws_traces is not None:
                    candidates.append(Path(ws_traces))
            try:
                candidates.append(Path(ms.home) / kind)
            except Exception:
                pass

    seen: set[str] = set()
    for candidate in candidates:
        try:
            key = os.path.normcase(os.path.abspath(str(candidate)))
        except OSError:
            key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        try:
            if not candidate.is_dir():
                continue
        except OSError:
            continue
        if _inside_user_plane(candidate, ms):
            continue
        return candidate
    return None


def _fuse(lanes: list[tuple[str, list[dict[str, Any]]]]) -> list[dict[str, Any]]:
    scores: dict[tuple[str, str], float] = {}
    best: dict[tuple[str, str], dict[str, Any]] = {}
    for plane, rows in lanes:
        seen_in_lane: set[str] = set()
        rank = 0
        for row in rows:
            ident = str(row.get("id") or row.get("ref") or row.get("title") or "")
            if not ident or ident in seen_in_lane:
                continue
            seen_in_lane.add(ident)
            rank += 1
            key = (plane, ident)
            scores[key] = scores.get(key, 0.0) + 1.0 / (_RRF_K + rank)
            best.setdefault(key, dict(row))

    plane_order = {plane: idx for idx, plane in enumerate(PLANES)}
    ordered = sorted(
        scores,
        key=lambda key: (-scores[key], plane_order.get(key[0], len(PLANES)), key[1]),
    )
    hits: list[dict[str, Any]] = []
    for key in ordered:
        row = best[key]
        hits.append({
            "plane": row.get("plane") or key[0],
            "id": str(row.get("id") or key[1]),
            "title": str(row.get("title") or row.get("id") or key[1]),
            "snippet": str(row.get("snippet") or ""),
            "score": round(scores[key], 8),
            "ref": str(row.get("ref") or row.get("id") or key[1]),
        })
    return hits


def omnisearch(
    query: str,
    *,
    planes: list[str] | None = None,
    limit: int = 20,
    project: str = "",
) -> dict[str, Any]:
    """Search memory, tree, traces, and docs, then RRF-fuse uniform hits."""
    q = str(query or "").strip()
    if not q:
        return {"ok": True, "query": "", "planes_searched": [], "total": 0, "hits": []}
    selected = _normalize_planes(planes)
    limit = max(1, int(limit or 20))
    project = str(project or "").strip()
    if not selected:
        return {"ok": True, "query": q, "planes_searched": [], "total": 0, "hits": []}

    lanes: list[tuple[str, list[dict[str, Any]]]] = []
    searched: list[str] = []
    memory_root = None
    if any(plane in selected for plane in ("tree", "traces", "docs")):
        from .tree import default_memory_root

        memory_root = Path(default_memory_root())

    for plane in selected:
        if plane == "memory":
            rows = _memory_lane(q, limit=limit, project=project)
            searched.append(plane)
            lanes.append((plane, rows))
        elif plane == "tree":
            if memory_root is not None and memory_root.is_dir():
                rows = _tree_lane(q, limit=limit)
                searched.append(plane)
                lanes.append((plane, rows))
        elif plane in {"traces", "docs"}:
            if memory_root is None:
                continue
            root = _optional_plane_root(plane, memory_root)
            if root is None:
                continue
            try:
                if plane == "traces":
                    rows = _traces_lane(q, limit=limit, root=root)
                else:
                    rows = _docs_lane(q, limit=limit, root=root)
            except Exception:
                continue
            searched.append(plane)
            lanes.append((plane, rows))

    fused = _fuse(lanes)
    return {
        "ok": True,
        "query": q,
        "planes_searched": searched,
        "total": len(fused),
        "hits": fused[:limit],
    }
