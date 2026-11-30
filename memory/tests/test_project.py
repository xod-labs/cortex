"""A project's sources through the local engine (ADR-016 §3.4, phase 4): a 2.B workspace whose team
folder and service are repositories of their own, two workspaces reading one repository, and a
documentation repository added by ``CORTEX_MEMORY_SOURCES``."""

import tempfile
import time
import unittest
from pathlib import Path

from support import repository, requires_service, write

TEAM = {
    "cortex-memory.toml": 'cascade = ["."]\n',
    "project-context.md": "# Team context\n\nThe team reviews twice.\n",
    "capabilities/compliance/gdpr.md": "# GDPR\n\nPersonal data stays in the region.\n",
    "workflows/release.md": "# Release\n\nMerge is release.\n",
}
SERVICE = {
    "project-overview.md": "<!-- @alias: api -->\n# API\n\nThe service that answers requests.\n",
    "roles/webserver/tasks.md": "# Ansible role\n\nInstalls nginx.\n",
    "docs/endpoints.md": "# Endpoints\n\nGET /health answers ok.\n",
}
GUIDE = {
    "cortex-memory.toml": 'docs = ["src/content/docs"]\n',
    "src/content/docs/start.mdx": "# Getting started\n\nInstall the product with one command.\n",
    "README.md": "# Guide's repository\n\nNot documentation of the product.\n",
}


@requires_service
class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.engine = None

    def tearDown(self):
        if self.engine:
            self.engine.close()
        self.tmp.cleanup()

    def workspace(self, name: str) -> Path:
        root = self.base / name
        write(root, {"project-overview.md": "# Workspace\n\nThe developer's own notes.\n"})
        repository(root / "agents", TEAM, origin="https://example.test/team/agents.git")
        repository(root / "api", SERVICE, origin="git@example.test:team/api.git")
        return root

    def engine_for(self):
        import os
        from cortex_memory.engine import Engine
        from cortex_memory.settings import load
        os.environ["CORTEX_MEMORY_TESTING"] = "1"
        settings = load(environ={"CORTEX_MEMORY_HOME": str(self.base / "home"), "CORTEX_MEMORY_TESTING": "1",
                                 "CORTEX_MEMORY_EMBEDDER": "testing"})
        self.engine = Engine(settings, server=False)
        self.engine.open()
        self.engine.load()
        self.engine.require()
        return self.engine

    def index(self, root: Path, extra=()):
        from cortex_memory.push import resolve, wire
        _, items = resolve(root, [str(p) for p in extra])
        engine = self.engine or self.engine_for()
        task = engine.index_local(str(root), [wire(i) for i in items])
        while task.state == "running":
            time.sleep(0.05)
        self.assertEqual(task.state, "done", task.error)
        return items, {r["source"]: r for r in task.reports}

    def test_a_2b_workspace_indexes_each_repository_as_its_own_source(self):
        root = self.workspace("ws")
        items, reports = self.index(root)
        roles = {i.source.id: i.roles for i in items}
        self.assertEqual(roles["example.test/team/agents"], (("team", ""),))
        self.assertEqual(roles["example.test/team/api"], (("service", "api"),))
        self.assertEqual(roles[root.resolve().as_posix()], (("developer", ""),))
        team = reports["example.test/team/agents"]
        self.assertEqual(team["added"], 3)                   # the custom additions, marked by cascade = ["."]
        self.assertEqual(team["skipped"], [])
        api = reports["example.test/team/api"]
        self.assertEqual([p for p, _ in api["skipped"]], ["roles/webserver/tasks.md"])   # Ansible, no cascade
        hits = self.engine.search("personal data region", [self.wire(items, "example.test/team/agents")],
                                  classes=["cascade"])
        self.assertEqual(hits[0]["path"], "capabilities/compliance/gdpr.md")
        self.assertEqual(hits[0]["role"], "team")

    def test_without_the_marker_custom_additions_are_reported(self):
        root = self.workspace("ws")
        (root / "agents" / "cortex-memory.toml").unlink()
        _, reports = self.index(root)
        skipped = [p for p, _ in reports["example.test/team/agents"]["skipped"]]
        self.assertEqual(sorted(skipped), ["capabilities/compliance/gdpr.md", "workflows/release.md"])

    def test_two_workspaces_reading_one_repository_index_the_same_sections(self):
        from cortex_memory.push import listing
        from cortex_memory.sources import source_for, working_tree
        one, two = self.workspace("one"), self.workspace("two")
        lists = []
        for root in (one, two):
            source = source_for(root / "agents")
            sections, _ = listing(working_tree(source), keep={})
            lists.append((source.id, sections))
        self.assertEqual(lists[0], lists[1])

    def test_a_documentation_repository_added_by_name(self):
        root = self.workspace("ws")
        guide = repository(self.base / "guide", GUIDE, origin="https://example.test/team/guide.git")
        items, reports = self.index(root, extra=[guide])
        roles = {i.source.id: i.roles for i in items}
        self.assertEqual(roles["example.test/team/guide"], (("docs", ""),))
        self.assertEqual(reports["example.test/team/guide"]["added"], 1)      # the .mdx, not the README
        hits = self.engine.search("install the product", [self.wire(items, "example.test/team/guide")])
        self.assertEqual(hits[0]["path"], "src/content/docs/start.mdx")
        self.assertEqual(hits[0]["role"], "docs")

    @staticmethod
    def wire(items, source_id):
        from cortex_memory.push import wire
        return next(wire(i) for i in items if i.source.id == source_id)


if __name__ == "__main__":
    unittest.main()
