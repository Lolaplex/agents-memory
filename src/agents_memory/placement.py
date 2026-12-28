"""Where a memory write belongs — the ``kind`` → destination dispatch table.

``memory_file_for`` used to be a 130-line if-chain (F72). It is now an
ordered table of named resolvers, each returning a ``Path`` or ``None``
("not mine — keep dispatching"). Table order is the precedence order: the
first resolver that claims a request wins, exactly like the former chain.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PlacementRequest:
    """One normalized write-placement request."""

    kind: str
    name: str
    project: str
    collection: str
    base_dir: Path | None = None

    @property
    def user_root(self) -> Path:
        from . import store as _store

        return self.base_dir if self.base_dir is not None else _store._attr(
            "USER_MEMORY"
        )


def _lookup_project(req: PlacementRequest, slug: str):
    from . import store as _store

    return _store.projects_by_slug().get(slug)


def _require_project(req: PlacementRequest, slug: str):

    p = _lookup_project(req, slug)
    if not p:
        raise ValueError(f"unknown project '{slug}' — register it first")
    return p


def _resolve_fact(req: PlacementRequest) -> Path | None:
    from . import store as _store

    slug = req.project or req.name
    if slug:
        p = _lookup_project(req, slug)
        if p:
            _store.ensure_project_file(p)
            if p.path_obj.is_dir():
                p.memory_dir.mkdir(parents=True, exist_ok=True)
                return p.memory_dir / "facts.md"
            return (
                req.user_root
                / "notes"
                / "projects"
                / _store.slugify_name(slug)
                / "facts.md"
            )
    return req.user_root / f"{_store.slugify_name(req.name or 'facts')}.md"


def _resolve_scratch(req: PlacementRequest) -> Path | None:
    from . import store as _store

    if not (req.kind == "scratch" or req.collection == "scratch"):
        return None
    return (
        req.user_root
        / "notes"
        / "scratch"
        / f"{_store.slugify_name(req.name or 'captured')}.md"
    )


def _resolve_staging(req: PlacementRequest) -> Path | None:
    from . import store as _store

    if req.project:
        return None
    return (
        req.user_root / "staging" / f"{_store.slugify_name(req.name or 'captured')}.md"
    )


def _resolve_lifecycle(req: PlacementRequest) -> Path | None:
    from . import store as _store

    if not req.project:
        raise ValueError("proposed/implemented/rejected need project=")
    p = _require_project(req, req.project)
    _store.ensure_project_file(p)
    cls = req.collection or "architecture"
    if cls not in _store.NOTE_CLASSES:
        cls = _store.slugify_name(cls)
    folder = p.memory_dir / "notes" / req.kind / cls
    return _store.sequential_path(folder, req.name or "note")


def _resolve_artifact(req: PlacementRequest) -> Path | None:
    from . import store as _store

    slug = req.project or req.name
    p = _require_project(req, slug)
    _store.ensure_project_file(p)
    folder_name = _store.PROJECT_ARTIFACTS[req.kind]
    dest_dir = p.memory_dir / folder_name
    dest_dir.mkdir(parents=True, exist_ok=True)
    if folder_name == "staging":
        stem = (
            _store.slugify_name(req.name)
            if req.name and req.name != slug
            else "captured"
        )
        if stem in {"from-chats", "chats"}:
            stem = "from-chats"
        return dest_dir / f"{stem}.md"
    stem = (
        _store.slugify_name(req.name)
        if req.name and req.name != slug
        else folder_name.rstrip("s")
    )
    if folder_name in _store.SEQUENTIAL_FOLDERS:
        return _store.sequential_path(dest_dir, stem)
    return dest_dir / f"{stem}.md"


def _resolve_note(req: PlacementRequest) -> Path | None:
    from . import store as _store

    registered = _store.projects_by_slug()
    stem = _store.slugify_name(req.name) if req.name else "captured"
    if req.collection:
        coll = req.collection.strip()
        if coll in registered:
            return (
                req.user_root
                / "notes"
                / "projects"
                / _store.slugify_name(coll)
                / f"{stem}.md"
            )
        return req.user_root / "notes" / _store.slugify_name(coll) / f"{stem}.md"
    if req.project:
        return (
            req.user_root
            / "notes"
            / "projects"
            / _store.slugify_name(req.project)
            / f"{stem}.md"
        )
    return req.user_root / "notes" / "scratch" / f"{stem}.md"


def _resolve_preference(req: PlacementRequest) -> Path | None:
    from . import store as _store

    stem = _store.slugify_name(req.name or "preferences")
    if req.project:
        p = _lookup_project(req, req.project)
        if p:
            return p.memory_dir / "notes" / "preferences" / f"{stem}.md"
    return req.user_root / "notes" / "preferences" / f"{stem}.md"


def _resolve_rule(req: PlacementRequest) -> Path | None:
    from . import store as _store

    stem = _store.slugify_name(req.name or "rules")
    if req.project:
        p = _lookup_project(req, req.project)
        if p:
            return p.memory_dir / "notes" / "rules" / f"{stem}.md"
    return _store._attr("AGENTS_RULES") / f"{stem}.mdc"


def _resolve_convention(req: PlacementRequest) -> Path | None:
    from . import store as _store

    stem = _store.slugify_name(req.name or "conventions")
    if req.project:
        p = _lookup_project(req, req.project)
        if p:
            return p.memory_dir / "notes" / "conventions" / f"{stem}.md"
    return req.user_root / "notes" / "conventions" / f"{stem}.md"


def _resolve_project_link(req: PlacementRequest) -> Path | None:
    from . import store as _store

    slug = _store.slugify_name(req.name or req.project)
    p = _lookup_project(req, slug)
    if p:
        _store.ensure_project_file(p)
        return p.user_link_path
    return req.user_root / "projects" / slug / "README.md"


def _resolve_typed(req: PlacementRequest) -> Path | None:
    from . import store as _store

    stem = _store.slugify_name(req.name or req.project)
    return req.user_root / _store.KIND_FOLDERS[req.kind] / f"{stem}.md"


def _resolve_project_fallback(req: PlacementRequest) -> Path | None:
    """Any unclaimed kind still honors an explicit project= target."""
    from . import store as _store

    if not req.project:
        return None
    p = _require_project(req, req.project)
    _store.ensure_project_file(p)
    if p.path_obj.is_dir():
        p.memory_dir.mkdir(parents=True, exist_ok=True)
        return p.memory_dir / "facts.md"
    return (
        req.user_root
        / "notes"
        / "projects"
        / _store.slugify_name(req.project)
        / "facts.md"
    )


Resolver = Callable[[PlacementRequest], Path | None]

# (kind match, resolver) — evaluated in order; first non-None wins.
# `None` kinds means the resolver self-selects inside its body
# (scratch also claims collection=="scratch"; staging declines project=).
PLACEMENT_TABLE: list[tuple[frozenset | None, Resolver]] = [
    (frozenset({"fact", "facts"}), _resolve_fact),
    (None, _resolve_scratch),
    (frozenset({"staging", "captured"}), _resolve_staging),
]


def _placement_resolvers() -> list[tuple[frozenset | None, Resolver]]:
    """The full dispatch table — constant rows plus store-defined kind sets."""
    from . import store as _store

    return [
        *PLACEMENT_TABLE,
        (frozenset(_store.NOTE_LIFECYCLES), _resolve_lifecycle),
        (frozenset(_store.PROJECT_ARTIFACTS), _resolve_artifact),
        (frozenset({"note"}), _resolve_note),
        (frozenset({"preference", "preferences"}), _resolve_preference),
        (frozenset({"rule", "rules"}), _resolve_rule),
        (frozenset({"convention", "conventions"}), _resolve_convention),
        (frozenset({"project", "projects"}), _resolve_project_link),
        (frozenset(_store.KIND_FOLDERS), _resolve_typed),
        (None, _resolve_project_fallback),
    ]


def memory_file_for(
    kind: str = "",
    name: str = "",
    project: str = "",
    collection: str = "",
    base_dir: Path | None = None,
) -> Path:
    """Resolve where a fact belongs. ``base_dir`` overrides the user-store
    root for non-project writes (workspace vs user-plane routing)."""
    from . import store as _store

    kind = (kind or "").strip().lower()
    if kind == "notes":
        kind = "note"
    req = PlacementRequest(
        kind=kind,
        name=(name or "").strip(),
        project=(project or "").strip(),
        collection=(collection or "").strip().lower(),
        base_dir=base_dir,
    )
    for kinds, resolver in _placement_resolvers():
        if kinds is not None and req.kind not in kinds:
            continue
        path = resolver(req)
        if path is not None:
            return path
    raise ValueError(_store.KIND_HELP)
