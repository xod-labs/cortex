"""The distributions' versions (ADR-016 §3.10): what moves a version, what the gate refuses, what a
publication plans, and the comparison of two wheels by their RECORD."""

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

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

    def test_each_file_a_distribution_ships_counts_for_it(self):
        for path, name in (("memory/Dockerfile", "memory"), ("memory/image.lock", "memory"),
                           ("memory/README.md", "memory"), ("memory/cortex_memory/new.py", "memory"),
                           ("core/README.md", "core"), ("core/cortex_core/new.py", "core")):
            with self.subTest(path):
                self.repo.commit({path: "changed\n"})
                errors = self.check()
                self.assertEqual(len(errors), 1)
                self.assertIn(f"xodlabs-cortex-{name}: {path} changed", errors[0])
                self.repo.git("reset", "-q", "--hard", "HEAD~1")

    def test_a_version_pypi_lacks_is_free_to_change(self):
        self.held = pypi({("xodlabs-cortex-core", "0.1.0")})
        self.repo.commit({"memory/Dockerfile": "FROM y\n"})
        self.assertEqual(self.check(), [])

    def test_a_dependency_change_counts_the_version_line_does_not(self):
        self.repo.commit({"memory/pyproject.toml": MEMORY_TOML.format(v="0.1.0").replace("<0.2", "<0.3")})
        self.assertIn("memory/pyproject.toml", self.check()[0])

    def test_the_previous_release_is_the_highest_of_the_line(self):
        self.repo.commit({"docs/x.md": "1\n"}, tag="1.11.1")
        self.repo.commit({"docs/x.md": "2\n"}, tag="1.12.0-rc.1")
        self.assertEqual(d.previous_release(self.repo.root, "HEAD"), "1.11.1")
        self.repo.git("tag", "1.9.0")                                  # numbers, not text: 1.9 before 1.11
        self.repo.git("checkout", "-q", "-b", "next")
        self.repo.commit({"docs/x.md": "3\n"}, tag="2.0.0")
        self.assertEqual(d.previous_release(self.repo.root, "main"), "1.11.1")

    def test_the_gate_s_exit_code_is_the_check_s(self):
        self.repo.commit({"memory/Dockerfile": "FROM y\n"})
        for held, code in ((self.held, 1), (pypi(set()), 0)):
            with mock.patch.object(d, "check", lambda *args, check=d.check, held=held: check(*args, lookup=held)), \
                    mock.patch("builtins.print") as printed:
                self.assertEqual(d.main(["--root", str(self.repo.root), "check", "--base", "HEAD", "--head", "HEAD"]), code)
            self.assertEqual("::error::xodlabs-cortex-memory" in str(printed.call_args_list), bool(code))

    def test_no_release_yet_checks_nothing(self):
        repo = Repo(Path(self.tmp.name) / "fresh")
        repo.commit({"core/pyproject.toml": CORE_TOML.format(v="0.1.0")})
        self.assertEqual(d.check(repo.root, "HEAD", "HEAD", lookup=self.held), [])


