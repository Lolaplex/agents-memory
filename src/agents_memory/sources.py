"""Corpus source registry — one filesystem walk shared by all retrieval lanes.

Previously every ``search_memory`` query walked the memory roots three-plus
times (exact-scan file list, FTS staleness, merge-tree staleness) and stat()ed
every markdown file once per lane — agents-brain#6 (~25s on a 30k-file corpus,
~300k syscalls).

The snapshot captures every plane root's markdown files in ONE ``os.scandir``
pass. Entries carry ``doc_id``, ``mtime_ns`` and ``size`` so index staleness,
the merge-tree check and the line cache all validate from the same evidence
without extra syscalls.

Freshness contract: ``AGENTS_MEMORY_CORPUS_TTL`` seconds (default 2.0) bounds
how stale the snapshot can be for files edited *outside* this process; writes
through ``_persist_memory_file`` / ``_index_remove`` invalidate immediately.
Reads always see file content at least as fresh as the snapshot.
"""

from __future__ import annotations

import os
import stat as _stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, NamedTuple, Optional, Tuple

_TTL_ENV = "AGENTS_MEMORY_CORPUS_TTL"
_DEFAULT_TTL = 2.0
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


class IndexSource(NamedTuple):
    """One markdown source for derived indexes — tuple-compatible with the
    legacy ``(doc_id, path, project)`` rows, plus the walk-captured mtime."""

    doc_id: str
    path: Path
    project: str
    mtime_ns: int = 0


@dataclass(frozen=True)
class SourceEntry:
    """One markdown file in the corpus with its walk-captured stat evidence."""

    doc_id: str          # user/…, workspace/…, project/<slug>/…
    path: Path           # lexical root-joined path (matches walk semantics)
    plane: str           # "user" | "workspace" | "project"
    project: str         # slug for project-plane entries, else ""
    rel: str             # posix path under its plane root
    parts: Tuple[str, ...]
    mtime_ns: int
    size: int


@dataclass
class CorpusSnapshot:
    generation: int
    taken_at: float
    entries: Tuple[SourceEntry, ...]
    roots: Tuple[_Root, ...] = ()
    by_id: Dict[str, SourceEntry] = field(default_factory=dict)
    by_path: Dict[str, SourceEntry] = field(default_factory=dict)
    project_extras: Tuple[Tuple[str, Path], ...] = ()  # (slug, detail_path)


@dataclass(frozen=True)
class _Root:
    root: Path
    plane: str
    prefix: str
    project: str


_snapshot: Optional[CorpusSnapshot] = None
_dirty = True
_dirs_fp = 0


def _dirs_fingerprint(roots: List[_Root]) -> int:
    """Structural change probe: count + max mtime_ns over all directories.

    Directory mtimes move on create/delete/rename inside them, so a new or
    removed file is caught here in O(dirs) instead of O(files). In-place
    content edits to existing files are bounded by the snapshot TTL —
    internal writes invalidate immediately via ``invalidate_path``.
    """
    dir_count = 0
    file_count = 0
    newest = 0
    for r in roots:
        stack: List[Path] = [r.root]
        while stack:
            d = stack.pop()
            try:
                st_d = d.stat()
            except OSError:
                continue
            dir_count += 1
            newest = max(newest, st_d.st_mtime_ns)
            try:
                with os.scandir(d) as it:
                    entries = list(it)
            except OSError:
                continue
            for e in entries:
                if e.is_dir(follow_symlinks=False):
                    if e.name != ".index" and not (
                        getattr(
                            e.stat(follow_symlinks=False), "st_file_attributes", 0
                        )
                        & _FILE_ATTRIBUTE_REPARSE_POINT
                    ):
                        stack.append(Path(d) / e.name)
                else:
                    file_count += 1
    return (dir_count << 48) ^ (file_count << 20) ^ (newest & ((1 << 20) - 1))


def _ttl() -> float:
    try:
        return float(os.environ.get(_TTL_ENV, "") or _DEFAULT_TTL)
    except ValueError:
        return _DEFAULT_TTL


def invalidate_corpus() -> None:
    """Next ``corpus_snapshot()`` re-walks — called by store write paths."""
    global _dirty
    _dirty = True


def invalidate_path(path: Path) -> None:
    """Dirty the corpus when ``path`` lives under a corpus root.

    Hooked from low-level write primitives so every file mutation —
    memory note, project README, staging file — drops the cached snapshot
    regardless of which API surface performed it.
    """
    global _dirty
    if _dirty:
        return
    if _snapshot is None:
        _dirty = True
        return
    for r in _snapshot.roots:
        try:
            Path(path).relative_to(r.root)
            _dirty = True
            return
        except ValueError:
            continue


def _scan_markdown(root: Path) -> Iterator[Tuple[Path, os.stat_result]]:
    """Recursive scandir walk yielding ``(path, lstat_result)`` for .md files.

    DirEntry stat is taken from the directory listing — zero extra syscalls
    per entry on Windows, one lstat per entry elsewhere. Skips reparse/link
    targets, same contract as ``walksafe._walk_files``.
    """
    stack: List[Path] = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                entries = list(it)
        except OSError:
            continue
        entries.sort(key=lambda e: e.name)
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if _stat.S_ISLNK(st.st_mode) or (
                getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
            ):
                continue
            if _stat.S_ISDIR(st.st_mode):
                stack.append(Path(d) / e.name)
            elif e.name.lower().endswith(".md"):
                yield Path(d) / e.name, st


