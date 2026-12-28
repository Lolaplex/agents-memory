"""Per-query context every lane reads — scope, snapshot, scoped file list."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass
class SearchContext:
    """Everything resolved once per query, before any lane runs."""

    query: str            # raw query text
    q: str                # lowered, stripped — for substring matching
    token: str            # resolved project token ("" or slug or SEARCH_ALL)
    scope: str            # "", "workspace", "user", "project", "all"
    limit: int            # normalized >=1
    snap: object          # CorpusSnapshot — typed loosely to avoid import cycle
    scan: list[tuple[str, Path]]  # (file_id, path) pairs, canonical-first order


def build_context(
    query: str,
    *,
    project: str = "",
    limit: int = 20,
    scope: str = "",
) -> SearchContext:
    """Validate inputs, resolve the store/scope, and take one corpus view."""
    from .. import store as _store
    from ..sources import corpus_snapshot

    scope = (scope or "").strip().lower()
    if scope not in _store._SEARCH_SCOPES:
        raise ValueError(f"invalid search scope: {scope!r}")
    ms = _store.memory_store()
    if ms.is_shared_workspace and scope == "user" and ms.user_plane is None:
        raise PermissionError("user memory is disabled in shared workspaces")
    limit = max(1, limit)
    q = query.lower().strip()
    token = _store.resolve_search_project(project)
    snap = corpus_snapshot()
    files = _store._scoped_search_files(ms, scope, token)
    idents = _store._bulk_memory_file_ids(files, ms)
    # Source files scan before generated projection copies (stable sort): when
    # both representations of one entity match, the source hit must win the
    # merge regardless of filename ordering noise.
    scan = sorted(
        zip(idents, files),
        key=lambda t: _store.canonical_entity_key(t[0]) != t[0],
    )
    return SearchContext(
        query=query,
        q=q,
        token=token,
        scope=scope,
        limit=limit,
        snap=snap,
        scan=scan,
    )


def entry_for(ctx: SearchContext, path: Path):
    """Snapshot row for ``path`` — carries the zero-syscall mtime signature."""
    return ctx.snap.by_path.get(os.path.normcase(os.path.abspath(path)))
