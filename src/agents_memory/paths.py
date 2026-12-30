"""Memory-id ↔ filesystem-path resolution — the security boundary.

``file_id`` maps a path to its plane-namespaced id (``user/…``,
``workspace/…``, ``workspace-rules/…``, ``rules/…``, ``project/<slug>/…``).
``resolve_memory_path`` is the inverse — every rooted prefix is confined:
``..`` escapes, absolute paths outside known roots, and generated
``projection/`` trees are refused loudly. ``_confine`` is the shared
join+escape check.
"""

from __future__ import annotations

from pathlib import Path


def _attr(name: str):
    from . import store as _store

    return _store._attr(name)


def _ms():
    from . import store as _store

    return _store.memory_store()


def file_id(path: Path) -> str:
    from . import store as _store

    path = path.resolve()
    ms = _ms()
    if ms.has_split_user_plane or _store._planeless_shared_workspace(ms):
        try:
            rel = path.relative_to(ms.workspace_memory.resolve())
            return f"workspace/{rel.as_posix()}"
        except ValueError:
            pass
    try:
        rel = path.relative_to(_attr("USER_MEMORY").resolve())
        return f"user/{rel.as_posix()}"
    except ValueError:
        pass
    if ms.has_split_user_plane:
        try:
            rel = path.relative_to(ms.workspace_rules.resolve())
            return f"workspace-rules/{rel.as_posix()}"
        except ValueError:
            pass
    try:
        rel = path.relative_to(_attr("AGENTS_RULES").resolve())
        return f"rules/{rel.as_posix()}"
    except ValueError:
        pass
    for p in _store.parse_projects():
        if not p.path_obj.is_dir():
            continue
        root = (p.path_obj / ".agents" / "memory").resolve()
        try:
            rel = path.relative_to(root)
            return f"project/{p.slug}/{rel.as_posix()}"
        except ValueError:
            continue
    return path.as_posix()


def _confine(base: Path, rel: str, root: str) -> Path:
    """Join ``rel`` under ``base``; refuse loudly on any escape (../, abs)."""
    try:
        base_res = base.resolve()
    except OSError:
        base_res = base.absolute()
    try:
        target = (base_res / rel).resolve()
    except (OSError, RuntimeError) as e:
        raise ValueError(f"memory path {rel!r} escapes root {root}: {e}")
    if not target.is_relative_to(base_res):
        raise ValueError(f"memory path {rel!r} escapes root {root}")
    return target


def _confine_rules_path(base: Path, rel: str, root: str) -> Path:
    """Confine a rules memory id, reserving the generated overlay tree."""
    from agents_workspace.fileoverlay import is_projection_part

    first = rel.replace("\\", "/").split("/", 1)[0]
    if is_projection_part(first):
        raise ValueError(
            f"memory path {rel!r} escapes root {root}: projection is generated"
        )
    return _confine(base, rel, root)


def _check_absolute_target(target: Path, rel: str) -> Path:
    """Privacy gate for absolute inputs: the active user plane is the only
    user plane this process may resolve; known roots must contain it."""
    from . import store as _store

    ms = _ms()
    users_root = getattr(ms.ws.host, "users_dir", None)
    if users_root is not None:
        try:
            users_root_res = Path(users_root).resolve()
        except OSError:
            users_root_res = Path(users_root).absolute()
        if target.is_relative_to(users_root_res):
            allowed = False
            if ms.user_plane is not None:
                try:
                    actor_root = ms.user_plane.dir.resolve()
                except OSError:
                    actor_root = None
                allowed = actor_root is not None and target.is_relative_to(
                    actor_root
                )
            if not allowed:
                raise ValueError(f"memory path {rel!r} escapes every store root")
    bases = [_attr("USER_MEMORY"), _attr("AGENTS_RULES")]
    if ms.has_split_user_plane:
        bases.extend([ms.workspace_memory, ms.workspace_rules])
    bases.extend(p.memory_dir for p in _store.parse_projects())
    rules_bases = set()
    try:
        rules_bases.add(_attr("AGENTS_RULES").resolve())
        if ms.has_split_user_plane:
            rules_bases.add(ms.workspace_rules.resolve())
    except OSError:
        pass
    for base in bases:
        try:
            base_res = base.resolve()
            if target.is_relative_to(base_res):
                if base_res in rules_bases:
                    from agents_workspace.fileoverlay import is_projection_part

                    try:
                        first = target.relative_to(base_res).parts[0]
                    except (ValueError, IndexError):
                        first = ""
                    if is_projection_part(first):
                        raise ValueError(
                            f"memory path {rel!r} escapes every store root: "
                            "projection is generated"
                        )
                return target
        except OSError:
            continue
    raise ValueError(f"memory path {rel!r} escapes every store root")


