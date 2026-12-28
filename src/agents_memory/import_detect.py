"""Read-only discovery of local AI memory and chat-history import sources.

The probes in this module use directory iteration and ``stat`` only. They never
open import files, never parse conversation content, and never write or mutate
state. ``item_count`` is the number of importable artifact files found;
``estimated_chats`` is a conservative metadata-only estimate (one transcript or
database file is one chat container, while several Antigravity artifacts in one
conversation folder collapse to that folder).
"""
from __future__ import annotations

import os
import platform
from collections.abc import Callable, Iterable
from pathlib import Path

from .walksafe import _is_link_or_reparse

MAX_DEPTH = 6

Matcher = Callable[[Path, Path], bool]
ConversationKey = Callable[[Path, Path], str]
DirFilter = Callable[[Path, Path, str], bool]


def _dedupe_paths(paths: Iterable[Path]) -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        try:
            key = os.path.normcase(os.path.abspath(os.fspath(path)))
        except (OSError, TypeError, ValueError):
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


def _platform_data_bases(home: Path, *, use_host_env: bool) -> list[Path]:
    """Return cross-platform application-data bases in host-plausible order."""
    roaming = home / "AppData" / "Roaming"
    local = home / "AppData" / "Local"
    if use_host_env:
        env_roaming = os.environ.get("APPDATA")
        env_local = os.environ.get("LOCALAPPDATA")
        if env_roaming:
            roaming = Path(env_roaming).expanduser()
        if env_local:
            local = Path(env_local).expanduser()
    windows = [roaming, local]
    macos = [home / "Library" / "Application Support"]
    linux = [home / ".config", home / ".local" / "share", home / ".local"]
    system = platform.system()
    if system == "Windows":
        ordered = windows + macos + linux
    elif system == "Darwin":
        ordered = macos + linux + windows
    else:
        ordered = linux + macos + windows
    return _dedupe_paths(ordered)


def _cursor_roots(home: Path, bases: list[Path]) -> list[Path]:
    roots: list[Path] = []
    for base in bases:
        user = base / "Cursor" / "User"
        roots.extend((user / "workspaceStorage", user / "globalStorage"))
    roots.append(home / ".cursor" / "projects")
    return _dedupe_paths(roots)


def _vscode_roots(bases: list[Path]) -> list[Path]:
    roots: list[Path] = []
    for base in bases:
        for product in ("Code", "Code - Insiders", "Code - OSS", "VSCodium"):
            user = base / product / "User"
            roots.extend((user / "workspaceStorage", user / "globalStorage"))
    return _dedupe_paths(roots)


def _walk_files(
    root: Path,
    *,
    max_depth: int | None,
    dir_filter: DirFilter | None = None,
) -> Iterable[Path]:
    """Yield files below root without following links/reparse points."""
    try:
        if _is_link_or_reparse(root):
            return
        if root.is_file():
            yield root
            return
        if not root.is_dir():
            return
    except OSError:
        return

    try:
        walker = os.walk(root, topdown=True, onerror=lambda _err: None, followlinks=False)
        for dirpath, dirnames, filenames in walker:
            base = Path(dirpath)
            try:
                depth = len(base.relative_to(root).parts)
            except ValueError:
                dirnames[:] = []
                continue
            kept: list[str] = []
            for name in dirnames:
                try:
                    if _is_link_or_reparse(base / name):
                        continue
                    if dir_filter is None or dir_filter(root, base, name):
                        kept.append(name)
                except OSError:
                    pass
            dirnames[:] = kept
            if max_depth is not None and depth >= max_depth:
                dirnames[:] = []
            for filename in filenames:
                path = base / filename
                try:
                    if _is_link_or_reparse(path):
                        continue
                except OSError:
                    continue
                yield path
    except OSError:
        return


