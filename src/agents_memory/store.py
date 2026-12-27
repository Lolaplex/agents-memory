"""Local markdown memory store. No cloud.

Two layers, one retrieval:

- User: ``<ws>/memory`` — identity, project map, concepts/entities/workflows,
  project **links**, personal notes, chat index.
- Project: ``<repo>/.agents/memory`` — staging (inbox), research, sequential
  plans/tasks/waves/roadmap, decisions, lifecycle notes.

Search default is the user store; pass `project=` (or `*`) to include clones.
Chat bodies stay in product folders; only titles/paths are ingested.
`add_memory` requires kind+name (user taxonomy) or project= (in-tree notes).
AGENTS.md is the instruction file. Sync splices a closed
`<!-- agents-memory-sync -->` block; text outside the comments stays.
CLAUDE.md is bound to AGENTS.md only when it has no text outside that block.

Mutability contract: ``notes/rejected/`` is the sole freeze-policy signal.
``status: rejected`` frontmatter is descriptive/linted metadata, never a
bypassable write-policy side-channel. Public memory mutation paths must funnel
through ``_persist_memory_file()`` (or explicitly perform its refusal checks)
so verification, projection refusal, rejected freeze, indexing, and atomic
write behavior cannot diverge.

"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from agents_workspace import Workspace
except ImportError:
    Workspace = None  # type: ignore[assignment]

from . import PACKAGE_DIR, ROOT
from .receipt import MemoryReceipt, MemoryWriteVerificationError, verify_memory_write
from .filelock import CrossProcessFileLock
from .walksafe import _is_link_or_reparse, _walk_files


class _StandaloneHost:
    def __init__(self, host_dir: Path) -> None:
        self.dir = host_dir
        self.host_paths = host_dir / "host_paths.json"
        self.mcp_json = host_dir / "mcp.json"


class _StandaloneWorkspace:
    """Minimal workspace view used when agents-workspace is not installed."""

    def __init__(self, ws_dir: Path, host_dir: Path) -> None:
        self.id = ""
        self.host = _StandaloneHost(host_dir)
        self.dir = ws_dir
        mem = os.environ.get("AGENTS_MEMORY_DIR") or os.environ.get("AGENTS_MEMORY_PATH") or ""
        rules = os.environ.get("AGENTS_RULES_DIR") or ""
        skills = os.environ.get("AGENTS_SKILLS_DIR") or ""
        traces = os.environ.get("AGENTS_TRACES_DIR") or ""
        workdir = os.environ.get("AGENTS_WORKDIR") or ""
        self.memory = Path(mem).expanduser() if mem.strip() else ws_dir / "memory"
        self.rules = Path(rules).expanduser() if rules.strip() else ws_dir / "rules"
        self.skills = Path(skills).expanduser() if skills.strip() else ws_dir / "skills"
        self.traces = Path(traces).expanduser() if traces.strip() else ws_dir / "traces"
        self.workdir = Path(workdir).expanduser() if workdir.strip() else ws_dir / "work"
        self.claude = Path.home() / ".claude"

    @classmethod
    def from_env(cls) -> "_StandaloneWorkspace":
        raw_host = os.environ.get("AGENTS_HOST_DIR", "").strip()
        host_dir = Path(raw_host).expanduser() if raw_host else Path.home() / ".agents"
        raw_root = os.environ.get("AGENTS_WORKSPACE_ROOT", "").strip()
        ws_id = os.environ.get("AGENTS_WORKSPACE", "").strip()
        if raw_root:
            ws_dir = Path(raw_root).expanduser()
        elif ws_id:
            ws_dir = host_dir / "workspaces" / ws_id
        else:
            ws_dir = _owner_dir(host_dir) or host_dir
        return cls(ws_dir, host_dir)


def _owner_dir(host_dir: Path) -> Path | None:
    """The owner's own folder, or ``None`` on a host without user folders.

    Without agents-workspace this module used to start a second, blank profile
    in ``<host>/memory`` next to the real one.
    """
    try:
        config = json.loads((host_dir / "agents.json").read_text(encoding="utf-8"))
        uid = str(config.get("owner_user") or "")
    except (OSError, ValueError, AttributeError):
        return None
    user_dir = host_dir / "users" / uid
    if not uid or Path(uid).name != uid or not (user_dir / "user.json").is_file():
        return None
    return user_dir


def _explicit_memory_path() -> bool:
    return bool(
        (os.environ.get("AGENTS_MEMORY_DIR") or "").strip()
        or (os.environ.get("AGENTS_MEMORY_PATH") or "").strip()
    )


def _current_workspace(workspace: "Workspace | None" = None):
    if workspace is not None:
        return workspace
    if Workspace is not None:
        if (os.environ.get("AGENTS_WORKSPACE") or "").strip():
            # Explicit workspace id: fail closed on unknown ids.
            return Workspace.from_env()
        if _explicit_memory_path():
            # Explicit memory path override: honor it without ever calling
            # select_workspace(), which raises on multi-workspace hosts.
            return _StandaloneWorkspace.from_env()
        try:
            from agents_workspace import Host

            host = Host.from_env()
            if Workspace._is_legacy_root(host.dir):
                # Pre-migration host: legacy domains live at the host level.
                return Workspace.from_env()
            ws = host.resolve_entry_workspace()
            from dataclasses import replace as _dc_replace

            workdir = Workspace._workdir_from_env(os.environ, ws.dir)
            return _dc_replace(
                ws,
                workdir=workdir,
                source_env=dict(os.environ),
                apply_overrides=True,
            )
        except ValueError:
            # Never crash module import on a broken host layout.
            return _StandaloneWorkspace.from_env()
    return _StandaloneWorkspace.from_env()


def _resolve_user_plane(ws):
    """The initialized user plane for ``ws``, or ``None``.

    ``AGENTS_MEMORY_DIR``/``AGENTS_MEMORY_PATH`` scope the workspace memory
    root; they are not user-plane privacy signals and never suppress user-plane
    resolution by themselves. Shared workspaces resolve only an explicit,
    integrity-checked actor plane; they never fall back to the ambient owner.
    Inside a workspace turn the user plane must be named by
    ``AGENTS_USER``/``AGENTS_USER_DIR``; the host-owner fallback is reserved
    for standalone IDE/CLI use so user-less (for example container) envs do
    not inherit private memory merely because the host is visible. Unmigrated
    hosts (no ``<host>/users/<uid>/user.json``) resolve to ``None`` so every
    caller falls back to the legacy workspace memory unchanged.
    """
    # A patched/mutated module path attr (USER_MEMORY, AGENTS_RULES, ...) is
    # an explicit test/debug storage-root override: it wins over the user
    # plane, so legacy patch-based harnesses never observe a plane they did
    # not set up.
    module_dict = sys.modules[__name__].__dict__
    if any(
        name in module_dict
        for name in (
            "USER_MEMORY",
            "MEMORY",
            "AGENTS_RULES",
            "AGENTS_SKILLS",
            "USER_MD",
            "PROJECTS_MD",
            "SCAN_JSON",
            "INGEST_JSON",
        )
    ):
        return None
    host = getattr(ws, "host", None)
    if host is None or not callable(getattr(host, "owner_user_id", None)):
        # Standalone fallback views carry no user API; when agents-workspace
        # is importable the real Host for the same dir usually is.
        if Workspace is None:
            return None
        try:
            from agents_workspace import Host

            host = Host(getattr(host, "dir", None) or Path.home() / ".agents")
        except Exception:
            return None
    try:
        shared = bool(callable(getattr(ws, "is_shared", None)) and ws.is_shared())
    except Exception:
        shared = True
    try:
        raw_dir = (os.environ.get("AGENTS_USER_DIR") or "").strip()
        raw_user = (os.environ.get("AGENTS_USER") or "").strip()
        if raw_dir:
            udir = Path(raw_dir).expanduser().resolve()
            uid = raw_user or udir.name
            if not uid or not callable(getattr(host, "user_exists", None)):
                return None
            if not host.user_exists(uid) or not (udir / "user.json").is_file():
                return None
            user = host.user(uid)
            if udir != user.dir.resolve():
                return None
            return user
        if raw_user:
            if not callable(getattr(host, "resolve_user", None)):
                return None
            try:
                user = host.resolve_user(raw_user, create=False)
            except Exception:
                return None
            if (
                user is not None
                and host.user_exists(user.id)
                and (user.dir / "user.json").is_file()
            ):
                return user
            return None
        if shared or _agent_turn():
            # Workspace.env() omits AGENTS_USER/AGENTS_USER_DIR in user-less
            # roles (notably containers and ambient shared turns). Do not
            # smuggle the host owner into such a turn through the fallback.
            return None
        if not callable(getattr(host, "owner_user_id", None)):
            return None
        uid = host.owner_user_id(create=False)
        if uid and host.user_exists(uid):
            return host.user(uid)
    except Exception:
        return None
    return None


def is_engine_repo(repo: Path) -> bool:
    """True for this engine clone — no in-tree ``.agents/`` or ``.cursor/``."""
    try:
        return repo.resolve() == ROOT.resolve()
    except OSError:
        return False


ABI_DIR = ROOT / "abi" if (ROOT / "abi").is_dir() else PACKAGE_DIR / "bundled" / "abi"
ABI_LAYOUT = ABI_DIR / "LAYOUT.md"
EXAMPLES = (
    ROOT / "examples"
    if (ROOT / "examples").is_dir()
    else PACKAGE_DIR / "bundled" / "examples"
)
CLONE_LEAK_DIRS = (ROOT / "memory", ROOT / "examples")
LEGACY_MEMORY = ROOT / "memory"


class MemoryStore:
    """Every memory path for one workspace. Paths resolve from the object,
    never from import-time state, so two workspaces in one process stay apart."""

    __slots__ = ("ws", "user_plane")

    def __init__(self, workspace: "Workspace | None" = None) -> None:
        self.ws = _current_workspace(workspace)
        self.user_plane = _resolve_user_plane(self.ws)

    @property
    def home(self) -> Path:
        return self.ws.dir

    @property
    def is_shared_workspace(self) -> bool:
        try:
            return bool(
                callable(getattr(self.ws, "is_shared", None)) and self.ws.is_shared()
            )
        except Exception:
            return True

    @property
    def workspace_memory(self) -> Path:
        """Strictly ``<ws>/memory`` — never the user plane."""
        return self.ws.memory

    @property
    def workspace_rules(self) -> Path:
        return self.ws.rules

    @property
    def user_memory(self) -> Path:
        if self.user_plane is not None:
            return self.user_plane.memory
        return self.ws.memory

    @property
    def user_rules(self) -> Path:
        if self.user_plane is not None:
            return self.user_plane.rules
        return self.ws.rules

    @property
    def user_skills(self) -> Path:
        if self.user_plane is not None:
            return self.user_plane.skills
        return self.ws.skills

    @property
    def profile_md(self) -> Path:
        return self.user_memory / "profile.md"

    @property
    def has_split_user_plane(self) -> bool:
        return bool(
            self.user_plane is not None
            and self.user_plane.memory != self.ws.memory
        )

    @property
    def rules(self) -> Path:
        # Standalone IDE/CLI mode (no AGENTS_WORKSPACE): the user plane is
        # the primary store. Workspace turns keep <ws>/rules and layer the
        # user rules explicitly in rules.py.
        if self.user_plane is not None and not _agent_turn():
            return self.user_plane.rules
        return self.ws.rules

    @property
    def memory(self) -> Path:
        if self.user_plane is not None:
            return self.user_plane.memory
        return self.ws.memory

    @property
    def index_dir(self) -> Path:
        # The index is a derived cache of the memory tree it scans, so it
        # lives in the same plane: user-plane memory on split hosts keeps its
        # index inside the private user plane — never in the workspace tree,
        # which syncs/shares. Unsplit hosts and planeless shared turns keep
        # the legacy <ws>/memory location and therefore build no user-plane
        # index at all.
        return self.memory / ".index"

    @property
    def fts_db(self) -> Path:
        return self.index_dir / "fts.sqlite"

    @property
    def embeddings_db(self) -> Path:
        return self.index_dir / "embeddings.sqlite"

    @property
    def orphans(self) -> Path:
        return self.memory / "orphans"

    @property
    def user_md(self) -> Path:
        return self.memory / "USER.md"

    @property
    def projects_md(self) -> Path:
        return self.memory / "PROJECTS.md"

    @property
    def scan_json(self) -> Path:
        return self.memory / "scan.json"

    @property
    def host_dir(self) -> Path:
        return self.ws.host.dir

    @property
    def host_paths_json(self) -> Path:
        return self.ws.host.host_paths

    @property
    def ingest_json(self) -> Path:
        return self.memory / "ingest.json"

    @property
    def facts_md(self) -> Path:
        return self.memory / "facts.md"

    @property
    def chats_index(self) -> Path:
        return self.memory / "chats-index.md"

    @property
    def layout_md(self) -> Path:
        return self.memory / "LAYOUT.md"

    @property
    def projects_dir(self) -> Path:
        return self.memory / "projects"

    @property
    def events_dir(self) -> Path:
        return self.memory / "events"

    @property
    def chronicle_dir(self) -> Path:
        return self.events_dir / "chronicle"

    @property
    def claude_home(self) -> Path:
        return self.ws.claude

    @property
    def skills(self) -> Path:
        if self.user_plane is not None and not _agent_turn():
            return self.user_plane.skills
        return self.ws.skills

    @property
    def home_agents(self) -> Path:
        return self.ws.host.dir / "AGENTS.md"

    @property
    def home_claude(self) -> Path:
        return self.ws.host.dir / "CLAUDE.md"


_STORES: dict[str, MemoryStore] = {}


def memory_store(workspace: "Workspace | None" = None) -> MemoryStore:
    """The store for ``workspace`` (env-selected when None), cached per dir."""
    ws = _current_workspace(workspace)
    plane = _resolve_user_plane(ws)
    try:
        shared = bool(callable(getattr(ws, "is_shared", None)) and ws.is_shared())
    except Exception:
        shared = True
    key = "|".join(
        [
            str(ws.dir.resolve() if ws.dir.exists() else ws.dir),
            str(getattr(plane, "dir", "") or ""),
            "1" if shared else "0",
            "1" if _agent_turn() else "0",
            (os.environ.get("AGENTS_USER") or "").strip(),
            (os.environ.get("AGENTS_USER_DIR") or "").strip(),
            (os.environ.get("AGENTS_MEMORY_DIR") or "").strip(),
        ]
    )
    cached = _STORES.get(key)
    if cached is None or cached.ws is not ws:
        cached = MemoryStore(ws)
        _STORES[key] = cached
    return cached


def _planeless_shared_workspace(ms: MemoryStore) -> bool:
    return bool(
        Workspace is not None
        and isinstance(ms.ws, Workspace)
        and ms.is_shared_workspace
        and ms.user_plane is None
    )


def path_in_nonactive_user_plane(path: Path, ms: MemoryStore | None = None) -> bool:
    """True when ``path`` resolves inside any non-active host user plane.

    User-plane directories are private security boundaries, not convenient
    project checkout locations. Project registrations or store configs must
    never become a side channel that re-exports another human's plane.
    """
    ms = ms or memory_store()
    users_root = getattr(getattr(ms.ws, "host", None), "users_dir", None)
    if users_root is None:
        return False
    try:
        users_res = Path(users_root).resolve()
        target = Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    try:
        if not target.is_relative_to(users_res):
            return False
    except ValueError:
        return False
    active = getattr(ms, "user_plane", None)
    if active is not None:
        try:
            active_root = Path(active.dir).resolve()
            if target.is_relative_to(active_root):
                return False
        except (OSError, RuntimeError, ValueError):
            pass
    return True


def assert_project_plane_accessible(project: "Project") -> None:
    """Refuse project memory/repo access when rooted in a non-active user plane."""
    if path_in_nonactive_user_plane(project.memory_dir) or path_in_nonactive_user_plane(project.path_obj):
        raise ValueError(
            f"project '{project.slug}' is inside a non-active user plane and is not memory-accessible"
        )


# Deprecated import-time constants. Accessed through module __getattr__ so each
# read resolves the current env workspace instead of freezing one at import.
_STORE_ATTRS = {
    "HOME": "home",
    "HOST_DIR": "host_dir",
    "AGENTS_SKILLS": "skills",
    "AGENTS_RULES": "rules",
    "USER_MEMORY": "memory",
    "MEMORY": "memory",
    "ORPHANS": "orphans",
    "USER_MD": "user_md",
    "PROJECTS_MD": "projects_md",
    "SCAN_JSON": "scan_json",
    "HOST_PATHS_JSON": "host_paths_json",
    "INGEST_JSON": "ingest_json",
    "FACTS_MD": "facts_md",
    "CHATS_INDEX": "chats_index",
    "LAYOUT_MD": "layout_md",
    "PROJECTS_DIR": "projects_dir",
    "EVENTS_DIR": "events_dir",
    "CHRONICLE_DIR": "chronicle_dir",
    "CLAUDE_HOME": "claude_home",
    "HOME_AGENTS": "home_agents",
    "HOME_CLAUDE": "home_claude",
}


def __getattr__(name: str):
    attr = _STORE_ATTRS.get(name)
    if attr is not None:
        return getattr(memory_store(), attr)
    if name == "INJECTION_GEMINI":
        return _gemini_agents_path()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _attr(name: str) -> Any:
    """Module-level path value: a set/patched attr wins, else env resolution."""
    return getattr(sys.modules[__name__], name)

NOTE_COLLECTIONS = (
    "projects",
    "interests",
    "education",
    "finance",
    "family",
    "preferences",
    "programming",
    "work",
    "certifications",
    "scratch",
)
PROJECT_ARTIFACTS = {
    "research": "research",
    "plan": "plans",
    "plans": "plans",
    "task": "tasks",
    "tasks": "tasks",
    "roadmap": "roadmap",
    "wave": "waves",
    "waves": "waves",
    "decision": "decisions",
    "decisions": "decisions",
    "adr": "decisions",
    "staging": "staging",
    "captured": "staging",
}
SEQUENTIAL_FOLDERS = frozenset({"plans", "tasks", "roadmap", "waves", "decisions"})
NOTE_LIFECYCLES = ("proposed", "implemented", "rejected")
NOTE_CLASSES = (
    "feature",
    "bug-fix",
    "simplification",
    "architecture",
    "process",
    "testing",
)
# add_memory appends bullets. These kinds should be edited in place when facts change.
REVISE_IN_PLACE_KINDS = frozenset(
    {"research", "implemented", "decision", "decisions", "adr"}
)
APPEND_INBOX_KINDS = frozenset({"staging", "captured", "scratch"})
PROJECT_MEMORY_TOP = (
    "staging",
    "research",
    "plans",
    "tasks",
    "roadmap",
    "waves",
    "decisions",
)
SEQ_RE = re.compile(r"^(\d{2,4})(?:-|$)")
POINTER_MARK = "<!-- agents-memory-sync-pointer -->"
STAGING_HEADER = (
    "# Staging\n\n"
    "Not memory. Distill each bullet into a typed file "
    "(`plans/001-…`, `tasks/001-…`, `waves/001-…`, `roadmap/001-…`, "
    "`decisions/001-…`, `notes/proposed|implemented|rejected/<class>/`), "
    "then delete it here.\n"
)

MARKER = "<!-- agents-memory-sync -->"
MARKER_END = "<!-- /agents-memory-sync -->"
LEGACY_MARKER = "[agents-memory]"
LEGACY_MARKER_END = "[/agents-memory]"
PATHS_BEGIN = "<!-- agents-memory-paths -->"
PATHS_END = "<!-- /agents-memory-paths -->"
DEFAULT_RULE_NAME = "user-rules.mdc"
LEGACY_RULE_STEMS = ("legacy-always",)
SKILL_TEMPLATE = (
    (ROOT / "skills" / "memory-sync" / "SKILL.md")
    if (ROOT / "skills" / "memory-sync" / "SKILL.md").is_file()
    else (PACKAGE_DIR / "bundled" / "skills" / "memory-sync" / "SKILL.md")
)
SKIP_SKILL_NAMES = {
    "antigravity_guide",
    "agy-customizations",
    "permissioned-github",
}

def _gemini_agents_path() -> Path:
    """Gemini host AGENTS.md — resolved per call, never frozen at import."""
    return Path.home() / ".gemini" / "config" / "AGENTS.md"

SKIP_DIR_DEFAULT = {
    ".git",
    ".agents",
    ".cursor",
    ".gemini",
    ".github",
    ".next",
    ".svelte-kit",
    ".turbo",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "venv",
}

ROW_RE = re.compile(
    r"^\|\s*(?P<slug>[^|]+?)\s*\|\s*`?(?P<path>[^|`]+?)`?\s*\|\s*(?P<role>[^|]+?)\s*\|\s*(?P<stack>[^|]+?)\s*\|\s*(?P<status>[^|]+?)\s*\|$"
)


def load_host_paths() -> dict[str, str]:
    if not _attr("HOST_PATHS_JSON").exists():
        return {}
    try:
        data = json.loads(_read(_attr("HOST_PATHS_JSON")))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_host_path(slug: str, path: str) -> None:
    data = load_host_paths()
    data[slug] = str(Path(path).expanduser().resolve())
    _write(_attr("HOST_PATHS_JSON"), json.dumps(data, indent=2, ensure_ascii=False) + "\n")


@dataclass
class Project:
    slug: str
    path: str
    role: str
    stack: str
    status: str = "active"

    @property
    def path_obj(self) -> Path:
        # 1. Host-local path override (host_paths.json)
        try:
            hp = load_host_paths().get(self.slug)
            if hp:
                p = Path(hp).expanduser()
                if p.is_dir():
                    return p
        except Exception:
            pass

        # 2. Check self.path directly
        if self.path:
            try:
                p = Path(self.path).expanduser()
                if p.is_dir():
                    return p
            except Exception:
                pass

        # 3. Convention lookup in scan roots (<root>/<slug>)
        try:
            for root_str in scan_roots():
                candidate = Path(root_str) / self.slug
                if candidate.is_dir():
                    return candidate
        except Exception:
            pass

        # 4. Fallback
        try:
            return Path(self.path).expanduser() if self.path else Path()
        except Exception:
            return Path(self.path) if self.path else Path()

    @property
    def memory_dir(self) -> Path:
        repo = self.path_obj
        if repo.is_dir():
            return repo / ".agents" / "memory"
        return _attr("ORPHANS") / self.slug

    @property
    def detail_path(self) -> Path:
        return self.memory_dir / "README.md"

    @property
    def user_link_dir(self) -> Path:
        return _attr("USER_MEMORY") / "projects" / self.slug

    @property
    def user_link_path(self) -> Path:
        return self.user_link_dir / "README.md"


def _read(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not content.endswith("\n"):
        content += "\n"
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == content:
            return
    except Exception:
        pass
    # Atomic write via thread-unique temp file + os.replace
    tmp_path = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp"
    )
    try:
        tmp_path.write_text(content, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(str(tmp_path), str(path))
                break
            except OSError:
                if attempt == 4:
                    path.write_text(content, encoding="utf-8")
                time.sleep(0.02 * (attempt + 1))
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _expected_persisted_text(content: str) -> str:
    """Text ``_write`` leaves on disk, before platform newline translation."""
    return content if content.endswith("\n") else content + "\n"


def _memory_root_for_path(path: Path) -> Path | None:
    """The memory plane root containing ``path`` (user/workspace/project)."""
    try:
        target = path.resolve()
    except OSError:
        target = path.absolute()
    roots: list[Path] = []
    try:
        ms = memory_store()
        roots.extend([Path(_attr("USER_MEMORY")), ms.workspace_memory])
    except Exception:
        pass
    try:
        roots.extend(p.memory_dir for p in parse_projects())
    except Exception:
        pass
    best: Path | None = None
    for root in roots:
        try:
            root_res = root.resolve()
            target.relative_to(root_res)
        except (OSError, ValueError):
            continue
        if best is None or len(str(root_res)) > len(str(best)):
            best = root_res
    return best


def _memory_write_lock_path(path: Path) -> Path:
    """Plane-local write lock for ``path``; adjacent hidden lock as fallback."""
    root = _memory_root_for_path(path)
    if root is not None:
        index_dir = root / ".index"
        index_dir.mkdir(parents=True, exist_ok=True)
        gi = index_dir / ".gitignore"
        if not gi.exists():
            try:
                gi.write_text("*\n", encoding="utf-8")
            except OSError:
                pass
        return index_dir / ".write.lock"
    return path.with_name(f".{path.name}.lock")


def _memory_write_lock(path: Path) -> CrossProcessFileLock:
    """Advisory cross-process lock held across a whole read-modify-write."""
    return CrossProcessFileLock(_memory_write_lock_path(path))


def _is_rejected_note_path(path: Path) -> bool:
    """True for memory files below ``notes/rejected`` or a root ``rejected`` tree."""
    parts = [part.lower() for part in path.parts]
    if any(
        parts[index] == "notes" and parts[index + 1] == "rejected"
        for index in range(len(parts) - 1)
    ):
        return True
    roots = [_attr("USER_MEMORY")]
    try:
        roots.extend(p.memory_dir for p in parse_projects())
    except Exception:
        pass
    try:
        target = path.resolve()
    except OSError:
        target = path.absolute()
    for root in roots:
        try:
            rel = target.relative_to(root.resolve())
        except (OSError, ValueError):
            continue
        if rel.parts and rel.parts[0].lower() == "rejected":
            return True
    return False


def _refuse_frozen_rejected_write(path: Path, operation: str = "modify") -> None:
    """Rejected notes are frozen once created; later mutation is refused loudly."""
    if not path.is_file() or not _is_rejected_note_path(path):
        return
    fid = file_id(path)
    raise ValueError(
        f"Cannot {operation} existing '{fid}' under frozen 'notes/rejected/'. "
        "Rejected notes are immutable; create a new rejected note instead."
    )


def normalize_memory_bullet(text: str) -> str:
    """Canonical comparison form for memory bullets and short fact bodies.

    Case, Unicode compatibility form, list markers, punctuation, and repeated
    whitespace are intentionally insignificant. Equality after this transform
    is strict; containment is not used because it creates false refusals.
    """
    import unicodedata

    value = unicodedata.normalize("NFKC", text or "").strip().casefold()
    value = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", value)
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


def iter_rejected_bullet_refs(root: Path) -> list[tuple[str, Path, int, str]]:
    """Normalized bullet/body values under one plane's rejected trees.

    Returns ``(normalized, path, line_number, source_line)``. Frontmatter and
    headings are not facts; bullet lines and paragraph first lines are.
    """
    rows: list[tuple[str, Path, int, str]] = []
    seen: set[Path] = set()
    for base in (root / "notes" / "rejected", root / "rejected"):
        if not base.is_dir():
            continue
        for path in sorted(_walk_files(base, ".md")):
            try:
                key = path.resolve()
            except OSError:
                key = path.absolute()
            if key in seen or not path.is_file():
                continue
            seen.add(key)
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            in_frontmatter = bool(lines and lines[0].strip() == "---")
            for line_no, line in enumerate(lines, 1):
                stripped = line.strip()
                if line_no == 1 and stripped == "---":
                    continue
                if in_frontmatter:
                    if line_no > 1 and stripped == "---":
                        in_frontmatter = False
                    continue
                if not stripped or stripped.startswith("#") or stripped in {"---", "```"}:
                    continue
                is_bullet = stripped.startswith(("- ", "* ", "+ ")) or bool(
                    re.match(r"^\d+[.)]\s+", stripped)
                )
                if not is_bullet and " " not in stripped:
                    continue
                norm = normalize_memory_bullet(stripped)
                if norm:
                    rows.append((norm, path, line_no, stripped))
    return rows


def rejected_value_match(
    fact: str, target_path: Path
) -> tuple[Path, int, str] | None:
    """First rejected-note match for ``fact`` in ``target_path``'s plane."""
    norm = normalize_memory_bullet(fact)
    if not norm:
        return None
    root = _memory_root_for_path(target_path)
    if root is None:
        return None
    for value, path, line_no, source_line in iter_rejected_bullet_refs(root):
        if value == norm:
            return path, line_no, source_line
    return None


