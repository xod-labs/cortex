"""The service's clients (ADR-016 §3.8): every command but ``serve``.

Locally, a command joins the service through ``service.json``, and starts it, detached, when none
answers. Checking, starting and waiting happen under an exclusive lock that the system holds on
``service.lock`` and releases when its holder dies: of several commands started at once, one starts
the service and the others join it. A ``service.json`` whose process is gone, or whose service does
not answer ``status`` with its token and instance id, is stale: it is removed, and a service started.
One whose service runs but is slow to answer is not: it holds the store, and none could replace it.
A service of an older version, which an update leaves running, is stopped and replaced; a newer one is joined.

With ``CORTEX_MEMORY_URL`` set, every command is that server's client, and nothing local starts.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, Optional

import cortex_core

from .engine import API_VERSION
from .settings import SECRETS, SETTINGS, Settings, model_of, shared_settings
from .sources import repository_root
from .transport import opener

START_TIMEOUT = 120.0
STOP_TIMEOUT = 30.0
LEAVE_TIMEOUT = 10.0                      # a service gives its record back, then closes the store
POLL = 0.5
PING_TIMEOUT = 5.0
TIMEOUT = 408                             # a ClientError's status when a service is there, but slow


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
        self.record: Dict[str, Any] = {}     # of a local service, what names it: its instance, its process
        try:
            self._opener = opener(self.base)
        except ValueError:                                       # an IPv6 address left open
            raise ClientError(0, f"{self.base} is no URL of a cortex-memory service") from None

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
            with self._opener.open(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8") or "null")
        except urllib.error.HTTPError as error:
            try:
                message = json.loads(error.read().decode("utf-8")).get("error", error.reason)
            except (ValueError, AttributeError, OSError, http.client.HTTPException):     # a page, or half an answer
                message = str(error.reason)
            message = str(message).replace(token, "…") if token else message      # a server may quote the header
            if 300 <= error.code < 400:
                message = f"{self.base} answered {error.code}: give CORTEX_MEMORY_URL the address it redirects to"
            raise ClientError(error.code, message) from None
        except (urllib.error.URLError, OSError) as error:
            reason = getattr(error, "reason", error)
            if isinstance(reason, TimeoutError):
                raise ClientError(TIMEOUT, f"the service at {self.base} did not answer in {timeout:.0f} seconds") from None
            raise ClientError(0, f"the service at {self.base} does not answer: {reason}") from None
        except (ValueError, http.client.HTTPException):          # a page, half an answer, a port that is none
            raise ClientError(0, f"{self.base} does not answer as a cortex-memory service does") from None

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
    with contextlib.suppress(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)              # one that this process started, and that ended, is there until then
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _answers(record: Dict[str, Any]) -> Optional[Client]:
    """The record's service, once it answered for it; a ``ClientError`` when it is there, but slow."""
    client = Client(f"http://127.0.0.1:{record.get('port')}", str(record.get("token", "")))
    client.record = record
    try:
        status = client.request("GET", "/v1/status?brief=1", timeout=PING_TIMEOUT)
    except ClientError as error:
        if error.status == TIMEOUT:
            raise ClientError(TIMEOUT, f"the local service, process {record.get('pid')}, runs but did not answer in "
                                       f"{PING_TIMEOUT:.0f} seconds: try again, or stop that process") from None
        return None
    return client if status.get("instance") == record.get("instance") else None


def found_again(settings: Settings, client: Client, *, key: bool = False) -> Client:
    """The service that ``client`` joined, once it answered for itself. One that is gone is joined, or started,
    again; one that runs is kept, whatever its version, and slow, is given all but a ``key``."""
    if settings.url:
        return client
    current = _record(settings) or {}            # a service that stops takes its record with it
    if current.get("instance") == client.record.get("instance") and _alive(int(client.record.get("pid", 0))):
        try:
            if _answers(client.record) is not None:
                return client
        except ClientError:
            if key:
                raise
            return client
    return connect(settings)


def _join(settings: Settings, *, locked: bool) -> Optional[Client]:
    record = _record(settings)
    if record is None:
        return None
    if _alive(int(record.get("pid", 0))):
        client = _answers(record)
        if client is not None and _older(record):
            if not locked:
                return None
            _retire(settings, record)
        elif client is not None:
            _compare(settings, record)
            return client
    if locked:                            # only the lock's holder removes it: a service may be starting
        with contextlib.suppress(OSError):
            (settings.home / "service.json").unlink()                 # stale: removed
    return None


def _older(record: Dict[str, Any]) -> bool:
    """Whether the service speaks an earlier API: it would ignore what this command asks."""
    api = record.get("api")
    return not isinstance(api, int) or api < API_VERSION


