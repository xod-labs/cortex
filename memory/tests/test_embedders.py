"""The embedders of ADR-016 §3.6.

The OpenAI-compatible embedder runs against a fake endpoint, on the loopback. fastembed's models
run only when `CORTEX_MEMORY_TEST_MODELS` is set — they download hundreds of megabytes — as the
`memory-bench` workflow does; their window's contract is checked then.
"""

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "memory"))
sys.path.insert(0, str(ROOT / "core"))

from cortex_core.vectors import Embedder                                  # noqa: E402
from cortex_memory.chunking import chunk_section                          # noqa: E402
from cortex_memory import embedders as module                             # noqa: E402
from cortex_memory.embedders import (MODELS, EmbedderError,               # noqa: E402
                                     OpenAICompatibleEmbedder)
from cortex_memory.worker import build                                    # noqa: E402
from cortex_memory.settings import DEFAULT_MODEL, SettingsError, load, model_of     # noqa: E402
from cortex_memory.transport import here                                  # noqa: E402


class _Endpoint(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *args):
        pass

    def do_GET(self):                             # where a redirect followed lands
        type(self).seen.append((self.path, self.headers.get("Authorization"), None))
        payload = b'{"data": [{"index": 0, "embedding": [1.0]}]}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def refusal(self, body):
        """The status a model of this name answers with, or None."""
        texts, model = body["input"], body["model"]
        if model == "missing":
            return 404
        if model == "bad":
            return 400
        if model == "echo":
            return 401
        if model == "four-at-most" and len(texts) > 4:
            return 413
        if model == "short-texts" and any(len(t) > 300 for t in texts):
            return 400
        if model == "busy-once" and len(type(self).seen) == 1:
            return 429
        if model == "busy":
            return 503
        if model == "slow":
            time.sleep(0.12 * len(texts))
        return None

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append((self.path, self.headers.get("Authorization"), body))
        status = self.refusal(body)
        if status:
            said = b'{"error":\n  "refused on purpose"}'
            if status == 401:
                said = f"no such key: {self.headers['Authorization']}\n{'word ' * 100}".encode()
            self.send_response(status)
            if status == 429:
                self.send_header("Retry-After", "0")
            self.send_header("Content-Length", str(len(said)))
            self.end_headers()
            self.wfile.write(said)
            return
        if body["model"] == "garbage":
            self.wfile.write(b"no status line\r\n\r\n")
            self.close_connection = True
            return
        if body["model"] == "cut":
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"{")
            self.close_connection = True
            return
        if body["model"] == "cut refusal":
            self.send_response(500)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"no size\r\n")
            self.close_connection = True
            return
        if body["model"] == "moved":
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.server.server_address[1]}/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = [{"index": i, "embedding": [float(len(t)), 1.0, 0.5]} for i, t in enumerate(body["input"])]
        payload = json.dumps({"data": list(reversed(data))}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except OSError:                          # the client gave up: the slow model's tests
            pass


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
        self.addCleanup(os.environ.pop, "CORTEX_TEST_EMBEDDER_KEY", None)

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

    def test_it_estimates_words_digits_and_signs_and_keeps_a_quarter_spare(self):
        embedder = self.make(window=128)
        self.assertEqual(embedder.count("x" * 11), 3)
        self.assertEqual(embedder.count("a 2026-12 b_c"), 11, "a letter run, a digit, a sign: one each")
        self.assertEqual(embedder.count("\u8a18\u61b6"), 2, "an ideograph is a token")
        self.assertEqual(embedder.reserved, 32)
        text = " ".join(f"word{i} --flag=`{i}`" for i in range(400))
        for heading in ((), ("A heading", "below it")):
            for chunk in chunk_section(embedder, heading, text):
                self.assertLessEqual(embedder.count(chunk.embedded), embedder.window - embedder.reserved)

    def test_each_kind_of_text_has_its_prefix(self):
        embedder = self.make(query_prefix="query: ", document_prefix="passage: ")
        embedder.embed_documents(["a", "b"])
        embedder.embed_query("c")
        self.assertEqual([body["input"] for _, _, body in _Endpoint.seen], [["passage: a", "passage: b"], ["query: c"]])
        bare = self.make()
        self.assertEqual(embedder.reserved, bare.reserved + embedder.count("passage: "))
        self.assertNotEqual(embedder.model_id, bare.model_id, "the documents' prefix changes the vectors stored")
        self.assertEqual(self.make(query_prefix="query: ").model_id, bare.model_id)
        with self.assertRaises(EmbedderError):
            self.make(window=16, document_prefix="a prefix as long as the window " * 3)

    def test_requests_grow_while_the_endpoint_is_fast(self):
        self.make().embed_documents([str(i) for i in range(150)])
        self.assertEqual([len(body["input"]) for _, _, body in _Endpoint.seen], [8, 16, 32, 64, 30])
        _Endpoint.seen = []
        embedder = self.make(batch=10)
        embedder.embed_documents(["x"] * 3)                       # says nothing of a full request's time
        embedder.embed_documents(["x"] * 30)
        self.assertEqual([len(body["input"]) for _, _, body in _Endpoint.seen], [3, 8, 10, 10, 2])

    def test_requests_shrink_before_they_time_out(self):
        embedder = self.make(timeout=6.0)
        with mock.patch.object(module, "time", mock.Mock(monotonic=mock.Mock(side_effect=[0.0, 2.5, 3.0, 4.0]))):
            embedder.embed_documents(["x"] * 12)
        self.assertEqual([len(body["input"]) for _, _, body in _Endpoint.seen], [8, 4])
        self.assertEqual(embedder._size, 4, "neither slow nor fast: kept")
        with self.assertRaisesRegex(EmbedderError, "timeout is a positive number"):
            self.make(timeout=0)

    def test_a_slow_endpoint_is_sent_less(self):
        embedder = self.make(model="slow", timeout=0.6)
        vectors = embedder.embed_documents(["x" * i for i in range(1, 13)])
        self.assertEqual([v[0] for v in vectors], [float(i) for i in range(1, 13)], "every text once, in order")
        sizes = [len(body["input"]) for _, _, body in _Endpoint.seen]
        self.assertEqual(sizes[0], 8)
        self.assertLess(max(sizes[1:]), 8)
        with self.assertRaisesRegex(EmbedderError, "CORTEX_MEMORY_EMBEDDER_TIMEOUT"):
            self.make(model="slow", timeout=0.05).embed_query("x")

    def test_a_request_too_large_is_sent_in_parts(self):
        vectors = self.make(model="four-at-most").embed_documents(["x" * i for i in range(1, 12)])
        self.assertEqual([v[0] for v in vectors], [float(i) for i in range(1, 12)])

    def test_a_text_too_long_is_cut_and_the_log_says_so(self):
        with self.assertLogs(module.log, "WARNING") as logs:
            vectors = self.make(model="short-texts").embed_documents(["short", "word " * 100])
        self.assertEqual(vectors[0][0], 5.0)
        self.assertLessEqual(vectors[1][0], 300)
        self.assertIn("of its 500 characters", logs.output[-1])

    def test_a_refusal_that_no_cut_helps_ends_with_what_the_endpoint_said(self):
        with self.assertRaisesRegex(EmbedderError, "answered 400 .*refused on purpose"):
            self.make(model="bad").embed_query("dimension")
        self.assertEqual(len(_Endpoint.seen), 1)

    def test_a_busy_endpoint_is_asked_again(self):
        self.assertEqual(self.make(model="busy-once").embed_query("abc")[0], 3.0)
        self.assertEqual(len(_Endpoint.seen), 2)
        _Endpoint.seen = []
        with mock.patch.object(module.time, "sleep") as sleep, self.assertRaisesRegex(EmbedderError, "503"):
            self.make(model="busy").embed_query("abc")
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.0, 2.0, 4.0])
        self.assertEqual(module._wait("3600", 1), 60.0, "never longer than a minute")

    def test_the_settings_reach_it(self):
        embedder, _ = build(model_of(load({
            "CORTEX_MEMORY_HOME": "/nowhere", "CORTEX_MEMORY_SPARSE": "off",
            "CORTEX_MEMORY_EMBEDDER": "openai-compatible", "CORTEX_MEMORY_EMBEDDER_URL": self.url,
            "CORTEX_MEMORY_EMBEDDER_MODEL": "m", "CORTEX_MEMORY_EMBEDDER_TIMEOUT": "5",
            "CORTEX_MEMORY_EMBEDDER_QUERY_PREFIX": "query: ", "CORTEX_MEMORY_EMBEDDER_DOCUMENT_PREFIX": "passage: "})), "off", "/nowhere")
        embedder.embed_documents(["a"])
        embedder.embed_query("b")
        self.assertEqual([body["input"] for _, _, body in _Endpoint.seen], [["passage: a"], ["query: b"]])
        self.assertEqual(embedder._timeout, 5.0)
        for wrong in ("0", "-1", "soon", "nan", "inf"):
            with self.subTest(timeout=wrong), self.assertRaises(SettingsError):
                load({"CORTEX_MEMORY_EMBEDDER_TIMEOUT": wrong})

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

    def test_an_answer_that_is_no_http_is_an_embedder_error(self):
        for model in ("garbage", "cut", "cut refusal"):
            with self.subTest(model=model), self.assertRaises(EmbedderError):
                self.make(model=model).embed_query("x")

    def test_a_redirect_is_not_followed(self):
        with self.assertRaises(EmbedderError) as refused:
            self.make(model="moved").embed_query("x")
        self.assertIn("302", str(refused.exception))
        self.assertEqual([path for path, _, _ in _Endpoint.seen], ["/v1/embeddings"], "the key went to one place")

    def test_a_proxy_never_stands_before_an_endpoint_of_this_machine(self):
        proxied = {"http_proxy": self.url, "no_proxy": "", "NO_PROXY": ""}
        with mock.patch.dict(os.environ, proxied):
            self.make().embed_query("x")
            OpenAICompatibleEmbedder("http://embed.example.test", "m").embed_query("x")
        self.assertEqual([path for path, _, _ in _Endpoint.seen],
                         ["/v1/embeddings", "http://embed.example.test/v1/embeddings"])

    def test_this_machine_is_known_however_it_is_written(self):
        for host in ("127.0.0.1", "127.0.0.2", "127.1", "2130706433", "localhost", "LOCALHOST", "localhost.", "[::1]",
                     "0.0.0.0", "[::]", "qdrant.localhost"):
            self.assertTrue(here(f"http://{host}:6333"), host)
        for host in ("10.0.0.1", "example.test", "localhost.example.test", "notlocalhost", "[2001:db8::1]"):
            self.assertFalse(here(f"http://{host}:6333"), host)

    def test_no_error_shows_the_key(self):
        os.environ["CORTEX_TEST_EMBEDDER_KEY"] = "sk-SECRET\n"                   # as `echo` leaves it in a file
        self.make().embed_query("x")
        self.assertEqual(_Endpoint.seen[-1][1], "Bearer sk-SECRET")
        for key in ("sk-SECRET\nsecond line", "sk-SECRET\u2019"):
            os.environ["CORTEX_TEST_EMBEDDER_KEY"] = key
            with self.subTest(key=key), self.assertRaises(EmbedderError) as refused:
                self.make().embed_query("x")
            self.assertIn("$CORTEX_TEST_EMBEDDER_KEY", str(refused.exception))
            self.assertNotIn("SECRET", str(refused.exception))
        # Whatever the library says of a request it could not send stays out of the error.
        os.environ["CORTEX_TEST_EMBEDDER_KEY"] = "sk-SECRET"
        said = ValueError("Invalid header value b'Bearer sk-SECRET'")
        for error in (said, urllib.error.URLError(said), urllib.error.URLError("sk-SECRET")):
            with self.subTest(error=error), self.assertRaises(EmbedderError) as failed, \
                    mock.patch("urllib.request.OpenerDirector.open", side_effect=error):
                self.make().embed_query("x")
            self.assertNotIn("SECRET", str(failed.exception))
        with self.assertRaises(EmbedderError) as unreachable:
            OpenAICompatibleEmbedder("http://127.0.0.1:9", "m", key_env="CORTEX_TEST_EMBEDDER_KEY").embed_query("x")
        self.assertIn("refused", str(unreachable.exception), "why it failed is still said")

    def test_what_the_endpoint_says_is_cut_and_never_the_key(self):
        os.environ["CORTEX_TEST_EMBEDDER_KEY"] = "sk-SECRET"
        with self.assertRaises(EmbedderError) as refused:
            self.make(model="echo").embed_query("x")
        said = str(refused.exception)
        self.assertIn("401 (no such key: Bearer … word word", said)
        self.assertNotIn("SECRET", said)
        self.assertLess(len(said), 400)

    def test_an_endpoint_that_cannot_be_reached_is_not_said_slow(self):
        for reason in (TimeoutError("timed out"), socket.timeout("timed out")):
            with mock.patch("urllib.request.OpenerDirector.open", side_effect=urllib.error.URLError(reason)) as asked, \
                    self.assertRaisesRegex(EmbedderError, "could not be reached in 60 s: check its URL"):
                self.make().embed_documents(["a"] * 20)
            self.assertEqual(asked.call_count, 1)

    def test_a_url_holding_a_secret_is_refused_and_not_shown(self):
        for url in ("http://user:SECRET@host", "https://host/v1?key=SECRET", "htp://user:SECRET@host"):
            with self.subTest(url=url), self.assertRaises(EmbedderError) as refused:
                OpenAICompatibleEmbedder(url, "m")
            self.assertNotIn("SECRET", str(refused.exception))


