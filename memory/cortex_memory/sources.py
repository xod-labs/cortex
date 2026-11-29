"""Where a file comes from, and which files a source holds (ADR-016 §3.4).

- A file of a synced spec — a release in Cortex's store, ``~/.cortex/versions/<version>`` — is in
  the source ``cortex-spec@<version>``. A spec read from a checkout is its repository's.
- Any other file is in the nearest git repository holding it, identified by its ``origin`` remote,
  normalised to ``host/path``.
- A file in no repository, or in one without a remote, is in a local source, identified by its
  absolute path: indexed on this machine, never pushed.

What a source holds does not depend on who reads it: the markdown of its cascade roots' layer
folders and its context files — class ``cascade`` —, and the markdown of its docs roots — class
``docs``. Which source is a project's spec, its team's folder or one of its services is the
project's view (``project_sources``), resolved by the caller.
"""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

MEMORY_FILE = "cortex-memory.toml"
TEAM_FILE = "cortex.team.toml"
PROJECT_FILE = "cortex.toml"
LOCAL_FILE = "cortex.local.toml"
LAYERS = ("roles", "capabilities", "workflows", "personalities")
CONTEXT_FILES = ("project-overview.md", "project-context.md")
MARKDOWN = (".md", ".mdx")
OVERLAY_HEADER = "<!-- OVERLAY"
# Folders a local source never walks into: dependency trees, as the service scan skips them.
_SKIPPED_DIRS = {".git", "node_modules", "vendor", ".venv", "__pycache__"}


class SourceError(ValueError):
    """A source that cannot be read as written: the message names the file and what to change."""


# -- remotes -----------------------------------------------------------------------------------

_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://(.*)$")
_SCP = re.compile(r"^(?:[^@/]+@)?([^:/]+):(?!//)(.*)$")
_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def normalise_remote(url: str) -> Optional[str]:
    """``host/path`` for a remote, or ``None`` when it names a local path.

    The scheme, the credentials, the port, a trailing ``/`` and a final ``.git`` are dropped; the
    scp-like form ``git@host:org/repo`` reads as ``ssh://`` with the path after the colon; the host
    is lowercased, never the path. Known limits: a path's case is kept; a host whose SSH and HTTPS
    paths differ gives two sources; two servers on one host, on two ports, give one.
    """
    url = url.strip()
    if not url or url.startswith(("/", "./", "../", "~", "\\")) or _DRIVE.match(url):
        return None
    scheme = _SCHEME.match(url)
    if scheme:
        if scheme.group(1).lower() == "file":
            return None
        rest = scheme.group(2)
        authority, _, path = rest.partition("/")
    else:
        scp = _SCP.match(url)
        if not scp:
            return None
        authority, path = scp.group(1), scp.group(2)
    host = authority.rpartition("@")[2]
    if host.startswith("["):                       # an IPv6 address keeps its colons
        host = host[:host.index("]") + 1] if "]" in host else host
    else:
        host = host.partition(":")[0]
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4].rstrip("/")
    if not host or not path:
        return None
    return f"{host.lower()}/{path}"


# -- git ---------------------------------------------------------------------------------------

def _git(root: Path, *args: str) -> Optional[str]:
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                              encoding="utf-8", check=False)
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def repository_root(path: Path) -> Optional[Path]:
    """The top of the git repository holding ``path``, or ``None``."""
    start = path if path.is_dir() else path.parent
    found = _git(start, "rev-parse", "--show-toplevel")
    return Path(found.strip()) if found and found.strip() else None


def origin(root: Path) -> Optional[str]:
    """The ``origin`` remote as ``git remote get-url`` gives it — ``insteadOf`` applied."""
    found = _git(root, "remote", "get-url", "origin")
    return found.strip() if found and found.strip() else None


# -- sources -----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Source:
    id: str                   # "github.com/xod-labs/cortex", "cortex-spec@1.9.0", or an absolute path
    kind: str                 # "git", "spec" or "local"
    root: str                 # the checkout, store folder or folder the files are read from
    ref: str                  # locally "local:<checkout>"; "" for a spec; on a server, the branch
    spec_version: str = ""

    @property
    def pushable(self) -> bool:
        return self.kind != "local"


def cortex_home(environ: Mapping[str, str] = os.environ) -> Path:
    home = environ.get("CORTEX_HOME")
    return Path(home) if home else Path.home() / ".cortex"


def spec_version_of(path: Path, environ: Mapping[str, str] = os.environ) -> Optional[str]:
    """The version of the synced spec at ``path``, when it is a release in Cortex's store."""
    versions = (cortex_home(environ) / "versions").resolve()
    try:
        relative = path.resolve().relative_to(versions)
    except ValueError:
        return None
    return relative.parts[0] if relative.parts else None


def _posix(path: Path) -> str:
    return path.resolve().as_posix()


def local_source(folder: Path) -> Source:
    root = _posix(folder)
    return Source(root, "local", root, f"local:{root}")


