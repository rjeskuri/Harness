"""Tests for the findings of the daily review, the bug patterns and the golden pages under Needs you (ticket #966).

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_golden.py

The fixtures are in manager_support.py; what a finding and a pattern look like on disk comes from test_digest.py.
`findings`, `patterns` and `page` set what a project has from then on. `local` gives the items of the three kinds, each
as its project and the command that plans it, which also tells its kind and its number in the project.

Settled here, where the ticket does not say: of a project's findings the newest comes first, as in the digest; the page
is read at the main branch, as there; and an open ticket for the page has either of the two titles of #961.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fakegh  # noqa: E402
import golden_support  # noqa: E402
from gitrepo_support import run_in_process  # noqa: E402
from manager_support import (  # noqa: E402
    NOW, ManagerTest, SlotsTest, ago, ahead, answered, asking, blocks, chat, epic, proposed, pull_request, setUpModule,
    squeezed, strings, tearDownModule)
from test_digest import BROKEN, a_finding, bugs, bugs_md, dated, pattern  # noqa: E402
from work_support import write  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

KINDS = ("finding", "pattern", "golden")
FINDING, PATTERN = "/harness:plan fix finding {}", "/harness:plan fix bug pattern {}"
PAGE = "/harness:plan write the golden page"
WRITE, BRING = "Write the golden page of this project", "Bring the golden page up to date"   # the tickets of #961
MISSING = r"(?i)\bmissing\b|\bno docs/golden\.md\b"
STALE = r"(?i)\bstale\b|\bbehind\b"
UNFILLED = r"(?i)\bnot filled\b|\bunfilled\b|\bplaceholder"
STEP, REPORT = "A scheduled step stops and nobody is told", "Every scheduled job reports its own failure."
LOGS, SHORT = "Look at the logs", "e0000001"


def real(number, title=STEP, *keys, marks="", change=REPORT):
    """A pattern of four lines that the digest proposes to fix, unless `keys` say that it is planned or fixed."""
    return pattern(number, title, change, bugs(4, marks=marks), "Checked: @2@ real 4", *keys)


def given(data):
    """{(project, command): number} of the items of the three kinds, in the order of the list."""
    return {(item["project"], item["command"]): item["number"] for item in data["needs_you"] if item["kind"] in KINDS}


def local(data):
    """(project, command) of each of those items."""
    return [(item["project"], item["command"]) for item in data["needs_you"] if item["kind"] in KINDS]


class Projects:
    """What the three kinds are read from, for the projects of a ManagerTest."""
    PROJECTS = {"alpha": None, "beta": None, "gamma": None}

    def findings_path(self, name):
        return os.path.join(self.projects[name], ".git", "harness-golden", "findings.json")

    def findings(self, name, *found):
        write(self.findings_path(name), json.dumps({"findings": list(found)}))

    def patterns(self, name, *found, **more):
        """The project's bugs.md with these patterns; `more` are bugs_md's."""
        write(os.path.join(self.projects[name], ".git", "harness-bugs", "bugs.md"),
              dated(bugs_md(*found, **more), dt.date.fromisoformat(NOW[:10])))

    def page(self, name, text):
        """The project's golden page on its main branch; None: without one."""
        path = os.path.join(self.projects[name], golden_support.ENTRY)
        if text is None:
            os.unlink(path)
        else:
            write(path, text)
        self.land(name, "Change the page")

    def land(self, name, message):
        main = self.projects[name]
        self.git(main, "add", "-A")
        self.git(main, "commit", "-q", "-m", message)
        self.git(main, "push", "-q", "origin", "main")


