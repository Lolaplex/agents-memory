"""Plane-aware source registry.

Built-in workspace sources activate automatically when their plane directories
exist: ``workspace-traces`` from ``<ws>/traces`` (or ``AGENTS_TRACES_DIR``),
``workspace-docs`` from ``<ws>/docs`` (or ``AGENTS_DOCS_PATH``), and one
``project-repo-docs`` adapter per registered project checkout. Project
adapters are derived only from verified project registrations — never from
arbitrary unverified paths.

``stores.json`` remains the seam for exotic/user-defined sources and is split
by plane: user-private config in the active user memory plane, workspace
config in ``<ws>/memory/stores.json`` or ``<ws>/stores.json``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .base import Store
from .docs import WorkspaceDocsStore
from .markdown import MarkdownStore
from .repo_docs import RepoDocsStore
from .traces import TracesStore

_KINDS = {
    "markdown": MarkdownStore,
    "repo-docs": RepoDocsStore,
    "traces": TracesStore,
    "docs": WorkspaceDocsStore,
}


def _memory_store_obj():
    from ..store import memory_store

    return memory_store()


def _mem_root() -> Path:
    from ..store import _attr

    return Path(_attr("USER_MEMORY"))


def _workspace_traces_root(ms) -> Path:
    raw = (os.environ.get("AGENTS_TRACES_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    traces = getattr(getattr(ms, "ws", None), "traces", None)
    if traces is not None:
        return Path(traces)
    return Path(ms.home) / "traces"


def _workspace_docs_root(ms) -> Path:
    raw = (os.environ.get("AGENTS_DOCS_PATH") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(ms.home) / "docs"


def _inside_any_user_plane(path: Path, ms) -> bool:
    users_root = getattr(getattr(ms.ws, "host", None), "users_dir", None)
    if users_root is None:
        return False
    try:
        users_res = Path(users_root).resolve()
        path_res = Path(path).expanduser().resolve()
        return path_res.is_relative_to(users_res)
    except (OSError, RuntimeError, ValueError):
        return False


def _nonactive_user_plane_error(path: Path, *, plane: str, ms) -> str:
    """Refusal when a configured source resolves inside a non-active user plane.

    Plane labels are security claims, not conveniences: a workspace-visible
    adapter must never re-export bytes from any private ``<host>/users/<uid>``
    tree, and a user-private adapter may point only at the active actor plane.
    Explicit non-user paths outside the host user directory remain valid
    user-defined stores.
    """
    try:
        users_root = getattr(getattr(ms.ws, "host", None), "users_dir", None)
        if users_root is None:
            return ""
        users_res = Path(users_root).resolve()
        path_res = path.expanduser().resolve()
    except (OSError, RuntimeError):
        return ""
    try:
        inside_users = path_res.is_relative_to(users_res)
    except ValueError:
        inside_users = False
    if not inside_users:
        return ""
    if plane == "workspace":
        return "configured workspace store path is inside a private user plane"
    active = getattr(ms, "user_plane", None)
    try:
        active_root = Path(active.dir).resolve() if active is not None else None
    except (OSError, RuntimeError):
        active_root = None
    if active_root is None:
        return "configured user store path has no active user plane"
    try:
        if path_res.is_relative_to(active_root):
            return ""
    except ValueError:
        pass
    return "configured user store path is inside a non-active user plane"


def _instantiate(spec: dict[str, Any], *, plane: str, ms=None) -> Store | dict[str, Any]:
    kind, name = spec.get("kind", ""), spec.get("name", "")
    cls = _KINDS.get(kind)
    if cls is None:
        return {
            "name": name or "?",
            "kind": "error",
            "plane": plane,
            "project": "",
            "error": f"unknown store kind {kind!r}",
        }
    path = spec.get("path", "")
    if not path:
        return {
            "name": name or kind,
            "kind": "error",
            "plane": plane,
            "project": "",
            "error": "store spec missing path",
        }
    path_obj = Path(path).expanduser()
    if ms is not None:
        boundary_error = _nonactive_user_plane_error(path_obj, plane=plane, ms=ms)
        if boundary_error:
            return {
                "name": name or kind,
                "kind": "error",
                "plane": plane,
                "project": "",
                "error": boundary_error,
            }
    project = str(spec.get("project") or "") if plane == "project" else ""
    try:
        return cls(path_obj, name=name or kind, plane=plane, project=project)  # type: ignore[call-arg]
    except TypeError:
        # Backward compatibility for third-party adapters with the original
        # ``(path, name=)`` constructor.
        obj = cls(path_obj, name=name or kind)  # type: ignore[call-arg]
        try:
            obj.plane = plane
            obj.project = project
        except Exception:
            pass
        return obj


def _read_config(path: Path, *, plane: str, ms=None) -> list[Store | dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return [{
            "name": path.name,
            "kind": "error",
            "plane": plane,
            "project": "",
            "error": str(e),
        }]
    return [_instantiate(spec, plane=plane, ms=ms) for spec in data.get("stores", [])]


def automatic_stores(ms=None) -> list[Store]:
    """Built-in adapters that require no ``stores.json``."""
    ms = ms or _memory_store_obj()
    out: list[Store] = []

    # Legacy unit harnesses patch USER_MEMORY to a detached temporary root
    # while leaving the host workspace untouched. Do not leak the real
    # workspace's traces/docs into those harnesses; explicit env roots still
    # activate because they are deliberate test/production configuration.
    detached_legacy_memory = False
    try:
        mem_root = Path(_mem_root()).resolve()
        detached_legacy_memory = mem_root not in {
            Path(ms.user_memory).resolve(),
            Path(ms.workspace_memory).resolve(),
        }
    except OSError:
        detached_legacy_memory = False

    traces_root = _workspace_traces_root(ms)
    if traces_root.is_dir() and not _inside_any_user_plane(traces_root, ms) and (
        (os.environ.get("AGENTS_TRACES_DIR") or "").strip() or not detached_legacy_memory
    ):
        out.append(TracesStore(traces_root, name="workspace-traces", plane="workspace"))

    docs_root = _workspace_docs_root(ms)
    if docs_root.is_dir() and not _inside_any_user_plane(docs_root, ms) and (
        (os.environ.get("AGENTS_DOCS_PATH") or "").strip() or not detached_legacy_memory
    ):
        out.append(WorkspaceDocsStore(docs_root, name="workspace-docs"))

    if detached_legacy_memory and not (mem_root / "PROJECTS.md").is_file():
        return out

    try:
        from ..store import parse_projects

        projects = parse_projects()
    except Exception:
        projects = []
    from ..store import path_in_nonactive_user_plane

    for proj in projects:
        try:
            if path_in_nonactive_user_plane(proj.path_obj, ms):
                continue
            root = proj.path_obj
            if not root.is_dir():
                continue
            root = root.resolve()
        except OSError:
            continue
        out.append(
            RepoDocsStore(
                root,
                name=f"project-repo-docs/{proj.slug}",
                plane="project",
                project=proj.slug,
            )
        )
    return out


def configured_stores(ms=None) -> list[Store | dict[str, Any]]:
    """Plane-split configured stores. Missing configs are simply absent."""
    ms = ms or _memory_store_obj()
    out: list[Store | dict[str, Any]] = []
    from ..store import _planeless_shared_workspace

    planeless_shared = _planeless_shared_workspace(ms)
    user_cfg = None if planeless_shared else _mem_root() / "stores.json"
    if user_cfg is not None:
        out.extend(_read_config(user_cfg, plane="user", ms=ms))

    workspace_cfgs: list[Path] = []
    try:
        workspace_cfgs.append(Path(ms.workspace_memory) / "stores.json")
        workspace_cfgs.append(Path(ms.home) / "stores.json")
    except Exception:
        pass
    seen_cfg: set[str] = set()
    if user_cfg is not None:
        try:
            seen_cfg.add(os.path.normcase(os.path.abspath(str(user_cfg))))
        except OSError:
            pass
    for cfg in workspace_cfgs:
        key = os.path.normcase(os.path.abspath(str(cfg)))
        if key in seen_cfg:
            continue
        seen_cfg.add(key)
        out.extend(_read_config(cfg, plane="workspace", ms=ms))
    return out


def list_stores(*, include_automatic: bool = True) -> list[Store | dict[str, Any]]:
    """Resolved stores; unreadable/misconfigured entries become refusal dicts."""
    ms = _memory_store_obj()
    from ..store import _planeless_shared_workspace

    memory_plane = "workspace" if _planeless_shared_workspace(ms) else "user"
    stores: list[Store | dict[str, Any]] = [
        MarkdownStore(_mem_root(), plane=memory_plane)
    ]
    if include_automatic:
        stores.extend(automatic_stores(ms))
    stores.extend(configured_stores(ms))
    return stores


def get_store(name: str) -> Store | dict[str, Any] | None:
    for s in list_stores():
        if (getattr(s, "name", None) or s.get("name")) == name:
            return s
    return None


def adapter_plane(store: Store | dict[str, Any]) -> str:
    if isinstance(store, dict):
        return str(store.get("plane") or "")
    return str(getattr(store, "plane", "") or "")


def adapter_project(store: Store | dict[str, Any]) -> str:
    if isinstance(store, dict):
        return str(store.get("project") or "")
    return str(getattr(store, "project", "") or "")


def user_plane_legally_visible(ms=None) -> bool:
    """True only for the active actor/user plane — never ambient shared-room owner state."""
    ms = ms or _memory_store_obj()
    if ms.is_shared_workspace and ms.user_plane is None:
        return False
    return True


def store_visible(
    source: Store | dict[str, Any],
    *,
    scope: str = "",
    project: str = "",
    user_visible: bool = True,
) -> bool:
    """Strict plane isolation predicate used by search fan-out."""
    plane = adapter_plane(source)
    slug = adapter_project(source)
    token = (project or "").strip()
    all_projects = token in {"*", "all"}
    if plane == "memory":
        plane = "user"
    if scope == "user":
        return plane == "user" and user_visible
    if scope == "workspace":
        return plane == "workspace"
    if scope == "project":
        return plane == "project" and (not token or all_projects or slug == token)
    if scope == "all":
        if plane == "user":
            return user_visible
        return plane in {"workspace", "project"}
    # Default plane-pure union: workspace plus the legally active user plane.
    # Project sources enter only through an explicit project token.
    if plane == "workspace":
        return True
    if plane == "user":
        return user_visible
    if plane == "project" and token:
        return all_projects or slug == token
    return False
