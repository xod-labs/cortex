"""The settings (ADR-016 §3.8): what a flag, a variable and a token's file give, and what is refused
— never with the secret in the message."""

import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import support  # noqa: F401 — the import path

from cortex_memory import cli
from cortex_memory.settings import DEFAULT_MODEL, SettingsError, load, model_of, shared_settings


class SettingsTest(unittest.TestCase):
    def refused(self, environ) -> str:
        with self.assertRaises(SettingsError) as caught:
            load(environ)
        return str(caught.exception)

    def test_a_token_is_read_from_its_variable_or_its_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "token"
            path.write_text("from-a-file\n")
            settings = load({"CORTEX_MEMORY_TOKEN": " from-a-variable\n", "CORTEX_MEMORY_INDEX_TOKEN_FILE": str(path)})
            self.assertEqual((settings.token, settings.index_token), ("from-a-variable", "from-a-file"))
            self.assertIn("keep one", self.refused({"CORTEX_MEMORY_TOKEN": "a", "CORTEX_MEMORY_TOKEN_FILE": str(path)}))
            path.write_text("\n")
            self.assertIn("is empty", self.refused({"CORTEX_MEMORY_TOKEN_FILE": str(path)}))
            self.assertIn("cannot be read", self.refused({"CORTEX_MEMORY_TOKEN_FILE": folder}))

    def test_a_token_no_header_carries_is_refused_without_showing_it(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "token"
            for content in (b"SECRET-one\nSECRET-two\n", "SECRET-\u00e9".encode(), b"SECRET-\xff"):
                path.write_bytes(content)
                message = self.refused({"CORTEX_MEMORY_INDEX_TOKEN_FILE": str(path)})
                self.assertIn(str(path), message)
                self.assertNotIn("SECRET", message)
        message = self.refused({"CORTEX_MEMORY_TOKEN": "SECRET-one\nSECRET-two"})
        self.assertIn("CORTEX_MEMORY_TOKEN ", message)
        self.assertNotIn("SECRET", message)

    def test_a_url_holds_no_secret(self):
        for name in ("CORTEX_MEMORY_URL", "CORTEX_MEMORY_EMBEDDER_URL", "CORTEX_MEMORY_QDRANT_URL"):
            for url in ("https://user:SECRET@host", "user:SECRET@host", "https://host/v1?key=SECRET", "https://host/#SECRET",
                        "localhost:6333", "http://[::1", "http://host:port"):
                with self.subTest(name=name, url=url):
                    message = self.refused({name: url})
                    self.assertIn(name, message)
                    self.assertNotIn("SECRET", message)
        self.assertEqual(load({"CORTEX_MEMORY_URL": "https://host:6390/"}).url, "https://host:6390")

    def test_what_a_service_records_is_what_its_models_share(self):
        recorded = shared_settings(load({}))
        for name, value, same in (("CORTEX_MEMORY_EMBEDDER_WINDOW", "64", True), ("CORTEX_MEMORY_SPARSE", "off", False),
                                  ("CORTEX_MEMORY_QDRANT_URL", "http://q:6333", False)):
            with self.subTest(name=name):
                self.assertEqual(shared_settings(load({name: value})) == recorded, same)

    def test_a_default_given_by_its_name_is_the_default(self):
        default, external = model_of(load({})), {
            "CORTEX_MEMORY_EMBEDDER": "openai-compatible", "CORTEX_MEMORY_EMBEDDER_URL": "https://e", "CORTEX_MEMORY_EMBEDDER_MODEL": "m"}
        window = {"CORTEX_MEMORY_EMBEDDER_WINDOW": "512"}
        for given in (window, {"CORTEX_MEMORY_EMBEDDER_MODEL": DEFAULT_MODEL}, {"CORTEX_MEMORY_EMBEDDER_TIMEOUT": "5"}):
            self.assertEqual(model_of(load(given)), default)
        self.assertEqual(model_of(load({**external, **window})), model_of(load(external)))
        for given in ({"CORTEX_MEMORY_EMBEDDER_MODEL": "hotchpotch/bekko-embedding-v1-a8m"}, external):
            self.assertNotEqual(model_of(load(given)), default)

    def test_the_command_says_it_in_one_line(self):
        err = io.StringIO()
        with mock.patch.dict("os.environ", {"CORTEX_MEMORY_TOKEN": "SECRET-one\nSECRET-two"}), redirect_stderr(err):
            self.assertEqual(cli.main(["status"]), 2)
        self.assertEqual(err.getvalue().count("\n"), 1)
        self.assertNotIn("SECRET", err.getvalue())


if __name__ == "__main__":
    unittest.main()
