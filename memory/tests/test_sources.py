"""Sources, what each holds, and a project's view of them (ADR-016 §3.4)."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "memory"))
sys.path.insert(0, str(ROOT / "core"))

from cortex_memory.sources import (SourceError, Tree, commit_tree, normalise_remote,   # noqa: E402
                                   project_sources, select, source_for, working_tree)

ONE = "github.com/xod-labs/cortex"


class RemotesTest(unittest.TestCase):
    """One repository, one source, whatever form its remote takes."""

    MATRIX = [
        ("git@github.com:xod-labs/cortex.git", ONE),
        ("git@github.com:xod-labs/cortex", ONE),
        ("github.com:xod-labs/cortex.git", ONE),
        ("ssh://git@github.com/xod-labs/cortex.git", ONE),
        ("ssh://git@github.com:22/xod-labs/cortex", ONE),
        ("https://github.com/xod-labs/cortex", ONE),
        ("https://github.com/xod-labs/cortex.git", ONE),
        ("https://github.com/xod-labs/cortex/", ONE),
        ("https://github.com/xod-labs/cortex.git/", ONE),
        ("https://user:token@GitHub.com/xod-labs/cortex/", ONE),
        ("https://user@GITHUB.COM:443/xod-labs/cortex.git", ONE),
        ("http://github.com/xod-labs/cortex", ONE),
        ("git://github.com/xod-labs/cortex.git", ONE),
        ("ssh://git@gitlab.example.org:2222/group/sub/repo.git", "gitlab.example.org/group/sub/repo"),
    ]
    LOCAL = ["/srv/git/cortex.git", "./cortex", "../cortex", "~/cortex", "file:///srv/git/cortex.git",
             "C:\\repos\\cortex", "C:/repos/cortex", ""]

    def test_every_form_is_one_source(self):
        for url, expected in self.MATRIX:
            with self.subTest(url=url):
                self.assertEqual(normalise_remote(url), expected)

    def test_a_local_path_is_no_remote(self):
        for url in self.LOCAL:
            with self.subTest(url=url):
                self.assertIsNone(normalise_remote(url))

    def test_known_limits(self):
        # A path's case is kept: two sources for one repository on GitHub.
        self.assertNotEqual(normalise_remote("git@github.com:Xod-Labs/cortex"), ONE)
        # A host whose SSH and HTTPS paths differ gives two.
        self.assertNotEqual(normalise_remote("git@ssh.dev.azure.com:v3/org/p/r"),
                            normalise_remote("https://dev.azure.com/org/p/_git/r"))
        # Two servers on one host, on two ports, give one.
        self.assertEqual(normalise_remote("ssh://git@h.example/a/b"), normalise_remote("ssh://git@h.example:2222/a/b"))


def tree(files):
    return Tree(files, lambda p: files[p].encode("utf-8"))


class SelectTest(unittest.TestCase):
    def test_agents_folders_count_whole(self):
        found = select(tree({
            "agents/roles/x.md": "custom role", "agents/capabilities/a/b.md": "x", "agents/README.md": "not a layer",
            "svc/agents/workflows/w.md": "y", "project-overview.md": "o", "svc/project-context.md": "c",
            "docs/guide.md": "g", "docs/page.mdx": "m", "src/notes.md": "n",
        }))
        self.assertEqual(dict(found.files), {
            "agents/roles/x.md": "cascade", "agents/capabilities/a/b.md": "cascade", "svc/agents/workflows/w.md": "cascade",
            "project-overview.md": "cascade", "svc/project-context.md": "cascade",
            "docs/guide.md": "docs", "docs/page.mdx": "docs"})
        self.assertEqual(found.skipped, [])

    def test_an_unmarked_root_reads_overlays_alone_and_says_what_it_skipped(self):
        found = select(tree({
            "roles/main.yml": "ansible", "roles/README.md": "an ansible role",
            "capabilities/x.md": "<!-- OVERLAY\nBase: cortex/agents/capabilities/x.md\n-->\n# X",
            "workflows/ci.md": "a CI note",
        }))
        self.assertEqual(dict(found.files), {"capabilities/x.md": "cascade"})
        self.assertEqual([p for p, _ in found.skipped], ["roles/README.md", "workflows/ci.md"])
        self.assertIn('cascade = ["."]', found.skipped[0][1])

    def test_a_team_root_is_marked_by_its_file_or_a_committed_line(self):
        layers = {"roles/r.md": "custom", "capabilities/c.md": "custom", "project-context.md": "c"}
        for marker in ({"cortex.team.toml": "version = '1.9.0'"}, {"cortex-memory.toml": 'cascade = ["."]'}):
            with self.subTest(marker=next(iter(marker))):
                found = select(tree({**layers, **marker}))
                self.assertEqual(dict(found.files), {p: "cascade" for p in layers})
                self.assertEqual(found.skipped, [])

    def test_a_renamed_team_folder(self):
        found = select(tree({"cortex.toml": 'agents = "team-agents"', "team-agents/roles/r.md": "r"}))
        self.assertEqual(dict(found.files), {"team-agents/roles/r.md": "cascade"})

    def test_docs_roots_from_the_commit_and_a_local_override(self):
        files = {"cortex-memory.toml": 'docs = ["src/content/docs"]', "src/content/docs/a.mdx": "a", "docs/b.md": "b"}
        self.assertEqual(dict(select(tree(files)).files), {"src/content/docs/a.mdx": "docs"})
        self.assertEqual(dict(select(tree(files), docs=["docs"]).files), {"docs/b.md": "docs"})

    def test_a_file_is_in_one_class(self):
        found = select(tree({"cortex-memory.toml": 'docs = ["."]', "agents/roles/r.md": "r", "readme.md": "x"}))
        self.assertEqual(dict(found.files), {"agents/roles/r.md": "cascade", "readme.md": "docs"})

    def test_a_folder_outside_the_repository_is_refused(self):
        for value in ('"../x"', '"/etc"', '"a/../../b"', '"C:/x"', '"a\\\\b"', '""', "3"):
            with self.subTest(value=value):
                with self.assertRaises(SourceError):
                    select(tree({"cortex-memory.toml": f"docs = [{value}]"}))
        with self.assertRaises(SourceError):
            select(tree({"cortex-memory.toml": "other = 1"}))


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main",
                    "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True)


def repo(path: Path, remote=None, files=None):
    path.mkdir(parents=True, exist_ok=True)
    for rel, text in (files or {}).items():
        (path / rel).parent.mkdir(parents=True, exist_ok=True)
        (path / rel).write_text(text, encoding="utf-8")
    git(path, "init", "-q")
    if remote:
        git(path, "remote", "add", "origin", remote)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init", "--allow-empty")
    return path


class WorkspaceTest(unittest.TestCase):
    """A 2.B workspace: a root in no repository, whose team's folder and services are repositories."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "ws"
        self.home = Path(self.tmp.name) / "home"
        self.env = {"CORTEX_HOME": str(self.home)}
        spec = self.home / "versions" / "1.9.0" / "agents" / "roles"
        spec.mkdir(parents=True)
        (spec / "base.md").write_text("# Base role", encoding="utf-8")
        self.root.mkdir()
        (self.root / "cortex.local.toml").write_text(f'spec = "{(self.home / "versions" / "1.9.0").as_posix()}"\n',
                                                     encoding="utf-8")
        (self.root / "project-overview.md").write_text("# Mine", encoding="utf-8")
        repo(self.root / "agents", "git@github.com:org/agents.git",
             {"capabilities/c.md": "# Custom", "project-context.md": "# Team", "cortex-memory.toml": 'cascade = ["."]'})
        repo(self.root / "api", "https://github.com/org/api.git",
             {"project-overview.md": "<!-- @alias: backend -->\n# API", "roles/main.yml": "x", "roles/README.md": "ansible"})
        self.guide = repo(Path(self.tmp.name) / "guide", "https://github.com/org/guide",
                          {"cortex-memory.toml": 'docs = ["src/content/docs"]', "src/content/docs/a.mdx": "# A"})

    def tearDown(self):
        self.tmp.cleanup()

    def test_each_repository_is_a_source_with_its_roles(self):
        view = {p.source.id: p.roles for p in project_sources(self.root, extra=[self.guide], environ=self.env)}
        self.assertEqual(view, {
            self.root.resolve().as_posix(): (("developer", ""),),
            "cortex-spec@1.9.0": (("spec", ""),),
            "github.com/org/agents": (("team", ""),),
            "github.com/org/api": (("service", "backend"),),
            "github.com/org/guide": (("docs", ""),),
        })

    def test_what_each_source_holds(self):
        sources = {p.source.id: p.source for p in project_sources(self.root, environ=self.env)}
        team = select(working_tree(sources["github.com/org/agents"]))
        self.assertEqual(dict(team.files), {"capabilities/c.md": "cascade", "project-context.md": "cascade"})
        api = select(working_tree(sources["github.com/org/api"]))
        self.assertEqual(dict(api.files), {"project-overview.md": "cascade"})
        self.assertEqual([p for p, _ in api.skipped], ["roles/README.md"])
        root = select(working_tree(sources[self.root.resolve().as_posix()]))
        self.assertEqual(dict(root.files), {"project-overview.md": "cascade"}, "nested repositories are their own")
        spec = sources["cortex-spec@1.9.0"]
        self.assertEqual((spec.ref, spec.spec_version), ("", "1.9.0"))
        self.assertEqual(dict(select(working_tree(spec)).files), {"agents/roles/base.md": "cascade"})

    def test_two_checkouts_of_one_remote_are_one_source_on_two_refs(self):
        other = repo(Path(self.tmp.name) / "agents-2", "https://github.com/org/agents", {"x.md": "x"})
        a, b = source_for(self.root / "agents", self.env), source_for(other, self.env)
        self.assertEqual(a.id, b.id)
        self.assertNotEqual(a.ref, b.ref)
        self.assertTrue(a.ref.startswith("local:"))

    def test_a_commit_holds_neither_uncommitted_nor_ignored_text(self):
        team = self.root / "agents"
        (team / ".gitignore").write_text("secret.md\n", encoding="utf-8")
        git(team, "add", ".gitignore")
        git(team, "commit", "-q", "-m", "ignore")
        (team / "secret.md").write_text("private", encoding="utf-8")
        (team / "capabilities" / "c.md").write_text("# Changed, not committed", encoding="utf-8")
        (team / "capabilities" / "new.md").write_text("# Untracked", encoding="utf-8")
        source = source_for(team, self.env)
        committed = commit_tree(source, "HEAD")
        self.assertNotIn("secret.md", committed.paths)
        self.assertNotIn("capabilities/new.md", committed.paths)
        self.assertEqual(committed.text("capabilities/c.md"), "# Custom")
        local = working_tree(source)
        self.assertNotIn("secret.md", local.paths)
        self.assertIn("capabilities/new.md", local.paths)

    def test_a_repository_without_remote_is_local(self):
        bare = repo(Path(self.tmp.name) / "noremote", None, {"a.md": "a"})
        self.assertEqual(source_for(bare, self.env).kind, "local")


if __name__ == "__main__":
    unittest.main()
