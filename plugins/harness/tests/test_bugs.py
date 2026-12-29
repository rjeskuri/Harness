"""Tests for harness-bugs (ticket #864): one line per bug in <git common dir>/harness-bugs/bugs.md.

    python3 -m unittest discover -s plugins/harness/tests -p test_bugs.py

Each test's first run of the tool is a real process, its further runs are in this process
(gitrepo_support.run_in_process); the parallel test starts real processes only. The clock is pinned with
HARNESS_NOW, and the zone is twelve hours behind UTC, so a local date would show as the day before. How an id
is made is the tool's own business: the tests pin its shape (8 hex digits) and that no two lines share one.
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

TOOL = os.path.join(os.path.dirname(HERE), "bin", "harness-bugs")
PATH = os.pathsep.join([os.path.dirname(GIT), "/usr/bin", "/bin", "/usr/sbin", "/sbin"])

DAY = "2026-12-29T08:30:00Z"
NEXT_DAY = "2026-12-30T08:30:00Z"
TEXT = "A scheduled job stores the checkout's absolute path, so it fails unnoticed after the folder moves."
PLACE = "scripts/install.sh:222"
EXAMPLE = (TEXT, "--at", PLACE, "--ticket", "811")
EXAMPLE_FILE = f"""# Bugs

One line per bug: the kind of mistake first, then what goes wrong. To add one by hand, write `- <text>` under "Not grouped".

## Not grouped

