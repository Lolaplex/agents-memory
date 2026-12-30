"""Workspace docs store: agents-docs markdown sections as a retrieval source."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .repo_docs import _terms

_MAX_SNIPPET = 500


def _clip(text: str, limit: int = _MAX_SNIPPET) -> str:
    clean = re.sub(r"\s+", " ", text.strip())
    return clean[:limit]


class WorkspaceDocsStore:
    """Header-section search over ``<ws>/docs``.

    Uses ``agents_docs.engine.DocsEngine`` when that optional package is
    installed. Without it, a small stdlib markdown section scanner provides
    the same hit shape: breadcrumb header, docset, file, line, snippet.
    """

    kind = "docs"
    plane = "workspace"
    project = ""

    def __init__(
        self,
        docs_root: Path | str,
        name: str = "workspace-docs",
        *,
        plane: str = "workspace",
        project: str = "",
    ) -> None:
        self.root = Path(docs_root)
        self.name = name
        self.plane = plane
        self.project = project

    def _engine_hits(self, query: str, limit: int) -> list[dict[str, Any]] | None:
        try:
            from agents_docs.engine import DocsEngine
            from agents_docs.store import DocsStore
        except ImportError:
            return None
        engine = DocsEngine(store=DocsStore(self.root))
        detailed = engine.search_detailed("all", query, top_k=max(1, limit))
        hits: list[dict[str, Any]] = []
        for row in detailed.get("results", []):
            docset = str(row.get("docset") or "")
            rel = str(row.get("file") or "")
            line = int(row.get("line") or 0)
            file_id = f"{docset}/{rel}" if docset and rel and not rel.startswith(docset + "/") else rel
            hits.append({
                "id": f"docs:{docset}/{rel}:{line}",
                "store": self.name,
                "source": "docs",
                "plane": self.plane,
                "project": "",
                "file": file_id,
                "line": line,
                "text": _clip(str(row.get("snippet") or ""), 200),
                "snippet": _clip(str(row.get("snippet") or "")),
                "header": str(row.get("header") or ""),
                "docset": docset,
                "score": row.get("score", 0.0),
                "matched_terms": row.get("matched_terms") or [],
                "provenance": {"source": "agents-docs"},
                "read_ref": f"docs:{docset}/{rel}#L{line}",
            })
        return hits

    @staticmethod
    def _sections(path: Path, root: Path) -> list[dict[str, Any]]:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        try:
            rel_root = path.relative_to(root).as_posix()
        except ValueError:
            rel_root = path.name
        docset = rel_root.split("/", 1)[0] if "/" in rel_root else path.stem
        try:
            rel_doc = path.relative_to(root / docset).as_posix()
        except ValueError:
            rel_doc = path.name
        sections: list[dict[str, Any]] = []
        stack: list[tuple[int, str]] = []
        header = path.stem
        start = 1
        body: list[str] = []

        def flush(end_line: int) -> None:
            text = "\n".join(body).strip()
            if text:
                sections.append({
                    "docset": docset,
                    "rel": rel_doc,
                    "root_rel": rel_root,
                    "header": header,
                    "line": start,
                    "text": text,
                    "end": end_line,
                })

        for idx, line in enumerate(lines, 1):
            match = re.match(r"^(#{1,6})\s+(.*)$", line)
            if match:
                flush(idx - 1)
                level = len(match.group(1))
                title = match.group(2).strip()
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, title))
                header = " > ".join(item[1] for item in stack)
                start = idx
                body = [line]
            else:
                body.append(line)
        flush(len(lines))
        return sections

    def _fallback_hits(self, query: str, limit: int) -> list[dict[str, Any]]:
        q = query.lower().strip()
        terms = _terms(q)
        scored: list[tuple[float, dict[str, Any]]] = []
        for path in sorted(self.root.rglob("*.md")):
            if not path.is_file():
                continue
            try:
                rel_parts = path.relative_to(self.root).parts
            except ValueError:
                continue
            if any(part.startswith(".") for part in rel_parts):
                continue
            for sec in self._sections(path, self.root):
                hay = (sec["header"] + "\n" + sec["text"]).lower()
                score = (12.0 if q and q in hay else 0.0) + sum(
                    1.0 for term in terms if term in hay
                )
                if sec["header"].lower().find(q) >= 0 and q:
                    score += 8.0
                if score <= 0:
                    continue
                line = int(sec["line"])
                hit = {
                    "id": f"docs:{sec['docset']}/{sec['rel']}:{line}",
                    "store": self.name,
                    "source": "docs",
                    "plane": self.plane,
                    "project": "",
                    "file": sec["root_rel"],
                    "line": line,
                    "text": _clip(sec["text"], 200),
                    "snippet": _clip(sec["text"]),
                    "header": sec["header"],
                    "docset": sec["docset"],
                    "score": round(score, 3),
                    "provenance": {"source": "stdlib-markdown-sections"},
                    "read_ref": f"docs:{sec['docset']}/{sec['rel']}#L{line}",
                }
                scored.append((score, hit))
        scored.sort(key=lambda item: (-item[0], item[1]["file"], item[1]["line"]))
        return [hit for _score, hit in scored[: max(1, limit)]]

    def search(
        self,
        query: str,
        limit: int = 20,
        *,
        since: str = "",
        until: str = "",
    ) -> list[dict[str, Any]]:
        hits = self._engine_hits(query, limit)
        if hits is not None:
            return hits[: max(1, limit)]
        return self._fallback_hits(query, limit)

    def status(self) -> dict[str, Any]:
        files = sum(1 for p in self.root.rglob("*.md") if p.is_file()) if self.root.is_dir() else 0
        return {
            "name": self.name,
            "kind": self.kind,
            "plane": self.plane,
            "project": "",
            "files": files,
            "root": str(self.root),
        }
