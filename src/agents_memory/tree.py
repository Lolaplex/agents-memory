"""Deterministic hierarchical zoom tree over a markdown memory root."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .walksafe import _is_link_or_reparse, _walk_files

SUMMARY_LIMIT = 140
SKIP_PARTS = frozenset({".index", "export", "mirror"})
DOMAIN_ORDER = (
    "identity",
    "projects",
    "concepts",
    "entities",
    "decisions",
    "workflows",
    "rules",
    "notes",
    "research",
    "plans",
    "tasks",
    "roadmap",
    "waves",
    "staging",
    "general",
)
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s{0,3}(```+|~~~+)")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _root(root_dir: str | Path) -> Path:
    try:
        raw = Path(root_dir).expanduser()
        if _is_link_or_reparse(raw):
            raise ValueError(f"memory tree root is a link/reparse point: {root_dir}")
        root = raw.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"invalid memory tree root {root_dir!r}: {exc}") from exc
    if not root.is_dir():
        raise ValueError(f"memory tree root is not a directory: {root_dir}")
    return root


def default_memory_root() -> Path:
    """The configured user/workspace memory root, honoring test path overrides."""
    from . import store

    return Path(store._attr("USER_MEMORY"))


def _markdown_files(root: Path) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    for path in _walk_files(root, ".md"):
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        parts = {part.lower() for part in rel.parts}
        if parts & SKIP_PARTS:
            continue
        out.append((rel.as_posix(), path))
    return sorted(out, key=lambda item: item[0])


def _scalar(value: Any) -> str:
    if isinstance(value, list):
        return " ".join(str(v).strip() for v in value if str(v).strip())
    return str(value or "").strip()


def _parse_frontmatter(lines: list[str]) -> tuple[dict[str, str], int]:
    if not lines or lines[0].strip() != "---":
        return {}, 0
    end = -1
    for idx in range(1, min(len(lines), 200)):
        if lines[idx].strip() == "---":
            end = idx
            break
    if end < 0:
        return {}, 0
    fm: dict[str, str] = {}
    current = ""
    for raw in lines[1:end]:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- ") and current:
            prior = fm.get(current, "")
            item = line[2:].strip().strip("\"'")
            fm[current] = f"{prior} {item}".strip()
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        current = key.strip()
        fm[current] = value.strip().strip("\"'")
    return fm, end + 1


def _clean_inline(text: str) -> str:
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]", r"\1", text)
    text = re.sub(r"</?[^>]+>", " ", text)
    text = text.replace("`", "").replace("**", "").replace("__", "")
    text = text.replace("~~", "")
    return re.sub(r"\s+", " ", text).strip()


def _truncate(text: str, limit: int = SUMMARY_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _digest(lines: list[str], start: int, end: int) -> str:
    in_fence = ""
    for raw in lines[start:end]:
        line = raw.strip()
        fence = _FENCE_RE.match(raw)
        if fence:
            marker = fence.group(1)[:3]
            if not in_fence:
                in_fence = marker
            elif marker == in_fence:
                in_fence = ""
            continue
        if in_fence:
            continue
        if not line or line.startswith("<!--"):
            continue
        if _HEADING_RE.match(line):
            continue
        bullet = _BULLET_RE.match(line)
        if bullet:
            line = bullet.group(1)
        if line in {"---", "***", "___"}:
            continue
        line = re.sub(r"^>\s*", "", line)
        line = re.sub(r"^\[(?: |x|X)\]\s+", "", line)
        cleaned = _clean_inline(line)
        if cleaned:
            return _truncate(cleaned)
    return ""


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def _count_summary(file_count: int, line_count: int) -> str:
    return f"{_plural(file_count, 'file')}, {_plural(line_count, 'line')}"


def _domain_for(file_id: str) -> str:
    parts = file_id.split("/")
    first = parts[0].lower()
    if len(parts) == 1:
        if first in {"user.md", "profile.md", "identity.md"}:
            return "identity"
        if first in {"projects.md", "projects.markdown"}:
            return "projects"
        if first in {"rules.md", "hard.md"}:
            return "rules"
        return "general"
    if first == "notes" and len(parts) > 2:
        return "notes"
    return first


def _domain_sort_key(domain: str) -> tuple[int, str]:
    try:
        return (DOMAIN_ORDER.index(domain), domain)
    except ValueError:
        return (len(DOMAIN_ORDER), domain)


def _heading_anchor(title: str, counts: dict[str, int]) -> str:
    base = re.sub(r"\s+", " ", title).strip() or "untitled"
    key = base.casefold()
    counts[key] = counts.get(key, 0) + 1
    if counts[key] == 1:
        return base
    return f"{base} ({counts[key]})"


def _parse_file(file_id: str, path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    line_count = len(lines)
    fm, body_start = _parse_frontmatter(lines)

    h1 = ""
    headings: list[dict[str, Any]] = []
    bullets: list[dict[str, Any]] = []
    anchors: dict[str, int] = {}
    in_fence = ""
    for idx in range(body_start, line_count):
        raw = lines[idx]
        line_no = idx + 1
        fence = _FENCE_RE.match(raw)
        if fence:
            marker = fence.group(1)[:3]
            if not in_fence:
                in_fence = marker
            elif marker == in_fence:
                in_fence = ""
            continue
        if in_fence:
            continue
        heading = _HEADING_RE.match(raw)
        if heading:
            title = _clean_inline(heading.group(2))
            if not h1 and len(heading.group(1)) == 1:
                h1 = title
            anchor = _heading_anchor(title, anchors)
            node = {
                "id": f"section:{file_id}#{anchor}",
                "level": 3,
                "kind": "section",
                "label": title,
                "summary": "",
                "child_count": 0,
                "children": [],
                "file_id": file_id,
                "line": line_no,
                "ref": f"{file_id}:{line_no}",
                "heading_level": len(heading.group(1)),
                "_line_index": idx,
            }
            headings.append(node)
            continue
        bullet = _BULLET_RE.match(raw)
        if bullet:
            content = _clean_inline(re.sub(r"^\[(?: |x|X)\]\s+", "", bullet.group(1)))
            if not content:
                continue
            parent = ""
            for section in reversed(headings):
                if int(section["line"]) < line_no:
                    parent = section["id"]
                    break
            bullets.append({
                "id": f"bullet:{file_id}:{line_no}",
                "level": 3,
                "kind": "bullet",
                "label": _truncate(content, 80),
                "summary": _truncate(content),
                "child_count": 0,
                "children": [],
                "file_id": file_id,
                "line": line_no,
                "ref": f"{file_id}:{line_no}",
                "parent_section": parent,
            })

    for pos, section in enumerate(headings):
        start = int(section["_line_index"]) + 1
        end = line_count
        level = int(section["heading_level"])
        for later in headings[pos + 1 :]:
            if int(later["heading_level"]) <= level:
                end = int(later["_line_index"])
                break
        section["summary"] = _digest(lines, start, end)
        section["end_line"] = end
        section.pop("_line_index", None)

    title = _scalar(fm.get("title")) or h1 or path.stem
    summary = _scalar(fm.get("summary")) or _scalar(fm.get("description"))
    if not summary:
        summary = _digest(lines, body_start, line_count)

    entries = sorted(
        [*headings, *bullets],
        key=lambda node: (int(node["line"]), 0 if node["kind"] == "section" else 1, node["id"]),
    )
    return {
        "id": f"file:{file_id}",
        "level": 2,
        "kind": "file",
        "label": title,
        "title": title,
        "summary": summary,
        "child_count": len(entries),
        "children": entries,
        "file_id": file_id,
        "line_count": line_count,
    }


def _build_full(root_dir: str | Path) -> dict[str, Any]:
    root = _root(root_dir)
    files = [
        _parse_file(file_id, path)
        for file_id, path in _markdown_files(root)
    ]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for file_node in files:
        grouped.setdefault(_domain_for(file_node["file_id"]), []).append(file_node)

    domains: list[dict[str, Any]] = []
    total_lines = 0
    for domain in sorted(grouped, key=_domain_sort_key):
        domain_files = sorted(grouped[domain], key=lambda node: node["file_id"])
        line_count = sum(int(node["line_count"]) for node in domain_files)
        total_lines += line_count
        domains.append({
            "id": f"domain:{domain}",
            "level": 1,
            "kind": "domain",
            "label": domain,
            "summary": _count_summary(len(domain_files), line_count),
            "child_count": len(domain_files),
            "children": domain_files,
        })

    return {
        "id": "root",
        "level": 0,
        "kind": "root",
        "label": "Memory",
        "summary": _count_summary(len(files), total_lines),
        "child_count": len(domains),
        "children": domains,
    }


def _without_children(node: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in node.items() if key != "children"}


def _trim(node: dict[str, Any], depth: int) -> dict[str, Any]:
    out = _without_children(node)
    if depth <= 0:
        out["children"] = []
        return out
    out["children"] = [_trim(child, depth - 1) for child in node.get("children", [])]
    return out


def _validate_depth(depth: int, name: str) -> int:
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return depth


def build_tree(root_dir: str | Path, *, max_depth: int = 2) -> dict[str, Any]:
    """Build the deterministic root→domain→file→section/bullet tree."""
    depth = _validate_depth(max_depth, "max_depth")
    return _trim(_build_full(root_dir), depth)


def _index_nodes(node: dict[str, Any], out: dict[str, dict[str, Any]]) -> None:
    out[str(node["id"])] = node
    for child in node.get("children", []):
        _index_nodes(child, out)


def _path_is_unsafe(rel: str) -> bool:
    if not rel or rel.strip() != rel or "\\" in rel:
        return True
    if rel.startswith("/") or _DRIVE_RE.match(rel):
        return True
    parts = rel.split("/")
    return any(part in {"", ".", ".."} for part in parts)


def _validate_node_id(node_id: str) -> None:
    if node_id == "root":
        return
    kind, sep, rest = node_id.partition(":")
    if not sep or kind not in {"domain", "file", "section", "bullet"} or not rest:
        raise KeyError(f"unknown memory tree node: {node_id}")
    if kind == "domain":
        if "/" in rest or "\\" in rest or rest in {".", ".."}:
            raise ValueError(f"unsafe memory tree domain: {rest!r}")
        return
    rel = rest
    if kind == "section":
        rel, sep, anchor = rest.rpartition("#")
        if not sep or not anchor:
            raise ValueError(f"invalid section node id: {node_id!r}")
    elif kind == "bullet":
        rel, sep, line = rest.rpartition(":")
        if not sep or not line.isdigit():
            raise ValueError(f"invalid bullet node id: {node_id!r}")
    if _path_is_unsafe(rel):
        raise ValueError(f"unsafe memory tree path: {rel!r}")


def _matches(node: dict[str, Any], query: str, tokens: list[str]) -> bool:
    haystack = " ".join(
        str(node.get(key) or "")
        for key in ("id", "label", "summary", "file_id", "ref", "kind")
    ).casefold()
    needle = query.strip().casefold()
    return bool(needle and needle in haystack) or all(token in haystack for token in tokens)


def _filtered(node: dict[str, Any], depth: int, query: str, tokens: list[str]) -> dict[str, Any] | None:
    if _matches(node, query, tokens):
        return _trim(node, depth)
    if depth <= 0:
        return None
    kept = []
    for child in node.get("children", []):
        branch = _filtered(child, depth - 1, query, tokens)
        if branch is not None:
            kept.append(branch)
    if not kept:
        return None
    out = _without_children(node)
    out["children"] = kept
    return out


def _project_zoom(node: dict[str, Any], depth: int, query: str) -> dict[str, Any]:
    query = query.strip()
    if not query:
        return _trim(node, depth)
    tokens = [token.casefold() for token in query.split() if token.strip()]
    out = _without_children(node)
    if depth <= 0:
        out["children"] = []
        return out
    kept = []
    for child in node.get("children", []):
        branch = _filtered(child, depth - 1, query, tokens)
        if branch is not None:
            kept.append(branch)
    out["children"] = kept
    return out


def zoom(
    root_dir: str | Path,
    node_id: str = "root",
    *,
    depth: int = 1,
    query: str = "",
) -> dict[str, Any]:
    """Zoom into one tree node, optionally filtering descendants by query."""
    depth = _validate_depth(depth, "depth")
    node_id = (node_id or "root").strip()
    _validate_node_id(node_id)
    full = _build_full(root_dir)
    nodes: dict[str, dict[str, Any]] = {}
    _index_nodes(full, nodes)
    node = nodes.get(node_id)
    if node is None:
        raise KeyError(f"unknown memory tree node: {node_id}")
    return _project_zoom(node, depth, query)


def render_markdown(node: dict[str, Any]) -> str:
    """Render one compact human-readable tree view."""
    heading = f"# {node.get('label', 'Memory')}"
    if node.get("summary"):
        heading += f" — {node['summary']}"
    lines = [heading]

    def walk(item: dict[str, Any], depth: int) -> None:
        indent = "  " * depth
        summary = str(item.get("summary") or "")
        suffix = f" — {summary}" if summary else ""
        lines.append(f"{indent}- {item.get('label', item.get('id', '?'))} `{item.get('id', '')}`{suffix}")
        for child in item.get("children", []):
            walk(child, depth + 1)

    for child in node.get("children", []):
        walk(child, 0)
    return "\n".join(lines)
