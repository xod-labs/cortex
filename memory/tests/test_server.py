"""The team server (ADR-016 §3.4 *Pushing to a server*, §3.8, phase 4): its two tokens, committed
text only, a push as a task under a lock, compare-and-swap, a push killed halfway, and the
recovery after a force-push."""

import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from support import (command, environ, free_port, git, request, requires_service, stop, wait_until,  # noqa: F401
                     with_remote, write)

READ, INDEX = "read-token-0123456789", "index-token-0123456789"
SOURCE = "example.test/team/repo"
FILES = {
    "agents/roles/reviewer.md": "# Reviewer\n\nReads the delta only.\n\n## Budget\n\nThree passes.\n",
    "docs/guide.md": "# Guide\n\nThe server holds committed text only.\n",
    "project-overview.md": "# Overview\n\nA team's repository.\n",
    ".gitignore": "docs/secret.md\n",
}


def many_sections(n: int) -> str:
    return "\n".join(f"## Part {i}\n\nThe paragraph of part {i}, about topic {i % 7}.\n" for i in range(n))


@requires_service
class ServerTest(unittest.TestCase):
    delay = "0"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "server-home"
        self.work = with_remote(self.base, FILES)
        self.proc = None
        self.start()

    def tearDown(self):
        if self.proc and self.proc.poll() is None:
            stop(self.proc.pid)
            self.proc.wait(timeout=30)
        self.tmp.cleanup()

    def start(self, delay=None):
        self.port = free_port()
        env = environ(self.home, CORTEX_MEMORY_TOKEN=READ, CORTEX_MEMORY_INDEX_TOKEN=INDEX,
                      CORTEX_MEMORY_TESTING_DELAY=delay if delay is not None else self.delay)
        self.proc = subprocess.Popen(command("serve", "--host", "127.0.0.1", "--port", str(self.port)),
                                     env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.url = f"http://127.0.0.1:{self.port}"
        wait_until(lambda: request(self.url + "/v1/status", token=INDEX)[0] == 200
                   if self.proc.poll() is None else self.fail(self.proc.stderr.read().decode()))
        wait_until(lambda: request(self.url + "/v1/status", token=INDEX)[1]["model_state"] == "ready")

    def client(self):
        from cortex_memory.client import Client
        return Client(self.url, READ, INDEX, server=True)

    def source(self):
        from cortex_memory.sources import Source
        root = self.work.resolve().as_posix()
        return Source(SOURCE, "git", root, f"local:{root}")

    def push(self):
        from cortex_memory.push import push_source
        lines = []
        outcome = push_source(self.client(), self.source(), ref="", echo=lines.append)
        return outcome, "\n".join(lines)

    def commit(self, files, message="change"):
        write(self.work, files)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", message)
        git(self.work, "push", "-q", "origin", "main")
        return git(self.work, "rev-parse", "HEAD")

    def held(self):
        return request(f"{self.url}/v1/sections?source={SOURCE.replace('/', '%2F')}", token=INDEX)[1]

    def search(self, query, limit=50):
        status, data = request(self.url + "/v1/search", method="POST", token=READ,
                               body={"query": query, "sources": [{"id": SOURCE}], "limit": limit})
        self.assertEqual(status, 200, data)
        return data["hits"]

    def points(self):
        status = request(self.url + "/v1/status", token=READ)[1]
        return sum(s["cascade"] + s["docs"] for s in status["sources"] if s["id"] == SOURCE)


class TokensTest(ServerTest):
    def test_each_token_opens_what_it_should(self):
        tools = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        cases = [
            ("GET", "/v1/status", None, "", 401),
            ("POST", "/mcp", tools, "", 401),
            ("GET", "/v1/status", None, READ, 200),
            ("POST", "/mcp", tools, READ, 200),
            ("POST", "/v1/search", {"query": "x", "sources": [{"id": SOURCE}]}, READ, 200),
            ("POST", "/v1/push", {}, READ, 403),
            ("GET", "/v1/sections?source=x", None, READ, 403),
            ("POST", "/v1/drop", {"source": "x"}, READ, 403),
            ("GET", "/v1/sections?source=x", None, INDEX, 200),
            ("POST", "/mcp", tools, INDEX, 200),
        ]
        for method, path, body, token, expected in cases:
            with self.subTest(path=path, token=token[:5]):
                self.assertEqual(request(self.url + path, method=method, body=body, token=token)[0], expected)
        self.assertEqual(request(self.url + "/v1/status", token=READ, headers={"Origin": "http://x"})[0], 403)

    def test_without_both_tokens_it_does_not_listen_beyond_the_loopback(self):
        env = environ(self.base / "other", CORTEX_MEMORY_TOKEN=READ)
        done = subprocess.run(command("serve", "--host", "0.0.0.0", "--port", str(free_port())), env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 2)
        self.assertIn("both tokens", done.stderr)
        env = environ(self.base / "other")
        done = subprocess.run(command("serve", "--host", "0.0.0.0", "--port", str(free_port())), env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 2)


class PushTest(ServerTest):
    def test_a_push_then_a_change_then_nothing_to_do(self):
        outcome, out = self.push()
        self.assertEqual(outcome, "pushed", out)
        first = self.held()
        self.assertEqual(first["commit"], git(self.work, "rev-parse", "HEAD"))
        self.assertEqual(first["ref"], "main")
        commit = self.commit({"docs/guide.md": "# Guide\n\nThe server holds committed text, and nothing else.\n"})
        outcome, out = self.push()
        self.assertEqual(outcome, "pushed", out)
        self.assertIn("1 changed", out)
        self.assertIn("1 sent with their text", out)
        self.assertEqual(self.held()["commit"], commit)
        self.assertEqual(self.push()[0], "up to date")

    def test_uncommitted_and_ignored_text_never_reach_the_server(self):
        write(self.work, {"docs/guide.md": "# Guide\n\nUNCOMMITTEDSECRET in the working tree.\n",
                          "docs/secret.md": "# Secret\n\nIGNOREDSECRET, ignored by git.\n",
                          "docs/untracked.md": "# Untracked\n\nUNTRACKEDSECRET, never added.\n"})
        outcome, out = self.push()
        self.assertEqual(outcome, "pushed", out)
        texts = " ".join(h["text"] for h in self.search("SECRET"))
        for word in ("UNCOMMITTEDSECRET", "IGNOREDSECRET", "UNTRACKEDSECRET"):
            self.assertNotIn(word, texts)
        paths = {s["path"] for s in self.held()["sections"]}
        self.assertEqual(paths, {"agents/roles/reviewer.md", "docs/guide.md", "project-overview.md"})

    def test_a_push_over_another_commit_than_the_servers_is_refused(self):
        self.push()
        body = {"source": {"id": SOURCE, "kind": "git", "ref": "main"}, "commit": "f" * 40,
                "expected": "0" * 40, "sections": []}
        status, data = request(self.url + "/v1/push", method="POST", body=body, token=INDEX)
        self.assertEqual(status, 409, data)
        self.assertIn("read its list again", data["error"])

    def test_a_section_sent_without_its_text_the_server_lacks_is_refused(self):
        body = {"source": {"id": SOURCE, "kind": "git", "ref": "main"}, "commit": "a" * 40, "expected": None,
                "sections": [{"path": "docs/x.md", "heading": ["X"], "occurrence": 0, "cls": "docs",
                              "hash": "b" * 64}]}
        status, data = request(self.url + "/v1/push", method="POST", body=body, token=INDEX)
        self.assertEqual(status, 409, data)

    def test_a_checkout_behind_its_remote_is_skipped(self):
        self.commit({"docs/new.md": "# New\n\nOn the remote.\n"})
        git(self.work, "reset", "-q", "--hard", "HEAD~1")
        outcome, out = self.push()
        self.assertEqual(outcome, "skipped")
        self.assertIn("not at main's commit", out)

    def test_a_force_push_needs_the_source_dropped(self):
        self.push()
        write(self.work, {"docs/guide.md": "# Guide\n\nRewritten.\n"})
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "--amend", "-m", "rewritten")
        git(self.work, "push", "-q", "--force", "origin", "main")
        outcome, out = self.push()
        self.assertEqual(outcome, "skipped")
        self.assertIn("--drop-source", out)
        status, data = request(self.url + "/v1/drop", method="POST", body={"source": SOURCE}, token=INDEX)
        self.assertEqual(status, 200, data)
        outcome, out = self.push()
        self.assertEqual(outcome, "pushed", out)
        self.assertEqual(self.held()["commit"], git(self.work, "rev-parse", "HEAD"))

    def test_a_spec_source_is_pushed_once(self):
        from cortex_memory.push import push_source
        from cortex_memory.sources import Source
        spec = self.base / "store" / "versions" / "9.9.9"
        write(spec, {"agents/roles/architect.md": "# Architect\n\nDraws the boxes.\n"})
        source = Source("cortex-spec@9.9.9", "spec", spec.as_posix(), "", "9.9.9")
        lines = []
        self.assertEqual(push_source(self.client(), source, ref="", echo=lines.append), "pushed", lines)
        self.assertEqual(push_source(self.client(), source, ref="", echo=lines.append), "up to date", lines)

    def test_a_local_source_is_never_pushed(self):
        from cortex_memory.push import push_source
        from cortex_memory.sources import local_source
        lines = []
        self.assertEqual(push_source(self.client(), local_source(self.base), ref="", echo=lines.append), "skipped")
        self.assertIn("never pushed", lines[0])


