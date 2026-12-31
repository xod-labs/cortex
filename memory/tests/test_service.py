"""The local service's life and access (ADR-016 §3.8, phase 4): one service whatever the number of
commands, a stale record replaced, the relay, and every request without the token, with a foreign
``Host`` or with an ``Origin`` refused — on ``/mcp`` and ``/v1/`` alike."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from support import (ROOT, alive, command, environ, free_port, repository, request, requires_service, stop,
                     wait_until, write)  # noqa: F401

from cortex_memory import client
from cortex_memory.settings import load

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

    def ready(self):
        """The service's status once its model is loaded: before, it lists no source, and names the model as set."""
        found = {}
        wait_until(lambda: found.update(self.status()) or found["model_state"] == "ready")
        return found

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

    def test_status_shows_the_service_its_size_and_each_source(self):
        write(self.project, {"roles/custom.md": "# Custom\n\nNo overlay header.\n"})
        self.ready()
        self.assertIn("not indexed yet", self.run_cli("status").stdout)
        self.run_cli("index")
        out = self.run_cli("status").stdout
        record = self.record()
        self.assertIn(f"process {record['pid']} at http://127.0.0.1:{record['port']}", out)
        self.assertIn(str(self.home), out)
        self.assertRegex(out, r"index \d+\.\d [MG]B, models 0\.0 MB")
        self.assertRegex(out, r"1 cascade, 1 docs, indexed 20\d\d-")
        self.assertIn("1 layer files skipped", out)
        size = sum(f.lstat().st_size for f in (self.home / "index").rglob("*") if f.is_file())
        self.assertGreater(size, 0)
        write(self.home / "models", {"blob": "x" * 5000})
        link = self.home / "models" / "model.onnx"            # as a model's folder names its files
        link.symlink_to("blob")
        self.assertEqual(self.status()["disk"], {"index": size, "models": 5000 + link.lstat().st_size})
        stop(int(record["pid"]))
        wait_until(lambda: self.record() is None)
        write(self.home.parent / "shared", {"blob": "x" * 70})
        self.env["CORTEX_MEMORY_MODELS"] = str(self.home.parent / "shared")
        self.assertEqual(json.loads(self.run_cli("status", "--json").stdout)["disk"]["models"], 70)

    def test_a_first_search_reads_the_docs_roots_of_its_command(self):
        write(self.project, {"notes/a.md": "# Notes\n\nWhat answers by meaning.\n"})
        self.env["CORTEX_MEMORY_DOCS"] = "notes"
        found = json.loads(self.run_cli("search", "what answers by meaning", "--class", "docs", "--json").stdout)
        self.assertEqual({h["path"] for h in found["hits"]}, {"notes/a.md"})

    def test_the_service_runs_no_code_of_the_folder_its_command_runs_in(self):
        ran = self.project.parent / "ran"
        for name in ("secrets", "uvicorn", "cortex_memory"):
            for folder in (self.project, self.home):
                write(folder, {f"{name}.py": f"open({str(ran)!r}, 'a').write('{name}')\n"})
        # What the project's environment puts on the path is the command's: the service outlives it.
        write(self.project / "src", {"sitecustomize.py": f"""import sys
if "serve" in sys.orig_argv:
    open({str(ran)!r}, "a").write("sitecustomize")
"""})
        needed, reached = self.project.parent / "deps", self.project.parent / "reached"             # as Nix gives them
        write(needed, {"sitecustomize.py": f"open({str(reached)!r}, 'a').write('x')\n"})
        env = dict(self.env, PYTHONPATH=os.pathsep.join([self.env["PYTHONPATH"], str(self.project / "src"), str(needed)]))
        done = subprocess.run([sys.executable, "-P", "-m", "cortex_memory", "status"], cwd=self.project,
                              env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(ran.exists(), "the service imported the project's modules")
        self.assertTrue(reached.exists(), "a folder outside the project may hold what the service needs")
        cwd = Path(f"/proc/{self.record()['pid']}/cwd")
        if cwd.exists():                                       # Linux: a service holds no project's folder
            self.assertEqual(cwd.resolve(), self.home.resolve())

    def test_a_command_run_from_the_checkout_of_its_own_code_starts_the_service(self):
        done = subprocess.run(command("status"), cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=180)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_source_that_cannot_be_read_is_named_wherever_it_is_met(self):
        write(self.project, {"cortex-memory.toml": 'docs = "x'})
        other = repository(self.home.parent / "other", {"docs/other.md": "# Other\n\nRead all the same.\n"},
                           origin="https://example.test/team/other.git")
        self.env["CORTEX_MEMORY_SOURCES"] = str(other)
        reason = f"{self.project.resolve().as_posix()}: cortex-memory.toml: "
        for command_ in (["index"], ["search", "what answers"]):
            done = self.run_cli(*command_, check=False)
            self.assertEqual(done.returncode, 1)
            self.assertIn(reason, done.stderr)
            self.assertNotIn("Traceback", done.stderr)
        rows = {row["id"]: row for row in self.status()["sources"]}
        self.assertEqual(rows["example.test/team/other"]["docs"], 1, "the next source is indexed")
        record = self.record()
        source = {"id": self.project.resolve().as_posix(), "root": str(self.project), "ref": "local:x", "kind": "local"}
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "search", "arguments": {"query": "x", "sources": [source]}}}
        _, answer = request(f"http://127.0.0.1:{record['port']}/mcp", method="POST", body=call, token=record["token"])
        self.assertIn(reason, answer["result"]["content"][0]["text"])

    def test_a_server_s_tokens_make_no_server_of_the_local_service(self):
        token = self.home.parent / "token"
        token.write_text("index-token")
        for tokens in ({"CORTEX_MEMORY_TOKEN": "read-token"},
                       {"CORTEX_MEMORY_TOKEN": "read-token", "CORTEX_MEMORY_INDEX_TOKEN_FILE": str(token)}):
            with self.subTest(tokens=sorted(tokens)):
                env, self.env = self.env, dict(self.env, **tokens)
                try:
                    self.assertEqual(self.status()["mode"], "local")
                finally:
                    self.env = env
                    stop(int((self.record() or {}).get("pid", 0)))

    @unittest.skipIf(os.name == "nt", "a shell script stands for the launcher")
    def test_a_python_that_launches_another_process_starts_the_service(self):
        launcher = self.home.parent / "python"                 # as python.exe is in a Windows venv
        launcher.write_text(f'#!/bin/sh\n"{sys.executable}" "$@" &\nwait\n')
        launcher.chmod(0o755)
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(sys, "executable", str(launcher)), \
                mock.patch.object(client, "START_TIMEOUT", 20.0):
            joined = client.local(load())
        self.assertEqual(joined.token, self.record()["token"])

    def test_a_relative_folder_is_the_command_s(self):
        self.env.update(CORTEX_MEMORY_HOME="../home", CORTEX_MEMORY_MODELS="models")
        self.status()
        self.assertTrue(alive(self.record()["pid"]), "the record is in the folder named from the project's")
        settings = load({"CORTEX_MEMORY_HOME": "data", "CORTEX_MEMORY_MODELS": "models"})
        self.assertEqual((settings.home, settings.models), (Path.cwd() / "data", str(Path.cwd() / "models")))

    def test_a_command_s_flags_reach_the_service_it_starts(self):
        self.run_cli("--embedder-window", "64", "--sparse", "off", "index")
        self.assertEqual(self.status()["model"], "test:hashed-trigrams-64-w64", "the window given as a flag")

    def test_another_model_is_announced_then_served_after_a_stop(self):
        first = self.ready()
        other = self.run_cli("--embedder-window", "64", "status", "--json")
        self.assertEqual(json.loads(other.stdout)["instance"], first["instance"], "never replaced unasked")
        self.assertIn("CORTEX_MEMORY_EMBEDDER_WINDOW", other.stderr)
        self.assertIn("cortex-memory stop", other.stderr)
        self.assertEqual(self.run_cli("status").stderr, "", "the same settings: nothing to say")
        self.assertIn("stopped", self.run_cli("stop").stdout)
        self.assertIn("no local service", self.run_cli("stop").stdout)
        after = self.run_cli("--embedder-window", "64", "index")
        self.assertEqual(after.stderr, "")
        served = json.loads(self.run_cli("--embedder-window", "64", "status", "--json").stdout)["model"]
        self.assertEqual((first["model"], served), ("test:hashed-trigrams-64-w128", "test:hashed-trigrams-64-w64"))

    def test_stop_signals_no_process_but_a_service_that_answers(self):
        self.home.mkdir(parents=True)
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            write(self.home, {"service.json": json.dumps({"pid": other.pid, "port": free_port(), "token": "x",
                                                          "instance": "gone"})})
            self.assertIn("no local service", self.run_cli("stop").stdout)
            self.assertIsNone(other.poll(), "a process that took the service's number was stopped")
        finally:
            (self.home / "service.json").unlink()
            other.kill()
            other.wait()
        self.env["CORTEX_MEMORY_URL"] = f"http://127.0.0.1:{free_port()}"
        refused = self.run_cli("stop", check=False)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("names a server", refused.stderr)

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

    def test_the_service_stops_once_idle_never_while_it_works(self):
        script = "import sys; from cortex_memory import service, settings; sys.exit(service.serve(settings.load(), idle=1.0))"
        self.env["CORTEX_MEMORY_TESTING_DELAY"] = "4"
        served = subprocess.Popen([sys.executable, "-c", script], env=self.env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: served.poll() is None and served.kill())
        record = wait_until(self.record)
        source = {"id": "s", "kind": "local", "root": str(self.project), "ref": "local:s"}
        status, task = request(f"http://127.0.0.1:{record['port']}/v1/index", method="POST", token=record["token"],
                               body={"project": str(self.project), "sources": [source]})
        self.assertEqual(status, 202, task)
        self.assertEqual(served.wait(timeout=60), 0)
        self.assertIn(str(self.project), json.loads((self.home / "checkouts.json").read_text()), "stopped at work")
        self.assertIsNone(self.record(), "a service that stops takes its record with it")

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
        self.assertEqual(data["api"], 2)

    def test_an_older_service_is_replaced_and_a_relay_left_open_finds_the_new_one(self):
        """An update leaves 1.11's service running, API 1, and an IDE holds its relay open."""
        self.home.mkdir(parents=True)
        old = "from cortex_memory import cli, client, service; client.API_VERSION = service.API_VERSION = 1; cli.main(%r)"
        served = subprocess.Popen([sys.executable, "-c", old % ["serve"]], env=self.env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (served.poll() is None and served.kill(), served.wait()))
        first = wait_until(self.record)
        self.assertEqual(first["api"], 1)
        relay = subprocess.Popen([sys.executable, "-c", old % ["mcp"]], cwd=self.project, env=self.env, text=True,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (relay.kill(), relay.wait(), relay.stdin.close(), relay.stdout.close()))
        from mcp.types import LATEST_PROTOCOL_VERSION

        def say(**message):
            relay.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            relay.stdin.flush()

        def ask(number):
            say(id=number, method="tools/call", params={"name": "status", "arguments": {}})
            while True:
                answer = json.loads(relay.stdout.readline())
                if answer.get("id") == number:
                    return self.payload(answer)["instance"]
        say(id=1, method="initialize", params={"protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
                                               "clientInfo": {"name": "test", "version": "0"}})
        say(method="notifications/initialized")
        self.assertEqual(ask(2), first["instance"])
        done = self.run_cli("status", "--json")
        self.assertIn("it is replaced", done.stderr)
        self.assertEqual(json.loads(done.stdout)["api"], 2)
        self.assertIsNotNone(served.wait(timeout=30))
        self.assertNotEqual(self.record()["instance"], first["instance"])
        self.assertEqual(ask(3), self.record()["instance"], "the relay, older, joins the new one and leaves it")

    def test_the_relay_joins_the_one_service(self):
        write(self.project, {"cortex-memory.toml": 'docs = "x'})          # its search says why it fails
        instance = self.status()["instance"]
        from mcp.types import LATEST_PROTOCOL_VERSION
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "status", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "search", "arguments": {"query": "x"}}},
        ]
        relay = subprocess.Popen(command("mcp"), cwd=self.project, env=self.env, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, replies = [], []
        try:
            for message in messages:
                relay.stdin.write(json.dumps(message) + "\n")
                relay.stdin.flush()
            while not {2, 3} <= {r.get("id") for r in replies}:         # stdin open until the answers
                line = relay.stdout.readline()
                if not line:
                    break
                out.append(line)
                if line.strip():
                    replies.append(json.loads(line))
            self.run_cli("stop")                                         # the IDE stays: its relay starts another
            relay.stdin.write(json.dumps(dict(messages[2], id=4)) + "\n")
            relay.stdin.flush()
            while not any(r.get("id") == 4 for r in replies):
                line = relay.stdout.readline()
                if not line:
                    break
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
        self.assertEqual(self.payload(answer)["instance"], instance)
        failed = next(r for r in replies if r.get("id") == 3)
        self.assertIn("cortex-memory.toml: ", failed["result"]["content"][0]["text"])
        again = next((r for r in replies if r.get("id") == 4), None)
        self.assertIsNotNone(again, err)
        self.assertNotIn("error", again, err)
        self.assertNotEqual(self.payload(again)["instance"], instance)
        self.assertEqual(self.payload(again)["instance"], self.record()["instance"])

    def payload(self, answer):
        found = answer["result"].get("structuredContent") or json.loads(answer["result"]["content"][0]["text"])
        return found.get("result", found)


@requires_service
class RouteTest(unittest.TestCase):
    def test_a_failing_backend_answers_502_with_its_reason(self):
        from starlette.requests import Request

        from cortex_core.vectors import VectorStoreError
        from cortex_memory.embedders import EmbedderError
        from cortex_memory.service import v1_routes
        engine = mock.Mock()
        endpoint = next(r.endpoint for r in v1_routes(engine) if r.path == "/v1/drop-stale")
        for failure in (VectorStoreError("the store is away"), EmbedderError("the embedder is away")):
            engine.drop_stale.side_effect = failure
            answer = asyncio.run(endpoint(Request({"type": "http", "method": "POST", "headers": []})))
            self.assertEqual((answer.status_code, json.loads(answer.body)), (502, {"error": str(failure)}))

    def test_a_model_that_did_not_load_is_the_backend_s_failure(self):
        from cortex_memory import engine as module
        from cortex_memory.embedders import EmbedderError
        for server in (False, True):
            with self.subTest(server=server), tempfile.TemporaryDirectory() as home:
                engine = module.Engine(load(environ(Path(home))), server=server)
                engine.open()
                self.addCleanup(engine.close)
                with mock.patch.object(module, "build_embedder", side_effect=EmbedderError("Connection refused")):
                    engine.load()
                    with self.assertRaisesRegex(EmbedderError, "failed to load.*Connection refused") as failed:
                        engine.require()
                self.assertEqual("`cortex-memory stop`" in str(failed.exception), not server)

    def test_the_state_is_never_read_while_it_is_replaced(self):
        from cortex_memory.engine import Engine
        with tempfile.TemporaryDirectory() as home:
            engine = Engine(load(environ(Path(home))), server=False)
            reading = threading.Thread(target=engine.state, daemon=True)
            with engine.lock:                                          # as whoever writes it holds
                reading.start()
                reading.join(0.2)
                self.assertTrue(reading.is_alive())
            reading.join(15)
            self.assertFalse(reading.is_alive())

    def test_joining_waits_for_no_call_to_the_store(self):
        from starlette.requests import Request

        from cortex_memory.engine import Engine
        from cortex_memory.service import v1_routes
        with tempfile.TemporaryDirectory() as home:
            engine = Engine(load(environ(Path(home))), server=False)
            engine.open()
            self.addCleanup(engine.close)
            endpoint = next(r.endpoint for r in v1_routes(engine) if r.path == "/v1/status")
            answers = []

            def ask():
                request = Request({"type": "http", "method": "GET", "headers": [], "query_string": b"brief=1"})
                answers.append(json.loads(asyncio.run(endpoint(request)).body))
            asking = threading.Thread(target=ask, daemon=True)
            with engine.store_lock:                                    # as an index does, for minutes
                asking.start()
                asking.join(15)
                self.assertFalse(asking.is_alive(), "the brief status waits for the store")
            self.assertEqual(answers[0]["instance"], engine.instance)


if __name__ == "__main__":
    unittest.main()
