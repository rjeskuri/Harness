"""Tests for the notification of a tick (ticket #941): while the queue is on, `harness-work watchdog` tells the owner in
one notification what is new under Needs you and Done, and which run it ended for its silence.

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_news.py

The fixtures are in manager_support.py (SlotsTest). `told(6)` is a tick six minutes after NOW and gives the
notifications that it sent; six minutes are longer than a reading of GitHub is used again. `chats` sets the background
chats that Claude lists from then on, each by its title and state, and the sessions of runs beside them. `readings` has
how often the two gh calls of the list were made, for each project.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fakegh  # noqa: E402
from manager_support import (  # noqa: E402
    PR_FIELDS, SlotsTest, ago, ahead, asking, chat, parked, proposed, pull_request, ready, setUpModule, task,
    tearDownModule)
from work_support import write  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

LOGS, EXPORTS, CELLS, COLUMNS, DATES, SHEETS = TITLES = (
    "Look at the logs", "Sort the exports", "Count the cells", "Name the columns", "Read the dates", "Merge the sheets")
BROKEN = {"exit": 1, "stderr": "HTTP 502: Bad gateway (https://api.github.com/graphql)\n"}


def named(text, *items):
    """Those of `items` that the text names: a chat by its title, a ticket as `alpha#21` or `alpha #21`."""
    return [item for item in items if re.search(rf"\b{item.replace('#', ' ?#')}\b", text)]


class ManagerNews(SlotsTest):
    # ----------------------------------------------------------- what is there
    def chats(self, *sessions, project="alpha", **states):
        """Claude lists `sessions` and these chats of the project: LOGS="blocked" is one that waits for the owner."""
        rows = []
        for name, state in states.items():
            title = globals()[name]
            short = f"e000000{TITLES.index(title)}"
            self.wrote(short, ago(minutes=1), "Shall I go on?")
            rows.append(chat(short, state, self.projects[project], title))
        self.sessions(*sessions, *rows)

    def pull_requests(self, name, *prs):
        """The open pull requests that live_github has for project `name` from now on."""
        data = self.read_json(self.scenario_of(name))
        for call in data["calls"]:
            if call.get("match") == ["pr", "list"]:
                call["stdout_json"] = [dict(pr, url=f"https://github.com/o/{name}/pull/{pr['number']}") for pr in prs]
        write(self.scenario_of(name), json.dumps(data))

    def pane(self, minutes):
        """The pane is opened then, and closed once it has shown a reading of GitHub."""
        pane = self.start("list", "--watch", now=ahead(minutes=minutes))
        late = threading.Timer(60, pane.kill)
        late.start()
        try:
            self.assertTrue(any("GitHub read" in line for line in pane.stdout), "the pane shows no reading")
        finally:
            late.cancel()
            pane.kill()

    # ----------------------------------------------------------- what happened
    def told(self, minutes, *flags):
        before = len(self.notifications())
        self.tick(*flags, now=ahead(minutes=minutes))
        return self.notifications()[before:]

    def told_path(self):
        return os.path.join(self.state, "told.json")

    def readings(self):
        found = []
        for name in self.PROJECTS:
            calls = [entry["argv"] for entry in fakegh.log_entries(self.gh_log_of(name))]
            issues = [argv for argv in calls if argv[:2] == ["api", "graphql"] and "--slurp" in argv]
            prs = [argv for argv in calls if argv[:2] == ["pr", "list"] and "--json" in argv
                   and PR_FIELDS <= set(argv[argv.index("--json") + 1].split(","))]
            self.assertEqual(len(issues), len(prs), f"half a reading of {name}")
            found.append(len(issues))
        return found

    def assertTold(self, told, *items, without=()):
        """One notification, which names these items, each once, none of `without`, and no number of others."""
        self.assertEqual(len(told), 1, told)
        self.assertEqual(named(told[0], *items, *without), list(items), told)
        for item in items:
            self.assertEqual(len(re.findall(item.replace("#", " ?#") + r"\b", told[0])), 1, told)
        self.assertNotRegex(told[0], r"\bmore\b")

    # ----------------------------------------------------------- the tests that the ticket names
    def test_one_notification_for_what_is_new(self):
        with self.subTest("a chat begins to wait and a run ends"):
            self.live_github("alpha", task(21, "in-progress"))
            self.placed()
            run = self.session_run(21, when=ago(minutes=1))
            self.chats(self.session_of(run), LOGS="working")
            self.assertEqual(self.told(0), [])
            self.run_of("alpha", 21, run["started_at"], ended_at=ahead(minutes=4), outcome="ok")
            self.chats(LOGS="blocked")
            self.assertTold(self.told(6), "alpha#21", LOGS)
            self.assertEqual(self.told(12), [])

        with self.subTest("what the harness announces already"):
            self.live_github("alpha", asking(22), parked(23, 24), proposed(24, title="Unstick #23: tests time out"))
            self.pull_requests("alpha", pull_request(60, "t/25-x", "manual-land"))
            self.assertEqual(self.told(18), [])
            self.assertCountEqual([item["kind"] for item in self.listing(now=ahead(minutes=18))["needs_you"]],
                                  ["chat", "question", "parked", "pr"])

        with self.subTest("two workers are live"):
            self.setUp()
            tickets = {"alpha": task(40, "in-progress"), "beta": task(41, "in-progress")}
            for name, ticket in tickets.items():
                self.live_github(name, ticket)
            runs = [self.session_of(self.run_of(name, ticket["number"], ago(hours=1)))
                    for name, ticket in tickets.items()]
            self.placed()
            self.chats(*runs, LOGS="working")
            self.ok("list", now=ago(minutes=1))
            self.assertEqual(self.told(0), [])
            self.live_github("beta", tickets["beta"], task(42, "in-review", "ops"))
            self.ok("list", now=ahead(minutes=1))       # the last reading, nine minutes before the next tick
            before = self.readings()
            self.chats(*runs, LOGS="blocked")
            self.assertTold(self.told(10), "beta#42", LOGS)
            self.assertEqual(self.readings(), before)

    def test_the_first_tick_is_quiet(self):
        self.live_github("alpha", task(21, "in-progress"))
        self.live_github("beta", task(42, "in-review", "ops"))
        run = self.session_run(21, when=ago(minutes=1))
        self.ended_run("alpha", 31, 2)
        there = {"LOGS": "blocked", "EXPORTS": "done"}
        self.chats(self.session_of(run, "blocked"), **there)
        self.ok("queue", "on")
        self.assertEqual(self.told(0), [])
        data = self.listing()
        self.assertEqual(len(data["needs_you"] + data["done"]), 5)

        self.chats(self.session_of(run), **there)
        self.assertEqual(self.told(6), [])
        # A new chat waits, and the run waits again after it has worked.
        self.chats(self.session_of(run, "blocked"), **there, CELLS="blocked")
        self.assertTold(self.told(12), "alpha#21", CELLS, without=("alpha#31", "beta#42", LOGS, EXPORTS))

    def test_a_silent_run_is_in_the_one_message(self):
        """On hold, alpha gets no new run for the ticket, so the ended one comes under Done, which is no second news."""
        for name, hold in (("its ticket starts again", False), ("its project is on hold", True)):
            with self.subTest(name):
                self.setUp()
                self.live_github("alpha", task(21, "in-progress"))
                self.placed()
                if hold:
                    self.ok("hold", "alpha")
                run = self.session_run(21)
                self.silence(run["id"])
                self.chats(self.session_of(run), project="beta", LOGS="working")
                self.assertEqual(self.told(0), [])
                self.chats(self.session_of(run), project="beta", LOGS="blocked")
                told = self.told(1)
                self.assertEqual(self.record(run)["outcome"], "error")
                self.assertEqual(self.launched(), [] if hold else ["alpha#21"])
                self.assertTold(told, "alpha#21", LOGS)
                self.chats(self.session_of(run, "stopped"), project="beta", LOGS="blocked")
                self.assertEqual(self.told(7), [])

    def test_off_sends_nothing(self):
        """What began to wait while the queue was off is there at its next first tick."""
        for name, switched_off in (("there is no queue", False), ("the queue is switched off", True)):
            with self.subTest(name):
                self.setUp()
                self.chats(LOGS="working")
                if switched_off:
                    self.ok("queue", "on")
                    self.assertEqual(self.told(0), [])
                    self.assertTrue(os.path.isfile(self.told_path()), "nothing is remembered")
                    self.ok("queue", "off")
                before = self.readings()
                self.chats(LOGS="blocked")
                self.assertEqual(self.told(6), [])
                self.assertEqual((os.path.exists(self.told_path()), self.readings()), (False, before))

                self.ok("queue", "on")
                self.assertEqual(self.told(12), [])
                self.chats(LOGS="blocked", EXPORTS="blocked")
                self.assertTold(self.told(18), EXPORTS, without=(LOGS,))

        with self.subTest("a dry run"):
            self.setUp()
            self.placed()
            self.chats(LOGS="working")
            self.assertEqual(self.told(0), [])
            self.chats(LOGS="blocked")
            self.assertEqual(self.told(6, "--dry-run"), [])
            self.assertTold(self.told(7), LOGS)

    # ----------------------------------------------------------- what else the definition of done says
    def test_three_names_then_how_many_more(self):
        self.placed()
        self.assertEqual(self.told(0), [])
        three = {"LOGS": "blocked", "EXPORTS": "blocked", "CELLS": "done"}
        self.chats(**three)
        told = self.told(6)
        self.assertEqual(len(told), 1, told)
        self.assertCountEqual(named(told[0], *TITLES), [LOGS, EXPORTS, CELLS])
        self.assertNotRegex(told[0], r"\bmore\b")

        # Five are new, and a question, which does not count.
        self.live_github("beta", asking(9))
        self.chats(**three, COLUMNS="blocked", DATES="done", SHEETS="blocked")
        for ticket in (31, 32):
            self.ended_run("alpha", ticket, 2)
        told = self.told(12)
        self.assertEqual(len(told), 1, told)
        found = named(told[0], *TITLES, "alpha#31", "alpha#32", "beta#9")
        self.assertEqual((len(found), set(found) & {LOGS, EXPORTS, CELLS, "beta#9"}), (3, set()), told)
        self.assertRegex(told[0], r"\b2 more\b")

    def test_a_run_that_ended_after_the_reading_waits(self):
        """A reading from before the run ended cannot say whether its ticket waits for the owner. Each row: what GitHub
        has since then, the minute of the next tick, and why that tick has no newer reading of alpha."""
        for name, after, minute, full, broken in (
                ("a question, the reading is used again", [asking(21)], 4.9, False, False),
                ("a parked ticket, the reading is used again", [parked(21)], 4.9, False, False),
                ("a question, both places are taken", [asking(21)], 10, True, False),
                ("a closed ticket, the reading is used again", [], 4.9, False, False),
                ("a closed ticket, alpha could not be read", [], 6, False, True)):
            with self.subTest(name):
                self.setUp()
                self.live_github("alpha", task(21, "in-progress"))
                self.live_github("beta", *(task(n, "in-progress") for n in (41, 42) if full))
                self.placed()
                run = self.session_run(21, when=ago(minutes=1))
                others = [self.session_of(self.run_of("beta", 41, ago(hours=1)))] if full else []
                self.chats(self.session_of(run), *others, LOGS="working")
                self.ok("list")
                self.assertEqual((self.told(0), self.readings()), ([], [1, 1]))

                self.run_of("alpha", 21, run["started_at"], ended_at=ahead(minutes=3), outcome="ok")
                if full:
                    others.append(self.session_of(self.run_of("beta", 42, ahead(minutes=3))))
                self.live_github("alpha", *after)
                if broken:
                    write(self.scenario_of("alpha"), json.dumps({"calls": [], "default": BROKEN}))
                # Other news does not wait with it.
                self.chats(*others, LOGS="working" if after else "blocked")
                told = self.told(minute)
                if after:
                    self.assertEqual(told, [])
                else:
                    self.assertTold(told, LOGS, without=("alpha#21",))
                if not broken:
                    self.assertEqual(self.readings(), [1, 1])

                self.live_github("alpha", *after)
                if full:
                    self.ok("list", now=ahead(minutes=minute + 5))
                told = self.told(minute + 6)
                if after:
                    self.assertEqual(told, [])
                else:
                    self.assertTold(told, "alpha#21", without=(LOGS,))
                    self.assertEqual(self.told(minute + 12), [])

    def test_the_pane_and_the_tick_share_a_reading(self):
        self.placed()
        self.tick()
        self.assertEqual(self.readings(), [1, 1])
        self.pane(3)
        self.assertEqual(self.readings(), [1, 1])
        self.live_github("alpha", ready(21))
        self.pane(6)
        self.assertEqual(self.readings(), [2, 2])
        self.tick(now=ahead(minutes=8))
        self.assertEqual(self.readings(), [2, 2])
        self.assertEqual(self.launched(), ["alpha#21"], "the pass does not know what the pane has read")
        self.tick(now=ahead(minutes=14))
        self.assertEqual(self.readings(), [3, 3])

    def test_what_could_not_be_read_is_not_new_later(self):
        self.live_github("alpha", task(42, "in-review", "ops"))
        self.placed()
        self.chats(LOGS="blocked")
        self.assertEqual(self.told(0), [])
        answers = self.frozen("alpha")
        write(self.scenario_of("alpha"), json.dumps({"calls": [], "default": BROKEN}))
        self.tool_env["FAKECLAUDE_FAIL"] = "agents"
        self.assertEqual(self.told(6), [])
        os.replace(answers, self.scenario_of("alpha"))
        del self.tool_env["FAKECLAUDE_FAIL"]
        self.assertEqual(self.told(12), [])
        self.chats(LOGS="blocked", EXPORTS="blocked")
        self.assertTold(self.told(18), EXPORTS, without=("alpha#42", LOGS))


if __name__ == "__main__":
    unittest.main()
