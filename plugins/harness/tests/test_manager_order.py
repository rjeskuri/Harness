"""Tests for the owner's order (ticket #919): `harness-manager move` and `drop` put the tickets and the stored tasks of
all projects in one order, which Next shows, and `harness-manager queue` is the switch of the queue.

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_order.py

The fixtures are in manager_support.py. `order` is what Next shows: a ticket as `alpha#21`, a stored task by its words.
`queue` is the queue file, and `placed` writes it with these lines. Without the file, Next has alpha's tickets before
those of beta.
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
from manager_support import (  # noqa: E402
    DARK, PLANNER, SORT, TasksTest, ago, chat, plan, ready, sections, setUpModule, squeezed, task, tearDownModule)
from work_support import read_text, write  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]


def name_of(row):
    return f"{row['project']}#{row['ticket']}" if row["ticket"] else row["title"]


def switch(text):
    """The first `on` or `off` in the text."""
    return re.search(r"(?i)\b(on|off)\b", text)[1].lower()


class ManagerOrder(TasksTest):
    machine_max = "1"

    def setUp(self):
        super().setUp()
        self.queue_path = os.path.join(self.state, "queue.json")
        self.live_github("alpha", ready(21), ready(22))
        self.live_github("beta", ready(9))

    def order(self):
        return [name_of(row) for row in self.listing()["next"]]

    def number(self, name):
        """The number of a row of Next, as he types it."""
        return next(str(row["number"]) for row in self.listing()["next"] if name_of(row) == name)

    def queue(self):
        return self.read_json(self.queue_path)

    def placed(self, *lines, on=False):
        write(self.queue_path, json.dumps({"version": 1, "on": on, "lines": list(lines)}))

    def assertSwitch(self, state):
        """`queue`, the text of the list and its JSON all say that the queue is `state`."""
        self.assertEqual(switch(self.ok("queue")), state)
        self.assertIs(self.listing()["queue_on"], state == "on")
        text = self.ok("list")
        self.assertEqual([found.lower() for found in re.findall(r"(?i)\bqueue\b.*?\b(on|off)\b", text)], [state], text)

    # ----------------------------------------------------------- the tests that the ticket names
    def test_next_shows_his_order(self):
        self.assertEqual(self.order(), ["alpha#21", "alpha#22", "beta#9"])
        self.ok("move", "beta#9", "first")
        self.ok("move", "alpha#22", "after", "beta#9")
        self.assertEqual(self.order(), ["beta#9", "alpha#22", "alpha#21"])
        shown = re.findall(r"\bTicket (\d+)\b", "\n".join(sections(self.ok("list"))["Next"]))
        self.assertEqual(shown, ["9", "22", "21"])

        self.sessions(chat("c0000072", "working", self.projects["alpha"]))
        working = str(self.listing()["running"][0]["number"])
        before = read_text(self.queue_path)
        for args in (("move", "alpha#99", "first"), ("move", "gamma#9", "last"), ("move", "99", "first"),
                     ("move", "alpha#21", "before", "beta#22"), ("move", "alpha#21", "after", "99"),
                     ("move", working, "first"), ("drop", "alpha#99"), ("drop", "99")):
            with self.subTest(" ".join(args)):
                p = self.manager(*args)
                line = (p.stdout + p.stderr).strip()
                self.assertEqual((p.returncode, len(line.splitlines())), (1, 1), line)
                self.assertEqual(read_text(self.queue_path), before)

        self.assertRegex(self.ok("drop", "beta#9"), r"(?i)\bstill\b.*\bapproved\b|\bapproved\b.*\bstill\b")
        self.assertEqual(self.order(), ["alpha#22", "alpha#21", "beta#9"])
        self.ok("drop", self.number("alpha#22"))
        self.assertEqual(self.order(), ["alpha#21", "alpha#22", "beta#9"])
        self.assertEqual((self.statuses("alpha"), self.statuses("beta")), ({21: "ready", 22: "ready"}, {9: "ready"}))

    def test_tasks_and_plans_have_a_line(self):
        with self.subTest("what he never placed"):
            self.live_github("alpha", ready(21), ready(22, "priority:high"))
            self.ok("move", "beta#9", "first")
            self.store("b", "waiting", ago(minutes=20), SORT, project="beta")
            self.store("a", "waiting", ago(minutes=40), DARK)
            self.assertEqual(self.order(), ["beta#9", DARK, SORT, "alpha#22", "alpha#21"])
            self.ok("move", self.number(SORT), "before", "beta#9")
            self.assertEqual(self.order(), [SORT, "beta#9", DARK, "alpha#22", "alpha#21"])

            self.ok("drop", self.number(SORT))
            self.assertEqual([each["words"] for each in self.tasks()], [DARK])
            self.assertNotIn("task:b", self.queue()["lines"])
            self.assertEqual(self.order(), ["beta#9", DARK, "alpha#22", "alpha#21"])

        # His task stands between two tickets. Its chat plans it, and then its tickets stand there. alpha #43 would be
        # before them, and beta #9 behind them, if the plan had lost the place. The one worker's place is taken, so
        # that no ticket of the plan starts.
        for approval, count in (("by code", 3), ("by the owner", 4)):
            with self.subTest(f"a plan approved {approval}"):
                self.setUp()
                self.live_github("alpha", ready(43, "priority:high"), new=50)
                self.live_github("beta", ready(9), task(41, "in-progress"), new=60)
                run = self.session_of(self.run_of("beta", 41, ago(hours=1)))
                self.sessions(run)
                self.store("a", "waiting", ago(minutes=40), DARK)
                self.ok("move", "beta#9", "first")
                self.ok("move", self.number(DARK), "after", "beta#9")
                self.ok("move", "alpha#43", "last")
                self.assertEqual(self.order(), ["beta#9", DARK, "alpha#43"])

                self.planning()
                self.sessions(run, chat(PLANNER, "working", self.projects["alpha"]))
                self.assertEqual(self.order(), ["beta#9", "alpha#43"], "the task is being planned")
                self.apply(plan(count))
                if approval == "by the owner":
                    self.assertEqual(self.order(), ["beta#9", "alpha#43"], "the plan waits for him")
                    self.assertEqual(self.run_board("promote", "50").returncode, 0)
                order = self.order()
                self.assertEqual((order[0], order[-1]), ("beta#9", "alpha#43"), order)
                self.assertCountEqual(order[1:-1], [f"alpha#{n}" for n in range(51, 50 + count)])

                # The last ticket of the plan waited for the first one.
                self.assertEqual(self.run_board("close", "51").returncode, 0)
                order = self.order()
                self.assertEqual((order[0], order[-1]), ("beta#9", "alpha#43"), order)
                self.assertCountEqual(order[1:-1], [f"alpha#{n}" for n in range(52, 51 + count)])

    def test_the_switch(self):
        self.store("a", "waiting", ago(minutes=20), DARK)
        self.assertSwitch("off")
        self.ok("move", "beta#9", "first")
        self.assertSwitch("off")
        self.assertNotRegex(self.ok("queue", "on"), r"(?i)#940|\byet\b", "the watchdog reads the switch now")
        self.assertSwitch("on")
        self.assertEqual(self.order(), ["beta#9", DARK, "alpha#21", "alpha#22"])
        self.ok("move", "alpha#22", "first")
        self.assertSwitch("on")
        self.assertEqual((self.started(), self.statuses("beta")), ([], {9: "ready"}), "the switch itself starts nothing")
        self.ok("queue", "off")
        self.assertSwitch("off")
        self.assertEqual(self.order(), ["alpha#22", "beta#9", DARK, "alpha#21"])

        # Another call has the lock and moves a ticket: the switch waits for it and keeps what it wrote.
        lock = self.hold_lock()
        call = self.start("queue", "on")
        with self.assertRaises(subprocess.TimeoutExpired, msg="the call did not wait for the lock"):
            call.communicate(timeout=1)
        self.placed("alpha#21")
        lock.close()
        _, err = call.communicate(timeout=60)
        self.assertEqual(call.returncode, 0, err)
        self.assertEqual(self.queue(), {"version": 1, "on": True, "lines": ["alpha#21"]})

    # ----------------------------------------------------------- what else the definition of done says
    def test_a_move_puts_the_item_where_he_says(self):
        for name, args, expected in (
                ("last", ("beta#9", "last"), ["alpha#22", "alpha#21", "beta#9"]),
                ("before", ("alpha#21", "before", "alpha#22"), ["beta#9", "alpha#21", "alpha#22"]),
                ("after", ("beta#9", "after", "alpha#22"), ["alpha#22", "beta#9", "alpha#21"])):
            with self.subTest(name):
                self.placed("beta#9", "alpha#22", "alpha#21")
                numbers = [self.number(arg) if "#" in arg else arg for arg in args]
                self.ok("move", *args)
                self.assertEqual(self.order(), expected)
                self.placed("beta#9", "alpha#22", "alpha#21")
                self.ok("move", *numbers)
                self.assertEqual(self.order(), expected, "by their numbers")

        # Nothing has a place yet: what the move names still stands where he said.
        for args, neighbours in ((("beta#9", "before", "alpha#22"), ["beta#9", "alpha#22"]),
                                 (("alpha#21", "after", "beta#9"), ["beta#9", "alpha#21"])):
            with self.subTest(" ".join(args)):
                self.placed()
                self.ok("move", *args)
                order = self.order()
                at = order.index(neighbours[0])
                self.assertEqual(order[at:at + 2], neighbours, order)
        with self.subTest("the first of Next becomes the last"):
            self.placed()
            self.ok("move", "alpha#21", "last")
            self.assertEqual(self.order(), ["alpha#22", "beta#9", "alpha#21"])

        with self.subTest("it prints the first five lines"):
            self.live_github("alpha", *map(ready, (21, 22, 23, 24)))
            self.live_github("beta", ready(31), ready(32))
            self.store("a", "waiting", ago(minutes=20), DARK)
            self.placed("beta#31", "task:a", "alpha#21", "alpha#22")
            out = self.ok("move", "alpha#24", "after", "beta#31")
            order = self.order()
            self.assertEqual(order, ["beta#31", "alpha#24", DARK, "alpha#21", "alpha#22", "alpha#23", "beta#32"])
            shown = [name for line in map(squeezed, out.splitlines()) for name in order if name in line]
            self.assertIn(order[:5], [shown[i:i + 5] for i in range(len(shown))], out)
            self.assertEqual([name for name in shown if name in order[5:]], [], out)

    def test_only_a_closed_ticket_loses_its_line(self):
        self.store("a", "waiting", ago(minutes=20), DARK)
        self.github("alpha", [ready(21), ready(22)])
        self.github("beta", [ready(9)])
        self.placed("beta#9", "task:a", "alpha#22")
        self.assertEqual(self.order(), ["beta#9", DARK, "alpha#22", "alpha#21"])

        # beta cannot be read, and alpha #22 may not run now: neither is in Next, and both keep their places.
        self.github("beta", [ready(9)], fails="issues")
        self.github("alpha", [ready(21), task(22, "in-progress")])
        self.assertEqual(self.order(), [DARK, "alpha#21"])
        self.ok("move", "alpha#21", "first")
        self.assertEqual(self.order(), ["alpha#21", DARK])
        self.github("beta", [ready(9)])
        self.github("alpha", [ready(21), ready(22)])
        self.assertEqual(self.order(), ["alpha#21", "beta#9", DARK, "alpha#22"])

        self.github("beta", closed=[ready(9)])
        self.assertEqual(self.order(), ["alpha#21", DARK, "alpha#22"])
        self.ok("move", "alpha#22", "first")
        self.assertEqual(self.queue()["lines"], ["alpha#22", "alpha#21", "task:a"])
        self.github("beta", [ready(9)])
        self.assertEqual(self.order(), ["alpha#22", "alpha#21", DARK, "beta#9"], "it was opened again")

    def test_a_damaged_queue_file_counts_as_missing(self):
        for name, text in (("cut off", '{"version": 1, "on": true, "lines": ["beta#9", "al'),
                           ("no object", '["beta#9"]'),
                           ("other types", '{"version": 1, "on": "off", "lines": 5}')):
            with self.subTest(name):
                write(self.queue_path, text)
                self.assertSwitch("off")
                self.assertEqual(self.order(), ["alpha#21", "alpha#22", "beta#9"])
                self.ok("move", "beta#9", "first")
                self.assertEqual(self.order(), ["beta#9", "alpha#21", "alpha#22"])
                self.assertEqual(self.queue(), {"version": 1, "on": False, "lines": ["beta#9"]})


if __name__ == "__main__":
    unittest.main()
