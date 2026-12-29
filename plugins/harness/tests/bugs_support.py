"""Fixtures of the harness-bugs suite (test_bugs*.py): a throwaway repository and the tool run in it.

Each test's first run of the tool is a real process, its further runs are in this process
(gitrepo_support.run_in_process). The clock is pinned with HARNESS_NOW, and the zone is twelve hours behind UTC, so a
local date would show as the day before. A module that uses BugsTest imports setUpModule and tearDownModule with it.
"""

from __future__ import annotations

import hashlib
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

# The example of #867 and #868: a file with one pattern and five open lines, and a grouper's answer to it.
TITLE = "A scheduled step stops and nobody is told"
CHANGE = "Every scheduled job reports its own failure in the notification."
NEW_TITLE = "Missing input counts as a pass"
NEW_CHANGE = "A check that cannot read its input fails."
OPEN = "## Not grouped"
ONE = f"## 1. {TITLE}"
TWO = f"## 2. {NEW_TITLE}"
INTRO = ['# Bugs', 'One line per bug: the kind of mistake first, then what goes wrong. To add one by hand, write '
         '`- <text>` under "Not grouped".']
PRIVATE_TEXT = "A timer is removed by an update, so the step never runs again."
START = f"""{INTRO[0]}

{INTRO[1]}

Grouped: 2026-12-27T08:31:04Z, open 5b1e77a0

{ONE}

Change: {CHANGE}

- A nightly job points at a folder that moved, so it fails unseen. [1a2b3c01 2026-12-20 #101 review at bin/nightly:12]
- A job ends with an error that only its log holds, so nobody looks. [1a2b3c02 2026-12-21 #102 at bin/nightly:40]
- {PRIVATE_TEXT} [1a2b3c03 2026-12-22 #102 private]

{OPEN}

- A missing report counts as a pass, so a check that never ran is green. [1a2b3c04 2026-12-23 #103 review at bin/gate:8]
- An empty list of checks counts as all green. [1a2b3c05 2026-12-23 #103 review at bin/gate:30]
- A file that cannot be read counts as no problem. [1a2b3c06 2026-12-24 #104 review at bin/scan:5]
- A watchdog dies and no message is sent. [1a2b3c07 2026-12-24 #105 review at bin/watch:77]
- A date is compared as text, so the order is wrong. [1a2b3c08 2026-12-24 #106 review at bin/report:19]
"""
LINE = {n: next(x for x in START.splitlines() if f"[1a2b3c{n:02d} " in x) for n in range(1, 9)}
TEXT = {n: line[2:line.index(" [1a2b3c")] for n, line in LINE.items()}

EXAMPLE = [(7, 1), (4, "a"), (5, "a"), (6, "a"), (8, None)]
NEW = [{"key": "a", "title": NEW_TITLE, "change": NEW_CHANGE}]
# What `list --json` says of a pattern that was neither checked nor marked fixed (#869).
UNCHECKED = {"check": None, "needs_check": True, "since_fixed": None}
SUMMARY = "4 lines grouped, 1 new pattern (2), 1 line left open"
GROUPED = {ONE: ([f"Change: {CHANGE}"], [LINE[n] for n in (1, 2, 3, 7)]),
           TWO: ([f"Change: {NEW_CHANGE}"], [LINE[n] for n in (4, 5, 6)]),
           OPEN: ([], [LINE[8]])}


def bug(n):
    return n if isinstance(n, str) else f"1a2b3c{n:02d}"


def reply(lines, new=NEW):
    """The grouper's answer: `lines` as (line, pattern) pairs, a line by its number in START or its id."""
    return {"lines": [{"id": bug(n), "pattern": pattern} for n, pattern in lines], "new": list(new)}


def grouped_line(now, *open_ids):
    """The head's line after a grouping at `now` that left `open_ids` open."""
    digest = hashlib.sha256("\n".join(sorted(bug(n) for n in open_ids)).encode("utf-8")).hexdigest()[:8]
    return f"Grouped: {now}, open {digest}"


def ungrouped_file(lines):
    return f"{INTRO[0]}\n\n{INTRO[1]}\n\n{OPEN}\n\n" + "".join(f"{line}\n" for line in lines)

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

    def answer(self, reply_):
        """The path of a file that holds the answer, a text as it is and anything else as JSON."""
        path = os.path.join(self.tmp, "answer.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(reply_ if isinstance(reply_, str) else json.dumps(reply_))
        return path

    def group(self, reply_, *args, **kw):
        """`group --answer --json`, which must be accepted; what it prints."""
        return json.loads(self.ok("group", "--answer", self.answer(reply_), "--json", *args, **kw))

    def request(self, *args, **kw):
        """`group --print`'s JSON."""
        return json.loads(self.ok("group", "--print", *args, **kw))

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

    def parts(self):
        """(the head's lines, {heading: (the lines at its top, its bug lines sorted)})."""
        head, sections, into = [], {}, None
        for line in self.read().decode("utf-8").splitlines():
            if line.startswith("## "):
                self.assertNotIn(line, sections)
                into = sections[line] = ([], [])
            elif line and into is None:
                head.append(line)
            elif line:
                into[line.startswith("- ")].append(line)
        return head, {heading: (top, sorted(bugs)) for heading, (top, bugs) in sections.items()}

    def assertSections(self, expected):
        self.assertEqual(self.parts()[1], {heading: (top, sorted(bugs)) for heading, (top, bugs) in expected.items()})