class LeadsTest(unittest.TestCase):
    """The line's tag, X.Y, names its highest version, whatever the order they are published in."""

    @staticmethod
    def image(tag):
        return {"architecture": "amd64", "config": {"Labels": {"org.opencontainers.image.version": tag} if tag else None}}

    def test_a_line_s_tag_moves_to_a_higher_version_alone(self):
        for pushed, named, moves in (("0.1.3-core0.1.0", "0.1.2-core0.1.0", True), ("0.1.2-core0.1.0", "0.1.3-core0.1.0", False),
                                     ("0.1.10-core0.1.0", "0.1.9-core0.1.0", True), ("0.1.2-core0.1.4", "0.1.2-core0.1.3", True),
                                     ("0.1.2-core0.2.0", "0.1.3-core0.1.0", False), ("0.1.2-core0.1.0", "0.1.2-core0.1.0", False)):
            one = self.image(named)
            for held in (one, {"linux/amd64": one, "linux/arm64": one}):
                with self.subTest(pushed=pushed, named=named, held=held):
                    self.assertEqual(d.leads(pushed, json.dumps(held)), moves)
                    with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(held))), mock.patch("builtins.print") as printed:
                        self.assertEqual(d.main(["leads", pushed]), 0)
                    printed.assert_called_once_with(str(moves).lower())

    def test_an_image_that_does_not_say_its_version_moves_nothing(self):
        for held in (self.image(""), self.image("0.1"), {}, {"linux/amd64": self.image("0.1.2-core0.1.0"),
                                                            "linux/arm64": self.image("0.1.3-core0.1.0")}):
            with self.subTest(held=held), self.assertRaises(SystemExit) as refused:
                d.leads("0.1.3-core0.1.0", json.dumps(held))
            self.assertNotIn(refused.exception.code, (0, None))


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = Repo(self.root)
        self.repo.commit({"core/pyproject.toml": CORE_TOML.format(v="0.2.0"),
                          "memory/pyproject.toml": MEMORY_TOML.format(v="0.1.0")})

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_release_publishes_what_pypi_lacks(self):
        chosen = d.plan(self.root, tag="1.12.0", run=41, lookup=pypi({("xodlabs-cortex-memory", "0.1.0")}))
        self.assertTrue(chosen["xodlabs-cortex-core"]["moved"])
        self.assertFalse(chosen["xodlabs-cortex-memory"]["moved"])
        self.assertEqual(chosen["image_tag"], "0.1.0-core0.2.0")
        self.assertEqual(chosen["image_line"], "0.1")
        both = d.plan(self.root, tag="1.12.0", run=41, lookup=pypi(set()))
        self.assertEqual(both["xodlabs-cortex-memory"]["core_pin"], "", "a release requires its core by a range")

    def test_a_candidate_that_moves_both_pins_its_core(self):
        chosen = d.plan(self.root, tag="1.12.0-rc.1", run=41, lookup=pypi(set()))
        self.assertEqual(chosen["image_tag"], "0.1.0.dev41-core0.2.0.dev41")
        self.assertEqual(chosen["image_line"], "", "a candidate moves no line")
        d.set_versions(self.root, chosen)
        self.assertIn('version = "0.2.0.dev41"', (self.root / "core/pyproject.toml").read_text())
        memory = (self.root / "memory/pyproject.toml").read_text()
        self.assertIn('version = "0.1.0.dev41"', memory)
        self.assertIn('"xodlabs-cortex-core==0.2.0.dev41"', memory)

    def test_a_candidate_that_moves_the_core_alone_leaves_the_component(self):
        before = (self.root / "memory/pyproject.toml").read_text()
        chosen = d.plan(self.root, tag="1.12.0-rc.1", run=41, lookup=pypi({("xodlabs-cortex-memory", "0.1.0")}))
        self.assertEqual(chosen["image_tag"], "0.1.0-core0.2.0.dev41")
        d.set_versions(self.root, chosen)
        self.assertEqual((self.root / "memory/pyproject.toml").read_text(), before)


    def test_the_tag_alone_says_which_index(self):
        for tag, index, version in (("1.12.0", d.PYPI, "0.2.0"), ("1.12.0-rc.1", d.TESTPYPI, "0.2.0.dev41"),
                                    ("1.12.0-beta.2", d.TESTPYPI, "0.2.0.dev41"), ("v1.12.0", d.TESTPYPI, "0.2.0.dev41"),
                                    ("1.12.0\n", d.TESTPYPI, "0.2.0.dev41")):
            chosen = d.plan(self.root, tag=tag, run=41, lookup=pypi(set()))
            self.assertEqual((chosen["index"], chosen["xodlabs-cortex-core"]["publish"]), (index, version), repr(tag))


