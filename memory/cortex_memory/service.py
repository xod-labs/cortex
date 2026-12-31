"""The service (ADR-016 §3.8): MCP at ``/mcp``, the tools an agent sees, and the indexing API at
``/v1/``, over HTTP.

**Locally** it binds ``127.0.0.1`` on a free port, writes ``service.json`` — its address, its
bearer token, its instance id, mode 0600 — and stops after 30 minutes without a request. Every
request carries the token; one whose ``Host`` is not the loopback address and port, or which
carries an ``Origin``, is refused: a web page cannot reach the service through the browser.

**As a server** — the image — it refuses to listen beyond the loopback without two tokens:
``CORTEX_MEMORY_TOKEN`` opens ``/mcp`` and the reads of ``/v1/``, ``CORTEX_MEMORY_INDEX_TOKEN``
opens all of ``/v1/`` too. A request carrying an ``Origin`` is still refused.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import secrets
import signal
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from cortex_core.vectors import VectorStoreError

from . import __version__
from .embedders import EmbedderError
from .engine import API_VERSION, INDEXING, Engine, Refused, write_json
from .settings import Settings, shared_settings
from .sources import SourceError
from .transport import loopback

IDLE_STOP = 30 * 60.0                     # a local service stops after 30 minutes without a request
DEFAULT_PORT = 6390                       # the image's
#: The paths a read token opens: the MCP endpoint, and the reads the relay and the CLI make.
READ_PATHS = ("/mcp", "/v1/search", "/v1/status")
#: What the store or the embedder behind the service failed at: 502, with its message. A source the
#: request names that cannot be read is the request's: 400.
BACKENDS = (VectorStoreError, EmbedderError)


def _json(status: int, body: Any):
    from starlette.responses import JSONResponse
    return JSONResponse(body, status_code=status)


class Guard:
    """Every request's checks, before any route — ``/mcp`` and ``/v1/`` alike (§3.8)."""

    def __init__(self, app, *, local_token: str = "", read_token: str = "", index_token: str = "",
                 hosts: Optional[List[str]] = None, touch=None):
        self.app = app
        self.local_token = local_token
        self.read_token = read_token
        self.index_token = index_token
        self.hosts = [h.lower() for h in (hosts or [])]
        self.touch = touch

    @staticmethod
    def _same(given: str, expected: str) -> bool:
        return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        path = scope.get("path", "")
        refusal = self.refuse(headers, path)
        if refusal:
            status, message = refusal
            response = _json(status, {"error": message})
            return await response(scope, receive, send)
        if self.touch:
            self.touch()
        return await self.app(scope, receive, send)

    def refuse(self, headers: Dict[str, str], path: str):
        if "origin" in headers:
            return 403, "a request carrying an Origin header is refused: the service is not for browsers"
        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        if self.local_token:
            if headers.get("host", "").lower() not in self.hosts:
                return 403, "the Host header is not the service's loopback address"
            if not self._same(token, self.local_token):
                return 401, "the bearer token of service.json is required"
            return None
        if self._same(token, self.index_token):
            return None
        if self._same(token, self.read_token):
            if path == "/mcp" or path.startswith("/mcp/") or path in READ_PATHS:
                return None
            return 403, "the read token opens /mcp and the reads; indexing needs the index token"
        return 401, "a bearer token is required: CORTEX_MEMORY_TOKEN, or the index token"


# -- the MCP tools -----------------------------------------------------------------------------