def _plane_roots() -> Tuple[List[_Root], List[Tuple[str, Path]]]:
    """Which roots exist right now — reuses the same plane predicates the
    file iterators apply, so the snapshot mirrors them exactly."""
    from . import store as _store

    ms = _store.memory_store()
    roots: List[_Root] = []
    extras: List[Tuple[str, Path]] = []
    if not _store._planeless_shared_workspace(ms):
        roots.append(
            _Root(Path(_store._attr("USER_MEMORY")), "user", "user", "")
        )
        if ms.has_split_user_plane:
            roots.append(
                _Root(Path(ms.workspace_memory), "workspace", "workspace", "")
            )
    else:
        roots.append(
            _Root(Path(ms.workspace_memory), "workspace", "workspace", "")
        )
    for proj in _store.parse_projects():
        if _store.path_in_nonactive_user_plane(proj.memory_dir):
            continue
        if proj.path_obj.is_dir():
            roots.append(
                _Root(
                    proj.path_obj / ".agents" / "memory",
                    "project",
                    f"project/{proj.slug}",
                    proj.slug,
                )
            )
        elif proj.detail_path.exists():
            extras.append((proj.slug, proj.detail_path))
    return roots, extras


def _roots_key(roots: List[_Root]) -> Tuple[str, ...]:
    return tuple(sorted(os.path.normcase(str(r.root)) for r in roots))


def _build_snapshot(generation: int) -> CorpusSnapshot:
    roots, extras = _plane_roots()
    entries: List[SourceEntry] = []
    seen_ids: set[str] = set()
    for r in roots:
        if not r.root.is_dir():
            continue
        scanned = sorted(_scan_markdown(r.root), key=lambda t: str(t[0]))
        for path, st in scanned:
            try:
                rel = path.relative_to(r.root)
            except ValueError:
                continue
            rel_posix = rel.as_posix()
            doc_id = f"{r.prefix}/{rel_posix}"
            if doc_id in seen_ids:
                continue
            seen_ids.add(doc_id)
            entries.append(
                SourceEntry(
                    doc_id=doc_id,
                    path=path,
                    plane=r.plane,
                    project=r.project,
                    rel=rel_posix,
                    parts=rel.parts,
                    mtime_ns=st.st_mtime_ns,
                    size=st.st_size,
                )
            )
    snap = CorpusSnapshot(
        generation=generation,
        taken_at=time.monotonic(),
        entries=tuple(entries),
        roots=tuple(roots),
        by_id={e.doc_id: e for e in entries},
        by_path={os.path.normcase(os.path.abspath(e.path)): e for e in entries},
        project_extras=tuple(extras),
    )
    return snap


def corpus_snapshot(force: bool = False) -> CorpusSnapshot:
    """The current corpus view — re-walks on TTL expiry, invalidation, a
    root-set change, or a directory-structure change (new/removed files)."""
    global _snapshot, _dirty, _dirs_fp
    if not force and not _dirty and _snapshot is not None:
        if (time.monotonic() - _snapshot.taken_at) < _ttl():
            roots, _extras = _plane_roots()
            if _roots_key(list(_snapshot.roots)) != _roots_key(roots):
                pass
            elif _dirs_fingerprint(roots) == _dirs_fp:
                return _snapshot
    generation = (_snapshot.generation + 1) if _snapshot is not None else 1
    _snapshot = _build_snapshot(generation)
    _dirs_fp = _dirs_fingerprint(list(_snapshot.roots))
    _dirty = False
    return _snapshot


def iter_index_sources(plane: str = "all") -> List[IndexSource]:
    """Snapshot-backed ``index.iter_index_sources``: ``(doc_id, path, project,
    mtime_ns)`` rows, skipping ``.index``/``export``/``mirror`` dirs.

    ``plane`` selects the slice exactly like the legacy implementation:
    ``user`` = user+project rows, ``workspace`` = workspace rows, ``all`` =
    workspace+user+project with workspace last (deduped by doc_id).
    """
    snap = corpus_snapshot()
    entries = snap.entries
    if plane == "user":
        wanted = [e for e in entries if e.plane in ("user", "project")]
    elif plane == "workspace":
        wanted = [e for e in entries if e.plane == "workspace"]
    else:
        user_rows = [e for e in entries if e.plane in ("user", "project")]
        seen = {e.doc_id for e in user_rows}
        wanted = user_rows + [
            e for e in entries if e.plane == "workspace" and e.doc_id not in seen
        ]
    out: List[IndexSource] = []
    for e in wanted:
        if any(part in (".index", "export", "mirror") for part in e.parts):
            continue
        out.append(IndexSource(e.doc_id, e.path, e.project, e.mtime_ns))
    return out


def memory_files_for(plane: str, slug: str = "") -> List[Path]:
    """Snapshot-backed file lists for the iter_*_memory_files family.

    ``plane`` is "user" | "workspace" | "project"; mirrors the legacy
    filters: user/workspace exclude ``mirror`` dirs, project excludes nothing
    and gains ``detail_path`` stubs for projects without a memory dir.
    """
    snap = corpus_snapshot()
    if plane == "project":
        out = [
            e.path
            for e in snap.entries
            if e.plane == "project" and (not slug or e.project == slug)
        ]
        out.extend(
            path for s, path in snap.project_extras if not slug or s == slug
        )
        return out
    return [
        e.path
        for e in snap.entries
        if e.plane == plane and "mirror" not in e.parts
    ]