def _safe_size(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except (OSError, ValueError):
        return 0


def _path_key(path: Path) -> str:
    try:
        return os.path.normcase(os.path.abspath(os.fspath(path)))
    except (OSError, TypeError, ValueError):
        return os.path.normcase(str(path))


def _chat_parent(path: Path) -> bool:
    parts = {part.lower() for part in path.parts}
    return bool(
        parts
        & {
            "chatsessions",
            "chateditingsessions",
            "agent-transcripts",
            "copilot-chat",
            "github.copilot-chat",
        }
    )


def _workspace_chat_file(_root: Path, path: Path) -> bool:
    name = path.name.lower()
    if path.suffix.lower() == ".vscdb" or name.startswith("state.vscdb"):
        return True
    if path.suffix.lower() not in {".json", ".jsonl"}:
        return False
    return _chat_parent(path)


def _file_key(_root: Path, path: Path) -> str:
    return _path_key(path)


def _workspace_key(_root: Path, path: Path) -> str:
    if path.name.lower().startswith("state.vscdb"):
        return "state-db:" + _path_key(path.parent)
    return _file_key(_root, path)


def _jsonl_file(_root: Path, path: Path) -> bool:
    return path.suffix.lower() == ".jsonl"


def _antigravity_file(_root: Path, path: Path) -> bool:
    name = path.name.lower()
    parts = {part.lower() for part in path.parts}
    if name in {"task.md", "walkthrough.md", "implementation_plan.md"}:
        return True
    if path.suffix.lower() in {".jsonl", ".log"} or name.endswith(".jsonl.zst"):
        return True
    return ".system_generated" in parts and "logs" in parts and path.suffix.lower() == ".json"


def _antigravity_key(root: Path, path: Path) -> str:
    try:
        rel = path.relative_to(root)
        if rel.parts:
            return "conversation:" + rel.parts[0]
    except ValueError:
        pass
    return _file_key(root, path)


def _codex_file(_root: Path, path: Path) -> bool:
    name = path.name.lower()
    return path.suffix.lower() == ".jsonl" or name.endswith(".jsonl.zst")


def _chatgpt_export_file(_root: Path, path: Path) -> bool:
    name = path.name.lower()
    return name == "conversations.json" or (
        name.startswith("conversations-") and name.endswith(".json")
    )


_CHAT_SESSION_DIRS = {"chatsessions", "chateditingsessions", "agent-transcripts"}
_COPILOT_DIRS = {"copilot-chat", "github.copilot-chat"}


def _workspace_dir_filter(root: Path, current: Path, name: str) -> bool:
    """Prune product state trees to directories that can contain chat artifacts."""
    try:
        rel_parts = tuple(part.lower() for part in current.relative_to(root).parts)
    except ValueError:
        return False
    child = name.lower()
    root_name = root.name.lower()
    if root_name == "projects":
        if not rel_parts or "agent-transcripts" in rel_parts:
            return True
        return len(rel_parts) == 1 and child == "agent-transcripts"
    if root_name == "workspacestorage":
        if not rel_parts or any(part in _CHAT_SESSION_DIRS for part in rel_parts):
            return True
        return len(rel_parts) == 1 and child in _CHAT_SESSION_DIRS
    if root_name == "globalstorage":
        if not rel_parts:
            return True
        if any(part in _COPILOT_DIRS or part in _CHAT_SESSION_DIRS for part in rel_parts):
            return True
        return len(rel_parts) == 1 and child in (_COPILOT_DIRS | _CHAT_SESSION_DIRS)
    return True


def _antigravity_dir_filter(root: Path, current: Path, name: str) -> bool:
    """Prune brain folders to conversation logs and top-level artifacts."""
    try:
        rel_parts = tuple(part.lower() for part in current.relative_to(root).parts)
    except ValueError:
        return False
    child = name.lower()
    if not rel_parts or "logs" in rel_parts:
        return True
    if len(rel_parts) == 1:
        return child in {".system_generated", "logs"}
    if rel_parts[-1] == ".system_generated":
        return child == "logs"
    return False


def _probe(
    *,
    source: str,
    label: str,
    roots: list[Path],
    matcher: Matcher,
    conversation_key: ConversationKey | None = None,
    max_depth: int | None = MAX_DEPTH,
    dir_filter: DirFilter | None = None,
) -> dict:
    roots = _dedupe_paths(roots)
    key_fn = conversation_key or _file_key
    artifacts: list[Path] = []
    artifact_seen: set[str] = set()
    chat_keys: set[str] = set()
    active_roots: list[Path] = []
    total_bytes = 0

    for root in roots:
        root_hit = False
        for path in _walk_files(root, max_depth=max_depth, dir_filter=dir_filter):
            try:
                if not matcher(root, path):
                    continue
            except Exception:
                continue
            artifact_key = _path_key(path)
            if artifact_key in artifact_seen:
                continue
            artifact_seen.add(artifact_key)
            artifacts.append(path)
            total_bytes += _safe_size(path)
            try:
                chat_keys.add(key_fn(root, path))
            except Exception:
                chat_keys.add(artifact_key)
            root_hit = True
        if root_hit:
            active_roots.append(root)

    artifacts.sort(key=lambda p: os.path.normcase(str(p)))
    available = bool(artifacts)
    if active_roots:
        display_path = active_roots[0]
    elif roots:
        display_path = roots[0]
    else:
        display_path = Path("")
    return {
        "source": source,
        "label": label,
        "available": available,
        "path": os.fspath(display_path),
        "item_count": len(artifacts),
        "total_bytes": total_bytes,
        "estimated_chats": len(chat_keys),
        "sample_files": [os.fspath(path) for path in artifacts[:5]],
    }


def detect_import_sources(
    *,
    home_dir: Path | None = None,
    extra_roots: list[Path] | None = None,
) -> list[dict]:
    """Probe standard local AI-tool data directories without reading content.

    ``home_dir`` isolates discovery to that user's tree (used by tests and
    portable profiles). When omitted, host environment variables such as
    ``APPDATA`` may supplement paths beneath ``Path.home()``. ``extra_roots``
    is scanned recursively only for ChatGPT export ``conversations*.json``
    files. Results are stable, JSON-serializable dictionaries in a fixed source
    order; unavailable sources remain present with zero counts.
    """
    home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    use_host_env = home_dir is None
    bases = _platform_data_bases(home, use_host_env=use_host_env)

    export_roots = [home / "Downloads"]
    if extra_roots:
        export_roots.extend(Path(root).expanduser() for root in extra_roots)

    return [
        _probe(
            source="cursor",
            label="Cursor",
            roots=_cursor_roots(home, bases),
            matcher=_workspace_chat_file,
            conversation_key=_workspace_key,
            max_depth=5,
            dir_filter=_workspace_dir_filter,
        ),
        _probe(
            source="claude_code",
            label="Claude Code",
            roots=[home / ".claude" / "projects"],
            matcher=_jsonl_file,
            max_depth=5,
        ),
        _probe(
            source="antigravity",
            label="Antigravity",
            roots=[
                home / ".gemini" / "antigravity" / "brain",
                home / ".gemini" / "antigravity-ide" / "brain",
                home / ".gemini" / "antigravity-cli" / "brain",
            ],
            matcher=_antigravity_file,
            conversation_key=_antigravity_key,
            max_depth=6,
            dir_filter=_antigravity_dir_filter,
        ),
        _probe(
            source="vscode",
            label="VS Code / Copilot",
            roots=_vscode_roots(bases),
            matcher=_workspace_chat_file,
            conversation_key=_workspace_key,
            max_depth=5,
            dir_filter=_workspace_dir_filter,
        ),
        _probe(
            source="codex",
            label="OpenAI Codex",
            roots=[home / ".codex" / "sessions"],
            matcher=_codex_file,
            max_depth=6,
        ),
        _probe(
            source="chatgpt_export",
            label="ChatGPT Export",
            roots=export_roots,
            matcher=_chatgpt_export_file,
            max_depth=None,
        ),
    ]