def _retire(settings: Settings, record: Dict[str, Any]) -> None:
    """Stop an older service, and wait until it left the store. What it was indexing, the next one takes up."""
    print(f"cortex-memory: the local service is an older version, {record.get('version')}: it is replaced", file=sys.stderr)
    stop(settings)
    deadline = time.time() + LEAVE_TIMEOUT
    while _alive(int(record["pid"])) and time.time() < deadline:
        time.sleep(0.1)


def _compare(settings: Settings, record: Dict[str, Any]) -> None:
    """Say that the service runs with other settings than this command's, of those its models share; never
    replace it, since an IDE may be using it."""
    running, wanted = record.get("shared"), shared_settings(settings)  # 1.11 reads "settings": all of them
    if not isinstance(running, dict) or running == wanted:
        return
    names = {attr: var for attr, var, _, _ in SETTINGS}
    changed = ", ".join(names[a] for a in wanted if running.get(a) != wanted[a])
    print(f"cortex-memory: the local service runs with other settings than this command's ({changed}), and "
          "keeps them until it stops: run `cortex-memory stop`, then this command again", file=sys.stderr)


def stop(settings: Settings) -> bool:
    """Stop the local service; ``False`` when none runs. The next command starts it again."""
    record = _record(settings)
    if record is None or not _alive(int(record.get("pid", 0))) or _answers(record) is None:
        return False                      # the pid is signalled only once its service answered for it
    pid = int(record["pid"])
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.time() + STOP_TIMEOUT
    while time.time() < deadline:
        current = _record(settings)
        if not _alive(pid) or current is None or current.get("instance") != record.get("instance"):
            return True
        time.sleep(0.1)
    raise ClientError(0, f"the local service, process {pid}, did not stop in {STOP_TIMEOUT:.0f} seconds")


def _spawn(settings: Settings) -> subprocess.Popen:
    env = dict(os.environ, CORTEX_MEMORY_HOME=str(settings.home))
    for name in SECRETS:                  # a server's tokens, which would make a server of the service
        env.pop(name, None)
        env.pop(f"{name}_FILE", None)
    for attr, var, _, _ in SETTINGS:             # a flag of this command is a variable of its service
        if attr in settings.explicit and attr not in ("home", "url"):
            value = getattr(settings, attr)
            env[var] = os.pathsep.join(value) if isinstance(value, list) else str(value)
    if settings.models:
        env["CORTEX_MEMORY_MODELS"] = settings.models
    # Neither run in the command's folder, a project's, nor reading its modules: -P keeps the
    # folder off the import path, where a project's own secrets.py would be the service's. Nor from
    # PYTHONPATH, which a project's environment sets: its folders are left out, and what is relative to
    # where the command runs, but for this command's own.
    from .push import project_root                                             # it imports this module
    projects = {project_root(Path.cwd()), repository_root(Path.cwd()) or Path.cwd().resolve()}
    ours = {Path(file).parents[1].resolve() for file in (__file__, cortex_core.__file__)}
    paths = [Path(p) for p in env.pop("PYTHONPATH", "").split(os.pathsep) if p]
    env["PYTHONPATH"] = os.pathsep.join(str(p.resolve()) for p in paths if p.resolve() in ours or (
        p.is_absolute() and projects.isdisjoint((p.resolve(), *p.resolve().parents))))
    kwargs: Dict[str, Any] = {"cwd": str(settings.home)}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200                    # DETACHED, NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    with open(settings.home / "service.log", "ab") as log:
        return subprocess.Popen([sys.executable, "-P", "-m", "cortex_memory", "serve"],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env, **kwargs)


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
            # Under the lock, a new record is the new service's. Its process id says nothing: in a
            # virtual environment of Windows, python.exe starts the interpreter as another process.
            if record:
                with contextlib.suppress(ClientError):              # there, but slow: asked again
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


def named(settings: Settings) -> Dict[str, Any]:
    """What a call says of its model: all that loading it takes. Its key goes to the service of this
    machine alone, behind its token (§9). A server chooses its own, and is told none."""
    if settings.url:
        return {}
    return {"model": {name: value for name, value in asdict(model_of(settings)).items() if value}}


def connect(settings: Settings) -> Client:
    if settings.url:
        if not (settings.token or settings.index_token):
            raise ClientError(0, "CORTEX_MEMORY_URL is set: its read token, CORTEX_MEMORY_TOKEN, or its index "
                                 "token, CORTEX_MEMORY_INDEX_TOKEN, is needed (or their _FILE)")
        return Client(settings.url, settings.token or settings.index_token, settings.index_token, server=True)
    return local(settings)