- {TEXT} [<id> 2026-12-29 #811 at {PLACE}]
"""
ID = r"[0-9a-f]{8}"

_ROOT = {}


def setUpModule():
    _ROOT["path"] = os.path.realpath(tempfile.mkdtemp(prefix="harness-bugs-module-"))


def tearDownModule():
    shutil.rmtree(_ROOT["path"], True)


class Bugs(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="harness-bugs-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.makedirs(os.path.join(self.tmp, "home"))
        template = os.path.join(_ROOT["path"], "template")
        if not os.path.isdir(template):
            make_template(Path(template), self.env())
        self.repo = os.path.join(self.tmp, "repo")
        copy_repo(Path(template), Path(self.repo))
        self.folder = os.path.join(self.repo, ".git", "harness-bugs")
        self.file = os.path.join(self.folder, "bugs.md")
        self.started = False

    # ------------------------------------------------------------ helpers
    def env(self, now=DAY):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "HARNESS_", "GIT_"))}
        env.update(HOME=os.path.join(self.tmp, "home"), PATH=PATH, HARNESS_NOW=now, TZ="AAA+12",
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
        """`list --json`'s lines by text, once no two share an id."""
        rows = json.loads(self.ok("list", "--json", *args, **kw))["lines"]
        self.assertEqual(len({row["id"] for row in rows}), len(rows), rows)
        return rows

    def read(self):
        with open(self.file, "rb") as fh:
            return fh.read()

    def write(self, text):
        with open(self.file, "w", encoding="utf-8") as fh:
            fh.write(text)

    # ------------------------------------------------------------ tests
    def test_a_noted_line_is_in_the_file(self):
        bug = self.add(*EXAMPLE)
        self.assertEqual(self.read().decode("utf-8"), EXAMPLE_FILE.replace("<id>", bug))
        self.assertTrue(os.access(TOOL, os.X_OK), "the tool is not executable")

        # Every mark in its order, the place last and as given; a mark not given leaves nothing behind.
        rows = [
            (("The parser drops x[0]",), "", (None, None, False)),
            (("A path with a space", "--at", "docs/my notes.md:12"), " at docs/my notes.md:12",
             (None, "docs/my notes.md:12", False)),
            (("A path without a line", "--private", "--at", "docs/private at home.md"),
             " private at docs/private at home.md", (None, "docs/private at home.md", True)),
            (("All three marks", "--at", "a b.py:3", "--private", "--ticket", "7"), " #7 private at a b.py:3",
             (7, "a b.py:3", True)),
            (("Only private", "--private"), " private", (None, None, True)),
        ]
        for args, marks, fields in rows:
            with self.subTest(args=args):
                bug = self.add(*args)
                self.assertIn(f"- {args[0]} [{bug} 2026-12-29{marks}]", self.read().decode("utf-8").splitlines())
                row = next(row for row in self.lines() if row["id"] == bug)
                self.assertEqual((row["text"], row["ticket"], row["at"], row["private"]), (args[0], *fields))

        # `add --json` prints JSON that names the new line.
        out = self.ok("add", "Noted as JSON", "--json")
        json.loads(out)
        self.assertIn(next(row["id"] for row in self.lines() if row["text"] == "Noted as JSON"), out)

    def test_list_and_path(self):
        self.assertEqual(self.ok("list").strip(), "no bugs noted yet")
        self.ok("list", "--json")
        before = self.ok("path").strip()
        self.assertTrue(os.path.isabs(before), before)
        self.assertEqual(os.path.realpath(before), self.file)
        self.assertFalse(os.path.exists(self.folder), "a read created the folder")

        first = self.add(*EXAMPLE)
        second = self.add("A flag is read twice.", now=NEXT_DAY)
        self.assertEqual(self.ok("path").strip(), before)
        data = json.loads(self.ok("list", "--json"))
        self.assertEqual(set(data), {"path", "lines"})
        self.assertEqual(os.path.realpath(data["path"]), self.file)
        self.assertCountEqual(data["lines"], [
            {"id": first, "date": "2026-12-29", "ticket": 811, "at": PLACE, "review": False, "private": False,
             "text": TEXT},
            {"id": second, "date": "2026-12-30", "ticket": None, "at": None, "review": False, "private": False,
             "text": "A flag is read twice."},
        ])
        shown = self.ok("list")
        for part in (first, "2026-12-29", "811", PLACE, TEXT, second, "2026-12-30", "A flag is read twice."):
            self.assertIn(part, shown)

    def test_every_worktree_shares_one_file(self):
        linked = os.path.join(self.tmp, "linked")
        self.git(self.repo, "worktree", "add", "-q", "-b", "t/1-linked", linked)
        self.add("Noted in the main checkout")
        self.add("Noted in the linked worktree", cwd=linked)
        self.add("Noted from elsewhere", "--repo", linked, cwd=self.tmp)
        texts = {"Noted in the main checkout", "Noted in the linked worktree", "Noted from elsewhere"}
        for where, kw in (("main", {"cwd": self.repo}), ("linked", {"cwd": linked})):
            with self.subTest(where=where):
                self.assertEqual({row["text"] for row in self.lines(**kw)}, texts)
                self.assertEqual(os.path.realpath(self.ok("path", **kw).strip()), self.file)
                self.assertEqual(self.git(kw["cwd"], "status", "--porcelain"), "")
        self.assertEqual({row["text"] for row in self.lines("--repo", self.repo, cwd=self.tmp)}, texts)
        self.assertEqual(os.path.realpath(self.ok("path", "--repo", linked, cwd=self.tmp).strip()), self.file)

    def test_the_same_call_twice_notes_one_line(self):
        first = self.add(*EXAMPLE)
        once = self.read()
        self.assertEqual(self.ok("add", *EXAMPLE).strip(), f"already noted as {first}")
        self.assertEqual(self.read(), once)

        # Another ticket, place or day is another line.
        self.add(TEXT, "--at", PLACE, "--ticket", "812")
        self.add(TEXT, "--at", "scripts/install.sh:223", "--ticket", "811")
        self.add(TEXT, "--at", PLACE)
        self.add(*EXAMPLE, now=NEXT_DAY)
        self.assertEqual(len(self.lines()), 5)

        # --private marks the line that is there, once, and a later call without it does not take it away.
        self.assertEqual(self.ok("add", *EXAMPLE, "--private").strip(), f"now private: {first}")
        self.assertIn(f"- {TEXT} [{first} 2026-12-29 #811 private at {PLACE}]", self.read().decode("utf-8").splitlines())
        for args in ((*EXAMPLE, "--private"), EXAMPLE):
            with self.subTest(args=args):
                self.assertEqual(self.ok("add", *args).strip(), f"already noted as {first}")
        rows = self.lines()
        self.assertEqual(len(rows), 5)
        self.assertEqual([row["id"] for row in rows if row["private"]], [first])

    def test_parallel_adds_lose_nothing(self):
        texts = [f"Parallel bug number {n}" for n in range(8)]
        procs = [subprocess.Popen([sys.executable, TOOL, "add", text], cwd=self.repo, env=self.env(),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for text in texts]
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, out + err)
        self.assertCountEqual([row["text"] for row in self.lines()], texts)
        noted = [line for line in self.read().decode("utf-8").splitlines() if line.startswith("- ")]
        self.assertEqual(len(noted), 8)

    def test_a_refused_line_writes_nothing(self):
        github = "gh" + "p_" + "aB3" * 12
        aws = "AK" + "IA" + "ABCD1234" * 2
        bad = {
            "empty": "",
            "only spaces": "   ",
            "141 characters": "x" * 141,
            "a GitHub token": f"The log prints {github} in full",
            "an AWS key id": f"The log prints {aws} in full",
        }
        for name, text in bad.items():
            with self.subTest(name, file="none yet"):
                self.refused("add", text)
                self.assertFalse(os.path.exists(self.folder), "a refused line created the folder")

        # Characters are counted, not bytes: 140 of them, some two bytes long.
        longest = "é" * 20 + "x" * 120
        self.add(longest)
        self.assertEqual([row["text"] for row in self.lines()], [longest])
        before = self.read()
        for name, text in bad.items():
            with self.subTest(name, file="one line"):
                err = self.refused("add", text)
                self.assertEqual(self.read(), before)
                self.assertNotIn(github, err)
                self.assertNotIn(aws, err)

    def test_a_line_written_by_hand_is_kept(self):
        typed = "A flag is read twice."
        long = "A line typed by hand may run on. " + "It says a little more each time. " * 5 + "Then it ends."
        self.assertGreater(len(long), 140)
        first = self.add(*EXAMPLE)
        # The last line has no newline, as some editors leave it.
        self.write(self.read().decode("utf-8") + f"- {typed}\n- {long}")
        self.assertIn(typed, self.ok("list"))

        # The date is the day of the next write, for the typed lines only.
        self.add("The next bug", now=NEXT_DAY)
        text = self.read().decode("utf-8")
        for kept in (typed, long):
            with self.subTest(kept=kept[:30]):
                self.assertRegex(text, rf"(?m)^- {re.escape(kept)} \[{ID} 2026-12-30\]$")
        self.assertIn(f"- {TEXT} [{first} 2026-12-29 #811 at {PLACE}]", text.splitlines())
        self.assertCountEqual([(row["text"], row["date"]) for row in self.lines()],
                              [(TEXT, "2026-12-29"), (typed, "2026-12-30"), (long, "2026-12-30"),
                               ("The next bug", "2026-12-30")])

        # From then on they are lines like any other: another write changes neither their id nor their day.
        kept = [line for line in text.splitlines() if line.startswith("- ")]
        self.add("One more bug", now="2026-12-31T08:30:00Z")
        self.assertLessEqual(set(kept), set(self.read().decode("utf-8").splitlines()))

    def test_an_unreadable_line_stops_the_tool(self):
        self.add(*EXAMPLE)
        good = self.read().decode("utf-8").splitlines(keepends=True)
        for at in (len(good), len(good) - 1):     # after the noted line, then before it
            number = at + 1
            self.write("".join(good[:at] + ["some stray words\n"] + good[at:]))
            before = self.read()
            for args in (("list",), ("add", "A flag is read twice.")):
                with self.subTest(number=number, args=args):
                    self.assertRegex(self.refused(*args), rf"\b{number}\b")
                    self.assertEqual(self.read(), before)


if __name__ == "__main__":
    unittest.main()