def resolve_memory_path(rel: str) -> Path:
    from . import store as _store

    rel = rel.strip()
    if rel.startswith("memory:"):
        rel = rel[len("memory:"):].strip()
    rel = rel.replace("\\", "/")
    # Absolute check before any slash normalization: on POSIX a leading "/" is
    # the absolute marker. Stripping it first smuggles outside paths through as
    # false relatives and double-joins legit ones under the user root.
    raw = Path(rel)
    if raw.is_absolute() or rel.startswith("/"):
        target = raw.resolve()
        return _check_absolute_target(target, rel)
    rel = rel.lstrip("/")
    if rel in ("user/USER.md", "USER.md", "user.md"):
        return _attr("USER_MD")
    if rel in ("user/PROJECTS.md", "PROJECTS.md", "projects.md"):
        return _attr("PROJECTS_MD")
    if rel in ("user/scan.json", "scan.json"):
        return _attr("SCAN_JSON")
    if rel in ("user/ingest.json", "ingest.json"):
        return _attr("INGEST_JSON")
    if rel in ("user/active_skills.json", "active_skills.json"):
        from .skills import active_skills_path

        return active_skills_path()
    if rel in ("user/profile.md", "profile.md"):
        return _attr("USER_MEMORY") / "profile.md"
    if rel.startswith("workspace/"):
        return _confine(
            _ms().workspace_memory, rel[len("workspace/") :], "workspace"
        )
    if rel.startswith("workspace-rules/"):
        return _confine_rules_path(
            _ms().workspace_rules,
            rel[len("workspace-rules/") :],
            "workspace-rules",
        )
    if rel.startswith("rules/"):
        return _confine_rules_path(
            _attr("AGENTS_RULES"), rel[len("rules/") :], "rules")
    if rel.startswith("user/"):
        return _confine(_attr("USER_MEMORY"), rel[len("user/") :], "user")
    if rel == "ws" or rel.startswith("ws/"):
        # The workspace dir is not a memory root: it holds mcp.json,
        # config.json, store.db, modules/, schedules/ — never reachable or
        # writable through memory tools.
        raise ValueError(f"memory path {rel!r} escapes every store root")
    if rel.startswith("project/"):
        rest = rel[len("project/") :]
        slug, _, inner = rest.partition("/")
        p = _store.projects_by_slug().get(slug)
        if not p:
            raise FileNotFoundError(rel)
        _store.assert_project_plane_accessible(p)
        if not inner:
            return p.detail_path
        return _confine(p.memory_dir, inner, f"project/{slug}")
    legacy = _confine(_attr("USER_MEMORY"), rel, "user")
    if legacy.exists():
        return legacy
    if rel.startswith("projects/"):
        slug = Path(rel).stem
        p = _store.projects_by_slug().get(slug)
        if p:
            _store.assert_project_plane_accessible(p)
            return p.detail_path
    if "/" in rel or "." in rel:
        return legacy
    raise FileNotFoundError(rel)


def _effective_rules_read_path(path: Path) -> Path | None:
    """Resolve rules reads through the sync union; writes never use this."""
    from agents_workspace.fileoverlay import (
        effective_file,
        read_projection_manifest,
        valid_overlay_rel,
    )

    try:
        ms = _ms()
    except Exception:
        return path
    bases = [_attr("AGENTS_RULES")]
    if ms.has_split_user_plane:
        bases.append(ms.workspace_rules)
    seen = set()
    try:
        target = path.resolve()
    except OSError:
        target = path
    for base in bases:
        try:
            base_res = base.resolve()
        except OSError:
            continue
        if base_res in seen:
            continue
        seen.add(base_res)
        try:
            rel = target.relative_to(base_res).as_posix()
        except ValueError:
            continue
        if not valid_overlay_rel(rel):
            return path
        effective = effective_file(base_res, rel)
        if effective is not None:
            return effective
        if rel in read_projection_manifest(base_res):
            return None
        return path
    return path