def source_for(path: Path, environ: Mapping[str, str] = os.environ) -> Source:
    """The source a folder's files belong to, read locally."""
    version = spec_version_of(path, environ)
    if version is not None:
        store = cortex_home(environ) / "versions" / version
        return Source(f"cortex-spec@{version}", "spec", _posix(store), "", version)
    repo = repository_root(path)
    if repo is None:
        return local_source(path)
    remote = origin(repo)
    name = normalise_remote(remote) if remote else None
    if name is None:
        return local_source(repo)
    return Source(name, "git", _posix(repo), f"local:{_posix(repo)}")


# -- trees: the files a source is read from ----------------------------------------------------

class Tree:
    """A source's files, as relative posix paths, and how to read one."""

    def __init__(self, paths: Iterable[str], read: Callable[[str], bytes]):
        self.paths = sorted(set(paths))
        self._read = read

    def read(self, path: str) -> bytes:
        return self._read(path)

    def text(self, path: str) -> str:
        return self.read(path).decode("utf-8", errors="replace")

    def has(self, path: str) -> bool:
        return path in self._set

    @property
    def _set(self):
        cached = getattr(self, "_cached", None)
        if cached is None:
            cached = self._cached = set(self.paths)
        return cached


def _walk(root: Path, skip_repositories: bool) -> List[str]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        keep = []
        for name in sorted(dirnames):
            child = here / name
            if name in _SKIPPED_DIRS or child.is_symlink():
                continue
            if skip_repositories and (child / ".git").exists():
                continue                      # a repository of its own: a source of its own
            keep.append(name)
        dirnames[:] = keep
        for name in sorted(filenames):
            if not (here / name).is_symlink():
                found.append((here / name).relative_to(root).as_posix())
    return found


def working_tree(source: Source) -> Tree:
    """A source's files on disk: a repository's tracked and untracked files, ignored ones left out;
    a local folder's files, its nested repositories left out; a spec's whole folder."""
    root = Path(source.root)
    if source.kind == "git":
        listed = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        paths = [p for p in (listed or "").split("\0") if p and not p.endswith("/") and (root / p).is_file()]
    else:
        paths = _walk(root, skip_repositories=source.kind == "local")
    return Tree(paths, lambda rel: (root / rel).read_bytes())


def commit_tree(source: Source, commit: str) -> Tree:
    """A repository's files at ``commit``, read with ``git show``: neither an uncommitted change
    nor an ignored file is in it."""
    root = Path(source.root)
    listed = _git(root, "ls-tree", "-r", "-z", "--name-only", commit)
    if listed is None:
        raise SourceError(f"{source.id}: commit {commit} is not in {root}")

    def read(rel: str) -> bytes:
        done = subprocess.run(["git", "-C", str(root), "show", f"{commit}:{rel}"], capture_output=True, check=True)
        return done.stdout

    return Tree([p for p in listed.split("\0") if p], read)


# -- what a source holds -----------------------------------------------------------------------

@dataclass
class Selection:
    files: List[Tuple[str, str]] = field(default_factory=list)       # (path, class), sorted
    skipped: List[Tuple[str, str]] = field(default_factory=list)     # (path, why)


