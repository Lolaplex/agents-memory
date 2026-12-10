"""User-plane memory routing: solo/shared/standalone/unmigrated hosts."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from agents_memory import store as store_mod
from agents_memory.store import (
    add_memory,
    memory_store,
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

    def test_explicit_memory_dir_override_wins(self):
        self.make_user_plane()
        custom = self.root / "custom-mem"
        custom.mkdir()
        self.set_env(AGENTS_MEMORY_DIR=str(custom))
        ms = memory_store()
        self.assertIsNone(ms.user_plane)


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


class TestSoloTurnRouting(UserPlaneCase):
    def setup_solo(self):
        user = self.make_user_plane()
        ws = self.make_ws()
        (user.memory).mkdir(parents=True, exist_ok=True)
        (ws.memory).mkdir(parents=True, exist_ok=True)
        (user.memory / "USER.md").write_text("# User\nuser-plane-fact", encoding="utf-8")
        (ws.memory / "notes").mkdir(parents=True, exist_ok=True)
        (ws.memory / "notes" / "wsnote.md").write_text("workspace-fact", encoding="utf-8")
        self.set_env(AGENTS_WORKSPACE=ws.id)
        return user, ws

    def test_split_plane_properties(self):
        user, ws = self.setup_solo()
        ms = memory_store()
        self.assertTrue(ms.has_split_user_plane)
        self.assertEqual(ms.memory, user.memory)
        self.assertEqual(ms.workspace_memory, ws.memory)
        self.assertEqual(ms.user_memory, user.memory)

    def test_search_unions_workspace_and_user(self):
        user, ws = self.setup_solo()
        hits = search_memory("fact")
        files = [str(h["file"]) for h in hits]
        texts = [h["text"] for h in hits]
        self.assertTrue(any("user-plane-fact" in t for t in texts))
        self.assertTrue(any("workspace-fact" in t for t in texts))
        self.assertTrue(any(f.startswith("user/") for f in files))
        self.assertTrue(any(f.startswith("workspace/") for f in files))

    def test_search_scope_restrictions(self):
        user, ws = self.setup_solo()
        ws_only = search_memory("fact", scope="workspace")
        self.assertTrue(all("user-plane-fact" not in h["text"] for h in ws_only))
        self.assertTrue(any("workspace-fact" in h["text"] for h in ws_only))
        user_only = search_memory("fact", scope="user")
        self.assertTrue(any("user-plane-fact" in h["text"] for h in user_only))
        self.assertTrue(all("workspace-fact" not in h["text"] for h in user_only))
        with self.assertRaises(ValueError):
            search_memory("fact", scope="bogus")

    def test_scope_all_unions_all_planes(self):
        user, ws = self.setup_solo()
        hits = search_memory("fact", scope="all")
        texts = [h["text"] for h in hits]
        self.assertTrue(any("workspace-fact" in t for t in texts))
        self.assertTrue(any("user-plane-fact" in t for t in texts))

    def test_workspace_scope_never_pulls_user_fts_hits(self):
        user, ws = self.setup_solo()
        idx_dir = user.memory / ".index"
        idx_dir.mkdir(parents=True, exist_ok=True)
        (idx_dir / "fts.sqlite").write_bytes(b"")
        import agents_memory.index as index_mod

        calls: list = []

        def fake_hybrid(query, project="", limit=20, db_path=None):
            calls.append(query)
            return [{"id": "user/USER.md"}]

        # no module-attr patch: USER_MEMORY already resolves to the user
        # plane memory dynamically in split mode — patching it would
        # deliberately disable the plane (test/debug override semantics).
        with patch.object(index_mod, "search_hybrid", fake_hybrid):
            ws_hits = search_memory("fact", scope="workspace")
            self.assertTrue(all("user-plane-fact" not in h["text"] for h in ws_hits))
            self.assertEqual(calls, [], "FTS fill must be skipped for scope=workspace")
            proj_hits = search_memory("fact", scope="project")
            self.assertTrue(all("user-plane-fact" not in h["text"] for h in proj_hits))
            self.assertEqual(calls, [], "FTS fill must be skipped for scope=project")
            search_memory("fact", scope="user")
            self.assertTrue(calls, "FTS fill must run for scope=user")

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
        user, ws = self.setup_solo()
        ms = memory_store()
        self.assertEqual(ms.profile_md, user.memory / "profile.md")
        path = resolve_memory_path("user/profile.md")
        self.assertEqual(path, user.memory / "profile.md")
        path2 = resolve_memory_path("profile.md")
        self.assertEqual(path2, user.memory / "profile.md")

    def test_resolve_workspace_prefix(self):
        user, ws = self.setup_solo()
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
        user, ws = self.setup_shared()
        ms = memory_store()
        self.assertTrue(ms.is_shared_workspace)
        self.assertIsNone(ms.user_plane)
        self.assertFalse(ms.has_split_user_plane)

    def test_multi_member_is_shared(self):
        user, ws = self.setup_shared(via_members=True)
        ms = memory_store()
        self.assertTrue(ms.is_shared_workspace)
        self.assertIsNone(ms.user_plane)

    def test_default_search_never_returns_user_hits(self):
        user, ws = self.setup_shared()
        hits = search_memory("fact")
        texts = [h["text"] for h in hits]
        self.assertTrue(any("shared-ws-fact" in t for t in texts))
        self.assertFalse(any("secret-user-fact" in t for t in texts))

    def test_search_user_scope_raises(self):
        user, ws = self.setup_shared()
        with self.assertRaises(PermissionError):
            search_memory("fact", scope="user")

    def test_add_memory_user_scope_raises(self):
        user, ws = self.setup_shared()
        with self.assertRaises(PermissionError):
            add_memory("x", kind="note", name="n", scope="user", auto_sync=False)

    def test_write_memory_file_user_scope_raises(self):
        user, ws = self.setup_shared()
        with self.assertRaises(PermissionError):
            write_memory_file("user/notes/x.md", "content", scope="user")

    def test_resolve_rejects_user_plane_absolute(self):
        user, ws = self.setup_shared()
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


if __name__ == "__main__":
    unittest.main()
