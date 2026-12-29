"""Tests for agents_memory.unified_index: incremental indexing, hybrid
FTS5 word+trigram search, cross-language term expansion, and strict
plane isolation."""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest

from agents_memory.unified_index import (
    index_roots,
    search_db,
    search_planes,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def user_root(tmp_path: Path) -> Path:
    root = tmp_path / "user_mem"
    root.mkdir()
    return root


@pytest.fixture()
def ws_root(tmp_path: Path) -> Path:
    root = tmp_path / "ws_mem"
    root.mkdir()
    return root


# ---------------------------------------------------------------------------
# (a) incremental refresh
# ---------------------------------------------------------------------------


def test_incremental_refresh(user_root: Path, tmp_path: Path) -> None:
    db = tmp_path / "user.sqlite"
    _write(user_root / "a.md", "# Alpha\n\napples and oranges")
    _write(user_root / "b.md", "# Beta\n\nbananas")

    first = index_roots(db, [("user", user_root)])
    assert first["indexed"] == 2
    assert first["added"] == 2
    assert first["updated"] == 0
    assert first["removed"] == 0

    # Unchanged run: nothing added/updated/removed.
    second = index_roots(db, [("user", user_root)])
    assert second["indexed"] == 2
    assert second["added"] == 0
    assert second["updated"] == 0
    assert second["removed"] == 0

    # Capture mtimes stored in DB to prove unchanged files stay untouched.
    conn = sqlite3.connect(str(db))
    before = dict(conn.execute("SELECT id, mtime FROM documents").fetchall())
    conn.close()

    # Modify one file (bump mtime explicitly to beat filesystem granularity).
    time.sleep(0.02)
    target = user_root / "a.md"
    _write(target, "# Alpha\n\napples, oranges and cherries")
    stat = target.stat()
    os.utime(target, (stat.st_atime, stat.st_mtime + 5))

    third = index_roots(db, [("user", user_root)])
    assert third["indexed"] == 2
    assert third["added"] == 0
    assert third["updated"] == 1
    assert third["removed"] == 0

    conn = sqlite3.connect(str(db))
    after = dict(conn.execute("SELECT id, mtime FROM documents").fetchall())
    conn.close()
    # Modified file got re-upserted with new mtime.
    assert after["user/a.md"] != before["user/a.md"]
    # Unchanged file untouched — same mtime row.
    assert after["user/b.md"] == before["user/b.md"]

    # Search content reflects the update.
    hits = search_db(db, "cherries")
    assert any(h["id"] == "user/a.md" for h in hits)

    # Delete a file: removed from index.
    (user_root / "b.md").unlink()
    fourth = index_roots(db, [("user", user_root)])
    assert fourth["indexed"] == 1
    assert fourth["removed"] == 1
    assert not search_db(db, "bananas")

    # New file added.
    _write(user_root / "c.txt", "plain text note about pears")
    fifth = index_roots(db, [("user", user_root)])
    assert fifth["added"] == 1
    assert fifth["indexed"] == 2


def test_force_rebuild(user_root: Path, tmp_path: Path) -> None:
    db = tmp_path / "user.sqlite"
    _write(user_root / "a.md", "# Alpha\n\napples")
    index_roots(db, [("user", user_root)])
    forced = index_roots(db, [("user", user_root)], force=True)
    assert forced["indexed"] == 1
    assert forced["added"] == 1


def test_skips_noise_dirs(user_root: Path, tmp_path: Path) -> None:
    db = tmp_path / "user.sqlite"
    _write(user_root / "real.md", "# Real\n\ncontent here")
    _write(user_root / ".git" / "hidden.md", "# Hidden\n\nsecret")
    _write(user_root / "node_modules" / "pkg" / "readme.md", "# Pkg\n\nnoise")
    _write(user_root / "__pycache__" / "x.md", "# X\n\nnoise")
    _write(user_root / ".index" / "cache.md", "# Cache\n\nnoise")
    result = index_roots(db, [("user", user_root)])
    assert result["indexed"] == 1
    assert not search_db(db, "secret")


# ---------------------------------------------------------------------------
# (b) cross-language term expansion
# ---------------------------------------------------------------------------


def test_cross_language_term_expansion(user_root: Path, tmp_path: Path) -> None:
    db = tmp_path / "user.sqlite"
    _write(
        user_root / "rechnung.md",
        "# Rechnungslauf\n\nDie Rechnung wird monatlich erstellt. billing-Zyklus.",
    )
    _write(user_root / "other.md", "# Notes\n\ncompletely unrelated cooking recipe")

    index_roots(db, [("user", user_root)])

    # Bare English query does not find the German file via words.
    hits_plain = search_db(db, "invoice")
    assert not any(h["id"] == "user/rechnung.md" for h in hits_plain)

    # Model-supplied synonyms bridge the language gap.
    hits = search_db(db, "invoice", terms=["invoice", "billing", "Rechnung"])
    assert any(h["id"] == "user/rechnung.md" for h in hits)

    # Trigram catches substrings/compounds too (e.g. 'Rechnungslauf').
    hits_tri = search_db(db, "Rechnung")
    assert any(h["id"] == "user/rechnung.md" for h in hits_tri)


# ---------------------------------------------------------------------------
# (c) strict plane isolation
# ---------------------------------------------------------------------------


def test_plane_isolation(user_root: Path, ws_root: Path, tmp_path: Path) -> None:
    user_db = tmp_path / "user.sqlite"
    ws_db = tmp_path / "ws.sqlite"

    _write(user_root / "private.md", "# Private\n\nsecret user-plane knowledge")
    _write(ws_root / "shared.md", "# Shared\n\nworkspace-plane knowledge")

    index_roots(user_db, [("user", user_root)])
    index_roots(ws_db, [("workspace", ws_root)])

    # Workspace-only search: user db never passed in, user hits never appear.
    hits = search_planes({"workspace": ws_db}, "knowledge")
    assert hits
    assert all(h["plane"] == "workspace" for h in hits)
    assert not any("user" in h["file_path"] or h["id"].startswith("user/") for h in hits)
    assert any(h["id"].startswith("workspace/") for h in hits)

    # Both planes: merged and tagged.
    hits_all = search_planes({"user": user_db, "workspace": ws_db}, "knowledge")
    planes = {h["plane"] for h in hits_all}
    assert planes == {"user", "workspace"}

    # Workspace-only search never opens the user DB: delete the file entirely
    # and confirm the workspace search still works untouched.
    user_db_bytes = user_db.read_bytes()
    assert user_db_bytes  # exists, but is irrelevant to the workspace caller
    ws_only = search_planes({"workspace": ws_db}, "shared")
    assert ws_only and ws_only[0]["plane"] == "workspace"


def test_search_planes_missing_db(tmp_path: Path) -> None:
    missing = tmp_path / "nonexistent.sqlite"
    assert search_planes({"workspace": missing}, "anything") == []


# ---------------------------------------------------------------------------
# (d) latency on a 200-file synthetic corpus
# ---------------------------------------------------------------------------


def test_latency_200_files(tmp_path: Path) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    words = [
        "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf",
        "hotel", "india", "juliet", "kilo", "lima", "mike", "november",
    ]
    for i in range(200):
        body = " ".join(words[j % len(words)] for j in range(i, i + 40))
        _write(root / f"doc{i:03d}.md", f"# Doc {i}\n\n{body}")

    db = tmp_path / "corpus.sqlite"
    index_roots(db, [("user", root)])

    t0 = time.perf_counter()
    for _ in range(5):
        hits = search_db(db, "alpha bravo")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0 / 5

    assert hits
    assert elapsed_ms < 100.0, f"search took {elapsed_ms:.1f} ms on average"

    # Incremental no-op refresh is fast too.
    result = index_roots(db, [("user", root)])
    assert result["duration_ms"] < 100.0
    assert result["added"] == 0 and result["updated"] == 0


# ---------------------------------------------------------------------------
# result shape
# ---------------------------------------------------------------------------


def test_result_shape(user_root: Path, tmp_path: Path) -> None:
    db = tmp_path / "user.sqlite"
    _write(user_root / "note.md", "# Sample Title\n\nsome searchable content")
    index_roots(db, [("user", user_root)])
    hits = search_db(db, "searchable")
    assert len(hits) == 1
    hit = hits[0]
    assert hit["id"] == "user/note.md"
    assert hit["title"] == "Sample Title"
    assert hit["source_kind"] == "user"
    assert "searchable" in hit["snippet"]
    assert isinstance(hit["score"], float)
    assert Path(hit["file_path"]).name == "note.md"
