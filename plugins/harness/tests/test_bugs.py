"""Tests for harness-bugs (ticket #864): one line per bug in <git common dir>/harness-bugs/bugs.md.

    python3 -m unittest discover -s plugins/harness/tests -p test_bugs.py

The fixtures are in bugs_support.py; the parallel test starts real processes only. How an id is made is the
tool's own business: the tests pin its shape (8 hex digits) and that no two lines share one.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from bugs_support import ID, NEXT_DAY, TOOL, BugsTest, setUpModule, tearDownModule  # noqa: E402,F401

TEXT = "A scheduled job stores the checkout's absolute path, so it fails unnoticed after the folder moves."
PLACE = "scripts/install.sh:222"
EXAMPLE = (TEXT, "--at", PLACE, "--ticket", "811")
EXAMPLE_FILE = f"""# Bugs

One line per bug: the kind of mistake first, then what goes wrong. To add one by hand, write `- <text>` under "Not grouped".

## Not grouped

- {TEXT} [<id> 2026-12-29 #811 at {PLACE}]
"""


class Bugs(BugsTest):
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
        self.assertEqual(set(data), {"path", "patterns", "lines"})
        self.assertEqual(os.path.realpath(data["path"]), self.file)
        self.assertEqual(data["patterns"], [])
        self.assertCountEqual(data["lines"], [
            {"id": first, "date": "2026-12-29", "ticket": 811, "at": PLACE, "review": False, "private": False,
             "text": TEXT, "pattern": None},
            {"id": second, "date": "2026-12-30", "ticket": None, "at": None, "review": False, "private": False,
             "text": "A flag is read twice.", "pattern": None},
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
