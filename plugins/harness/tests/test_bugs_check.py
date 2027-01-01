"""Tests for the checked result beside a pattern (ticket #869): `harness-bugs check` and `fixed`, and `planned` (#958)
with what harness-digest says of it.

    python3 -m unittest discover -s plugins/harness/tests -p test_bugs_check.py

Pattern 1 has the ticket's four lines, of tickets 101 to 104, and the repository a committed `bin/watch` of 80 lines.
As in test_bugs_patterns.py, a refusal must not be argparse's `invalid choice`.

Left open (not pinned): the words of a refusal, the summary beyond the parts asserted here, the fields of
`check --json`, whether a `topic` stores its places and tickets, whether `skipped` counts a line that an answer may
not put into the pattern it names, and which ten of more than ten places are kept.
"""

from __future__ import annotations

import json
import os
import re
import sys
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from bugs_support import (CHANGE, DAY, INTRO, NEW, NEW_CHANGE, NEW_TITLE, NEXT_DAY, ONE, OPEN,  # noqa: E402,F401
                          UNCHECKED, BugsTest, bug, reply, setUpModule, tearDownModule)
from gitrepo_support import GIT, run_in_process  # noqa: E402

DIGEST = os.path.join(os.path.dirname(HERE), "bin", "harness-digest")
NOW = "2026-12-29T08:50:00Z"
WHY = "The loop ends on an error and sends no message."
CHECKED_CHANGE = "Every scheduled job reports its own failure."
RESULT = {"verdict": "partly", "keep": [bug(1), bug(2), bug(3)], "change": CHECKED_CHANGE,
          "places": [{"at": "bin/watch:77", "why": WHY}], "tickets": [840, 843]}
REAL = {"verdict": "real", "change": CHECKED_CHANGE, "places": [], "tickets": []}
TOPIC = {"verdict": "topic", "places": [], "tickets": []}
HEAD = [f"Change: {CHECKED_CHANGE}", "Checked: 2026-12-29 real 3", f"Also at: bin/watch:77 | {WHY}",
        "Covered by: #840, #843"]
FOUR = f"## 4. {NEW_TITLE}"
GITHUB = "gh" + "p_" + "aB3" * 12


def noted(n, date="2026-12-24", marks="", ticket=None):
    return f"- Bug number {n}. [{bug(n)} {date} #{ticket or 100 + n}{marks}]"


CORE = [noted(1, "2026-12-20", " review at bin/nightly:12"), noted(2, "2026-12-21", " at bin/nightly:40"),
        noted(3, "2026-12-22")]
LAST = noted(4, "2026-12-23", " review at bin/gate:8")
TAKEN_OUT = noted(4, "2026-12-23", " review not 1 at bin/gate:8")


def bugs_file(sections):
    """A bug list with these sections, {heading: (the lines at its top, its bug lines)}, as assertSections takes them."""
    blocks = [INTRO[0], INTRO[1]]
    for heading, (top, bugs) in sections.items():
        blocks += [part for part in (heading, "\n".join(top), "\n".join(bugs)) if part]
    return "\n\n".join(blocks) + "\n"


def one(*still_open, lines=(*CORE, LAST), top=()):
    """The sections of a file with pattern 1 and these open lines."""
    return {ONE: ([f"Change: {CHANGE}", *top], list(lines)), OPEN: ([], list(still_open))}


def places(*at):
    return [{"at": place, "why": WHY} for place in at]