def mcp_app(engine: Engine, *, hosts: Optional[List[str]]):
    """The MCP server, streamable HTTP at ``/mcp``. Nothing an agent sees writes."""
    import anyio
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.transport_security import TransportSecuritySettings

    from . import __version__

    server = MCPServer("cortex-memory", version=__version__,
                       instructions="Search the spec, the team's layers, the services and the docs by meaning.")

    async def answer(work) -> Any:
        try:
            return await anyio.to_thread.run_sync(work)
        except (Refused, SourceError, *BACKENDS) as error:         # another error's text stays out of the answer
            raise ToolError(str(error)) from None

    @server.tool(description="Search the indexed sources by meaning. `sources` names the sources to search "
                             "in — each {id, ref, root, kind, role, alias}; `classes` is cascade, docs or both. " + INDEXING)
    async def search(query: str, sources: List[Dict[str, Any]], limit: int = 8,
                     classes: List[str] = []) -> Dict[str, Any]:     # noqa: B006 — a schema default
        return await answer(lambda: engine.search(query, sources, limit=limit, classes=classes))

    @server.tool(description="The engine's version, model, and per source its points per class.")
    async def status(sources: List[Dict[str, Any]] = []) -> Dict[str, Any]:   # noqa: B006
        return await answer(lambda: engine.status(sources))

    # Set here, never left to the SDK's default, which differs between its server classes (§3.8).
    if hosts:
        security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=list(hosts),
                                             allowed_origins=[])
    else:
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return server.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True,
                                      transport_security=security)


# -- the indexing API --------------------------------------------------------------------------

def v1_routes(engine: Engine):
    import anyio
    from starlette.routing import Route

    async def body_of(request) -> Dict[str, Any]:
        try:
            data = await request.json()
        except (ValueError, UnicodeDecodeError):
            raise Refused("the body is JSON") from None
        if not isinstance(data, dict):
            raise Refused("the body is a JSON object")
        return data

    def handler(work):
        async def endpoint(request):
            try:
                return await work(request)
            except Refused as error:
                return _json(error.status, {"error": str(error)})
            except SourceError as error:
                return _json(400, {"error": str(error)})
            except BACKENDS as error:
                return _json(502, {"error": str(error)})
        return endpoint

    async def status(request):
        if request.query_params.get("brief"):                 # here, not in a thread: searches may hold them all
            return _json(200, engine.brief())
        data = await body_of(request) if request.method == "POST" else {}
        return _json(200, await anyio.to_thread.run_sync(
            lambda: engine.status(data.get("sources") or [], model=data.get("model"))))

    async def search(request):
        data = await body_of(request)
        return _json(200, await anyio.to_thread.run_sync(lambda: engine.search(
            data.get("query", ""), data.get("sources") or [], limit=data.get("limit", 8),
            classes=data.get("classes") or [], model=data.get("model"))))

    async def index(request):
        data = await body_of(request)
        task = engine.index_local(str(data.get("project", "")), data.get("sources") or [],
                                  docs=data.get("docs"), rebuild=bool(data.get("rebuild")), model=data.get("model"))
        return _json(202, task.view())

    async def sections(request):
        source = request.query_params.get("source", "")
        return _json(200, await anyio.to_thread.run_sync(lambda: engine.sections(source)))

    async def push(request):
        data = await body_of(request)
        task = await anyio.to_thread.run_sync(lambda: engine.push(data))
        return _json(202, task.view())

    async def task(request):
        return _json(200, engine.task(request.path_params["task"]).view())

    async def drop(request):
        data = await body_of(request)
        return _json(200, await anyio.to_thread.run_sync(lambda: engine.drop_source(str(data.get("source", "")))))

    async def drop_stale(request):
        data = await body_of(request)
        return _json(200, await anyio.to_thread.run_sync(lambda: engine.drop_stale(model=data.get("model"))))

    return [
        Route("/v1/status", handler(status), methods=["GET", "POST"]),
        Route("/v1/search", handler(search), methods=["POST"]),
        Route("/v1/index", handler(index), methods=["POST"]),
        Route("/v1/sections", handler(sections), methods=["GET"]),
        Route("/v1/push", handler(push), methods=["POST"]),
        Route("/v1/tasks/{task}", handler(task), methods=["GET"]),
        Route("/v1/drop", handler(drop), methods=["POST"]),
        Route("/v1/drop-stale", handler(drop_stale), methods=["POST"]),
    ]


