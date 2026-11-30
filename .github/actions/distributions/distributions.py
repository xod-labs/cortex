"""The Python distributions' versions (ADR-016 §3.10): each moves by semver, set in its
``pyproject.toml`` by the pull request that changes it, never the Cortex release's.

    distributions.py check --base REF --head REF
        The release gate's check, and its candidate twin: a distribution whose files changed since
        the previous release of the line — the highest X.Y.Z tag reachable from REF — while its
        version is one PyPI already holds fails, naming the files and the version to move.
    distributions.py plan [--dev RUN]
        What a publication does with each distribution: publish a version PyPI does not hold, or
        compare the one it holds. With --dev, a version PyPI does not hold becomes X.Y.Z.devRUN,
        for TestPyPI, and a component whose core moves requires that core exactly.
    distributions.py set-versions PLAN.json
        Write the plan's versions into the pyproject.toml files, before building.
    distributions.py compare WHEEL --index URL
        A wheel against the one the index holds under its name and version, by their RECORD — the
        paths and hashes inside —, never by their bytes.

Standard library only, as the release actions are.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

PYPI = "https://pypi.org"
TESTPYPI = "https://test.pypi.org"
RELEASE_TAG = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
VERSION_LINE = re.compile(r'(?m)^version\s*=\s*"[^"]*"\s*$')


@dataclass(frozen=True)
class Distribution:
    name: str
    pyproject: str
    files: Tuple[str, ...]          # what its wheel is built from, and for the component, its image


DISTRIBUTIONS = (
    Distribution("xodlabs-cortex-core", "core/pyproject.toml", ("core/cortex_core/", "core/README.md")),
    # The core's files do not count for the component: its wheel requires the core by a range.
    # Its Dockerfile and the image's lock do: only its image holds them.
    Distribution("xodlabs-cortex-memory", "memory/pyproject.toml",
                 ("memory/cortex_memory/", "memory/README.md", "memory/Dockerfile", "memory/image.lock")),
)
CORE, MEMORY = DISTRIBUTIONS


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout


def show(root: Path, ref: str, path: str) -> Optional[str]:
    done = subprocess.run(["git", "-C", str(root), "show", f"{ref}:{path}"], capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else None


def project(text: str) -> dict:
    return tomllib.loads(text)["project"]


def version_at(root: Path, ref: str, dist: Distribution) -> Optional[str]:
    text = show(root, ref, dist.pyproject)
    return project(text)["version"] if text else None


def previous_release(root: Path, ref: str) -> Optional[str]:
    """The highest X.Y.Z tag reachable from ``ref``: the previous release of its line."""
    tags = [t for t in git(root, "tag", "--merged", ref).split() if RELEASE_TAG.match(t)]
    return max(tags, key=lambda t: tuple(int(p) for p in t.split("."))) if tags else None


def changed(root: Path, since: str, head: str, dist: Distribution) -> List[str]:
    """The distribution's files that changed — its pyproject.toml too, but for its version line."""
    files = [f for f in git(root, "diff", "--name-only", since, head, "--", *dist.files).splitlines() if f]
    before, after = show(root, since, dist.pyproject), show(root, head, dist.pyproject)
    if (before is None) != (after is None) or (before and VERSION_LINE.sub("", before) != VERSION_LINE.sub("", after)):
        files.append(dist.pyproject)
    return sorted(files)


