"""Tests for `harness-manager list` (ticket #923): one numbered list, over all registered projects, of what needs the
owner and what is next.

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_list.py

The fixtures are in manager_support.py; its `ManagerTest.listing` pins the numbers of every call.
"""

from __future__ import annotations

import os
import re
import sys
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from manager_support import (  # noqa: E402
    AT, BOT, EVIDENCE, MANAGER, NOW, OWNER, STRANGER, ManagerTest, asking, comment, control_characters, epic, ids,
    issue, parked, parking, proposed, pull_request, question, ready, setUpModule, strings, task, tearDownModule)
from work_support import MARK  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

LATER = "2026-12-30T12:00:00Z"      # after AT
LAST = "2026-12-30T16:00:00Z"
ASK = "**Needs your input**\n\nMay I delete the old files?"


class ManagerList(ManagerTest):
    def test_lists_what_needs_the_owner_over_all_projects(self):
        no_answer = [comment(STRANGER, LATER, "ISO dates."), comment(None, LATER, "Local dates."),
                     comment(OWNER, LATER, "Started on t/7-dates (laptop, bg)" + MARK)]
        no_question = [comment(OWNER, LATER, "ISO dates."), comment(STRANGER, LAST, ASK), comment(BOT, LAST, ASK)]
        self.github("alpha", [
            asking(7, "Which date\x1b[2J format\x9b should it write?", title="Pick\x07 a\x1b[31m format",
                   evidence=EVIDENCE, later=no_answer),
            asking(8, title="Name\x07 the\x9b columns", later=no_question),
            epic(30, 3, 1),
            epic(32, 0, 0),
            parked(12, 44, title="Split the importer", reason="tests\x1b[31m time\x07 out"),
        ], per_page=2)
        self.github("beta", [
            task(41, "in-review", "manual-land"),
            task(42, "in-review"),
            task(43, "in-progress", "manual-land"),
            epic(30, 2, 2),
            issue(31, "ops", "status:in-review"),
            issue(33, "ops", "status:in-progress"),
        ], [
            pull_request(50, "t/41-columns", title="Add\x1b[0m the columns"),
            pull_request(51, "t/42-rows"),
            pull_request(52, "t/43-cells", "manual-land", draft=True),
            pull_request(53, "t/41-columns", "manual-land", author=STRANGER),
        ])

        data = self.listing()
        self.assertTrue(os.access(MANAGER, os.X_OK), "the tool is not executable")
        self.assertEqual(data["at"], NOW)
        self.assertEqual([(p["name"], p["path"]) for p in data["projects"]], list(self.projects.items()))
        found = {item["id"]: (item["kind"], item["project"], item["ticket"], item["pr"]) for item in data["needs_you"]}
        self.assertEqual(found, {
            f"question:alpha#7:{AT}": ("question", "alpha", 7, None),
            f"parked:alpha#12:{AT}": ("parked", "alpha", 12, None),
            "pr:beta#50": ("pr", "beta", 41, 50),
            "close:beta#30": ("close", "beta", 30, None),
            "close:beta#31": ("close", "beta", 31, None),
        })
        self.assertEqual(ids(data["next"]), ["ticket:alpha#8"])
        self.assertEqual((data["waiting"], data["unread"]), ({"count": 0, "for": []}, []))
        for name in self.projects:
            self.assertReadsOnly(name)

        text = self.ok("list")
        self.assertLess(text.index("Needs you"), text.index("Next"))
        self.assertPrinted(data, text)
        self.assertEqual(control_characters(text), ["\n"])
        self.assertEqual(control_characters("".join(strings(data))), [])

        # The deploy guard asks with the harness's marker; an answered ticket asks again; a pull request carries the
        # label itself, on a ticket's branch or on any other.
        again = question(9, "And which time zone?", at=LAST)
        self.github("alpha", [task(10, "needs-input", comments=[question(10, "Deploy it?", login=BOT)]),
                              asking(9, later=[comment(OWNER, LATER, "ISO dates."), again])])
        self.github("beta", [task(49, "in-review")], [pull_request(54, "t/49-totals", "manual-land"),
                                                      pull_request(55, "tidy-up", "manual-land")])
        items = {item["id"]: item for item in self.listing()["needs_you"]}
        self.assertEqual({i: (item["kind"], item["ticket"]) for i, item in items.items()}, {
            f"question:alpha#10:{AT}": ("question", 10), f"question:alpha#9:{LAST}": ("question", 9),
            "pr:beta#54": ("pr", 49), "pr:beta#55": ("pr", None)})
        self.assertIn("And which time zone?", items[f"question:alpha#9:{LAST}"]["what"])

    def test_counts_what_an_item_frees_through_the_chain(self):
        older, oldest = "2026-12-20T08:00:00Z", "2026-12-10T08:00:00Z"

        def freed(*more, issues=(asking(3, at=oldest),), prs=()):
            """[(ticket, frees)] of Needs you, in its order: `more` beside the parked alpha#12, the approved #13 that
            waits for it and the question #20; `issues` and `prs` in beta."""
            self.github("alpha", [parked(12, 44), ready(13, blocked_by=[12, (11, "CLOSED")]), *more,
                                  asking(20, at=older)])
            self.github("beta", issues, prs)
            return [(f"{item['project']}#{item['ticket']}", item["frees"]) for item in self.listing()["needs_you"]]

        rows = [
            ("a chain", [ready(14, blocked_by=[13])], 2),
            ("not approved: a proposed ticket, what waits for that one, and an epic",
             [ready(14, blocked_by=[13]), proposed(15, blocked_by=[12]), ready(16, blocked_by=[15]),
              epic(17, 2, 0, status="ready", blocked_by=[12])], 2),
            ("the last one also waits for the open question", [ready(14, blocked_by=[13, 20])], 1),
            ("two ways to one ticket", [ready(14, blocked_by=[12]), ready(15, blocked_by=[13, 14])], 3),
        ]
        for name, more, frees in rows:
            with self.subTest(name):        # then the oldest first, not the first project
                self.assertEqual(freed(*more), [("alpha#12", frees), ("beta#3", 0), ("alpha#20", 0)])

        with self.subTest("a pull request, through the ticket of its branch, and a close"):
            issues = [task(41, "in-review", "manual-land"), ready(42, blocked_by=[41]), ready(43, blocked_by=[41]),
                      issue(31, "ops", "status:in-review"), ready(32, blocked_by=[31]), ready(33, blocked_by=[32]),
                      ready(34, blocked_by=[33])]
            self.assertEqual(freed(issues=issues, prs=[pull_request(50, "t/41-columns")]),
                             [("beta#31", 3), ("beta#41", 2), ("alpha#12", 1), ("alpha#20", 0)])

    def test_suggests_by_kind(self):
        repo = f"--repo {self.projects['alpha']}"

        def one(ticket, *others):
            """(the one item of a board with the parked `ticket` and `others`, the whole list)."""
            self.github("alpha", [ticket, *others])
            data = self.listing()
            self.assertEqual(len(data["needs_you"]), 1, data)
            return data["needs_you"][0], data

        waiting = [ready(13, blocked_by=[12]), ready(14, blocked_by=[13]), proposed(99)]
        mine = parked(12, 44, title="Split the importer")
        item, data = one(mine, proposed(44), *waiting)
        self.assertHas(item, id=f"parked:alpha#12:{AT}", kind="parked", project="alpha", ticket=12, pr=None,
                       title="Split the importer", what="tests time out", suggestion="yes: approve #44",
                       command=f"harness-board promote 44 {repo}", follow_ups=[44],
                       yes="approves #44, then #12 can start again", frees=2)
        shown = self.assertPrinted(data, self.ok("list"))[item["id"]]
        self.assertIn(item["what"], shown[0])
        self.assertIn(item["yes"], shown[2])

        # A newer parking of another account changes nothing; the owner's own replaces the older one.
        for login, follow_up, since in ((STRANGER, 44, AT), (OWNER, 45, LATER)):
            with self.subTest(newer_parking_of=login):
                comments = [parking(12, "tests time out", 44),
                            parking(12, "it is too large", 45, at=LATER, login=login)]
                again, _ = one(parked(12, title="Split the importer", at=since, comments=comments), proposed(44),
                               proposed(45), *waiting)
                self.assertHas(again, follow_ups=[follow_up], command=f"harness-board promote {follow_up} {repo}")
                if login == STRANGER:
                    self.assertEqual(again, item)

        promote_both = f"harness-board promote 45 {repo} && harness-board promote 46 {repo}"
        rows = [
            ("both proposed", [proposed(45), proposed(46)], [45, 46], promote_both),
            ("one proposed, one approved", [proposed(45), ready(46)], [45], f"harness-board promote 45 {repo}"),
            ("both closed", [], [], f"harness-board status 12 ready {repo}"),
        ]
        for name, others, follow_ups, command in rows:
            with self.subTest(name):
                item, _ = one(parked(12, 45, 46), *others)
                self.assertHas(item, follow_ups=follow_ups, command=command)
                for text in (item["suggestion"], item["yes"]):
                    self.assertEqual([n for n in (45, 46) if f"#{n}" in text], follow_ups, text)
                self.assertIn("#12", item["yes"])
                self.assertEqual("try again" in item["suggestion"], not follow_ups, item["suggestion"])

        # An approved follow-up is under way: nothing to answer, the ticket waits for it, as #13 waits for the ticket.
        # In the second row the other follow-up, #45, is closed.
        for status, follow_ups, following in (("ready", [44], ["ticket:alpha#44"]), ("in-progress", [44, 45], [])):
            with self.subTest(follow_up=status):
                self.github("alpha", [parked(12, *follow_ups), ready(13, blocked_by=[12]), task(44, status)])
                data = self.listing()
                self.assertEqual((data["needs_you"], ids(data["next"])), ([], following))
                self.assertWaiting(data, self.ok("list"), 2, "alpha#44", "alpha#12")

        # The first sentence of the question that recommends, also when it goes on in the next line; the evidence below
        # the question, which recommends something too, is no part of it.
        first = "Which date format should the importer write?"
        asked = {
            21: (f"{first} I recommend ISO dates. The old files use local dates.",
                 "I recommend ISO dates.", (first, "old files")),
            22: (f"{first}\n\nRecommended: keep dates.py\nas it is. It has one caller. I recommend no new module.",
                 "Recommended: keep dates.py as it is.", (first, "one caller", "new module")),
            23: (first, None, ()),
        }
        self.github("alpha", [asking(n, text, evidence=EVIDENCE) for n, (text, _, _) in asked.items()])
        self.github("beta", [task(41, "in-review", "manual-land"), epic(30, 2, 2),
                             issue(31, "ops", "status:in-review")], [pull_request(50, "t/41-columns")])
        data = self.listing()
        shown = self.assertPrinted(data, self.ok("list"))
        items = {item["ticket"]: item for item in data["needs_you"]}
        self.assertEqual(sorted(items), [21, 22, 23, 30, 31, 41])
        for n, (_, sentence, others) in asked.items():
            with self.subTest(question=n):
                item = items[n]
                self.assertHas(item, kind="question", command=None, follow_ups=[])
                self.assertIn(first, item["what"])
                self.assertIn(f"https://github.com/o/alpha/issues/{n}", " ".join(shown[item["id"]]))
                if sentence is None:
                    self.assertIsNone(item["suggestion"])
                    continue
                self.assertIn(sentence, item["suggestion"])
                self.assertEqual([other for other in others if other in item["suggestion"]], [])

        repo = f"--repo {self.projects['beta']}"
        for n, kind, command, named in ((41, "pr", "/harness:land 50", "#50"),
                                        (30, "close", f"harness-board epic-check 30 {repo}", "#30"),
                                        (31, "close", f"harness-board close 31 {repo}", "#31")):
            with self.subTest(command=command):
                self.assertHas(items[n], kind=kind, command=command, follow_ups=[])
                self.assertTrue(items[n]["suggestion"])
                self.assertIn(named, items[n]["yes"])
        self.assertIn("beta", " ".join(shown["pr:beta#50"][1:]), "it does not say where to type the command")

    def test_next_and_waiting(self):
        self.github("alpha", [
            parked(12, 44), asking(20), asking(7, later=[comment(OWNER, LATER, "ISO dates.")]),
            ready(21), ready(25, "priority:high"), ready(33, blocked_by=[(11, "CLOSED")]),
            ready(31, blocked_by=[12, (11, "CLOSED")]), ready(32, blocked_by=[12, 20]),
            proposed(34), proposed(35, blocked_by=[12]), task(37, "in-progress"),
            epic(36, 3, 1, status="ready"), epic(38, 3, 1, status="ready", blocked_by=[12]),
        ])
        self.github("beta", [ready(5, title="Read the rows"), task(6, "in-progress"), ready(8, blocked_by=[6]),
                             ready(9, "priority:high")])
        self.register("beta", "alpha")
        data = self.listing()
        self.assertEqual(ids(data["next"]), ["ticket:beta#9", "ticket:alpha#25", "ticket:beta#5", "ticket:alpha#7",
                                             "ticket:alpha#21", "ticket:alpha#33"])
        self.assertHas(data["next"][2], kind="ticket", project="beta", ticket=5, title="Read the rows")
        self.assertWaiting(data, self.ok("list"), 3, "alpha#12", "alpha#20", "beta#6")

        # The text stops after ten and says how many more there are; the JSON has them all.
        self.github("beta")
        for count, more in ((13, ["3 more"]), (10, [])):
            with self.subTest(count=count):
                titles = [f"Import step {n}" for n in range(101, 101 + count)]
                self.github("alpha", [asking(20), *(ready(int(title[-3:]), title=title) for title in titles)])
                self.assertEqual([(item["number"], item["title"]) for item in self.listing()["next"]],
                                 list(enumerate(titles, 2)))
                text = self.ok("list")
                shown = [line.split() for line in text.splitlines() if "Import step" in line]
                self.assertEqual([(words[0], " ".join(words[-3:])) for words in shown],
                                 [(str(n), title) for n, title in enumerate(titles[:10], 2)])
                self.assertEqual(re.findall(r"\d+ more\b", text), more)

    def test_an_unread_project_is_one_line(self):
        alpha = [f"question:alpha#7:{AT}", "ticket:alpha#21"]
        self.github("alpha", [asking(7), ready(21)])

        def beta(fails=None):
            self.github("beta", [parked(12, 44), task(41, "in-review")],
                        [pull_request(50, "t/41-columns", "manual-land")], fails=fails)

        def unread(reason=""):
            """`beta` is one line with the reason, `alpha` is complete."""
            data = self.listing()
            self.assertEqual(ids(data["needs_you"] + data["next"]), alpha)
            self.assertEqual([(p["name"], p["path"]) for p in data["projects"]], list(self.projects.items()))
            self.assertEqual([row["project"] for row in data["unread"]], ["beta"])
            why = data["unread"][0]["why"]
            self.assertIn(reason, why)
            self.assertEqual((bool(why.strip()), control_characters(why)), (True, []))
            lines = [line for line in self.ok("list").splitlines() if "beta" in line]
            self.assertEqual(len(lines), 1, lines)
            self.assertIn(reason, lines[0])

        beta()
        data = self.listing()
        self.assertCountEqual(ids(data["needs_you"] + data["next"]), [*alpha, f"parked:beta#12:{AT}", "pr:beta#50"])
        self.assertEqual(data["unread"], [])
        for call in ("issues", "prs"):
            with self.subTest(fails=call):
                beta(fails=call)
                unread("HTTP 502")
        # A damaged repository is there to be repaired, so it is not left out.
        beta()
        head = os.path.join(self.projects["beta"], ".git", "HEAD")
        os.rename(head, head + ".off")
        unread()
        os.rename(head + ".off", head)

        # A folder that is gone, one in no repository and one without `origin` give no line.
        self.mk("plain")
        self.git(self.projects["beta"], "remote", "remove", "origin")
        self.register("gone", "alpha", "plain", "beta")
        data = self.listing()
        self.assertEqual((ids(data["needs_you"] + data["next"]), data["unread"]), (alpha, []))
        text = self.ok("list")
        self.assertEqual([name for name in ("gone", "plain", "beta") if name in text], [])


if __name__ == "__main__":
    unittest.main()