class PublicationTest(unittest.TestCase):
    """The build job, step after step, against indexes that hold what is published to them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repo(Path(self.tmp.name) / "repo")
        self.root = self.repo.root
        self.indexes = {d.PYPI: {}, d.TESTPYPI: {}}           # {index: {(name, version): {file: bytes}}}
        self.built = []

    def release(self, tag, core, memory):
        self.repo.commit({"core/pyproject.toml": CORE_TOML.format(v=core),
                          "memory/pyproject.toml": MEMORY_TOML.format(v=memory), "tag": tag}, tag=tag)

    def opener(self, url, timeout=0):
        index, _, path = url.partition("/pypi/") if "/pypi/" in url else url.partition("/files/")
        name, version, last = path.split("/")
        files = self.indexes[index].get((name, version))
        if files is None:
            raise urllib.error.HTTPError(url, 404, "nf", {}, None)
        if last != "json":
            return io.BytesIO(files[last])
        return io.BytesIO(json.dumps({"urls": [{"filename": f, "url": f"{index}/files/{name}/{version}/{f}"}
                                               for f in files]}).encode())

    def build(self, command, *, check, env):
        text = (Path(command[-1]) / "pyproject.toml").read_text()
        project = d.project(text)
        name = f"{project['name'].replace('-', '_')}-{project['version']}-py3-none-any.whl"
        (Path(command[command.index("--outdir") + 1]) / name).write_bytes(
            wheel({"METADATA": text, "a.py": env["SOURCE_DATE_EPOCH"]}))
        self.built.append(name)

    def publish(self, tag, run=1, upload=None):
        """What a publication of the tag uploads: all it keeps, or the first ``upload``, cut short."""
        self.repo.git("checkout", "-q", "-f", tag)
        self.built = []
        chosen = d.plan(self.root, tag=tag, run=run,
                        lookup=lambda name, version: d.held(name, version, opener=self.opener))
        d.set_versions(self.root, chosen)
        out = Path(tempfile.mkdtemp(dir=self.tmp.name))
        kept = d.wheels(self.root, chosen, out, run=self.build, opener=self.opener)[:upload]
        for file in kept:
            name, version = file.split("-")[:2]
            held = self.indexes[chosen["index"]].setdefault((name.replace("_", "-"), version), {})
            held[file] = (out / file).read_bytes()
        self.repo.git("checkout", "-q", "-f", "main")
        return sorted("-".join(file.split("-")[:2]) for file in kept)

    def test_a_release_publishes_what_it_moves_and_builds_nothing_else(self):
        self.release("1.11.0", core="0.1.0", memory="0.1.0")
        self.assertEqual(self.publish("1.11.0"), ["xodlabs_cortex_core-0.1.0", "xodlabs_cortex_memory-0.1.0"])
        self.release("1.12.0", core="0.1.0", memory="0.2.0")
        self.assertEqual(self.publish("1.12.0"), ["xodlabs_cortex_memory-0.2.0"])
        self.assertEqual(len(self.built), 1)

    def test_a_candidate_publishes_what_it_moves_as_a_development_release(self):
        self.release("1.11.0", core="0.1.0", memory="0.1.0")
        self.publish("1.11.0")
        self.release("1.12.0-rc.1", core="0.1.0", memory="0.2.0")
        self.assertEqual(self.publish("1.12.0-rc.1", run=41), ["xodlabs_cortex_memory-0.2.0.dev41"])
        self.assertEqual(self.publish("1.12.0-rc.1", run=41), [])                    # the same run, again
        self.assertEqual({version for _, version in self.indexes[d.TESTPYPI]}, {"0.2.0.dev41"})
        self.assertNotIn(("xodlabs-cortex-memory", "0.2.0"), self.indexes[d.PYPI])
        self.indexes[d.PYPI]["xodlabs-cortex-memory", "0.2.0"] = {}                  # another line's release
        self.assertEqual(self.publish("1.12.0-rc.1", run=42), [])

    def test_a_publication_cut_short_ends_when_run_again(self):
        self.release("1.11.0", core="0.1.0", memory="0.1.0")
        self.publish("1.11.0")
        self.release("1.12.0", core="0.2.0", memory="0.2.0")
        self.assertEqual(self.publish("1.12.0", upload=1), ["xodlabs_cortex_core-0.2.0"])
        self.assertEqual(self.publish("1.12.0"), ["xodlabs_cortex_memory-0.2.0"])
        self.assertEqual(len(self.built), 2, "the one PyPI holds is built again, and compared")
        self.indexes[d.PYPI]["xodlabs-cortex-core", "0.2.0"]["xodlabs_cortex_core-0.2.0-py3-none-any.whl"] = wheel(
            {"METADATA": "another", "a.py": ""})
        with self.assertRaisesRegex(SystemExit, "other contents"):
            self.publish("1.12.0")


class WorkflowTest(unittest.TestCase):
    """memory-publish.yml, read as text: the runner's Python has no YAML parser."""

    def setUp(self):
        self.text = (Path(__file__).resolve().parents[3] / "workflows" / "memory-publish.yml").read_text(encoding="utf-8")

    def step(self, name):
        return self.text.split(f"- name: {name}\n")[1].split("\n      - ")[0]

    def run_step(self, name, commands, **env):
        """A step's shell, its commands replaced: (exit code, what it printed, its outputs)."""
        script = textwrap.dedent(self.step(name).split("run: |\n")[1])
        with tempfile.TemporaryDirectory() as folder:
            for command, body in commands.items():
                path = Path(folder) / command
                path.write_text(f"#!/bin/bash\n{body}\n")
                path.chmod(0o755)
            outputs = Path(folder) / "outputs"
            outputs.touch()
            done = subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True, timeout=60,
                                  cwd=Path(__file__).resolve().parents[4],
                                  env=dict(os.environ, PATH=f"{folder}:{os.environ['PATH']}", GITHUB_OUTPUT=str(outputs),
                                           RUNNER_TEMP=folder,
                                           GITHUB_REPOSITORY="o/r", **env))
            return done.returncode, done.stdout, dict(line.split("=", 1) for line in outputs.read_text().splitlines())

    def test_images_are_published_one_at_a_time_and_none_that_waits_is_cancelled(self):
        job = self.text.split("\n  image:\n")[1].split("\n    steps:\n")[0]
        self.assertIn("\n    concurrency:\n      group: memory image\n      cancel-in-progress: false\n"
                      "      queue: max\n", job)

    def test_an_image_is_tagged_once_attested_and_never_pushed_twice(self):
        image = {"IMAGE": "ghcr.io/o/cortex-memory", "TAG": "0.1.0-core0.1.0"}
        inspect = 'test "$*" = "buildx imagetools inspect ghcr.io/o/cortex-memory:0.1.0-core0.1.0"'
        verify = 'test "$*" = "attestation verify oci://ghcr.io/o/cortex-memory:0.1.0-core0.1.0 --repo o/r"'
        for said, attested, code, outputs in (
                ("", True, 0, {"pushed": "true"}), ("", False, 1, {}), ("ERROR: ghcr.io/o/cortex-memory:0: not found", True, 0, {}),
                ("ERROR: unexpected status from GET request to https://ghcr.io/token: 403 Forbidden", True, 0, {}),
                ("ERROR: failed to authorize: denied: denied", True, 0, {}),
                ("ERROR: unexpected status from HEAD request: 503 Service Unavailable", True, 1, {})):
            with self.subTest(said=said, attested=attested):
                got = self.run_step("Pushed already", {
                    "docker": f"{inspect} || {{ echo \"pushed=$*\" >> $GITHUB_OUTPUT; exit 0; }}\n"
                              f"echo '{said}' >&2; exit {int(bool(said))}",
                    "gh": f"{verify} || exit 1; exit {int(not attested)}"}, **image)
                self.assertEqual((got[0], got[2]), (code, outputs), got[1])
                self.assertEqual("::error::" in got[1], bool(code))
        steps = self.text.split("\n  image:\n")[1].split("\n      - ")
        build, = [s for s in steps if "docker/build-push-action@" in s]
        attest, = [s for s in steps if "actions/attest-build-provenance@" in s]
        tags, = [s for s in steps if s.startswith("name: Tags\n")]
        self.assertLess(steps.index(build), steps.index(attest))
        self.assertLess(steps.index(attest), steps.index(tags))
        self.assertIn("push-by-digest=true", build)
        self.assertNotIn("tags:", build)
        self.assertIn("subject-digest: ${{ steps.push.outputs.digest }}", attest)
        self.assertIn("DIGEST: ${{ steps.push.outputs.digest }}", tags)
        for step in (build, attest, tags):
            self.assertIn("if: steps.exists.outputs.pushed != 'true'", step)

    def test_nothing_is_published_before_the_guard_passed(self):
        self.assertIn("\n  build:\n    name: build\n    needs: guard\n", self.text)
        for answers, code in ((["completed\tsuccess"], 0), (["", "in_progress\t", "completed\tsuccess"], 0),
                              (["completed\tfailure"], 1), (["completed\tcancelled"], 1), ([""], 1)):
            with self.subTest(answers=answers), tempfile.TemporaryDirectory() as folder:
                count = f"n=$(cat {folder}/n 2>/dev/null || echo 0); echo $((n + 1)) > {folder}/n"
                lines = "\n".join(f"[ $n = {i} ] && printf '%s\\n' '{a}' && exit 0" for i, a in enumerate(answers))
                got = self.run_step("Wait for the release guard's run on the tag",
                                    {"gh": f"{count}\n{lines}\nprintf '%s\\n' '{answers[-1]}'", "sleep": "exit 0"},
                                    GH_TOKEN="t", TAG="1.11.0", SHA="abc")
                self.assertEqual(got[0], code, got[1])
                self.assertEqual("::error::" in got[1], bool(code))

    def test_a_name_is_reserved_for_each_distribution(self):
        root = Path(__file__).resolve().parents[4]
        text = (root / ".github" / "workflows" / "pypi.yml").read_text(encoding="utf-8")
        folders, = re.findall(r"options: \[(.+)\]", text)
        line, = [line.strip() for line in text.splitlines() if line.strip().startswith("name=")]
        names = [subprocess.run(["bash", "-euc", f'{line}; echo "$name"'], cwd=root, text=True, check=True,
                                capture_output=True, env={**os.environ, "DISTRIBUTION": folder}).stdout.strip()
                 for folder in folders.split(", ")]
        self.assertEqual(names, [dist.name for dist in d.DISTRIBUTIONS])

    def test_the_line_s_tag_goes_to_a_release_that_leads_it(self):
        whole, created = "0.1.2-core0.1.0", "buildx imagetools create --tag i:{} i@sha256:abc"
        described = json.dumps({platform: LeadsTest.image("0.1.{}-core0.1.0") for platform in ("linux/amd64", "linux/arm64")})
        inspect = "test \"$*\" = 'buildx imagetools inspect i:0.1 --format {{json .Image}}'"
        for line, named, error, tags in (
                ("0.1", described.replace("{}", "1"), "", ["0.1", whole]),                         # the whole tag last
                ("0.1", described.replace("{}", "3"), "", [whole]),
                ("0.1", "", "ERROR: i:0.1: not found", ["0.1", whole]),
                ("0.1", "", "ERROR: unexpected status from HEAD request: 503 Service Unavailable", None),
                ("0.1", "{}", "", None),
                ("", "", "ERROR: a candidate has no line: nothing is asked", [whole])):
            with self.subTest(line=line, named=named, error=error):
                code, said, _ = self.run_step("Tags", {
                    "docker": f"{inspect} || {{ echo \"$*\"; exit 0; }}\necho '{error}' >&2\necho '{named}'\n"
                              f"exit {int(bool(error))}"}, IMAGE="i", TAG=whole, LINE=line, DIGEST="sha256:abc")
                self.assertEqual(code, int(tags is None), said)
                self.assertEqual([row for row in said.splitlines() if "create" in row], [created.format(t) for t in tags or ()])

    def test_the_image_a_pull_request_builds_is_the_one_published(self):
        tests = (Path(__file__).resolve().parents[3] / "workflows" / "memory-tests.yml").read_text(encoding="utf-8")
        job = tests.split("\n  published-image:\n")[1].split("\n  summary:\n")[0]
        platforms, = re.findall(r"platforms: (\S+)", self.text)
        self.assertIn(f"docker buildx build -f memory/Dockerfile --platform {platforms} .", job)
        self.assertNotIn("BAKE_MODEL", job + self.text)
        self.assertRegex(tests, r"needs: \[changes, .*published-image.*\]")

    def test_the_model_is_loaded_by_the_machine_that_builds(self):
        dockerfile = (Path(__file__).resolve().parents[4] / "memory" / "Dockerfile").read_text(encoding="utf-8")
        stage, = [s for s in dockerfile.split("\nFROM ") if "build_embedder(model_of(settings), settings)" in s]
        self.assertTrue(stage.startswith("--platform=$BUILDPLATFORM "), stage.splitlines()[0])

    def test_the_image_s_base_is_named_by_its_digest(self):
        dockerfile = (Path(__file__).resolve().parents[4] / "memory" / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(dockerfile, r"(?m)^ARG PYTHON=python:3\.12\.\d+-slim-trixie@sha256:[0-9a-f]{64}$")
        bases = re.findall(r"(?m)^FROM (?:--platform=\S+ )?(\S+)", dockerfile)
        self.assertEqual(set(bases), {"$PYTHON"})
        self.assertNotIn("# syntax=", dockerfile)             # another image, which the build would run

    def test_the_image_s_job_runs_when_a_version_moved(self):
        self.assertTrue(self.text.split("\n  image:\n")[1].startswith(
            "    name: image\n    needs: [build, publish]\n    if: needs.build.outputs.image == 'true'\n"))

    def test_the_release_s_box_decides_nothing(self):
        self.assertNotIn("release.prerelease", self.text)
        self.assertIn("TAG: ${{ github.event.release.tag_name }}", self.step("Plan"))
        self.assertIn('plan --tag "$TAG" --run "$GITHUB_RUN_NUMBER"', self.step("Plan"))

    def test_the_plan_is_read_from_the_release_s_history(self):
        build = self.text.split("\n  build:\n")[1].split("\n  publish:\n")[0]
        self.assertIn("fetch-depth: 0", build)
        self.assertLess(build.index(" set-versions plan.json"), build.index(" wheels plan.json --out publish"))

    def test_nothing_is_attested_or_published_without_a_wheel(self):
        publish = self.text.split("\n  publish:\n")[1].split("\n  image:\n")[0].split("\n      - ")[2:]
        self.assertEqual(len(publish), 3)
        for step in publish:
            self.assertTrue(step.startswith("if: needs.build.outputs.wheels != '0'"), step)

    def test_the_plan_s_outputs(self):
        with tempfile.TemporaryDirectory() as folder:
            repo, out = Repo(Path(folder) / "repo"), Path(folder) / "out"
            repo.commit({"core/pyproject.toml": CORE_TOML.format(v="0.1.0"),
                         "memory/pyproject.toml": MEMORY_TOML.format(v="0.1.0")}, tag="1.11.0")
            for tag, holds, expected in (
                    ("1.11.0", set(), {"index": d.PYPI, "image-tag": "0.1.0-core0.1.0", "image-line": "0.1", "image": "true"}),
                    # The registry says whether the image is there: a run whose wheels are up may have ended before it.
                    ("1.11.1", {("xodlabs-cortex-core", "0.1.0"), ("xodlabs-cortex-memory", "0.1.0")},
                     {"index": d.PYPI, "image-tag": "0.1.0-core0.1.0", "image-line": "0.1", "image": "true"}),
                    ("1.12.0-rc.1", {("xodlabs-cortex-core", "0.1.0"), ("xodlabs-cortex-memory", "0.1.0")},
                     {"index": d.TESTPYPI, "image-tag": "0.1.0-core0.1.0", "image-line": "", "image": "false"}),
                    ("1.12.0-rc.1", {("xodlabs-cortex-memory", "0.1.0")},
                     {"index": d.TESTPYPI, "image-tag": "0.1.0-core0.1.0.dev7", "image-line": "", "image": "true"})):
                out.write_text("")
                with mock.patch.dict(os.environ, GITHUB_OUTPUT=str(out)), mock.patch("builtins.print"), \
                        mock.patch.object(d, "plan", lambda root, plan=d.plan, holds=holds, **k: plan(root, lookup=pypi(holds), **k)):
                    d.main(["--root", str(repo.root), "plan", "--tag", tag, "--run", "7"])
                self.assertEqual(dict(line.split("=", 1) for line in out.read_text().splitlines()), expected)

    def test_each_index_has_its_publication(self):
        steps = [s for s in self.text.split("\n      - ") if "pypa/gh-action-pypi-publish@" in s]
        self.assertEqual(len(steps), 2)
        for index, legacy in ((d.PYPI, False), (d.TESTPYPI, True)):
            step, = [s for s in steps if f"needs.build.outputs.index == '{index}'" in s]
            self.assertEqual("repository-url: https://test.pypi.org/legacy/" in step, legacy)


def wheel(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        rows = []
        for name, data in files.items():
            z.writestr(name, data)
            rows.append(f"{name},sha256={hashlib.sha256(data.encode()).hexdigest()},{len(data)}")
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
                    raise urllib.error.HTTPError(url, 404, "nf", {}, None)
                return io.BytesIO(json.dumps({"urls": [{"filename": self.path.name, "url": "file"}]}).encode())
            return io.BytesIO(theirs)
        return open_

    def test_absent_same_and_other_contents(self):
        self.assertEqual(d.compare(self.path, opener=self.opener(None)), "absent")
        self.assertEqual(d.compare(self.path, opener=self.opener(wheel({"x/a.py": "a"}))), "same")
        with self.assertRaises(SystemExit):
            d.compare(self.path, opener=self.opener(wheel({"x/a.py": "b"})))

    def test_a_version_held_without_the_wheel_is_never_published(self):
        def opener(url, timeout=0):
            return io.BytesIO(b'{"urls": [{"filename": "x-0.1.0.tar.gz", "url": "file"}]}')
        with self.assertRaisesRegex(SystemExit, "without the wheel"):
            d.compare(self.path, opener=opener)

    def test_an_index_that_does_not_answer_holds_nothing_to_conclude_from(self):
        def opener(url, timeout=0):
            raise urllib.error.HTTPError(url, 503, "down", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            d.compare(self.path, opener=opener)

    def test_the_tool_that_built_it_is_no_content(self):
        for version in ("84.0.0", "85.0.0"):
            self.path.write_bytes(wheel({"x/a.py": "a", "x-0.1.0.dist-info/WHEEL": f"Generator: setuptools ({version})"}))
            theirs = wheel({"x/a.py": "a", "x-0.1.0.dist-info/WHEEL": "Generator: setuptools (84.0.0)"})
            self.assertEqual(d.compare(self.path, opener=self.opener(theirs)), "same")

    def test_each_distribution_pins_what_builds_it(self):
        root = Path(__file__).resolve().parents[4]
        for dist in d.DISTRIBUTIONS:
            requires = tomllib.loads((root / dist.pyproject).read_text(encoding="utf-8"))["build-system"]["requires"]
            self.assertTrue(requires and all("==" in r for r in requires), (dist.pyproject, requires))


if __name__ == "__main__":
    unittest.main()
