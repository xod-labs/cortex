"""The distributions' versions (ADR-016 §3.10): what moves a version, what the gate refuses, what a
publication plans, and the comparison of two wheels by their RECORD."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import distributions as d                                          # noqa: E402

CORE_TOML = '[project]\nname = "xodlabs-cortex-core"\nversion = "{v}"\ndependencies = []\n'
MEMORY_TOML = ('[project]\nname = "xodlabs-cortex-memory"\nversion = "{v}"\n'
               'dependencies = [\n    "xodlabs-cortex-core>=0.1,<0.2",\n]\n')
ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.test",
           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.test")


class Repo:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True,
                              text=True, env=ENV).stdout.strip()

    def commit(self, files, tag=None):
        for rel, text in files.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "c")
        if tag:
            self.git("tag", tag)
        return self.git("rev-parse", "HEAD")


def pypi(holds):
    return lambda name, version: {"info": {}} if (name, version) in holds else None


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repo(Path(self.tmp.name))
        self.repo.commit({"core/pyproject.toml": CORE_TOML.format(v="0.1.0"), "core/cortex_core/a.py": "a = 1\n",
                          "memory/pyproject.toml": MEMORY_TOML.format(v="0.1.0"),
                          "memory/cortex_memory/b.py": "b = 1\n", "memory/Dockerfile": "FROM x\n",
                          "docs/x.md": "x\n"}, tag="1.11.0")
        self.held = pypi({("xodlabs-cortex-core", "0.1.0"), ("xodlabs-cortex-memory", "0.1.0")})

    def tearDown(self):
        self.tmp.cleanup()

    def check(self):
        head = self.repo.git("rev-parse", "HEAD")
        return d.check(self.repo.root, head, head, lookup=self.held)

    def test_nothing_changed_passes(self):
        self.repo.commit({"docs/x.md": "y\n"})
        self.assertEqual(self.check(), [])

    def test_a_change_under_a_held_version_fails_naming_the_file(self):
        self.repo.commit({"core/cortex_core/a.py": "a = 2\n"})
        errors = self.check()
        self.assertEqual(len(errors), 1)
        self.assertIn("xodlabs-cortex-core", errors[0])
        self.assertIn("core/cortex_core/a.py", errors[0])
        self.assertIn("core/pyproject.toml", errors[0])

    def test_a_moved_version_passes(self):
        self.repo.commit({"core/cortex_core/a.py": "a = 2\n", "core/pyproject.toml": CORE_TOML.format(v="0.1.1")})
        self.assertEqual(self.check(), [])

    def test_the_core_does_not_move_the_component(self):
        self.repo.commit({"core/cortex_core/a.py": "a = 2\n", "core/pyproject.toml": CORE_TOML.format(v="0.1.1")})
        self.assertFalse(any("memory" in e for e in self.check()))

    def test_the_dockerfile_counts_for_the_component(self):
        self.repo.commit({"memory/Dockerfile": "FROM y\n"})
        self.assertIn("memory/Dockerfile", self.check()[0])

    def test_a_dependency_change_counts_the_version_line_does_not(self):
        self.repo.commit({"memory/pyproject.toml": MEMORY_TOML.format(v="0.1.0").replace("<0.2", "<0.3")})
        self.assertIn("memory/pyproject.toml", self.check()[0])

    def test_the_previous_release_is_the_highest_of_the_line(self):
        self.repo.commit({"docs/x.md": "1\n"}, tag="1.11.1")
        self.repo.commit({"docs/x.md": "2\n"}, tag="1.12.0-rc.1")
        self.assertEqual(d.previous_release(self.repo.root, "HEAD"), "1.11.1")

    def test_no_release_yet_checks_nothing(self):
        repo = Repo(Path(self.tmp.name) / "fresh")
        repo.commit({"core/pyproject.toml": CORE_TOML.format(v="0.1.0")})
        self.assertEqual(d.check(repo.root, "HEAD", "HEAD", lookup=self.held), [])


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for rel, text in {"core/pyproject.toml": CORE_TOML.format(v="0.2.0"),
                          "memory/pyproject.toml": MEMORY_TOML.format(v="0.1.0")}.items():
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_release_publishes_what_pypi_lacks(self):
        chosen = d.plan(self.root, lookup=pypi({("xodlabs-cortex-memory", "0.1.0")}))
        self.assertTrue(chosen["xodlabs-cortex-core"]["moved"])
        self.assertFalse(chosen["xodlabs-cortex-memory"]["moved"])
        self.assertEqual(chosen["image_tag"], "0.1.0-core0.2.0")
        self.assertEqual(chosen["image_line"], "0.1")

    def test_a_candidate_is_a_development_release_and_pins_a_moved_core(self):
        chosen = d.plan(self.root, dev=41, lookup=pypi({("xodlabs-cortex-memory", "0.1.0")}))
        self.assertEqual(chosen["xodlabs-cortex-core"]["publish"], "0.2.0.dev41")
        self.assertEqual(chosen["xodlabs-cortex-memory"]["publish"], "0.1.0")
        self.assertEqual(chosen["image_tag"], "0.1.0-core0.2.0.dev41")
        d.set_versions(self.root, chosen)
        self.assertIn('version = "0.2.0.dev41"', (self.root / "core/pyproject.toml").read_text())
        self.assertIn('"xodlabs-cortex-core==0.2.0.dev41"', (self.root / "memory/pyproject.toml").read_text())


def wheel(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        rows = []
        for name, data in files.items():
            z.writestr(name, data)
            rows.append(f"{name},sha256={hash(data)},{len(data)}")
        rows.append("x-0.1.0.dist-info/RECORD,,")
        z.writestr("x-0.1.0.dist-info/RECORD", "\n".join(rows))
    return buffer.getvalue()


class CompareTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "x-0.1.0-py3-none-any.whl"
        self.path.write_bytes(wheel({"x/a.py": "a"}))

    def tearDown(self):
        self.tmp.cleanup()

    def opener(self, theirs):
        def open_(url, timeout=0):
            if url.endswith("/json"):
                if theirs is None:
                    import urllib.error
                    raise urllib.error.HTTPError(url, 404, "nf", {}, None)
                return io.BytesIO(json.dumps({"urls": [{"filename": self.path.name, "url": "file"}]}).encode())
            return io.BytesIO(theirs)
        return open_

    def test_absent_same_and_other_contents(self):
        self.assertEqual(d.compare(self.path, opener=self.opener(None)), "absent")
        self.assertEqual(d.compare(self.path, opener=self.opener(wheel({"x/a.py": "a"}))), "same")
        with self.assertRaises(SystemExit):
            d.compare(self.path, opener=self.opener(wheel({"x/a.py": "b"})))


if __name__ == "__main__":
    unittest.main()
