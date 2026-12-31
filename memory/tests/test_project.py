"""A project's sources through the local engine (ADR-016 §3.4, phase 4): a 2.B workspace whose team
folder and service are repositories of their own, two workspaces reading one repository, and a
documentation repository added by ``CORTEX_MEMORY_SOURCES``."""

import os
import shutil
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from support import repository, requires_service, write

from cortex_memory import engine as engine_module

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

    def engine_for(self, **extra):
        import os
        from cortex_memory.engine import Engine
        from cortex_memory.settings import load
        os.environ["CORTEX_MEMORY_TESTING"] = "1"
        settings = load(environ={"CORTEX_MEMORY_HOME": str(self.base / "home"), "CORTEX_MEMORY_TESTING": "1",
                                 "CORTEX_MEMORY_EMBEDDER": "testing", **extra})
        self.engine = Engine(settings, server=False)
        self.engine.open()
        self.engine.load()
        with self.engine.ready():
            pass
        return self.engine

    def index(self, root: Path, extra=(), docs=None):
        from cortex_memory.push import resolve, wire
        _, items = resolve(root, [str(p) for p in extra])
        engine = self.engine or self.engine_for()
        task = engine.index_local(str(root), [wire(i) for i in items], docs=docs)
        while task.state == "running":
            time.sleep(0.05)
        self.assertEqual(task.state, "done", task.error)
        return items, {r["source"]: r for r in task.reports}

    def hits(self, *args, **kwargs):
        """What a search finds, every source read."""
        answer = self.engine.search(*args, **kwargs)
        self.assertEqual(answer["indexing"], [])
        return answer["hits"]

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
        hits = self.hits("personal data region", [self.wire(items, "example.test/team/agents")],
                         classes=["cascade"])
        self.assertEqual(hits[0]["path"], "capabilities/compliance/gdpr.md")
        self.assertEqual(hits[0]["role"], "team")

    def test_without_the_marker_custom_additions_are_reported(self):
        root = self.workspace("ws")
        (root / "agents" / "cortex-memory.toml").unlink()
        _, reports = self.index(root)
        skipped = [p for p, _ in reports["example.test/team/agents"]["skipped"]]
        self.assertEqual(sorted(skipped), ["capabilities/compliance/gdpr.md", "workflows/release.md"])
        rows = {row["id"]: row for row in self.engine.status()["sources"]}
        team = rows["example.test/team/agents"]["skipped"]
        self.assertEqual(team["count"], 2)
        self.assertEqual(team["why"].count('cascade = ["."]'), 1, "each reason once, and the line to commit")
        self.assertEqual(rows[root.resolve().as_posix()]["skipped"], {"count": 0, "why": ""})

    def test_status_says_when_each_source_was_last_indexed(self):
        root = self.workspace("ws")
        with mock.patch.object(engine_module, "now", return_value="2026-01-01T00:00:00+00:00"):
            self.index(root)
        dates = lambda: {row["indexed_at"] for row in self.engine.status()["sources"]}      # noqa: E731
        self.assertEqual(dates(), {"2026-01-01T00:00:00+00:00"})
        with mock.patch.object(engine_module, "now", return_value="2026-01-02T00:00:00+00:00"):
            self.searched(root)                                # a search reads its checkouts again
        self.assertEqual(dates(), {"2026-01-02T00:00:00+00:00"})
        never = {"id": "example.test/never", "ref": "local:/never"}
        self.assertNotIn("indexed_at", self.engine.status([never])["sources"][0])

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

    def test_two_checkouts_of_one_repository_never_answer_for_each_other(self):
        items = {}
        for name in ("one", "two"):
            root = self.workspace(name)
            write(root, {"agents/roles/who.md": f"# Who\n\nThe team of {name}.\n",
                         "api/docs/who.md": f"# Who\n\nThe service of {name}.\n"})
            items[name], _ = self.index(root)
        found = self.hits("who", [self.wire(items["one"], "example.test/team/api"),
                                  self.wire(items["two"], "example.test/team/agents")], limit=50)
        texts = {hit["text"] for hit in found if hit["path"].endswith("who.md")}
        self.assertEqual({t.rsplit("\n", 1)[-1] for t in texts}, {"The service of one.", "The team of two."})

    def test_a_search_finds_each_source_at_its_own_ref(self):
        from cortex_memory.sources import Source, working_tree
        self.engine_for()
        repository(self.base / "docs", {"docs/a.md": "# A\n\nThe docs.\n"})
        for name, ref in (("one", "main"), ("two", "next"), ("one", "next")):
            source = Source(name, "git", str(self.base / "docs"), ref)
            with self.engine.ready() as indexer:
                indexer.index(source, working_tree(source))
            self.engine._record_whole(source, self.engine.default.collection)
        found = self.hits("the docs", [{"id": "one", "ref": "main"}, {"id": "two", "ref": "next"}], limit=50)
        self.assertEqual(sorted(hit["source"] for hit in found), ["one", "two"])

    def test_a_layer_or_a_service_names_its_sources(self):
        from cortex_memory.push import narrow, resolve
        items = resolve(self.workspace("ws"))[1]
        for layers, services, expected in (((), (), 3), (("team",), (), 1), ((), ("api",), 1), (("team",), ("api",), 2),
                                           ((), ("web",), 0), (("developer",), (), 1)):
            self.assertEqual(len(narrow(items, layers, services)), expected, (layers, services))

    def test_a_documentation_repository_added_by_name(self):
        root = self.workspace("ws")
        guide = repository(self.base / "guide", GUIDE, origin="https://example.test/team/guide.git")
        items, reports = self.index(root, extra=[guide])
        roles = {i.source.id: i.roles for i in items}
        self.assertEqual(roles["example.test/team/guide"], (("docs", ""),))
        self.assertEqual(reports["example.test/team/guide"]["added"], 1)      # the .mdx, not the README
        hits = self.hits("install the product", [self.wire(items, "example.test/team/guide")])
        self.assertEqual(hits[0]["path"], "src/content/docs/start.mdx")
        self.assertEqual(hits[0]["role"], "docs")

    def searched(self, root: Path, docs=None):
        """The docs a search of the project finds, its checkouts read again first."""
        from cortex_memory.push import resolve, wire
        self.engine.refreshed.clear()
        found = self.hits("notes and docs", [wire(i, docs) for i in resolve(root)[1]], classes=["docs"])
        return sorted({hit["path"] for hit in found})

    def test_the_docs_roots_an_index_was_given_hold_until_the_next(self):
        root, other = self.base / "one", self.base / "two"
        for folder in (root, other):
            write(folder, {"docs/a.md": "# Docs\n\nThe docs.\n", "notes/b.md": "# Notes\n\nThe notes.\n"})
        self.engine_for(CORTEX_MEMORY_DOCS="notes")          # what started the service says nothing of a project
        self.index(root, docs=["notes"])
        self.assertEqual(self.searched(root), ["notes/b.md"])
        self.assertEqual(self.searched(root, ["docs"]), ["notes/b.md"])
        self.assertEqual(self.searched(other), ["docs/a.md"])
        self.index(root)
        self.assertEqual(self.searched(root), ["docs/a.md"])

    def test_a_checkout_two_projects_name_is_read_one_way(self):
        shared = repository(self.base / "guide", {"docs/a.md": "# Docs\n\nThe docs.\n",
                                                  "notes/b.md": "# Notes\n\nThe notes.\n"},
                            origin="https://example.test/team/guide.git")
        one, two = self.workspace("one"), self.workspace("two")
        self.index(one, extra=[shared])
        self.index(two, extra=[shared], docs=["notes"])
        rows = [row for entry in self.engine.state().values() for row in entry["sources"]
                if row["id"] == "example.test/team/guide"]
        self.assertEqual([row["docs"] for row in rows], [["notes"], ["notes"]])

    def test_a_source_the_project_no_longer_names_leaves_its_record(self):
        root = self.workspace("ws")
        guide = repository(self.base / "guide", GUIDE, origin="https://example.test/team/guide.git")
        named = lambda: [row["id"] for row in self.engine.state()[str(root)]["sources"]]      # noqa: E731
        self.index(root, extra=[guide])
        self.assertIn("example.test/team/guide", named())
        self.index(root)
        self.assertNotIn("example.test/team/guide", named())

    def points(self):
        return {p["source"] for _, p in self.engine.store.points(self.engine.default.collection)}

    def test_drop_stale_keeps_a_project_searched_and_never_indexed(self):
        self.engine_for()
        root = self.base / "searched"
        write(root, {"docs/a.md": "# Docs\n\nThe docs.\n"})
        self.assertEqual(self.searched(root), ["docs/a.md"])
        self.assertEqual(self.engine.drop_stale(), {"checkouts": [], "sources": [], "collections": []})
        self.assertEqual(self.points(), {root.resolve().as_posix()})
        shutil.rmtree(root)
        self.engine.drop_stale()
        self.assertEqual(self.points(), set())

    def test_drop_stale_removes_a_spec_that_a_search_read_first(self):
        store, root = self.base / "cortex-home", self.base / "synced"
        write(root, {"docs/a.md": "# Docs\n\nThe docs.\n"})
        mine = root.resolve().as_posix()
        with mock.patch.dict(os.environ, {"CORTEX_HOME": str(store)}):
            for version, use, dropped in (("9.9.1", self.index, []), ("9.9.2", self.searched, ["cortex-spec@9.9.1 (spec)"]),
                                          ("9.9.3", self.index, ["cortex-spec@9.9.2 (spec)"])):
                spec = store / "versions" / version
                write(spec, {"agents/roles/architect.md": f"# Architect\n\nThe docs of {version}.\n"})
                write(root, {"cortex.local.toml": f"spec = '{spec.as_posix()}'\n"})
                use(root)
                self.assertEqual(self.engine.drop_stale()["sources"], dropped)
                self.assertEqual(self.points(), {mine, f"cortex-spec@{version}"}, "the one it reads, and no other")
            with mock.patch.object(engine_module, "project_sources", side_effect=engine_module.SourceError("a file")):
                self.assertEqual(self.engine.drop_stale()["sources"], [], "not known now: what it read last stays")
        self.assertEqual(list(self.engine.state()), [str(root)])

    def test_drop_stale_removes_a_copy_of_the_spec_that_is_gone(self):
        root = self.base / "copied"
        write(root, {"docs/a.md": "# Docs\n\nThe docs.\n", "cortex/.synced": '{"version": "9.9.8"}',
                     "cortex/agents/roles/architect.md": "# Architect\n\nDraws the boxes.\n"})
        self.index(root)
        self.assertEqual(self.engine.drop_stale()["sources"], [])
        shutil.rmtree(root / "cortex")
        copy = (root / "cortex").resolve().as_posix()
        self.assertEqual(self.engine.drop_stale()["sources"], [f"cortex-spec@9.9.8 (local:{copy})"])
        self.assertEqual(self.engine.drop_stale()["sources"], [])
        self.assertEqual(self.points(), {root.resolve().as_posix()})

    def stale(self):
        """What a machine leaves: a project gone, a spec none reads, points it never recorded, and
        another model's collection. Returns the source it never recorded."""
        from cortex_memory.push import resolve, wire
        from cortex_memory.sources import Source, working_tree
        root = self.workspace("ws")
        self.engine_for()
        spec = self.base / "versions" / "9.9.9"
        write(spec, {"agents/roles/architect.md": "# Architect\n\nDraws the boxes.\n"})
        source = Source("cortex-spec@9.9.9", "spec", spec.as_posix(), "", "9.9.9")
        task = self.engine.index_local(str(root), [vars(source), *(wire(i) for i in resolve(root)[1])])
        while task.state == "running":
            time.sleep(0.05)
        self.assertEqual(task.state, "done", task.error)
        other = Source("example.test/other", "git", spec.as_posix(), "local:/another/machine")
        with self.engine.ready() as indexer:
            indexer.index(other, working_tree(source))
        self.engine.store.ensure_collection("cortex_documents__other", model_id="other", dimension=4, sparse=False)
        shutil.rmtree(root)
        return other

    def collections(self):
        return {info.name for info in self.engine.store.collections()}

    def test_drop_stale_empties_a_store_of_this_machine(self):
        self.stale()
        self.assertEqual(len(self.engine.drop_stale()["checkouts"]), 1)
        self.assertEqual(self.points(), set())
        self.assertEqual(self.collections(), {self.engine.default.collection})
        self.assertEqual(self.engine.drop_stale(), {"checkouts": [], "sources": [], "collections": []})

    def test_what_drop_stale_removed_is_read_again_when_searched(self):
        root = self.workspace("ws")
        guide = repository(self.base / "guide", GUIDE, origin="https://example.test/team/guide.git")
        items, _ = self.index(root, extra=[guide])
        self.index(root)                                       # the project names the guide no longer
        self.assertEqual(len(self.engine.drop_stale()["sources"]), 1)
        self.assertNotIn("example.test/team/guide", self.points())
        self.assertTrue(self.hits("install the product", [self.wire(items, "example.test/team/guide")]))

    def test_a_drop_while_an_index_holds_the_store_is_refused_after_a_short_wait(self):
        self.stale()
        points, held, done = self.points(), threading.Event(), threading.Event()

        def index():
            with self.engine.turns.writing():
                held.set()
                done.wait(30)
        thread = threading.Thread(target=index)
        thread.start()
        self.assertTrue(held.wait(30))
        try:
            with mock.patch.object(engine_module, "DROP_WAIT", 0.05):
                for drop in (self.engine.drop_stale, lambda: self.engine.drop_source("example.test/other")):
                    with self.assertRaisesRegex(engine_module.Conflict, "nothing was dropped"):
                        drop()
        finally:
            done.set()
            thread.join()
        self.assertEqual(self.points(), points)
        self.engine.drop_source("example.test/other")
        self.assertEqual(self.points(), points - {"example.test/other"})
        self.engine.drop_stale()
        self.assertEqual(self.points(), set())
        given_back = threading.Thread(target=index, daemon=True)
        held.clear()
        given_back.start()
        self.assertTrue(held.wait(5), "a drop kept the store")
        given_back.join(5)

    def test_drop_stale_leaves_what_may_be_another_machine_s(self):
        other = self.stale()
        self.engine.settings = replace(self.engine.settings, qdrant_url="http://qdrant.example.test:6333")
        self.assertEqual(len(self.engine.drop_stale()["checkouts"]), 1)
        self.assertEqual(self.points(), {other.id, "cortex-spec@9.9.9"})
        self.assertEqual(self.collections(), {self.engine.default.collection, "cortex_documents__other"})
        self.assertIn("qdrant server", self.engine.status()["warnings"][0])

    @staticmethod
    def wire(items, source_id):
        from cortex_memory.push import wire
        return next(wire(i) for i in items if i.source.id == source_id)


if __name__ == "__main__":
    unittest.main()
