"""What the tests of the golden page share: the installed template and its placeholders (ticket #955), read here
independently of the tool under test, and a throwaway repository with harness-golden run in it (#957).

Each test's first run of the tool is a real process, its further runs are in this process
(gitrepo_support.run_in_process). A module that uses GoldenTest imports setUpModule and tearDownModule with it.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from gitrepo_support import GIT, copy_repo, make_template, run_in_process  # noqa: E402

TEMPLATE = os.path.join(os.path.dirname(HERE), "templates", "golden.md")
PARTS = 6  # goal, live now, how the parts fit, decisions in force, dead ends, where everything else is
COMMENT = re.compile(r"<!--.*?-->", re.S)  # a note to whoever edits the page, never a placeholder
PLACEHOLDER = re.compile(r"<[^<>\n]+>")

TOOL = os.path.join(os.path.dirname(HERE), "bin", "harness-golden")
PATH = os.pathsep.join([os.path.dirname(GIT), "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
DATE = "2027-01-01T08:00:00Z"
ENTRY = "docs/golden.md"
PAGE = "# Golden\n\nThe parts are in [design](design.md), the program is `src/app.py`.\n"
_ROOT = {}


def without_comments(text):
    """`text` with its HTML comments blank, its line breaks kept."""
    return COMMENT.sub(lambda comment: re.sub(r"[^\n]", " ", comment.group()), text)


def placeholders(text):
    """(line, placeholder) of each `<...>` of `text` outside its comments."""
    return [(number, found) for number, line in enumerate(without_comments(text).split("\n"), 1)
            for found in PLACEHOLDER.findall(line)]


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


class GoldenTest(unittest.TestCase):
    """A copy of the template and a home of its own."""
    maxDiff = None

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="harness-golden-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.repo = self.copy("repo")
        self.started = False

    def copy(self, name):
        repo = os.path.join(self.tmp, name)
        copy_repo(Path(_ROOT["template"]), Path(repo))
        return repo

    def run_tool(self, *args, cwd=None, timeout=60, **extra):
        cwd, env = cwd or self.repo, environment(self.home, **extra)
        if self.started:
            return run_in_process(TOOL, args, cwd=cwd, env=env)
        self.started = True
        return subprocess.run([sys.executable, TOOL, *args], cwd=cwd, env=env, capture_output=True, text=True,
                              encoding="utf-8", stdin=subprocess.DEVNULL, timeout=timeout)

    def ok(self, *args, **kw):
        p = self.run_tool(*args, **kw)
        self.assertEqual(p.returncode, 0, f"{args}: {p.stderr}")
        return p.stdout