def held(name: str, version: str, index: str = PYPI, opener=urllib.request.urlopen) -> Optional[dict]:
    """The index's record of a version, or None when it holds none."""
    try:
        with opener(f"{index}/pypi/{name}/{version}/json", timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def check(root: Path, base: str, head: str, lookup: Callable[[str, str], Optional[dict]] = held) -> List[str]:
    since = previous_release(root, base)
    if since is None:
        return []
    errors = []
    for dist in DISTRIBUTIONS:
        version = version_at(root, head, dist)
        if version is None:
            continue
        files = changed(root, since, head, dist)
        if files and lookup(dist.name, version) is not None:
            errors.append(f"{dist.name}: {', '.join(files[:5])}{' …' if len(files) > 5 else ''} changed since "
                          f"{since}, but its version {version} is one PyPI already holds — move `version` in "
                          f"{dist.pyproject} (ADR-016 §3.10)")
    return errors


def plan(root: Path, *, dev: Optional[int] = None,
         lookup: Callable[[str, str], Optional[dict]] = held) -> Dict[str, dict]:
    """Per distribution: its version, and whether it is published or held already."""
    result: Dict[str, dict] = {}
    for dist in DISTRIBUTIONS:
        version = project((root / dist.pyproject).read_text(encoding="utf-8"))["version"]
        moved = lookup(dist.name, version) is None
        result[dist.name] = {"pyproject": dist.pyproject, "version": version, "moved": moved,
                             "publish": f"{version}.dev{dev}" if (dev is not None and moved) else version}
    core = result[CORE.name]
    result[MEMORY.name]["core_pin"] = f"=={core['publish']}" if (dev is not None and core["moved"]) else ""
    result["image_tag"] = f"{result[MEMORY.name]['publish']}-core{core['publish']}"
    major, minor = result[MEMORY.name]["version"].split(".")[:2]
    result["image_line"] = "" if dev is not None else f"{major}.{minor}"
    return result


def set_versions(root: Path, chosen: Dict[str, dict]) -> None:
    for dist in DISTRIBUTIONS:
        entry = chosen[dist.name]
        path = root / dist.pyproject
        text = VERSION_LINE.sub(f'version = "{entry["publish"]}"', path.read_text(encoding="utf-8"), count=1)
        if dist is MEMORY and entry.get("core_pin"):
            text = re.sub(r'"xodlabs-cortex-core[^"]*"', f'"xodlabs-cortex-core{entry["core_pin"]}"', text, count=1)
        path.write_text(text, encoding="utf-8")


def record(wheel_bytes: bytes) -> List[Tuple[str, str]]:
    """A wheel's RECORD: its paths and their hashes, the RECORD's own line left out."""
    with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as wheel:
        name = next(n for n in wheel.namelist() if n.endswith(".dist-info/RECORD"))
        rows = list(csv.reader(io.StringIO(wheel.read(name).decode("utf-8"))))
    return sorted((row[0], row[1]) for row in rows if row and not row[0].endswith(".dist-info/RECORD"))


def compare(wheel: Path, index: str = PYPI, opener=urllib.request.urlopen) -> str:
    """``absent``, ``same`` — or raises, when the index holds that version with other contents."""
    parts = wheel.name.split("-")
    name, version = parts[0].replace("_", "-"), parts[1]
    found = held(name, version, index, opener)
    if found is None:
        return "absent"
    urls = [u for u in found.get("urls", []) if u["filename"] == wheel.name]
    if not urls:
        raise SystemExit(f"{name} {version}: {index} holds that version without the wheel {wheel.name} — "
                         "a version is never published twice: move it")
    with opener(urls[0]["url"], timeout=120) as response:
        theirs = record(response.read())
    if theirs != record(wheel.read_bytes()):
        raise SystemExit(f"{name} {version}: {index} holds that version with other contents than this "
                         "build — move the version (ADR-016 §3.10)")
    return "same"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path.cwd())
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("check")
    c.add_argument("--base", required=True)
    c.add_argument("--head", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--dev", type=int)
    p.add_argument("--output", type=Path)
    s = sub.add_parser("set-versions")
    s.add_argument("plan", type=Path)
    m = sub.add_parser("compare")
    m.add_argument("wheel", type=Path)
    m.add_argument("--index", default=PYPI)
    args = parser.parse_args(argv)

    if args.command == "check":
        errors = check(args.root, args.base, args.head)
        for error in errors:
            print(f"::error::{error}")
        if not errors:
            print("The distributions' versions: every changed distribution moved its version.")
        return 1 if errors else 0
    if args.command == "plan":
        chosen = plan(args.root, dev=args.dev)
        text = json.dumps(chosen, indent=2)
        print(text)
        if args.output:
            args.output.write_text(text, encoding="utf-8")
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as handle:
                handle.write(f"core-moved={str(chosen[CORE.name]['moved']).lower()}\n")
                handle.write(f"memory-moved={str(chosen[MEMORY.name]['moved']).lower()}\n")
                handle.write(f"image-tag={chosen['image_tag']}\n")
                handle.write(f"image-line={chosen['image_line']}\n")
        return 0
    if args.command == "set-versions":
        set_versions(args.root, json.loads(args.plan.read_text(encoding="utf-8")))
        return 0
    print(compare(args.wheel, args.index))
    return 0


if __name__ == "__main__":
    sys.exit(main())
