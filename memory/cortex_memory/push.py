"""The project's sources, as a client sends them, and the push to a server (ADR-016 §3.4).

A push sends committed text only: each file is read from the commit pushed, never from the
working tree. A source is pushed only when its checkout's ``HEAD`` is its ref's commit on the
remote, fetched just before, and is the commit the server holds or descends from it. The client
reads the server's list — keys and hashes —, sends the full list with the text of what the server
lacks, and the commit it checked against; the server applies it as a task, or answers ``409``.
"""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .client import Client, ClientError
from .sections import split_sections
from .sources import ProjectSource, Source, commit_tree, extra_sources, project_sources, select, working_tree

RETRIES = 3
PROJECT_FILES = ("cortex.toml", "cortex.local.toml")


def project_root(start: Path) -> Path:
    """The project at ``start``: the nearest folder above it holding a Cortex file, or ``start``."""
    start = start.resolve()
    for folder in (start, *start.parents):
        if any((folder / name).is_file() for name in PROJECT_FILES):
            return folder
    return start


def resolve(start: Path, sources: Sequence[str] = ()) -> Tuple[Path, List[ProjectSource]]:
    root = project_root(start)
    extra = [Path(p) for p in sources] if sources else extra_sources()
    return root, project_sources(root, extra)


def wire(item: ProjectSource) -> Dict[str, str]:
    """A source as a request names it, with its first role in the project."""
    source = item.source
    role, alias = item.roles[0] if item.roles else ("", "")
    return {"id": source.id, "kind": source.kind, "root": source.root, "ref": source.ref,
            "spec_version": source.spec_version, "role": role, "alias": alias}


def narrow(items: Sequence[ProjectSource], layers: Sequence[str] = (), services: Sequence[str] = ()) -> List[ProjectSource]:
    """A layer or a service, turned into the sources to search (§3.8)."""
    if not layers and not services:
        return list(items)
    kept = []
    for item in items:
        for role, alias in item.roles:
            if role in layers or (role == "service" and alias in services):
                kept.append(item)
                break
    return kept


# -- git ---------------------------------------------------------------------------------------

def _git(root: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, encoding="utf-8")


def default_branch(root: str) -> Optional[str]:
    done = _git(root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if done.returncode == 0 and done.stdout.strip().startswith("origin/"):
        return done.stdout.strip()[len("origin/"):]
    done = _git(root, "ls-remote", "--symref", "origin", "HEAD")
    for line in done.stdout.splitlines():
        if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
            return line[len("ref: refs/heads/"):-len("\tHEAD")]
    return None


def remote_commit(root: str, branch: str) -> Optional[str]:
    """The ref's commit on the remote, fetched just before."""
    done = _git(root, "fetch", "--quiet", "--no-tags", "origin", f"refs/heads/{branch}")
    if done.returncode != 0:
        return None
    found = _git(root, "rev-parse", "--verify", "--quiet", "FETCH_HEAD^{commit}")
    return found.stdout.strip() or None


def head(root: str) -> Optional[str]:
    found = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    return found.stdout.strip() or None


def descends(root: str, older: str, newer: str) -> Optional[bool]:
    """Whether ``newer`` is ``older`` or descends from it; ``None`` when ``older`` is not here."""
    known = _git(root, "cat-file", "-e", f"{older}^{{commit}}")
    if known.returncode != 0:
        return None
    return _git(root, "merge-base", "--is-ancestor", older, newer).returncode == 0


# -- the push ----------------------------------------------------------------------------------

def listing(tree, *, keep: Dict[Tuple, str]) -> List[dict]:
    """The full list of a source's sections, with the text of those whose hash the server lacks."""
    selection = select(tree)
    sections = []
    for path, cls in selection.files:
        for section in split_sections(path, tree.text(path), cls):
            row = {"path": section.path, "heading": list(section.heading), "occurrence": section.occurrence,
                   "cls": section.cls, "hash": section.hash}
            if keep.get(section.key) != section.hash:
                row["text"] = section.text
            sections.append(row)
    return sections, selection.skipped


def push_source(client: Client, source: Source, *, ref: str, echo: Callable[[str], None]) -> str:
    """Push one source; returns what happened, in a word: pushed, skipped, or up to date."""
    if source.kind == "local":
        echo(f"{source.id}: skipped — a local source is never pushed")
        return "skipped"
    for attempt in range(RETRIES):
        state = client.request("GET", f"/v1/sections?source={_quote(source.id)}", index=True)
        if source.kind == "spec":
            if state["held"]:
                echo(f"{source.id}: held by the server already")
                return "up to date"
            tree, commit, pushed = working_tree(source), "", source
        else:
            branch = ref or default_branch(source.root)
            if not branch:
                echo(f"{source.id}: skipped — its remote's default branch is unknown; set CORTEX_MEMORY_REF")
                return "skipped"
            if state["held"] and state["ref"] != branch:
                echo(f"{source.id}: skipped — the server holds its ref {state['ref']}, not {branch}")
                return "skipped"
            remote = remote_commit(source.root, branch)
            current = head(source.root)
            if remote is None:
                echo(f"{source.id}: skipped — {branch} could not be fetched from its remote")
                return "skipped"
            if current != remote:
                echo(f"{source.id}: skipped — its checkout is not at {branch}'s commit on the remote "
                     f"({(current or 'none')[:12]} here, {remote[:12]} there)")
                return "skipped"
            if state["held"] and state["commit"]:
                if state["commit"] == current:
                    echo(f"{source.id}: up to date at {current[:12]}")
                    return "up to date"
                ok = descends(source.root, state["commit"], current)
                if ok is None:
                    echo(f"{source.id}: skipped — the server's commit {state['commit'][:12]} is not in this "
                         "checkout's history: fetch it whole (CI: `fetch-depth: 0`)")
                    return "skipped"
                if not ok:
                    echo(f"{source.id}: skipped — {current[:12]} does not descend from the server's "
                         f"{state['commit'][:12]}: an older commit, or a rewritten ref — after a force-push, "
                         f"`cortex-memory index --drop-source {source.id}`, then push again")
                    return "skipped"
            tree, commit = commit_tree(source, current), current
            pushed = replace(source, ref=branch)
        keep = {(s["path"], tuple(s["heading"]), s["occurrence"]): s["hash"] for s in state["sections"]}
        sections, skipped = listing(tree, keep=keep)
        body = {"source": {"id": pushed.id, "kind": pushed.kind, "ref": pushed.ref,
                           "spec_version": pushed.spec_version},
                "commit": commit, "expected": state["commit"] if state["held"] else None, "sections": sections}
        try:
            task = client.request("POST", "/v1/push", body, index=True, timeout=300.0)
        except ClientError as error:
            if error.status == 409 and attempt + 1 < RETRIES:
                echo(f"{source.id}: {error} — reading the server's list again")
                continue
            raise
        sent = sum(1 for s in sections if "text" in s)
        echo(f"{source.id}: pushing {commit[:12] or source.spec_version} — {len(sections)} sections, "
             f"{sent} sent with their text")
        for path, why in skipped:
            echo(f"  skipped {path}: {why}")
        task = client.wait(task, index=True)
        if task["state"] != "done":
            raise ClientError(0, f"{source.id}: the push failed on the server: {task['error']} — run it again")
        for row in task["reports"]:
            echo(f"  {row['added']} added, {row['updated']} changed, {row['deleted']} removed, "
                 f"{row['unchanged']} unchanged — {row['chunks']} chunks embedded")
        return "pushed"
    return "skipped"


def _quote(value: str) -> str:
    from urllib.parse import quote
    return quote(value, safe="")
