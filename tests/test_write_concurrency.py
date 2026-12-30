"""Cross-thread/process write-lock regression tests."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agents_memory import store


class WriteConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mem = self.root / "memory"
        self.mem.mkdir(parents=True)
        (self.mem / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
        self.patches = [
            patch.object(store, "USER_MEMORY", self.mem),
            patch.object(store, "PROJECTS_MD", self.mem / "PROJECTS.md"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_threads_do_not_lose_appended_bullets(self) -> None:
        def write_one(idx: int) -> None:
            store.add_memory(
                f"thread fact {idx:03d}",
                kind="entity",
                name="race",
                auto_sync=False,
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(write_one, range(40)))

        text = (self.mem / "entities" / "race.md").read_text(encoding="utf-8")
        missing = [i for i in range(40) if f"- thread fact {i:03d}" not in text]
        self.assertEqual(missing, [])
        self.assertEqual(sum(1 for line in text.splitlines() if line.startswith("- thread fact ")), 40)

    def test_processes_do_not_lose_appended_bullets(self) -> None:
        src = Path(__file__).resolve().parent.parent / "src"
        code = (
            "import sys;"
            f"sys.path.insert(0, {str(src)!r});"
            "from agents_memory.store import add_memory;"
            "tag=sys.argv[1];"
            "count=int(sys.argv[2]);"
            "[add_memory(f'process '+tag+' fact '+str(i).zfill(3), kind='entity', name='race', auto_sync=False) for i in range(count)]"
        )
        env = os.environ.copy()
        for key in list(env):
            if key.startswith("AGENTS_"):
                env.pop(key)
        env["AGENTS_HOST_DIR"] = str(self.root / "host")
        env["AGENTS_MEMORY_DIR"] = str(self.mem)
        env["AGENTS_USER"] = "__write_convergence_test_no_user__"
        env["PYTHONPATH"] = str(src)
        count = 12
        cmds = [
            [sys.executable, "-c", code, tag, str(count)]
            for tag in ("a", "b")
        ]
        procs = [
            subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for cmd in cmds
        ]
        failures = []
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            if proc.returncode:
                failures.append(f"rc={proc.returncode}\n{out}\n{err}")
        self.assertEqual(failures, [])

        text = (self.mem / "entities" / "race.md").read_text(encoding="utf-8")
        expected = {
            f"- process {tag} fact {i:03d}"
            for tag in ("a", "b")
            for i in range(count)
        }
        missing = [line for line in sorted(expected) if line not in text]
        self.assertEqual(missing, [])
        self.assertEqual(sum(1 for line in text.splitlines() if line.startswith("- process ")), count * 2)


if __name__ == "__main__":
    unittest.main()
