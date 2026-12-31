"""What the component's service tests share: the environment of a service run from source, git
fixtures, and a free port. The test embedder is hashed and deterministic: no model is downloaded."""

import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "memory"))
sys.path.insert(0, str(ROOT / "core"))

NEEDS = ("mcp", "uvicorn", "starlette", "qdrant_client")
MISSING = [name for name in NEEDS if importlib.util.find_spec(name) is None]
requires_service = unittest.skipIf(MISSING, f"the service needs {', '.join(MISSING)}: install the component")


def environ(home: Path, **extra) -> dict:
    env = dict(os.environ)
    for name in list(env):
        if name.startswith("CORTEX_MEMORY_"):
            del env[name]
    env.update(
        PYTHONPATH=os.pathsep.join([str(ROOT / "memory"), str(ROOT / "core")]),
        CORTEX_MEMORY_HOME=str(home), CORTEX_MEMORY_TESTING="1", CORTEX_MEMORY_EMBEDDER="testing",
        CORTEX_HOME=str(home / "cortex-home"), PYTHONUTF8="1",
    )
    env.update({k: str(v) for k, v in extra.items()})
    return env


def command(*args: str) -> list:
    return [sys.executable, "-m", "cortex_memory", *args]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def request(url: str, *, method: str = "GET", body=None, token: str = "", headers=None, timeout: float = 30.0):
    """(status, decoded JSON or text) — never raises on an HTTP status."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json, text/event-stream")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw, status = response.read().decode(), response.status
    except urllib.error.HTTPError as error:
        raw, status = error.read().decode(), error.code
    except (urllib.error.URLError, OSError) as error:
        return 0, str(error)
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
                          env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.test",
                                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.test"))
    return done.stdout.strip()


def write(root: Path, files: dict) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def repository(root: Path, files: dict, *, origin: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    write(root, files)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "first")
    if origin:
        git(root, "remote", "add", "origin", origin)
    return root


def with_remote(base: Path, files: dict) -> Path:
    """A bare remote and a checkout of it, at one commit on main."""
    bare = base / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    work = repository(base / "work", files, origin=str(bare))
    git(work, "push", "-q", "origin", "main")
    git(work, "remote", "set-head", "origin", "main")
    return work


def wait_until(check, timeout: float = 60.0, step: float = 0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        found = check()
        if found:
            return found
        time.sleep(step)
    raise AssertionError("timed out waiting")


def alive(pid: int) -> bool:
    if os.name == "nt":                               # there, signal 0 is a Ctrl+C, which most are not sent
        from cortex_memory.client import _alive
        return _alive(pid)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def stop(pid: int) -> None:
    if pid and alive(pid):
        try:
            os.kill(pid, 15)
        except OSError:
            return
        try:
            wait_until(lambda: not alive(pid), timeout=15)
        except AssertionError:
            os.kill(pid, 9)