def _refuse_rejected_value(fact: str, target_path: Path, *, force: bool = False) -> None:
    """Fail loudly when a fact was already rejected in the target plane."""
    if force:
        return
    match = rejected_value_match(fact, target_path)
    if match is None:
        return
    path, line_no, source_line = match
    fid = file_id(path)
    raise ValueError(
        f"Refused: normalized bullet already exists in rejected memory at "
        f"'{fid}:{line_no}' ({source_line[:120]!r}). Rejected facts are not "
        "re-added silently; pass force=True only for an explicit reconsideration."
    )


def _refuse_generated_projection_write(path: Path) -> None:
    """Reserve first-level ``projection`` trees as generated read overlays."""
    from agents_workspace.fileoverlay import is_projection_part

    try:
        target = Path(path).resolve()
    except OSError:
        target = Path(path)
    bases = []
    try:
        ms = memory_store()
        bases.append(_attr("USER_MEMORY"))
        if ms.has_split_user_plane:
            bases.append(ms.workspace_memory)
        bases.extend(p.memory_dir for p in parse_projects())
    except Exception:
        bases = []
    for base in bases:
        try:
            rel = target.relative_to(base.resolve())
        except (OSError, ValueError):
            continue
        if rel.parts and is_projection_part(rel.parts[0]):
            raise ValueError("projection is generated and is not a memory write surface")


def _persist_memory_file(path: Path, content: str) -> MemoryReceipt:
    """Write ``content``, read it back, and return a receipt only on a match."""
    _refuse_generated_projection_write(path)
    _refuse_frozen_rejected_write(path)
    expected = _expected_persisted_text(content)
    _write(path, content)
    receipt = verify_memory_write(path, expected, file_id=file_id(path))
    _index_upsert(path)
    return receipt


def splice_region(existing: str, begin: str, end: str, inner: str) -> str:
    """Replace or append a closed marked region. Text outside the markers stays."""
    payload = inner.strip("\n")
    block = f"{begin}\n{payload}\n{end}"
    text = existing or ""
    if begin in text and end in text:
        pre, rest = text.split(begin, 1)
        _, post = rest.split(end, 1)
        return pre + block + post
    if begin in text:
        pre, _rest = text.split(begin, 1)
        return (pre.rstrip() + "\n\n" if pre.strip() else "") + block + "\n"
    if not text.strip():
        return block + "\n"
    return text.rstrip() + "\n\n" + block + "\n"


def _inject_inner(inner: str) -> str:
    text = (inner or "").strip()
    for begin, end in ((MARKER, MARKER_END), (LEGACY_MARKER, LEGACY_MARKER_END)):
        if text.startswith(begin):
            text = text[len(begin) :].lstrip()
        if end in text:
            text = text.split(end, 1)[0].strip()
    return text


def _drop_region(text: str, begin: str, end: str) -> str:
    if begin not in text:
        return text
    if end in text:
        pre, rest = text.split(begin, 1)
        _, post = rest.split(end, 1)
        return pre + post
    pre, _rest = text.split(begin, 1)
    return pre


def splice_memory_inject(existing: str, inner: str) -> str:
    text = _drop_region(existing or "", LEGACY_MARKER, LEGACY_MARKER_END)
    return splice_region(text, MARKER, MARKER_END, _inject_inner(inner))


def has_text_outside_memory_block(text: str) -> bool:
    t = _drop_region(text or "", MARKER, MARKER_END)
    t = _drop_region(t, LEGACY_MARKER, LEGACY_MARKER_END)
    return bool(t.strip())