class PinnedModelTest(unittest.TestCase):
    """A model outside fastembed's list: one commit of its repository, in a folder of its own."""

    def test_the_default_is_pinned_and_every_pinned_model_is_whole(self):
        self.assertTrue(MODELS[DEFAULT_MODEL].repo)
        for name, spec in MODELS.items():
            if spec.repo:
                with self.subTest(model=name):
                    self.assertRegex(spec.revision, "^[0-9a-f]{40}$")
                    self.assertTrue(spec.files and spec.dimension and spec.pooling in ("CLS", "MEAN"))

    def test_a_pinned_model_is_named_to_fastembed_as_its_card_says(self):
        for name, pooling in ((DEFAULT_MODEL, "CLS"), ("MongoDB/voyage-4-nano", "MEAN")):
            spec, fastembed, described = MODELS[name], mock.Mock(), mock.Mock(PoolingType={"CLS": "CLS", "MEAN": "MEAN"})
            fastembed.TextEmbedding.list_supported_models.return_value = [{"model": "another"}]
            with self.subTest(model=name), mock.patch.dict(sys.modules, {
                    "fastembed": fastembed, "fastembed.common": mock.Mock(), "fastembed.common.model_description": described}):
                named = module._register(spec)
                given = fastembed.TextEmbedding.add_custom_model.call_args.kwargs
                self.assertEqual((given["model"], given["pooling"], given["normalization"], given["dim"]),
                                 (named, pooling, True, spec.dimension))
                self.assertEqual((given["model_file"], *given["additional_files"]), spec.files)
                fastembed.TextEmbedding.list_supported_models.return_value = [{"model": named.upper()}]
                module._register(spec)
                self.assertEqual(fastembed.TextEmbedding.add_custom_model.call_count, 1, "once a process")

    def test_a_model_fastembed_has_already_is_run_as_it_is_described_here(self):
        fastembed, tokenizers = mock.MagicMock(), mock.MagicMock()
        fastembed.TextEmbedding.return_value.embed.return_value = [[1.0, 0.0]]
        fastembed.TextEmbedding.list_supported_models.return_value = [{"model": "a/b"}]
        described = mock.Mock(PoolingType={"CLS": "CLS", "MEAN": "MEAN"})
        for pooling, file in (("CLS", "onnx/model.onnx"), ("MEAN", "onnx/model.onnx"), ("MEAN", "onnx/other.onnx")):
            spec = module.ModelSpec("a/b", 512, 512, repo="a/b", revision="c" * 40, files=(file,), pooling=pooling, dimension=2)
            with self.subTest(pooling=pooling, file=file), mock.patch.dict(MODELS, {"a/b": spec}), \
                    mock.patch.object(module, "_pinned", return_value="folder"), mock.patch.dict(sys.modules, {
                        "fastembed": fastembed, "fastembed.common": mock.Mock(), "tokenizers": tokenizers,
                        "fastembed.common.model_description": described}):
                self.assertEqual(module.FastEmbedDense("a/b").model_id, "fastembed:a/b@512")
                given = fastembed.TextEmbedding.add_custom_model.call_args.kwargs
                self.assertEqual((given["pooling"], given["model_file"]), (pooling, file))
                self.assertEqual(fastembed.TextEmbedding.call_args.args, (given["model"],), "the model loaded is that one")
                fastembed.TextEmbedding.list_supported_models.return_value.append({"model": given["model"]})

    def test_a_folder_already_filled_asks_the_network_nothing(self):
        spec = MODELS[DEFAULT_MODEL]
        with tempfile.TemporaryDirectory() as cache:
            folder = Path(cache) / f"{spec.repo.replace('/', '--')}@{spec.revision[:12]}"
            for name in (*spec.files, *module._TOKENIZER_FILES):
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                (folder / name).write_text("{}", encoding="utf-8")
            with mock.patch.dict(sys.modules, {"huggingface_hub": None}):       # importing it would fail
                self.assertEqual(module._pinned(spec, cache), str(folder))

    def test_a_download_names_the_commit_and_a_failure_says_what_to_do(self):
        spec, hub = MODELS[DEFAULT_MODEL], mock.Mock()
        hub.snapshot_download.side_effect = OSError("no network")
        with tempfile.TemporaryDirectory() as cache, mock.patch.dict(sys.modules, {"huggingface_hub": hub}):
            with self.assertRaisesRegex(EmbedderError, "CORTEX_MEMORY_MODELS"):
                module._pinned(spec, cache)
            self.assertEqual(hub.snapshot_download.call_args.kwargs["revision"], spec.revision)
            part = Path(hub.snapshot_download.call_args.kwargs["local_dir"]) / "config.json"      # a download cut short
            part.parent.mkdir(parents=True)
            part.write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(EmbedderError, "CORTEX_MEMORY_MODELS"):
                module._pinned(spec, cache)
            hub.snapshot_download.side_effect = None                            # it wrote nothing
            with self.assertRaisesRegex(EmbedderError, "lacks onnx/model.onnx"):
                module._pinned(spec, cache)


