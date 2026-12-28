"""Reparse-aware filesystem walking for memory scans."""
from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path

try:
    from agents_workspace.fileoverlay import (
        is_link_or_reparse as _aw_is_link_or_reparse,
    )
except Exception:  # agents-workspace is optional for standalone use
    _aw_is_link_or_reparse = None

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _is_link_or_reparse(path) -> bool:
    if _aw_is_link_or_reparse is not None:
        try:
            return bool(_aw_is_link_or_reparse(path))
        except Exception:
            pass
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    )


def _walk_files(root, suffix: str, depths=None) -> Iterator[Path]:
    root = Path(root)
    if not root.is_dir() or _is_link_or_reparse(root):
        return
    suffix = suffix.lower()
    depth_set = set(depths or ())
    max_depth = max(depth_set) if depth_set else 0
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        try:
            base_depth = len(base.relative_to(root).parts)
        except ValueError:
            dirnames[:] = []
            continue
        dirnames[:] = [
            name for name in dirnames if not _is_link_or_reparse(base / name)
        ]
        if depth_set and base_depth + 1 >= max_depth:
            dirnames[:] = []
        for filename in filenames:
            path = base / filename
            depth = base_depth + 1
            if depth_set and depth not in depth_set:
                continue
            if filename.lower().endswith(suffix) and not _is_link_or_reparse(path):
                yield path