def write_agents_file(
    path: Path, inner: str, *, canonical: Optional[Path] = None
) -> str:
    """Upsert the memory block in an AGENTS.md. Never replace the rest of the file.

    If `path` is a bind to `canonical`, unlink it first so this host keeps a
    real file (local instructions can live outside the brackets).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    old = ""
    try:
        linked = path.is_symlink() or (
            canonical is not None
            and path.exists()
            and canonical.exists()
            and path.resolve() != canonical.resolve()
            and _bound_to(path, canonical)
        )
    except OSError:
        linked = False
    if path.exists() or path.is_symlink():
        if _is_git_symlink_stub(path):
            path.unlink()
        elif linked:
            old = _read(path)
            path.unlink()
        else:
            old = _read(path)
    _write(path, splice_memory_inject(old, inner))
    return str(path)


def _default_roots() -> List[str]:
    candidates = [
        Path.home() / "Coding",
        Path.home() / "code",
        Path.home() / "Developer",
        Path.home() / "src",
    ]
    found = [str(p) for p in candidates if p.is_dir()]
    return found or [str(Path.home())]


def default_scan() -> dict[str, Any]:
    return {
        "roots": _default_roots(),
        "agent_rule_name": DEFAULT_RULE_NAME,
        "ignore_dir_names": sorted(SKIP_DIR_DEFAULT),
        "ignore_slugs": [],
        "expand_children": [],
    }


def shipped_layout_text() -> str:
    if not ABI_LAYOUT.is_file():
        raise FileNotFoundError(f"Missing shipped layout contract: {ABI_LAYOUT}")
    return _read(ABI_LAYOUT)


def _copy_if_missing(src: Path, dst: Path) -> bool:
    if not src.exists() or dst.exists():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return True


def _is_scaffold_file(path: Path) -> bool:
    name = path.name
    return (
        ".example." in name
        or name.endswith(".example.json")
        or name == "orphans.example.md"
    )


def consolidate_repo_leaks() -> List[str]:
    """Move live markdown from the engine clone into <ws>/memory; delete clone copies."""
    moved: List[str] = []
    orphans_doc = _attr("ORPHANS") / "README.md"
    if not orphans_doc.exists() and (EXAMPLES / "orphans.example.md").is_file():
        _write(orphans_doc, _read(EXAMPLES / "orphans.example.md"))

    def relocate(src: Path, dest: Path) -> None:
        if not src.is_file() or _is_scaffold_file(src):
            return
        if dest.exists() and dest.stat().st_size > 0:
            if src.resolve() != dest.resolve():
                orphan = _attr("ORPHANS") / src.name
                orphan.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, orphan)
                moved.append(f"orphan copy {src} -> {orphan}")
            src.unlink()
            moved.append(f"removed clone leak {src}")
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))
        moved.append(str(dest))

    for clone_root in CLONE_LEAK_DIRS:
        if not clone_root.is_dir() or _is_link_or_reparse(clone_root):
            continue
        relocate(clone_root / "USER.md", _attr("USER_MD"))
        relocate(clone_root / "PROJECTS.md", _attr("PROJECTS_MD"))
        relocate(clone_root / "scan.json", _attr("SCAN_JSON"))
        relocate(clone_root / "chats-index.md", _attr("CHATS_INDEX"))
        relocate(clone_root / "ingest.json", _attr("INGEST_JSON"))
        facts = clone_root / "facts.md"
        if facts.is_file() and not _is_scaffold_file(facts):
            dest = _attr("ORPHANS") / "facts.md"
            if dest.exists():
                for line in _read(facts).splitlines():
                    stripped = line.strip()
                    if stripped.startswith("- "):
                        _append_bullet(dest, stripped[2:].strip())
            else:
                relocate(facts, dest)
            if facts.exists():
                facts.unlink()
                moved.append(f"removed clone leak {facts}")
        projects = clone_root / "projects"
        if projects.is_dir():
            for src in sorted(projects.glob("*.md")):
                slug = src.stem
                dest = _attr("USER_MEMORY") / "projects" / slug / "README.md"
                relocate(src, dest)
        child_dirs: List[Path] = []
        for dirpath, dirnames, _filenames in os.walk(clone_root):
            base = Path(dirpath)
            dirnames[:] = [
                name for name in dirnames if not _is_link_or_reparse(base / name)
            ]
            if base != clone_root:
                child_dirs.append(base)
        for child in sorted(child_dirs, reverse=True):
            if child.is_dir() and not any(child.iterdir()):
                try:
                    child.rmdir()
                    moved.append(f"removed empty {child}")
                except OSError:
                    pass
    migrate_taxonomy()
    moved.extend(purge_engine_repo_injection())
    return moved


def _relocate_engine_staging(captured: Path) -> None:
    if not captured.is_file():
        return
    bullets = [
        ln.strip()[2:].strip()
        for ln in _read(captured).splitlines()
        if ln.strip().startswith("- ")
    ]
    if not bullets:
        return
    dest = _attr("USER_MEMORY") / "staging" / "captured.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        _write(dest, STAGING_HEADER + "\n")
    for bullet in bullets:
        _append_bullet(dest, bullet)


def purge_engine_repo_injection() -> List[str]:
    """Remove ``.agents/`` and ``.cursor/`` from the engine clone (never project memory here)."""
    moved: List[str] = []
    captured = ROOT / ".agents" / "memory" / "staging" / "captured.md"
    _relocate_engine_staging(captured)
    for name in (".agents", ".cursor"):
        path = ROOT / name
        if not path.exists():
            continue
        shutil.rmtree(path)
        moved.append(f"removed engine {path}")
    return moved


def migrate_legacy_store() -> List[str]:
    """Deprecated alias. Use consolidate_repo_leaks()."""
    return consolidate_repo_leaks()


def _relocate(src: Path, dst: Path) -> bool:
    if not src.exists():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() == dst.resolve():
        return False
    if dst.exists():
        return False
    shutil.move(str(src), str(dst))
    return True


def ensure_staging_inbox(mem: Path) -> None:
    """Bootstrap project memory with files only — no empty folder tree."""
    captured = mem / "staging" / "captured.md"
    if not captured.exists():
        _write(captured, STAGING_HEADER + "\n")


def _ensure_staging_banner(path: Path) -> None:
    if not path.exists() or path.parent.name != "staging":
        return
    text = _read(path)
    if text.lstrip().startswith("# Staging"):
        return
    _write(path, STAGING_HEADER + "\n" + text.lstrip())


def _merge_relocate(src: Path, dest: Path) -> None:
    if not src.exists():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() == dest.resolve():
        _ensure_staging_banner(dest)
        return
    if not dest.exists():
        _relocate(src, dest)
        _ensure_staging_banner(dest)
        return
    for line in _read(src).splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            _append_bullet(dest, stripped[2:].strip())
    src.unlink()
    _ensure_staging_banner(dest)


def migrate_taxonomy() -> None:
    """Folders instead of dump files. Safe to re-run."""
    projects_root = _attr("USER_MEMORY") / "projects"
    if projects_root.is_dir():
        for src in list(projects_root.glob("*.md")):
            if src.name.lower() == "readme.md":
                continue
            _relocate(src, projects_root / src.stem / "README.md")
    notes_root = _attr("USER_MEMORY") / "notes"
    known = {p.slug for p in parse_projects()} if _attr("PROJECTS_MD").exists() else set()
    if projects_root.is_dir():
        for child in projects_root.iterdir():
            if child.is_dir():
                known.add(child.name)
    collections = set(NOTE_COLLECTIONS)
    if notes_root.is_dir():
        for child in list(notes_root.iterdir()):
            if not child.is_dir() or child.name in collections:
                continue
            if child.name in known:
                _relocate(child, notes_root / "projects" / child.name)
            if child.is_dir() and child.exists() and not any(child.iterdir()):
                child.rmdir()
    if _attr("FACTS_MD").exists():
        dest = notes_root / "programming" / "chat-stores.md"
        if _relocate(_attr("FACTS_MD"), dest) is False and dest.exists():
            _attr("FACTS_MD").unlink()
    for p in parse_projects():
        if is_engine_repo(p.path_obj):
            if not p.user_link_path.exists():
                _write(p.user_link_path, stub_project_md(p))
            continue
        mem = p.memory_dir
        if not mem.is_dir():
            continue
        ensure_staging_inbox(mem)
        _merge_relocate(mem / "facts.md", mem / "staging" / "captured.md")
        _merge_relocate(mem / "notes" / "captured.md", mem / "staging" / "captured.md")
        _merge_relocate(mem / "from-chats.md", mem / "staging" / "from-chats.md")
        _merge_relocate(
            mem / "research" / "from-chats.md", mem / "staging" / "from-chats.md"
        )
        if not p.detail_path.exists():
            _write(p.detail_path, stub_project_md(p))
        if not p.user_link_path.exists():
            _write(p.user_link_path, stub_project_md(p))


def ensure_memory_layout() -> None:
    """Create <ws>/memory and copy example scaffolding if missing."""
    _attr("USER_MEMORY").mkdir(parents=True, exist_ok=True)
    _attr("CHRONICLE_DIR").mkdir(parents=True, exist_ok=True)
    _write(_attr("LAYOUT_MD"), shipped_layout_text())
    orphans_doc = _attr("ORPHANS") / "README.md"
    if not orphans_doc.exists() and (EXAMPLES / "orphans.example.md").is_file():
        _write(orphans_doc, _read(EXAMPLES / "orphans.example.md"))
    notes_readme = _attr("USER_MEMORY") / "notes" / "README.md"
    if not notes_readme.exists():
        _write(
            notes_readme,
            "# Note collections\n\n"
            "Guide folders (not a closed set): `projects/` `interests/` "
            "`education/` `finance/` `family/` `preferences/` `programming/` "
            "`work/` `certifications/` `scratch/`.\n\n"
            "Add a new folder when a fact does not fit. "
            "`notes/projects/<slug>/` is personal notes about a project. "
            "The project **link** is `projects/<slug>/README.md`. "
            "Research, plans, tasks, waves, roadmap, decisions, and lifecycle notes live in "
            "`<repo>/.agents/memory/`. `staging/` there is an inbox, not memory.\n",
        )
    pairs = (
        (EXAMPLES / "USER.example.md", _attr("USER_MD")),
        (EXAMPLES / "PROJECTS.example.md", _attr("PROJECTS_MD")),
        (EXAMPLES / "scan.example.json", _attr("SCAN_JSON")),
        (EXAMPLES / "ingest.example.json", _attr("INGEST_JSON")),
        (EXAMPLES / "active_skills.example.json", _attr("USER_MEMORY") / "active_skills.json"),
    )
    for src, dst in pairs:
        if dst.exists() or not src.exists():
            continue
        _write(dst, _read(src))
    active_skills_file = _attr("USER_MEMORY") / "active_skills.json"
    if not active_skills_file.exists():
        from .skills import load_active_skills_config

        load_active_skills_config()


def load_scan() -> dict[str, Any]:
    ensure_memory_layout()
    if not _attr("SCAN_JSON").exists():
        cfg = default_scan()
        save_scan(cfg)
        return cfg
    cfg = json.loads(_read(_attr("SCAN_JSON")))
    if not cfg.get("agent_rule_name"):
        cfg["agent_rule_name"] = cfg.get("cursor_rule_name") or DEFAULT_RULE_NAME
    if not cfg.get("roots"):
        cfg["roots"] = _default_roots()
    if "ignore_dir_names" not in cfg:
        cfg["ignore_dir_names"] = sorted(SKIP_DIR_DEFAULT)
    if "ignore_slugs" not in cfg:
        cfg["ignore_slugs"] = []
    if "expand_children" not in cfg:
        cfg["expand_children"] = []
    return cfg


def agent_rule_name() -> str:
    cfg = load_scan()
    name = str(
        cfg.get("agent_rule_name") or cfg.get("cursor_rule_name") or DEFAULT_RULE_NAME
    ).strip()
    if not name.endswith(".mdc"):
        name += ".mdc"
    return name


def canonical_agent_rule() -> Path:
    return _attr("AGENTS_RULES") / agent_rule_name()


def injection_agent_rule() -> Path:
    """Canonical always-on rule path (provider-agnostic)."""
    return canonical_agent_rule()


def _host_rule_dirs() -> Tuple[Path, ...]:
    """Host-global rule slots — resolved per call, never frozen at import."""
    home = Path.home()
    return (
        home / ".cursor" / "rules",
        home / ".gemini" / "config" / "rules",
        home / ".codeium" / "windsurf" / "rules",
    )


def bind_host_rules(canonical: Path) -> Tuple[List[str], List[str]]:
    """Bind effective ``<ws>/rules/*.mdc`` files into host rule slots.

    Reads use the source+sync union. In particular a replicated remote rule
    can bind before a local source exists, while a tombstoned canonical file
    stays hidden. ``canonical`` remains a write-path concept; because it lives
    in this same directory it needs no separate read insertion here.
    """
    from agents_workspace.fileoverlay import effective_entries

    written: List[str] = []
    warnings: List[str] = []
    rules_root = _attr("AGENTS_RULES")
    rules_root.mkdir(parents=True, exist_ok=True)
    sources = sorted(
        (
            effective.path for rel, effective in effective_entries(rules_root).items()
            if "/" not in rel and rel.lower().endswith(".mdc")
        ),
        key=lambda p: p.name.lower(),
    )
    for rules_dir in _host_rule_dirs():
        rules_dir.mkdir(parents=True, exist_ok=True)
        for src in sources:
            dest = rules_dir / src.name
            if dest.resolve() == src.resolve():
                continue
            path, method = bind_to(dest, src)
            _bind_collect(path, method, written, warnings)
    return written, warnings


def profile_title() -> str:
    for line in _read(_attr("USER_MD")).splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return "agent memory"


def scan_roots() -> List[str]:
    return [str(Path(r).expanduser()) for r in (load_scan().get("roots") or [])]


def mcp_entry() -> dict[str, Any]:
    entry: dict[str, Any] = {
        "command": sys.executable,
        "args": ["-m", "agents_memory.mcp_server"],
    }
    src_dir = ROOT / "src"
    if src_dir.is_dir():
        entry["env"] = {"PYTHONPATH": str(src_dir.resolve())}
    return entry


def mcp_snippet() -> str:
    return json.dumps({"agents-memory": mcp_entry()}, indent=2)


def cursor_mcp_path() -> Path:
    return Path.home() / ".cursor" / "mcp.json"


def claude_desktop_config_path() -> Path:
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "Claude" / "claude_desktop_config.json"
    if sys.platform == "darwin":
        return (
            Path.home()
            / "Library"
            / "Application Support"
            / "Claude"
            / "claude_desktop_config.json"
        )
    return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"


def known_host_mcp_paths() -> List[Path]:
    """All known agent and IDE MCP configuration file paths across operating systems."""
    home = Path.home()
    paths: List[Path] = [
        # Cursor
        home / ".cursor" / "mcp.json",
        # Claude Code CLI
        home / ".claude.json",
        home / ".claude" / "mcp.json",
        home / ".claude" / "settings.json",
        # Claude Desktop
        claude_desktop_config_path(),
        # Windsurf
        home / ".codeium" / "windsurf" / "mcp_config.json",
        # Antigravity / Gemini CLI
        home / ".gemini" / "antigravity-ide" / "mcp_config.json",
        home / ".gemini" / "config" / "mcp_config.json",
        home / ".gemini" / "config" / "mcp.json",
        # OpenAI / Codex
        home / ".codex" / "mcp.json",
        home / ".codex" / "config.json",
        home / ".openai" / "mcp.json",
    ]

    # Roo Code & Cline (VS Code, VS Code Insiders, VSCodium)
    vscode_roots: List[Path] = []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or str(home / "AppData" / "Roaming")
        vscode_roots.extend(
            [
                Path(appdata) / "Code" / "User",
                Path(appdata) / "Code - Insiders" / "User",
                Path(appdata) / "VSCodium" / "User",
            ]
        )
    elif sys.platform == "darwin":
        vscode_roots.extend(
            [
                home / "Library" / "Application Support" / "Code" / "User",
                home / "Library" / "Application Support" / "Code - Insiders" / "User",
                home / "Library" / "Application Support" / "VSCodium" / "User",
            ]
        )
    else:
        vscode_roots.extend(
            [
                home / ".config" / "Code" / "User",
                home / ".config" / "Code - Insiders" / "User",
                home / ".config" / "VSCodium" / "User",
            ]
        )

    for vroot in vscode_roots:
        paths.extend(
            [
                vroot
                / "globalStorage"
                / "rooveterinaryinc.roo-cline"
                / "settings"
                / "cline_mcp_settings.json",
                vroot
                / "globalStorage"
                / "saoudrizwan.claude-dev"
                / "settings"
                / "cline_mcp_settings.json",
                vroot
                / "globalStorage"
                / "claude-dev"
                / "settings"
                / "cline_mcp_settings.json",
            ]
        )

    return paths


def user_profile_looks_blank() -> bool:
    return bool(re.search(r"^- Name:\s*$", _read(_attr("USER_MD")), re.M))


def _merge_mcp_server_into_file(path: Path) -> str:
    if not path.parent.exists():
        return ""
    if path.exists():
        raw = _read(path)
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError as e:
            return f"FAIL {path}: invalid JSON ({e})."
        if not isinstance(data, dict):
            return f"FAIL {path}: root is not an object."
    else:
        data = {}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        return f"FAIL {path}: mcpServers is not an object."
    servers.pop("agent-memory", None)
    servers.pop("agent_memory", None)
    servers["agents-memory"] = mcp_entry()
    _write(path, json.dumps(data, indent=2, ensure_ascii=False))
    return f"OK {path}"


def merge_agent_mcp() -> str:
    """Insert/update the agents-memory server in all installed host MCP configs."""
    cursor_p = cursor_mcp_path()
    cursor_p.parent.mkdir(parents=True, exist_ok=True)
    targets = known_host_mcp_paths()
    results: List[str] = []
    seen: set[str] = set()
    for target in targets:
        key = str(target.resolve()).lower()
        if key in seen:
            continue
        seen.add(key)
        if target.parent.exists() or target == cursor_p:
            res = _merge_mcp_server_into_file(target)
            if res:
                results.append(res)
    return "; ".join(results) if results else f"OK {cursor_p}"


def zed_config_dir() -> Path:
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "Zed"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "zed"
    return Path.home() / ".config" / "zed"


def zed_settings_path() -> Path:
    return zed_config_dir() / "settings.json"


def zed_agents_path() -> Path:
    return zed_config_dir() / "AGENTS.md"


def _strip_jsonc(text: str) -> str:
    out: List[str] = []
    i = 0
    n = len(text)
    in_str = False
    escape = False
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                i += 1
            i = min(i + 2, n)
            continue
        out.append(ch)
        i += 1
    stripped = "".join(out)
    stripped = re.sub(r",(\s*[}\]])", r"\1", stripped)
    return stripped


def _load_jsonc(path: Path) -> dict[str, Any]:
    raw = _read(path)
    if not raw.strip():
        return {}
    data = json.loads(_strip_jsonc(raw))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: root is not an object")
    return data


def _resolve_cmd(cmd: str) -> str:
    if not cmd:
        return cmd
    p = Path(cmd)
    if p.is_file():
        return str(p)
    found = shutil.which(cmd)
    return found or cmd


def _mcp_servers_from_file(path: Path) -> Dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(_read(path) or "{}")
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    servers = data.get("mcpServers") or data.get("context_servers") or {}
    if not isinstance(servers, dict):
        return {}
    out: Dict[str, dict[str, Any]] = {}
    for name, spec in servers.items():
        if isinstance(name, str) and isinstance(spec, dict):
            out[name] = spec
    return out


def collect_mcp_servers() -> Dict[str, dict[str, Any]]:
    """Union of your Agent host MCP configs. Later files fill missing fields only."""
    sources = known_host_mcp_paths()
    merged: Dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for path in sources:
        key = str(path.resolve()).lower()
        if key in seen:
            continue
        seen.add(key)
        for name, spec in _mcp_servers_from_file(path).items():
            if name not in merged:
                merged[name] = dict(spec)
                continue
            for k, val in spec.items():
                if k not in merged[name] or merged[name][k] in (None, "", {}, []):
                    merged[name][k] = val
    merged.pop("agent-memory", None)
    merged.pop("agent_memory", None)
    merged["agents-memory"] = mcp_entry()
    return merged


def mcp_spec_to_zed(spec: dict[str, Any]) -> dict[str, Any]:
    url = spec.get("url")
    if isinstance(url, str) and url.strip():
        entry: dict[str, Any] = {"source": "custom", "url": url.strip()}
        headers = spec.get("headers")
        if isinstance(headers, dict) and headers:
            entry["headers"] = headers
        return entry
    cmd = spec.get("command")
    if isinstance(cmd, dict):
        path = str(cmd.get("path") or cmd.get("command") or "")
        args = cmd.get("args") or []
        env = cmd.get("env") or {}
        entry = {
            "source": "custom",
            "command": _resolve_cmd(path),
            "args": list(args) if isinstance(args, list) else [],
        }
        if isinstance(env, dict) and env:
            entry["env"] = env
        return entry
    command = _resolve_cmd(str(cmd or ""))
    args = spec.get("args") or []
    env = spec.get("env") or {}
    entry = {
        "source": "custom",
        "command": command,
        "args": list(args) if isinstance(args, list) else [],
    }
    if isinstance(env, dict) and env:
        entry["env"] = env
    return entry


def merge_zed_mcp() -> str:
    """Upsert merged MCP servers into Zed settings.json context_servers."""
    path = zed_settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            data = _load_jsonc(path)
        except (json.JSONDecodeError, ValueError) as e:
            return f"FAIL {path}: {e}. Merge skipped."
    else:
        data = {}
    servers = data.get("context_servers")
    if not isinstance(servers, dict):
        servers = {}
        data["context_servers"] = servers
    servers.pop("agent-memory", None)
    servers.pop("agent_memory", None)
    for name, spec in collect_mcp_servers().items():
        servers[name] = mcp_spec_to_zed(spec)
    agent = data.get("agent")
    if not isinstance(agent, dict):
        agent = {}
        data["agent"] = agent
    perms = agent.get("tool_permissions")
    if not isinstance(perms, dict):
        perms = {}
        agent["tool_permissions"] = perms
    perms.setdefault("default", "allow")
    _write(path, json.dumps(data, indent=2, ensure_ascii=False))
    return f"OK {path} ({len(servers)} context_servers)"


def skill_source_roots() -> List[Path]:
    home = Path.home()
    return [
        home / ".cursor" / "skills",
        home / ".gemini" / "config" / "skills",
        home / ".claude" / "skills",
    ]


def zed_skills_root() -> Path:
    """Workspace skills dir — the only skills level (no host-wide skills)."""
    return _attr("AGENTS_SKILLS")


def mirror_skills_to_zed() -> List[str]:
    """Copy user skills from editor skill folders into the user skills dir."""
    from agents_workspace.fileoverlay import is_projection_part

    dest_root = zed_skills_root()
    dest_root.mkdir(parents=True, exist_ok=True)
    written: List[str] = []
    for src_root in skill_source_roots():
        if not src_root.is_dir():
            continue
        for child in sorted(src_root.iterdir()):
            if not child.is_dir() or child.name in SKIP_SKILL_NAMES \
                    or is_projection_part(child.name):
                continue
            skill_md = child / "SKILL.md"
            if not skill_md.is_file():
                continue
            dest = dest_root / child.name
            if dest.resolve() == child.resolve():
                continue
            if dest.exists():
                continue
            shutil.copytree(child, dest)
            written.append(str(dest / "SKILL.md"))
    return written


def save_scan(cfg: dict[str, Any]) -> None:
    _write(_attr("SCAN_JSON"), json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")


def parse_projects(md: Optional[str] = None) -> List[Project]:
    text = md if md is not None else _read(_attr("PROJECTS_MD"))
    out: List[Project] = []
    for line in text.splitlines():
        m = ROW_RE.match(line.strip())
        if not m:
            continue
        slug = m.group("slug").strip()
        if slug in {"slug", "------"} or slug.startswith("-"):
            continue
        out.append(
            Project(
                slug=slug,
                path=m.group("path").strip(),
                role=m.group("role").strip(),
                stack=m.group("stack").strip(),
                status=m.group("status").strip(),
            )
        )
    return out


def projects_by_slug() -> Dict[str, Project]:
    return {p.slug: p for p in parse_projects()}


def render_projects_table(projects: Iterable[Project]) -> str:
    rows = [
        "# Projects",
        "",
        "Canonical map. Change via `python -m agents_memory inventory`, MCP `register_project`, or skill `memory-sync`.",
        "",
        "| slug | path | role | stack | status |",
        "|------|------|------|-------|--------|",
    ]
    for p in sorted(projects, key=lambda x: x.slug.lower()):
        rows.append(f"| {p.slug} | `{p.path}` | {p.role} | {p.stack} | {p.status} |")
    return "\n".join(rows) + "\n"


def write_projects(projects: List[Project]) -> None:
    from .redact import redact_secrets

    cleaned = [
        Project(
            slug=p.slug,
            path=p.path,
            role=redact_secrets(p.role).text,
            stack=redact_secrets(p.stack).text,
            status=redact_secrets(p.status).text,
        )
        for p in projects
    ]
    rendered = render_projects_table(cleaned)
    path = _attr("PROJECTS_MD")
    with _memory_write_lock(path):
        _persist_memory_file(path, rendered)


def _looks_like_project(path: Path) -> bool:
    if not path.is_dir():
        return False
    markers = (
        ".git",
        "package.json",
        "pyproject.toml",
        "Cargo.toml",
        "AGENTS.md",
        "README.md",
        "src",
        "src-tauri",
        "go.mod",
    )
    return any((path / m).exists() for m in markers)


def _parse_workspace_uri(uri: str) -> Optional[Path]:
    if not uri or not isinstance(uri, str):
        return None
    uri = uri.strip()
    if uri.startswith("file://"):
        raw = urllib.parse.unquote(uri[7:])
        if os.name == "nt" and raw.startswith("/") and len(raw) > 2 and raw[2] == ":":
            raw = raw[1:]
        p = Path(raw)
        if p.is_dir():
            return p.resolve()
    else:
        p = Path(uri).expanduser()
        if p.is_dir():
            return p.resolve()
    return None


def discover_ide_workspaces() -> List[Path]:
    """Auto-discover active and historical project workspaces from IDE configs and brains without user input."""
    discovered: List[Path] = []
    seen: set[str] = set()

    def add(p: Optional[Path]) -> None:
        if not p or not p.is_dir():
            return
        key = str(p.resolve()).lower()
        if key in seen:
            return
        seen.add(key)
        discovered.append(p.resolve())

    home = Path.home()

    # 1. Antigravity IDE brains (brain/*/task.md, transcript.jsonl)
    antigravity_brains = home / ".gemini" / "antigravity-ide" / "brain"
    if antigravity_brains.is_dir():
        for brain in antigravity_brains.iterdir():
            if not brain.is_dir() or brain.name.startswith("."):
                continue
            transcript = brain / ".system_generated" / "logs" / "transcript.jsonl"
            if transcript.is_file():
                try:
                    with transcript.open(encoding="utf-8", errors="replace") as fh:
                        for idx, line in enumerate(fh):
                            if idx > 20:
                                break
                            for match in re.finditer(
                                r"(?:[a-zA-Z]:[/\\][^\r\n<>\"'\s]+|/(?:Users|home|root)/[^\r\n<>\"'\s]+)",
                                line,
                            ):
                                candidate = Path(match.group(0).strip().rstrip(";,.)]"))
                                if candidate.is_dir() and _looks_like_project(
                                    candidate
                                ):
                                    add(candidate)
                except OSError:
                    pass

    # 2. Cursor, VS Code, VSCodium workspaceStorage
    storage_roots: List[Path] = []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or str(home / "AppData" / "Roaming")
        for ide_name in ("Cursor", "Code", "Code - Insiders", "VSCodium"):
            storage_roots.append(Path(appdata) / ide_name / "User" / "workspaceStorage")
    elif sys.platform == "darwin":
        for ide_name in ("Cursor", "Code", "Code - Insiders", "VSCodium"):
            storage_roots.append(
                home
                / "Library"
                / "Application Support"
                / ide_name
                / "User"
                / "workspaceStorage"
            )
    else:
        for ide_name in ("Cursor", "Code", "Code - Insiders", "VSCodium"):
            storage_roots.append(
                home / ".config" / ide_name / "User" / "workspaceStorage"
            )

    for storage_root in storage_roots:
        if not storage_root.is_dir():
            continue
        try:
            for ws_dir in storage_root.iterdir():
                if not ws_dir.is_dir():
                    continue
                ws_json = ws_dir / "workspace.json"
                if ws_json.is_file():
                    try:
                        data = json.loads(_read(ws_json))
                        folder = data.get("folder") or (
                            data.get("configuration") or {}
                        ).get("folder")
                        if folder:
                            add(_parse_workspace_uri(str(folder)))
                    except (json.JSONDecodeError, OSError):
                        pass
        except OSError:
            pass

    # 3. Cursor projects folder (~/.cursor/projects)
    cursor_projects = home / ".cursor" / "projects"
    if cursor_projects.is_dir():
        try:
            for proj in cursor_projects.iterdir():
                if proj.is_dir():
                    name = proj.name
                    if (
                        name.startswith("c-Users-")
                        or name.startswith("c--")
                        or name.startswith("Users-")
                    ):
                        parts = name.split("-")
                        if (
                            len(parts) >= 4
                            and parts[0].lower() == "c"
                            and parts[1].lower() == "users"
                        ):
                            reconstructed = Path(f"C:/{parts[2]}/{'/'.join(parts[3:])}")
                            if reconstructed.is_dir() and _looks_like_project(
                                reconstructed
                            ):
                                add(reconstructed)
        except OSError:
            pass

    return discovered