@unittest.skipUnless(os.environ.get("CORTEX_MEMORY_TEST_MODELS"), "set CORTEX_MEMORY_TEST_MODELS to 1, or to a model")
class FastEmbedWindowTest(unittest.TestCase):
    """Every chunk of each model, as the model reads it — special tokens included — holds in its
    window, and ``count`` leaves the special tokens out."""

    def test_every_chunk_holds_in_the_window(self):
        from cortex_memory.embedders import FastEmbedDense
        cache = os.environ.get("CORTEX_MEMORY_MODELS")
        text = " ".join(f"Le mot{i}, et encore; du texte — {i} words." for i in range(300))
        only = os.environ["CORTEX_MEMORY_TEST_MODELS"]
        for name, spec in sorted(MODELS.items()) if only == "1" else [(only, MODELS[only])]:
            for window in sorted({spec.trained, spec.limit}):
                with self.subTest(model=name, window=window):
                    embedder = FastEmbedDense(name, window=window, cache_dir=cache)
                    self.assertEqual(embedder.count(""), 0)
                    for chunk in chunk_section(embedder, ("Une section", "et sa sous-section"), text):  # english-check:ignore — French text, on purpose
                        read = embedder._counter.encode(spec.passage_prefix + chunk.embedded).ids
                        self.assertLessEqual(len(read), window)


if __name__ == "__main__":
    unittest.main()
