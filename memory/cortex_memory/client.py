"""The service's clients (ADR-016 §3.8): every command but ``serve``.

Locally, a command joins the service through ``service.json``, and starts it, detached, when none
answers. Checking, starting and waiting happen under an exclusive lock that the system holds on
``service.lock`` and releases when its holder dies: of several commands started at once, one starts
the service and the others join it. A ``service.json`` whose process is gone, or whose service does
not answer ``status`` with its token and instance id, is stale: it is removed, and a service started.

With ``CORTEX_MEMORY_URL`` set, every command is that server's client, and nothing local starts.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

from .settings import Settings

START_TIMEOUT = 120.0
POLL = 0.5


class ClientError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@contextlib.contextmanager
def file_lock(path: Path):
    """An exclusive lock the system holds, and drops when its process dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:                    # LK_LOCK gives up after ten seconds: try again
                    continue
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


class Client:
    def __init__(self, base: str, token: str, index_token: str = "", *, server: bool = False):
        self.base = base.rstrip("/")
        self.token = token
        self.index_token = index_token or token
        self.server = server

    def request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, *,
                index: bool = False, timeout: float = 60.0) -> Any:
        token = self.index_token if index else self.token
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8") or "null")
        except urllib.error.HTTPError as error:
            try:
                message = json.loads(error.read().decode("utf-8")).get("error", error.reason)
            except (ValueError, AttributeError):
                message = str(error.reason)
            raise ClientError(error.code, message) from None
        except (urllib.error.URLError, OSError) as error:
            reason = getattr(error, "reason", error)
            raise ClientError(0, f"the service at {self.base} does not answer: {reason}") from None

    def wait(self, task: Dict[str, Any], *, index: bool = False, echo=None) -> Dict[str, Any]:
        """Follow a task until it ends — a push takes minutes, longer than a proxy waits (§3.4)."""
        shown = -1
        while task["state"] == "running":
            time.sleep(POLL)
            task = self.request("GET", f"/v1/tasks/{task['id']}", index=index)
            if echo and task.get("total") and task["done"] != shown:
                shown = task["done"]
                echo(f"  {task['done']}/{task['total']}")
        return task


# -- the local service -------------------------------------------------------------------------

def _record(settings: Settings) -> Optional[Dict[str, Any]]:
    try:
        return json.loads((settings.home / "service.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _answers(record: Dict[str, Any]) -> Optional[Client]:
    client = Client(f"http://127.0.0.1:{record.get('port')}", str(record.get("token", "")))
    try:
        status = client.request("GET", "/v1/status", timeout=5.0)
    except ClientError:
        return None
    return client if status.get("instance") == record.get("instance") else None


def _join(settings: Settings, *, locked: bool) -> Optional[Client]:
    record = _record(settings)
    if record is None:
        return None
    if _alive(int(record.get("pid", 0))):
        client = _answers(record)
        if client is not None:
            return client
    if locked:                            # only the lock's holder removes it: a service may be starting
        with contextlib.suppress(OSError):
            (settings.home / "service.json").unlink()                 # stale: removed
    return None


def _spawn(settings: Settings) -> subprocess.Popen:
    log = open(settings.home / "service.log", "ab")
    env = dict(os.environ, CORTEX_MEMORY_HOME=str(settings.home))
    for attr, var in (("docs", "CORTEX_MEMORY_DOCS"),):
        value = getattr(settings, attr)
        if value is not None:
            env[var] = os.pathsep.join(value)
    kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200                    # DETACHED, NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen([sys.executable, "-m", "cortex_memory", "serve"], stdin=subprocess.DEVNULL,
                            stdout=log, stderr=log, env=env, **kwargs)


def local(settings: Settings) -> Client:
    """Join the local service, or start it: one service, whatever the number of commands."""
    settings.home.mkdir(parents=True, exist_ok=True)
    client = _join(settings, locked=False)
    if client is not None:
        return client
    with file_lock(settings.home / "service.lock"):
        client = _join(settings, locked=True)    # another command started it while this one waited
        if client is not None:
            return client
        child = _spawn(settings)
        deadline = time.time() + START_TIMEOUT
        while time.time() < deadline:
            record = _record(settings)
            if record and record.get("pid") == child.pid:
                client = _answers(record)
                if client is not None:
                    return client
            if child.poll() is not None:
                break
            time.sleep(0.1)
        tail = ""
        with contextlib.suppress(OSError):
            tail = (settings.home / "service.log").read_text(encoding="utf-8", errors="replace")[-2000:]
        raise ClientError(0, f"the local service did not start; its log, {settings.home / 'service.log'}, "
                             f"ends with:\n{tail}")


def connect(settings: Settings) -> Client:
    if settings.url:
        if not (settings.token or settings.index_token):
            raise ClientError(0, "CORTEX_MEMORY_URL is set: its read token, CORTEX_MEMORY_TOKEN, or its index "
                                 "token, CORTEX_MEMORY_INDEX_TOKEN, is needed (or their _FILE)")
        return Client(settings.url, settings.token or settings.index_token, settings.index_token, server=True)
    return local(settings)
