"""Tests for the findings of the daily review (ticket #957): `harness-golden review --answer`, `list`, `show`, `drop`,
and `planned` (#964).

    python3 -m unittest discover -s plugins/harness/tests -p test_golden_findings.py

The fixtures are in golden_support.py, and golden_review_support.py has the scripted `gh` that every run here gets. An
answer is `{"findings": [...], "known": [...]}`. Of the output as text the tests read the numbers of `<n> new`,
`<n> closed` and `<n> refused`, and of `--json` the fields that the ticket names.

Settled here for #964: a planned finding is still in `list`, and in the prompt of the next review, or no review could
say that it still holds. Left open: its key and its state in the file and in `--json`; which call of gh asks for the
ticket; what a review means that says nothing of a planned finding; planning a finding that has ended.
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
from golden_review_support import ReviewTest, setUpModule, tearDownModule  # noqa: E402,F401
from golden_support import ENTRY, TOOL, commit, environment, git, write  # noqa: E402

APP = "src/app.py"
NIGHT = "The job runs every night at 05:30."
START = "START = '06:00'"
GOLDEN_TEXT, APP_TEXT = f"# Golden\n\n{NIGHT}\n", f'"""The job."""\n{START}\n'
PROOF = ((f"{ENTRY}:3", NIGHT), (f"{APP}:2", START))
TITLE = "The page and the code name different times"
CHANGE = "The page says when the job really starts."
# Seven more things to find, each proven by a line of its own in a document and in the code; not in the alphabet's order.
PARTS = ["golf", "bravo", "echo", "alpha", "foxtrot", "delta", "charlie"]
DOC, CODE = "docs/parts.md", "src/parts.py"


def finding(title=TITLE, proof=PROOF, **fields):
    return {"kind": "contradiction", "title": title, "change": CHANGE, "private": False,
            "proof": [{"at": at, "quote": quote} for at, quote in proof], **fields}


def part(name):
    line = PARTS.index(name) + 1
    return finding(f"Part {name} is not on", ((f"{DOC}:{line}", f"Part {name} is on."),
                                              (f"{CODE}:{line}", f"{name} = False")))


def still(number, holds, why="The code was read again."):
    return {"number": number, "holds": holds, "why": why}


class Findings(ReviewTest):
    def setUp(self):
        super().setUp()
        commit(self.repo, "Add what the findings are about", {
            ENTRY: GOLDEN_TEXT, APP: APP_TEXT, DOC: "".join(f"Part {name} is on.\n" for name in PARTS),
            CODE: "".join(f"{name} = False\n" for name in PARTS)})
        self.file = os.path.join(self.repo, ".git", "harness-golden", "findings.json")
        self.written = 0

    def answer(self, *findings, known=(), text=None):
        """The path of a new file with this answer, or with `text` as it is."""
        self.written += 1
        name = f"answer-{self.written}.json"
        write(self.tmp, name, json.dumps({"findings": findings, "known": known}) if text is None else text)
        return os.path.join(self.tmp, name)

    def review(self, *findings, known=(), args=(), **kw):
        """`review` of this answer, which must be accepted; what it prints."""
        return self.ok("review", "--answer", self.answer(*findings, known=known), *args, **kw)

    def assertReviewed(self, out, **counts):
        """The output has these counts; one of 0 may be left out."""
        for word, count in counts.items():
            told = re.search(rf"(?<![\w.:])(\d+) (?:findings? )?{word}\b", out)
            self.assertEqual(int(told[1]) if told else 0, count, f"{word}: {out}")

    def rows(self, *args, **kw):
        return json.loads(self.ok("list", "--json", *args, **kw))["findings"]

    def titles(self, *args, **kw):
        """{number: title} of what `list` shows, once no two share a number."""
        rows = self.rows(*args, **kw)
        found = {row["number"]: row["title"] for row in rows}
        self.assertEqual(len(found), len(rows), rows)
        return found

    def refused(self, *args, **kw):
        """The run exits 1 with one line on stderr; all that it printed."""
        p = self.run_tool(*args, **kw)
        self.assertEqual(p.returncode, 1, f"{args}: {p.stdout}{p.stderr}")
        self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
        return p.stdout + p.stderr

    def read(self):
        """The file's bytes, None without one."""
        if not os.path.exists(self.file):
            return None
        with open(self.file, "rb") as fh:
            return fh.read()

    def test_a_proven_finding_is_stored(self):
        linked = os.path.join(self.tmp, "linked")
        git(self.repo, "worktree", "add", "-q", "-b", "t/1-linked", linked)
        self.assertReviewed(self.review(finding()), new=1, refused=0, closed=0)
        self.assertIsInstance(json.loads(self.read()), dict)

        for cwd in (self.repo, linked):
            with self.subTest(cwd=os.path.basename(cwd)):
                line = next(line for line in self.ok("list", cwd=cwd).splitlines() if TITLE in line)
                self.assertRegex(line, r"\b1\b")
                self.assertEqual(self.titles(cwd=cwd), {1: TITLE})
                shown = self.ok("show", "1", cwd=cwd)
                for text in (TITLE, CHANGE, *PROOF[0], *PROOF[1]):
                    self.assertIn(text, shown)
                data = json.loads(self.ok("show", "1", "--json", cwd=cwd))
                self.assertEqual({key: data[key] for key in ("number", "kind", "title", "change", "private")},
                                 {"number": 1, "kind": "contradiction", "title": TITLE, "change": CHANGE,
                                  "private": False})
                self.assertEqual([(place["at"], place["quote"]) for place in data["proof"]], list(PROOF))
                self.assertEqual(git(cwd, "status", "--porcelain"), "")

        # A review in the linked worktree, and one of the project from elsewhere, go into the same file.
        self.review(finding("Found in the linked worktree", kind="rule"), cwd=linked)
        out = self.review(finding("Found from elsewhere", kind="decision"), args=("--repo", linked, "--json"),
                          cwd=self.tmp)
        self.assertIsInstance(json.loads(out), dict)
        self.assertEqual(self.titles(), {1: TITLE, 2: "Found in the linked worktree", 3: "Found from elsewhere"})

    def test_a_wrong_quote_is_refused(self):
        doc, code = PROOF
        rows = {
            "a word of the document changed": ((doc[0], NIGHT.replace("night", "day")), code),
            "a word of the code changed": (doc, (code[0], START.replace("START", "BEGIN"))),
            "one place": (doc,),
            "the same place twice": (doc, doc),
            "another line of the file": ((f"{ENTRY}:1", NIGHT), code),
            "a line after the last": (doc, (f"{APP}:30", START)),
            "a file that the commit has not": (doc, ("src/gone.py:2", START)),
        }
        said = {}
        for name, proof in rows.items():
            with self.subTest(name):
                said[name] = self.review(finding(proof=proof))
                self.assertReviewed(said[name], refused=1, new=0)
                self.assertEqual(self.titles("--all"), {})
        self.assertNotEqual(said.get("a word of the document changed"), said.get("one place"), "no reason is given")

        # It takes nothing from the finding beside it.
        out = self.review(finding(proof=rows["a word of the code changed"]), part("echo"), finding(proof=(doc,)))
        self.assertReviewed(out, refused=2, new=1)
        self.assertEqual(self.titles("--all"), {1: part("echo")["title"]})

    def test_the_quotes_are_read_in_the_reviewed_commit(self):
        later = "START = '07:00'"
        other = finding("Only on the branch", (PROOF[0], (f"{APP}:2", later)), kind="rule")
        git(self.repo, "switch", "-q", "-c", "side")
        side = commit(self.repo, "Start later", {APP: APP_TEXT.replace(START, later)})
        write(self.repo, ENTRY, "# An edit that nobody committed\n")

        # Without --sha it is main, whatever is checked out.
        self.assertReviewed(self.review(other), refused=1, new=0)
        self.assertReviewed(self.review(finding()), new=1, refused=0)
        self.assertReviewed(self.review(other, args=("--sha", side)), new=1, refused=0)
        self.assertEqual(self.titles(), {1: TITLE, 2: "Only on the branch"})

        # Main is origin/main as last fetched where there is one, as for `check --all-projects`.
        other["kind"] = "decision"
        self.assertReviewed(self.review(other), refused=1, new=0)
        git(self.repo, "update-ref", "refs/remotes/origin/main", side)
        self.assertReviewed(self.review(other), new=1, refused=0)

    def test_spaces_and_line_breaks_do_not_count(self):
        name = "docs/table.md"
        commit(self.repo, "Add a table", {name: "# Table\n|  job\t|   every   night | one more column |\n"})
        quote = "| job | every night |"

        def table(text, title="The table\nis\nold"):
            return finding(title, ((f"{name}:2", text), PROOF[1]), change="Write it\nagain.")

        # Runs of spaces are one space, not none.
        self.assertReviewed(self.review(table("|job|every night|")), refused=1, new=0)
        self.assertReviewed(self.review(table("| job  |\nevery\tnight |")), new=1, refused=0)
        data = json.loads(self.ok("show", "1", "--json"))
        self.assertEqual((data["title"], data["change"]), ("The table is old", "Write it again."))
        self.assertReviewed(self.review(table(quote)), new=0, refused=0)
        self.assertEqual(list(self.titles("--all")), [1])

    def test_a_known_finding_is_not_told_twice(self):
        self.review(finding())

        def assert_known(name, *findings):
            with self.subTest(name):
                before = self.titles("--all")
                self.assertReviewed(self.review(*findings), new=0, refused=0)
                self.assertEqual(self.titles("--all"), before)

        assert_known("the same answer", finding())
        # One place in common is enough, whatever the words of the finding are.
        assert_known("another title and one other place",
                     finding("Said in other words", (part("golf")["proof"][0].values(), PROOF[1])))

        commit(self.repo, "Add lines above", {ENTRY: GOLDEN_TEXT.replace(NIGHT, f"More.\n\n{NIGHT}"),
                                              APP: f"# A note.\n{APP_TEXT}"})
        moved = ((f"{ENTRY}:5", NIGHT), (f"{APP}:3", START))
        assert_known("the lines moved", finding(proof=moved))

        self.ok("drop", "1", "--why", "on purpose")
        self.assertEqual((self.titles(), self.titles("--all")), ({}, {1: TITLE}))
        self.assertIn("on purpose", self.ok("show", "1"))
        assert_known("dropped", finding(proof=moved))
        self.assertEqual(self.titles(), {})

        # Another kind is new, and so is the same text in another file. Within one answer the second is known.
        commit(self.repo, "Say it twice", {"docs/copy.md": f"{NIGHT}\n", "src/copy.py": f"{START}\n"})
        copied = (("docs/copy.md:1", NIGHT), ("src/copy.py:1", START))
        out = self.review(finding("Another kind", moved, kind="rule"), finding("The same again", moved, kind="rule"),
                          finding("Another file", copied))
        self.assertReviewed(out, new=2, refused=0)
        self.assertEqual(self.titles(), {2: "Another kind", 3: "Another file"})

    def test_a_finding_that_no_longer_holds_is_closed(self):
        self.review(finding())
        self.assertReviewed(self.review(known=[still(1, True)]), closed=0)
        self.assertEqual(self.titles(), {1: TITLE})
        self.assertReviewed(self.review(known=[still(1, False)]), closed=1, new=0)
        self.assertEqual((self.titles(), self.titles("--all")), ({}, {1: TITLE}))
        self.assertIn(TITLE, self.ok("show", "1"))

        # Nobody says anything about number 2: it stays while one of its lines is in its file, wherever it stands.
        self.review(finding(kind="rule"))
        for message, files, left in (
                ("Move one line and delete the other's file", {ENTRY: f"More.\n\n{GOLDEN_TEXT}", APP: None}, [2]),
                ("Move the last line to another file", {ENTRY: "# Golden\n", "docs/old.md": f"{NIGHT}\n"}, [])):
            with self.subTest(message):
                commit(self.repo, message, files)
                self.assertReviewed(self.review(), closed=1 - len(left), new=0)
                self.assertEqual(list(self.titles()), left)
        self.assertEqual(sorted(self.titles("--all")), [1, 2])

    def tickets(self, **states):
        """The tickets that gh can read from now on, t44="OPEN", whichever way the tool asks; without any, gh fails."""
        rows = [{"number": int(name[1:]), "title": "Fix it", "body": "", "state": state, "labels": []}
                for name, state in states.items()]
        calls = [{"match": ["issue", "view", str(row["number"])], "fields": True, "stdout_json": row} for row in rows]
        calls += [{"issue": row["number"], "data": row} for row in rows]
        write(self.tmp, "gh.json", json.dumps({"calls": calls}))

    def planned(self):
        """{number: the ticket that `list` says its fix is planned in, None without one} of the open findings."""
        rows = {}
        for line in self.ok("list").splitlines():
            number, ticket = re.match(r"\W*(\d+)\b", line), re.search(r"\bplanned in #(\d+)", line)
            if number:
                rows[int(number[1])] = int(ticket[1]) if ticket else None
        return rows

    def test_a_planned_finding_waits_for_its_ticket(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/o/r.git")
        log = {"FAKEGH_LOG": os.path.join(self.tmp, "gh.log")}
        self.tickets()
        self.review(finding(), part("echo"), part("golf"))
        self.ok("planned", "1", "--ticket", "44", **log)
        self.ok("planned", "2", "--ticket", "44", "--json", **log)
        self.assertEqual(self.planned(), {1: 44, 2: 44, 3: None})
        self.ok("list", **log)
        self.assertFalse(os.path.exists(log["FAKEGH_LOG"]), "gh was asked outside a review")
        self.assertTrue(TITLE in self.ok("review", "--print"), "the next review is not asked about it")

        holds = [still(1, True), still(2, True), still(3, True)]
        for name, states in (("open", {"t44": "OPEN"}), ("gh cannot read it", {})):
            with self.subTest(name):
                self.tickets(**states)
                # It is known while its fix is planned, so finding it again stores nothing.
                self.assertReviewed(self.review(finding(), known=holds), closed=0, new=0)
                self.assertEqual(self.planned(), {1: 44, 2: 44, 3: None})

        # The ticket is closed: what still holds is open again, and what does not is done.
        self.tickets(t44="CLOSED")
        out = self.review(known=[still(1, True), still(2, False, "It is said once now."), still(3, True)])
        self.assertReviewed(out, closed=1, new=0)
        self.assertEqual(self.planned(), {1: None, 3: None})
        self.assertIn("It is said once now.", self.ok("show", "2"))

        # It can be planned again, and it also ends while that ticket is open.
        self.ok("planned", "1", "--ticket", "45")
        self.tickets(t44="CLOSED", t45="OPEN")
        self.assertReviewed(self.review(known=[still(1, True)]), closed=0)
        self.assertEqual(self.planned(), {1: 45, 3: None})
        self.assertReviewed(self.review(known=[still(1, False)]), closed=1)
        self.assertEqual(self.planned(), {3: None})

    def test_what_cannot_be_planned_is_refused(self):
        self.review(finding())
        before = self.read()
        for args in (("9", "--ticket", "44"), ("1", "--ticket", "0"), ("1", "--ticket", "x")):
            with self.subTest(args=args):
                self.assertNotIn("invalid choice", self.refused("planned", *args))      # the command is there
                self.assertEqual(self.read(), before)

    def test_five_at_most(self):
        seven = [part(name) for name in PARTS]
        titles = {number: row["title"] for number, row in enumerate(seven, 1)}
        out = self.review(*seven)
        self.assertReviewed(out, new=5, refused=0)
        self.assertRegex(out, r"(?<![\w.:])2(?!\w|\. )", "the rest is not counted")
        self.assertEqual(self.titles(), {number: titles[number] for number in range(1, 6)})

        # Known findings take no place of the five, so the rest gets its turn.
        self.assertReviewed(self.review(*seven), new=2, refused=0)
        self.assertEqual(self.titles(), titles)

        # The number of a finding that has ended is not given again.
        self.ok("drop", "7", "--why", "on purpose")
        self.review(finding())
        self.review(finding(kind="rule"), known=[still(8, False)])
        self.assertEqual(self.titles(), {**{n: titles[n] for n in range(1, 7)}, 9: TITLE})

    def test_a_private_finding_is_not_public(self):
        self.review(finding(private=True), part("echo"))
        for args in ((), ("--json",)):
            with self.subTest(args=args):
                said = self.refused("show", "1", "--public", *args)
                for text in (TITLE, CHANGE, NIGHT, START):
                    self.assertNotIn(text, said)
                self.assertIn(TITLE, self.ok("show", "1", *args))
                self.assertIn(part("echo")["title"], self.ok("show", "2", "--public", *args))

    def test_a_bad_answer_changes_nothing(self):
        write(self.tmp, "outside.py", f"{START}\n")
        line = "é" * 100 + "x" * 150
        commit(self.repo, "Add a long line", {"docs/long.md": f"{line}\n"})

        def quoting(at, quote):
            return [finding(proof=(PROOF[0], (at, quote)))]

        untitled = finding()
        del untitled["title"]
        # Each comes after a good finding, which must not be stored either.
        findings = {
            "an unknown kind": [finding(kind="typo")],
            "no title": [untitled],
            "a title over its limit": [finding("x" * 121)],
            "a change over its limit": [finding(change="x" * 601)],
            "a quote over its limit": quoting("docs/long.md:1", line[:201]),
            "a place above the repository": quoting("../outside.py:1", START),
            "a place that leads out of it": quoting("src/../../outside.py:1", START),
            "an absolute place": quoting(f"{self.tmp}/outside.py:1", START),
            "private is a text": [finding(private="no")],
        }
        known = {"a why over its limit": [still(1, False, "x" * 201)], "holds is a text": [still(1, "false")]}
        bad = {"no JSON": self.answer(text="Nothing to report today."), "a list": self.answer(text="[]"),
               "no file": os.path.join(self.tmp, "gone.json"),
               **{name: self.answer(part("echo"), *items) for name, items in findings.items()},
               **{name: self.answer(part("echo"), known=items) for name, items in known.items()}}

        def assert_refused(name, *args):
            with self.subTest(name, file="none yet" if before is None else "one finding"):
                self.refused(*args)
                self.assertEqual(self.read(), before)

        before = None
        for name, path in bad.items():
            assert_refused(name, "review", "--answer", path)
        self.review(finding())
        before = self.read()
        self.assertIsNotNone(before)
        for name, path in bad.items():
            assert_refused(name, "review", "--answer", path)
        assert_refused("an unknown commit", "review", "--answer", self.answer(part("echo")), "--sha", "f" * 40)
        assert_refused("show without such a finding", "show", "9")
        assert_refused("drop without such a finding", "drop", "9", "--why", "on purpose")
        assert_refused("drop with a why over its limit", "drop", "1", "--why", "x" * 201)

        # Characters are counted, not bytes, and a text may be as long as its limit.
        longest = finding("é" * 120, (PROOF[0], ("docs/long.md:1", line[:200])), kind="rule", change="é" * 600)
        self.assertReviewed(self.review(longest, known=[still(1, False, "é" * 200)]), new=1, closed=1, refused=0)
        self.assertEqual(self.titles(), {2: "é" * 120})

    def test_a_damaged_file_stops_the_tool(self):
        self.review(finding())
        good = self.read()
        answer = self.answer(part("echo"))
        for name, damaged in (("cut off", good[:len(good) // 2]), ("no object", b"[]"), ("no UTF-8", b"\xff" + good)):
            with open(self.file, "wb") as fh:
                fh.write(damaged)
            for args in (("review", "--answer", answer), ("list",), ("show", "1"), ("drop", "1", "--why", "on purpose")):
                with self.subTest(name, args=args[0]):
                    self.refused(*args)
                    self.assertEqual(self.read(), damaged)

    def test_what_another_version_wrote_is_kept(self):
        self.review(finding())
        later = {"at": "2027-01-02T05:30:00Z", "about": ["é", 7, None]}
        stored = {**json.loads(self.read()), "from_later": later}
        write(self.repo, ".git/harness-golden/findings.json", json.dumps(stored))
        for args in (("review", "--answer", self.answer(part("echo"))), ("drop", "1", "--why", "on purpose")):
            with self.subTest(args=args[0]):
                self.ok(*args)
                self.assertEqual(json.loads(self.read()).get("from_later"), later)
        self.assertEqual(self.titles(), {2: part("echo")["title"]})

    def test_calls_at_once_lose_nothing(self):
        self.review(finding())
        calls = [("review", "--answer", self.answer(part(name))) for name in PARTS]
        calls.insert(3, ("drop", "1", "--why", "on purpose"))
        procs = [subprocess.Popen([sys.executable, TOOL, *args], cwd=self.repo, env=environment(self.home), text=True,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for args in calls]
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, out + err)
        found = self.titles()
        self.assertEqual(sorted(found), list(range(2, 9)))
        self.assertCountEqual(found.values(), [part(name)["title"] for name in PARTS])


if __name__ == "__main__":
    unittest.main()
