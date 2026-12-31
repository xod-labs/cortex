"""``cortex-memory mcp`` — the agent's tools over stdio, for an IDE that declares them by hand
(ADR-016 §3.8). A relay: stdio on one side, the service on the other, so an IDE holding it open
never holds the store. It resolves the project's sources from the folder the IDE starts it in, and
sends them with every call.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from .client import ClientError, connect, found_again, named
from .engine import INDEXING
from .settings import Settings, SettingsError


def run(settings: Settings, cwd: Path) -> int:
    import anyio
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError

    from . import __version__
    from .push import narrow, resolve, wire

    _, items = resolve(cwd, settings.sources)
    named(settings)                          # a key that cannot be read is said now
    held = [connect(settings)]               # joins the service, or starts it, now: not at the first call

    def request(path: str, body: Dict[str, Any], timeout: float) -> Any:
        body.update(named(settings))         # now: a key's file may hold another since
        service = held[0] = found_again(settings, held[0], key="key" in body.get("model", {}))
        try:
            return service.request("POST", path, body, timeout=timeout)
        except ClientError as error:
            if error.status or settings.url:
                raise
        service = held[0] = connect(settings)                                      # it stopped just now
        return service.request("POST", path, body, timeout=timeout)

    async def ask(path: str, body: Dict[str, Any], timeout: float) -> Any:
        try:
            return await anyio.to_thread.run_sync(lambda: request(path, body, timeout))
        except (ClientError, SettingsError) as error:
            raise ToolError(str(error)) from None

    def sources(layers=(), services=()) -> List[Dict[str, Any]]:
        return [wire(i, settings.docs) for i in narrow(items, layers, services)]

    server = MCPServer("cortex-memory", version=__version__,
                       instructions="Search this project's spec, team layers, services and docs by meaning.")

    @server.tool(description="Search this project's sources by meaning. `layers` narrows to spec, team, "
                             "service, developer or docs; `services` to services by alias; `classes` to "
                             "cascade or docs. " + INDEXING)
    async def search(query: str, limit: int = 8, classes: List[str] = [], layers: List[str] = [],   # noqa: B006
                     services: List[str] = []) -> Dict[str, Any]:                                  # noqa: B006
        body = {"query": query, "limit": limit, "classes": classes, "sources": sources(layers, services)}
        return await ask("/v1/search", body, 600.0)

    @server.tool(description="The engine's version, model, and this project's sources with their points.")
    async def status() -> Dict[str, Any]:
        return await ask("/v1/status", {"sources": sources()}, 60.0)

    server.run("stdio")
    return 0
