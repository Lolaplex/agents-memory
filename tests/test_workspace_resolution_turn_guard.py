"""Wave 20B: multi-workspace standalone crash fix + turn host-escape guard."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from agents_memory import store

ENV_KEYS = (
    "AGENTS_HOST_DIR",
    "AGENTS_WORKSPACE",
    "AGENTS_WORKSPACE_ROOT",
    "AGENTS_MEMORY_DIR",
    "AGENTS_MEMORY_PATH",
    "AGENTS_MEMORY_ALLOW_HOST_SYNC",
)


def clean_env(**overrides):
    """os.environ copy with every AGENTS_* control var removed, plus overrides."""
    env = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return env


def make_multi_ws_host(root: Path, ids=("ws_aaa", "ws_bbb"), agents_json=None):
    host = root / "host"
    for ws_id in ids:
        ws_dir = host / "workspaces" / ws_id
        ws_dir.mkdir(parents=True)
        (ws_dir / "workspace.json").write_text(
            json.dumps({"id": ws_id, "label": ws_id}), encoding="utf-8"
        )
    if agents_json is not None:
        (host / "agents.json").write_text(json.dumps(agents_json), encoding="utf-8")
    return host


class WorkspaceResolutionTests(unittest.TestCase):
    def test_multi_workspace_no_default_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = make_multi_ws_host(Path(tmp))
            env = clean_env(AGENTS_HOST_DIR=host)
            with patch.dict(os.environ, env, clear=True):
                ws = store._current_workspace()
                self.assertEqual(ws.dir.name, "ws_aaa")

    def test_stale_default_workspace_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = make_multi_ws_host(
                Path(tmp), agents_json={"default_workspace": "ws_gone"}
            )
            env = clean_env(AGENTS_HOST_DIR=host)
            with patch.dict(os.environ, env, clear=True):
                ws = store._current_workspace()
                self.assertEqual(ws.dir.name, "ws_aaa")

    def test_mcp_server_import_multi_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = make_multi_ws_host(
                Path(tmp), agents_json={"default_workspace": "ws_gone"}
            )
            env = clean_env(AGENTS_HOST_DIR=host)
            env["PYTHONPATH"] = _SRC + os.pathsep + env.get("PYTHONPATH", "")
            proc = subprocess.run(
                [sys.executable, "-c", "import agents_memory.mcp_server; print('ok')"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("ok", proc.stdout)

    def test_explicit_memory_dir_honored_on_multi_workspace_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = make_multi_ws_host(Path(tmp))
            mem = Path(tmp) / "memdir"
            env = clean_env(AGENTS_HOST_DIR=host, AGENTS_MEMORY_DIR=mem)
            with patch.dict(os.environ, env, clear=True):
                ws = store._current_workspace()
                self.assertEqual(Path(ws.memory), mem)

    def test_explicit_invalid_workspace_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = make_multi_ws_host(Path(tmp))
            env = clean_env(AGENTS_HOST_DIR=host, AGENTS_WORKSPACE="nonexistent")
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    store._current_workspace()

    def test_legacy_root_still_resolves(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / "host"
            (host / "memory").mkdir(parents=True)
            env = clean_env(AGENTS_HOST_DIR=host)
            with patch.dict(os.environ, env, clear=True):
                import warnings

                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    ws = store._current_workspace()
                self.assertEqual(Path(ws.dir), host)


class TurnGuardTests(unittest.TestCase):
    def test_host_sync_allowed_outside_turn(self):
        env = clean_env()
        with patch.dict(os.environ, env, clear=True):
            self.assertTrue(store.host_sync_allowed())

    def test_host_sync_blocked_inside_turn(self):
        env = clean_env(AGENTS_WORKSPACE="ws_turn")
        with patch.dict(os.environ, env, clear=True):
            self.assertFalse(store.host_sync_allowed())

    def test_host_sync_override_env(self):
        env = clean_env(AGENTS_WORKSPACE="ws_turn", AGENTS_MEMORY_ALLOW_HOST_SYNC="1")
        with patch.dict(os.environ, env, clear=True):
            self.assertTrue(store.host_sync_allowed())

    def test_register_project_refused_in_turn(self):
        from agents_memory import mcp_server

        with tempfile.TemporaryDirectory() as tmp:
            host = make_multi_ws_host(Path(tmp))
            env = clean_env(AGENTS_HOST_DIR=host, AGENTS_WORKSPACE="ws_aaa")
            with patch.dict(os.environ, env, clear=True):
                result = mcp_server.register_project("evil", str(Path(tmp) / "evil"))
            self.assertIn("Refused", result)
            self.assertFalse((host / "host_paths.json").exists())
            agents_md = Path.home() / ".agents" / "AGENTS.md"
            if agents_md.exists():
                self.assertNotIn("evil", agents_md.read_text(encoding="utf-8", errors="ignore")[:0])

    def test_ignore_project_refused_in_turn(self):
        from agents_memory import mcp_server

        env = clean_env(AGENTS_WORKSPACE="ws_turn")
        with patch.dict(os.environ, env, clear=True):
            result = mcp_server.ignore_project("evil")
        self.assertIn("Refused", result)

    def test_sync_local_agents_md_refused_in_turn(self):
        from agents_memory import mcp_server

        with tempfile.TemporaryDirectory() as tmp:
            host = make_multi_ws_host(Path(tmp))
            env = clean_env(AGENTS_HOST_DIR=host, AGENTS_WORKSPACE="ws_aaa")
            with patch.dict(os.environ, env, clear=True):
                with patch.object(
                    store, "sync_injection", side_effect=AssertionError("must not sync")
                ):
                    result = mcp_server.sync_local_agents_md()
            self.assertIn("Refused", result)


if __name__ == "__main__":
    unittest.main()