class ManagerGolden(Projects, ManagerTest):
    def run_tool(self, tool, name, *args):
        """Another tool of the harness in project `name`'s main checkout."""
        p = run_in_process(os.path.join(os.path.dirname(HERE), "bin", tool), args, cwd=self.projects[name],
                           env=self.at(NOW))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def one_of_each(self):
        """A finding in alpha, a pattern in beta and no page in gamma."""
        self.findings("alpha", a_finding(1))
        self.patterns("beta", real(1))
        self.page("gamma", None)

    # ----------------------------------------------------------- the tests that the ticket names
    def test_lists_findings_patterns_and_pages(self):
        """The other items are new, of later projects, or of no known age, and come first all the same."""
        self.one_of_each()
        self.github("alpha", [asking(7, at=ago(minutes=1))])
        self.github("beta", [epic(30, 2, 2, created=ago(minutes=1))], [pull_request(60, "tidy-up", "manual-land")])
        self.transcript(SHORT, *answered("m1", ago(minutes=1), "Shall I go on?"))
        self.sessions(chat(SHORT, "blocked", self.projects["gamma"], LOGS))

        data = self.listing()
        for name in self.projects:
            self.assertReadsOnly(name)
            self.assertEqual(len(fakegh.log_entries(self.gh_log_of(name))), 2, f"more gh calls for {name}")
        self.assertEqual({call["argv"][0] for call in self.claude_calls()}, {"agents"})

        kinds = [item["kind"] for item in data["needs_you"]]
        self.assertCountEqual(kinds[:4], ["question", "close", "pr", "chat"])
        self.assertCountEqual(kinds[4:], KINDS)
        items = {item["kind"]: item for item in data["needs_you"]}
        self.assertHas(items["finding"], project="alpha", title=a_finding(1)["title"], command=FINDING.format(1))
        self.assertHas(items["pattern"], project="beta", title=STEP, command=PATTERN.format(1))
        self.assertHas(items["golden"], project="gamma", command=PAGE)
        self.assertRegex(f"{items['golden']['title']} {items['golden']['what']}", MISSING)

        text = self.ok("list")
        self.assertPrinted(data, text)
        self.assertRegex(text, MISSING)
        self.assertNotRegex(text, r"\bmore\b")
        self.assertEqual(given(self.listing()), given(data))

    def test_an_item_leaves_when_it_is_planned(self):
        self.one_of_each()
        self.findings("gamma", a_finding(4))
        finding, bug, page, other = (("alpha", FINDING.format(1)), ("beta", PATTERN.format(1)), ("gamma", PAGE),
                                     ("gamma", FINDING.format(4)))
        self.assertCountEqual(local(self.listing()), [finding, bug, page, other])
        self.run_tool("harness-golden", "alpha", "planned", "1", "--ticket", "44")
        self.assertCountEqual(local(self.listing()), [bug, page, other])
        self.run_tool("harness-bugs", "beta", "planned", "1", "--ticket", "45")
        self.assertCountEqual(local(self.listing()), [page, other])

        unrelated = proposed(5, title="Write the import page of this project")
        self.github("gamma", [unrelated])
        self.assertCountEqual(local(self.listing()), [page, other])
        self.github("gamma", [unrelated, proposed(6, title=WRITE)])
        self.assertEqual(local(self.listing()), [other])

    def test_a_number_stays_with_its_finding(self):
        """Beta has a finding 1 too."""
        first, second = (("alpha", FINDING.format(n)) for n in (1, 2))
        self.findings("alpha", a_finding(1))
        self.findings("beta", a_finding(1, "Another part is told twice"))
        before = given(self.listing())
        self.assertEqual(set(before), {first, ("beta", first[1])})

        self.findings("alpha", a_finding(1), a_finding(2))
        data = self.listing()
        self.assertEqual([item for item in local(data) if item[0] == "alpha"], [second, first])
        self.assertEqual({item: n for item, n in given(data).items() if item != second}, before)

        self.findings("alpha", a_finding(1, state="closed"), a_finding(2), a_finding(3))
        self.github("alpha", [asking(7)])
        after = self.listing()
        self.assertEqual(len(after["needs_you"]), 4)
        self.assertNotIn(before[first], [item["number"] for item in after["needs_you"]])
        self.assertEqual(given(after)[second], given(data)[second])

    def test_at_most_three_of_a_kind(self):
        """What is planned or ended is not counted either. Gamma has three, so there is nothing to count."""
        self.findings("alpha", *(a_finding(n) for n in range(1, 6)), {**a_finding(6), "planned": 44},
                      a_finding(7, state="closed"))
        self.patterns("beta", *(real(n, f"{STEP}, case {n}") for n in range(1, 6)),
                      real(6, "A date is compared as text", "Planned: @1@ #45 4"))
        self.findings("gamma", *(a_finding(n) for n in range(1, 4)))
        shown = local(self.listing())
        for name, command, count in (("alpha", FINDING, 5), ("beta", PATTERN, 5), ("gamma", FINDING, 3)):
            with self.subTest(name):
                mine = [item for item in shown if item[0] == name]
                self.assertEqual((len(mine), len(set(mine))), (3, 3), mine)
                self.assertLessEqual(set(mine), {(name, command.format(n)) for n in range(1, count + 1)})

        text = self.ok("list")
        lines = [line for line in text.splitlines() if re.search(r"\b2 more\b", line)]
        for name, word in (("alpha", "finding"), ("beta", "pattern")):
            with self.subTest(more=name):
                self.assertEqual(len([line for line in lines if name in line and word in line]), 1, text)
        self.assertEqual(len(re.findall(r"\bmore\b", text)), 2, text)

    def test_show_prints_the_proof(self):
        """Alpha and beta each have a finding 1. None of the texts is asked of GitHub."""
        here = {**a_finding(1), "change": "Say the port in one place."}
        there = {**a_finding(1, "The dates are told twice"), "change": "Say the dates in the page alone.",
                 "proof": [{"at": "docs/dates.md:3", "quote": "ISO"}, {"at": "src/dates.py:8", "quote": "local"}]}
        self.findings("alpha", here)
        self.findings("beta", there)
        self.patterns("beta", real(1, STEP, "Also at: bin/weekly:31 | It has the same step."))
        self.page("gamma", None)
        found = given(self.listing())
        self.assertEqual(len(found), 4, found)

        for name, finding, other in (("alpha", here, there), ("beta", there, here)):
            with self.subTest(name):
                text = self.ok("show", str(found[name, FINDING.format(1)]))
                for part in (finding["title"], finding["change"], *(place["at"] for place in finding["proof"])):
                    self.assertIn(part, text)
                self.assertNotIn(other["title"], text)
                self.assertNotIn(other["change"], text)
        with self.subTest("a pattern"):
            text = self.ok("show", str(found["beta", PATTERN.format(1)]))
            for part in (STEP, REPORT, "bin/weekly:31"):
                self.assertIn(part, text)
        with self.subTest("a page"):
            self.assertIn(golden_support.ENTRY, self.ok("show", str(found["gamma", PAGE])))
        for name in self.projects:
            self.assertReadsOnly(name)

    def test_private_items_keep_their_text(self):
        """Every text that must not be shown has the word Payroll."""
        hidden = {**a_finding(12, "Payroll is told twice", private=True), "change": "Tell Payroll once.",
                  "proof": [{"at": f"src/Payroll.py:{line}", "quote": "Payroll here"} for line in (3, 4)]}
        self.findings("alpha", a_finding(1), hidden)
        self.patterns("alpha", real(1), real(13, "Payroll runs unseen", "Also at: bin/Payroll:31 | It is Payroll too.",
                                             marks=" private", change="Payroll reports its own failure."))
        private = {12: ("alpha", FINDING.format(12)), 13: ("alpha", PATTERN.format(13))}
        data = self.listing()
        found = given(data)
        self.assertEqual(set(found), {("alpha", FINDING.format(1)), ("alpha", PATTERN.format(1)), *private.values()})
        self.assertEqual([text for text in strings(data) if "Payroll" in text], [])
        text = self.ok("list")
        self.assertPrinted(data, text)
        self.assertIn(a_finding(1)["title"], text)
        self.assertNotIn("Payroll", text)
        for number, item in private.items():
            with self.subTest(show=item[1]):
                text = self.ok("show", str(found[item]))
                self.assertRegex(text, rf"\b{number}\b")
                self.assertNotIn("Payroll", text)

        with self.subTest("a private project, another CLI"):
            self.findings("beta", a_finding(1, "Payroll is told twice"))
            self.patterns("beta", real(1, "Payroll runs unseen"))
            self.page("beta", None)
            self.commit_settings("beta", {"HARNESS_SENSITIVE_PATHS": "data/**"})
            theirs = {item: n for item, n in given(self.listing()).items() if item[0] == "beta"}
            self.assertEqual(set(theirs), {("beta", command)
                                           for command in (FINDING.format(1), PATTERN.format(1), PAGE)})
            self.tool_env = {"HARNESS_ACTIVE_CLI": "codex"}
            self.assertEqual(given(self.listing()), found)
            self.assertNotIn("Payroll", self.ok("list"))
            for number in theirs.values():
                p = self.manager("show", str(number))
                self.assertOneLineError(p)
                self.assertNotIn("Payroll", p.stdout + p.stderr)

    def test_an_unreadable_file_is_one_line(self):
        self.github("alpha", [asking(7)])
        self.findings("beta", a_finding(1))
        self.patterns("beta", real(1))
        mine, bug = ("alpha", FINDING.format(1)), ("alpha", PATTERN.format(1))
        theirs = [("beta", FINDING.format(1)), ("beta", PATTERN.format(1))]
        for name, damage, word, rest in (
                ("the findings", lambda: write(self.findings_path("alpha"), '{"findings": ['), r"(?i)findings", [bug]),
                ("the bug list", lambda: self.patterns("alpha", real(1), still_open=[BROKEN]),
                 r"(?i)\bbugs?\b|pattern", [mine])):
            with self.subTest(name):
                self.findings("alpha", a_finding(1))
                self.patterns("alpha", real(1))
                self.assertCountEqual(local(self.listing()), [mine, bug, *theirs])
                damage()
                data = self.listing()
                self.assertCountEqual(local(data), [*rest, *theirs])
                self.assertEqual(data["needs_you"][0]["kind"], "question")
                text = self.ok("list")
                items = [line for lines in blocks(text).values() for line in lines]
                lines = [line for line in text.splitlines()
                         if "alpha" in line and re.search(word, line) and squeezed(line) not in items]
                self.assertEqual(len(lines), 1, lines)

    # ----------------------------------------------------------- what else the definition of done says
    def test_only_what_the_digest_would_propose(self):
        """Left out are findings that ended, and patterns that wait for a check, are a topic or are fixed; nothing
        counts them. A fixed one that came back is proposed again."""
        self.findings("alpha", a_finding(1, state="closed"), a_finding(2), a_finding(3, state="dropped"))
        self.patterns("alpha", pattern(1, STEP, REPORT, bugs(6), "Checked: @2@ real 6"),
                      pattern(2, "An input is missing", REPORT, bugs(4)),
                      pattern(3, "A date is text", REPORT, bugs(4), "Checked: @2@ topic 4"),
                      pattern(4, "A lock has grown", REPORT, bugs(4), "Checked: @2@ real 2"),
                      real(5, "A name is cut", "Fixed: @1@ 4"))
        self.patterns("beta", real(6, "A file is old", "Fixed: @9@ 4"))
        self.assertCountEqual(local(self.listing()), [("alpha", FINDING.format(2)), ("alpha", PATTERN.format(1)),
                                                      ("beta", PATTERN.format(6))])
        self.assertNotRegex(self.ok("list"), r"\bmore\b")

    def test_a_page_that_is_stale_or_not_filled_in(self):
        main = self.projects["gamma"]

        def code(steps):
            for n in steps:
                write(os.path.join(main, "app.py"), f"step = {n}\n")
                self.land("gamma", f"Step {n}")

        def assert_listed(reason):
            data = self.listing()
            self.assertEqual(local(data), [("gamma", PAGE)])
            item = data["needs_you"][0]
            self.assertRegex(f"{item['title']} {item['what']}", reason)

        code(range(9))
        self.assertEqual(local(self.listing()), [])
        code([9])
        assert_listed(STALE)
        self.github("gamma", [proposed(6, title=BRING)])
        self.assertEqual(local(self.listing()), [])
        self.github("gamma")

        with open(golden_support.TEMPLATE, encoding="utf-8") as fh:
            _, placeholder = golden_support.placeholders(fh.read())[0]
        self.page("gamma", f"{self.GOLDEN_PAGE}\n{placeholder}\n")
        assert_listed(UNFILLED)
        self.page("gamma", f"{self.GOLDEN_PAGE}\nSee [it](nowhere.md).\n")     # a dead link alone is none of the three
        self.assertEqual(local(self.listing()), [])
        os.unlink(os.path.join(main, golden_support.ENTRY))       # the main branch still has it
        self.assertEqual(local(self.listing()), [])

    def test_a_number_waits_for_an_item_that_is_not_listed(self):
        """For more than a day finding 1 is not listed: in alpha three others are, beta's file cannot be read, and gamma
        is on hold. Its numbers are not given to another item."""
        for name in self.projects:
            self.findings(name, a_finding(1))
        self.page("gamma", None)
        before = given(self.listing())
        self.assertEqual(len(before), 4, before)

        self.findings("alpha", *(a_finding(n) for n in range(1, 5)))
        write(self.findings_path("beta"), "{")
        self.ok("hold", "gamma")
        away = self.listing(now=ahead(minutes=1))
        self.assertEqual([name for name, _ in local(away)], ["alpha"] * 3)
        self.assertIn("On hold: gamma, 0 tickets", self.ok("list", now=ahead(minutes=1)))
        self.github("alpha", [asking(n) for n in range(7, 12)])
        later = self.listing(now=ahead(hours=25))
        new = {item["number"] for item in later["needs_you"] if item["kind"] == "question"}
        self.assertEqual((len(new), new & set(before.values())), (5, set()))

        self.findings("alpha", a_finding(1))
        self.findings("beta", a_finding(1))
        self.ok("release", "gamma")
        self.assertEqual(given(self.listing(now=ahead(hours=26))), before)


class ManagerGoldenNews(Projects, SlotsTest):
    def test_the_three_kinds_send_no_notification(self):
        """The digest tells them. A chat that begins to wait at the same tick is told, without a count of them."""
        self.placed()
        self.tick()
        self.findings("alpha", *(a_finding(n) for n in range(1, 4)))
        self.patterns("beta", real(1))
        self.page("gamma", None)
        self.assertEqual(len(local(self.listing(now=ahead(minutes=5)))), 5)
        self.tick(now=ahead(minutes=6))
        self.assertEqual(self.notifications(), [])

        self.findings("beta", a_finding(1))
        self.wrote(SHORT, ago(minutes=1), "Shall I go on?")
        self.sessions(chat(SHORT, "blocked", self.projects["alpha"], LOGS))
        self.tick(now=ahead(minutes=12))
        told = self.notifications()
        self.assertEqual(len(told), 1, told)
        self.assertIn(LOGS, told[0])
        self.assertNotRegex(told[0], r"(?i)\bmore\b|told twice|finding|pattern|golden")


if __name__ == "__main__":
    unittest.main()
