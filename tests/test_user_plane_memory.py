"""User-plane memory routing: solo/shared/standalone/unmigrated hosts."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from agents_memory import store as store_mod
from agents_memory.store import (
    add_memory,
    delete_memory_file,
    memory_store,
    read_memory_file,
    resolve_memory_path,
    search_memory,
    write_memory_file,
)

_ENV_KEYS = (
    "AGENTS_HOST_DIR",
    "AGENTS_WORKSPACE",
    "AGENTS_USER",
    "AGENTS_USER_DIR",
    "AGENTS_MEMORY_DIR",
    "AGENTS_MEMORY_PATH",
    "AGENTS_RULES_DIR",
    "AGENTS_SKILLS_DIR",
    "AGENTS_WORKSPACE_ROOT",
)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _write_live_overlay(root: Path, rel: str, body: str, *, ms: int = 2000) -> None:
    """Minimal generated-overlay fixture matching klanker's manifest contract."""
    data = body.encode("utf-8")
    generated = root / "projection"
    target = generated.joinpath(*rel.split("/"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    _write_json(generated / "index.json", {
        "version": 1,
        "files": {
            rel: {
                "ord": f"{ms:013d}.00000.nodeTest",
                "ms": ms,
                "deleted": False,
                "host": "nodeTest",
                "sha256": hashlib.sha256(data).hexdigest(),
                "encoding": "utf-8",
                "size": len(data),
                "mtime_ms": ms,
            },
        },
    })


class UserPlaneCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.host_dir = self.root / ".agents"
        self.host_dir.mkdir(parents=True)
        from agents_workspace import Host

        self.host = Host(self.host_dir)
        self._env_patch = patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        os.environ["AGENTS_HOST_DIR"] = str(self.host_dir)
        self._clear_caches()
        self.addCleanup(self._clear_caches)

    def _clear_caches(self) -> None:
        store_mod._STORES.clear()
        store_mod.clear_memory_cache()

    def set_env(self, **kv) -> None:
        for key, val in kv.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        self._clear_caches()

    @contextmanager
    def applied_env(self, env: dict):
        """Apply one resolver-produced env byte-for-byte, with no inherited vars."""
        with patch.dict(os.environ, dict(env), clear=True):
            self._clear_caches()
            try:
                yield
            finally:
                self._clear_caches()

    def make_ws(self, ws_id: str = "demo", *, shared: bool = False, members: int = 0):
        ws = self.host.create(ws_id, env=os.environ)
        if shared:
            ws = self.host.update_workspace(ws_id, sync_policy="shared")
        if members:
            from agents_workspace.members import add_member

            add_member(ws, "u_ownerowner1", role="owner")
            for i in range(members - 1):
                add_member(ws, f"u_member{i:08d}"[:14], role="member")
        return self.host.workspace(ws_id)

    def make_user_plane(self, uid: str = ""):
        user = self.host.ensure_owner_user(env=os.environ) if not uid else self.host.user(uid).init()
        return user


class TestUnmigratedBackcompat(UserPlaneCase):
    def test_no_user_plane_legacy_memory(self):
        ws = self.make_ws()
        (ws.memory).mkdir(parents=True, exist_ok=True)
        (ws.memory / "USER.md").write_text("# User\nlegacy-fact-abc", encoding="utf-8")
        self.set_env(AGENTS_WORKSPACE=ws.id)
        ms = memory_store()
        self.assertIsNone(ms.user_plane)
        self.assertFalse(ms.has_split_user_plane)
        self.assertEqual(ms.memory, ws.memory)
        hits = search_memory("legacy-fact-abc")
        self.assertTrue(hits)
        self.assertTrue(str(hits[0]["file"]).startswith("user/"))

    def test_explicit_memory_dir_on_uninitialized_host_keeps_legacy_behavior(self):
        custom = self.root / "custom-mem"
        custom.mkdir()
        (custom / "USER.md").write_text("# User\nstandalone-override-canary", encoding="utf-8")
        self.set_env(AGENTS_WORKSPACE=None, AGENTS_MEMORY_DIR=str(custom))
        ms = memory_store()
        self.assertIsNone(ms.user_plane)
        self.assertFalse(ms.has_split_user_plane)
        self.assertEqual(ms.memory, custom)
        hits = search_memory("standalone-override-canary")
        self.assertTrue(hits, "unmigrated standalone memory overrides must keep working")


class TestStandaloneMode(UserPlaneCase):
    def test_standalone_reads_user_plane(self):
        user = self.make_user_plane()
        (user.memory).mkdir(parents=True, exist_ok=True)
        (user.memory / "USER.md").write_text("# User\nplane-fact-xyz", encoding="utf-8")
        # no AGENTS_WORKSPACE: standalone IDE/CLI mode
        self.set_env(AGENTS_WORKSPACE=None)
        ms = memory_store()
        self.assertIsNotNone(ms.user_plane)
        self.assertEqual(ms.memory, user.memory)
        hits = search_memory("plane-fact-xyz")
        self.assertTrue(hits, "standalone mode must read user-plane memory")

    def test_standalone_survives_broken_default_workspace(self):
        user = self.make_user_plane()
        (user.memory).mkdir(parents=True, exist_ok=True)
        (user.memory / "USER.md").write_text("broken-host-fact", encoding="utf-8")
        # corrupt default_workspace pointing at a deleted workspace
        _write_json(self.host_dir / "agents.json", {"default_workspace": "missing-ws"})
        self.set_env(AGENTS_WORKSPACE=None)
        ms = memory_store()
        self.assertIsNotNone(ms.user_plane)
        hits = search_memory("broken-host-fact")
        self.assertTrue(hits)

    def test_explicit_memory_dir_scopes_workspace_memory_not_user_plane(self):
        user = self.make_user_plane()
        custom = self.root / "custom-mem"
        (user.memory).mkdir(parents=True, exist_ok=True)
        (custom / "notes").mkdir(parents=True)
        (user.memory / "USER.md").write_text("# User\ninitialized-plane-canary", encoding="utf-8")
        (custom / "notes" / "override.md").write_text("workspace-override-canary", encoding="utf-8")
        self.set_env(AGENTS_WORKSPACE=None, AGENTS_MEMORY_DIR=str(custom))
        ms = memory_store()
        self.assertIsNotNone(ms.user_plane)
        self.assertTrue(ms.has_split_user_plane)
        self.assertEqual(ms.memory, user.memory)
        self.assertEqual(ms.workspace_memory, custom)
        user_hits = search_memory("initialized-plane-canary", scope="user")
        self.assertTrue(user_hits)
        ws_hits = search_memory("workspace-override-canary", scope="workspace")
        self.assertTrue(ws_hits)


class TestSoloTurnRouting(UserPlaneCase):
    def setup_solo(self):
        user = self.make_user_plane()
        ws = self.make_ws()
        (user.memory).mkdir(parents=True, exist_ok=True)
        (ws.memory).mkdir(parents=True, exist_ok=True)
        (user.memory / "USER.md").write_text("# User\nuser-plane-fact", encoding="utf-8")
        (ws.memory / "notes").mkdir(parents=True, exist_ok=True)
        (ws.memory / "notes" / "wsnote.md").write_text("workspace-fact", encoding="utf-8")
        self.set_env(**ws.env(base={}, role="turn"))
        return user, ws

    def test_split_plane_properties(self):
        user, ws = self.setup_solo()
        ms = memory_store()
        self.assertTrue(ms.has_split_user_plane)
        self.assertEqual(ms.memory, user.memory)
        self.assertEqual(ms.workspace_memory, ws.memory)
        self.assertEqual(ms.user_memory, user.memory)

    def test_search_unions_workspace_and_user(self):
        _user, _ws = self.setup_solo()
        hits = search_memory("fact")
        files = [str(h["file"]) for h in hits]
        texts = [h["text"] for h in hits]
        self.assertTrue(any("user-plane-fact" in t for t in texts))
        self.assertTrue(any("workspace-fact" in t for t in texts))
        self.assertTrue(any(f.startswith("user/") for f in files))
        self.assertTrue(any(f.startswith("workspace/") for f in files))

    def test_search_scope_restrictions(self):
        _user, _ws = self.setup_solo()
        ws_only = search_memory("fact", scope="workspace")
        self.assertTrue(all("user-plane-fact" not in h["text"] for h in ws_only))
        self.assertTrue(any("workspace-fact" in h["text"] for h in ws_only))
        user_only = search_memory("fact", scope="user")
        self.assertTrue(any("user-plane-fact" in h["text"] for h in user_only))
        self.assertTrue(all("workspace-fact" not in h["text"] for h in user_only))
        with self.assertRaises(ValueError):
            search_memory("fact", scope="bogus")

    def test_scope_all_unions_all_planes(self):
        _user, _ws = self.setup_solo()
        hits = search_memory("fact", scope="all")
        texts = [h["text"] for h in hits]
        self.assertTrue(any("workspace-fact" in t for t in texts))
        self.assertTrue(any("user-plane-fact" in t for t in texts))

    def test_workspace_plane_indexed_without_user_plane_leak(self):
        user, ws = self.setup_solo()
        (ws.memory / "notes" / "wsnote.md").write_text(
            "# Workspace note\n\nwsalpha-split-token first line\nwsbeta-split-token later line\n",
            encoding="utf-8",
        )
        store_mod.clear_memory_cache()
        hits = search_memory(
            "wsalpha-split-token wsbeta-split-token", scope="workspace"
        )
        ws_files = [str(h["file"]) for h in hits]
        self.assertIn("workspace/notes/wsnote.md", ws_files)
        self.assertTrue((user.memory / ".index" / "fts.sqlite").is_file())

        user_hits = search_memory(
            "wsalpha-split-token wsbeta-split-token", scope="user"
        )
        self.assertFalse(
            any(str(h["file"]).startswith("workspace/") for h in user_hits),
            "workspace FTS rows must never surface in user-scoped search",
        )

    def test_workspace_scope_never_pulls_user_fts_hits(self):
        user, _ws = self.setup_solo()
        idx_dir = user.memory / ".index"
        idx_dir.mkdir(parents=True, exist_ok=True)
        (idx_dir / "fts.sqlite").write_bytes(b"")
        import agents_memory.index as index_mod

        calls: list = []

        def fake_hybrid(query, project="", limit=20, db_path=None, scope=""):
            calls.append((query, scope))
            return [{"id": "user/USER.md"}]

        # no module-attr patch: USER_MEMORY already resolves to the user
        # plane memory dynamically in split mode — patching it would
        # deliberately disable the plane (test/debug override semantics).
        with patch.object(index_mod, "search_hybrid", fake_hybrid):
            ws_hits = search_memory("fact", scope="workspace")
            self.assertTrue(all("user-plane-fact" not in h["text"] for h in ws_hits))
            proj_hits = search_memory("fact", scope="project")
            self.assertTrue(all("user-plane-fact" not in h["text"] for h in proj_hits))
            search_memory("fact", scope="user")
            scopes = [scope for _query, scope in calls]
            self.assertEqual(scopes, ["workspace", "project", "user"])

    def test_add_memory_defaults_to_workspace_in_turn(self):
        user, ws = self.setup_solo()
        add_memory("turn-time fact", kind="note", name="turnnote", auto_sync=False)
        self.assertTrue((ws.memory / "notes" / "turnnote.md").exists() or list(ws.memory.rglob("*turnnote*")))
        self.assertFalse(list((user.memory).rglob("*turnnote*")))

    def test_add_memory_explicit_user_scope(self):
        user, ws = self.setup_solo()
        add_memory("personal preference", kind="note", name="prefnote", scope="user", auto_sync=False)
        self.assertTrue(list((user.memory).rglob("*prefnote*")))
        self.assertFalse(list((ws.memory).rglob("*prefnote*")))

    def test_add_memory_invalid_scope(self):
        self.setup_solo()
        with self.assertRaises(ValueError):
            add_memory("x", kind="note", name="n", scope="bogus", auto_sync=False)

    def test_profile_md_resolution(self):
        user, _ws = self.setup_solo()
        ms = memory_store()
        self.assertEqual(ms.profile_md, user.memory / "profile.md")
        path = resolve_memory_path("user/profile.md")
        self.assertEqual(path, user.memory / "profile.md")
        path2 = resolve_memory_path("profile.md")
        self.assertEqual(path2, user.memory / "profile.md")

    def test_resolve_workspace_prefix(self):
        _user, ws = self.setup_solo()
        path = resolve_memory_path("workspace/notes/wsnote.md")
        self.assertEqual(path, (ws.memory / "notes" / "wsnote.md").resolve())
        with self.assertRaises(ValueError):
            resolve_memory_path("ws/notes/wsnote.md")

    def test_layered_rules(self):
        from agents_memory.rules import load_rules

        user, ws = self.setup_solo()
        (user.rules).mkdir(parents=True, exist_ok=True)
        (ws.rules).mkdir(parents=True, exist_ok=True)
        (user.rules / "HARD.md").write_text("- user-rule-one\n- shared-rule\n", encoding="utf-8")
        (ws.rules / "HARD.md").write_text("- ws-rule-one\n- shared-rule\n", encoding="utf-8")
        rules = load_rules()
        self.assertIn("user-rule-one", rules)
        self.assertIn("ws-rule-one", rules)
        self.assertEqual(rules.count("shared-rule"), 1)
        # user rules first, workspace appended
        self.assertLess(rules.index("user-rule-one"), rules.index("ws-rule-one"))

    def test_split_host_indexes_live_in_their_planes(self):
        """Each split plane has its own index, and search merges them without
        copying private user content into the workspace tree."""
        import sqlite3

        import agents_memory.index as index_mod

        user, ws = self.setup_solo()
        (user.memory / "notes").mkdir(parents=True, exist_ok=True)
        (user.memory / "notes" / "planefts.md").write_text(
            "# Plane FTS\n\nxyzzy-alpha line one\nbeta-wotsit line two\n",
            encoding="utf-8",
        )
        (ws.memory / "notes" / "wsfts.md").write_text(
            "# Workspace FTS\n\nwsxyzzy-alpha line one\nwsbeta-wotsit line two\n",
            encoding="utf-8",
        )
        res = index_mod.rebuild_index()
        ms = memory_store()
        self.assertEqual(ms.index_dir, user.memory / ".index")
        self.assertEqual(Path(res["db_path"]), ms.index_dir / "fts.sqlite")
        user_db = user.memory / ".index" / "fts.sqlite"
        ws_db = ws.memory / ".index" / "fts.sqlite"
        self.assertTrue(user_db.is_file())
        self.assertTrue(ws_db.is_file())

        conn = sqlite3.connect(str(user_db))
        try:
            user_rows = list(conn.execute("SELECT id, content FROM documents"))
        finally:
            conn.close()
        conn = sqlite3.connect(str(ws_db))
        try:
            ws_rows = list(conn.execute("SELECT id, content FROM documents"))
        finally:
            conn.close()
        self.assertTrue(user_rows)
        self.assertTrue(ws_rows)
        self.assertTrue(all(r[0].startswith(("user/", "project/")) for r in user_rows))
        self.assertTrue(all(r[0].startswith("workspace/") for r in ws_rows))
        self.assertNotIn(
            "user-plane-fact",
            "\n".join(r[1] for r in ws_rows),
            "private user memory must never be copied into the workspace index",
        )

        # No single line carries either pair of terms: exact scan misses, so
        # these hits can only surface through the two plane-local FTS lanes.
        hits = search_memory("xyzzy-alpha beta-wotsit")
        self.assertIn("user/notes/planefts.md", [str(h["file"]) for h in hits])
        ws_hits = search_memory("wsxyzzy-alpha wsbeta-wotsit")
        self.assertIn("workspace/notes/wsfts.md", [str(h["file"]) for h in ws_hits])


class TestWorkspaceEnvContract(UserPlaneCase):
    """Regression tests against the exact child env Workspace.env() emits."""

    def split_fixture(self, *, shared: bool = False):
        user = self.make_user_plane()
        ws = self.make_ws(shared=shared)
        for path in (user.memory, user.rules, ws.memory, ws.rules):
            path.mkdir(parents=True, exist_ok=True)
        (user.memory / "USER.md").write_text("# User\nuser-plane-canary", encoding="utf-8")
        (ws.memory / "notes").mkdir(parents=True, exist_ok=True)
        (ws.memory / "notes" / "room.md").write_text("workspace-plane-canary", encoding="utf-8")
        (user.rules / "HARD.md").write_text("- user-rule-canary\n- shared-rule-canary\n", encoding="utf-8")
        (ws.rules / "HARD.md").write_text("- workspace-rule-canary\n- shared-rule-canary\n", encoding="utf-8")
        return user, ws

    def test_solo_turn_env_memory_exports_do_not_disable_user_plane(self):
        from agents_memory.rules import load_rules

        user, ws = self.split_fixture()
        turn_env = ws.env(base={}, role="turn")
        self.assertEqual(turn_env["AGENTS_MEMORY_DIR"], str(ws.memory))
        self.assertEqual(turn_env["AGENTS_MEMORY_PATH"], str(ws.memory))
        self.assertEqual(turn_env["AGENTS_RULES_DIR"], str(ws.rules))
        self.assertEqual(turn_env["AGENTS_SKILLS_DIR"], str(ws.skills))
        self.assertEqual(turn_env["AGENTS_USER"], user.id)
        self.assertEqual(turn_env["AGENTS_USER_DIR"], str(user.dir))

        with self.applied_env(turn_env):
            ms = memory_store()
            self.assertIsNotNone(ms.user_plane)
            self.assertEqual(ms.user_plane.dir, user.dir)
            self.assertTrue(ms.has_split_user_plane)
            self.assertEqual(ms.workspace_memory, ws.memory)
            self.assertEqual(ms.user_memory, user.memory)

            hits = search_memory("canary")
            texts = [h["text"] for h in hits]
            self.assertTrue(any("user-plane-canary" in t for t in texts))
            self.assertTrue(any("workspace-plane-canary" in t for t in texts))
            user_hits = search_memory("user-plane-canary", scope="user")
            self.assertTrue(user_hits)

            rules = load_rules()
            self.assertIn("user-rule-canary", rules)
            self.assertIn("workspace-rule-canary", rules)
            self.assertEqual(rules.count("shared-rule-canary"), 1)

    def test_split_tombstoned_or_empty_rules_do_not_resurrect_legacy_mirror(self):
        from agents_workspace.fileoverlay import PROJECTION_VERSION

        from agents_memory.rules import load_rules

        user, ws = self.split_fixture()
        legacy = user.memory / "rules" / "HARD.md"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("- legacy-mirror-rule\n", encoding="utf-8")
        turn_env = ws.env(base={}, role="turn")

        # Existing-but-empty canonical files are explicit truth, not a miss.
        (user.rules / "HARD.md").write_text("", encoding="utf-8")
        (ws.rules / "HARD.md").write_text("", encoding="utf-8")
        with self.applied_env(turn_env):
            self.assertEqual(load_rules(), [])

        # A sync tombstone is likewise explicit truth. Removing the canonical
        # files must not fall through to the one-release memory mirror.
        (user.rules / "HARD.md").unlink()
        (ws.rules / "HARD.md").unlink()
        projection = user.rules / "projection"
        projection.mkdir(parents=True, exist_ok=True)
        (projection / "index.json").write_text(json.dumps({
            "version": PROJECTION_VERSION,
            "files": {
                "HARD.md": {
                    "ord": "0000000002000.00000.nodeTest",
                    "ms": 2000,
                    "deleted": True,
                    "host": "nodeTest",
                },
            },
        }), encoding="utf-8")
        with self.applied_env(turn_env):
            self.assertEqual(load_rules(), [])

    def test_mdc_consumers_read_generated_overlay_but_projection_is_not_writable(self):
        _user, ws = self.split_fixture()
        body = "# Synced always-on rule\n\nremote-rule-canary\n"
        _write_live_overlay(ws.rules, "synced.mdc", body)
        turn_env = ws.env(base={}, role="turn")

        with self.applied_env(turn_env):
            self.assertEqual(read_memory_file("rules/synced.mdc"), body)
            with self.assertRaises(ValueError):
                resolve_memory_path("rules/projection/synced.mdc")
            with self.assertRaises(ValueError):
                write_memory_file("user/projection/generated.md", "not a source")
            with self.assertRaises(PermissionError):
                delete_memory_file("rules/synced.mdc")
            fake_home = self.root / "fake-home"
            with patch.object(Path, "home", return_value=fake_home):
                _written, _warnings = store_mod.bind_host_rules(store_mod.canonical_agent_rule())
            bound = fake_home / ".cursor" / "rules" / "synced.mdc"
            self.assertTrue(bound.exists())
            self.assertEqual(bound.read_text(encoding="utf-8"), body)

    def test_shared_turn_env_memory_exports_still_block_user_plane(self):
        from agents_memory.rules import load_rules

        _user, ws = self.split_fixture(shared=True)
        turn_env = ws.env(base={}, role="turn")
        self.assertEqual(turn_env["AGENTS_MEMORY_DIR"], str(ws.memory))
        self.assertEqual(turn_env["AGENTS_MEMORY_PATH"], str(ws.memory))
        self.assertNotIn("AGENTS_USER", turn_env)
        self.assertNotIn("AGENTS_USER_DIR", turn_env)

        with self.applied_env(turn_env):
            ms = memory_store()
            self.assertTrue(ms.is_shared_workspace)
            self.assertIsNone(ms.user_plane)
            self.assertFalse(ms.has_split_user_plane)

            hits = search_memory("canary")
            texts = [h["text"] for h in hits]
            self.assertTrue(any("workspace-plane-canary" in t for t in texts))
            self.assertFalse(any("user-plane-canary" in t for t in texts))
            with self.assertRaises(PermissionError):
                search_memory("user-plane-canary", scope="user")

            rules = load_rules()
            self.assertIn("workspace-rule-canary", rules)
            self.assertNotIn("user-rule-canary", rules)

    def test_container_turn_env_memory_exports_do_not_inherit_owner_plane(self):
        from agents_memory.rules import load_rules

        _user, ws = self.split_fixture()
        container_env = ws.env(base={}, role="container")
        self.assertEqual(container_env["AGENTS_MEMORY_DIR"], str(ws.memory))
        self.assertEqual(container_env["AGENTS_MEMORY_PATH"], str(ws.memory))
        self.assertNotIn("AGENTS_USER", container_env)
        self.assertNotIn("AGENTS_USER_DIR", container_env)

        with self.applied_env(container_env):
            ms = memory_store()
            self.assertIsNone(ms.user_plane)
            self.assertFalse(ms.has_split_user_plane)
            hits = search_memory("canary")
            texts = [h["text"] for h in hits]
            self.assertTrue(any("workspace-plane-canary" in t for t in texts))
            self.assertFalse(any("user-plane-canary" in t for t in texts))
            rules = load_rules()
            self.assertIn("workspace-rule-canary", rules)
            self.assertNotIn("user-rule-canary", rules)

    def test_unmigrated_turn_env_memory_exports_keep_legacy_plane(self):
        from agents_memory.rules import load_rules

        ws = self.make_ws()
        (ws.memory).mkdir(parents=True, exist_ok=True)
        (ws.rules).mkdir(parents=True, exist_ok=True)
        (ws.memory / "USER.md").write_text("# User\nlegacy-plane-canary", encoding="utf-8")
        (ws.rules / "HARD.md").write_text("- legacy-rule-canary\n", encoding="utf-8")
        turn_env = ws.env(base={}, role="turn")
        self.assertEqual(turn_env["AGENTS_MEMORY_DIR"], str(ws.memory))
        self.assertEqual(turn_env["AGENTS_MEMORY_PATH"], str(ws.memory))
        self.assertNotIn("AGENTS_USER", turn_env)
        self.assertNotIn("AGENTS_USER_DIR", turn_env)

        with self.applied_env(turn_env):
            ms = memory_store()
            self.assertIsNone(ms.user_plane)
            self.assertFalse(ms.has_split_user_plane)
            self.assertEqual(ms.memory, ws.memory)
            self.assertEqual(ms.user_memory, ws.memory)
            hits = search_memory("legacy-plane-canary")
            self.assertTrue(hits)
            self.assertEqual(load_rules(), ["legacy-rule-canary"])


class TestSharedWorkspaceGate(UserPlaneCase):
    def setup_shared(self, via_members: bool = False):
        user = self.make_user_plane()
        ws = self.make_ws(shared=not via_members, members=2 if via_members else 0)
        (user.memory).mkdir(parents=True, exist_ok=True)
        (ws.memory).mkdir(parents=True, exist_ok=True)
        (user.memory / "USER.md").write_text("# User\nsecret-user-fact", encoding="utf-8")
        (ws.memory / "notes").mkdir(parents=True, exist_ok=True)
        (ws.memory / "notes" / "shared.md").write_text("shared-ws-fact", encoding="utf-8")
        self.set_env(AGENTS_WORKSPACE=ws.id)
        return user, ws

    def test_is_shared_and_no_user_plane(self):
        _user, _ws = self.setup_shared()
        ms = memory_store()
        self.assertTrue(ms.is_shared_workspace)
        self.assertIsNone(ms.user_plane)
        self.assertFalse(ms.has_split_user_plane)

    def test_multi_member_is_shared(self):
        _user, _ws = self.setup_shared(via_members=True)
        ms = memory_store()
        self.assertTrue(ms.is_shared_workspace)
        self.assertIsNone(ms.user_plane)

    def test_default_search_never_returns_user_hits(self):
        _user, _ws = self.setup_shared()
        hits = search_memory("fact")
        texts = [h["text"] for h in hits]
        self.assertTrue(any("shared-ws-fact" in t for t in texts))
        self.assertFalse(any("secret-user-fact" in t for t in texts))
        self.assertTrue(all(h.get("plane") == "workspace" for h in hits))
        self.assertTrue(all(str(h.get("file", "")).startswith("workspace/") for h in hits))

    def test_search_user_scope_raises(self):
        _user, _ws = self.setup_shared()
        with self.assertRaises(PermissionError):
            search_memory("fact", scope="user")

    def test_add_memory_user_scope_raises(self):
        _user, _ws = self.setup_shared()
        with self.assertRaises(PermissionError):
            add_memory("x", kind="note", name="n", scope="user", auto_sync=False)

    def test_write_memory_file_user_scope_raises(self):
        _user, _ws = self.setup_shared()
        with self.assertRaises(PermissionError):
            write_memory_file("user/notes/x.md", "content", scope="user")

    def test_resolve_rejects_user_plane_absolute(self):
        user, _ws = self.setup_shared()
        target = user.memory / "USER.md"
        with self.assertRaises(ValueError):
            resolve_memory_path(str(target))

    def test_shared_rules_exclude_user_rules(self):
        from agents_memory.rules import load_rules

        user, ws = self.setup_shared()
        (user.rules).mkdir(parents=True, exist_ok=True)
        (ws.rules).mkdir(parents=True, exist_ok=True)
        (user.rules / "HARD.md").write_text("- private-user-rule\n", encoding="utf-8")
        (ws.rules / "HARD.md").write_text("- shared-ws-rule\n", encoding="utf-8")
        rules = load_rules()
        self.assertIn("shared-ws-rule", rules)
        self.assertNotIn("private-user-rule", rules)

    def test_planeless_shared_memory_stores_config_is_workspace_plane(self):
        from agents_memory.stores.registry import configured_stores

        _user, ws = self.setup_shared()
        spec = {"stores": [{"name": "room", "kind": "markdown", "path": str(ws.memory)}]}
        (ws.memory / "stores.json").write_text(json.dumps(spec), encoding="utf-8")
        rows = configured_stores()
        planes = [getattr(row, "plane", row.get("plane") if isinstance(row, dict) else "") for row in rows]
        self.assertIn("workspace", planes)
        self.assertNotIn("user", planes)

        from agents_memory.stores.registry import list_stores

        memory_adapter = next(row for row in list_stores() if getattr(row, "name", "") == "memory")
        self.assertEqual(memory_adapter.plane, "workspace")

    def test_ambient_shared_workspace_never_builds_user_index(self):
        """No user plane resolves on an ambient shared turn: the index must
        stay in the workspace tree and never contain user-plane content."""
        import sqlite3

        import agents_memory.index as index_mod

        user, ws = self.setup_shared()
        index_mod.rebuild_index()
        ms = memory_store()
        self.assertEqual(ms.index_dir, ws.memory / ".index")
        db = ws.memory / ".index" / "fts.sqlite"
        self.assertTrue(db.is_file())
        self.assertFalse(
            (user.memory / ".index").exists(),
            "ambient shared turns must never write an index into the user plane",
        )
        conn = sqlite3.connect(str(db))
        try:
            rows = list(conn.execute("SELECT id, content FROM documents"))
        finally:
            conn.close()
        self.assertTrue(rows, "workspace memory docs should still be indexed")
        blob = "\n".join(r[1] for r in rows)
        self.assertNotIn("secret-user-fact", blob)
        self.assertFalse(any(r[0] == "user/USER.md" for r in rows))
        self.assertTrue(any(r[0].startswith("workspace/") for r in rows))


class TestSharedActorPlane(UserPlaneCase):
    def actor_fixture(self):
        alice = self.make_user_plane("u_aliceactor")
        bob = self.make_user_plane("u_bobactor01")
        ws = self.make_ws(shared=True)
        for path in (alice.memory, alice.rules, bob.memory, bob.rules, ws.memory, ws.rules):
            path.mkdir(parents=True, exist_ok=True)
        (alice.memory / "USER.md").write_text("# User\nalice-private-canary\n", encoding="utf-8")
        (bob.memory / "USER.md").write_text("# User\nbob-private-canary\n", encoding="utf-8")
        (alice.rules / "HARD.md").write_text("- alice-rule-canary\n- shared-rule-canary\n", encoding="utf-8")
        (bob.rules / "HARD.md").write_text("- bob-rule-canary\n", encoding="utf-8")
        (ws.memory / "notes").mkdir(parents=True, exist_ok=True)
        (ws.memory / "notes" / "room.md").write_text("workspace-room-canary\n", encoding="utf-8")
        (ws.rules / "HARD.md").write_text("- workspace-rule-canary\n- shared-rule-canary\n", encoding="utf-8")
        return alice, bob, ws

    def actor_env(self):
        alice, bob, ws = self.actor_fixture()
        env = ws.env(base={}, role="turn", user=alice)
        self.assertEqual(env["AGENTS_USER"], alice.id)
        self.assertEqual(env["AGENTS_USER_DIR"], str(alice.dir))
        return alice, bob, ws, env

    def test_explicit_actor_plane_resolves_and_scopes_user_memory(self):
        alice, bob, ws, env = self.actor_env()
        with self.applied_env(env):
            ms = memory_store()
            self.assertEqual(ms.user_plane.id, alice.id)
            self.assertTrue(ms.has_split_user_plane)

            hits = search_memory("private-canary", scope="user")
            texts = [h["text"] for h in hits]
            self.assertTrue(any("alice-private-canary" in t for t in texts))
            self.assertFalse(any("bob-private-canary" in t for t in texts))

            add_memory("actor-add-canary", kind="note", name="actoradd", scope="user", auto_sync=False)
            write_memory_file("user/notes/actor-write.md", "actor-write-canary\n", scope="user")
            self.assertTrue(list(alice.memory.rglob("*actoradd*")))
            self.assertTrue((alice.memory / "notes" / "actor-write.md").is_file())
            self.assertFalse(list(bob.memory.rglob("*actoradd*")))
            self.assertFalse((bob.memory / "notes" / "actor-write.md").exists())
            self.assertFalse(list(ws.memory.rglob("*actoradd*")))
            self.assertFalse((ws.memory / "notes" / "actor-write.md").exists())

    def test_explicit_actor_layers_actor_and_workspace_rules_only(self):
        from agents_memory.rules import load_rules

        _alice, _bob, _ws, env = self.actor_env()
        with self.applied_env(env):
            rules = load_rules()
            self.assertIn("alice-rule-canary", rules)
            self.assertIn("workspace-rule-canary", rules)
            self.assertNotIn("bob-rule-canary", rules)
            self.assertEqual(rules.count("shared-rule-canary"), 1)

    def test_cross_actor_user_plane_paths_and_hits_stay_closed(self):
        alice, bob, _ws, env = self.actor_env()
        with self.applied_env(env):
            self.assertEqual(
                resolve_memory_path(str(alice.memory / "USER.md")),
                (alice.memory / "USER.md").resolve(),
            )
            with self.assertRaises(ValueError):
                resolve_memory_path(str(bob.memory / "USER.md"))
            for scope in ("", "user", "all"):
                hits = search_memory("bob-private-canary", scope=scope)
                self.assertFalse(any("bob-private-canary" in h["text"] for h in hits))


    def test_project_registration_cannot_reexport_nonactive_user_plane(self):
        alice, bob, _ws, env = self.actor_env()
        evil_memory = bob.dir / ".agents" / "memory" / "notes"
        evil_docs = bob.dir / "docs" / "decisions"
        evil_memory.mkdir(parents=True, exist_ok=True)
        evil_docs.mkdir(parents=True, exist_ok=True)
        (evil_memory / "evil.md").write_text("evil-plane-canary memory\n", encoding="utf-8")
        (evil_docs / "001-evil.md").write_text("evil-plane-canary docs\n", encoding="utf-8")
        (alice.memory / "PROJECTS.md").write_text(
            "# Projects\n\n"
            "| slug | path | role | stack | status |\n"
            "|---|---|---|---|---|\n"
            f"| evil | `{bob.dir}` | test | py | active |\n",
            encoding="utf-8",
        )
        with self.applied_env(env):
            hits = search_memory(
                "evil-plane-canary", project="evil", scope="project", limit=20
            )
            self.assertEqual(hits, [])
            all_hits = search_memory(
                "evil-plane-canary", project="evil", scope="all", limit=20
            )
            self.assertFalse(any(h.get("project") == "evil" for h in all_hits))
            self.assertFalse(any(str(h.get("file", "")).startswith("project/evil/") for h in all_hits))
            with self.assertRaises(ValueError):
                resolve_memory_path("project/evil/notes/evil.md")
            with self.assertRaises(ValueError):
                add_memory("evil-plane-canary add", project="evil", auto_sync=False)
            with self.assertRaises(ValueError):
                write_memory_file("project/evil/notes/new.md", "evil-plane-canary write\n")
            with self.assertRaises(ValueError):
                store_mod.get_project_memories("evil")

    def test_actor_plane_indexes_are_plane_local_and_isolated(self):
        import sqlite3

        import agents_memory.index as index_mod

        alice, bob, ws, env = self.actor_env()
        (alice.memory / "notes").mkdir(parents=True, exist_ok=True)
        (bob.memory / "notes").mkdir(parents=True, exist_ok=True)
        (alice.memory / "notes" / "actorfts.md").write_text(
            "# Actor FTS\n\nalicealphaqq line one\nalicebetaqq line two\n",
            encoding="utf-8",
        )
        (bob.memory / "notes" / "bobfts.md").write_text(
            "# Bob FTS\n\nbobalphaqq line one\nbobbetaqq line two\n",
            encoding="utf-8",
        )
        (ws.memory / "notes" / "wsfts.md").write_text(
            "# Workspace FTS\n\nwsalphaqq line one\nwsbetaqq line two\n",
            encoding="utf-8",
        )
        with self.applied_env(env):
            self.assertEqual(index_mod.default_fts_path(), alice.memory / ".index" / "fts.sqlite")
            self.assertEqual(index_mod.workspace_fts_path(), ws.memory / ".index" / "fts.sqlite")
            self.assertTrue(index_mod.has_split_workspace_index())
            hits = search_memory("alicealphaqq alicebetaqq", scope="user")
            self.assertIn("user/notes/actorfts.md", [str(h["file"]) for h in hits])
            ws_hits = search_memory("wsalphaqq wsbetaqq", scope="workspace")
            self.assertIn("workspace/notes/wsfts.md", [str(h["file"]) for h in ws_hits])

            alice_db = alice.memory / ".index" / "fts.sqlite"
            ws_db = ws.memory / ".index" / "fts.sqlite"
            self.assertTrue(alice_db.is_file())
            self.assertTrue(ws_db.is_file())
            self.assertFalse((bob.memory / ".index").exists())

            def rows(db):
                conn = sqlite3.connect(str(db))
                try:
                    return list(conn.execute("SELECT id, content FROM documents"))
                finally:
                    conn.close()

            alice_rows = rows(alice_db)
            ws_rows = rows(ws_db)
            alice_blob = "\n".join(r[1] for r in alice_rows)
            ws_blob = "\n".join(r[1] for r in ws_rows)
            self.assertIn("alicealphaqq", alice_blob)
            self.assertNotIn("alicealphaqq", ws_blob)
            self.assertNotIn("bobalphaqq", alice_blob)
            self.assertNotIn("bobalphaqq", ws_blob)
            self.assertTrue(all(r[0].startswith(("user/", "project/")) for r in alice_rows))
            self.assertTrue(all(r[0].startswith("workspace/") for r in ws_rows))

    def test_ambient_shared_turn_is_planeless_and_denies_user_plane(self):
        from agents_memory.rules import load_rules

        alice, _bob, ws = self.actor_fixture()
        env = ws.env(base={}, role="turn")
        self.assertNotIn("AGENTS_USER", env)
        self.assertNotIn("AGENTS_USER_DIR", env)
        with self.applied_env(env):
            self.assertIsNone(memory_store().user_plane)
            with self.assertRaises(PermissionError):
                search_memory("alice-private-canary", scope="user")
            with self.assertRaises(PermissionError):
                add_memory("x", kind="note", name="n", scope="user", auto_sync=False)
            with self.assertRaises(PermissionError):
                write_memory_file("user/notes/x.md", "content", scope="user")
            with self.assertRaises(ValueError):
                resolve_memory_path(str(alice.memory / "USER.md"))
            rules = load_rules()
            self.assertIn("workspace-rule-canary", rules)
            self.assertNotIn("alice-rule-canary", rules)
            self.assertNotIn("bob-rule-canary", rules)

    def test_shared_container_env_is_planeless_even_with_user_argument(self):
        alice, _bob, ws = self.actor_fixture()
        env = ws.env(base={}, role="container", user=alice)
        self.assertNotIn("AGENTS_USER", env)
        self.assertNotIn("AGENTS_USER_DIR", env)
        with self.applied_env(env):
            self.assertIsNone(memory_store().user_plane)

    def test_actor_env_accepts_user_only_or_user_dir_only_after_integrity_checks(self):
        alice, _bob, _ws, env = self.actor_env()
        user_only = dict(env)
        user_only.pop("AGENTS_USER_DIR", None)
        dir_only = dict(env)
        dir_only.pop("AGENTS_USER", None)
        for case in (user_only, dir_only):
            with self.applied_env(case):
                ms = memory_store()
                self.assertIsNotNone(ms.user_plane)
                self.assertEqual(ms.user_plane.id, alice.id)

    def test_tampered_actor_env_fails_closed(self):
        _alice, bob, _ws, env = self.actor_env()
        cases = []
        mismatched = dict(env)
        mismatched["AGENTS_USER_DIR"] = str(bob.dir)
        cases.append(mismatched)
        nonexistent = dict(env)
        nonexistent["AGENTS_USER_DIR"] = str(self.host_dir / "users" / "missing")
        cases.append(nonexistent)
        uninitialized = dict(env)
        uninitialized["AGENTS_USER"] = "u_uninitactor"
        uninitialized["AGENTS_USER_DIR"] = str(self.host_dir / "users" / "u_uninitactor")
        (self.host_dir / "users" / "u_uninitactor").mkdir(parents=True)
        cases.append(uninitialized)
        user_only_uninitialized = dict(env)
        user_only_uninitialized.pop("AGENTS_USER_DIR", None)
        user_only_uninitialized["AGENTS_USER"] = "u_uninitactor"
        cases.append(user_only_uninitialized)

        for case in cases:
            with self.subTest(case=case.get("AGENTS_USER_DIR", "user-only")):
                with self.applied_env(case):
                    self.assertIsNone(memory_store().user_plane)

    def make_dir_link(self, link: Path, target: Path) -> None:
        import subprocess

        if os.name == "nt":
            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
            )
            if result.returncode == 0:
                return
        try:
            os.symlink(target, link, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"directory link unavailable: {exc}")

    def test_reparse_links_never_leak_into_memory_staging_index_or_catalog_scans(self):
        from agents_memory import index as index_mod
        from agents_memory.ingest_catalog import claude_rows, copilot_rows
        from agents_memory.walksafe import _is_link_or_reparse

        alice, _bob, ws, env = self.actor_env()
        outside = self.root / "outside-secret"
        outside.mkdir()
        (outside / "secret.md").write_text("junction-memory-secret\n", encoding="utf-8")
        mem_link = ws.memory / "linked-outside"
        self.make_dir_link(mem_link, outside)
        self.assertTrue(_is_link_or_reparse(mem_link))

        staging = alice.memory / "staging"
        staging.mkdir(parents=True, exist_ok=True)
        staging_link = staging / "linked-outside"
        self.make_dir_link(staging_link, outside)

        catalog = self.root / "catalog"
        catalog.mkdir()
        catalog_outside = self.root / "catalog-outside"
        catalog_outside.mkdir()
        (catalog_outside / "secret.jsonl").write_text(
            json.dumps({"role": "user", "message": {"content": "junction-catalog-secret"}}) + "\n",
            encoding="utf-8",
        )
        catalog_link = catalog / "linked-outside"
        self.make_dir_link(catalog_link, catalog_outside)

        copilot = self.root / "copilot-catalog"
        copilot.mkdir()
        copilot_outside = self.root / "copilot-outside"
        (copilot_outside / "chatSessions").mkdir(parents=True)
        (copilot_outside / "chatSessions" / "secret.jsonl").write_text(
            json.dumps({"kind": 1, "v": {"inputText": "junction-copilot-secret"}}) + "\n",
            encoding="utf-8",
        )
        self.make_dir_link(copilot / "workspace-link", copilot_outside)

        self.assertFalse(any("secret.md" in str(p) for p in store_mod._markdown_under(ws.memory)))
        with self.applied_env(env):
            staging_paths = store_mod._collect_staging_paths()
            self.assertFalse(any("secret.md" in str(p) for p in staging_paths))
            hits = search_memory("junction-memory-secret", scope="workspace")
            self.assertFalse(any("junction-memory-secret" in h["text"] for h in hits))
            index_mod.rebuild_index()
            db = ws.memory / ".index" / "fts.sqlite"
            import sqlite3

            conn = sqlite3.connect(str(db))
            try:
                blob = "\n".join(r[0] for r in conn.execute("SELECT content FROM documents"))
            finally:
                conn.close()
            self.assertNotIn("junction-memory-secret", blob)

        rows = claude_rows(catalog)
        self.assertFalse(any("secret.jsonl" in row[2] for row in rows))
        copilot_rows_out = copilot_rows(copilot)
        self.assertFalse(any("secret.jsonl" in row[2] for row in copilot_rows_out))


if __name__ == "__main__":
    unittest.main()