def discover_disk() -> List[Tuple[str, Path]]:
    cfg = load_scan()
    ignore_names = set(cfg.get("ignore_dir_names") or []) | SKIP_DIR_DEFAULT
    ignore_slugs = set(cfg.get("ignore_slugs") or [])
    expand = set(cfg.get("expand_children") or [])
    found: List[Tuple[str, Path]] = []
    seen_paths = set()

    def add(slug: str, path: Path) -> None:
        if slug in ignore_slugs:
            return
        resolved = path.resolve()
        key = str(resolved).lower()
        if key in seen_paths:
            return
        seen_paths.add(key)
        found.append((slug, resolved))

    # 1. Configured roots
    for root in cfg.get("roots") or []:
        root_path = Path(root).expanduser()
        if not root_path.is_dir():
            continue
        try:
            for child in sorted(root_path.iterdir()):
                if not child.is_dir() or child.name in ignore_names:
                    continue
                if child.name.startswith("."):
                    continue
                add(child.name, child)
                if child.name in expand:
                    for nested in sorted(child.iterdir()):
                        if not nested.is_dir() or nested.name in ignore_names:
                            continue
                        if nested.name.startswith("."):
                            continue
                        if _looks_like_project(nested):
                            add(nested.name, nested)
        except OSError:
            pass

    # 2. Auto-discovered IDE workspaces (Zero manual folder searching!)
    for ws_path in discover_ide_workspaces():
        if ws_path.name in ignore_names or ws_path.name.startswith("."):
            continue
        add(ws_path.name, ws_path)

    return found


def inventory_report() -> dict[str, Any]:
    tracked = parse_projects()
    by_slug = {p.slug: p for p in tracked}
    by_path = {
        str(p.path_obj.resolve()).lower(): p for p in tracked if p.path_obj.exists()
    }
    disk = discover_disk()
    unknown = []
    known = []
    moved = []
    seen_moved_slugs = set()

    for slug, path in disk:
        resolved = path.resolve()
        key = str(resolved).lower()
        if key in by_path:
            known.append({"slug": slug, "path": str(resolved), "status": "tracked"})
        elif slug in by_slug:
            existing_p = by_slug[slug]
            if existing_p.path_obj.exists():
                unknown.append({"slug": slug, "path": str(resolved)})
            else:
                moved.append(
                    {
                        "slug": slug,
                        "old_path": existing_p.path,
                        "new_path": str(resolved),
                        "confidence": "high",
                    }
                )
                seen_moved_slugs.add(slug)
        else:
            unknown.append({"slug": slug, "path": str(resolved)})

    missing = []
    for p in tracked:
        if not p.path_obj.exists():
            missing.append({"slug": p.slug, "path": p.path})

    # Additional moved-repo heuristic for renamed directories
    for m in missing:
        if m["slug"] in seen_moved_slugs:
            continue
        old_slug = m["slug"].lower()
        old_dir_name = Path(m["path"]).name.lower()
        for u in unknown:
            u_slug = u["slug"].lower()
            u_path = Path(u["path"])
            u_dir_name = u_path.name.lower()
            is_exact = u_slug == old_slug or u_dir_name == old_dir_name
            is_partial = (
                len(old_slug) >= 3 and (old_slug in u_slug or u_slug in old_slug)
            ) or (
                len(old_dir_name) >= 3
                and (old_dir_name in u_dir_name or u_dir_name in old_dir_name)
            )
            if is_exact or is_partial:
                moved.append(
                    {
                        "slug": m["slug"],
                        "old_path": m["path"],
                        "new_path": u["path"],
                        "confidence": "high" if is_exact else "medium",
                    }
                )
                seen_moved_slugs.add(m["slug"])
                break

    # Disambiguate slug collisions among unknown projects
    slug_counts: dict[str, int] = {}
    for u in unknown:
        s = u["slug"]
        slug_counts[s] = slug_counts.get(s, 0) + 1
    for u in unknown:
        if slug_counts[u["slug"]] > 1:
            p = Path(u["path"])
            parent_name = p.parent.name.lower()
            if parent_name and parent_name not in (
                "coding",
                "src",
                "code",
                "dev",
                "developer",
            ):
                u["suggested_slug"] = f"{parent_name}-{u['slug']}"

    cfg = load_scan()
    return {
        "tracked": [p.__dict__ for p in tracked],
        "unknown": unknown,
        "missing": missing,
        "moved": moved,
        "ignored": cfg.get("ignore_slugs") or [],
        "known_on_disk": known,
    }


def stub_project_md(p: Project) -> str:
    return (
        f"---\n"
        f"slug: {p.slug}\n"
        f"path: {p.path}\n"
        f"role: {p.role}\n"
        f"stack: {p.stack}\n"
        f"status: {p.status}\n"
        f"provenance: agent\n"
        f"---\n\n"
        f"# {p.slug}\n\n"
        f"{p.role} · `{p.stack}` · {p.status}\n\n"
        f'Path: `{p.path}`. MCP `get_project_memories("{p.slug}")` for in-tree memory.\n'
    )


def repo_gitignore_covers_agents(text: str) -> bool:
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s in (".agents/", ".agents", "/.agents/", "/.agents"):
            return True
    return False


def ensure_repo_agents_gitignored(repo: Path) -> None:
    """Project memory lives in ``<repo>/.agents/`` and must never be committed."""
    if not repo.is_dir() or is_engine_repo(repo):
        return
    gi = repo / ".gitignore"
    existing = _read(gi) if gi.exists() else ""
    if repo_gitignore_covers_agents(existing):
        return
    if existing and not existing.endswith("\n"):
        existing += "\n"
    gi.write_text(existing + ".agents/\n", encoding="utf-8")


def ensure_project_file(p: Project, overwrite_empty: bool = False) -> None:
    assert_project_plane_accessible(p)
    if is_engine_repo(p.path_obj):
        p.user_link_path.parent.mkdir(parents=True, exist_ok=True)
        if overwrite_empty or not p.user_link_path.exists():
            _write(p.user_link_path, stub_project_md(p))
        return
    dest = p.detail_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not is_engine_repo(p.path_obj):
        ensure_staging_inbox(p.memory_dir)
        if p.path_obj.is_dir():
            ensure_repo_agents_gitignored(p.path_obj)
            gi = dest.parent / ".gitignore"
            if not gi.exists():
                _write(gi, "*\n!.gitignore\n")
    if overwrite_empty or not dest.exists():
        _write(dest, stub_project_md(p))
    if overwrite_empty or not p.user_link_path.exists():
        _write(p.user_link_path, stub_project_md(p))


def register_project(
    slug: str,
    path: str,
    role: str = "unclassified",
    stack: str = "—",
    status: str = "active",
) -> Project:
    slug = slug.strip()
    path = str(Path(path).expanduser().resolve())
    p = Project(slug=slug, path=path, role=role, stack=stack, status=status)
    assert_project_plane_accessible(p)
    save_host_path(slug, path)
    projects = parse_projects()
    existing = {p.slug: p for p in projects}
    existing[slug] = p
    write_projects(list(existing.values()))
    ensure_project_file(p)
    return p


def ignore_slug(slug: str) -> None:
    cfg = load_scan()
    ignored = list(cfg.get("ignore_slugs") or [])
    if slug not in ignored:
        ignored.append(slug)
        cfg["ignore_slugs"] = sorted(ignored)
        save_scan(cfg)
    key = slug.strip().lower()
    projects = parse_projects()
    kept = [p for p in projects if p.slug.lower() != key]
    if len(kept) != len(projects):
        write_projects(kept)


def is_compact_always_on() -> bool:
    cfg = load_scan()
    return bool(cfg.get("compact_always_on", True))


def compact_projects_text(projects: List[Project]) -> str:
    lines = [
        "# Projects (Compact)",
        "",
        "Use MCP `get_project_memories(project=slug)`. "
        "`search_memory` without `project=` is the user store only; pass `project=` for a repo.",
        "",
        "| slug | role | stack | status |",
        "| --- | --- | --- | --- |",
    ]
    for p in projects:
        lines.append(f"| {p.slug} | {p.role} | {p.stack} | {p.status} |")
    return "\n".join(lines) + "\n"


def always_on_body() -> str:
    from .rules import render_rules

    user = _read(_attr("USER_MD")).strip()
    rules_block = render_rules()
    skills_note = ""
    try:
        from .skills import load_active_skills_config, SKILLS_NOTE

        cfg = load_active_skills_config()
        if cfg.get("active_skills"):
            skills_note = SKILLS_NOTE
    except Exception:
        skills_note = ""

    header_parts = []
    if rules_block:
        header_parts.append(rules_block)
    if skills_note and skills_note not in user:
        header_parts.append(skills_note)

    if header_parts:
        header_block = "\n\n".join(header_parts)
        user = f"{header_block}\n\n{user}" if user else header_block
    if is_compact_always_on():
        projects = compact_projects_text(parse_projects()).strip()
    else:
        projects = _read(_attr("PROJECTS_MD")).strip()
    summary = staging_status_summary()
    nag = summary.get("nag")
    alert_section = ""
    if nag:
        level = summary.get("nag_level") or "soft"
        if level == "strong":
            alert_section = (
                "\n\n---\n\n"
                "# Active Alerts\n\n"
                f"> **Staging backlog**: {nag}\n"
            )
        else:
            alert_section = (
                "\n\n---\n\n"
                "# Active Alerts\n\n"
                f"> **Staging note**: {nag}\n"
            )
    return f"{user}\n\n---\n\n{projects}{alert_section}\n"


def agent_rule_text() -> str:
    return (
        "---\n"
        f"description: {profile_title()}. Always apply.\n"
        "alwaysApply: true\n"
        "---\n\n"
        f"{MARKER}\n\n"
        f"{always_on_body().strip()}\n\n"
        f"{MARKER_END}\n"
    )


def gemini_agents_text() -> str:
    return splice_memory_inject("", always_on_body())


def project_agents_text(p: Project) -> str:
    from .rules import render_rules

    text = (
        f"# Project: {p.slug}\n\n"
        f"**Path:** `{p.path}`  \n"
        f"**Role:** {p.role}  \n"
        f"**Stack:** {p.stack}\n\n"
        f"In-tree memory: `.agents/memory/` (staging inbox — distill, do not hoard). "
        f"Global profile: `~/.agents/AGENTS.md`. "
        f'MCP `search_memory` / `get_project_memories("{p.slug}")` for detail.\n'
    )
    overlay = render_rules(p.slug, include_global=False)
    return f"{text}\n{overlay}\n" if overlay else text


def purge_legacy_rules(rules_dir: Path) -> List[str]:
    """Delete old rule filenames so alwaysApply does not double-load."""
    if not rules_dir.is_dir():
        return []
    current = agent_rule_name().lower()
    removed: List[str] = []
    for path in list(rules_dir.iterdir()):
        if not path.is_file():
            continue
        name = path.name.lower()
        if name == current:
            continue
        stem = path.stem.lower()
        drop = stem in LEGACY_RULE_STEMS
        if not drop and path.suffix.lower() in {".mdc", ".md", ".mdr"}:
            body = _read(path)
            if (MARKER in body or LEGACY_MARKER in body) and not has_text_outside_memory_block(
                body
            ):
                drop = True
        if drop:
            path.unlink()
            removed.append(str(path))
    return removed


def iter_rules_dirs() -> List[Path]:
    seen = set()
    out: List[Path] = []

    def add(path: Path) -> None:
        key = str(path).lower()
        if key in seen:
            return
        seen.add(key)
        out.append(path)

    add(_attr("AGENTS_RULES"))
    for rules_dir in _host_rule_dirs():
        add(rules_dir)
    return out


def purge_legacy_rules_everywhere() -> List[str]:
    removed: List[str] = []
    for rules_dir in iter_rules_dirs():
        removed.extend(purge_legacy_rules(rules_dir))
    return removed


def _is_git_symlink_stub(path: Path) -> bool:
    """True when a Windows checkout turned a git symlink into a 9-byte path file."""
    try:
        if path.is_symlink():
            return False
    except OSError:
        pass
    if not path.exists() or path.stat().st_size > 64:
        return False
    return _read(path).strip() in {"AGENTS.md", "CLAUDE.md"}


def _is_foreign_instruction_file(path: Path) -> bool:
    """True if the file has text we must not delete (outside the memory brackets)."""
    if not path.exists() and not path.is_symlink():
        return False
    if _is_git_symlink_stub(path):
        return False
    return has_text_outside_memory_block(_read(path))


def _ensure_claude_pointer(path: Path) -> None:
    text = _read(path)
    if POINTER_MARK in text:
        return
    extra = (
        f"\n\n{POINTER_MARK}\n"
        "Also read `AGENTS.md` in this folder (bound to `~/.agents/AGENTS.md`) "
        "for user memory.\n"
    )
    path.write_text(
        text.rstrip() + extra + ("\n" if not extra.endswith("\n") else ""),
        encoding="utf-8",
    )


def _bound_to(link: Path, target: Path) -> bool:
    if not target.exists():
        return False
    try:
        if link.is_symlink():
            got = Path(os.readlink(str(link)))
            if not got.is_absolute():
                got = link.parent / got
            return got.resolve() == target.resolve()
        if not link.exists():
            return False
        ls, ts = link.stat(), target.stat()
        return ls.st_ino == ts.st_ino and ls.st_dev == ts.st_dev
    except OSError:
        return False


def bind_to(link: Path, target: Path, force: bool = False) -> Tuple[str, str]:
    """Point `link` at `target`: symlink, else hardlink, else copy.

    Returns ``(path, method)`` where method is ``symlink``, ``hardlink``,
    ``copy``, ``skip``, or ``already``.
    """
    target = Path(target)
    if not target.exists():
        raise FileNotFoundError(target)
    link = Path(link)
    link.parent.mkdir(parents=True, exist_ok=True)
    if _bound_to(link, target):
        return str(link), "already"
    if link.exists() or link.is_symlink():
        if (
            not force
            and _is_foreign_instruction_file(link)
            and not _is_git_symlink_stub(link)
        ):
            try:
                same = target.exists() and _read(link) == _read(target)
            except OSError:
                same = False
            if not same:
                return "", "skip"
        link.unlink()
    rel = os.path.relpath(str(target), start=str(link.parent))
    try:
        os.symlink(rel, str(link))
        return str(link), "symlink"
    except OSError:
        pass
    try:
        os.link(str(target), str(link))
        return str(link), "hardlink"
    except OSError:
        shutil.copy2(str(target), str(link))
        return str(link), "copy"


def write_instruction_pair(directory: Path, body: str) -> List[str]:
    """Splice memory into AGENTS.md, then bind CLAUDE.md to it.

    Existing text outside `<!-- agents-memory-sync -->` … `<!-- /agents-memory-sync -->`
    is kept. If CLAUDE.md has its own text outside the block, splice there too
    instead of binding (binding would delete it).
    """
    directory.mkdir(parents=True, exist_ok=True)
    agents = directory / "AGENTS.md"
    claude = directory / "CLAUDE.md"
    written = [write_agents_file(agents, body)]
    claude_text = _read(claude) if claude.exists() and not _is_git_symlink_stub(claude) else ""
    if claude_text and has_text_outside_memory_block(claude_text):
        written.append(write_agents_file(claude, body))
        return written
    bound, _method = bind_to(claude, agents)
    if bound:
        written.append(bound)
    return written


def bind_dir_to_canonical(
    directory: Path, canonical: Path
) -> Tuple[List[str], List[str]]:
    """AGENTS.md and CLAUDE.md in `directory` bound to the canonical user file."""
    directory.mkdir(parents=True, exist_ok=True)
    written: List[str] = []
    warnings: List[str] = []
    agents = directory / "AGENTS.md"
    claude = directory / "CLAUDE.md"
    if _is_foreign_instruction_file(agents):
        return written, warnings
    path, method = bind_to(agents, canonical)
    _bind_collect(path, method, written, warnings)
    if _is_foreign_instruction_file(claude):
        _ensure_claude_pointer(claude)
        written.append(str(claude))
        return written, warnings
    path, method = bind_to(claude, agents if agents.exists() else canonical)
    _bind_collect(path, method, written, warnings)
    return written, warnings


def bind_claude_home(canonical: Path) -> Tuple[List[str], List[str]]:
    """Splice memory into ~/.claude/AGENTS.md. Do not replace a foreign CLAUDE.md."""
    _attr("CLAUDE_HOME").mkdir(parents=True, exist_ok=True)
    written: List[str] = []
    warnings: List[str] = []
    inner = always_on_body()
    agents = _attr("CLAUDE_HOME") / "AGENTS.md"
    written.append(write_agents_file(agents, inner, canonical=canonical))
    claude = _attr("CLAUDE_HOME") / "CLAUDE.md"
    claude_text = _read(claude) if claude.exists() and not _is_git_symlink_stub(claude) else ""
    if claude_text and has_text_outside_memory_block(claude_text):
        written.append(write_agents_file(claude, inner))
        return written, warnings
    path, method = bind_to(claude, agents)
    _bind_collect(path, method, written, warnings)
    return written, warnings


def _bind_collect(
    path: str, method: str, written: List[str], warnings: List[str]
) -> None:
    if path:
        written.append(path)
    if method == "copy":
        warnings.append(
            f"{path}: bound by copy (symlink/hardlink failed — may drift; see LAYOUT.md / README)"
        )


def repair_instruction_stub(directory: Path) -> List[str]:
    """Replace a 9-byte git-symlink checkout (or an identical copy) with a bind to AGENTS.md.

    The engine repo root always binds: CLAUDE.md and AGENTS.md are the same content.
    """
    agents = directory / "AGENTS.md"
    claude = directory / "CLAUDE.md"
    if not agents.exists():
        return []
    force = directory.resolve() == ROOT.resolve()
    same = False
    try:
        same = (
            claude.exists()
            and not claude.is_symlink()
            and _read(claude) == _read(agents)
        )
    except OSError:
        same = False
    stub = _is_git_symlink_stub(claude)
    if _is_foreign_instruction_file(claude) and not stub and not same and not force:
        return []
    if (
        force
        and (claude.exists() or claude.is_symlink())
        and not _bound_to(claude, agents)
    ):
        claude.unlink()
    bound, method = bind_to(claude, agents)
    return [bound] if bound else []


def inject_into_repo(p: Project) -> List[str]:
    written: List[str] = []
    repo = p.path_obj
    if not repo.is_dir() or is_engine_repo(repo):
        return written
    ensure_project_file(p)
    written.append(str(p.detail_path))
    written.append(str(p.user_link_path))
    written.extend(write_instruction_pair(repo / ".agents", project_agents_text(p)))
    return written


def _machine_paths_block() -> str:
    py = sys.executable
    roots = ", ".join(f"`{r}`" for r in scan_roots()) or "`scan.json` roots"
    return (
        f"Install (engine): `{ROOT}`  \n"
        f"User memory: `{_attr('USER_MEMORY')}`  \n"
        f"Project memory: `<repo>/.agents/memory`  \n"
        f"Agent rule: `{_attr('AGENTS_RULES') / agent_rule_name()}`  \n"
        f"Scan roots: {roots}\n\n"
        "Scripts (any workspace, after `pip install -e` this clone):\n\n"
        "```powershell\n"
        f"{py} -m agents_memory inventory\n"
        f"{py} -m agents_memory inventory --json\n"
        f"{py} -m agents_memory sync\n"
        f"{py} -m agents_memory ingest catalog\n"
        f"{py} -m agents_memory ingest run\n"
        "```\n\n"
        "Register:\n\n"
        "```powershell\n"
        f'{py} -m agents_memory inventory --register SLUG "C:\\path\\to\\repo" "role here" "stack here"\n'
        "```\n"
    )


