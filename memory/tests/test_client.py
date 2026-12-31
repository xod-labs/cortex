"""The client's requests (ADR-016 §3.8), against a server of the test's own: where a token goes."""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import warnings
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import support  # the import path, first

from cortex_memory import cli, push
from cortex_memory import client as client_module
from cortex_memory.client import API_VERSION, Client, ClientError
from cortex_memory.settings import load
from cortex_memory.sources import SourceError


class Recorder(HTTPServer):
    """Answers what it is told to, and keeps what it was asked: (method, path, headers)."""

    def __init__(self, status=200, body=b"{}", headers=()):
        self.asked, answer = [], (status, body, dict(headers))
        self.slow = threading.Event()                 # cleared: an answer waits for it
        self.slow.set()

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.server.asked.append((self.command, self.path, dict(self.headers)))
                self.server.slow.wait(30)
                self.send_response(answer[0])
                for name, value in {"Content-Length": str(len(answer[1])), **answer[2]}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(answer[1])
            do_GET = do_POST = answer

            def log_message(self, *args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, *args):
        pass                                          # a client that stopped waiting

    def close(self):
        self.slow.set()
        self.shutdown()
        self.server_close()


class ServerCase(unittest.TestCase):
    def server(self, **answer) -> Recorder:
        server = Recorder(**answer)
        self.addCleanup(server.close)
        return server


