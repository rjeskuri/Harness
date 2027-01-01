"""Tests for harness-golden (ticket #949): is a project's golden page there, and does it keep up with the code.

    python3 -m unittest discover -s plugins/harness/tests -p test_golden.py

Every test copies one template repository: on `main` the page and what it names, on `before` the same code without
the page. All commits carry one date, so only their order in the history can tell which are newer. Each test's first
run of the tool is a real process, its further runs are in this process (gitrepo_support.run_in_process).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from gitrepo_support import GIT, copy_repo, make_template, run_in_process  # noqa: E402
from golden_support import PARTS, TEMPLATE, placeholders  # noqa: E402

TOOL = os.path.join(os.path.dirname(HERE), "bin", "harness-golden")
PATH = os.pathsep.join([os.path.dirname(GIT), "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
DATE = "2027-01-01T08:00:00Z"
KEYS = {"project", "path", "sha", "docs", "missing", "dead_links", "gone_paths", "commits_behind", "stale", "unfilled",
        "ok"}
ENTRY = "docs/golden.md"
SETTINGS = ".claude/settings.json"
PAGE = "# Golden\n\nThe parts are in [design](design.md), the program is `src/app.py`.\n"
_ROOT = {}


def environment(home, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "HARNESS_", "GIT_"))}
    env.update(HOME=home, PATH=PATH, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               GIT_CEILING_DIRECTORIES=os.path.dirname(home),
               GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@test.invalid", GIT_AUTHOR_DATE=DATE,
               GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@test.invalid", GIT_COMMITTER_DATE=DATE)
    env.update(extra)
    return env


def git(repo, *args):
    p = subprocess.run([GIT, "-C", repo, *args], env=environment(_ROOT["home"]), capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=60)
    if p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr}")
    return p.stdout.strip()


def write(repo, path, text):
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(text)


def commit(repo, message, files):
    """Commit `files`, {path: its new text, or None to delete it}; the new commit's sha."""
    for path, text in files.items():
        if text is None:
            os.unlink(os.path.join(repo, path))
        else:
            write(repo, path, text)
    git(repo, "add", "-A", "--", *files)
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def setUpModule():
    root = _ROOT["path"] = os.path.realpath(tempfile.mkdtemp(prefix="harness-golden-module-"))
    _ROOT["home"] = os.path.join(root, "home")
    os.makedirs(_ROOT["home"])
    template = _ROOT["template"] = os.path.join(root, "template")
    make_template(Path(template), environment(_ROOT["home"]))
    commit(template, "Add the program", {
        "src/app.py": "print('hello')\n", "src/old.py": "print('old')\n", "tests/test_app.py": "# a test\n",
        "docs/design.md": "# Design\n\n## Part\n"})
    git(template, "branch", "before")
    commit(template, "Add the golden page", {ENTRY: PAGE})


def tearDownModule():
    shutil.rmtree(_ROOT["path"], True)


