"""The local service's life and access (ADR-016 §3.8, phase 4): one service whatever the number of
commands, a stale record replaced, the relay, and every request without the token, with a foreign
``Host`` or with an ``Origin`` refused — on ``/mcp`` and ``/v1/`` alike."""

import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from support import (alive, command, environ, free_port, request, requires_service, stop, wait_until,  # noqa: F401
                     write)

TOOLS_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


@requires_service
class LocalServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.home = base / "home"
        self.project = base / "project"
        write(self.project, {"docs/guide.md": "# Guide\n\nThe service answers by meaning.\n",
                             "project-overview.md": "# Overview\n\nA small project.\n"})
        self.env = environ(self.home)

    def tearDown(self):
        record = self.record()
        if record:
            stop(int(record["pid"]))
        self.tmp.cleanup()

    def record(self):
        try:
            return json.loads((self.home / "service.json").read_text())
        except (OSError, ValueError):
            return None

    def run_cli(self, *args, check=True):
        done = subprocess.run(command(*args), cwd=self.project, env=self.env, capture_output=True, text=True,
                              timeout=180)
        if check:
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done

    def status(self):
        return json.loads(self.run_cli("status", "--json").stdout)

    def test_eight_commands_started_at_once_join_one_service(self):
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _: self.run_cli("status", "--json"), range(8)))
        instances = {json.loads(r.stdout)["instance"] for r in results}
        self.assertEqual(len(instances), 1, instances)
        self.assertEqual(self.record()["instance"], instances.pop())
        self.assertTrue(alive(self.record()["pid"]))

    def test_index_then_search(self):
        self.run_cli("index")
        found = json.loads(self.run_cli("search", "what answers by meaning", "--json").stdout)
        self.assertTrue(any(h["path"] == "docs/guide.md" for h in found["hits"]), found)
        self.assertEqual(found["hits"][0]["role"], "developer")

    def test_a_record_whose_process_is_gone_is_replaced(self):
        self.home.mkdir(parents=True)
        dead = subprocess.Popen(["true"] if os.name != "nt" else ["cmd", "/c", "exit"])
        dead.wait()
        (self.home / "service.json").write_text(json.dumps(
            {"pid": dead.pid, "port": free_port(), "token": "stale", "instance": "stale"}))
        self.assertNotEqual(self.status()["instance"], "stale")
        self.assertNotEqual(self.record()["instance"], "stale")

    def test_a_record_whose_service_does_not_answer_is_replaced(self):
        self.home.mkdir(parents=True)
        (self.home / "service.json").write_text(json.dumps(
            {"pid": os.getpid(), "port": free_port(), "token": "stale", "instance": "stale"}))
        self.assertNotEqual(self.status()["instance"], "stale")

    @unittest.skipIf(os.name == "nt", "the profile's access list stands for the mode on Windows")
    def test_the_record_is_the_owners_alone(self):
        self.status()
        self.assertEqual((self.home / "service.json").stat().st_mode & 0o777, 0o600)

    def test_requests_without_the_token_or_from_a_browser_are_refused(self):
        self.status()
        record = self.record()
        base, token = f"http://127.0.0.1:{record['port']}", record["token"]
        cases = [
            ("no token", "", {}, 401),
            ("another token", "nope", {}, 401),
            ("a foreign Host", token, {"Host": f"evil.example:{record['port']}"}, 403),
            ("an Origin", token, {"Origin": "http://evil.example"}, 403),
        ]
        for label, given, headers, expected in cases:
            for method, path, body in (("POST", "/v1/status", {}), ("POST", "/mcp", TOOLS_LIST)):
                with self.subTest(label=label, path=path):
                    status, _ = request(base + path, method=method, body=body, token=given, headers=headers)
                    self.assertEqual(status, expected)
        status, data = request(base + "/mcp", method="POST", body=TOOLS_LIST, token=token)
        self.assertEqual(status, 200)
        self.assertEqual(sorted(t["name"] for t in data["result"]["tools"]), ["search", "status"])
        self.assertEqual(request(base + "/v1/status", method="POST", body={}, token=token)[0], 200)

    def test_status_answers_before_the_model_is_loaded(self):
        self.env["CORTEX_MEMORY_TESTING_DELAY"] = "0"
        data = self.status()
        self.assertIn(data["model_state"], ("loading", "ready"))
        self.assertEqual(data["api"], 1)

    def test_the_relay_joins_the_one_service(self):
        instance = self.status()["instance"]
        from mcp.types import LATEST_PROTOCOL_VERSION
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "status", "arguments": {}}},
        ]
        relay = subprocess.Popen(command("mcp"), cwd=self.project, env=self.env, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, replies = [], []
        try:
            for message in messages:
                relay.stdin.write(json.dumps(message) + "\n")
                relay.stdin.flush()
            while not any(r.get("id") == 2 for r in replies):           # stdin open until the answer
                line = relay.stdout.readline()
                if not line:
                    break
                out.append(line)
                if line.strip():
                    replies.append(json.loads(line))
        finally:
            relay.stdin.close()
            try:
                relay.wait(timeout=30)
            except subprocess.TimeoutExpired:
                relay.kill()
            err = relay.stderr.read()
            relay.stdout.close()
            relay.stderr.close()
        answer = next((r for r in replies if r.get("id") == 2), None)
        self.assertIsNotNone(answer, "".join(out) + err)
        self.assertNotIn("error", answer, err)
        payload = answer["result"].get("structuredContent") or json.loads(answer["result"]["content"][0]["text"])
        payload = payload.get("result", payload)
        self.assertEqual(payload["instance"], instance, payload)
        self.assertEqual(self.record()["instance"], instance)


if __name__ == "__main__":
    unittest.main()
