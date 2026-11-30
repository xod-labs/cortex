"""``cortex-memory mcp`` — the agent's tools over stdio, for an IDE that declares them by hand
(ADR-016 §3.8). A relay: stdio on one side, the service on the other, so an IDE holding it open
never holds the store. It resolves the project's sources from the folder the IDE starts it in, and
sends them with every call.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from .client import connect
from .settings import Settings


def run(settings: Settings, cwd: Path) -> int:
    import anyio
    from mcp.server.mcpserver import MCPServer

    from . import __version__
    from .push import narrow, resolve, wire

    _, items = resolve(cwd, settings.sources)
    client = connect(settings)               # joins the service, or starts it, now: not at the first call

    def sources(layers=(), services=()) -> List[Dict[str, str]]:
        return [wire(i) for i in narrow(items, layers, services)]

    server = MCPServer("cortex-memory", version=__version__,
                       instructions="Search this project's spec, team layers, services and docs by meaning.")

    @server.tool(description="Search this project's sources by meaning. `layers` narrows to spec, team, "
                             "service, developer or docs; `services` to services by alias; `classes` to "
                             "cascade or docs.")
    async def search(query: str, limit: int = 8, classes: List[str] = [], layers: List[str] = [],   # noqa: B006
                     services: List[str] = []) -> Dict[str, Any]:                                  # noqa: B006
        body = {"query": query, "limit": limit, "classes": classes, "sources": sources(layers, services)}
        return await anyio.to_thread.run_sync(lambda: client.request("POST", "/v1/search", body, timeout=600.0))

    @server.tool(description="The engine's version, model, and this project's sources with their points.")
    async def status() -> Dict[str, Any]:
        return await anyio.to_thread.run_sync(
            lambda: client.request("POST", "/v1/status", {"sources": sources()}))

    server.run("stdio")
    return 0