def _checked_folder(value: object, name: str, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SourceError(f"{name}: `{key}` holds {value!r}, not a folder of the repository")
    text = value.strip().replace("\\", "/") if "\\" not in value else None
    if text is None or text.startswith("/") or re.match(r"^[A-Za-z]:", value) \
            or ".." in PurePosixPath(text).parts:
        raise SourceError(f"{name}: `{key}` names {value!r}, outside the repository — "
                          "name a relative path inside it, without `..`")
    clean = PurePosixPath(text).as_posix()
    return "." if clean in ("", ".") else clean.strip("/")


def memory_settings(tree: Tree) -> Dict[str, List[str]]:
    """The repository's ``cortex-memory.toml``, checked: ``docs`` and ``cascade``, folders of it."""
    if not tree.has(MEMORY_FILE):
        return {}
    try:
        data = tomllib.loads(tree.text(MEMORY_FILE))
    except tomllib.TOMLDecodeError as error:
        raise SourceError(f"{MEMORY_FILE}: {error}") from None
    unknown = sorted(set(data) - {"docs", "cascade"})
    if unknown:
        raise SourceError(f"{MEMORY_FILE}: unknown key {unknown[0]!r} — it takes `docs` and `cascade`")
    settings = {}
    for key in ("docs", "cascade"):
        if key in data:
            values = data[key]
            if not isinstance(values, list):
                raise SourceError(f"{MEMORY_FILE}: `{key}` is a list of folders, as `{key} = [\"…\"]`")
            settings[key] = [_checked_folder(v, MEMORY_FILE, key) for v in values]
    return settings


def _renamed_team_folder(tree: Tree) -> Optional[str]:
    if not tree.has(PROJECT_FILE):
        return None
    try:
        value = tomllib.loads(tree.text(PROJECT_FILE)).get("agents")
    except tomllib.TOMLDecodeError:
        return None
    try:
        return _checked_folder(value, PROJECT_FILE, "agents") if isinstance(value, str) else None
    except SourceError:
        return None                     # the binary refuses it; the engine reads the default


def _under(path: str, folder: str) -> bool:
    return folder == "." or path == folder or path.startswith(folder + "/")


def _inside(path: str, folder: str) -> str:
    return path if folder == "." else path[len(folder) + 1:]


def select(tree: Tree, docs: Optional[Sequence[str]] = None) -> Selection:
    """The files a source holds, each in one class — ``cascade`` first —, and the layer files of
    an unmarked root it skipped. ``docs`` replaces the docs roots, for a local index alone."""
    settings = memory_settings(tree)
    markdown = [p for p in tree.paths if p.endswith(MARKDOWN)]

    roots = set()
    for path in markdown:                                   # every agents/ folder, at any depth
        parts = path.split("/")
        for i, part in enumerate(parts[:-1]):
            if part == "agents":
                roots.add("/".join(parts[:i + 1]))
    renamed = _renamed_team_folder(tree)
    if renamed and renamed != ".":
        roots.add(renamed)
    marked = tree.has(TEAM_FILE) or "." in settings.get("cascade", [])
    roots.update(f for f in settings.get("cascade", []) if f != ".")
    if marked:
        roots.add(".")

    classes: Dict[str, str] = {}
    skipped: List[Tuple[str, str]] = []
    for path in markdown:
        name = path.rsplit("/", 1)[-1]
        if name in CONTEXT_FILES:
            classes[path] = "cascade"
            continue
        for root in sorted(roots):
            if _under(path, root) and _inside(path, root).split("/", 1)[0] in LAYERS:
                classes[path] = "cascade"
                break
        else:
            if path.split("/", 1)[0] in LAYERS and "/" in path:          # a layer folder at an unmarked root
                if tree.text(path).lstrip("﻿ \t\r\n").startswith(OVERLAY_HEADER):
                    classes[path] = "cascade"
                else:
                    skipped.append((path, "no overlay header, and the repository's root is not marked as a "
                                          "team's folder: commit `cascade = [\".\"]` in cortex-memory.toml, "
                                          "or the team's file, to read it"))

    roots_docs = list(docs) if docs is not None else settings.get("docs", ["docs"])
    for path in markdown:
        if path in classes:
            continue
        if any(_under(path, d) for d in roots_docs):
            classes[path] = "docs"
    return Selection(sorted(classes.items()), skipped)


# -- a project's view --------------------------------------------------------------------------

@dataclass(frozen=True)
class ProjectSource:
    source: Source
    roles: Tuple[Tuple[str, str], ...]        # (role, alias): spec, team, service and its alias, developer, docs


_ALIAS = re.compile(r"<!--\s*@alias:\s*@?([^\s>]+)\s*-->")


def _alias(service: Path) -> str:
    try:
        first = (service / "project-overview.md").read_text(encoding="utf-8").splitlines()[:3]
    except OSError:
        first = []
    for line in first:
        found = _ALIAS.search(line)
        if found:
            return found.group(1)
    return service.name


def _spec_folder(root: Path) -> Optional[Path]:
    try:
        spec = tomllib.loads((root / LOCAL_FILE).read_text(encoding="utf-8")).get("spec")
    except (OSError, tomllib.TOMLDecodeError):
        spec = None
    if isinstance(spec, str) and spec:
        folder = Path(spec) if Path(spec).is_absolute() else root / spec
        return folder if folder.is_dir() else None
    return root / "cortex" if (root / "cortex").is_dir() else None


def project_sources(project_root: Path, extra: Sequence[Path] = (),
                    environ: Mapping[str, str] = os.environ) -> List[ProjectSource]:
    """The sources a project reads, each with its roles in it. ``extra`` — ``CORTEX_MEMORY_SOURCES``
    — adds checkouts of repositories, a documentation repository among them: role ``docs``."""
    from cortex_core.cascade import loose_agents          # the core resolves the cascade
    from cortex_core.workspace import services

    root = Path(project_root).resolve()
    roles: Dict[Source, List[Tuple[str, str]]] = {}

    def add(source: Source, role: str, alias: str = "") -> None:
        found = roles.setdefault(source, [])
        if (role, alias) not in found:
            found.append((role, alias))

    root_source = source_for(root, environ)
    add(root_source, "developer" if root_source.kind == "local" else "team")
    spec = _spec_folder(root)
    if spec is not None:
        add(source_for(spec, environ), "spec")
    agents = loose_agents(str(root))
    team = root / (agents if isinstance(agents, str) and agents else "agents")
    if team.is_dir():
        add(source_for(team, environ), "team")
    for service in services(str(root), base_root=str(spec) if spec else None,
                            team_folder=str(team) if team.is_dir() else None):
        add(source_for(Path(service), environ), "service", _alias(Path(service)))
    for folder in extra:
        add(source_for(Path(folder).resolve(), environ), "docs")
    return [ProjectSource(s, tuple(r)) for s, r in roles.items()]


def extra_sources(environ: Mapping[str, str] = os.environ) -> List[Path]:
    """The checkouts ``CORTEX_MEMORY_SOURCES`` names, joined by the system's path separator."""
    value = environ.get("CORTEX_MEMORY_SOURCES", "")
    return [Path(p) for p in value.split(os.pathsep) if p]
