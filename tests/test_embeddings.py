"""Optional dense embedding lane tests (klanker#342)."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from agents_memory import embeddings, index


def _vec(text: str) -> list[float]:
    t = text.lower()
    if any(x in t for x in ("vehicle", "automobile", "engine", "breakdown", "failure")):
        return [1.0, 0.0, 0.0]
    return [0.0, 1.0, 0.0]


class _EmbedHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        rows = [
            {"index": i, "embedding": _vec(text)}
            for i, text in enumerate(payload.get("input") or [])
        ]
        body = json.dumps({"data": rows}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class EmbeddingLaneTests(unittest.TestCase):
    def test_non_loopback_refused_without_explicit_allow(self):
        with self.assertRaises(PermissionError):
            embeddings.validate_url("https://embeddings.example.com/v1/embeddings")
        with patch.dict(os.environ, {"AGENTS_MEMORY_EMBED_ALLOW_REMOTE": "1"}):
            embeddings.validate_url("https://embeddings.example.com/v1/embeddings")

    def test_semantic_true_fails_loud_when_provider_off(self):
        with patch.dict(os.environ, {"AGENTS_MEMORY_EMBED_PROVIDER": "off"}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "semantic=True"):
                index.search_hybrid("anything", semantic=True)

    def test_cache_hit_and_invalidation_on_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / ".index" / "embeddings.sqlite"
            rows = [("user/notes/a.md", "A", "", "automobile failure", 10.0, "", "")]
            calls = []

            def fake_embed(texts):
                calls.append(list(texts))
                return [_vec(t) for t in texts]

            first = embeddings.rank_documents("vehicle breakdown", rows, cache, embedder=fake_embed)
            second = embeddings.rank_documents("vehicle breakdown", rows, cache, embedder=fake_embed)
            self.assertEqual(first[0][0], "user/notes/a.md")
            self.assertEqual(second[0][0], "user/notes/a.md")
            self.assertEqual(len(calls), 3)  # one query embedding per rank call + one document batch
            touched = [("user/notes/a.md", "A", "", "automobile failure", 10.5, "", "")]
            embeddings.rank_documents("vehicle breakdown", touched, cache, embedder=fake_embed)
            self.assertEqual(len(calls), 4)
            edited = [("user/notes/a.md", "A", "", "automobile failure updated", 11.0, "", "")]
            embeddings.rank_documents("vehicle breakdown", edited, cache, embedder=fake_embed)
            self.assertEqual(len(calls), 6)  # query + changed document batch
            conn = sqlite3.connect(str(cache))
            try:
                row = conn.execute("SELECT dim, length(vec) FROM vectors WHERE id=?", ("user/notes/a.md",)).fetchone()
            finally:
                conn.close()
            self.assertEqual(row, (3, 12))

    def test_live_http_lane_boosts_paraphrase_and_stays_plane_local(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _EmbedHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/v1/embeddings"
            with tempfile.TemporaryDirectory() as tmp:
                host = Path(tmp) / "host"
                mem = host / "users" / "u_test" / "memory"
                notes = mem / "notes"
                notes.mkdir(parents=True, exist_ok=True)
                (mem / "PROJECTS.md").write_text("# Projects\n", encoding="utf-8")
                (notes / "car.md").write_text(
                    "# Car\n\n- Automobile engine failure requires roadside inspection.\n",
                    encoding="utf-8",
                )
                (notes / "coffee.md").write_text(
                    "# Coffee\n\n- Espresso roasting uses steady heat.\n",
                    encoding="utf-8",
                )
                env = {
                    "AGENTS_HOST_DIR": str(host),
                    "AGENTS_WORKSPACE": "",
                    "AGENTS_USER": "u_test",
                    "AGENTS_USER_DIR": str(host / "users" / "u_test"),
                    "AGENTS_MEMORY_PATH": str(mem),
                    "AGENTS_MEMORY_EMBED_PROVIDER": "local-http",
                    "AGENTS_MEMORY_EMBED_URL": url,
                    "AGENTS_MEMORY_EMBED_MODEL": "mock-embed",
                }
                with patch.dict(os.environ, env, clear=False):
                    hits = index.search_hybrid("vehicle breakdown", limit=5)
                self.assertTrue(hits)
                self.assertEqual(hits[0]["id"], "user/notes/car.md")
                self.assertTrue((mem / ".index" / "embeddings.sqlite").is_file())
                self.assertFalse((Path(tmp) / "embeddings.sqlite").exists())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