class Golden(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="harness-golden-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.repo = self.copy("repo")
        self.started = False
        self.changes = 0

    def copy(self, name):
        repo = os.path.join(self.tmp, name)
        copy_repo(Path(_ROOT["template"]), Path(repo))
        return repo

    def run_tool(self, *args, cwd=None, **extra):
        cwd, env = cwd or self.repo, environment(self.home, **extra)
        if self.started:
            return run_in_process(TOOL, args, cwd=cwd, env=env)
        self.started = True
        return subprocess.run([sys.executable, TOOL, *args], cwd=cwd, env=env, capture_output=True, text=True,
                              encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)

    def ok(self, *args, **kw):
        p = self.run_tool(*args, **kw)
        self.assertEqual(p.returncode, 0, f"{args}: {p.stderr}")
        return p.stdout

    def check(self, *args, **kw):
        """`check --json` of one project, which must exit 0; its object, once it has every key."""
        data = json.loads(self.ok("check", "--json", *args, **kw))
        self.assertLessEqual(KEYS, set(data))
        return data

    def change(self, *paths, message="Change something"):
        """One commit that gives each of `paths` a new text."""
        self.changes += 1
        return commit(self.repo, message, {path: f"# change {self.changes}\n" for path in paths})

    def change_page(self):
        self.changes += 1
        return commit(self.repo, "Update the page", {ENTRY: f"{PAGE}\nUpdate {self.changes}.\n"})

    def assertBehind(self, count, **kw):
        self.assertEqual(self.check(**kw)["commits_behind"], count)

    def assertListed(self, entries, page, targets):
        """`entries` are `targets` and nothing else, each with `docs/golden.md:<line>` of its line in `page`."""
        shown = [json.dumps(entry) for entry in entries]
        self.assertEqual(len(shown), len(targets), shown)
        for target in targets:
            line = next(n for n, text in enumerate(page.splitlines(), 1) if target in text)
            place = re.compile(rf"{re.escape(ENTRY)}:{line}(?!\d)")
            self.assertTrue(any(target in entry and place.search(entry) for entry in shown),
                            f"{target} on line {line} is not in {shown}")

    def test_a_good_page_is_ok(self):
        self.assertTrue(os.path.isfile(TOOL), f"no tool at {TOOL}")
        self.assertTrue(os.access(TOOL, os.X_OK), "the tool is not executable")
        good = {"sha": git(self.repo, "rev-parse", "HEAD"), "docs": [ENTRY], "missing": False, "dead_links": [],
                "gone_paths": [], "commits_behind": 0, "stale": False, "unfilled": [], "ok": True}
        data = self.check()
        self.assertEqual({key: data[key] for key in good}, good)
        self.assertEqual(os.path.realpath(data["path"]), self.repo)
        self.assertEqual(self.check("--repo", self.repo, cwd=self.tmp), data)
        self.ok("check")

        # What is committed counts, not what the checkout holds.
        for path in (ENTRY, "docs/design.md", "src/app.py"):
            os.unlink(os.path.join(self.repo, path))
        self.assertEqual(self.check(), data)

    def test_a_missing_page_is_reported(self):
        git(self.repo, "switch", "-q", "before")

        def assert_missing():
            data = self.check()
            self.assertEqual((data["missing"], data["unfilled"], data["ok"]), (True, [], False))

        assert_missing()
        write(self.repo, ENTRY, PAGE)
        assert_missing()
        git(self.repo, "add", ENTRY)
        assert_missing()
        git(self.repo, "commit", "-q", "-m", "Add the page")
        data = self.check()
        self.assertEqual((data["missing"], data["ok"]), (False, True))

    def test_dead_links_and_gone_paths(self):
        page = """# Golden

The plan is in [the plan](plan.md), and the parts are in [design](design.md#part).
A [draft](draft.md) is written but not committed.

The old program was `src/old.py`, the new one is `src/app.py` in `src/`.
Nobody ever wrote `src/never.py`. Work starts from `origin/main`.
See [the site](https://example.invalid/gone.md), [the code](../src), [the readme](../README.md) and [above](#golden).
"""
        commit(self.repo, "Remove the old program", {"src/old.py": None, ENTRY: page})
        write(self.repo, "docs/draft.md", "# Draft\n")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        data = self.check()
        self.assertListed(data["dead_links"], page, ["plan.md", "draft.md"])
        self.assertListed(data["gone_paths"], page, ["src/old.py"])
        shown = self.ok("check")
        for part in ("plan.md", "draft.md", "src/old.py", f"{ENTRY}:3", f"{ENTRY}:4", f"{ENTRY}:6"):
            self.assertIn(part, shown)

        # Either one alone is enough for a page that is not ok.
        for name, text in (("dead_links", "See [the plan](plan.md).\n"), ("gone_paths", "It was `src/old.py`.\n")):
            with self.subTest(name):
                commit(self.repo, "Shorten the page", {ENTRY: text})
                data = self.check()
                self.assertEqual({key: len(data[key]) for key in ("dead_links", "gone_paths")},
                                 {"dead_links": 0, "gone_paths": 0, name: 1})
                self.assertIs(data["ok"], False)

    def assertUnfilled(self, page, lines):
        """Commit `page`: the check lists `lines` of it, in --json and as text, and is ok only without any."""
        commit(self.repo, "Write the page", {ENTRY: page, "CLAUDE.md": "# Project\n"})
        places = [f"{ENTRY}:{line}" for line in lines]
        data = self.check()
        self.assertCountEqual([found["at"] for found in data["unfilled"]], places)
        clean = {"missing": False, "dead_links": [], "gone_paths": [], "stale": False, "ok": not lines}
        self.assertEqual({key: data[key] for key in clean}, clean)
        state, *findings = self.ok("check").splitlines()
        self.assertEqual("not ok" in state, bool(lines), state)
        self.assertCountEqual([finding.strip().split(": ")[0] for finding in findings], places)

    def test_an_unfilled_page_is_reported(self):
        self.assertTrue(os.path.isfile(TEMPLATE), "no template golden.md")
        with open(TEMPLATE, encoding="utf-8") as fh:
            template = fh.read()
        found = placeholders(template)
        self.assertEqual(len(found), PARTS, found)
        self.assertUnfilled(template, [line for line, _ in found])

        # Other text in angle brackets is no placeholder, nor is an answer that was written inside them.
        answers = ["Run `harness-board show <path>` for one.", "The file is <path>.", "See <https://example.invalid/>.",
                   "<We ship the parser>", "\n```\ncp <from> <to>\n```\n", "One<br>two, and `a <b> c`."]

        def page(left, before=""):
            """The template under `before`, with every placeholder answered but those numbered in `left`."""
            text = before + template
            for number, (_, placeholder) in enumerate(found):
                if number not in left:
                    text = text.replace(placeholder, answers[number])
            return text

        self.assertUnfilled(page(()), [])
        # Partly filled: just the lines of this page that still hold a placeholder, also with text beside it.
        for number, left in enumerate([(n,) for n in range(PARTS)] + [(1, 4)]):
            with self.subTest(left=left):
                text = page(left, before="Filled in part.\n" * (number + 1))
                for n in left:
                    text = text.replace(found[n][1], f"So far: {found[n][1]}")
                self.assertUnfilled(text, [line for line, row in enumerate(text.split("\n"), 1)
                                           if any(found[n][1] in row for n in left)])

    def test_the_placeholders_are_those_of_the_installed_template(self):
        plugin = os.path.join(self.tmp, "plugin")
        for folder in ("bin", "lib", "templates"):
            shutil.copytree(os.path.join(os.path.dirname(HERE), folder), os.path.join(plugin, folder),
                            ignore=shutil.ignore_patterns("__pycache__"))
        copy = os.path.join(plugin, "templates", "golden.md")
        self.assertTrue(os.path.isfile(copy), "no template golden.md")
        with open(copy, encoding="utf-8") as fh:
            template = fh.read()
        old, new = placeholders(template)[0][1], "<What only this installed template asks for>"
        write(plugin, "templates/golden.md", template.replace(old, new))
        commit(self.repo, "Write the page", {ENTRY: f"# Golden\n\n{old}\n{new}\n"})
        p = subprocess.run([sys.executable, os.path.join(plugin, "bin", "harness-golden"), "check", "--json"],
                           cwd=self.repo, env=environment(self.home), capture_output=True, text=True,
                           encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([found["at"] for found in json.loads(p.stdout).get("unfilled", [])], [f"{ENTRY}:4"])

    def test_counts_source_commits_since_the_last_change(self):
        self.change("src/app.py")
        self.change("src/new.py", "tests/test_app.py", "README.md")
        self.change("tests/test_app.py")
        self.change("README.md")
        self.change("src/app.py", message="Rename a name\n\nDocs: none, because only a rename")
        self.assertBehind(2)
        self.change_page()
        self.assertBehind(0)

        # A squash merge writes the line as a list item.
        self.change("src/app.py", message="Rename a name (#7)\n\n* Rename a name\n\n"
                                          "* Docs: none, because only a rename\n\n---------")
        self.assertBehind(0)

        # A merge commit brings its branch's commits and is none itself.
        git(self.repo, "switch", "-q", "-c", "side")
        self.change("src/app.py")
        self.change("src/new.py")
        git(self.repo, "switch", "-q", "main")
        git(self.repo, "merge", "-q", "--no-ff", "-m", "Merge side", "side")
        self.assertBehind(2)

        # The project's own committed patterns say what a test is and what is exempt.
        env = {"HARNESS_TEST_PATTERNS": "checks/**", "HARNESS_SOURCE_EXEMPT": "made/**,docs/**,.claude/**"}
        commit(self.repo, "Set the patterns", {SETTINGS: json.dumps({"env": env})})
        self.change_page()
        self.change("checks/app.py", "made/app.py")
        self.assertBehind(0)
        self.change("tests/test_app.py")
        self.assertBehind(1)

    def test_ten_commits_are_stale(self):
        for _ in range(8):
            self.change("src/app.py")
        self.change("src/app.py", message="Explain the rule\n\nWrite Docs: none, because <reason> on its own line.")
        data = self.check()
        self.assertEqual((data["commits_behind"], data["stale"], data["ok"]), (9, False, True))

        # No reason: what follows in the message is not one.
        self.change("src/app.py", message="Rename a name\n\nDocs: none, because\n\nReviewed-by: Test")
        data = self.check()
        self.assertEqual((data["commits_behind"], data["stale"], data["ok"]), (10, True, False))

    def test_the_set_comes_from_the_committed_setting(self):
        def setting(value):
            return json.dumps({"env": {"HARNESS_GOLDEN_DOCS": value}})

        two = f"{ENTRY},docs/design.md"
        self.change("src/app.py")
        self.change("src/app.py")
        self.change("docs/design.md")
        self.assertBehind(2)
        write(self.repo, SETTINGS, setting(two))
        self.assertBehind(2)
        # A session exports its own settings, which may be another project's.
        self.assertBehind(2, HARNESS_GOLDEN_DOCS=two)

        for value, path in ((two, "docs/design.md"), (f"{ENTRY}, docs/parts/*.md", "docs/parts/one.md")):
            with self.subTest(value):
                commit(self.repo, "Name the set", {SETTINGS: setting(value)})
                self.change("src/app.py")
                self.assertGreater(self.check()["commits_behind"], 0)
                self.change(path)
                data = self.check()
                self.assertEqual(data["commits_behind"], 0)
                self.assertCountEqual(data["docs"], [ENTRY, path])

    def test_all_projects_read_their_main_branch(self):
        # `local` has main alone. `remote` has a main behind its origin/main, and its origin has moved on since.
        # `trunk` has neither, so its HEAD counts.
        local, remote, trunk = self.repo, self.copy("remote"), self.copy("trunk")
        sha = {}
        for repo in (local, remote):
            git(repo, "switch", "-q", "before")
        sha[local] = git(local, "rev-parse", "main")
        sha[remote] = git(remote, "commit-tree", "-p", "main", "-m", "Landed", "main^{tree}")
        git(remote, "update-ref", "refs/remotes/origin/main", sha[remote])
        git(remote, "update-ref", "refs/heads/main", "before")
        git(remote, "remote", "add", "origin", local)
        git(trunk, "branch", "-q", "-m", "main", "trunk")
        sha[trunk] = commit(trunk, "Update the page", {ENTRY: PAGE + "\nMore.\n"})
        plain, gone = os.path.join(self.tmp, "plain"), os.path.join(self.tmp, "gone")
        os.makedirs(plain)
        paths = [local, plain, remote, gone, trunk]
        write(self.home, ".claude/harness/projects.json", json.dumps({"version": 1, "projects": [
            {"path": path, "name": f"Project {n}"} for n, path in enumerate(paths)]}))
        refs = git(remote, "for-each-ref")

        entries = json.loads(self.ok("check", "--all-projects", "--json", cwd=self.tmp))
        self.assertEqual([entry["project"] for entry in entries], [f"Project {n}" for n in range(len(paths))])
        for path, entry in zip(paths, entries):
            with self.subTest(os.path.basename(path)):
                if path in sha:
                    self.assertLessEqual(KEYS, set(entry))
                    self.assertEqual((entry["sha"], entry["missing"], entry["ok"]), (sha[path], False, True))
                    self.assertFalse(entry.get("skipped"))
                else:
                    self.assertIsInstance(entry["skipped"], str)
                    self.assertTrue(entry["skipped"].strip(), "no reason")
        self.assertEqual(git(remote, "for-each-ref"), refs, "a check fetched")
        self.ok("check", "--all-projects", cwd=self.tmp)

        # One project alone is read at its HEAD, here the old branch without the page.
        data = self.check("--repo", local, cwd=self.tmp)
        self.assertEqual((data["sha"], data["missing"]), (git(local, "rev-parse", "before"), True))

    def test_a_folder_without_git_is_refused(self):
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain)
        for args, cwd in ((("--repo", plain), self.repo), ((), plain), (("--json",), plain),
                          (("--repo", os.path.join(self.tmp, "gone")), self.repo)):
            p = self.run_tool("check", *args, cwd=cwd)
            self.assertEqual(p.returncode, 1, f"{args}: {p.stdout}{p.stderr}")
            self.assertEqual(len(p.stderr.strip().splitlines()), 1, f"{args}: {p.stderr}")


if __name__ == "__main__":
    unittest.main()
