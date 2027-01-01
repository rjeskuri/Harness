"""Tests for what `harness-manager list` shows of the work itself (ticket #914): the runs and chats under Running, a
run that waits under Needs you, the runs of the last day under Done, and the tickets that nothing works on.

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_running.py

The fixtures are in manager_support.py. GitHub's part of the list is pinned in test_manager_list.py.
"""

from __future__ import annotations

import itertools
import os
import re
import sys
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from manager_support import (  # noqa: E402
    AT, NOW, OWNER, ManagerTest, ago, ahead, answered, asking, by_hand, chat, comment, control_characters, epic,
    failing_claude, ids, issue, numbers, parked, places, proposed, pull_request, ready, sections, setUpModule, squeezed,
    strings, task, tearDownModule)
from work_support import prompted, said  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

LATER = "2026-12-30T12:00:00Z"                      # after AT
RESET = r"(?<!\d)(10:00|0?5:00)(?!\d)"              # an hour after NOW, in UTC or on the test's clock in New York
A_STATE = r"\b(closed|open|in[- ]review|in[- ]progress)\b"


class ManagerRunning(ManagerTest):
    def test_running_shows_runs_and_chats_once(self):
        title, stages = "Split the importer", [("tests", "pass", ago(minutes=31)), ("code", "pass", ago(minutes=12))]
        self.github("alpha", [task(21, "in-progress", title=title)])
        self.ticket_record("alpha", 21, title, "in-progress", *stages)
        run = self.run_of("alpha", 21, ago(minutes=45))
        logs = chat("c0000001", "working", self.projects["alpha"], "Look at the logs", ago(minutes=50))
        self.sessions(logs, self.session_of(run))

        data = self.listing()
        self.assertEqual([(row["kind"], row["ticket"]) for row in data["running"]], [("run", 21), ("chat", None)])
        first, second = data["running"]
        self.assertHas(first, id="ticket:alpha#21", project="alpha", title=title, tool="claude",
                       started_at=ago(minutes=45), resets_at=None)
        self.assertIn("code", str(first["stage"]))
        self.assertHas(second, project="alpha", title="Look at the logs", tool="claude", stage=None,
                       started_at=ago(minutes=50), resets_at=None)
        self.assertEmpty(data, "needs_you", "next", "done", "forgotten")

        text = self.ok("list")
        line = self.assertLine(text, "Running", first, "alpha#21", "code passed 12 min ago")
        self.assertRegex(line, r"\b45 ?m")
        self.assertNotIn("tests", line)
        self.assertLine(text, "Running", second, "alpha")

        self.ticket_record("alpha", 21, title, "in-progress", *stages, ("review", "fail", ago(minutes=3)))
        line = self.assertLine(self.ok("list"), "Running", first, "review", "3 min ago")
        self.assertNotIn("passed", line)

        # The run's session hits a usage limit: `blocked`, as one that waits for the owner, but it goes on by itself.
        self.limited(run["bg_id"], ahead(hours=1))
        self.sessions(logs, self.session_of(run, "blocked"))
        data = self.listing()
        self.assertEqual(ids(data["running"]), [first["id"], second["id"]])
        self.assertHas(data["running"][0], number=first["number"], resets_at=ahead(hours=1))
        self.assertEmpty(data, "needs_you")
        self.assertRegex(self.assertLine(self.ok("list"), "Running", first), RESET)

    def test_a_limit_holds_until_its_reset(self):
        self.github("alpha", [task(21, "in-progress", title="Split the importer")])
        # A sweep has noted the limit in the run's record; the transcript is what says whether it still holds.
        run = self.run_of("alpha", 21, ago(hours=2), usage_limit={"at": ago(minutes=30), "until": ahead(hours=1)})
        self.sessions(chat("c0000001", "blocked", self.projects["alpha"]), self.session_of(run, "blocked"))
        for short in ("c0000001", run["bg_id"]):
            self.limited(short, ahead(hours=1))
        records = self.runs_snapshot()

        data = self.listing(now=ahead(minutes=59))
        self.assertEqual([(row["kind"], row["resets_at"]) for row in data["running"]],
                         [("run", ahead(hours=1)), ("chat", ahead(hours=1))])
        self.assertEmpty(data, "needs_you")
        text = self.ok("list", now=ahead(minutes=59))
        for row in data["running"]:
            self.assertRegex(self.assertLine(text, "Running", row), RESET)

        # After the reset both wait like any other session.
        both = [("run", "Split the importer"), ("chat", "Look at the logs")]
        data = self.listing(now=ahead(minutes=61))
        self.assertCountEqual([(row["kind"], row["title"]) for row in data["needs_you"]], both)
        self.assertEmpty(data, "running", "done", "forgotten")

        # Both went on before the reset and then asked something.
        for short in ("c0000001", run["bg_id"]):
            self.limited(short, ahead(hours=1), prompted("Go on.", ago(minutes=20).replace("Z", ".000Z")),
                         said("Shall I keep both files?", ago(minutes=19).replace("Z", ".000Z")))
        data = self.listing()
        self.assertCountEqual([(row["kind"], row["title"]) for row in data["needs_you"]], both)
        self.assertEmpty(data, "running", "done", "forgotten")

        # The list only reads: a dispatch's sweep is what writes a limit down.
        self.assertEqual(self.runs_snapshot(), records)
        self.assertFalse(os.path.exists(self.budgets_path()), "the list marked a budget")

    def test_a_waiting_run_is_one_item(self):
        title = "Split the importer"
        run = self.run_of("alpha", 21, ago(hours=2))
        self.github("alpha", [task(21, "in-progress", title=title), ready(22, blocked_by=[21])])
        for state, fields in (("blocked", {}), ("blocked", {"waitingFor": "permission prompt"}), ("waiting", {}),
                              ("idle", {}), ("needs-input", {})):
            with self.subTest(state=state, **fields):
                self.sessions(self.session_of(run, state, **fields))
                data = self.listing()
                self.assertEqual(ids(data["needs_you"]), ["ticket:alpha#21"])
                item = data["needs_you"][0]
                self.assertHas(item, kind="run", project="alpha", ticket=21, pr=None, title=title, frees=1)
                self.assertIn("open", item["suggestion"])
                self.assertEqual(item["command"], f"harness-manager watch {item['number']}")
                self.assertEmpty(data, "running", "next", "done", "forgotten")
        self.assertPrinted(data, self.ok("list"))

        # Whatever else is known of the ticket, it is one item: what the owner is asked comes before the run, and the
        # run before the ticket's place in Next.
        self.sessions(self.session_of(run, "blocked"))
        answered = [comment(OWNER, LATER, "ISO dates.")]
        pull = pull_request(50, "t/21-split", "manual-land")
        rows = [
            ("an open question", [asking(21)], [], {f"question:alpha#21:{AT}"}),
            ("a parking", [parked(21, 44)], [], {f"parked:alpha#21:{AT}"}),
            ("a pull request", [task(21, "in-review")], [pull], {"pr:alpha#50"}),
            ("an answered question", [asking(21, later=answered)], [], {"ticket:alpha#21"}),
            ("not marked as started yet", [ready(21)], [], {"ticket:alpha#21"}),
            ("an ops ticket in review", [issue(21, "ops", "status:in-review")], [],
             {"close:alpha#21", "ticket:alpha#21"}),
            ("an open question and a pull request", [asking(21)], [pull],
             {f"question:alpha#21:{AT}", "pr:alpha#50"}),
        ]
        for name, issues, prs, expected in rows:
            with self.subTest(name):
                self.github("alpha", issues, prs)
                data = self.listing()
                self.assertEqual(len(data["needs_you"]), 1, ids(data["needs_you"]))
                self.assertIn(data["needs_you"][0]["id"], expected)
                self.assertEmpty(data, "running", "next", "done", "forgotten")

    def test_done_covers_one_day(self):
        self.github("alpha", [task(32, "in-review", title="Read the rows"), task(35, "in-progress")])
        self.ended_run("alpha", 31, 23)
        self.ticket_record("alpha", 31, "Name\x07 the\x1b[31m columns", "in-review")
        self.ended_run("alpha", 32, 2, "error", driver="codex", venue="codex", bg_id=None)
        self.ended_run("alpha", 33, 25)
        self.ended_run("alpha", 34, 5, "error")         # and once more, two hours later
        self.ended_run("alpha", 34, 3)
        self.ended_run("alpha", 35, 9, "early")
        self.ended_run("beta", 41, 4)
        self.ticket_record("beta", 41, "Count the cells", "in-review")

        data = self.listing()
        self.assertEqual([(row["project"], row["ticket"]) for row in data["done"]],
                         [("alpha", 32), ("alpha", 34), ("beta", 41), ("alpha", 35), ("alpha", 31)])
        done = {row["ticket"]: row for row in data["done"]}
        self.assertHas(done[31], kind="run", title="Name the columns", tool="claude", started_at=ago(hours=24),
                       ended_at=ago(hours=23))
        self.assertHas(done[32], kind="run", title="Read the rows", tool="codex", ended_at=ago(hours=2))
        self.assertHas(done[34], started_at=ago(hours=4), ended_at=ago(hours=3))
        for n, outcome, states in ((31, "ok", {"closed"}), (32, "error", {"open", "in-review"}),
                                   (34, "ok", {"closed"}), (35, "early", {"open", "in-progress"}),
                                   (41, "ok", {"closed"})):
            with self.subTest(result=n):
                self.assertIn(outcome, done[n]["result"])
                named = {state.replace(" ", "-") for state in re.findall(A_STATE, done[n]["result"])}
                self.assertTrue(named and named <= states, done[n]["result"])
        self.assertEmpty(data, "needs_you", "running", "next", "forgotten")
        text = self.ok("list")
        for n in (31, 32, 41):
            self.assertLine(text, "Done", done[n], f"#{n}", squeezed(done[n]["result"]))
        self.assertEqual(control_characters(text), ["\n"])

        # What cannot be read on GitHub is not guessed; what this machine knows is still there.
        running = self.run_of("beta", 42, ago(hours=1))
        self.sessions(self.session_of(running))
        self.github("beta", [task(41, "in-review")], fails="issues")
        data = self.listing()
        self.assertEqual([row["project"] for row in data["unread"]], ["beta"])
        self.assertEqual(ids(data["running"]), ["ticket:beta#42"])
        row = next(row for row in data["done"] if row["project"] == "beta")
        self.assertHas(row, ticket=41, title="Count the cells")
        self.assertIn("ok", row["result"])
        self.assertNotRegex(row["result"], A_STATE)
        self.assertNotRegex(self.assertLine(self.ok("list"), "Done", row), A_STATE)

    def test_done_shows_ten_and_the_count_of_the_rest(self):
        self.github("beta", [task(n, "in-review") for n in (102, 104)])
        expected = []
        for hours, n in enumerate((105, 101, 112, 104, 109, 102, 111, 107, 103, 110, 106, 108), start=1):
            name = "beta" if n % 2 == 0 else "alpha"
            self.ended_run(name, n, hours)
            self.ticket_record(name, n, f"Import step {n}", "in-review")
            expected.append(f"Import step {n}")
        data = self.listing()
        self.assertEqual([row["title"] for row in data["done"]], expected)
        text = self.ok("list")
        for row in data["done"][:10]:
            self.assertLine(text, "Done", row)
        self.assertEqual(re.findall(r"Import step \d+", text), expected[:10])
        self.assertEqual(re.findall(r"\d+ more\b", text), ["2 more"])

    def test_a_ticket_is_listed_once(self):
        self.github("alpha", [parked(21, 44), asking(22), task(23, "in-progress"), ready(24)])
        self.github("beta", [task(21, "in-review")])
        for name, n in (("alpha", 21), ("alpha", 22), ("alpha", 23), ("beta", 21)):
            self.ended_run(name, n, 1)
        second = self.run_of("alpha", 23, ago(minutes=10), bg_id="b0000123")
        self.sessions(self.session_of(second))
        data = self.listing()
        self.assertEqual({f"{name}#{n}": places(data, name, n)
                          for name, n in (("alpha", 21), ("alpha", 22), ("alpha", 23), ("beta", 21))},
                         {"alpha#21": ["needs_you"], "alpha#22": ["needs_you"], "alpha#23": ["running"],
                          "beta#21": ["done"]})
        self.assertHas(data["running"][0], started_at=ago(minutes=10))
        self.assertEqual(list(sections(self.ok("list"))), ["Needs you", "Running", "Next", "Done"])

        # The session still works while its ticket already asks for the owner.
        pull = pull_request(50, "t/23-split", "manual-land")
        for name, issues, prs in (("a question", [asking(23)], []), ("a parking", [parked(23, 44)], []),
                                  ("a pull request", [task(23, "in-review")], [pull])):
            with self.subTest(name):
                self.github("alpha", issues, prs)
                self.assertEqual(len(places(self.listing(), "alpha", 23)), 1)

    def test_forgotten_tickets_are_one_line(self):
        self.github("alpha", [task(5, "in-progress"), task(6, "in-progress")])
        for hours in (26, 50, 74):
            self.ended_run("alpha", 6, hours, "error")

        def forgotten():
            """(what the JSON has, the one line of the text about #5 and #6)."""
            data, text = self.listing(), self.ok("list")
            lines = [line for line in map(squeezed, text.splitlines())
                     if re.search(r"#5\b", line) and re.search(r"#6\b", line)]
            self.assertEqual(len(lines), 1, text)
            self.assertRegex(lines[0], rf"(?<![\d#]){len(data['forgotten'])}\b")
            commands = re.findall(r"/harness:work (\d+)", lines[0])
            self.assertEqual(commands, [str(row["ticket"]) for row in data["forgotten"] if row["tries_used"]])
            return data, lines[0]

        data, _ = forgotten()
        self.assertEqual(data["forgotten"], [{"project": "alpha", "ticket": 5, "tries_used": False},
                                             {"project": "alpha", "ticket": 6, "tries_used": True}])
        self.assertEmpty(data, "needs_you", "running", "next", "done")

        # In review counts too, and each project has tries of its own. A try that hit a usage limit does not count, nor
        # one of more than a week ago. A ticket that is shown elsewhere is not forgotten, and an epic is no ticket.
        self.github("alpha", [
            task(5, "in-progress"), task(6, "in-progress"), task(7, "in-review"), task(8, "in-progress"),
            task(9, "in-progress"), task(10, "in-progress"), task(11, "in-progress"), ready(13), proposed(14),
            issue(31, "ops", "status:in-review"), task(41, "in-review", "manual-land"),
            epic(30, 3, 1, status="in-progress"),
        ], [pull_request(50, "t/41-columns")])
        self.github("beta", [task(6, "in-progress")])
        for hours, outcome in ((27, "error"), (51, "error"), (75, "usage-limit")):
            self.ended_run("alpha", 8, hours, outcome)
        for hours in (28, 52, 8 * 24):
            self.ended_run("alpha", 9, hours, "error")
        self.sessions(self.session_of(self.run_of("alpha", 10, ago(hours=1))))
        for hours in (2, 53, 77):
            self.ended_run("alpha", 11, hours, "error")
        data, line = forgotten()
        self.assertCountEqual([(row["project"], row["ticket"], row["tries_used"]) for row in data["forgotten"]], [
            ("alpha", 5, False), ("alpha", 6, True), ("alpha", 7, False), ("alpha", 8, False), ("alpha", 9, False),
            ("beta", 6, False)])
        self.assertEqual([n for n in range(5, 10) if not re.search(rf"#{n}\b", line)], [])
        self.assertIn("beta", line)

    def test_no_answer_from_claude_keeps_the_list(self):
        self.github("alpha", [asking(7), ready(22), task(23, "in-progress")])
        self.github("beta", [parked(12, 44), task(41, "in-review")])
        self.ended_run("beta", 41, 3)
        calm = self.ok("list").splitlines()
        before = self.listing()

        def broken(claude, answer):
            self.claude, self.claude_answer = claude, answer

        for name, *how in (("it fails", failing_claude(), "[]"), ("no JSON", None, "Error: no supervisor\n"),
                           ("not installed", os.path.join(self.tmp, "nothing", "claude"), "[]")):
            with self.subTest(name):
                broken(*how)
                new = [line for line in self.ok("list").splitlines() if line not in calm]
                self.assertEqual(len([line for line in new if "claude" in line.lower()]), 1, new)
                data = self.listing()
                for key in ("needs_you", "next", "done", "forgotten"):
                    self.assertEqual(data[key], before[key])

        # Nobody knows now whether #23's session still runs, so its run counts as live, as for a dispatch. A Codex run
        # needs no answer from Claude.
        self.run_of("alpha", 23, ago(hours=1))
        self.run_of("alpha", 24, ago(minutes=1), driver="codex", venue="codex", pid=os.getpid(), bg_id=None)
        data = self.listing()
        self.assertCountEqual(ids(data["running"]), ["ticket:alpha#23", "ticket:alpha#24"])
        self.assertEmpty(data, "forgotten")
        broken(None, "[]")
        self.assertEqual(ids(self.listing()["running"]), ["ticket:alpha#24"])

    def test_each_run_is_under_its_tool(self):
        titles = {21: "Split the importer", 22: "Read the rows", 23: "Name the columns", 5: "Count the cells",
                  6: "Sort the sheets"}
        self.github("alpha", [task(n, "in-progress", title=titles[n]) for n in (21, 22, 23)])
        self.github("beta", [task(n, "in-progress", title=titles[n]) for n in (5, 6)])
        # Started a minute before NOW: a process that is much younger than its run is another program with that pid.
        start, alive = ago(minutes=1), {"pid": os.getpid(), "bg_id": None}
        first = self.run_of("alpha", 21, ago(hours=1))
        self.run_of("alpha", 22, start, driver="codex", venue="codex", **alive)
        self.run_of("alpha", 23, start, driver="codex", venue="codex", pid=self.dead_pid(), bg_id=None)
        self.run_of("beta", 5, start, driver="gemini", venue="gemini", **alive)
        self.run_of("beta", 6, start, venue="headless", **alive)
        self.sessions(self.session_of(first), chat("c0000001", "working", self.projects["beta"], "Look at the logs"))

        data = self.listing()
        tools = {row["title"]: row["tool"] for row in data["running"]}
        self.assertEqual(tools, {titles[21]: "claude", titles[6]: "claude", "Look at the logs": "claude",
                                 titles[22]: "codex", titles[5]: "gemini"})
        self.assertEqual(len(places(data, "alpha", 23)), 1, "an ended run whose record is still open is lost")

        # In the text a line is under the tool that was named last, by a heading or by the line itself.
        shown, tool = [], None
        for line in sections(self.ok("list"))["Running"]:
            tool = (re.findall(r"\b(claude|codex|gemini)\b", line.lower()) or [tool])[-1]
            shown += [(tool, title) for title in tools if title in line]
        self.assertCountEqual(shown, [(tool, title) for title, tool in tools.items()])
        self.assertEqual([tool for tool, _ in itertools.groupby(tool for tool, _ in shown)],
                         ["claude", "codex", "gemini"])

    def test_lists_only_background_chats_that_work(self):
        alpha, beta = self.projects["alpha"], self.projects["beta"]
        waiting, ended = ("blocked", "waiting", "idle", "needs-input"), ("done", "stopped", "failed")
        for i in range(len(waiting), len(waiting + ended)):
            self.transcript(f"c000001{i}", *answered("1", ago(hours=25), "It is over."))
        self.sessions(
            chat("c0000001", "working", alpha, "Look\x07 at\x1b[31m the\x9b logs"),
            chat("c0000002", "working", beta, "Sort the papers"),
            chat("c0000003", "working", os.path.join(beta, ".claude", "worktrees", "papers"), "Sort the papers"),
            chat("c0000004", "working", alpha + "-notes", "Write the notes"),
            *(chat(f"c000001{i}", state, alpha, f"Quiet {state}", ago(hours=30))
              for i, state in enumerate(waiting + ended)),
            *(by_hand(alpha, f"Quiet {status} terminal", status) for status in ("busy", "idle", "waiting")))
        data = self.listing()
        shown = {name: [row["title"] for row in data["running"] if row["project"] == name] for name in self.projects}
        self.assertEqual(shown, {"alpha": ["Look at the logs"], "beta": ["Sort the papers"] * 2})
        self.assertEqual({row["kind"] for row in data["running"]}, {"chat"})
        self.assertCountEqual([row["title"] for row in data["needs_you"]], [f"Quiet {state}" for state in waiting])
        self.assertEmpty(data, "next", "done", "forgotten")
        self.assertEqual([part for part in strings(data) if "terminal" in part], [])
        self.assertEqual(control_characters("".join(strings(data))), [])
        text = self.ok("list")
        self.assertNotIn("Quiet", "\n".join(sections(text)["Running"]))
        self.assertNotIn("terminal", text)
        self.assertEqual(control_characters(text), ["\n"])

        # A chat keeps its number while others come and go.
        kept = next(row for row in data["running"] if row["project"] == "alpha")
        self.sessions(chat("c0000009", "working", alpha, "Read the mail", ago(hours=3)),
                      chat("c0000001", "working", alpha, "Look at the logs"))
        found = {row["title"]: row["number"] for row in self.listing()["running"]}
        self.assertEqual(found["Look at the logs"], kept["number"])
        self.assertNotIn(found["Read the mail"], numbers(data).values())

    def test_a_project_on_hold_counts_its_working_chats(self):
        alpha, beta = self.projects["alpha"], self.projects["beta"]
        self.github("beta", [task(5, "in-progress", title="Count the cells"), task(6, "in-progress"), ready(8),
                             ready(9)])
        works, waits = self.run_of("beta", 5, ago(hours=1)), self.run_of("beta", 6, ago(hours=1))
        self.sessions(
            self.session_of(works), self.session_of(waits, "blocked"), chat("c0000001", "working", alpha),
            chat("c0000002", "working", beta, "Sort the papers"), chat("c0000003", "blocked", beta, "Keep both files"),
            chat("c0000004", "done", beta, "Name the files"), by_hand(beta, "Type along", "busy"))
        before = numbers(self.listing())
        self.assertIn("ticket:beta#6", before)

        self.ok("hold", "beta")
        data = self.listing()
        rows = {row["title"]: row for row in data["running"]}
        self.assertLessEqual({"Count the cells", "Look at the logs"}, set(rows))
        self.assertHas(rows["Count the cells"], id="ticket:beta#5", number=before["ticket:beta#5"])
        self.assertEmpty(data, "needs_you", "next")
        self.assertEqual([(row["project"], row["tickets"]) for row in data["on_hold"]], [("beta", 2)])
        text = self.ok("list")
        self.assertLine(text, "Running", rows["Count the cells"], "beta#5")
        lines = [line for line in text.splitlines() if line.startswith("On hold: ")]
        self.assertEqual(len(lines), 1, text)
        self.assertTrue(lines[0].startswith("On hold: beta, 2 tickets"), lines[0])
        # The one that works and the one that waits, as one count or as two.
        counts = [int(count) for count in re.findall(r"\b(\d+) (?:[a-z]+ )?chats?\b", lines[0])]
        self.assertEqual(sum(counts), 2, lines[0])
        for name in ("Sort the papers", "Keep both files", "Name the files", "Type along"):
            self.assertNotIn(name, text)

        self.ok("release", "beta")
        self.assertEqual(numbers(self.listing()), before)

    def test_a_ticket_keeps_its_number_when_it_starts(self):
        """From Next to Running, while it waits and when it works again, also under a new name of the project."""
        self.github("alpha", [asking(7), ready(21), ready(22)])
        before = numbers(self.listing())
        ticket = before["ticket:alpha#21"]

        # The session has started; its ticket is still marked as approved, or as a question that was answered.
        run = self.run_of("alpha", 21, NOW)
        self.sessions(self.session_of(run))
        for marked in (ready(21), asking(21, later=[comment(OWNER, LATER, "ISO dates.")])):
            self.github("alpha", [asking(7), marked, ready(22)])
            data = self.listing()
            self.assertEqual((ids(data["running"]), ids(data["next"])), (["ticket:alpha#21"], ["ticket:alpha#22"]))
            self.assertEqual(numbers(data), before)

        self.github("alpha", [asking(8), task(21, "in-progress"), ready(22)])
        self.sessions(self.session_of(run, "blocked"))
        data = self.listing()
        self.assertCountEqual([(row["kind"], row["ticket"]) for row in data["needs_you"]],
                              [("question", 8), ("run", 21)])
        found = numbers(data)
        self.assertEqual(found["ticket:alpha#21"], ticket)
        self.assertNotIn(found[f"question:alpha#8:{AT}"], before.values())

        self.rename("alpha", "ledger")
        for state, key in (("blocked", "needs_you"), ("working", "running")):
            self.sessions(self.session_of(run, state))
            data = self.listing()
            self.assertEqual((places(data, "ledger", 21), numbers(data)["ticket:ledger#21"]), ([key], ticket))


if __name__ == "__main__":
    unittest.main()
