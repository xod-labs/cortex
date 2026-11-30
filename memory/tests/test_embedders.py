"""The embedders of ADR-016 §3.6.

The OpenAI-compatible embedder runs against a fake endpoint, on the loopback. fastembed's models
run only when `CORTEX_MEMORY_TEST_MODELS` is set — they download hundreds of megabytes — as the
`memory-bench` workflow does; their window's contract is checked then.
"""

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "memory"))
sys.path.insert(0, str(ROOT / "core"))

from cortex_core.vectors import Embedder                                  # noqa: E402
from cortex_memory.chunking import chunk_section                          # noqa: E402
from cortex_memory.embedders import (MODELS, EmbedderError,               # noqa: E402
                                     OpenAICompatibleEmbedder)


class _Endpoint(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append((self.path, self.headers.get("Authorization"), body))
        if body["model"] == "missing":
            self.send_response(404)
            self.end_headers()
            return
        data = [{"index": i, "embedding": [float(len(t)), 1.0, 0.5]} for i, t in enumerate(body["input"])]
        payload = json.dumps({"data": list(reversed(data))}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class OpenAICompatibleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Endpoint)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Endpoint.seen = []
        os.environ["CORTEX_TEST_EMBEDDER_KEY"] = "sk-test"

    def make(self, **kwargs):
        return OpenAICompatibleEmbedder(self.url, kwargs.pop("model", "m"), key_env="CORTEX_TEST_EMBEDDER_KEY", **kwargs)

    def test_it_is_an_embedder_and_posts_to_v1_embeddings(self):
        embedder = self.make(window=256, batch=2)
        vectors = embedder.embed_documents(["a", "bb", "ccc"])
        self.assertEqual([v[0] for v in vectors], [1.0, 2.0, 3.0], "vectors come back in the inputs' order")
        self.assertEqual([path for path, _, _ in _Endpoint.seen], ["/v1/embeddings", "/v1/embeddings"])
        self.assertEqual(_Endpoint.seen[0][1], "Bearer sk-test")
        self.assertEqual(embedder.dimension, 3)
        self.assertTrue(embedder.model_id.startswith("openai-compatible:127.0.0.1:"))
        self.assertTrue(embedder.model_id.endswith("/m@256"))
        # Last: before Python 3.12, isinstance reads every member, `dimension` too, which asks.
        self.assertIsInstance(embedder, Embedder)

    def test_four_characters_a_token_and_a_quarter_spare(self):
        embedder = self.make(window=128)
        self.assertEqual(embedder.count("x" * 9), 3)
        self.assertEqual(embedder.reserved, 32)
        text = " ".join(f"word{i}" for i in range(400))
        for heading in ((), ("A heading", "below it")):
            for chunk in chunk_section(embedder, heading, text):
                self.assertLessEqual(embedder.count(chunk.embedded), embedder.window - embedder.reserved)

    def test_split_overlaps_and_cuts_a_long_word(self):
        embedder = self.make(window=128)
        pieces = embedder.split(" ".join(f"w{i:03d}" for i in range(100)), budget=20, overlap=5)
        self.assertGreater(len(pieces), 1)
        self.assertTrue(all(len(p) <= 80 for p in pieces))
        self.assertEqual(pieces[0].split()[-1] in pieces[1].split(), True, "two pieces share their edge")
        self.assertTrue(all(len(p) <= 8 for p in embedder.split("x" * 30, budget=2, overlap=0)))

    def test_a_missing_key_or_a_refusal_is_said(self):
        os.environ.pop("CORTEX_TEST_EMBEDDER_KEY")
        with self.assertRaises(EmbedderError):
            self.make()
        os.environ["CORTEX_TEST_EMBEDDER_KEY"] = "sk-test"
        with self.assertRaises(EmbedderError):
            self.make(model="missing").embed_query("x")
        with self.assertRaises(EmbedderError):
            OpenAICompatibleEmbedder("ftp://host", "m")


@unittest.skipUnless(os.environ.get("CORTEX_MEMORY_TEST_MODELS"), "set CORTEX_MEMORY_TEST_MODELS to run the models")
class FastEmbedWindowTest(unittest.TestCase):
    """Every chunk of each model, as the model reads it — special tokens included — holds in its
    window, and ``count`` leaves the special tokens out."""

    def test_every_chunk_holds_in_the_window(self):
        from cortex_memory.embedders import FastEmbedDense
        cache = os.environ.get("CORTEX_MEMORY_MODELS")
        text = " ".join(f"Le mot{i}, et encore; du texte — {i} words." for i in range(300))
        for name, spec in sorted(MODELS.items()):
            for window in sorted({spec.trained, spec.limit}):
                with self.subTest(model=name, window=window):
                    embedder = FastEmbedDense(name, window=window, cache_dir=cache)
                    self.assertEqual(embedder.count(""), 0)
                    for chunk in chunk_section(embedder, ("Une section", "et sa sous-section"), text):  # english-check:ignore — French text, on purpose
                        read = embedder._counter.encode(spec.passage_prefix + chunk.embedded).ids
                        self.assertLessEqual(len(read), window)


if __name__ == "__main__":
    unittest.main()