def build_app(engine: Engine, *, hosts: Optional[List[str]], local_token: str = "", read_token: str = "",
              index_token: str = "", touch=None):
    app = mcp_app(engine, hosts=hosts)
    app.router.routes[0:0] = v1_routes(engine)
    return Guard(app, local_token=local_token, read_token=read_token, index_token=index_token,
                 hosts=hosts, touch=touch)


# -- running it --------------------------------------------------------------------------------

def service_file(settings: Settings) -> Path:
    return settings.home / "service.json"


def serve(settings: Settings, *, host: str = "127.0.0.1", port: Optional[int] = None,
          idle: float = IDLE_STOP) -> int:
    """Run the service in the foreground: locally without tokens, as a server with both."""
    import uvicorn

    server_mode = bool(settings.token or settings.index_token)
    if server_mode and not (settings.token and settings.index_token):
        print("cortex-memory serve: a server needs both tokens, CORTEX_MEMORY_TOKEN and "
              "CORTEX_MEMORY_INDEX_TOKEN (or their _FILE)", file=sys.stderr)
        return 2
    if not server_mode and not loopback(host):
        print(f"cortex-memory serve: refusing to listen on {host} without the two tokens — set "
              "CORTEX_MEMORY_TOKEN and CORTEX_MEMORY_INDEX_TOKEN", file=sys.stderr)
        return 2
    if server_mode and settings.token == settings.index_token:
        print("cortex-memory serve: the read token and the index token must differ", file=sys.stderr)
        return 2
    settings.home.mkdir(parents=True, exist_ok=True)

    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, DEFAULT_PORT if port is None and server_mode else (port or 0)))
    except OSError as error:
        print(f"cortex-memory serve: cannot listen on {host}:{port}: {error.strerror}", file=sys.stderr)
        return 2
    sock.listen(128)
    bound = sock.getsockname()[1]

    engine = Engine(settings, server=server_mode)
    engine.open()
    last = [time.time()]

    def touch():
        last[0] = time.time()

    token = "" if server_mode else secrets.token_urlsafe(32)
    hosts = None if server_mode else [f"127.0.0.1:{bound}", f"localhost:{bound}"]
    app = build_app(engine, hosts=hosts, local_token=token, read_token=settings.token,
                    index_token=settings.index_token, touch=touch)
    config = uvicorn.Config(app, log_level=os.environ.get("CORTEX_MEMORY_LOG", "warning"), lifespan="on",
                            timeout_graceful_shutdown=5)
    server = uvicorn.Server(config)
    # uvicorn raises a caught signal again once it stopped, which would skip the cleanup below:
    # the service takes the signals itself, and stops as uvicorn would.
    server.capture_signals = contextlib.nullcontext

    def stop(*_):
        server.should_exit = True

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop)
    record = service_file(settings)
    if not server_mode:
        write_json(record, {"pid": os.getpid(), "port": bound, "token": token, "instance": engine.instance,
                            "version": __version__, "api": API_VERSION,
                            "shared": shared_settings(settings)}, mode=0o600)
    engine.load()

    def watch():
        while not server.should_exit:
            time.sleep(min(5.0, idle / 4))
            if not server_mode and not engine.working and time.time() - last[0] > idle:
                server.should_exit = True

    threading.Thread(target=watch, name="cortex-memory-idle", daemon=True).start()
    print(f"cortex-memory {'server' if server_mode else 'service'} on {host}:{bound}", file=sys.stderr, flush=True)
    try:
        server.run(sockets=[sock])
    finally:
        if not server_mode:
            try:
                current = json.loads(record.read_text(encoding="utf-8"))
                if current.get("pid") == os.getpid() and current.get("instance") == engine.instance:
                    record.unlink()
            except (OSError, ValueError):
                pass
        engine.close()
    return 0