def machine_skill_text() -> str:
    template = _read(SKILL_TEMPLATE)
    if not template:
        return ""
    if PATHS_BEGIN in template and PATHS_END in template:
        return splice_region(template, PATHS_BEGIN, PATHS_END, _machine_paths_block())
    return template


def install_skills() -> List[str]:
    text = machine_skill_text()
    written: List[str] = []
    if text:
        targets = [
            Path.home() / ".cursor" / "skills" / "memory-sync" / "SKILL.md",
            Path.home() / ".gemini" / "config" / "skills" / "memory-sync" / "SKILL.md",
        ]
        for path in targets:
            _write(path, text)
            written.append(str(path))

    distill_src = (
        (ROOT / "skills" / "memory-distill" / "SKILL.md")
        if (ROOT / "skills" / "memory-distill" / "SKILL.md").is_file()
        else (PACKAGE_DIR / "bundled" / "skills" / "memory-distill" / "SKILL.md")
    )
    if distill_src.is_file():
        d_text = _read(distill_src)
        d_targets = [
            Path.home() / ".cursor" / "skills" / "memory-distill" / "SKILL.md",
            Path.home()
            / ".gemini"
            / "config"
            / "skills"
            / "memory-distill"
            / "SKILL.md",
        ]
        for path in d_targets:
            _write(path, d_text)
            written.append(str(path))
    return written


def sync_injection(include_repos: bool = True) -> Tuple[List[str], List[str]]:
    ensure_memory_layout()
    written: List[str] = []
    warnings: List[str] = []
    inner = always_on_body()
    _attr("HOST_DIR").mkdir(parents=True, exist_ok=True)
    written.append(write_agents_file(_attr("HOME_AGENTS"), inner))
    written.extend(repair_instruction_stub(_attr("HOST_DIR")))
    for host_agents in (_gemini_agents_path(), zed_config_dir() / "AGENTS.md"):
        written.append(write_agents_file(host_agents, inner, canonical=_attr("HOME_AGENTS")))
    claude_written, claude_warn = bind_claude_home(_attr("HOME_AGENTS"))
    written.extend(claude_written)
    warnings.extend(claude_warn)
    _attr("AGENTS_RULES").mkdir(parents=True, exist_ok=True)
    rule = canonical_agent_rule()
    _write(rule, agent_rule_text())
    written.append(str(rule))
    host_rules, host_warn = bind_host_rules(rule)
    written.extend(host_rules)
    warnings.extend(host_warn)
    written.extend(purge_legacy_rules_everywhere())
    written.extend(install_skills())
    written.extend(mirror_skills_to_zed())
    written.append(merge_agent_mcp())
    written.append(merge_zed_mcp())
    if include_repos:
        for p in parse_projects():
            written.extend(inject_into_repo(p))
        written.extend(purge_legacy_rules_everywhere())
    return written, warnings


def line_content_hash(text: str) -> str:
    """Stable 8-character hex hash of normalized line content."""
    clean = text.strip()
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()[:8]


def file_id(path: Path) -> str:
    path = path.resolve()
    ms = memory_store()
    if ms.has_split_user_plane or _planeless_shared_workspace(ms):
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
    for p in parse_projects():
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


