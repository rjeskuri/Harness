"""Tests for the review's own lines in bugs.md (ticket #866, epic #863).

    python3 -m unittest discover -s plugins/harness/tests -p test_pr_findings_bugs.py -v

`harness-pr findings` (a review, a triage, a --refresh) and `harness-bugs sync` leave one line for each finding in
the blocking, low and outside lists of any recorded round of the ticket, less what any round dismissed:

    - <text> [<id> <date> #<ticket> review at <path>:<line>]

The id is the first 8 hex digits of the SHA-256 of the ticket, a newline and the body; text, date (the day of `at`)
and place are those of the round in which the finding first appeared. `line` builds the expected line from that and
from the texts in SAID, which are written out by hand.

Fixture: test_pr_findings_dismiss's DismissTest (pr_findings_support's PostTest with PR #34 open, the owner's
comments and the fake harness-gpt). `stamp` sets a recorded round back to 2026-11-20. Each test's first harness-pr
and first harness-bugs run is a real process, the later ones run in this process.

Left open (not pinned): the order of new lines, where a long text is cut below 140 characters, what `sync` prints
and its JSON's shape, the words of the warning before `after the repair run harness-bugs sync`, and what becomes of
a finding that has neither a text nor a place that fits on a line, as long as the file stays readable.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import unittest

sys.dont_write_bytecode = True

import test_pr_findings_dismiss as d  # noqa: E402  DismissTest and the owner's comments
from pr_findings_support import HERE, OWNER, opus_verdicts, write  # noqa: E402
from gitrepo_support import run_in_process  # noqa: E402

BUGS = os.path.join(os.path.dirname(HERE), "bin", "harness-bugs")
HEADING = "## Not grouped"
REPAIR = "after the repair run harness-bugs sync"
STAMPED = d.DAY                      # the day `stamp` sets a round back to
FOUR = {"path", "line", "severity", "body"}

# The ticket's two findings, one outside the ticket's files, and one more for a later round.
A = {"path": "src/app.py", "line": 3, "severity": "high",
     "body": "The limit is read at import. A later change is ignored.",
     "pattern": "A setting is read once at start, so a later change is ignored."}
B = {"path": "src/app.py", "line": 25, "severity": "low",
     "body": "The file is opened and never closed. A long run then fails."}
C = {"path": "README.md", "line": 1, "severity": "medium",
     "body": "The README names the wrong flag! A reader copies it.",
     "pattern": "A document names an option the tool does not have."}
D = {"path": "tests/test_app.py", "line": 2, "severity": "medium", "body": "The test asserts nothing."}
SAID = {A["body"]: "A setting is read once at start, so a later change is ignored.",
        B["body"]: "The file is opened and never closed",
        C["body"]: "A document names an option the tool does not have.",
        D["body"]: "The test asserts nothing"}
# Sol's candidates: no severity.
S1 = {"path": "src/app.py", "line": 26, "body": "The cap at V26 is never checked. A large value passes."}
S2 = {"path": "tests/test_app.py", "line": 3, "body": "The fixture never closes its file."}
S3 = {"path": "src/app.py", "line": 24, "body": "V24 overflows on a large input. The run stops."}


def setUpModule():
    d.setUpModule()


def tearDownModule():
    d.tearDownModule()


def line_id(f, ticket=12):
    return hashlib.sha256(f"{ticket}\n{f['body']}".encode("utf-8")).hexdigest()[:8]


def line(f, day, ticket=12, text=None):
    """The line of finding f, first recorded on `day`."""
    place = f"{f['path']}:{f['line']}" if f.get("line") else f["path"]
    return f"- {text or SAID[f['body']]} [{line_id(f, ticket)} {day} #{ticket} review at {place}]"


class ReviewLines(d.DismissTest):
    maxDiff = None
    bugs_ran = False

    def setUp(self):
        super().setUp()
        self.folder = os.path.join(self.main, ".git", "harness-bugs")
        self.file = os.path.join(self.folder, "bugs.md")

    # ----------------------------------------------------------- runs
    def bugs(self, *args, code=0, cwd=None):
        """`harness-bugs <args>`, which must exit with `code`; its process."""
        cwd = cwd or self.main
        if self.bugs_ran:
            p = run_in_process(BUGS, args=args, cwd=cwd, env=self.env())
        else:
            self.bugs_ran = True
            p = subprocess.run([sys.executable, BUGS, *args], cwd=cwd, env=self.env(), capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(p.returncode, code, f"harness-bugs {args}: {p.stdout}{p.stderr}")
        return p

    def refresh(self):
        p = self.pr("findings", "12", "--worktree", self.wt, "--refresh", "--json")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        return p

    # ----------------------------------------------------------- the file
    def text(self):
        self.assertTrue(os.path.isfile(self.file), "no bugs.md")
        with open(self.file, encoding="utf-8", newline="") as fh:
            return fh.read()

    def noted(self):
        """Every bug line of the file, in file order; [] without a file."""
        return [x for x in self.text().splitlines() if x.startswith("- ")] if os.path.exists(self.file) else []

    def rows(self):
        """`list --json`'s lines by id."""
        return {row["id"]: row for row in json.loads(self.bugs("list", "--json").stdout)["lines"]}

    def day(self, k=-1):
        """The day round k was recorded."""
        return self.load_rounds()[k]["at"][:10]

    def recorded(self, k=-1):
        """Round k's findings by body."""
        rnd = self.load_rounds()[k]
        return {f["body"]: f for name in ("blocking", "low", "outside") for f in rnd[name]}

    # =========================================================================== a review
    def test_a_review_notes_each_finding_once(self):
        self.serve()
        self.record([A, B, C])
        want = [line(f, self.day()) for f in (A, B, C)]
        self.assertCountEqual(self.noted(), want)
        text = self.text()
        self.assertEqual(text.count(HEADING + "\n"), 1)
        self.assertCountEqual([x for x in text.split(HEADING + "\n")[1].splitlines() if x], want)
        self.assertEqual({(row["text"], row["ticket"], row["at"], row["review"]) for row in self.rows().values()},
                         {(SAID[A["body"]], 12, "src/app.py:3", True), (SAID[B["body"]], 12, "src/app.py:25", True),
                          (SAID[C["body"]], 12, "README.md:1", True)})

        self.record([A, B, C])
        self.assertEqual(self.text(), text)

    def test_the_text_and_place_of_a_line(self):
        """One review whose findings each decide the text or the place another way."""
        def low(body, **more):
            return dict({"path": "src/app.py", "line": 4, "severity": "low", "body": body}, **more)

        whole = "x" * 70 + " " + "y" * 69                                  # exactly 140 characters
        long_pattern = "A long kind of mistake: " + "word " * 40
        long_sentence = "A long first sentence with " + "more " * 40 + "in it"
        texts = [  # the finding, the text of its line
            (low("One. Whole pattern.", pattern=whole), whole),
            (low("Two is blank. Rest.", pattern="  \n "), "Two is blank"),
            (low("Three is a number. Rest.", pattern=7), "Three is a number"),
            (low("Four is a list. Rest.", pattern=["A kind"]), "Four is a list"),
            (low("Five is null. Rest.", pattern=None), "Five is null"),
            (low("Six. Rest.", pattern="  Two lines\n  of a pattern "), "Two lines of a pattern"),
            (low("Seven spans\ntwo lines? Rest."), "Seven spans two lines"),
            (low("Eight has no line. Rest.", line=None), "Eight has no line"),
            (low("Nine is in two places. Rest."), "Nine is in two places"),
        ]
        cut = [(low("Ten. Rest.", pattern=long_pattern), long_pattern), (low(long_sentence + ". Rest."), long_sentence)]
        again = dict(texts[-1][0], path="tests/test_app.py", line=1)       # the same body: the same line
        self.serve()
        self.record([f for f, _text in texts + cut] + [again])
        noted = self.noted()
        self.assertEqual(len(noted), len(texts) + len(cut), "\n".join(noted))
        recorded, day = self.recorded(), self.day()
        for f, text in texts:
            with self.subTest(body=f["body"]):
                self.assertIn(line(f, day, text=text), noted)
                if text not in (whole, "Two lines of a pattern"):          # no usable pattern: as recorded today
                    self.assertEqual(set(recorded[f["body"]]), FOUR)
        rows = self.rows()
        for f, full in cut:
            with self.subTest(cut=full[:20]):
                text = rows[line_id(f)]["text"]
                self.assertLessEqual(len(text), 140)
                kept = text.rstrip("….").rstrip()
                self.assertGreater(len(kept), 100)
                self.assertTrue(full.startswith(kept), text)

    def test_a_replaced_round_leaves_only_its_own_lines(self):
        self.serve()
        self.record([A, B])
        first = self.day()
        self.assertCountEqual(self.noted(), [line(A, first), line(B, first)])
        self.record([B])
        self.assertEqual(self.noted(), [line(B, first)])
        self.record([])                                # a recorded round without a finding, not a ticket without rounds
        self.assertEqual(self.noted(), [])

    def test_a_fix_round_keeps_and_adds(self):
        self.serve()
        self.record([A, B])
        first = self.day()
        self.advance()
        moved = dict(B, line=24, pattern="The same bug in other words.")
        self.record([moved, C])
        want = [line(A, first), line(B, first), line(C, self.day())]
        self.assertEqual(len(self.load_rounds()), 2)
        self.assertCountEqual(self.noted(), want)

        # The second round replaced by one without B: the first round still has it.
        self.record([C])
        self.assertCountEqual(self.noted(), want)

    def test_a_renamed_blocker_is_one_line(self):
        old, new = "tests/test_app.py", "tests/test_renamed.py"
        blocker = dict(D, pattern="A test that cannot fail.")
        self.serve()
        self.sol([], fixed=False)
        self.paired([blocker])
        want = [line(blocker, self.day(), text="A test that cannot fail.")]
        self.assertEqual(self.noted(), want)
        self.git(self.wt, "mv", old, new)
        self.git(self.wt, "commit", "-qm", "Rename the test")
        self.serve()
        out, _p = self.paired()
        self.assertEqual([(f["path"], f["body"]) for f in out["blocking"]], [(new, D["body"])])
        self.assertEqual(self.noted(), want)

        os.unlink(self.file)                           # rebuilt: still the round in which it first appeared
        self.bugs("sync")
        self.assertEqual(self.noted(), want)

    def test_a_dismissed_finding_has_no_line(self):
        self.serve()
        self.record([A, B])
        first = self.day()
        self.stamp("09:00")
        by_hand = "A limit is copied instead of read."
        self.bugs("add", by_hand, "--ticket", "12", "--at", "src/app.py:3")
        hand = next(x for x in self.noted() if by_hand in x)
        self.advance()
        self.record([A, B])
        self.stamp("10:00")
        self.assertCountEqual(self.noted(), [line(A, first), line(B, first), hand])

        # Round 1 keeps A among its blockers; the dismissal in round 2 counts for the ticket.
        self.serve(ticket=[d.note(OWNER, "11:00", d.dismiss(A, d.WHY1))])
        self.refresh()
        self.assertIn(A["body"], self.recorded(0))
        self.assertNotIn(A["body"], self.recorded(1))
        self.assertCountEqual(self.noted(), [line(B, first), hand])

        # A later review that raises it again does not bring it back.
        self.advance()
        self.record([A, B, D])
        self.assertCountEqual(self.noted(), [line(B, first), hand, line(D, self.day())])

    def test_an_accepted_candidate_brings_its_pattern(self):
        self.serve()
        self.sol([S1, S2, S3])
        out, _p = self.check([B])
        cands = self.candidates(out)
        verdicts = opus_verdicts(cands, accept={S1["body"]: "medium", S3["body"]: "low"})
        patterns = {S1["body"]: "A limit is written down and never checked.",
                    S2["body"]: "A test leaves its file open.",             # set aside
                    S3["body"]: {"not": "a text"}}
        body_of = {c["id"]: c["body"] for c in cands["candidates"]}
        for v in verdicts["candidates"]:
            v["pattern"] = patterns[body_of[v["id"]]]
        self.triaged(verdicts)
        day = self.day()
        self.assertCountEqual(self.noted(), [line(B, day), line(S1, day, text=patterns[S1["body"]]),
                                             line(S3, day, text="V24 overflows on a large input")])
        self.assertEqual(set(self.recorded()[S3["body"]]), FOUR)

    # =========================================================================== the lines that exist
    def test_a_line_that_exists_is_left_as_it_is(self):
        """A review line moved to a section, reworded and marked private is found by its id."""
        self.serve()
        self.record([A, B])
        day = self.day()
        old = line(A, day)
        kept = old.replace(SAID[A["body"]], "A value is read too early.").replace(" review at ", " review private at ")
        text = self.text()
        self.assertIn(old + "\n", text)
        text = text.replace(old + "\n", "").replace(HEADING, f"## 1. Values read too early\n\n{kept}\n\n{HEADING}")
        write(self.file, text)

        self.record([A, B, D])
        self.bugs("add", "A line added by hand", "--ticket", "12")
        now = self.text()
        self.assertEqual(now.split(HEADING)[0], text.split(HEADING)[0])
        noted = self.noted()
        self.assertEqual(noted[0], kept)
        self.assertIn("A line added by hand", noted[-1])
        self.assertCountEqual(noted[1:-1], [line(B, day), line(D, self.day())])
        rows = self.rows()
        self.assertEqual({row["text"]: (row["review"], row["private"]) for row in rows.values()},
                         {"A value is read too early.": (True, True), SAID[B["body"]]: (True, False),
                          SAID[D["body"]]: (True, False), "A line added by hand": (False, False)})

        # A finding the round no longer has loses its line there too.
        self.record([B, D])
        self.assertEqual(set(self.rows()), set(rows) - {line_id(A)})

    # =========================================================================== what goes wrong
    def test_a_broken_file_does_not_fail_the_review(self):
        def stray():
            self.bugs("add", "Noted before")
            write(self.file, self.text() + "some stray words\n")

        def no_folder():
            write(self.folder, "a file where the folder should be\n")

        def repair():
            if os.path.isdir(self.folder):
                write(self.file, self.text().replace("some stray words\n", ""))
            else:
                os.unlink(self.folder)

        self.serve()
        for name, spoil, others in (("a stray line", stray, 1), ("no folder", no_folder, 0)):
            with self.subTest(name):
                self.fresh()
                shutil.rmtree(self.folder, True)
                spoil()
                spoiled = self.file if os.path.isdir(self.folder) else self.folder
                with open(spoiled, "rb") as fh:
                    before = fh.read()
                _out, p = self.record([A, B])
                for what, p in (("the review", p), ("the refresh", self.refresh())):
                    warned = self.warnings(p)
                    self.assertEqual(len(warned), 1, f"{what}: {p.stderr}")
                    self.assertTrue(warned[0].endswith(REPAIR), f"{what}: {warned[0]}")
                self.assertEqual(set(self.recorded()), {A["body"], B["body"]})
                self.assertTrue(os.path.isfile(os.path.join(self.reviews_dir(), "notes.md")))
                self.assertEqual(len(self.bugs("sync", code=1).stderr.strip().splitlines()), 1)
                with open(spoiled, "rb") as fh:
                    self.assertEqual(fh.read(), before)

                repair()
                self.bugs("sync")
                noted = self.noted()
                self.assertLessEqual({line(A, self.day()), line(B, self.day())}, set(noted))
                self.assertEqual(len(noted), others + 2)

    def test_an_odd_finding_leaves_the_file_readable(self):
        """No text, no place, or a path that the line's bracket cannot hold: the others are noted, `list` reads."""
        odd = [{"path": "src/app.py", "line": 5, "severity": "low", "body": ""},
               {"path": "", "line": None, "severity": "low", "body": "A finding without a place."},
               {"path": "docs/a]b.md", "line": 1, "severity": "low", "body": "A path with half a bracket."},
               {"path": "docs/a\nb.md", "line": 1, "severity": "low", "body": "A path on two lines."}]
        self.serve()
        self.record(odd + [B, D])
        self.assertLessEqual({line_id(B), line_id(D)}, set(self.rows()))

    def test_a_secret_shaped_line_is_skipped(self):
        github = "gh" + "p_" + "aB3" * 12
        aws = "AK" + "IA" + "ABCD1234" * 2
        secrets = [dict(A, pattern=f"The log prints {github} in full."),
                   {"path": f"logs/{aws}.txt", "line": 1, "severity": "low", "body": "A log is committed."}]
        self.serve()
        _out, p = self.record(secrets + [B])
        self.assertEqual(self.noted(), [line(B, self.day())])
        self.assertTrue(self.warnings(p), p.stderr)
        self.assertNotIn(github, p.stderr)
        self.assertNotIn(aws, p.stderr)
        os.unlink(self.file)
        self.bugs("sync")
        self.assertEqual(self.noted(), [line(B, self.day())])

    def test_the_pattern_is_never_posted(self):
        said = "A limit is written down and never checked."
        self.serve()
        self.sol([S1])
        out, _p = self.check([A, C])
        verdicts = opus_verdicts(self.candidates(out), accept={S1["body"]: "medium"})
        verdicts["candidates"][0]["pattern"] = said
        self.triaged(verdicts)
        self.advance()
        self.sol([], fixed=False)
        self.paired()                                  # A and S1 are in this brief as prior blockers
        self.assertCountEqual([row["text"] for row in self.rows().values()], [SAID[A["body"]], SAID[C["body"]], said])

        places = {  # where the text goes, and the findings that must be in it
            "GitHub": (json.dumps(self.gh_calls()), (A, S1)),
            "the out-of-scope tickets": (json.dumps(self.creates()), (C,)),
            "the GPT brief": (json.dumps(self.gpt_runs()[-1]), (A, S1)),
            "the PR's notes": (self.notes(), (C,)),
        }
        for name, (text, there) in places.items():
            with self.subTest(name):
                for f in there:
                    self.assertIn(f["body"], text)
                for pattern in (A["pattern"], C["pattern"], said):
                    self.assertNotIn(pattern, text)

    # =========================================================================== harness-bugs sync
    def test_sync_rebuilds_from_the_recorded_rounds(self):
        self.serve()
        self.record([A, B])
        self.stamp()
        self.advance()
        self.record([dict(B, line=24), C])
        seven = {"path": "src/other.py", "line": None, "severity": "high", "body": B["body"]}     # B's body, ticket 7
        write(os.path.join(self.reviews_dir(7), "rounds.json"), json.dumps(
            [{"round": 1, "at": "2026-10-26T23:59:59Z", "head": "a" * 40, "base": "b" * 40, "blocking": [seven],
              "low": [], "outside": [], "pr": None, "review_id": None}]))
        twelve = [line(A, STAMPED), line(B, STAMPED), line(C, self.day())]
        other = line(seven, "2026-10-26", ticket=7)

        shutil.rmtree(self.folder, True)
        self.bugs("sync", "--ticket", "7")
        self.assertEqual(self.noted(), [other])
        os.unlink(self.file)
        self.bugs("sync", cwd=self.wt)                 # a linked worktree has the project's rounds and its file
        self.assertCountEqual(self.noted(), twelve + [other])

        unrecorded = "- A check that never ran is green. [1a2b3c04 2026-12-01 #99 review at bin/gate:8]"
        write(self.file, self.text() + unrecorded + "\n")
        before = self.text()
        for args in (("--json",), (), ("--ticket", "99"), ("--ticket", "12", "--json", "--repo", self.wt)):
            with self.subTest(args=args):
                p = self.bugs("sync", *args)
                if "--json" in args:
                    json.loads(p.stdout)
                self.assertEqual(self.text(), before)


if __name__ == "__main__":
    unittest.main()