class JoinTest(ServerCase):
    """A record is dropped when its service is gone, never when it is slow: it still holds the store."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = load({"CORTEX_MEMORY_HOME": folder.name})
        self.record = Path(folder.name) / "service.json"

    def join(self, port, instance="x", *, locked=True, api=API_VERSION):
        self.record.write_text(json.dumps({"pid": os.getpid(), "port": port, "token": "t", "instance": instance,
                                           "api": api}))
        with mock.patch.object(client_module, "PING_TIMEOUT", 4 if os.name == "nt" else 0.3):   # Windows refuses in 2 s
            return client_module._join(self.settings, locked=locked)

    def test_a_service_slow_to_answer_keeps_its_record(self):
        service = self.server(body=json.dumps({"instance": "x"}).encode())
        service.slow.clear()
        with self.assertRaises(ClientError) as caught:
            self.join(service.server_port)
        self.assertIn(f"process {os.getpid()}", str(caught.exception))
        self.assertTrue(self.record.exists())
        service.slow.set()
        self.assertIsNotNone(self.join(service.server_port))
        self.assertEqual({path for _, path, _ in service.asked}, {"/v1/status?brief=1"})

    def test_an_older_service_is_stopped_under_the_lock_alone_and_a_newer_one_joined(self):
        service = self.server(body=json.dumps({"instance": "x"}).encode())
        with mock.patch.object(client_module, "stop") as stopped, mock.patch.object(client_module, "LEAVE_TIMEOUT", 0), \
                redirect_stderr(io.StringIO()):
            for api in (None, API_VERSION - 1):
                self.assertIsNone(self.join(service.server_port, locked=False, api=api))
                self.assertTrue(self.record.exists())
                stopped.assert_not_called()
                self.assertIsNone(self.join(service.server_port, api=api))
                self.assertFalse(self.record.exists())
                stopped.assert_called_once()
                stopped.reset_mock()
            self.assertIsNotNone(self.join(service.server_port, api=API_VERSION + 1))
            stopped.assert_not_called()

    def test_a_service_joined_is_kept_while_it_answers_for_itself_whatever_its_version(self):
        service = self.server(body=json.dumps({"instance": "x"}).encode())
        client = self.join(service.server_port)
        client.record["api"] = API_VERSION - 1                   # it was replaced by an earlier one, under a relay
        with mock.patch.object(client_module, "connect", return_value="another") as connect:
            self.assertIs(client_module.found_again(self.settings, client), client)
            connect.assert_not_called()
            client.record["instance"] = "y"                      # it is gone
            self.assertEqual(client_module.found_again(self.settings, client), "another")
            client.record["instance"] = "x"
            service.slow.clear()
            with mock.patch.object(client_module, "PING_TIMEOUT", 0.3):
                self.assertIs(client_module.found_again(self.settings, client), client, "slow, it is still the one")
                with self.assertRaises(ClientError):
                    client_module.found_again(self.settings, client, key=True)
                with mock.patch.object(client_module, "_alive", return_value=False):
                    self.assertEqual(client_module.found_again(self.settings, client, key=True), "another")
                self.record.unlink()                             # it stopped, and what has its port is silent
                self.assertEqual(client_module.found_again(self.settings, client), "another")

    @unittest.skipIf(os.name == "nt", "a process that ended leaves nothing on Windows")
    def test_a_service_this_process_started_is_gone_once_it_ended(self):
        child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        self.addCleanup(child.wait)
        self.assertTrue(client_module._alive(child.pid))
        child.stdin.close()
        support.wait_until(lambda: not client_module._alive(child.pid))

    def test_the_service_is_given_no_folder_of_the_project_on_its_path(self):
        base = Path(self.record.parent).resolve()
        workspace, nested, plain, deps = (base / n for n in ("workspace", "workspace/api", "plain/sub", "deps"))
        for folder in (nested, plain, deps):
            folder.mkdir(parents=True)
        alone = support.repository(base / "alone", {"docs/a.md": "# A"})
        (workspace / "cortex.toml").write_text('theme = "none"\n', encoding="utf-8")
        ours = [str(support.ROOT / "memory"), str(support.ROOT / "core")]
        relative = os.path.relpath if support.ROOT.drive == base.drive else str      # none leads to another drive
        self.addCleanup(os.chdir, os.getcwd())
        for cwd, given in ((workspace, "."), (nested, ".."), (nested, str(workspace / "src")), (nested, str(nested)),
                           (plain, ".."), (plain, str(plain)), (alone / "docs", str(alone / "src"))):
            os.chdir(cwd)
            path = os.pathsep.join([relative(ours[0]), ours[1], given, str(deps)])
            with self.subTest(cwd=cwd.name, given=given), mock.patch.dict(os.environ, PYTHONPATH=path), \
                    mock.patch.object(client_module, "subprocess") as started:
                client_module._spawn(self.settings)
                self.assertEqual(started.Popen.call_args.kwargs["env"]["PYTHONPATH"].split(os.pathsep), [*ours, str(deps)])
                self.assertTrue(started.Popen.call_args.kwargs["stdout"].closed, "the log is the service's alone")

    def test_only_the_lock_s_holder_removes_a_record(self):
        self.assertIsNone(self.join(support.free_port(), locked=False))
        self.assertTrue(self.record.exists(), "another command may be starting a service")

    def test_a_record_no_service_answers_for_is_dropped(self):
        service = self.server(body=json.dumps({"instance": "another"}).encode())
        for port in (support.free_port(), service.server_port):
            self.assertIsNone(self.join(port))
            self.assertFalse(self.record.exists())


class RequestTest(ServerCase):
    def test_a_loopback_token_never_goes_through_a_proxy(self):
        proxy, service = self.server(status=502), self.server(body=json.dumps({"instance": "x"}).encode())
        with mock.patch.dict("os.environ", {"http_proxy": proxy.url, "no_proxy": "", "NO_PROXY": ""}):
            for base in (service.url, service.url.replace("127.0.0.1", "localhost")):
                self.assertEqual(Client(base, "secret").request("GET", "/v1/status"), {"instance": "x"})
            self.assertEqual(proxy.asked, [])
            # a team's server is reached as the machine's other addresses are
            with self.assertRaises(ClientError):
                Client("http://memory.example.test", "secret").request("GET", "/v1/status")
            self.assertEqual([path for _, path, _ in proxy.asked], ["http://memory.example.test/v1/status"])

    def test_a_token_is_never_sent_where_a_redirect_leads(self):
        elsewhere = self.server()
        service = self.server(status=302, headers={"Location": elsewhere.url + "/v1/status"})
        with self.assertRaises(ClientError) as caught:
            Client(service.url, "secret").request("GET", "/v1/status")
        self.assertEqual(caught.exception.status, 302)
        self.assertIn("redirects", str(caught.exception))
        self.assertEqual(elsewhere.asked, [])

    def test_an_answer_that_is_no_service_s_is_one_line(self):
        page, cut = self.server(body=b"<html>Welcome</html>"), self.server(headers={"Content-Length": "999"})
        for base in (page.url, cut.url, "http://127.0.0.1:port"):
            with self.subTest(base=base), self.assertRaisesRegex(ClientError, "as a cortex-memory service does"):
                Client(base, "secret").request("GET", "/v1/status")
        with self.assertRaisesRegex(ClientError, "is no URL"):
            Client("http://[::1", "secret")
        half = self.server(status=502, headers={"Content-Length": "999"})
        with self.assertRaises(ClientError) as failed:
            Client(half.url, "secret").request("GET", "/v1/status")
        self.assertEqual(failed.exception.status, 502)
        quoting = self.server(status=404, body=b'{"error": "no route for Bearer secret"}')
        with self.assertRaisesRegex(ClientError, "^no route for Bearer …$"):
            Client(quoting.url, "secret").request("GET", "/v1/status")


class CommandTest(ServerCase):
    """What the command refuses before it asks the server anything, and what it asks."""

    def run_cli(self, *args, **environ):
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as home, redirect_stdout(out), redirect_stderr(err), \
                mock.patch.dict(os.environ, {"CORTEX_MEMORY_HOME": home, "CORTEX_HOME": home, **environ}), \
                warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)       # of what an earlier test left to the collector
            return cli.main(list(args)), out.getvalue(), err.getvalue()

    def test_what_is_the_server_s_or_local_is_refused(self):
        server = self.server()
        url, tokens = {"CORTEX_MEMORY_URL": server.url}, {"CORTEX_MEMORY_TOKEN": "r", "CORTEX_MEMORY_INDEX_TOKEN": "i"}
        for args, environ, code, words in (
                (["status"], url, 1, "CORTEX_MEMORY_TOKEN"),
                (["--sparse", "off", "status"], {**url, **tokens}, 2, "CORTEX_MEMORY_SPARSE"),
                (["index", "--docs", "notes"], {**url, **tokens}, 2, "refused on a push"),
                (["index"], {**url, **tokens, "CORTEX_MEMORY_DOCS": "notes"}, 2, "refused on a push"),
                (["index", "--rebuild"], {**url, **tokens}, 2, "--rebuild is local")):
            with self.subTest(args=args, environ=sorted(environ)):
                got, _, err = self.run_cli(*args, **environ)
                self.assertEqual(got, code, err)
                self.assertIn(words, err)
        self.assertEqual(server.asked, [])

    def test_a_source_being_read_is_said_to_a_person(self):
        row = {"id": "example.test/docs", "ref": "main", "role": "service", "alias": "api", "answers": False, "done": 0,
               "total": None, "seconds_left": None, "error": ""}
        for given, said in (
                ({}, "[service @api]: compared with the index — it does not answer yet"),
                ({"done": 30, "total": 90, "seconds_left": 60}, "30 of 90 chunks, about 60 s left — it does not"),
                ({"done": 30, "total": 900, "seconds_left": 290, "answers": True}, "about 5 min left — it answers as it was"),
                ({"error": "no endpoint"}, "its last read failed: no endpoint")):
            line, = cli.reading_lines([{**row, **given}])
            self.assertIn(said, line)

    def test_a_source_dropped_is_asked_with_the_index_token(self):
        server = self.server(body=b'{"source": "x", "points": 3}')
        code, out, _ = self.run_cli("index", "--drop-source", "x", CORTEX_MEMORY_URL=server.url,
                                    CORTEX_MEMORY_TOKEN="r", CORTEX_MEMORY_INDEX_TOKEN="i")
        self.assertEqual((code, out), (0, "x: 3 points removed\n"))
        (method, path, headers), = server.asked
        self.assertEqual((method, path, headers["Authorization"]), ("POST", "/v1/drop", "Bearer i"))

    def test_a_repository_git_refuses_is_said_and_never_pushed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = support.repository(Path(folder) / "p", {"docs/a.md": "# A"}, origin="https://example.test/team/p.git")
            (root / ".git" / "config").write_text("[core", encoding="utf-8")
            server = self.server()
            with mock.patch.object(push.Path, "cwd", return_value=root):
                code, out, _ = self.run_cli("index", CORTEX_MEMORY_URL=server.url, CORTEX_MEMORY_INDEX_TOKEN="i",
                                            CORTEX_MEMORY_REF="main")
        self.assertEqual((code, server.asked), (0, []))
        self.assertIn("git cannot read this repository", out)

    def test_a_project_that_cannot_be_read_is_one_line(self):
        with mock.patch.object(push, "resolve", side_effect=SourceError("git cannot list the files of /x")):
            code, _, err = self.run_cli("index", CORTEX_MEMORY_URL="http://127.0.0.1:9", CORTEX_MEMORY_TOKEN="r")
        self.assertEqual((code, err), (1, "cortex-memory: git cannot list the files of /x\n"))


class OlderServerTest(ServerCase):
    def test_status_shows_a_server_of_1_11(self):
        row = {"id": "github.com/example/api", "ref": "main", "role": "", "alias": "", "cascade": 1, "docs": 2,
               "commit": "c" * 40, "indexed_at": "2026-12-29T00:00:00+00:00", "skipped": {}}
        server = self.server(body=json.dumps({
            "version": "0.1.2", "api": 1, "instance": "x", "mode": "server", "model": "m", "model_state": "ready",
            "sparse": "bm25-fr", "tasks": [], "collections": [{"name": "c", "model": "m", "points": 3, "current": True}],
            "sources": [row], "warnings": [], "disk": {"index": 1000, "models": 1000}}).encode())
        said = io.StringIO()
        with mock.patch.dict(os.environ, {"CORTEX_MEMORY_URL": server.url, "CORTEX_MEMORY_TOKEN": "read"}), \
                mock.patch.object(cli, "_sources", return_value=[]), redirect_stdout(said), redirect_stderr(said):
            self.assertEqual(cli.main(["status"]), 0, said.getvalue())
        self.assertIn("main: 1 cascade, 2 docs, at cccccccccccc, indexed 2026-12-29", said.getvalue())
        self.assertNotIn("change of model", said.getvalue())


class RetireTest(unittest.TestCase):
    def test_an_older_service_is_waited_for_until_it_left_the_store(self):
        with mock.patch.object(client_module, "stop", return_value=True), redirect_stderr(io.StringIO()), \
                mock.patch.object(client_module, "_alive", side_effect=[True, True, False]) as alive:
            client_module._retire(load({}), {"pid": 7, "version": "0.1.2"})
        self.assertEqual(alive.call_count, 3)


class StopTest(unittest.TestCase):
    def test_it_returns_once_the_service_left_and_says_when_it_does_not(self):
        record = {"pid": 4242, "instance": "one"}
        for left in (None, {"pid": 4343, "instance": "two"}):
            with self.subTest(left=left), mock.patch.multiple(
                    client_module, _record=mock.Mock(side_effect=[record, record, record, left]), _answers=mock.DEFAULT,
                    _alive=mock.Mock(return_value=True), time=mock.Mock(time=mock.Mock(return_value=0.0))), \
                    mock.patch.object(client_module.os, "kill") as kill:
                self.assertTrue(client_module.stop(load({})))
                self.assertEqual(client_module._record.call_count, 4)
            kill.assert_called_once_with(4242, client_module.signal.SIGTERM)
        with mock.patch.multiple(client_module, _record=mock.Mock(return_value=record), _answers=mock.DEFAULT,
                                 _alive=mock.Mock(return_value=True), STOP_TIMEOUT=0.05), \
                mock.patch.object(client_module.os, "kill"), self.assertRaisesRegex(ClientError, "4242, did not stop"):
            client_module.stop(load({}))


@support.requires_service
class RelayTest(unittest.TestCase):
    """What the relay does of a request that fails, its service and the SDK's server being the test's."""

    KEY = {"CORTEX_MEMORY_EMBEDDER": "openai-compatible", "CORTEX_MEMORY_EMBEDDER_URL": "https://e.example.test/v1",
           "CORTEX_MEMORY_EMBEDDER_MODEL": "m"}

    def relay(self, *joined, there=True, **settings):
        """Its status tool, ``joined`` what each join gives it; ``there``, whether the first still answers for itself."""
        import asyncio

        from cortex_memory import relay
        tools, server = {}, mock.Mock()
        server.tool.side_effect = lambda **_: lambda work: tools.setdefault(work.__name__, work)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.joins = mock.Mock(side_effect=joined)
        for target, name, value in ((relay, "connect", self.joins), (client_module, "connect", self.joins),
                                    (client_module, "_answers", mock.Mock(return_value=there or None)),
                                    (client_module, "_alive", mock.Mock(return_value=True)),
                                    (client_module, "_record", mock.Mock(return_value={"instance": "x"})),
                                    (__import__("mcp.server.mcpserver").server.mcpserver, "MCPServer", mock.Mock(return_value=server))):
            patched = mock.patch.object(target, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        relay.run(load({"CORTEX_MEMORY_HOME": folder.name, **settings}), Path(folder.name))

        def ask():
            try:
                return asyncio.run(tools["status"]())
            except Exception as error:
                return str(error)
        return ask

    @staticmethod
    def service(*answers):
        return mock.Mock(record={"pid": 1, "instance": "x"}, **{"request.side_effect": answers})

    def test_it_joins_again_a_local_service_that_is_gone_and_asks_no_other_twice(self):
        gone, slow = ClientError(0, "no answer"), ClientError(client_module.TIMEOUT, "too slow")
        answers, url = {"model": "m"}, {"CORTEX_MEMORY_URL": "https://memory.example"}
        for given, settings, said, joins, asked in (([gone, answers], {}, answers, 2, 2), ([slow], {}, "too slow", 1, 1),
                                                    ([ClientError(400, "refused")], {}, "refused", 1, 1),
                                                    ([gone], url, "no answer", 1, 1)):
            with self.subTest(said=said, **settings):
                service = self.service(*given)
                self.assertEqual(self.relay(service, service, **settings)(), said)
                self.assertEqual((self.joins.call_count, service.request.call_count), (joins, asked))
        client_module._answers.assert_not_called()             # a server's address is its user's choice

    def test_it_finds_its_service_again_before_each_call(self):
        with mock.patch.dict(os.environ, {"OURS": "sk-SECRET"}):
            for settings in ({}, {**self.KEY, "CORTEX_MEMORY_EMBEDDER_KEY_ENV": "OURS"}):
                with self.subTest(**settings):
                    first, found = self.service({}), self.service({"model": "m"}, {"model": "m"})
                    self.assertEqual(self.relay(first, found, there=False, **settings)(), {"model": "m"})
                    self.assertEqual((first.request.call_count, found.request.call_count), (0, 1))
                    self.assertEqual(self.relay(first, ClientError(0, "it did not start"), there=False, **settings)(),
                                     "it did not start")
                    first.request.assert_not_called()
                    ask = self.relay(first, **settings)
                    client_module._answers.side_effect = ClientError(client_module.TIMEOUT, "too slow")
                    self.assertEqual((ask() == "too slow", first.request.call_count), (True, 0) if settings else (False, 1),
                                     "a slow one is given all but a key")

    def test_a_key_that_changed_in_its_file_is_the_one_sent(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        key, service = Path(folder.name) / "key", self.service({}, {}, {})
        key.write_text("sk-old", encoding="utf-8")
        ask = self.relay(service, **self.KEY, CORTEX_MEMORY_EMBEDDER_KEY_FILE=str(key))
        ask()
        key.write_text("sk-new", encoding="utf-8")
        ask()
        self.assertEqual([call.args[2]["model"]["key"] for call in service.request.call_args_list], ["sk-old", "sk-new"])
        key.unlink()
        self.assertIn("cannot be read", ask())
        self.assertEqual(service.request.call_count, 2)

if __name__ == "__main__":
    unittest.main()