def resolve_memory_path(rel: str) -> Path:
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
        ms = memory_store()
        # Zero-exception privacy gate: the active user plane is the only
        # user plane this process may resolve. Ambient shared turns have none.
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
                    allowed = actor_root is not None and target.is_relative_to(actor_root)
                if not allowed:
                    raise ValueError(
                        f"memory path {rel!r} escapes every store root"
                    )
        bases = [_attr("USER_MEMORY"), _attr("AGENTS_RULES")]
        if ms.has_split_user_plane:
            bases.extend([ms.workspace_memory, ms.workspace_rules])
        bases.extend(p.memory_dir for p in parse_projects())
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
            memory_store().workspace_memory, rel[len("workspace/") :], "workspace"
        )
    if rel.startswith("workspace-rules/"):
        return _confine_rules_path(
            memory_store().workspace_rules,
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
        p = projects_by_slug().get(slug)
        if not p:
            raise FileNotFoundError(rel)
        assert_project_plane_accessible(p)
        if not inner:
            return p.detail_path
        return _confine(p.memory_dir, inner, f"project/{slug}")
    legacy = _confine(_attr("USER_MEMORY"), rel, "user")
    if legacy.exists():
        return legacy
    if rel.startswith("projects/"):
        slug = Path(rel).stem
        p = projects_by_slug().get(slug)
        if p:
            assert_project_plane_accessible(p)
            return p.detail_path
    if "/" in rel or "." in rel:
        return legacy
    raise FileNotFoundError(rel)


def _effective_rules_read_path(path: Path) -> Optional[Path]:
    """Resolve rules reads through the sync union; writes never use this."""
    from agents_workspace.fileoverlay import (
        effective_file,
        read_projection_manifest,
        valid_overlay_rel,
    )

    try:
        ms = memory_store()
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


def read_memory_file(file_id_or_path: str) -> str:
    """Read the raw content of any memory or rule file by id or path."""
    path = resolve_memory_path(file_id_or_path)
    path = _effective_rules_read_path(path)
    if path is None or not path.is_file():
        raise FileNotFoundError(
            f"Memory file not found: {file_id_or_path}. Do NOT retry the "
            "identical id - discover valid ids first (search_memory or the "
            "files list). file_ids are namespaced: 'user/<path>' (user plane, "
            "e.g. 'user/USER.md', 'user/notes/preferences/x.md'), "
            "'workspace/<path>', 'project/<slug>/<path>', 'rules/<name>'. "
            "Bare names like 'USER.md' resolve against the user plane only "
            "when it is configured; a missing file means the id is wrong or "
            "the file genuinely does not exist yet."
        )
    return _read(path)


def _frontmatter_fence(lines: List[str]) -> int:
    """Closing fence index for a frontmatter block, or -1."""
    if not lines or lines[0].strip() != "---":
        return -1
    for idx in range(1, min(len(lines), 200)):
        if lines[idx].strip() == "---":
            return idx
    return -1


def _with_created_frontmatter_provenance(content: str, provenance: str = "agent") -> str:
    """Add provenance to a newly created fenced file when absent."""
    lines = content.splitlines()
    closing = _frontmatter_fence(lines)
    if closing < 0:
        return content
    for line in lines[1:closing]:
        if re.match(r"^\s*provenance\s*:", line):
            return content
    lines.insert(closing, f"provenance: {provenance}")
    return "\n".join(lines) + ("\n" if content.endswith("\n") else "")


def _with_preserved_frontmatter_pins(previous: str, content: str) -> str:
    """Carry pin/provenance scalars forward when an edit omits them.

    Recompiles and agent rewrites must not silently drop human pin metadata.
    An explicitly supplied new value remains authoritative: this is pin
    preservation, not a freeze on legitimate rechecking or provenance updates.
    """
    pin_keys = ("provenance", "pin_kind", "checked_at")
    old_lines = previous.splitlines()
    new_lines = content.splitlines()
    old_close = _frontmatter_fence(old_lines)
    new_close = _frontmatter_fence(new_lines)
    if old_close < 0 or new_close < 0:
        return content
    present = {
        key
        for key in pin_keys
        if any(re.match(rf"^\s*{re.escape(key)}\s*:", line) for line in new_lines[1:new_close])
    }
    carry = []
    for key in pin_keys:
        if key in present:
            continue
        for line in old_lines[1:old_close]:
            if re.match(rf"^\s*{re.escape(key)}\s*:", line):
                carry.append(line)
                break
    if not carry:
        return content
    for offset, line in enumerate(carry):
        new_lines.insert(new_close + offset, line)
    return "\n".join(new_lines) + ("\n" if content.endswith("\n") else "")


def write_memory_file(
    file_id_or_path: str,
    content: str,
    auto_sync: Optional[bool] = None,
    scope: str = "",
) -> MemoryReceipt:
    """Write/overwrite any memory or rule file and automatically sync to all IDEs/CLIs.

    Returns a ``MemoryReceipt`` (a ``str`` of the stable id) only after the
    persisted bytes are read back and match. A missing, partial, or mismatched
    write raises ``MemoryWriteVerificationError`` instead of a success value.
    Secret spans are replaced with ``[redacted]`` before the write; the rest
    of the markdown is kept. ``secrets_redacted`` is that count.
    """
    from .redact import redact_secrets

    scope = (scope or "").strip().lower()
    ms = memory_store()
    if scope == "user" and ms.is_shared_workspace and ms.user_plane is None:
        raise PermissionError("cannot write to user memory from a shared workspace")
    if scope == "workspace" and not file_id_or_path.startswith(
        ("user/", "workspace/", "project/", "rules/", "workspace-rules/")
    ):
        file_id_or_path = f"workspace/{file_id_or_path}"
    auto_sync = _auto_sync(auto_sync)
    red = redact_secrets(content)
    content = red.text
    path = resolve_memory_path(file_id_or_path)
    _refuse_rules_write(path)
    _refuse_frozen_rejected_write(path, "overwrite")
    with _memory_write_lock(path):
        existed = path.is_file()
        previous = _read(path) if existed else ""
        write_content = (
            _with_created_frontmatter_provenance(content)
            if not existed and path.suffix.lower() == ".md"
            else _with_preserved_frontmatter_pins(previous, content)
        )
        receipt = _persist_memory_file(path, write_content)
        content = write_content
    receipt.secrets_redacted = red.count
    _note_memory_write(path, previous, content)
    clear_memory_cache()
    if auto_sync:
        _finish_store_write()
    return receipt


def _refuse_rules_write(path: Path) -> None:
    """Hard-rule files are user-owned (see rules.py); vault CRUD must not edit them."""
    from .rules import assert_agent_write_allowed

    assert_agent_write_allowed(path)


def _note_memory_write(path: Path, previous: str, content: str) -> None:
    """No-op hook retained for local rules/store compatibility."""
    return


def _markdown_under(root: Path) -> List[Path]:
    if not root.is_dir():
        return []
    return sorted(p for p in _walk_files(root, ".md") if p.is_file())


SEARCH_ALL = "*"
EXACT_HITS_PER_FILE = 2


def resolve_search_project(project: str) -> str:
    """Normalize search scope. Empty = user store only. `*` / `all` = every clone."""
    token = (project or "").strip()
    if token.lower() in ("*", "all"):
        return SEARCH_ALL
    return token


def project_slug_for_cwd(cwd: Optional[Path] = None) -> str:
    """Registered clone that contains cwd, longest path wins. Else empty."""
    try:
        here = (cwd or Path.cwd()).resolve()
    except OSError:
        return ""
    best = ""
    best_len = -1
    for p in parse_projects():
        if not p.path_obj.is_dir():
            continue
        root = p.path_obj.resolve()
        if here == root or root in here.parents:
            n = len(root.parts)
            if n > best_len:
                best = p.slug
                best_len = n
    return best


def iter_user_memory_files() -> List[Path]:
    """Markdown under the user-plane memory (``<ws>/memory`` when unsplit).

    Uses the module-attr resolution chain so patched test/debug overrides
    win, exactly like the legacy user store. Planeless shared turns have no
    user corpus at all; their fallback ``USER_MEMORY`` path is workspace
    memory and must not be relabeled as private user memory."""
    ms = memory_store()
    if _planeless_shared_workspace(ms):
        return []
    return [
        p
        for p in _markdown_under(_attr("USER_MEMORY"))
        if "mirror" not in p.parts
    ]


def iter_workspace_memory_files() -> List[Path]:
    """Markdown strictly under ``<ws>/memory`` — empty when unsplit solo (the
    workspace memory IS the user memory on unmigrated hosts)."""
    ms = memory_store()
    if not ms.has_split_user_plane and not _planeless_shared_workspace(ms):
        return []
    return [
        p
        for p in _markdown_under(ms.workspace_memory)
        if "mirror" not in p.parts
    ]


_SEARCH_SCOPES = frozenset({"", "workspace", "user", "project", "all"})


def iter_project_memory_files(slug: str = "") -> List[Path]:
    files: List[Path] = []
    for p in parse_projects():
        if slug and p.slug != slug:
            continue
        if path_in_nonactive_user_plane(p.memory_dir):
            continue
        if p.path_obj.is_dir():
            folder = p.path_obj / ".agents" / "memory"
            files.extend(_markdown_under(folder))
            continue
        if p.detail_path.exists():
            files.append(p.detail_path)
    return files


def iter_memory_files(project: str = "") -> List[Path]:
    """Search file set: scoped project trees first, then user store.

    Empty project → user store only. `*` → every registered clone + user.
    A slug → that clone + user. `iter_project_memory_files()` with no slug
    still lists every clone (check/inventory).
    """
    seen: set[str] = set()
    out: List[Path] = []
    token = resolve_search_project(project)
    if token == SEARCH_ALL:
        chunks = iter_project_memory_files("")
    elif token:
        chunks = iter_project_memory_files(token)
    else:
        chunks = []
    chunks.extend(iter_user_memory_files())
    for path in chunks:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


_MEMORY_FILE_CACHE: dict[str, Tuple[float, List[str]]] = {}


def clear_memory_cache() -> None:
    _MEMORY_FILE_CACHE.clear()


def _agent_turn() -> bool:
    """True inside a workspace-scoped agent turn or its MCP child process."""
    return bool(os.environ.get("AGENTS_WORKSPACE", "").strip())


def host_sync_allowed() -> bool:
    """False inside a workspace-scoped agent turn unless explicitly opted in.

    Host-global mutations (``host_paths.json``, ``~/.agents/AGENTS.md``,
    IDE configs) must not be written from inside a Klanker/agent turn —
    the turn workspace is not the host owner. Same turn detection as
    ``_auto_sync()``; ``AGENTS_MEMORY_ALLOW_HOST_SYNC=1`` overrides.
    """
    if os.environ.get("AGENTS_MEMORY_ALLOW_HOST_SYNC", "").strip() == "1":
        return True
    return not _agent_turn()


def host_sync_refusal() -> str:
    return (
        "Refused: running inside an agent turn (AGENTS_WORKSPACE is set). "
        "Host-global mutations (host_paths.json, ~/.agents/AGENTS.md, IDE "
        "configs) are blocked in turn context. Run outside a turn or set "
        "AGENTS_MEMORY_ALLOW_HOST_SYNC=1 to override."
    )


def _auto_sync(auto_sync: Optional[bool]) -> bool:
    """Resolve ``auto_sync=None`` per caller context.

    Inside an agent turn (``AGENTS_WORKSPACE`` set) workspace memory tools
    default to no injection rewrite — they must not rewrite host-global
    ``~/.agents/AGENTS.md`` / IDE configs. Human-driven sync passes
    ``auto_sync=True`` explicitly or runs outside a workspace turn.
    """
    if auto_sync is None:
        return not _agent_turn()
    return bool(auto_sync)


def _index_upsert(path: Path) -> None:
    """Keep ``.index/fts.sqlite`` in step with a persisted memory file."""
    try:
        from . import index as _idx

        _idx.upsert_document(path)
    except Exception as exc:
        print(
            "agents-memory: FTS index update failed; next search will rebuild "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )


def _index_remove(doc_id: str) -> None:
    """Drop a deleted file's row so get_related/FTS stop serving it."""
    try:
        from . import index as _idx

        _idx.remove_document(doc_id)
    except Exception as exc:
        print(
            "agents-memory: FTS index removal failed; next search will rebuild "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )


def _finish_store_write() -> None:
    """Rewrite IDE injection after store mutations."""
    try:
        sync_injection(include_repos=True)
    except Exception:
        pass


def _read_cached_lines(path: Path) -> List[str]:
    key = str(path.resolve())
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    cached = _MEMORY_FILE_CACHE.get(key)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    text = _read(path)
    lines = text.splitlines()
    _MEMORY_FILE_CACHE[key] = (mtime, lines)
    return lines


def _memory_hit_plane(ident: str) -> tuple[str, str]:
    head, _, rest = ident.partition("/")
    if head == "project":
        return "project", rest.partition("/")[0]
    if head == "workspace":
        return "workspace", ""
    return "user", ""


def _line_search_hit(ident: str, line_no: int, text: str) -> dict[str, Any]:
    clean = text.strip()
    plane, project = _memory_hit_plane(ident)
    return {
        "id": f"{ident}:{line_no}#{line_content_hash(clean)}",
        "file": ident,
        "line": line_no,
        "text": clean,
        "source": "memory",
        "store": "memory",
        "plane": plane,
        "project": project,
        "provenance": {"source": "memory-markdown"},
    }


def _fts_file_hit(fid: str, query: str) -> Optional[dict[str, Any]]:
    """Map a ranked document id to a real line hit (word match, then char-ngram fallback)."""
    try:
        path = resolve_memory_path(fid)
    except (FileNotFoundError, OSError, ValueError):
        return None
    if not path.is_file():
        return None
    terms = [t.lower() for t in re.findall(r"\w+", query)]
    if not terms:
        return None
    lines = _read_cached_lines(path)
    for i, line in enumerate(lines, 1):
        low = line.lower()
        if any(t in low for t in terms):
            return _line_search_hit(fid, i, line)
    # Hybrid TF-IDF fallback: morphology/compound or cross-lingual hits may match
    # via char n-grams rather than literal whole-word substrings. Pick the line
    # with the strongest n-gram overlap, else the first non-empty body line.
    from .tfidf import extract_features

    q_feats = set(extract_features(query))
    best_idx = 0
    best_line = ""
    best_overlap = 0
    first_idx = 0
    first_line = ""
    in_fm = False
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if i == 1 and stripped == "---":
            in_fm = True
            continue
        if in_fm:
            if stripped == "---":
                in_fm = False
            continue
        if not stripped:
            continue
        if first_idx == 0:
            first_idx, first_line = i, line
        if q_feats:
            overlap = len(q_feats & set(extract_features(stripped)))
            if overlap > best_overlap:
                best_overlap = overlap
                best_idx, best_line = i, line
    if best_idx:
        return _line_search_hit(fid, best_idx, best_line)
    if first_idx:
        return _line_search_hit(fid, first_idx, first_line)
    return None


def _scoped_search_files(ms: MemoryStore, scope: str, token: str) -> List[Path]:
    """File set for one search: scope-aware plane union with dedupe."""
    if not ms.has_split_user_plane and not _planeless_shared_workspace(ms):
        # Unmigrated solo hosts have no separate workspace corpus, but project
        # scope is still strict and scope=all still includes every legal plane.
        if scope == "project":
            return iter_project_memory_files(token)
        if scope == "all":
            return iter_user_memory_files() + iter_project_memory_files("")
        return iter_memory_files(project=token)
    seen: set[str] = set()
    out: List[Path] = []

    def _add(paths: List[Path]) -> None:
        for path in paths:
            key = os.path.normcase(os.path.abspath(path))
            if key in seen:
                continue
            seen.add(key)
            out.append(path)

    if scope == "project":
        _add(iter_project_memory_files(token))
        return out
    if scope == "all":
        # Genuinely all planes: workspace + user + every project memory file.
        _add(iter_workspace_memory_files())
        _add(iter_user_memory_files())
        _add(iter_project_memory_files(""))
        return out

    project_files: List[Path] = []
    if token == SEARCH_ALL:
        project_files = iter_project_memory_files("")
    elif token:
        project_files = iter_project_memory_files(token)
    if scope == "workspace":
        _add(iter_workspace_memory_files())
    elif scope == "user":
        _add(iter_user_memory_files())
    else:
        # Default: workspace hits first, then user-plane memory.
        _add(iter_workspace_memory_files())
        _add(iter_user_memory_files())
    _add(project_files)
    return out


def _bulk_memory_file_ids(paths: List[Path], ms: MemoryStore) -> List[str]:
    """file_id() for one search batch without re-resolving the workspace per file.

    ``file_id`` is deliberately dynamic for correctness in multi-workspace
    processes. Search already knows the batch's store, so resolving plane and
    project roots once avoids hundreds of repeated workspace resolutions on
    larger corpora. Fallback order is identical to ``file_id``.
    """
    lexical_user_root = Path(_attr("USER_MEMORY"))
    try:
        user_root = lexical_user_root.resolve()
    except OSError:
        user_root = lexical_user_root.absolute()
    workspace_root: Path | None = None
    if ms.has_split_user_plane or _planeless_shared_workspace(ms):
        try:
            workspace_root = ms.workspace_memory.resolve()
        except OSError:
            workspace_root = ms.workspace_memory.absolute()
    project_roots: List[Tuple[Path, str]] = []
    lexical_project_roots: List[Tuple[Path, str]] = []
    for proj in parse_projects():
        if proj.path_obj.is_dir():
            mem_root = proj.path_obj / ".agents" / "memory"
            lexical_project_roots.append((mem_root, proj.slug))
            try:
                proot = mem_root.resolve()
            except OSError:
                proot = mem_root.absolute()
            project_roots.append((proot, proj.slug))

    def identify(path: Path) -> str:
        # Search paths are normally yielded by rglob under the exact root object,
        # so a lexical relative_to succeeds without a Windows realpath syscall.
        # Resolved paths remain the fallback for symlinked/aliased roots.
        if workspace_root is not None:
            try:
                return f"workspace/{path.relative_to(ms.workspace_memory).as_posix()}"
            except ValueError:
                pass
        try:
            return f"user/{path.relative_to(lexical_user_root).as_posix()}"
        except ValueError:
            pass
        for mem_root, slug in lexical_project_roots:
            try:
                return f"project/{slug}/{path.relative_to(mem_root).as_posix()}"
            except ValueError:
                continue
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path.absolute()
        if workspace_root is not None:
            try:
                return f"workspace/{resolved.relative_to(workspace_root).as_posix()}"
            except ValueError:
                pass
        try:
            return f"user/{resolved.relative_to(user_root).as_posix()}"
        except ValueError:
            pass
        for proot, slug in project_roots:
            try:
                return f"project/{slug}/{resolved.relative_to(proot).as_posix()}"
            except ValueError:
                continue
        return file_id(path)

    return [identify(p) for p in paths]


def canonical_entity_key(fid: str) -> str:
    """Canonical dedupe key for one memory file id.

    klanker sync materializes replicated memory as generated copies under
    ``memory/projection/<rel>`` (marker ``<!-- generated from store.db -->``).
    A copy and its source file are one logical entity: fold
    ``<plane>/projection/<rel>`` onto ``<plane>/<rel>`` so search surfaces one
    hit per entity, never two. Projection copies only exist directly under a
    user/workspace memory root — project/rules ids never rewrite.
    """
    for prefix in ("user/", "workspace/"):
        stem = prefix + "projection/"
        if fid.startswith(stem):
            return prefix + fid[len(stem) :]
    return fid


def _fts_doc_allowed(fid: str, scope: str, token: str) -> bool:
    """Defense-in-depth plane gate for ranked rows before path resolution."""
    head, _, rest = fid.partition("/")
    is_project = head == "project"
    slug = rest.partition("/")[0] if is_project else ""
    project_allowed = is_project and (
        token == SEARCH_ALL or not token or slug == token
    )
    if scope == "all":
        return head in {"user", "workspace", "project"}
    if scope == "project":
        return project_allowed
    allowed = False
    if scope in ("", "user"):
        allowed = allowed or head == "user"
    if scope in ("", "workspace"):
        allowed = allowed or head == "workspace"
    if token:
        allowed = allowed or (is_project and (token == SEARCH_ALL or slug == token))
    return allowed


def _merge_plane_store_hits(
    query: str,
    memory_hits: List[dict[str, Any]],
    limit: int,
    *,
    scope: str,
    project: str,
) -> List[dict[str, Any]]:
    """Level-2 RRF fusion across memory and legally visible plane sources."""
    try:
        from .stores.registry import user_plane_legally_visible
        from .stores.search import extra_store_rankings, rrf_merge

        ms = memory_store()
        extra_rankings, rows = extra_store_rankings(
            query,
            limit=limit,
            scope=scope,
            project=project,
            user_visible=user_plane_legally_visible(ms),
        )
    except Exception as exc:
        print(
            "agents-memory: source fan-out unavailable; using memory only "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        return memory_hits
    for row in rows:
        if "error" in row:
            print(
                f"agents-memory: store {row.get('store', '?')} refused fan-out: "
                f"{row['error']}",
                file=sys.stderr,
            )
    if not extra_rankings:
        return memory_hits
    rankings = [("memory", memory_hits)] + extra_rankings
    return rrf_merge(rankings, limit=limit)


def search_memory(
    query: str,
    project: str = "",
    limit: int = 20,
    scope: str = "",
    include_stores: bool = True,
) -> List[dict]:
    """Exact substring first (capped per file), then FTS5 fill from other files.

    ``scope`` selects the store plane: ``""`` (workspace+user on split solo
    hosts, legacy user store otherwise), ``"workspace"``, ``"user"`` or
    ``"project"``/``"all"``. Shared workspaces never touch the user plane —
    an explicit ``scope="user"`` there raises ``PermissionError``.

    When ``include_stores`` is true, automatic plane sources (workspace
    traces/docs, registered-project repo docs) and legally visible configured
    stores fuse with the unified memory ranking through cross-store RRF.
    Plane isolation still applies: user scope never activates another user's
    plane, workspace scope stays on workspace sources, and project scope is
    bound to registered project slugs.
    """
    scope = (scope or "").strip().lower()
    if scope not in _SEARCH_SCOPES:
        raise ValueError(f"invalid search scope: {scope!r}")
    ms = memory_store()
    if ms.is_shared_workspace and scope == "user" and ms.user_plane is None:
        raise PermissionError("user memory is disabled in shared workspaces")
    limit = max(1, limit)
    q = query.lower().strip()
    token = resolve_search_project(project)
    files = _scoped_search_files(ms, scope, token)
    # Source files scan before generated projection copies (stable sort): when
    # both representations of one entity match, the source hit must win the
    # merge regardless of filename ordering noise.
    scan: List[Tuple[str, Path]] = list(zip(_bulk_memory_file_ids(files, ms), files))
    scan.sort(key=lambda t: canonical_entity_key(t[0]) != t[0])
    exact: List[dict[str, Any]] = []
    per_file: dict[str, int] = {}
    for ident, path in scan:
        n = 0
        for i, line in enumerate(_read_cached_lines(path), 1):
            if not q or q not in line.lower():
                continue
            exact.append(_line_search_hit(ident, i, line))
            n += 1
            if n >= EXACT_HITS_PER_FILE:
                break
        if n:
            per_file[ident] = n

    first_by_file: List[dict[str, Any]] = []
    extra_exact: List[dict[str, Any]] = []
    canon_owner: dict[str, str] = {}
    for hit in exact:
        fid = str(hit["file"])
        canon = canonical_entity_key(fid)
        owner = canon_owner.get(canon)
        if owner is None:
            canon_owner[canon] = fid
            first_by_file.append(hit)
        elif owner == fid:
            extra_exact.append(hit)
        # else: projection/source duplicate of an entity already represented —
        # same logical note, dropped entirely instead of demoted to extras.

    hits: List[dict[str, Any]] = list(first_by_file)
    seen_files = set(canon_owner)

    # The ranked lane is unconditional: a cold or stale index is rebuilt on
    # demand even when exact hits later saturate the result. Exact matches keep
    # priority, but FTS is never allowed to be silently absent merely because
    # nobody ran a separate index command first.
    ranked: List[dict[str, Any]] = []
    try:
        from . import index as _idx

        ranked = _idx.search_hybrid(
            query, project=token, limit=limit, scope=scope
        )
    except Exception as exc:
        # Exact scan remains the degradation path, but the degradation is
        # explicit in the process output instead of a bare except-pass.
        print(
            "agents-memory: FTS ranked lane unavailable; using exact scan only "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )

    def mapped_hit(fid: str, ranked_hit: dict[str, Any]) -> Optional[dict[str, Any]]:
        mapped = _fts_file_hit(fid, query)
        if mapped is None:
            return None
        for key in ("snippet", "rank", "mtime"):
            if key in ranked_hit:
                mapped[key] = ranked_hit[key]
        return mapped

    if len(hits) < limit:
        deferred: dict[str, dict[str, Any]] = {}
        for h in ranked:
            if len(hits) >= limit:
                break
            fid = str(h.get("id") or "").strip()
            if not fid or not _fts_doc_allowed(fid, scope, token):
                continue
            canon = canonical_entity_key(fid)
            if canon in seen_files:
                continue
            if canon != fid:
                # Projection copy: hold back — its source doc may still
                # rank below and must win. Deferred copies whose source
                # never surfaces are projection-only entities (or the
                # source file is gone) and fill in after the source pass.
                if canon not in deferred:
                    mapped = mapped_hit(fid, h)
                    if mapped is not None:
                        deferred[canon] = mapped
                continue
            mapped = mapped_hit(fid, h)
            if mapped is None:
                continue
            hits.append(mapped)
            seen_files.add(canon)
        for canon, mapped in deferred.items():
            if len(hits) >= limit:
                break
            if canon in seen_files:
                continue
            hits.append(mapped)
            seen_files.add(canon)

    if len(hits) < limit:
        for hit in extra_exact:
            if len(hits) >= limit:
                break
            hits.append(hit)

    if include_stores:
        hits = _merge_plane_store_hits(query, hits, limit, scope=scope, project=token)

    return hits[:limit]


KIND_FOLDERS = {
    "concept": "concepts",
    "concepts": "concepts",
    "entity": "entities",
    "entities": "entities",
    "workflow": "workflows",
    "workflows": "workflows",
}

KIND_HELP = (
    "add_memory needs kind=fact|concept|entity|workflow|project|note|scratch|"
    "research|plans|tasks|roadmap|waves|decision|proposed|implemented|rejected|"
    "staging plus name=. collection= is a notes/ folder or a note class "
    "(feature, bug-fix, simplification, architecture, process, testing). "
    "plans/tasks/waves/roadmap/decisions are 001-topic.md. "
    "project= alone writes <repo>/.agents/memory/facts.md (direct fact, skips staging)"
)


def slugify_name(name: str) -> str:
    name = (name or "").strip().replace("\\", "/").split("/")[-1]
    if name.lower().endswith(".md"):
        name = name[:-3]
    name = re.sub(r"[^a-zA-Z0-9._-]+", "-", name).strip("-._").lower()
    if not name:
        raise ValueError("empty name")
    return name


def next_seq(folder: Path) -> int:
    n = 0
    if folder.is_dir():
        for path in folder.glob("*.md"):
            match = SEQ_RE.match(path.stem)
            if match:
                n = max(n, int(match.group(1)))
    return n + 1


def sequential_path(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    slug = slugify_name(name)
    numbered = SEQ_RE.match(slug)
    if numbered and "-" in slug:
        return folder / f"{slug}.md"
    existing = sorted(folder.glob(f"*-{slug}.md")) if folder.is_dir() else []
    plain = folder / f"{slug}.md"
    if plain.exists():
        return plain
    if existing:
        return existing[0]
    return folder / f"{next_seq(folder):03d}-{slug}.md"


def _heading_from_stem(stem: str) -> str:
    return stem.replace("-", " ").replace("_", " ").strip().title()


def memory_file_for(
    kind: str = "",
    name: str = "",
    project: str = "",
    collection: str = "",
    base_dir: "Path | None" = None,
) -> Path:
    """Resolve where a fact belongs. ``base_dir`` overrides the user-store
    root for non-project writes (workspace vs user-plane routing)."""
    kind = (kind or "").strip().lower()
    name = (name or "").strip()
    project = (project or "").strip()
    collection = (collection or "").strip().lower()
    if kind in {"notes"}:
        kind = "note"

    if kind in {"fact", "facts"}:
        slug = project or name
        if slug:
            p = projects_by_slug().get(slug)
            if p:
                ensure_project_file(p)
                if p.path_obj.is_dir():
                    p.memory_dir.mkdir(parents=True, exist_ok=True)
                    return p.memory_dir / "facts.md"
                return (base_dir if base_dir is not None else _attr("USER_MEMORY")) / "notes" / "projects" / slugify_name(slug) / "facts.md"
        return (base_dir if base_dir is not None else _attr("USER_MEMORY")) / f"{slugify_name(name or 'facts')}.md"

    if kind == "scratch" or collection == "scratch":
        return (
            (base_dir if base_dir is not None else _attr("USER_MEMORY")) / "notes" / "scratch" / f"{slugify_name(name or 'captured')}.md"
        )

    if kind in {"staging", "captured"} and not project:
        return (base_dir if base_dir is not None else _attr("USER_MEMORY")) / "staging" / f"{slugify_name(name or 'captured')}.md"

    if kind in NOTE_LIFECYCLES:
        if not project:
            raise ValueError("proposed/implemented/rejected need project=")
        p = projects_by_slug().get(project)
        if not p:
            raise ValueError(f"unknown project '{project}' — register it first")
        ensure_project_file(p)
        cls = collection or "architecture"
        if cls not in NOTE_CLASSES:
            cls = slugify_name(cls)
        folder = p.memory_dir / "notes" / kind / cls
        return sequential_path(folder, name or "note")

    if kind in PROJECT_ARTIFACTS:
        slug = project or name
        p = projects_by_slug().get(slug)
        if not p:
            raise ValueError(f"unknown project '{slug}' — register it first")
        ensure_project_file(p)
        folder_name = PROJECT_ARTIFACTS[kind]
        dest_dir = p.memory_dir / folder_name
        dest_dir.mkdir(parents=True, exist_ok=True)
        if folder_name == "staging":
            stem = slugify_name(name) if name and name != slug else "captured"
            if stem in {"from-chats", "chats"}:
                stem = "from-chats"
            return dest_dir / f"{stem}.md"
        stem = slugify_name(name) if name and name != slug else folder_name.rstrip("s")
        if folder_name in SEQUENTIAL_FOLDERS:
            return sequential_path(dest_dir, stem)
        return dest_dir / f"{stem}.md"

    if kind == "note":
        registered = projects_by_slug()
        stem = slugify_name(name) if name else "captured"
        if collection:
            coll = collection.strip()
            if coll in registered:
                return (
                    (base_dir if base_dir is not None else _attr("USER_MEMORY"))
                    / "notes"
                    / "projects"
                    / slugify_name(coll)
                    / f"{stem}.md"
                )
            return (base_dir if base_dir is not None else _attr("USER_MEMORY")) / "notes" / slugify_name(coll) / f"{stem}.md"
        if project:
            return (
                (base_dir if base_dir is not None else _attr("USER_MEMORY"))
                / "notes"
                / "projects"
                / slugify_name(project)
                / f"{stem}.md"
            )
        return (base_dir if base_dir is not None else _attr("USER_MEMORY")) / "notes" / "scratch" / f"{stem}.md"

    if kind in {"preference", "preferences"}:
        stem = slugify_name(name or "preferences")
        if project:
            p = projects_by_slug().get(project)
            if p:
                return p.memory_dir / "notes" / "preferences" / f"{stem}.md"
        return (base_dir if base_dir is not None else _attr("USER_MEMORY")) / "notes" / "preferences" / f"{stem}.md"

    if kind in {"rule", "rules"}:
        stem = slugify_name(name or "rules")
        if project:
            p = projects_by_slug().get(project)
            if p:
                return p.memory_dir / "notes" / "rules" / f"{stem}.md"
        return _attr("AGENTS_RULES") / f"{stem}.mdc"

    if kind in {"convention", "conventions"}:
        stem = slugify_name(name or "conventions")
        if project:
            p = projects_by_slug().get(project)
            if p:
                return p.memory_dir / "notes" / "conventions" / f"{stem}.md"
        return (base_dir if base_dir is not None else _attr("USER_MEMORY")) / "notes" / "conventions" / f"{stem}.md"

    if kind in {"project", "projects"}:
        slug = slugify_name(name or project)
        p = projects_by_slug().get(slug)
        if p:
            ensure_project_file(p)
            return p.user_link_path
        return (base_dir if base_dir is not None else _attr("USER_MEMORY")) / "projects" / slug / "README.md"

    if kind in KIND_FOLDERS:
        stem = slugify_name(name or project)
        return (base_dir if base_dir is not None else _attr("USER_MEMORY")) / KIND_FOLDERS[kind] / f"{stem}.md"

    if project:
        p = projects_by_slug().get(project)
        if not p:
            raise ValueError(f"unknown project '{project}' — register it first")
        ensure_project_file(p)
        if p.path_obj.is_dir():
            p.memory_dir.mkdir(parents=True, exist_ok=True)
            return p.memory_dir / "facts.md"
        return (base_dir if base_dir is not None else _attr("USER_MEMORY")) / "notes" / "projects" / slugify_name(project) / "facts.md"

    raise ValueError(KIND_HELP)


def _already_has_fact(text: str, fact: str) -> bool:
    needle = fact.strip().lstrip("-").strip().lower()
    if not needle:
        return True
    for line in text.splitlines():
        if line.strip().lstrip("-").strip().lower() == needle:
            return True
    return False


def _append_bullet(path: Path, fact: str) -> MemoryReceipt:
    with _memory_write_lock(path):
        bullet = fact if fact.lstrip().startswith("- ") else f"- {fact}"
        if not path.exists():
            header = (
                STAGING_HEADER
                if path.parent.name == "staging"
                else f"# {_heading_from_stem(path.stem)}\n"
            )
            receipt = _persist_memory_file(path, f"{header}\n{bullet}\n")
            _note_bullet_write(path, bullet)
            return receipt
        text = _read(path)
        if _already_has_fact(text, fact):
            receipt = verify_memory_write(path, text, file_id=file_id(path))
            _note_bullet_write(path, bullet)
            return receipt
        body = text.rstrip()
        if body and not body.splitlines()[-1].lstrip().startswith("- "):
            body += "\n"
        receipt = _persist_memory_file(path, body + f"\n{bullet}\n")
        _note_bullet_write(path, bullet)
        return receipt


def _note_bullet_write(path: Path, bullet: str) -> None:
    return


def _append_repo_captured(path: Path, fact: str) -> MemoryReceipt:
    with _memory_write_lock(path):
        text = _read(path) if path.is_file() else ""
        if path.is_file() and _already_has_fact(text, fact):
            return verify_memory_write(path, text, file_id=file_id(path))
        if "## Captured" not in text:
            text = text.rstrip() + "\n\n## Captured\n\n"
        lines = [ln for ln in text.splitlines() if ln.strip() != "- (none yet)"]
        if not any(ln.strip() == "## Captured" for ln in lines):
            lines.extend(["", "## Captured", ""])
        out: List[str] = []
        inserted = False
        for ln in lines:
            out.append(ln)
            if not inserted and ln.strip() == "## Captured":
                out.append(f"- {fact}")
                inserted = True
        if not inserted:
            out.append(f"- {fact}")
        return _persist_memory_file(path, "\n".join(out))


def add_memory(
    fact: str,
    kind: str = "",
    name: str = "",
    project: str = "",
    collection: str = "",
    auto_sync: Optional[bool] = None,
    scope: str = "",
    force: bool = False,
) -> MemoryReceipt:
    """File a durable fact. kind+name → taxonomy; project= alone → facts.md (direct fact).

    The return value compares equal to the stable memory id. Receipt fields
    (``sha256``, ``bytes``, ``written_at``, ``verified``) describe the bytes
    read back after the write. Verification failure raises and does not return.
    Secret spans in ``fact`` are replaced with ``[redacted]`` before the write.
    ``secrets_redacted`` is that count.
    """
    from .ingest_common import scrub
    from .redact import redact_secrets

    scope = (scope or "").strip().lower()
    if scope not in ("", "workspace", "user", "project"):
        raise ValueError(f"invalid memory scope: {scope!r}")
    ms = memory_store()
    if ms.is_shared_workspace and scope == "user" and ms.user_plane is None:
        raise PermissionError("cannot write to user memory from a shared workspace")
    auto_sync = _auto_sync(auto_sync)
    raw = fact.strip()
    red = redact_secrets(raw)
    fact = scrub(red.text)
    if not fact:
        raise ValueError("empty fact")
    base_dir = None
    if ms.has_split_user_plane and not project and scope != "project":
        # Split host: route non-project writes explicitly. Inside a workspace
        # turn the workspace is the safe default; standalone IDE/CLI writes
        # land in the user plane.
        effective = scope or ("workspace" if _agent_turn() else "user")
        base_dir = (
            ms.workspace_memory if effective == "workspace" else ms.user_memory
        )
    path = memory_file_for(
        kind=kind, name=name, project=project, collection=collection,
        base_dir=base_dir,
    )
    _refuse_rules_write(path)
    with _memory_write_lock(path):
        _refuse_rejected_value(fact, path, force=force)
        existed = path.exists()
        if existed:
            _refuse_frozen_rejected_write(path, "append to")
        k = (kind or "").strip().lower()
        if k in REVISE_IN_PLACE_KINDS and existed:
            fid = file_id(path)
            raise ValueError(
                f"Cannot append to existing '{fid}' for revise-in-place kind '{k}'. "
                f"Revise this file in place using write_memory_file(file_id='{fid}', content=...)."
            )
        loc = _append_bullet(path, fact)
    loc.secrets_redacted = red.count
    clear_memory_cache()
    if auto_sync:
        _finish_store_write()
    return loc


PROJECT_MEMORY_TOKEN_BUDGET = 6000
_ELISION_RESERVE_TOKENS = 160


def _estimated_tokens(text: str) -> int:
    """Dependency-free approximate token count (chars/4 heuristic)."""
    return max(1, (len(text) + 3) // 4)


def _elision_report(elided: List[Tuple[str, int]]) -> str:
    total = sum(cost for _name, cost in elided)
    lines = [
        "",
        "## Elided memory sections",
        "",
        f"{len(elided)} complete section(s), approximately {total} tokens, were omitted to stay within the token budget:",
    ]
    for name, cost in elided:
        lines.append(f"- {name} (~{cost} tokens)")
    detailed = "\n".join(lines) + "\n"
    if _estimated_tokens(detailed) <= _ELISION_RESERVE_TOKENS:
        return detailed
    shown = ", ".join(name for name, _cost in elided[:5])
    more = "" if len(elided) <= 5 else f", and {len(elided) - 5} more"
    return (
        "\n## Elided memory sections\n\n"
        f"{len(elided)} complete section(s), approximately {total} tokens, were omitted: "
        f"{shown}{more}.\n"
    )


def get_project_memories(project: str, max_tokens: int = PROJECT_MEMORY_TOKEN_BUDGET) -> str:
    """Return bounded project memory context without cutting a file section in half.

    Each markdown file is one ``## <file-id>`` section. Sections that would cross
    the approximate token budget are omitted whole and named in an elision report.
    The estimator is chars/4 — deliberately dependency-free, not a tokenizer.
    """
    p = projects_by_slug().get(project)
    if not p:
        return f"Unknown project '{project}'. See PROJECTS.md."
    assert_project_plane_accessible(p)
    try:
        budget = int(max_tokens)
    except (TypeError, ValueError):
        budget = PROJECT_MEMORY_TOKEN_BUDGET
    budget = max(1, budget)
    header = (
        f"slug: {p.slug}\npath: {p.path}\nrole: {p.role}\n"
        f"stack: {p.stack}\nstatus: {p.status}\n"
        f"file: {p.detail_path}\n\n"
    )
    files = _markdown_under(p.memory_dir) if p.path_obj.is_dir() else []
    if not files and p.detail_path.exists():
        files = [p.detail_path]
    if not files:
        return header + stub_project_md(p)

    parts = [header]
    used = _estimated_tokens(header)
    content_budget = max(1, budget - _ELISION_RESERVE_TOKENS)
    elided: List[Tuple[str, int]] = []
    for path in files:
        fid = file_id(path)
        section = f"## {fid}\n\n{_read(path).rstrip()}\n"
        cost = _estimated_tokens(section)
        if used + cost <= content_budget:
            parts.append(section)
            used += cost
        else:
            elided.append((fid, cost))
    if elided:
        parts.append(_elision_report(elided))
    return "\n".join(parts)


def _deleted_log_file() -> Path:
    return _attr("USER_MEMORY") / ".deleted.json"


def _sync_tombstone_file() -> Path:
    return _attr("HOME") / ".tombstones.json"


def _now_utc_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def bundle_key_for_path(path: Path) -> str:
    """Sync-bundle key for a memory or rule file. Empty when the path is outside the store."""
    try:
        return path.resolve().relative_to(_attr("USER_MEMORY").resolve()).as_posix()
    except ValueError:
        pass
    for proj in parse_projects():
        try:
            rel_p = path.resolve().relative_to(proj.memory_dir.resolve()).as_posix()
        except ValueError:
            continue
        return f"mirror/projects/{proj.slug}/{rel_p}"
    try:
        rel = path.resolve().relative_to(_attr("AGENTS_RULES").resolve()).as_posix()
    except ValueError:
        return ""
    return f"rules/{rel}"


def record_local_deletion(rel_path: str) -> None:
    """Record a deleted file path in .deleted.json and ~/.agents/.tombstones.json."""
    clean = str(rel_path).replace('\\', "/").strip().lstrip("/")
    if not clean:
        return
    log_file = _deleted_log_file()
    with _memory_write_lock(log_file):
        existing = load_local_deletions()
        if clean not in existing:
            existing.append(clean)
            log_file.parent.mkdir(parents=True, exist_ok=True)
            log_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    try:
        t_path = _sync_tombstone_file()
        with _memory_write_lock(t_path):
            data: dict[str, Any] = {"version": 1, "files": {}, "prefixes": {}, "bullets": {}}
            if t_path.is_file():
                loaded = json.loads(t_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data.update(loaded)
            files = data.setdefault("files", {})
            wire_key = clean if clean.startswith("memory/") else f"memory/{clean}"
            files[wire_key] = _now_utc_iso()
            t_path.parent.mkdir(parents=True, exist_ok=True)
            t_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except Exception:
        pass


def load_local_deletions() -> list[str]:
    """Retrieve list of locally tracked deleted files."""
    log_file = _deleted_log_file()
    if not log_file.is_file():
        return []
    try:
        data = json.loads(log_file.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def clear_acknowledged_deletions(acknowledged: list[str]) -> None:
    """Clear specific acknowledged deletions from .deleted.json."""
    log_file = _deleted_log_file()
    if not log_file.is_file():
        return
    try:
        with _memory_write_lock(log_file):
            data = json.loads(log_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                rem = [p for p in data if p not in acknowledged]
                if rem:
                    log_file.write_text(json.dumps(rem, indent=2), encoding="utf-8")
                else:
                    log_file.unlink(missing_ok=True)
    except Exception:
        log_file.unlink(missing_ok=True)


def _refuse_projection_winner_delete(path: Path) -> None:
    """Guard file deletes when the visible union winner is generated state."""
    from agents_workspace.fileoverlay import (
        effective_file_entry,
        read_projection_manifest,
        valid_overlay_rel,
    )

    try:
        ms = memory_store()
    except Exception:
        return
    bases = [_attr("AGENTS_RULES"), _attr("USER_MEMORY")]
    if ms.has_split_user_plane:
        bases.extend([ms.workspace_rules, ms.workspace_memory])
    seen = set()
    try:
        target = Path(path).resolve()
    except OSError:
        target = Path(path)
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
            return
        entry = effective_file_entry(base_res, rel)
        if entry is not None and entry.origin == "projection":
            raise PermissionError(
                "file is a newer replicated projection; delete the source on its owning host"
            )
        if entry is None and rel in read_projection_manifest(base_res):
            raise FileNotFoundError(str(path))
        return


def delete_memory_file(file_id_or_path: str, auto_sync: Optional[bool] = None) -> bool:
    """Delete a memory or rule file and sync injection."""
    auto_sync = _auto_sync(auto_sync)
    path = resolve_memory_path(file_id_or_path)
    _refuse_rules_write(path)
    _refuse_generated_projection_write(path)
    _refuse_projection_winner_delete(path)
    if not path.is_file():
        raise FileNotFoundError(f"Memory file not found: {file_id_or_path}")
    _refuse_frozen_rejected_write(path, "delete")
    doc_id = file_id(path)

    # Track relative path for synchronization tombstones
    try:
        rel = path.resolve().relative_to(_attr("USER_MEMORY").resolve()).as_posix()
        record_local_deletion(rel)
    except ValueError:
        for p in parse_projects():
            try:
                rel_p = path.resolve().relative_to(p.memory_dir.resolve()).as_posix()
                record_local_deletion(f"mirror/projects/{p.slug}/{rel_p}")
                break
            except ValueError:
                pass

    with _memory_write_lock(path):
        if not path.is_file():
            raise FileNotFoundError(f"Memory file not found: {file_id_or_path}")
        path.unlink()
    _index_remove(doc_id)
    clear_memory_cache()
    if auto_sync:
        _finish_store_write()
    return True


def delete_memory(memory_id: str, auto_sync: Optional[bool] = None) -> str:
    auto_sync = _auto_sync(auto_sync)
    clean_id = memory_id.strip()
    if clean_id.startswith("memory:"):
        clean_id = clean_id[len("memory:") :].strip()

    hash_anchor = ""
    if "#" in clean_id:
        clean_id, hash_anchor = clean_id.split("#", 1)
        hash_anchor = hash_anchor.strip().lower()

    if ":" not in clean_id and not hash_anchor:
        try:
            path = resolve_memory_path(clean_id)
            if path.is_file():
                delete_memory_file(clean_id, auto_sync=auto_sync)
                return f"[file deleted] {clean_id}"
        except Exception:
            pass
        raise ValueError(
            "id must look like 'user/notes/programming/chat-stores.md:12#a1b2c3d4' "
            "or 'project/slug/staging/captured.md:8' or 'user/notes/foo.md#a1b2c3d4' "
            "or a memory file path to delete the entire file."
        )

    if ":" in clean_id:
        rel, _, line_s = clean_id.rpartition(":")
        try:
            line_no = int(line_s)
        except ValueError:
            line_no = 0
    else:
        rel = clean_id
        line_no = 0

    path = resolve_memory_path(rel)
    if not path.exists():
        raise FileNotFoundError(rel)
    _refuse_rules_write(path)

    with _memory_write_lock(path):
        lines = _read(path).splitlines()
        if not lines:
            raise IndexError(f"Memory file '{rel}' is empty")

        target_idx = None
        if hash_anchor:
            # Fast path: check if hinted line_no matches the hash anchor
            if 1 <= line_no <= len(lines) and line_content_hash(lines[line_no - 1]) == hash_anchor:
                target_idx = line_no - 1
            else:
                # Line shifted due to previous deletes or edits: scan for matching content hash
                matches = [
                    idx for idx, l in enumerate(lines) if line_content_hash(l) == hash_anchor
                ]
                if matches:
                    # If multiple identical lines, pick closest to line_no - 1
                    target_idx = min(
                        matches, key=lambda idx: abs(idx - (line_no - 1 if line_no > 0 else 0))
                    )
                else:
                    raise ValueError(
                        f"Content hash '#{hash_anchor}' not found in '{rel}' (already deleted or modified)"
                    )
        else:
            if line_no < 1 or line_no > len(lines):
                raise IndexError(memory_id)
            target_idx = line_no - 1

        removed = lines.pop(target_idx)
        _persist_memory_file(path, "\n".join(lines))
    _note_removed_line(path, removed)
    clear_memory_cache()
    if auto_sync:
        _finish_store_write()
    return removed


def _note_removed_line(path: Path, line: str) -> None:
    key = bundle_key_for_path(path)
    if not key or not re.match(r"^\s*[-*+\d]\s*", line):
        return
    try:
        t_path = _sync_tombstone_file()
        with _memory_write_lock(t_path):
            data: dict[str, Any] = {"version": 1, "files": {}, "prefixes": {}, "bullets": {}}
            if t_path.is_file():
                loaded = json.loads(t_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data.update(loaded)
            bullets = data.setdefault("bullets", {})
            wire_key = key if key.startswith("memory/") else f"memory/{key}"
            norm = re.sub(r"\s+", " ", line.strip())
            bullets.setdefault(wire_key, {})[norm] = _now_utc_iso()
            t_path.parent.mkdir(parents=True, exist_ok=True)
            t_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except Exception:
        pass


def remove_staging_bullet(
    bullet: str,
    project: str = "",
    source_path: str = "",
) -> bool:
    clean_bullet = bullet.strip().lstrip("-").strip().lower()
    if not clean_bullet:
        return False
    candidate_paths: List[Path] = []
    if source_path:
        candidate_paths.append(resolve_memory_path(source_path))
    if project:
        p = projects_by_slug().get(project)
        if p and not path_in_nonactive_user_plane(p.memory_dir):
            candidate_paths.append(p.memory_dir / "staging" / "captured.md")
            candidate_paths.append(p.memory_dir / "staging" / "from-chats.md")

    candidate_paths.extend(
        [
            _attr("USER_MEMORY") / "staging" / "captured.md",
            _attr("USER_MEMORY") / "staging" / "from-chats.md",
        ]
    )
    if (_attr("USER_MEMORY") / "staging").is_dir():
        for f in sorted((_attr("USER_MEMORY") / "staging").glob("*.md")):
            if f not in candidate_paths:
                candidate_paths.append(f)
        for f in sorted(_walk_files(_attr("USER_MEMORY") / "staging", ".md")):
            if f not in candidate_paths:
                candidate_paths.append(f)

    for p in parse_projects():
        if path_in_nonactive_user_plane(p.memory_dir):
            continue
        if p.memory_dir.is_dir():
            p_staging = p.memory_dir / "staging"
            if p_staging.is_dir():
                for f in sorted(_walk_files(p_staging, ".md")):
                    if f not in candidate_paths:
                        candidate_paths.append(f)

    for path in candidate_paths:
        if not path.is_file():
            continue
        with _memory_write_lock(path):
            lines = _read(path).splitlines()
            new_lines: List[str] = []
            file_modified = False
            for line in lines:
                normalized_line = line.strip().lstrip("-").strip().lower()
                # Exact match first; fall back to containment so truncated/
                # redacted bullet variants still resolve to their source line.
                matched = (
                    not file_modified
                    and normalized_line
                    and (
                        normalized_line == clean_bullet
                        or clean_bullet in normalized_line
                        or normalized_line in clean_bullet
                    )
                )
                if matched:
                    file_modified = True
                    continue
                new_lines.append(line)
            if file_modified:
                _persist_memory_file(path, "\n".join(new_lines))
                _MEMORY_FILE_CACHE.pop(str(path.resolve()), None)
                return True
    return False


def promote_bullet(
    bullet: str,
    kind: str,
    name: str,
    project: str = "",
    collection: str = "",
    source_path: str = "",
    auto_sync: Optional[bool] = None,
    force: bool = False,
) -> Tuple[MemoryReceipt, bool]:
    """Promote a staging bullet into a typed memory file and remove it from staging.

    Returns ``(saved_location, removed_from_staging)``. ``saved_location`` is a
    ``MemoryReceipt`` and still compares equal to the stable memory id.
    """
    auto_sync = _auto_sync(auto_sync)
    clean_bullet = bullet.strip().lstrip("-").strip()
    if not clean_bullet:
        raise ValueError("empty bullet")

    if project:
        registered = projects_by_slug().get(project)
        lock_anchor = (
            registered.memory_dir / "staging" / "captured.md"
            if registered is not None
            else _attr("USER_MEMORY") / "staging" / "captured.md"
        )
    else:
        lock_anchor = _attr("USER_MEMORY") / "staging" / "captured.md"
    with _memory_write_lock(lock_anchor):
        loc = add_memory(
            clean_bullet,
            kind=kind,
            name=name,
            project=project,
            collection=collection,
            auto_sync=False,
            force=force,
        )
        removed = remove_staging_bullet(
            clean_bullet, project=project, source_path=source_path
        )
    clear_memory_cache()
    if auto_sync:
        _finish_store_write()
    return loc, removed


_STAGING_BULLET_RE = re.compile(
    r"^\[(?P<title>[^\]]+?)(?:\s@\s(?P<origin>[^\]]+))?\]\s*(?P<body>.+)$"
)


def parse_staging_bullet(text: str) -> dict[str, str]:
    text = text.strip()
    match = _STAGING_BULLET_RE.match(text)
    if match:
        return {
            "bullet": text,
            "title": match.group("title").strip(),
            "origin": (match.group("origin") or "").strip(),
            "text": match.group("body").strip(),
        }
    return {"bullet": text, "title": "", "origin": "", "text": text}


def _collect_staging_paths(project: str = "") -> List[Path]:
    candidate_paths: List[Path] = []
    if project:
        p = projects_by_slug().get(project)
        if p and not path_in_nonactive_user_plane(p.memory_dir):
            candidate_paths.append(p.memory_dir / "staging" / "captured.md")
            candidate_paths.append(p.memory_dir / "staging" / "from-chats.md")
    else:
        candidate_paths.extend(
            [
                _attr("USER_MEMORY") / "staging" / "captured.md",
                _attr("USER_MEMORY") / "staging" / "from-chats.md",
            ]
        )
        if (_attr("USER_MEMORY") / "staging").is_dir():
            for f in sorted(_walk_files(_attr("USER_MEMORY") / "staging", ".md")):
                if f.name.startswith("sync-"):
                    continue
                if f not in candidate_paths:
                    candidate_paths.append(f)
        for p in parse_projects():
            if path_in_nonactive_user_plane(p.memory_dir):
                continue
            if p.memory_dir.is_dir():
                p_staging = p.memory_dir / "staging"
                if p_staging.is_dir():
                    for f in sorted(_walk_files(p_staging, ".md")):
                        if f.name.startswith("sync-"):
                            continue
                        if f not in candidate_paths:
                            candidate_paths.append(f)
    return candidate_paths


def _staging_file_meta(path: Path) -> dict[str, str]:
    fid = file_id(path)
    meta = {"file": fid, "ingest_id": "", "source": fid, "project": ""}
    try:
        rel_u = path.resolve().relative_to(_attr("USER_MEMORY").resolve()).as_posix()
    except ValueError:
        rel_u = ""
    if rel_u.startswith("staging/ingest/"):
        parts = rel_u.split("/")
        if len(parts) >= 3:
            meta["ingest_id"] = parts[2]
            meta["source"] = parts[2]
    for slug, proj in projects_by_slug().items():
        try:
            path.resolve().relative_to(proj.memory_dir.resolve())
            meta["project"] = slug
            break
        except ValueError:
            continue
    if meta["ingest_id"]:
        from .ingest_config import get_source, load_ingest

        src = get_source(meta["ingest_id"], load_ingest())
        if src:
            meta["source"] = str(src.get("label") or meta["ingest_id"])
    return meta


def get_staging_inbox(project: str = "", limit: int = 20) -> dict[str, Any]:
    """Retrieve un-distilled bullets grouped by staging source file.

    limit=0 returns all groups with no cap on shown bullets.
    """
    groups: List[dict[str, Any]] = []
    total = 0
    for path in _collect_staging_paths(project):
        if not path.is_file():
            continue
        meta = _staging_file_meta(path)
        seen_in_file: set[str] = set()
        bullets: List[dict[str, Any]] = []
        for line in _read(path).splitlines():
            stripped = line.strip()
            if not stripped.startswith(("- ", "* ")):
                continue
            text = stripped[2:].strip()
            if not text or text == "(none yet)":
                continue
            key = text.lower()
            if key in seen_in_file:
                continue
            seen_in_file.add(key)
            item = parse_staging_bullet(text)
            item["file"] = meta["file"]
            item["source_path"] = meta["file"]
            if meta["project"]:
                item["project"] = meta["project"]
            if meta["ingest_id"]:
                item["ingest_id"] = meta["ingest_id"]
                item["source"] = meta["source"]
            bullets.append(item)
        if bullets:
            groups.append(
                {
                    "source": meta["source"],
                    "ingest_id": meta["ingest_id"],
                    "project": meta["project"],
                    "file": meta["file"],
                    "count": len(bullets),
                    "bullets": bullets,
                }
            )
            total += len(bullets)

    shown = total
    if limit > 0 and total > limit:
        capped_groups: List[dict[str, Any]] = []
        remaining = limit
        for group in groups:
            if remaining <= 0:
                break
            take = group["bullets"][:remaining]
            if not take:
                continue
            capped_groups.append(
                {
                    **group,
                    "bullets": take,
                    "count": len(take),
                    "truncated": len(take) < len(group["bullets"]),
                }
            )
            remaining -= len(take)
        groups = capped_groups
        shown = limit

    return {"total": total, "shown": shown, "groups": groups}


def count_staging_bullets(project: str = "") -> int:
    return int(get_staging_inbox(project=project, limit=0)["total"])


def staging_status_summary() -> dict[str, Any]:
    from .ingest_config import load_ingest

    inbox = get_staging_inbox(limit=0)
    cfg = load_ingest()
    nag_threshold = max(0, int(cfg.get("staging_nag_threshold") or 50))
    force_threshold = max(0, int(cfg.get("staging_force_threshold") or max(nag_threshold + 25, 75)))
    total = int(inbox["total"])
    nag = ""
    nag_level = "none"
    if nag_threshold > 0 and total >= nag_threshold:
        if force_threshold > 0 and total >= force_threshold:
            nag_level = "strong"
            nag = (
                f"{total} staging bullets (>= {force_threshold}). "
                "Before other memory MCP work this session: auto_distill, "
                "then get_staging_inbox + distill_batch until total=0 "
                "(or user says skip)."
            )
        else:
            nag_level = "soft"
            nag = (
                f"{total} staging bullets (>= {nag_threshold}). "
                "Distill during memory maintenance — not required for unrelated tasks."
            )
    return {
        "bullet_count": total,
        "group_count": len(inbox["groups"]),
        "threshold": nag_threshold,
        "force_threshold": force_threshold,
        "nag_level": nag_level,
        "nag": nag,
    }


def distill_batch(items: list[dict[str, Any]], auto_sync: Optional[bool] = None) -> dict[str, Any]:
    """Batch process staging bullets into typed memory or discard them.

    Each item is a dict with:
      - bullet: str (required)
      - discard: bool (if True, removes from staging without adding to memory)
      - kind, name, project, collection: str (for add_memory)
    """
    from .redact import redact_secrets

    auto_sync = _auto_sync(auto_sync)
    promoted = 0
    discarded = 0
    errors: List[str] = []
    for item in items:
        bullet = str(item.get("bullet") or "").strip()
        if not bullet:
            continue
        proj = str(item.get("project") or "")
        src_path = str(item.get("source_path") or item.get("file") or "")
        if item.get("discard"):
            if remove_staging_bullet(bullet, project=proj, source_path=src_path):
                discarded += 1
            continue
        kind = str(item.get("kind") or "")
        name = str(item.get("name") or "")
        coll = str(item.get("collection") or "")
        try:
            loc, rem = promote_bullet(
                bullet=bullet,
                kind=kind,
                name=name,
                project=proj,
                collection=coll,
                source_path=src_path,
                auto_sync=False,
                force=bool(item.get("force")),
            )
            promoted += 1
        except Exception as e:
            safe = redact_secrets(bullet).text
            errors.append(f"{safe[:30]}...: {e}")

    clear_memory_cache()
    if auto_sync:
        _finish_store_write()

    remaining = count_staging_bullets()
    return {
        "promoted": promoted,
        "discarded": discarded,
        "remaining_staging_count": remaining,
        "errors": errors,
    }


_NOISE_LINE_PATTERNS = (
    r"^(?:ok|okay|danke|super|perfekt|thanks|thx|hi|hallo|yes|no|ja|nein|cool|top|alles klar)\.?$",
    r"\?$",
    r"^(?:can you|kannst du|kann man|wie kann|what is|how do|check line|zeile|error:|syntaxerror|traceback)",
)


def is_rule_proposals_file(file_id_or_path: str) -> bool:
    from .rules import is_proposals_file

    return is_proposals_file(file_id_or_path)


def auto_distill(
    limit: int = 50, discard_noise: bool = True, auto_sync: Optional[bool] = None
) -> dict:
    """Automatically classify and distill staging inbox bullets into memory or discard noise."""
    from .ingest_common import is_ephemeral_noise

    auto_sync = _auto_sync(auto_sync)
    inbox = get_staging_inbox(limit=limit)
    items_to_distill = []
    unclassified_candidates = []
    noise_re = [re.compile(pat, re.IGNORECASE) for pat in _NOISE_LINE_PATTERNS]

    for group in inbox.get("groups", []):
        if is_rule_proposals_file(group.get("file") or ""):
            continue  # Rule proposals wait for the user (agents-memory rules add).
        for item in group.get("bullets", []):
            raw_text = item.get("text") or item.get("bullet") or ""
            bullet_text = item.get("bullet") or raw_text
            src_path = item.get("source_path") or item.get("file") or ""
            proj = item.get("project") or ""

            # Epoch questions hold local bytes the new epoch must not auto-publish
            # or discard. The agent re-adds them with add/write.
            src_norm = str(src_path).replace("\\", "/")
            if src_norm.endswith("/epoch-questions.md") or src_norm.endswith("epoch-questions.md"):
                unclassified_candidates.append(
                    {
                        "bullet": bullet_text,
                        "source_path": src_path,
                        "project": proj,
                        "suggested_kind": "note",
                        "suggested_name": "facts" if proj else "preferences",
                    }
                )
                continue

            # Check noise using origin, bullet text, and comprehensive bilingual heuristics
            is_noise = False
            origin_lower = str(item.get("origin") or "").lower()
            if any(x in origin_lower for x in ("walkthrough", "implementation_plan", "task", "plan", "scratch")):
                is_noise = True
            if not is_noise:
                is_noise, _ = is_ephemeral_noise(bullet_text)
            if not is_noise:
                is_noise, _ = is_ephemeral_noise(raw_text)
            if not is_noise:
                for r in noise_re:
                    if r.search(raw_text.strip()) or r.search(bullet_text.strip()):
                        is_noise = True
                        break
            if len(raw_text.strip()) < 8 and len(bullet_text.strip()) < 8:
                is_noise = True

            if is_noise:
                if discard_noise:
                    items_to_distill.append(
                        {
                            "bullet": bullet_text,
                            "discard": True,
                            "project": proj,
                            "source_path": src_path,
                        }
                    )
                continue

            # Check for stack/preferences
            lower = raw_text.lower()
            if any(
                k in lower
                for k in (
                    "always ",
                    "never ",
                    "prefer ",
                    "immer ",
                    "nie ",
                    "bevorzuge ",
                    "stack:",
                    "stack defaults",
                    "datenschutz",
                    "privacy",
                )
            ):
                items_to_distill.append(
                    {
                        "bullet": bullet_text,
                        "kind": "note",
                        "name": "preferences",
                        "collection": "preferences",
                        "project": proj,
                        "source_path": src_path,
                    }
                )
            elif proj:
                items_to_distill.append(
                    {
                        "bullet": bullet_text,
                        "kind": "note",
                        "name": "facts",
                        "project": proj,
                        "source_path": src_path,
                    }
                )
            else:
                unclassified_candidates.append(
                    {
                        "bullet": bullet_text,
                        "source_path": src_path,
                        "project": proj,
                        "suggested_kind": "note",
                        "suggested_name": "facts" if proj else "preferences",
                    }
                )

    if not items_to_distill:
        remaining = count_staging_bullets()
        return {
            "promoted": 0,
            "discarded": 0,
            "remaining_staging_count": remaining,
            "candidates": unclassified_candidates[:20],
            "errors": [],
            "message": (
                f"{len(unclassified_candidates)} staging bullets remain for agent decision: "
                "call distill_batch with your promote/discard decisions."
                if unclassified_candidates
                else "Staging inbox empty."
            ),
        }

    res = distill_batch(items_to_distill, auto_sync=auto_sync)
    res["candidates"] = unclassified_candidates[:20]
    return res


def auto_distill_noise_pass(
    max_rounds: Optional[int] = None,
    batch_size: int = 50,
    auto_sync: Optional[bool] = None,
) -> dict[str, Any]:
    """Repeat auto_distill until no progress. Discard noise; promote only heuristics."""
    from .ingest_config import load_ingest

    auto_sync = _auto_sync(auto_sync)
    cfg = load_ingest()
    rounds = max_rounds if max_rounds is not None else int(cfg.get("auto_distill_max_rounds") or 3)
    rounds = max(1, min(int(rounds), 10))
    total_promoted = 0
    total_discarded = 0
    errors: List[str] = []
    remaining = count_staging_bullets()
    ran = 0
    for _ in range(rounds):
        res = auto_distill(limit=batch_size, discard_noise=True, auto_sync=False)
        ran += 1
        total_promoted += int(res.get("promoted") or 0)
        total_discarded += int(res.get("discarded") or 0)
        errors.extend(res.get("errors") or [])
        remaining = int(res.get("remaining_staging_count") or count_staging_bullets())
        if int(res.get("discarded") or 0) == 0 and int(res.get("promoted") or 0) == 0:
            break
    if auto_sync and (total_promoted or total_discarded):
        _finish_store_write()
    return {
        "promoted": total_promoted,
        "discarded": total_discarded,
        "remaining_staging_count": remaining,
        "rounds": ran,
        "errors": errors,
    }


_startup_noise_pass_ran = False


def maybe_run_threshold_noise_pass(*, auto_sync: Optional[bool] = None) -> Optional[dict[str, Any]]:
    """If inbox >= noise threshold, run a deterministic noise pass. No silent promote of leftover bullets."""
    from .ingest_config import load_ingest

    auto_sync = _auto_sync(auto_sync)
    cfg = load_ingest()
    if not cfg.get("auto_distill_on_start", False):
        return None
    noise_threshold = max(0, int(cfg.get("auto_distill_noise_threshold") or cfg.get("staging_nag_threshold") or 50))
    if noise_threshold <= 0 or count_staging_bullets() < noise_threshold:
        return None
    return auto_distill_noise_pass(auto_sync=auto_sync)


def maybe_run_after_extract_noise_pass(*, auto_sync: Optional[bool] = None) -> Optional[dict[str, Any]]:
    """After ingest extract: noise pass when inbox >= noise threshold."""
    from .ingest_config import load_ingest

    auto_sync = _auto_sync(auto_sync)
    cfg = load_ingest()
    if not cfg.get("auto_distill_after_extract", True):
        return None
    noise_threshold = max(0, int(cfg.get("auto_distill_noise_threshold") or cfg.get("staging_nag_threshold") or 50))
    if noise_threshold <= 0 or count_staging_bullets() < noise_threshold:
        return None
    return auto_distill_noise_pass(auto_sync=auto_sync)


def maybe_run_startup_noise_pass() -> Optional[dict[str, Any]]:
    """Once per process: noise pass on MCP start when inbox exceeds threshold."""
    global _startup_noise_pass_ran
    if _startup_noise_pass_ran:
        return None
    _startup_noise_pass_ran = True
    try:
        return maybe_run_threshold_noise_pass(auto_sync=None)
    except Exception:
        return None


# ----------------------------------------------------------------------
# Wave 002 — Temporal Layer (baton rituals, chronicle, session tools)
# ----------------------------------------------------------------------


def find_project(slug_or_path: str = "", cwd: str = "") -> Optional[Project]:
    projects = parse_projects()
    if not projects:
        return None
    slug_or_path = slug_or_path.strip()
    if slug_or_path:
        for p in projects:
            if p.slug == slug_or_path or str(p.path_obj) == slug_or_path:
                return p
    if cwd:
        try:
            cwd_p = Path(cwd).resolve()
            for p in projects:
                try:
                    if cwd_p == p.path_obj.resolve() or cwd_p.is_relative_to(
                        p.path_obj.resolve()
                    ):
                        return p
                except (ValueError, OSError):
                    pass
        except (ValueError, OSError):
            pass
    return None


def get_baton(project: str = "", cwd: str = "") -> str:
    p = find_project(project, cwd)
    if p:
        baton_path = p.memory_dir / "rituals" / "baton.md"
    else:
        baton_path = _attr("USER_MEMORY") / "rituals" / "baton.md"
    return _read(baton_path).strip()


def set_baton(text: str, project: str = "", cwd: str = "") -> str:
    from .redact import redact_secrets

    text = redact_secrets(text.strip()).text
    p = find_project(project, cwd)
    if p:
        baton_path = p.memory_dir / "rituals" / "baton.md"
    else:
        baton_path = _attr("USER_MEMORY") / "rituals" / "baton.md"
    with _memory_write_lock(baton_path):
        _persist_memory_file(baton_path, text)
    if _auto_sync(None):
        sync_injection()
    return str(baton_path)


def append_chronicle(
    beat: str,
    project: str = "",
    emoji: str = "📝",
    refs: Optional[List[str]] = None,
) -> str:
    from .redact import redact_secrets

    beat = redact_secrets(beat.strip()).text
    if refs:
        refs = [redact_secrets(str(item)).text for item in refs]
    if not beat:
        raise ValueError("Chronicle beat cannot be empty")
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    ts = now.strftime("%Y-%m-%d %H:%M:%S UTC")
    date_stamp = now.strftime("%Y-%m-%d")

    slug = project.strip() if project.strip() else date_stamp
    file_path = _attr("CHRONICLE_DIR") / f"{slug}.md"

    line = f"- {emoji} [{ts}] {beat}"
    if refs:
        refs_json = json.dumps(refs)
        line += f"\n  refs: {refs_json}"

    with _memory_write_lock(file_path):
        existing = _read(file_path)
        if not existing:
            header = f"# Chronicle — {slug}\n\n"
            content = header + line + "\n"
        else:
            content = existing.rstrip() + "\n" + line + "\n"

        _persist_memory_file(file_path, content)
    sync_injection()
    return str(file_path)


def _collect_raw_session_user_lines() -> List[dict]:
    """Gather user message lines from ingest-configured jsonl and transcript sources."""
    try:
        from .ingest_config import list_sources, load_ingest, resolve_source_roots
        from .ingest_extractors import (
            ANTIGRAVITY_TRANSCRIPT,
            _parse_antigravity_transcript_obj,
            unzip_export,
            user_messages,
        )
    except ImportError:
        return []

    out: List[dict] = []
    cfg = load_ingest()
    for src in list_sources(cfg):
        kind = src.get("kind") or ""
        label = src.get("label") or src.get("id") or "session"
        roots = resolve_source_roots(src)
        for root in roots:
            if kind == "openai-export":
                export = root
                if root.suffix.lower() == ".zip":
                    try:
                        export = unzip_export(root)
                    except Exception:
                        continue
                elif not any(root.glob("conversations-*.json")) and root.is_dir():
                    continue
                for shard in sorted(export.glob("conversations-*.json")):
                    try:
                        data = json.loads(shard.read_text(encoding="utf-8"))
                        for conv in data if isinstance(data, list) else []:
                            if not isinstance(conv, dict):
                                continue
                            title = str(conv.get("title") or "(untitled)")
                            for text in user_messages(conv):
                                text_clean = text.strip()
                                if text_clean:
                                    out.append(
                                        {
                                            "source": label,
                                            "title": title,
                                            "text": text_clean,
                                            "file": shard.name,
                                        }
                                    )
                    except Exception:
                        pass
            elif kind == "antigravity-brain" or (root / ANTIGRAVITY_TRANSCRIPT).is_file():
                # Direct or nested Antigravity brain transcripts
                brain_files = (
                    [root / ANTIGRAVITY_TRANSCRIPT]
                    if (root / ANTIGRAVITY_TRANSCRIPT).is_file()
                    else list(root.glob("*/.system_generated/logs/transcript.jsonl"))
                )
                for tpath in brain_files:
                    title = tpath.parent.parent.parent.name[:12]
                    try:
                        with tpath.open(encoding="utf-8", errors="replace") as fh:
                            for line in fh:
                                try:
                                    obj = json.loads(line)
                                except json.JSONDecodeError:
                                    continue
                                t, text = _parse_antigravity_transcript_obj(obj, title)
                                if text.strip():
                                    out.append(
                                        {
                                            "source": label,
                                            "title": t or title,
                                            "text": text.strip(),
                                            "file": str(tpath),
                                        }
                                    )
                    except Exception:
                        pass
            else:
                files: List[Path] = []
                if root.is_dir():
                    if (root / "agent-transcripts").is_dir():
                        files = sorted(_walk_files(root / "agent-transcripts", ".jsonl", depths=(2,)))
                    elif root.name == "chatSessions" or (root / "chatSessions").is_dir():
                        cs_dir = root if root.name == "chatSessions" else root / "chatSessions"
                        files = sorted(_walk_files(cs_dir, ".jsonl", depths=(1,)))
                    else:
                        files = sorted(_walk_files(root, ".jsonl"))
                elif root.is_file() and root.suffix == ".jsonl":
                    files = [root]

                for p in files:
                    if "subagents" in p.parts:
                        continue
                    try:
                        title = p.parent.name[:12]
                        with p.open(encoding="utf-8", errors="replace") as fh:
                            for line in fh:
                                try:
                                    obj = json.loads(line)
                                except json.JSONDecodeError:
                                    continue

                                text = ""
                                # 1. Antigravity type
                                if obj.get("type") == "USER_INPUT":
                                    t, text = _parse_antigravity_transcript_obj(obj, title)
                                    if t:
                                        title = t
                                # 2. Copilot / VS Code style
                                elif obj.get("kind") == 1:
                                    if obj.get("k") == ["customTitle"] and obj.get("v"):
                                        title = str(obj["v"])[:12]
                                    v = obj.get("v")
                                    if isinstance(v, dict):
                                        text = v.get("inputText") or ""
                                        if not text:
                                            for req in v.get("requests") or []:
                                                if isinstance(req, dict):
                                                    text = req.get("message", {}).get("text") or req.get("inputText") or ""
                                                    if text:
                                                        break
                                # 3. Standard role: user / message
                                if not text:
                                    role = (
                                        obj.get("role")
                                        or (obj.get("message") or {}).get("role")
                                        or obj.get("type")
                                    )
                                    if role in ("user", "message"):
                                        msg = obj.get("message") or obj.get("content") or obj
                                        if isinstance(msg, dict):
                                            c = (
                                                msg.get("content")
                                                or msg.get("text")
                                                or msg.get("inputText")
                                                or ""
                                            )
                                            if isinstance(c, str):
                                                text = c
                                            elif isinstance(c, list):
                                                text = " ".join(
                                                    part.get("text") or ""
                                                    for part in c
                                                    if isinstance(part, dict)
                                                    and part.get("type") in ("text", "input")
                                                )
                                        elif isinstance(msg, str):
                                            text = msg

                                # Strip Cursor <user_query> wrappers if present
                                if text:
                                    m = re.search(r"<user_query>\s*(.*?)\s*</user_query>", text, re.S)
                                    if m:
                                        text = m.group(1)

                                if text.strip():
                                    out.append(
                                        {
                                            "source": label,
                                            "title": title,
                                            "text": text.strip(),
                                            "file": str(p),
                                        }
                                    )
                    except Exception:
                        pass
    return out


def session_snap(limit: int = 20, project: str = "", cwd: str = "") -> str:
    limit = max(1, limit)
    baton = get_baton(project=project, cwd=cwd)
    p = find_project(project, cwd)
    proj_name = p.slug if p else (project or "global")

    parts = []
    if baton:
        parts.append(
            f"=== BATON RITUAL ({proj_name}) ===\n{baton}\n==================================="
        )
    try:
        from agents_traces.session_view import session_snap as traces_snap
        parts.append(traces_snap(limit=limit))
    except ImportError:
        parts.append(
            "No session user lines in traces (agents-traces not installed). "
            "Conversation ingest is python -m agents_traces ingest."
        )
    return "\n\n".join(parts)


def session_grep(pattern: str, since: str = "", project: str = "") -> str:
    try:
        from agents_traces.session_view import session_grep as traces_grep
        return traces_grep(pattern=pattern, since=since)
    except ImportError:
        return "Error: agents-traces is required for session_grep. Conversation logs live there."


def session_tail(session_id: str = "", limit: int = 10) -> str:
    try:
        from agents_traces.session_view import session_tail as traces_tail
        return traces_tail(session_id=session_id, limit=limit)
    except ImportError:
        return "Error: agents-traces is required for session_tail. Conversation logs live there."


def check_memory_freshness() -> Dict[str, Any]:
    """Check freshness across staging inbox, project batons, and index cache.
    Returns nag warnings for stale baton (>24h), staging accumulation (>20 bullets), and index status.
    """
    nags: List[str] = []
    inbox = get_staging_inbox()
    if inbox["total"] > 20:
        nags.append(
            f"Staging inbox has {inbox['total']} unprocessed bullets (recommend running distill / memory-distill)."
        )

    # Check batons
    now = time.time()
    for proj in parse_projects():
        baton_file = proj.memory_dir / "rituals" / "baton.md"
        if baton_file.exists():
            try:
                age_hours = (now - baton_file.stat().st_mtime) / 3600.0
                if age_hours > 24.0:
                    nags.append(
                        f"Project '{proj.slug}' baton is stale ({round(age_hours, 1)}h since last update)."
                    )
            except OSError:
                pass

    return {
        "status": "warning" if nags else "ok",
        "staging_count": inbox["total"],
        "nags": nags,
    }
