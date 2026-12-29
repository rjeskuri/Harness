"""Fixtures of the harness-bugs suite (test_bugs*.py): a throwaway repository and the tool run in it.

Each test's first run of the tool is a real process, its further runs are in this process
(gitrepo_support.run_in_process). The clock is pinned with HARNESS_NOW, and the zone is twelve hours behind UTC, so a
local date would show as the day before. A module that uses BugsTest imports setUpModule and tearDownModule with it.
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

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from gitrepo_support import GIT, copy_repo, make_template, run_in_process  # noqa: E402

TOOL = os.path.join(os.path.dirname(HERE), "bin", "harness-bugs")
PATH = os.pathsep.join([os.path.dirname(GIT), "/usr/bin", "/bin", "/usr/sbin", "/sbin"])

DAY = "2026-12-29T08:30:00Z"
NEXT_DAY = "2026-12-30T08:30:00Z"
ID = r"[0-9a-f]{8}"

_ROOT = {}


def setUpModule():
    _ROOT["path"] = os.path.realpath(tempfile.mkdtemp(prefix="harness-bugs-module-"))


def tearDownModule():
    shutil.rmtree(_ROOT["path"], True)


class BugsTest(unittest.TestCase):
    """A repository with one commit and a home of its own; `file` is where its bug list would be."""
    maxDiff = None

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="harness-bugs-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        template = os.path.join(_ROOT["path"], "template")
        if not os.path.isdir(template):
            make_template(Path(template), self.env())
        self.repo = os.path.join(self.tmp, "repo")
        copy_repo(Path(template), Path(self.repo))
        self.folder = os.path.join(self.repo, ".git", "harness-bugs")
        self.file = os.path.join(self.folder, "bugs.md")
        self.started = False

    def env(self, now=DAY):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "HARNESS_", "GIT_"))}
        env.update(HOME=self.home, PATH=PATH, HARNESS_NOW=now, TZ="AAA+12",
                   GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
                   GIT_CEILING_DIRECTORIES=os.path.dirname(self.tmp),
                   GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@test.invalid",
                   GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@test.invalid")
        return env

    def git(self, cwd, *args):
        p = subprocess.run([GIT, "-C", cwd, *args], env=self.env(), capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(p.returncode, 0, f"git {' '.join(args)}: {p.stderr}")
        return p.stdout

    def run_tool(self, *args, cwd=None, now=DAY):
        cwd = cwd or self.repo
        if self.started:
            return run_in_process(TOOL, args, cwd=cwd, env=self.env(now))
        self.started = True
        return subprocess.run([sys.executable, TOOL, *args], cwd=cwd, env=self.env(now), capture_output=True,
                              text=True, encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)

    def ok(self, *args, **kw):
        p = self.run_tool(*args, **kw)
        self.assertEqual(p.returncode, 0, f"{args}: {p.stderr}")
        return p.stdout

    def refused(self, *args, **kw):
        """The run exits 1 with one line on stderr, which is returned."""
        p = self.run_tool(*args, **kw)
        self.assertEqual(p.returncode, 1, f"{args}: {p.stdout}{p.stderr}")
        self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
        return p.stderr

    def add(self, *args, **kw):
        """A call that must add a line; returns the id it prints."""
        out = self.ok("add", *args, **kw).strip()
        m = re.fullmatch(rf"added ({ID}): (.*)", out)
        self.assertIsNotNone(m, out)
        self.assertEqual(m.group(2), args[0])
        return m.group(1)

    def lines(self, *args, **kw):
        """`list --json`'s lines, once no two share an id."""
        rows = json.loads(self.ok("list", "--json", *args, **kw))["lines"]
        self.assertEqual(len({row["id"] for row in rows}), len(rows), rows)
        return rows

    def read(self):
        with open(self.file, "rb") as fh:
            return fh.read()

    def write(self, text):
        os.makedirs(self.folder, exist_ok=True)
        with open(self.file, "w", encoding="utf-8") as fh:
            fh.write(text)