class LongPushTest(ServerTest):
    """A push of many sections with a slow embedder: a task, answered at once, under a lock."""
    delay = "0.5"

    def body(self):
        from cortex_memory.push import listing
        from cortex_memory.sources import commit_tree
        head = git(self.work, "rev-parse", "HEAD")
        sections, _ = listing(commit_tree(self.source(), head), keep={})
        return {"source": {"id": SOURCE, "kind": "git", "ref": "main"}, "commit": head, "expected": None,
                "sections": sections}

    def setUp(self):
        super().setUp()
        self.commit({"docs/long.md": "# Long\n\n" + many_sections(300)})

    def test_a_long_push_is_a_task_and_a_second_is_refused_at_once(self):
        started = time.time()
        status, task = request(self.url + "/v1/push", method="POST", body=self.body(), token=INDEX)
        self.assertEqual(status, 202, task)
        self.assertLess(time.time() - started, 5)
        self.assertEqual(task["state"], "running")
        status, data = request(self.url + "/v1/push", method="POST", body=self.body(), token=INDEX)
        self.assertEqual(status, 409, data)
        self.assertIn("running", data["error"])
        self.assertIsNone(self.held()["commit"])                     # recorded once the task ends
        done = wait_until(lambda: (lambda t: t if t["state"] != "running" else None)(
            request(f"{self.url}/v1/tasks/{task['id']}", token=INDEX)[1]), timeout=300, step=0.5)
        self.assertEqual(done["state"], "done", done)
        self.assertEqual(self.held()["commit"], git(self.work, "rev-parse", "HEAD"))

    def test_a_push_killed_halfway_leaves_the_previous_commit_and_no_duplicate(self):
        status, task = request(self.url + "/v1/push", method="POST", body=self.body(), token=INDEX)
        self.assertEqual(status, 202, task)
        wait_until(lambda: request(f"{self.url}/v1/tasks/{task['id']}", token=INDEX)[1]["done"] > 0, timeout=120)
        self.proc.kill()
        self.proc.wait(timeout=30)
        self.start(delay="0")
        self.assertFalse(self.held()["held"])                       # no commit was recorded
        outcome, out = self.push()
        self.assertEqual(outcome, "pushed", out)
        self.assertEqual(self.points(), self.expected_points())

    def expected_points(self):
        from cortex_core.vectors import InMemoryVectorStore
        from cortex_memory.indexer import Indexer
        from cortex_memory.sources import commit_tree
        from cortex_memory.testing import HashEmbedder, HashSparseEncoder
        indexer = Indexer(InMemoryVectorStore(), HashEmbedder(), HashSparseEncoder())
        indexer.index(self.source(), commit_tree(self.source(), git(self.work, "rev-parse", "HEAD")))
        return indexer.store.count(indexer.collection)


if __name__ == "__main__":
    unittest.main()