class Check(BugsTest):
    def setUp(self):
        super().setUp()
        self.watch = os.path.join(self.repo, "bin", "watch")
        self.write_lines(self.watch, 80)
        self.git(self.repo, "add", "bin/watch")
        self.git(self.repo, "commit", "-q", "-m", "Add the watchdog")

    # ------------------------------------------------------------ helpers
    @staticmethod
    def write_lines(path, count):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("".join(f"line {n}\n" for n in range(1, count + 1)))

    def start(self, sections):
        self.write(bugs_file(sections))

    def check(self, result, *args, number=1, now=NOW, **kw):
        """`check N --answer`, which must be accepted; what it prints."""
        return self.ok("check", str(number), "--answer", self.answer(result), *args, now=now, **kw).strip()

    def pattern(self):
        """Pattern 1's entry in `list --json`."""
        return next(p for p in json.loads(self.ok("list", "--json"))["patterns"] if p["number"] == 1)

    def state(self):
        entry = self.pattern()
        return {key: entry[key] for key in UNCHECKED}

    def places(self, *args):
        return json.loads(self.ok("show", "1", "--json", *args))["places"]

    def joined(self, *numbers):
        """These open lines join pattern 1."""
        self.group(reply([(n, 1) for n in numbers], []))

    def digest(self):
        """What harness-digest prints with this repository registered and nothing waiting on GitHub."""
        tools, gh = os.path.join(self.tmp, "tools"), os.path.join(self.tmp, "gh")
        if not os.path.exists(gh):
            self.git(self.repo, "remote", "add", "origin", "https://github.com/o/r.git")
            os.makedirs(tools)
            os.symlink(GIT, os.path.join(tools, "git"))      # the only program it finds, so it cannot notify
            with open(gh, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\necho '[]'\n")
            os.chmod(gh, 0o755)
            state = os.path.join(self.home, ".claude", "harness")
            os.makedirs(state)
            with open(os.path.join(state, "projects.json"), "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "projects": [{"path": self.repo, "name": "repo", "billable": False,
                                                       "client": "", "notes": ""}]}, fh)
        p = run_in_process(DIGEST, cwd=self.tmp, env={**self.env(), "PATH": tools, "HARNESS_GH": gh,
                                                      "HARNESS_DIGEST_WAITS": "0"})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("### Bug patterns\n", p.stdout)
        return p.stdout

    def assertPlanned(self, ticket):
        """The digest names the ticket and proposes nothing, or without a ticket it proposes the pattern."""
        shown = self.digest()
        self.assertEqual((re.findall(r"planned in #(\d+)", shown), re.findall(r"/harness:plan [^`]*", shown)),
                         ([str(ticket)], []) if ticket else ([], ["/harness:plan fix bug pattern 1"]), shown)
        self.assertEqual(self.pattern().get("planned", "no key"), ticket)
        self.assertEqual(json.loads(self.ok("show", "1", "--json")).get("planned", "no key"), ticket)

    # ------------------------------------------------------------ what a check does
    def test_a_partly_real_pattern_keeps_its_core(self):
        for verdict in ("partly", "real"):
            with self.subTest(verdict):
                self.start(one(noted(5)))
                self.assertEqual(self.check({**RESULT, "verdict": verdict}),
                                 "pattern 1: real, 3 lines stay, 1 goes back, 1 other place")
                self.assertIn("\n".join(["", ONE, "", *HEAD, "", ""]), self.read().decode("utf-8"))
                self.assertSections({ONE: (HEAD, CORE), OPEN: ([], [noted(5), TAKEN_OUT])})
                self.assertEqual(self.parts()[0], INTRO)

        state = {"check": {"verdict": "real", "date": "2026-12-29", "count": 3}, "needs_check": False,
                 "since_fixed": None}
        self.assertEqual(self.state(), state)
        shown = json.loads(self.ok("show", "1", "--json"))
        self.assertEqual({key: shown[key] for key in (*state, "change", "places", "covered_by")},
                         {**state, "change": CHECKED_CHANGE, "places": RESULT["places"], "covered_by": [840, 843]})
        shown = self.ok("show", "1")
        for part in ("bin/watch:77", WHY, "#840", "#843"):
            self.assertIn(part, shown)

        # Without a `keep`, every line stays.
        self.start(one(noted(5)))
        self.assertIsInstance(json.loads(self.check(REAL, "--json")), dict)
        self.assertSections({ONE: ([f"Change: {CHECKED_CHANGE}", "Checked: 2026-12-29 real 4"], [*CORE, LAST]),
                             OPEN: ([], [noted(5)])})

    def test_a_second_check_replaces_the_first(self):
        """Only what the first check stored is replaced: the pattern's other lines and its fix stay."""
        self.start(one(top=["Plan: #900"]))
        self.check(RESULT)
        self.ok("fixed", "1")
        self.check({**REAL, "change": "A watchdog reports each job."}, now=NEXT_DAY)
        top, lines = self.parts()[1][ONE]
        self.assertCountEqual(top, ["Change: A watchdog reports each job.", "Plan: #900", "Fixed: 2026-12-29 3",
                                    "Checked: 2026-12-30 real 3"])
        self.assertEqual(lines, CORE)

    def test_a_line_taken_out_does_not_return(self):
        """A line may be taken out of two patterns, and may still join another one."""
        others = [noted(n) for n in (11, 12, 13)]
        self.start({**one(), FOUR: ([f"Change: {NEW_CHANGE}"], [*others, noted(14, marks=" not 1")]),
                    OPEN: ([], [noted(5)])})
        self.check(RESULT)
        self.check({**RESULT, "keep": [bug(11), bug(12), bug(13)]}, number=4)
        sections = {ONE: (HEAD, CORE), FOUR: (HEAD, others),
                    OPEN: ([], [noted(5), TAKEN_OUT, noted(14, marks=" not 1,4")])}
        self.assertSections(sections)
        self.assertEqual({line["id"]: line.get("not") for line in self.request()["lines"]},
                         {bug(5): None, bug(4): [1], bug(14): [1, 4]})

        for n, number in ((4, 1), (14, 1), (14, 4)):
            with self.subTest(line=n, pattern=number):
                out = self.group(reply([(n, number)], []))
                self.assertEqual((out["grouped"], out["open"]), (0, 3))
                self.assertSections(sections)

        # The other lines of such an answer are placed, and pattern 4 may have the line that only pattern 1 gave up.
        out = self.group(reply([(14, 1), (5, 1), (4, 4)], []))
        self.assertEqual((out["grouped"], out["open"]), (2, 1))
        self.assertSections({ONE: (HEAD, [*CORE, noted(5)]), FOUR: (HEAD, [*others, TAKEN_OUT]),
                             OPEN: ([], [noted(14, marks=" not 1,4")])})

    def test_only_a_topic_moves_nothing(self):
        two = [bug(1), bug(2)]
        one_ticket = [noted(1, ticket=101), noted(2, ticket=101), noted(3, ticket=101), LAST]
        rows = [  # the case, the pattern's lines, the result
            ("a topic without a change", [*CORE, LAST], TOPIC),
            ("two lines left", [*CORE, LAST], {**RESULT, "keep": two}),
            ("two lines left of a real one", [*CORE, LAST], {**RESULT, "verdict": "real", "keep": two}),
            ("three lines left of one ticket", one_ticket, RESULT),
        ]
        still_open = [noted(5), noted(6), noted(7)]
        for name, lines, result in rows:
            with self.subTest(name):
                self.start(one(*still_open, lines=lines))
                self.assertIn("topic", self.check(result))
                sections = self.parts()[1]
                top, kept = sections[ONE]
                self.assertEqual((kept, sections[OPEN]), (sorted(lines), ([], still_open)))
                self.assertEqual([x for x in top if x.startswith("Change:")], [f"Change: {CHANGE}"])
                self.assertIn("Checked: 2026-12-29 topic 4", top)
                self.assertEqual(self.state(), {
                    "check": {"verdict": "topic", "date": "2026-12-29", "count": 4}, "needs_check": False,
                    "since_fixed": None})

                request = self.request()
                self.assertEqual(request["patterns"], [])
                self.assertCountEqual([line["id"] for line in request["lines"]], [bug(5), bug(6), bug(7)])
                out = self.group(reply([(5, 1)], []))
                self.assertEqual((out["grouped"], out["open"]), (0, 3))
                self.assertEqual(self.parts()[1], sections)

        for command in (("list",), ("show", "1")):
            self.assertIn("topic", self.ok(*command))

        # The topic keeps its number, and lines moved into it by hand ask for no new check.
        section = self.parts()[1][ONE]
        self.assertEqual(self.group(reply([(5, "a"), (6, "a"), (7, "a")]))["new_patterns"], [2])
        self.assertEqual(self.parts()[1][ONE], section)
        self.write(self.read().decode("utf-8").replace(LAST, "\n".join([LAST, noted(8), noted(9), noted(10)])))
        entry = self.pattern()
        self.assertEqual((entry["count"], entry["needs_check"]), (7, False))

    def test_a_grown_pattern_needs_a_new_check(self):
        """Half as many again, whatever that is in lines: 6 for a check of 4 lines, 9 for one of 6."""
        self.start(one(*(noted(n) for n in range(5, 10))))
        self.assertEqual(self.state(), UNCHECKED)
        self.check(REAL)
        needed = {4: self.pattern()["needs_check"]}
        for n in range(5, 10):
            self.group(reply([(n, 1)], []))
            needed[n] = self.pattern()["needs_check"]
            if n == 6:
                self.check(REAL)
                self.assertFalse(self.pattern()["needs_check"])
        self.assertEqual(needed, {4: False, 5: False, 6: True, 7: False, 8: False, 9: True})

    # ------------------------------------------------------------ the other places
    def test_an_invented_place_is_left_out(self):
        """The main checkout's last commit counts: not its working files, and not the commit of a linked worktree."""
        self.start(one())
        self.write_lines(self.watch, 100)
        self.write_lines(os.path.join(self.repo, "bin", "new"), 5)
        out = self.check({**RESULT, "places": places("bin/none:3", "bin/watch:81", "bin/watch:77")})
        self.assertIn("1 other place", out)
        self.assertIn("2 places left out", out)
        self.assertEqual(self.places(), places("bin/watch:77"))

        out = self.check({**REAL, "places": places("bin/new:1", "bin/watch:0", "bin:1", "bin/watch:80")})
        self.assertIn("3 places left out", out)
        self.assertEqual(self.places(), places("bin/watch:80"))

        linked = os.path.join(self.tmp, "linked")
        self.git(self.repo, "worktree", "add", "-q", "-b", "t/1-linked", linked)
        self.write_lines(os.path.join(linked, "bin", "watch"), 90)
        self.git(linked, "commit", "-q", "-a", "-m", "Let the watchdog grow")
        os.remove(self.watch)
        out = self.check({**REAL, "places": places("bin/watch:85", "bin/watch:77")}, cwd=linked)
        self.assertIn("1 place left out", out)
        self.assertEqual(self.places(), places("bin/watch:77"))

    def test_at_most_ten_places_are_stored(self):
        self.start(one())
        given = [{"at": f"bin/watch:{n}", "why": f"Step {n} fails | nobody is told."} for n in range(1, 13)]
        self.check({**REAL, "places": given})
        stored = self.places()
        self.assertEqual(len({place["at"] for place in stored}), 10, stored)
        self.assertEqual([place for place in stored if place not in given], [])
        self.assertEqual(sum(line.startswith("Also at: ") for line in self.parts()[1][ONE][0]), 10)

    def test_a_text_over_two_lines_cannot_break_the_file(self):
        """It is refused or joined, but it adds no line."""
        for name, more in (("why", {"places": [{"at": "bin/watch:1", "why": "It ends.\n\n- Nobody wrote this"}]}),
                           ("change", {"change": f"It reports.\n\n{OPEN}\n\n- Nobody wrote this"})):
            with self.subTest(name):
                self.start(one(noted(5)))
                before = self.read()
                p = self.run_tool("check", "1", "--answer", self.answer({**REAL, **more}))
                self.assertNotIn("invalid choice", p.stderr)
                if p.returncode:
                    self.assertEqual(self.read(), before)
                self.assertEqual([row["id"] for row in self.lines()], [bug(n) for n in range(1, 6)])

    def test_public_hides_the_places_of_a_private_pattern(self):
        private = [CORE[0], CORE[1], noted(3, "2026-12-22", " private"), LAST]
        for at, count in ((["bin/watch:77"], r"\b1 other place\b"),
                          (["bin/watch:77", "bin/watch:12"], r"\b2 other places\b")):
            with self.subTest(places=len(at)):
                self.start(one(lines=private))
                self.check({**REAL, "places": places(*at)})
                shown = self.ok("show", "1", "--public")
                self.assertRegex(shown, count)
                for said in (shown, self.ok("show", "1", "--public", "--json")):
                    self.assertNotIn("bin/watch", said)
                    self.assertNotIn(WHY, said)
                self.assertIn("bin/watch:77", self.ok("show", "1"))

        # Without a private line there is nothing to hide.
        self.start(one())
        self.check(RESULT)
        self.assertIn("bin/watch:77", self.ok("show", "1", "--public"))
        self.assertEqual(self.places("--public"), RESULT["places"])

    # ------------------------------------------------------------ a refusal
    def test_a_bad_result_changes_nothing(self):
        self.start(one(noted(5)))
        before = self.read()
        no_change, no_keep = dict(RESULT), dict(RESULT)
        del no_change["change"], no_keep["keep"]
        rows = [  # the reason, the result
            ("not JSON", "The pattern is real."),
            ("a list", [RESULT]),
            ("another verdict", {**RESULT, "verdict": "maybe"}),
            ("an open line", {**RESULT, "keep": [*RESULT["keep"], bug(5)]}),
            ("a line that does not exist", {**RESULT, "keep": [*RESULT["keep"], "deadbeef"]}),
            ("a line named twice", {**RESULT, "keep": [*RESULT["keep"], bug(1)]}),
            ("partly without a keep", no_keep),
            ("no change", no_change),
            ("a blank change", {**REAL, "change": " "}),
            ("a long change", {**RESULT, "change": "x" * 601}),
            ("a long why", {**RESULT, "places": [{"at": "bin/watch:77", "why": "x" * 201}]}),
            ("a secret-shaped change", {**RESULT, "change": f"Do not print {GITHUB}"}),
            ("a secret-shaped why", {**RESULT, "places": [{"at": "bin/watch:77", "why": f"It prints {GITHUB}"}]}),
        ]
        calls = [(name, "1", result) for name, result in rows] + [("no such pattern", "9", REAL)]
        for name, number, result in calls:
            with self.subTest(name):
                err = self.refused("check", number, "--answer", self.answer(result))
                self.assertNotIn("invalid choice", err)
                self.assertNotIn(GITHUB, err)
                self.assertEqual(self.read(), before)
        self.assertNotIn("invalid choice", self.refused("fixed", "9"))
        self.assertEqual(self.read(), before)

        # The longest texts that are accepted.
        self.check({**RESULT, "change": "x" * 600, "places": [{"at": "bin/watch:77", "why": "y" * 200}]})
        self.assertEqual(self.parts()[1][ONE][0],
                         ["Change: " + "x" * 600, HEAD[1], "Also at: bin/watch:77 | " + "y" * 200, HEAD[3]])

    # ------------------------------------------------------------ a fix, and a new start
    def test_fixed_and_come_back(self):
        """What counts is a line's own date, not when it joined."""
        still_open = [noted(5, "2026-12-10"), noted(6, "2026-12-29"), noted(7, "2026-12-30"), noted(8, "2026-12-31")]
        self.start(one(*still_open))
        self.assertIsNone(self.pattern()["since_fixed"])
        self.ok("fixed", "1", now=DAY)
        self.assertSections(one(*still_open, top=["Fixed: 2026-12-29 4"]))
        counts = [self.pattern()["since_fixed"]]
        for n in (5, 6, 7):
            self.group(reply([(n, 1)], []))
            counts.append(self.pattern()["since_fixed"])
        self.assertEqual(counts, [0, 0, 0, 1])

        # Fixed again, it starts over.
        self.ok("fixed", "1", now=NEXT_DAY)
        self.assertEqual(self.parts()[1][ONE][0], [f"Change: {CHANGE}", "Fixed: 2026-12-30 7"])
        self.assertEqual(self.pattern()["since_fixed"], 0)
        self.group(reply([(8, 1)], []))
        self.assertEqual(self.pattern()["since_fixed"], 1)

        # A line typed by hand under the pattern has no date yet; the list can still be read.
        self.write(self.read().decode("utf-8").replace(LAST, f"{LAST}\n- A flag is read twice."))
        self.assertEqual(self.pattern()["count"], 9)

    # ------------------------------------------------------------ a planned fix (#958)
    def test_a_planned_pattern_is_not_proposed(self):
        """Until it has grown by half, 6 lines for a check of 4, and that is checked as real again."""
        self.start(one(noted(5), noted(6)))
        self.check(REAL)
        self.assertPlanned(None)
        self.ok("planned", "1", "--ticket", "44")
        self.assertPlanned(44)
        self.check(REAL, now=NEXT_DAY)      # by hand, nothing has grown
        self.assertPlanned(44)
        self.joined(5, 6)
        self.assertTrue(self.pattern()["needs_check"])
        self.assertPlanned(44)
        self.check(REAL, now=NEXT_DAY)
        self.assertPlanned(None)
        self.assertNotIn("Planned:", self.read().decode("utf-8"))

    def test_a_check_that_was_due_before_the_plan_keeps_it(self):
        """The plan was made for the pattern as it was then, so only growth after it asks again."""
        for case, lines, top, later in (
                ("never checked", [*CORE, LAST], [], (5, 6)),
                ("grown since its check", [*CORE, LAST, noted(8), noted(9)], ["Checked: 2026-12-20 real 4"],
                 (5, 6, 7))):
            with self.subTest(case):
                self.start(one(noted(5), noted(6), noted(7), lines=lines, top=top))
                self.assertTrue(self.pattern()["needs_check"])
                self.ok("planned", "1", "--ticket", "44")
                self.check(REAL)
                self.assertPlanned(44)
                self.joined(*later)
                self.check(REAL, now=NEXT_DAY)
                self.assertPlanned(None)

    def test_planned_keeps_the_last_ticket(self):
        """One line of the tool's own; what the owner wrote under the same key stays and plans nothing."""
        own = "Planned: when there is time"
        self.start(one(noted(5), top=[own]))
        self.check(REAL)
        self.assertIsNone(self.pattern().get("planned", "no key"))
        self.ok("planned", "1", "--ticket", "43", "--repo", self.repo, cwd=self.tmp)
        self.joined(5)
        self.assertIsInstance(json.loads(self.ok("planned", "1", "--ticket", "44", "--json", now=NEXT_DAY)), dict)
        self.assertEqual(self.pattern().get("planned", "no key"), 44)
        top, lines = self.parts()[1][ONE]
        self.assertCountEqual(top, [f"Change: {CHECKED_CHANGE}", "Checked: 2026-12-29 real 4", own,
                                    "Planned: 2026-12-30 #44 5"])
        self.assertEqual(lines, [*CORE, LAST, noted(5)])

        before = self.read()
        for name, args in (("no such pattern", ("9", "--ticket", "45")), ("no ticket", ("1",))):
            with self.subTest(name):
                self.assertNotIn("invalid choice", self.refused("planned", *args))
                self.assertEqual(self.read(), before)

    def test_fresh_drops_checks_marks_and_fixes(self):
        self.start(one(*(noted(n) for n in (5, 6, 7))))
        self.check(RESULT)
        self.ok("fixed", "1")
        checked = self.read().decode("utf-8")
        self.assertIn(TAKEN_OUT, checked)
        request = self.request("--fresh")
        self.assertEqual(request["patterns"], [])
        self.assertEqual({line["id"]: line.get("not") for line in request["lines"]},
                         {bug(n): None for n in range(1, 8)})

        rows = [  # where the line that was taken out goes, the lines of the new pattern 1, the open ones
            ("into the new pattern 1", (4, 5, 6), [*CORE, noted(7)]),
            ("open again", (5, 6, 7), [*CORE, LAST]),
        ]
        for name, grouped, still_open in rows:
            with self.subTest(name):
                self.write(checked)
                self.group(reply([(n, "a") for n in grouped], NEW), "--fresh")
                self.assertSections({f"## 1. {NEW_TITLE}": ([f"Change: {NEW_CHANGE}"],
                                                            [LAST if n == 4 else noted(n) for n in grouped]),
                                     OPEN: ([], still_open)})
                self.assertEqual(self.state(), UNCHECKED)


if __name__ == "__main__":
    unittest.main()
