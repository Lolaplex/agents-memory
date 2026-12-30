"""The search behind ``search_memory`` and ``omnisearch``.

Memory files, past chats and documents are cut into parts and kept in one
SQLite index per plane: one with the person (their memory and their projects),
one with the workspace (its memory, chats and documents). The files stay the
truth. Only what changed is read again, and a broken index is thrown away.

A question is looked up by the beginnings of its words and by letter triples,
so ``Versicherungen`` finds ``Haftpflichtversicherung``. What words cannot do,
the calling model does: it passes ``terms``, other words the file may use, also
in another language. Each of them is a search of its own, and what several of
them find comes first.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

from . import store
from .store import SEARCH_ALL, canonical_entity_key

_VERSION = 1
_PART = 3000
_CANDIDATES = 80
# Small, so that a first place counts for much. Measured with 28 real questions.
_RRF = 8.0
_MAX_FILE = 5_000_000
KINDS = ("memory", "traces", "docs")
_STOP = frozenset(
    "the a an and or of to in on for with is are was were be been it its that this from by at as not but "
    "i my me we our you your he she they do does did have has had what which who how when where why "
    "der die das den dem des ein eine einen einem einer und oder aber nicht ist sind war waren wird werden wurde "
    "ich du er sie es wir ihr mein meine meinen mich mir uns unser zu zum zur im am an auf für mit von vom bei aus "
    "als wie was wer wo wann warum welche welcher welches habe hat haben hatte kann darf soll man noch schon auch".split()
)


class _File(NamedTuple):
    id: str
    path: Path
    kind: str
    project: str
    mtime_ns: int
    size: int


# -- index -------------------------------------------------------------------

def _connect(path: Path | None) -> sqlite3.Connection:
    if path is None:
        conn = sqlite3.connect(":memory:")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        ignore = path.with_name(".gitignore")
        if not ignore.exists():
            ignore.write_text("*\n", encoding="utf-8")
        for old in path.parent.glob("fts.sqlite*"):  # the index of older versions
            old.unlink(missing_ok=True)
        conn = sqlite3.connect(str(path), timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA secure_delete=ON")  # a deleted secret is gone here too
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] != _VERSION:
            conn.executescript(
                f"""
                BEGIN IMMEDIATE;
                DROP TABLE IF EXISTS words; DROP TABLE IF EXISTS letters;
                DROP TABLE IF EXISTS parts; DROP TABLE IF EXISTS files;
                CREATE TABLE files(id TEXT PRIMARY KEY, path TEXT, mtime_ns INT, size INT, lines INT);
                CREATE TABLE parts(
                    id INTEGER PRIMARY KEY, file TEXT, kind TEXT, project TEXT,
                    line INT, title TEXT, text TEXT, meta TEXT);
                CREATE INDEX parts_file ON parts(file);
                CREATE VIRTUAL TABLE words USING fts5(
                    title, text, content=parts, content_rowid=id,
                    tokenize='unicode61 remove_diacritics 2', prefix='3 4 5');
                CREATE VIRTUAL TABLE letters USING fts5(
                    title, text, content=parts, content_rowid=id, tokenize='trigram');
                CREATE TRIGGER parts_in AFTER INSERT ON parts BEGIN
                    INSERT INTO words(rowid, title, text) VALUES (new.id, new.title, new.text);
                    INSERT INTO letters(rowid, title, text) VALUES (new.id, new.title, new.text);
                END;
                CREATE TRIGGER parts_out AFTER DELETE ON parts BEGIN
                    INSERT INTO words(words, rowid, title, text) VALUES ('delete', old.id, old.title, old.text);
                    INSERT INTO letters(letters, rowid, title, text) VALUES ('delete', old.id, old.title, old.text);
                END;
                PRAGMA user_version = {_VERSION};
                COMMIT;
                """
            )
    except BaseException:
        conn.close()
        raise
    return conn


def _cut(line: int, title: str, rows: list[str], meta: str = "") -> Iterator[tuple[int, str, str, str]]:
    """Parts of at most ``_PART`` characters. A single long line stays whole
    up to that size and goes on in the next part."""
    held: list[str] = []
    first, size = line, 0
    for number, row in enumerate(rows, line):
        for start in range(0, max(1, len(row)), _PART):
            piece = row[start:start + _PART]
            if held and size + len(piece) > _PART:
                yield first, title, "\n".join(held), meta
                held, size = [], 0
            if not held:
                first = number
            held.append(piece)
            size += len(piece) + 1
    if any(row.strip() for row in held):
        yield first, title, "\n".join(held), meta


def _markdown(name: str, text: str) -> Iterator[tuple[int, str, str, str]]:
    """One part per section. The title carries the file name and the headings
    above, often the only place that says what a line is about."""
    heads: list[tuple[int, str]] = []
    rows: list[str] = []
    first, fence = 1, False
    lines = text.splitlines()
    for number, row in enumerate(lines, 1):
        if row.lstrip().startswith("```"):
            fence = not fence
        match = None if fence else re.match(r"(#{1,6})\s+(.+)", row)
        if match:
            yield from _cut(first, " ".join([name, *(head for _, head in heads)]), rows)
            rows, first = [], number
            level = len(match[1])
            heads = [head for head in heads if head[0] < level] + [(level, match[2].strip())]
        rows.append(row)
    yield from _cut(first, " ".join([name, *(head for _, head in heads)]), rows)


def _chat(path: Path, data: bytes, first: int) -> Iterator[tuple[int, str, str, str]]:
    from .stores.traces import TracesStore, _content_text

    reader = TracesStore(path.parent)
    for number, raw in enumerate(data.splitlines(), first):
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") not in ("message", "frame"):
            continue
        meta = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
        inline = _content_text(meta.get("content"))
        if not inline.strip():
            continue
        text, truncated, ref = reader._resolve_content(inline, meta)
        info = {
            "session": str(event.get("session") or ""),
            "event_id": str(event.get("event_id") or ""),
            "event_type": event["type"],
            "role": str(meta.get("role") or ""),
            "ts": str(event.get("ts") or ""),
            "truncated": truncated,
            "read_ref": ref or f"trace:{path.name}:{number}",
            "origin_class": str(event.get("origin_class") or "first_party"),
            "transport": str(event.get("transport") or "local"),
            "sync_scope": str(event.get("sync_scope") or "none"),
        }
        if event["type"] == "frame" and isinstance(meta.get("summarized_from"), dict):
            info["summarized_from"] = meta["summarized_from"]
        packed = json.dumps(info, ensure_ascii=False)
        for _line, title, part, _meta in _cut(1, path.stem, text.splitlines()[:2000]):
            yield number, title, part, packed


def _document(path: Path) -> str:
    if path.suffix.lower() in (".md", ".txt"):
        return path.read_text(encoding="utf-8", errors="replace")
    try:
        from agents_terminal.docextract import DocumentError, doc_kind, extract_text
    except ImportError:
        return ""
    data = path.read_bytes()
    kind = doc_kind(data[:4096], path.name)
    try:
        return extract_text(kind, data) if kind else ""
    except DocumentError:
        return ""


def _read_again(conn: sqlite3.Connection, file: _File, old: tuple[int, int, int] | None) -> None:
    grown = file.kind == "traces" and old is not None and file.size > old[1]
    if old is not None and not grown:
        conn.execute("DELETE FROM parts WHERE file = ?", (file.id,))
    size, lines = file.size, 0
    parts: Iterable[tuple[int, str, str, str]] = ()
    if file.kind == "traces":
        # Chats are only ever added to, so the known beginning is not read again.
        start, lines = (old[1], old[2]) if grown and old else (0, 0)
        with file.path.open("rb") as handle:
            handle.seek(start)
            data = handle.read()
        data = data[: data.rfind(b"\n") + 1]
        size = start + len(data)
        parts = _chat(file.path, data, lines + 1)
        lines += data.count(b"\n")
    elif file.size <= _MAX_FILE:
        name = re.sub(r"[-_./]+", " ", file.id.split("/", 1)[-1].removesuffix(".md"))
        parts = _markdown(name, _document(file.path))
    conn.executemany(
        "INSERT INTO parts(file, kind, project, line, title, text, meta) VALUES (?,?,?,?,?,?,?)",
        ((file.id, file.kind, file.project, *part) for part in parts),
    )
    conn.execute(
        "INSERT OR REPLACE INTO files VALUES (?,?,?,?,?)",
        (file.id, str(file.path), file.mtime_ns, size if file.kind == "traces" else file.size, lines),
    )


def _refresh(conn: sqlite3.Connection, files: list[_File]) -> None:
    known = {row[0]: row[1:] for row in conn.execute("SELECT id, path, mtime_ns, size, lines FROM files")}
    wanted = {file.id: file for file in files}
    changed = [
        file for file in wanted.values()
        if (old := known.get(file.id)) is None or old[0] != str(file.path) or old[1] != file.mtime_ns
        or (file.kind != "traces" and old[2] != file.size)
    ]
    gone = [ident for ident in known if ident not in wanted]
    if not changed and not gone:
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for ident in gone:
            conn.execute("DELETE FROM parts WHERE file = ?", (ident,))
            conn.execute("DELETE FROM files WHERE id = ?", (ident,))
        for file in changed:
            # Another process may have been faster.
            old = conn.execute("SELECT path, size, lines, mtime_ns FROM files WHERE id = ?", (file.id,)).fetchone()
            if old and old[0] == str(file.path) and old[3] == file.mtime_ns and file.id not in known:
                continue
            same = old is not None and old[0] == str(file.path)
            if old is not None and not same:
                conn.execute("DELETE FROM parts WHERE file = ?", (file.id,))
            try:
                _read_again(conn, file, (old[3], old[1], old[2]) if same else None)
            except OSError:
                continue


# -- what may be searched ----------------------------------------------------

def _folder(root: Path, kind: str, suffixes: tuple[str, ...]) -> Iterator[_File]:
    for base, folders, names in os.walk(root):
        folders[:] = [name for name in folders if not name.startswith(".") and name not in ("content", "node_modules")]
        for name in names:
            path = Path(base) / name
            if path.suffix.lower() not in suffixes or name.startswith("."):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            yield _File(f"{kind}/{path.relative_to(root).as_posix()}", path, kind, "", stat.st_mtime_ns, stat.st_size)


def _memory_files(plane: str) -> list[_File]:
    from . import sources

    out = []
    for entry in sources.corpus_snapshot().entries:
        if (entry.plane == "workspace") != (plane == "workspace") or ".index" in entry.parts or "export" in entry.parts:
            continue
        project = entry.project
        if "mirror" in entry.parts:
            # Memory of a project whose clone is on another computer.
            at = entry.parts.index("mirror")
            if entry.parts[at + 1:at + 2] != ("projects",) or len(entry.parts) < at + 4:
                continue
            project = entry.parts[at + 2]
        out.append(_File(entry.doc_id, entry.path, "memory", project, entry.mtime_ns, entry.size))
    return out


def _planes(ms: Any) -> list[tuple[Path, str]]:
    """Every index lies in the plane it is made from, so nothing private gets into a shared folder."""
    first = Path(store.USER_MEMORY) / ".index" / "search.sqlite"
    planes = [(first, "workspace" if store._planeless_shared_workspace(ms) else "user")]
    if ms.has_split_user_plane:
        second = ms.workspace_memory / ".index" / "search.sqlite"
        if second.resolve() != first.resolve():
            planes.append((second, "workspace"))
    return planes


def _indexes(
    scope: str,
    token: str,
    source_roots: tuple[Path, Path] | None = None,
) -> list[tuple[Path | None, list[_File]]]:
    """The index of every plane this search may open, with the files it mirrors."""
    from .stores.registry import automatic_stores

    ms = store.memory_store()
    planes = _planes(ms)
    out: list[tuple[Path | None, list[_File]]] = []
    for path, plane in planes:
        if len(planes) > 1 and not token and scope == {"user": "workspace", "workspace": "user"}.get(plane):
            continue
        files = _memory_files(plane)
        if plane == planes[-1][1]:
            if source_roots is not None:
                traces, docs = source_roots
                if traces.is_dir():
                    files += [f for f in _folder(traces, "traces", (".jsonl",)) if re.match(r"traces/\d{4}-\d\d-\d\d\.jsonl$", f.id)]
                if docs.is_dir():
                    files += _folder(docs, "docs", (".md", ".txt", ".pdf", ".docx", ".xlsx", ".pptx"))
            else:
                for source in automatic_stores(ms):
                    if source.kind == "traces":
                        files += [f for f in _folder(source.root, "traces", (".jsonl",)) if re.match(r"traces/\d{4}-\d\d-\d\d\.jsonl$", f.id)]
                    elif source.kind == "docs":
                        files += _folder(source.root, "docs", (".md", ".txt", ".pdf", ".docx", ".xlsx", ".pptx"))
        out.append((path, files))
    if store._planeless_shared_workspace(ms):
        # Registered projects must not end up in the files of a shared room.
        projects = [file for file in _memory_files("user") if file.project]
        if projects:
            out.append((None, projects))
    return out


def _same_dir(first: Path, second: Path) -> bool:
    try:
        return first.resolve() == second.resolve()
    except OSError:
        return first.absolute() == second.absolute()


def _everywhere_enabled(ms: Any, scope: str, internal: bool) -> bool:
    return bool(
        (internal or os.environ.get("AGENTS_SEARCH_WORKSPACES") == "all")
        and scope in ("", "workspace", "all")
        and not ms.is_shared_workspace
    )


def _assert_readable_workspace(ws: Any) -> None:
    for root in (ws.dir, ws.memory, ws.traces, ws.dir / "docs"):
        try:
            if not root.exists():
                continue
            probe = os.scandir(root)
            probe.close()
        except OSError as exc:
            raise PermissionError(f"unreadable workspace path {root}: {exc}") from exc


def _other_workspace_indexes(ms: Any) -> list[tuple[Path | None, list[_File], str, int]]:
    """Workspace-plane indexes of the other own, non-shared workspaces."""
    try:
        from agents_workspace import Host

        workspaces = Host.from_env().list_workspaces()
    except Exception as exc:
        print(f"agents-memory: other workspaces left out of search ({exc})", file=sys.stderr)
        return []
    out: list[tuple[Path | None, list[_File], str, int]] = []
    position = 0
    for ws in workspaces:
        position += 1
        wsid = str(getattr(ws, "id", "") or getattr(ws.dir, "name", ""))
        try:
            if _same_dir(ws.dir, ms.ws.dir):
                continue
            try:
                shared = ws.is_shared()
            except Exception:
                shared = True
            if shared:
                continue
            _assert_readable_workspace(ws)
            with store.pinned_store(ws):
                for path, files in _indexes("workspace", "", (ws.traces, ws.dir / "docs")):
                    files = [file for file in files if not file.project]
                    if files:
                        out.append((path, files, wsid, position))
        except Exception as exc:
            print(
                f"agents-memory: workspace {wsid or '?'} left out of search ({exc})",
                file=sys.stderr,
            )
    return out


def _pack_row(row: sqlite3.Row, foreign: str, display: str, order: int) -> dict[str, Any]:
    packed = {key: row[key] for key in row.keys()}
    if foreign and packed.get("kind") == "memory" and str(packed.get("file", "")).startswith("user/"):
        # Unsplit workspaces keep their room memory under the legacy user/ prefix.
        packed["file"] = "workspace/" + packed["file"][len("user/"):]
    packed["_ws_foreign"] = foreign
    packed["_ws_display"] = display
    packed["_ws_order"] = order
    return packed


def _allowed(file: str, kind: str, project: str, scope: str, token: str) -> bool:
    of_project = bool(project)
    if of_project and token != SEARCH_ALL and project != token and (token or scope not in ("project", "all")):
        return False
    if scope == "project":
        return of_project
    if scope == "user":
        return file.startswith("user/") or of_project
    if scope == "workspace":
        return kind != "memory" or file.startswith("workspace/") or of_project
    return True


def available() -> set[str]:
    """The kinds this workspace has."""
    from .stores.registry import automatic_stores

    with store.pinned_store():
        return {"memory", *(source.kind for source in automatic_stores() if source.kind in KINDS)}


# -- search ------------------------------------------------------------------

def _stems(text: str, shortest: int) -> list[str]:
    words = [word for word in re.findall(r"\w+", text.lower()) if len(word) >= shortest]
    words = [word for word in words if word not in _STOP] or words
    # Endings differ, beginnings rarely: versicherungen, versicherung.
    return list(dict.fromkeys(word[: max(5, len(word) - 3)] for word in words))[:24]


def _lookup(conn: sqlite3.Connection, question: str) -> list[list[sqlite3.Row]]:
    lanes = []
    for table, shortest, star in (("words", 2, "*"), ("letters", 3, "")):
        stems = _stems(question, shortest)
        if stems:
            wanted = [f'"{stem}"{star if len(stem) > 3 else ""}' for stem in stems]
            if table == "letters":
                # Both ends of a long word, for speicherlimit and Speicher-Limit.
                wanted += [f'("{word[:6]}" AND "{word[-5:]}")' for word in re.findall(r"\w{11,}", question)[:12]]
            match = " OR ".join(wanted)
            lanes.append(conn.execute(
                f"SELECT p.* FROM {table} JOIN parts p ON p.id = {table}.rowid JOIN files f ON f.id = p.file "
                f"WHERE {table} MATCH ? ORDER BY bm25({table}, 4.0, 1.0), f.mtime_ns DESC LIMIT {_CANDIDATES * 3}", (match,),
            ).fetchall())
    return lanes


def _whole(phrase: str) -> re.Pattern[str]:
    """The phrase as whole words: ``hi`` is not in ``history``."""
    return re.compile(rf"(?<!\w){re.escape(phrase)}(?!\w)")


def _exact(conn: sqlite3.Connection, phrase: str) -> list[sqlite3.Row]:
    if len(phrase) >= 3:
        sql, value = "SELECT p.* FROM letters JOIN parts p ON p.id = letters.rowid WHERE letters MATCH ? LIMIT 400", '"' + phrase.replace('"', '""') + '"'
    else:
        sql, value = "SELECT * FROM parts WHERE instr(lower(text), ?) LIMIT 400", phrase
    whole = _whole(phrase)
    return [row for row in conn.execute(sql, (value,)) if whole.search(f"{row['title']}\n{row['text']}".lower())]


def _best_line(text: str, phrase: str, stems: list[str]) -> int:
    best, best_score = 0, -1.0
    for number, row in enumerate(text.split("\n")):
        low = row.lower()
        if phrase and phrase in low:
            return number
        # A heading names the subject, the line below it says something.
        score = sum(stem in low for stem in stems) - (0.5 if low.startswith("#") else 0.0) if low.strip() else -1.0
        if score > best_score:
            best, best_score = number, score
    return best


def _around(text: str, at: int, width: int = 600) -> str:
    rows = text.split("\n")
    start = sum(len(row) + 1 for row in rows[:at])
    left = 0 if len(text) <= width else max(0, min(start - width // 3, len(text) - width))
    return ("…" if left else "") + text[left:left + width].strip() + ("…" if left + width < len(text) else "")


def _decorate_hit(hit: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    display = str(row.get("_ws_display") or "")
    foreign = str(row.get("_ws_foreign") or "")
    if display:
        hit["workspace"] = display
    if foreign:
        prefix = f"ws:{foreign}/"
        for key in ("id", "file"):
            if key in hit:
                hit[key] = prefix + str(hit[key])
        ref = str(hit.get("read_ref") or "")
        if ref and not ref.startswith("trace-content:"):
            hit["read_ref"] = prefix + ref
    return hit


def _hit(row: dict[str, Any], phrase: str, stems: list[str]) -> dict[str, Any]:
    at = _best_line(row["text"], phrase, stems)
    line = row["text"].split("\n")[at]
    if row["kind"] == "memory":
        hit = store._line_search_hit(row["file"], row["line"] + at, line)
        hit["project"] = row["project"]
    else:
        name = row["file"].split("/", 1)[1]
        hit = {
            "file": name, "line": row["line"], "text": line.strip()[:200], "source": row["kind"],
            "store": f"workspace-{row['kind']}", "plane": "workspace", "project": "",
        }
        if row["kind"] == "traces":
            meta = json.loads(row["meta"])
            hit["id"] = f"trace:{meta['session']}:{meta['event_id'] or meta['ts'] + ':' + name + ':' + str(row['line'])}"
            hit.update({key: meta[key] for key in ("session", "role", "ts", "truncated", "read_ref")})
            hit["provenance"] = {
                key: meta[key] for key in ("origin_class", "transport", "sync_scope", "event_id", "event_type", "summarized_from") if key in meta
            }
        else:
            hit["line"] += at
            hit.update(id=f"docs:{name}:{hit['line']}", read_ref=f"docs:{name}#L{hit['line']}", header=row["title"], provenance={"source": "workspace-docs"})
    hit["title"] = row["title"]
    hit["snippet"] = _around(row["text"], at)
    return _decorate_hit(hit, row)


def _key(row: dict[str, Any]) -> str:
    """One hit for a memory, wherever its copies lie, and one for a chat."""
    if row["kind"] == "traces":
        key = "chat:" + (json.loads(row["meta"])["session"] or row["file"])
    elif row["project"]:
        file = row["file"]
        key = f"project/{row['project']}/" + file.split(f"projects/{row['project']}/", 1)[-1].removeprefix(f"project/{row['project']}/")
    else:
        key = canonical_entity_key(row["file"])
    foreign = str(row.get("_ws_foreign") or "")
    return f"ws:{foreign}/{key}" if foreign else key


def _open(path: Path | None, files: list[_File]) -> sqlite3.Connection:
    for attempt in (1, 2):
        conn = None
        try:
            conn = _connect(path)
            conn.row_factory = sqlite3.Row
            try:
                _refresh(conn, files)
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "readonly" not in str(exc):
                    raise
                print(f"agents-memory: searching without the newest changes ({exc})", file=sys.stderr)
            return conn
        except sqlite3.DatabaseError as exc:
            if conn is not None:
                conn.close()
            if attempt == 2 or path is None:
                raise
            print(f"agents-memory: rebuilding the search index ({exc})", file=sys.stderr)
            for suffix in ("", "-wal", "-shm"):
                Path(f"{path}{suffix}").unlink(missing_ok=True)
    raise AssertionError


def find(
    query: str,
    *,
    terms: Iterable[str] = (),
    project: str = "",
    scope: str = "",
    kinds: Iterable[str] = KINDS,
    limit: int = 20,
    _everywhere: bool = False,
) -> list[dict[str, Any]]:
    """The best places for a question, one per file or chat."""
    scope = (scope or "").strip().lower()
    if scope not in store._SEARCH_SCOPES:
        raise ValueError(f"invalid search scope: {scope!r}")
    phrase = " ".join(query.lower().split())
    questions = list(dict.fromkeys(text for text in (phrase, *(" ".join(str(term).lower().split()) for term in terms)) if text))[:8]
    if not questions:
        return []
    kinds, limit = set(kinds), max(1, limit)
    with store.pinned_store() as ms:
        if ms.is_shared_workspace and scope == "user" and ms.user_plane is None:
            raise PermissionError("user memory is disabled in shared workspaces")
        token = store.resolve_search_project(project)
        everywhere = _everywhere_enabled(ms, scope, _everywhere)
        current_id = str(getattr(ms.ws, "id", "") or getattr(ms.ws.dir, "name", ""))
        current_display = current_id if everywhere else ""
        indexes: list[tuple[Path | None, list[_File], str, str, int]] = [
            (path, files, "", current_display, 0) for path, files in _indexes(scope, token)
        ]
        if everywhere:
            indexes += [
                (path, files, foreign, foreign, order)
                for path, files, foreign, order in _other_workspace_indexes(ms)
            ]
        lanes: list[list[dict[str, Any]]] = []
        exact: list[dict[str, Any]] = []
        for path, files, foreign, display, workspace_order in indexes:
            try:
                conn = _open(path, files)
            except Exception as exc:
                if not foreign:
                    raise
                print(
                    f"agents-memory: workspace {foreign} left out of search ({exc})",
                    file=sys.stderr,
                )
                continue
            try:
                def visible(row: sqlite3.Row, foreign: str = foreign) -> bool:
                    if row["kind"] not in kinds or (foreign and row["project"]):
                        return False
                    file = row["file"]
                    if foreign and row["kind"] == "memory" and file.startswith("user/"):
                        file = "workspace/" + file[len("user/"):]
                    return _allowed(file, row["kind"], row["project"], scope, token)

                index_exact = [
                    _pack_row(row, foreign, display, workspace_order)
                    for row in filter(visible, _exact(conn, phrase))
                ]
                index_lanes = []
                for question in questions:
                    index_lanes += [
                        [_pack_row(row, foreign, display, workspace_order) for row in filter(visible, lane)]
                        for lane in _lookup(conn, question)
                    ]
            except Exception as exc:
                if not foreign:
                    raise
                print(
                    f"agents-memory: workspace {foreign} left out of search ({exc})",
                    file=sys.stderr,
                )
                continue
            finally:
                conn.close()
            exact.extend(index_exact)
            lanes.extend(index_lanes)

    score: dict[str, float] = {}
    best: dict[str, tuple[tuple[bool, float], dict[str, Any]]] = {}
    workspace_order_for: dict[str, int] = {}

    def add(row: dict[str, Any], points: float, counts: bool = True) -> None:
        key = _key(row)
        if counts:
            score[key] = score.get(key, 0.0) + points
        workspace_order_for[key] = min(
            workspace_order_for.get(key, int(row.get("_ws_order") or 0)),
            int(row.get("_ws_order") or 0),
        )
        foreign = str(row.get("_ws_foreign") or "")
        unprefixed = key[len(f"ws:{foreign}/"):] if foreign else key
        own = (unprefixed == row["file"], points)  # the source before its copy
        if key not in best or own > best[key][0]:
            best[key] = (own, row)

    for lane in lanes:
        seen: set[str] = set()
        for row in lane:
            key = _key(row)
            if key in seen or (row["kind"] == "traces" and " ".join(row["text"].lower().split()) == phrase):
                continue  # the question itself is no answer
            seen.add(key)
            # A chat mentions much, a file is about something.
            add(row, (0.6 if row["kind"] == "traces" else 1.0) / (_RRF + len(seen)))
            if len(seen) >= _CANDIDATES:
                break
    more: list[dict[str, Any]] = []
    counted: set[str] = set()
    for row in exact:
        key = _key(row)
        if row["kind"] == "traces":
            continue
        if key in counted:
            more.append(row)
        add(row, 10.0, key not in counted)  # the very words come first
        counted.add(key)

    stems = list(dict.fromkeys(stem for question in questions for stem in _stems(question, 2)))
    order = sorted(score, key=lambda key: (-score[key], workspace_order_for.get(key, 0), key))[:limit]
    hits = []
    for rank, key in enumerate(order, 1):
        hit = _hit(best[key][1], phrase, stems)
        hit["rank"], hit["score"] = rank, round(score[key], 6)
        hits.append(hit)
    if len(hits) < limit:
        hits += _second_lines(order, best, more, phrase)[: limit - len(hits)]
    return hits


def _second_lines(order: list[str], best: dict[str, tuple[tuple[bool, float], dict[str, Any]]], more: list[dict[str, Any]], phrase: str) -> list[dict[str, Any]]:
    """Room left: one more line from files that contain the very words."""
    out, whole = [], _whole(phrase)
    for key in order:
        first = best[key][1]
        if first["kind"] != "memory":
            continue
        shown = False
        for row in [first, *(row for row in more if row["file"] == first["file"] and row["id"] != first["id"])]:
            for at, line in enumerate(row["text"].split("\n")):
                if whole.search(line.lower()):
                    if row["id"] == first["id"] and not shown:
                        shown = True
                        continue
                    hit = store._line_search_hit(row["file"], row["line"] + at, line)
                    hit.update(title=row["title"], snippet=_around(row["text"], at), project=row["project"])
                    out.append(_decorate_hit(hit, row))
                    break
            else:
                continue
            break
    return out
