"""Tests for the background chats in harness-manager (ticket #926): one that waits is under Needs you, one that ended is
under Done, and `show N` prints the full text behind a number. A project whose data may not go to the tool that runs
the command stays out of both.

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_waiting.py

The fixtures are in manager_support.py. The chats that work, those on a usage limit and those of a project on hold are
pinned in test_manager_running.py.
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
import fakegh  # noqa: E402
from manager_support import (  # noqa: E402
    EVIDENCE, OWNER, STRANGER, ManagerTest, ago, ahead, answered, asking, by_hand, chat, comment,
    control_characters, failing_claude, git_fails, issue, moment, numbered, numbers, parked, question, ready,
    setUpModule, squeezed, strings, task, tearDownModule, tool_result)
from work_support import prompted, write  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

KEEP = "Shall I keep both files?"
LARGE = 100 * 1024      # three such tool results are more than the end of a transcript that harness-work reads
LONG = "The second one is older, and " + "it has the same columns as the first one, " * 6 + "so it can go."


class ManagerWaiting(ManagerTest):
    def only(self, data, key):
        """The one numbered row of a `list --json`, which must be under `key`."""
        self.assertEqual([where for where in ("needs_you", "running", "next", "done") for _ in data[where]], [key])
        return data[key][0]

    def test_a_waiting_chat_needs_the_owner(self):
        alpha = self.projects["alpha"]
        earlier = [prompted("Look at the logs.", moment(ago(minutes=50))),
                   *answered("1", ago(minutes=40), "I found two files.")]
        self.transcript("c0000001", *earlier, *answered("2", ago(minutes=30), KEEP))
        for state in ("blocked", "waiting", "idle", "needs-input"):
            with self.subTest(state=state):
                self.sessions(chat("c0000001", state, alpha))
                item = self.only(self.listing(), "needs_you")
                self.assertHas(item, kind="chat", project="alpha", ticket=None, title="Look at the logs")
                self.assertIn(KEEP, item["what"])
        data = self.listing()
        lines = self.assertPrinted(data, self.ok("list"))[self.only(data, "needs_you")["id"]]
        self.assertIn(KEEP, " ".join(lines))

        self.sessions(chat("c0000001", "working", alpha))
        self.assertHas(self.only(self.listing(), "running"), kind="chat", title="Look at the logs")

        # At a permission prompt the last answer is not what the chat asks.
        self.sessions(chat("c0000001", "blocked", alpha, waitingFor="permission prompt"))
        data, text = self.listing(), self.ok("list")
        item = self.only(data, "needs_you")
        self.assertHas(item, kind="chat", project="alpha", title="Look at the logs")
        self.assertIn("permission", item["what"])
        self.assertIn("open", item["suggestion"])
        self.assertEqual(item["command"], f"harness-manager watch {item['number']}")
        self.assertNotIn(KEEP, " ".join(strings(item)) + text)
        self.assertPrinted(data, text)

        # A longer question is its first line; a chat in a worktree, in no project and without a transcript waits too.
        beta = os.path.join(self.projects["beta"], ".claude", "worktrees", "papers")
        self.transcript("c0000002", *answered("1", ago(minutes=20), f"{KEEP}\n\n{LONG}"))
        self.sessions(chat("c0000002", "blocked", beta, "Sort the papers"),
                      chat("c0000003", "blocked", self.elsewhere, "Read the mail"),
                      by_hand(alpha, "Type along", "waiting"))
        data, text = self.listing(), self.ok("list")
        self.assertCountEqual([(row["kind"], row["project"], row["title"]) for row in numbered(data)],
                              [("chat", "beta", "Sort the papers"), ("chat", None, "Read the mail")])
        self.assertEqual(len(data["needs_you"]), 2)
        papers = next(row for row in data["needs_you"] if row["project"] == "beta")
        self.assertIn(KEEP, papers["what"])
        self.assertNotIn("older", papers["what"])
        self.assertPrinted(data, text)

    def test_a_chat_that_waits_again_is_a_new_item(self):
        alpha, entries, seen = self.projects["alpha"], [], {}

        def waits(*more, state="blocked"):
            """(the id, the number) of the chat once its transcript goes on with `more`."""
            entries.extend(more)
            self.transcript("c0000001", *entries)
            self.sessions(chat("c0000001", state, alpha))
            row = self.only(self.listing(), "needs_you" if state == "blocked" else "running")
            self.assertIn("c0000001", row["id"])
            return row["id"], row["number"]

        first = waits(*answered("1", ago(minutes=40), KEEP))
        seen.update([first])
        # What the transcript gets without a new answer does not make it a new question.
        for name, more in (("the end of the turn", {"type": "system", "subtype": "away_summary", "isSidechain": False,
                                                    "timestamp": moment(ago(minutes=39))}),
                           ("a subagent's answer", *answered("s", ago(minutes=38), "Counted.", sidechain=True))):
            with self.subTest(name):
                self.assertEqual(waits(more), first)

        seen.update([waits(prompted("Keep both.", moment(ago(minutes=30))), state="working")])
        for name, when, text in (("another question", 20, "Shall I name them by date?"),
                                 ("the same question as before", 10, KEEP)):
            with self.subTest(name):
                again, number = waits(*answered(name, ago(minutes=when), text))
                self.assertNotIn(again, seen)
                self.assertNotIn(number, seen.values())
                self.assertEqual(waits(), (again, number))
                seen[again] = number

    def test_ended_chats_are_done(self):
        alpha = self.projects["alpha"]
        self.ended_run("beta", 41, 10)
        self.ticket_record("beta", 41, "Count the cells", "in-review")
        run = self.ended_run("alpha", 42, 12)
        self.ticket_record("alpha", 42, "Split the importer", "in-review")
        self.transcript(run["bg_id"], *answered("1", ago(hours=12), "The run is over."))

        def ended(short, hours, text, *later):
            self.transcript(short, *answered("1", ago(hours=hours + 1), "I start with the first file."),
                            *answered("2", ago(hours=hours), text), *later)

        ended("c0000001", 23, f"Both files are sorted.\n\n{LONG}")
        ended("c0000002", 25, "The mail is read.")
        ended("c0000003", 2, "The notes are written.")
        # The last answer is old, but the chat went on without a word: its end is that of its last entry.
        ended("c0000004", 26, "I count the words now.", *answered("3", ago(hours=6), None),
              *(tool_result(ago(hours=5), LARGE) for _ in range(3)))
        self.sessions(chat("c0000001", "done", alpha, "Sort the files", ago(hours=30)),
                      chat("c0000002", "done", alpha, "Read the mail", ago(hours=30)),
                      chat("c0000003", "failed", self.elsewhere, "Write the notes", ago(hours=30)),
                      chat("c0000004", "stopped", alpha, "Count the words", ago(hours=30)),
                      self.session_of(run, "done"))
        data, text = self.listing(), self.ok("list")
        self.assertEqual([(row["kind"], row["project"], row["title"]) for row in data["done"]],
                         [("chat", None, "Write the notes"), ("chat", "alpha", "Count the words"),
                          ("run", "beta", "Count the cells"), ("run", "alpha", "Split the importer"),
                          ("chat", "alpha", "Sort the files")])
        self.assertEmpty(data, "needs_you", "running", "next", "forgotten")
        self.assertNotIn("Read the mail", text)
        rows = {row["title"]: row for row in data["done"]}
        for title, hours, result in (("Sort the files", 23, "Both files are sorted."),
                                     ("Write the notes", 2, "The notes are written."),
                                     ("Count the words", 5, "I count the words now.")):
            with self.subTest(title):
                self.assertHas(rows[title], ticket=None, tool="claude", ended_at=ago(hours=hours), result=result)
                self.assertLine(text, "Done", rows[title], result)

    def test_control_characters_are_removed_from_a_chats_text(self):
        alpha = self.projects["alpha"]
        dirty = "Shall\x07 I keep\x1b[31m both\x9b files?\n\nThe\x1b]0;title\x07 second\x08 one\x00 is older."
        self.transcript("c0000001", *answered("1", ago(minutes=30), dirty))
        self.transcript("c0000002", *answered("1", ago(hours=3), dirty))
        self.sessions(chat("c0000001", "blocked", alpha, "Look\x07 at\x1b[31m the logs"),
                      chat("c0000002", "done", alpha, "Sort\x07 the files", ago(hours=4)))
        data, text = self.listing(), self.ok("list")
        self.assertEqual(len(numbered(data)), 2)
        self.assertIn(KEEP, data["needs_you"][0]["what"])
        self.assertEqual(data["done"][0]["result"], KEEP)
        self.assertEqual(control_characters("".join(strings(data)) + text), ["\n"])
        for row, title in ((data["needs_you"][0], "Look at the logs"), (data["done"][0], "Sort the files")):
            with self.subTest(title):
                shown = self.ok("show", str(row["number"]))
                for part in (title, KEEP, "The second one is older."):
                    self.assertIn(part, shown)
                self.assertEqual(control_characters(shown), ["\n"])

    def assertShown(self, row, *parts):
        """`show` prints a line with the row's number, project, ticket and title, then `parts`. Returns the text."""
        out = self.ok("show", str(row["number"]))
        head, _, text = out.strip().partition("\n")
        head = squeezed(head)
        self.assertEqual(head.split()[0], str(row["number"]), head)
        self.assertIn(f"{row['project']}#{row['ticket']}" if row["ticket"] else row["project"], head)
        self.assertIn(row["title"], head)
        self.assertEqual([part for part in parts if part not in text], [], out)
        return out

    def assertAsksForTheBody(self, name, number):
        """The fake gh answers the list's query with fields it does not name; so the body of the issue is a part of
        that query, beside the bodies of the comments, or it was read by the issue's number."""
        calls = [" ".join(entry["argv"]) for entry in fakegh.log_entries(self.gh_log_of(name))]
        self.assertTrue(any(re.search(rf"/issues/{number}(?!\d|/)", call) or len(re.findall(r"\bbody\b", call)) > 1
                            for call in calls), calls)

    def test_show_prints_the_full_text(self):
        paragraphs = f"Which date format should the importer write?\n\n{LONG}\n\nI recommend ISO dates."
        reason = f"The import needs more than 30 s.\n\n{LONG}"
        results = f"**Results**\n\nSelected 40, changed 38, failed 2.\n\n- a001: Open -> Closed\n- a002: {LONG}"
        asked = asking(7, paragraphs, at=ago(hours=20), evidence="ValueError: 31/12/26", title="Read the dates")
        asked["comments"]["nodes"].insert(0, question(7, "Which file comes first?", ago(hours=30)))
        rest = [
            parked(12, 44, reason=reason, title="Import the rows"),
            issue(30, "ops", "status:in-review", title="Close the old records", body="## Request\nClose them.\n",
                  comments=[comment(OWNER, ago(hours=9), "**Results**\n\nSelected 1, changed 0."),
                            comment(OWNER, ago(hours=8), results), comment(OWNER, ago(hours=7), "I look at it later."),
                            comment(STRANGER, ago(hours=6), "**Results**\n\nAll of it is wrong.")]),
            ready(22, title="Name the columns", body=f"## Request\nName each column.\n\n{LONG}\n"),
        ]
        closed = [issue(31, "task", title="Sort the sheets", body=f"## Request\nSort each sheet.\n\n{LONG}\n")]
        self.github("alpha", [asked, *rest], closed=closed)
        self.ended_run("alpha", 31, 3)
        self.ticket_record("alpha", 31, "Sort the sheets", "in-review")

        # The last answer is every text of message 2: a subagent's entry and a long output are between its texts, and
        # a message without a text comes after it.
        thought = answered("2", ago(minutes=30), None)
        thought[0]["message"]["content"] = [{"type": "thinking", "thinking": "I guess that they differ."}]
        self.transcript(
            "c0000001", *answered("1", ago(minutes=40), "I found two files."), *thought,
            *answered("2", ago(minutes=30), "Both files are from May.", None),
            *(tool_result(ago(minutes=29), LARGE) for _ in range(3)),
            *answered("s", ago(minutes=28), "A subagent counted the rows.", sidechain=True),
            *answered("2", ago(minutes=27), f"{LONG}\n\n{KEEP}"), *answered("3", ago(minutes=26), None),
            tool_result(ago(minutes=25)))
        self.sessions(chat("c0000001", "blocked", self.projects["alpha"]))

        rows = {row["title"]: row for row in numbered(self.listing())}
        for title, there, absent in (
                ("Read the dates", [paragraphs, "ValueError: 31/12/26"], ["Which file comes first?"]),
                ("Import the rows", [reason, EVIDENCE, "Follow-up: #44"], []),
                ("Close the old records", [results], ["Selected 1,", "All of it is wrong."]),
                ("Name the columns", [f"Name each column.\n\n{LONG}"], []),
                ("Sort the sheets", [f"Sort each sheet.\n\n{LONG}"], []),
                ("Look at the logs", ["Both files are from May.", f"{LONG}\n\n{KEEP}"],
                 ["I found two files.", "A subagent counted the rows.", "I guess", "xxxx", "ls -l"])):
            with self.subTest(title):
                self.assertIn(title, rows)
                out = self.assertShown(rows[title], *there)
                self.assertEqual([part for part in absent if part in out], [], out)
        self.assertAsksForTheBody("alpha", 22)

        # No such number, and the number of an item that is gone.
        gone = rows["Read the dates"]["number"]
        self.github("alpha", rest, closed=closed)
        for number in (99, gone):
            with self.subTest(number=number):
                p = self.manager("show", str(number))
                self.assertOneLineError(p, str(number))
                self.assertEqual(p.stdout, "")

        self.assertEqual({call["argv"][0] for call in self.claude_calls()}, {"agents"}, "a model was called")
        self.assertEqual(self.started_in("alpha"), [])

    def assertBetaLeftOut(self, mine, theirs=()):
        """Every text of beta has the word Payroll, and none is printed: the list has the question of alpha, whose
        number is `mine`, and one line that names beta, and `show` refuses the numbers `theirs`."""
        data = self.listing()
        self.assertEqual([row["title"] for row in numbered(data)], ["Read the dates"])
        self.assertEmpty(data, "forgotten")
        self.assertEqual([text for text in strings(data) if "Payroll" in text or "beta#" in text], [])
        for args, here in ((["list"], "Read the dates"), (["show", str(mine)], "Which date format")):
            p = self.manager(*args)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn(here, p.stdout)
            self.assertNotIn("Payroll", p.stdout + p.stderr)
            named = [line for line in (p.stdout + p.stderr).splitlines() if "beta" in line]
            self.assertEqual(len(named), 1, p.stdout + p.stderr)
        for number in theirs:
            p = self.manager("show", str(number))
            self.assertOneLineError(p)
            self.assertEqual(p.stdout, "")
            self.assertNotIn("Payroll", p.stderr)

    def test_a_private_project_stays_out_of_other_tools(self):
        """Every text of beta has the word Payroll."""
        beta, private = self.projects["beta"], {"HARNESS_SENSITIVE_PATHS": "data/**"}
        self.github("alpha", [asking(7, title="Read the dates")])
        self.github("beta", [
            asking(5, "Which Payroll file comes first?", title="Payroll dates"),
            task(8, "in-progress", title="Payroll cells"), ready(9, title="Payroll names"),
            ready(10, blocked_by=[5], title="Payroll sums"), task(11, "in-progress", title="Payroll sheets")])
        self.ended_run("beta", 6, 3)
        self.ticket_record("beta", 6, "Payroll rows", "in-review")
        for short, when in (("c0000001", ago(minutes=30)), ("c0000002", ago(hours=2))):
            self.transcript(short, *answered("1", when, "Shall I keep both Payroll files?"))
        self.sessions(self.session_of(self.run_of("beta", 11, ago(hours=1))),
                      chat("c0000001", "blocked", beta, "Payroll questions"),
                      chat("c0000002", "done", beta, "Payroll notes", ago(hours=4)),
                      chat("c0000003", "working", beta, "Payroll logs"))
        self.commit_settings("beta", private)
        before = numbers(self.listing())
        titles = {"Payroll dates", "Payroll names", "Payroll rows", "Payroll sheets", "Payroll questions",
                  "Payroll notes", "Payroll logs"}
        mine = next(number for item, number in before.items() if "alpha#7" in item)
        theirs = [number for number in before.values() if number != mine]

        def beta_is_listed(**env):
            self.tool_env = env
            data = self.listing()
            self.assertLessEqual(titles, {row["title"] for row in numbered(data)})
            self.assertEqual(numbers(data), before)

        def beta_is_left_out(**env):
            self.tool_env = env
            self.assertBetaLeftOut(mine)

        beta_is_listed()
        beta_is_listed(HARNESS_ACTIVE_CLI="claude")
        for env in ({"HARNESS_ACTIVE_CLI": "codex"}, {"HARNESS_ACTIVE_CLI": "codex", "HARNESS_CODEX_DATA": "allow"},
                    {"CODEX_THREAD_ID": "0199"}, {"HARNESS_ACTIVE_CLI": "gemini", "HARNESS_GEMINI_DATA": "allow"}):
            with self.subTest(**env):
                beta_is_left_out(**env)
        self.tool_env = {"HARNESS_ACTIVE_CLI": "codex"}
        self.assertBetaLeftOut(mine, theirs)

        # The project's consent counts once it is committed, and for the tool that it names.
        consent = {**private, "HARNESS_CODEX_DATA": "allow"}
        write(os.path.join(beta, ".claude", "settings.json"), json.dumps({"env": consent}))
        beta_is_left_out(HARNESS_ACTIVE_CLI="codex")
        self.commit_settings("beta", consent)
        beta_is_listed(HARNESS_ACTIVE_CLI="codex")
        beta_is_left_out(HARNESS_ACTIVE_CLI="gemini")

    def test_a_project_whose_settings_cannot_be_read_is_private(self):
        """Every text of beta has the word Payroll. Alpha has no commit, and that is no failed read: it is listed all
        the time."""
        beta = self.projects["beta"]
        self.git(self.projects["alpha"], "update-ref", "-d", "HEAD")
        self.github("alpha", [asking(7, title="Read the dates")])
        self.github("beta", [asking(5, "Which Payroll file comes first?", title="Payroll dates")])
        self.transcript("c0000001", *answered("1", ago(minutes=30), "Shall I keep both Payroll files?"))
        self.sessions(chat("c0000001", "blocked", beta, "Payroll questions"))
        self.tool_env = {"HARNESS_ACTIVE_CLI": "codex"}

        # No settings are committed: the file on the disk is not in HEAD.
        write(os.path.join(beta, ".claude", "settings.json"), "{}")
        rows = {row["title"]: row["number"] for row in numbered(self.listing())}
        self.assertEqual(set(rows), {"Read the dates", "Payroll dates", "Payroll questions"})
        mine = rows.pop("Read the dates")

        self.commit_settings_text("beta", '{"env": {"HARNESS_SENSITIVE_PATHS": "data/**"},}')
        with self.subTest("the settings are not JSON"):
            self.assertBetaLeftOut(mine, rows.values())

        self.commit_settings("beta", {"HARNESS_SENSITIVE_PATHS": "data/**"})
        for error in (subprocess.TimeoutExpired(["git"], 10), BlockingIOError(35, "Resource temporarily unavailable")):
            with self.subTest(error=type(error).__name__), git_fails(beta, error):
                self.assertBetaLeftOut(mine, rows.values())
        self.damage_settings("beta")
        with self.subTest("git fails"):
            self.assertBetaLeftOut(mine, rows.values())

    def test_a_chat_keeps_its_number_when_claude_does_not_answer(self):
        self.github("alpha", [asking(7)])
        self.transcript("c0000001", *answered("1", ago(minutes=40), KEEP))
        self.transcript("c0000002", *answered("1", ago(minutes=30), KEEP))
        self.sessions(chat("c0000001", "blocked", self.projects["alpha"]),
                      chat("c0000002", "blocked", self.elsewhere, "Read the mail"))
        before = self.listing()
        self.assertEqual(len(before["needs_you"]), 3)
        chats = {row["id"]: row["number"] for row in before["needs_you"] if row["kind"] == "chat"}
        free = next(row["number"] for row in before["needs_you"] if row["kind"] == "question")

        # Claude is away for longer than the day for which the number of a gone item stays free. The ticket's item is
        # gone in that time, so its number is given again; those of the chats are not.
        self.claude = failing_claude()
        self.github("alpha")
        self.assertFalse(self.listing(now=ahead(minutes=1))["sessions_read"])
        self.github("alpha", [asking(8), asking(9)])
        away = self.listing(now=ahead(hours=25))
        self.assertEqual([row["ticket"] for row in away["needs_you"]], [8, 9])
        self.assertIn(free, numbers(away).values())
        self.assertEqual(set(numbers(away).values()) & set(chats.values()), set())

        self.claude = None
        back = numbers(self.listing(now=ahead(hours=26)))
        self.assertEqual({item: back.get(item) for item in chats}, chats)


if __name__ == "__main__":
    unittest.main()
