"""Tests for `harness-bugs group` (ticket #868): Claude groups the open bug lines, through a scripted `claude`.

    python3 -m unittest discover -s plugins/harness/tests -p test_bugs_group.py

START and the example answer (bugs_support.py) are those of #867. What an answer may hold is pinned in
test_bugs_patterns.py, how a print session keeps tools and credentials out in test_work_roles_claude.py.

Left open (not pinned): the words of the instructions, those of a reason beyond what it is about, where the output
says that lines were left out, and what `open` and `skipped` are in the JSON of a failure.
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
import bugs_support  # noqa: E402
from bugs_support import (CHANGE, DAY, EXAMPLE, GROUPED, INTRO, LINE, NEW_CHANGE, NEW_TITLE, NEXT_DAY,  # noqa: E402,F401
                          ONE, OPEN, START, SUMMARY, TEXT, TITLE, TOOL, BugsTest, bug, grouped_line, reply,
                          tearDownModule, ungrouped_file)
from claude_support import CALLER_USER, UPDATE, install, invocations, option, print_sessions, provide  # noqa: E402
from work_support import wait_for  # noqa: E402

GROUPED_BEFORE = "Grouped: 2026-12-27T08:31:04Z, open 5b1e77a0"
NOTHING_NEW = "nothing new to group"
THREE = reply([(4, "a"), (5, "a"), (6, "a")])      # an answer that needs no pattern in the file
DONE = {"result": "grouped", "grouped": 4, "new_patterns": [2], "open": 1, "skipped": 0, "left_out": [],
        "reason": None}
IDLE = {**DONE, "grouped": 0, "new_patterns": []}
REMOVE = """import sys
path, line = sys.argv[1:]
with open(path) as fh:
    text = fh.read()
with open(path, "w") as fh:
    fh.write(text.replace(line + "\\n", ""))
"""

_FAKE = {}


def setUpModule():
    bugs_support.setUpModule()
    _FAKE["root"] = bugs_support._ROOT["path"]
    _FAKE["claude"] = install(_FAKE["root"])


def gone(pid):
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):      # the second is somebody else's process with that number
        return True
    return False


class Grouping(BugsTest):
    # ------------------------------------------------------------ helpers
    def env(self, now=DAY):
        # Always the scripted claude: without HARNESS_CLAUDE the tool would look for the real one on PATH.
        return {**super().env(now), "HARNESS_CLAUDE": self.claude, "USER": CALLER_USER,
                "ANTHROPIC_API_KEY": "synthetic-key"}

    def setUp(self):
        self.claude = _FAKE["claude"]
        super().setUp()
        self.answers(reply(EXAMPLE))

    def answers(self, reply_, **settings):
        """What Claude answers from now on, a text as it is and anything else as JSON; its calls are forgotten."""
        provide(_FAKE["root"], [""], reply=reply_ if isinstance(reply_, str) else json.dumps(reply_), **settings)

    def queries(self):
        return [call for call in invocations(_FAKE["root"]) if call.get("query") is True]

    def asked(self):
        """The one call in which Claude got a prompt since `answers`."""
        calls = self.queries()
        self.assertEqual(len(calls), 1)
        return calls[0]

    def group(self, *args, **kw):
        """`group --json`, which must exit 0; what it prints."""
        return json.loads(self.ok("group", "--json", *args, **kw))

    def fails(self, *args, now=DAY):
        """`group --json` exits 1 with one line on stderr and the same JSON keys as ever; (reason, stderr)."""
        p = self.run_tool("group", "--json", *args, now=now)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
        self.assertTrue(p.stdout.strip(), f"no JSON on stdout, only {p.stderr.strip()!r} on stderr")
        data = json.loads(p.stdout)
        self.assertEqual(set(data), set(DONE))
        self.assertEqual((data["result"], data["grouped"], data["new_patterns"], data["left_out"]),
                         ("failed", 0, [], []))
        return data["reason"], p.stderr

    def below(self):
        """The file from its first section on."""
        data = self.read()
        return data[data.index(b"\n## "):]

    # ------------------------------------------------------------ a run
    def test_claude_groups_the_open_lines(self):
        self.write(START)
        self.answers(reply(EXAMPLE), version=UPDATE)
        self.assertEqual(self.ok("group").strip(), SUMMARY)
        self.assertSections(GROUPED)
        self.assertEqual(self.parts()[0], [*INTRO, grouped_line(DAY, 8)])
        after = self.read()

        call = self.asked()
        # An updated Claude Code is checked first (#856), and then gets the prompt once.
        self.assertEqual(print_sessions(invocations(_FAKE["root"])), [False, True])
        self.assertEqual([option(call["args"], flag) for flag in ("--tools", "--model", "--effort")],
                         ["", "opus", "high"])
        self.assertNotIn("ANTHROPIC_API_KEY", call["env"])
        self.assertFalse(call["cwd"].startswith(self.repo), call["cwd"])
        self.assertFalse(os.path.exists(call["cwd"]), "the run left its folder behind")
        for n in LINE:
            with self.subTest(line=n):      # every open line is offered; one in a pattern is only an example of it
                (self.assertIn if n > 3 else self.assertNotIn)(bug(n), call["stdin"])
                self.assertIn(TEXT[n], call["stdin"])
        self.assertIn(TITLE, call["stdin"])
        self.assertIn(CHANGE, call["stdin"])

        # The same answer in a code fence, as models like to give it.
        self.write(START)
        self.answers(f"Here is the grouping.\n\n```json\n{json.dumps(reply(EXAMPLE), indent=2)}\n```")
        self.assertEqual(self.group(), DONE)
        self.assertEqual(self.read(), after)

    def test_nothing_new_starts_no_model(self):
        self.write(START)
        self.ok("group")
        self.answers(reply([(8, None)], []))
        self.assertEqual(self.ok("group", now=NEXT_DAY).strip(), NOTHING_NEW)
        self.assertEqual(self.parts()[0], [*INTRO, grouped_line(NEXT_DAY, 8)])
        self.assertEqual(self.group(now=NEXT_DAY), {**IDLE, "result": "nothing-new"})
        self.assertSections(GROUPED)
        self.assertEqual(self.queries(), [])

        # A new line, private or not, goes to Claude.
        added = self.add("A key is printed in a log.", "--private", now=NEXT_DAY)
        self.answers(reply([(8, None), (added, None)], []))
        self.assertEqual(self.group(now=NEXT_DAY), {**IDLE, "open": 2})
        self.assertIn("A key is printed in a log.", self.asked()["stdin"])

        # --fresh asks although nothing is new, and offers every line and no pattern.
        self.answers(THREE)
        self.assertEqual(self.group("--fresh", now=NEXT_DAY), {**DONE, "grouped": 3, "new_patterns": [1], "open": 6})
        prompt = self.asked()["stdin"]
        self.assertEqual([n for n in (*LINE, added) if bug(n) not in prompt], [])
        self.assertNotIn(TITLE, prompt)
        self.assertEqual(self.parts()[1][f"## 1. {NEW_TITLE}"],
                         ([f"Change: {NEW_CHANGE}"], sorted(LINE[n] for n in (4, 5, 6))))

        # A run with nothing new is a success too: it takes the note of a failure away.
        self.answers("no patterns today")
        self.refused("group", "--fresh", now=NEXT_DAY)
        self.assertRegex(self.parts()[0][-1], r"\AFailed: ")
        self.assertEqual(self.ok("group", now=NEXT_DAY).strip(), NOTHING_NEW)
        self.assertEqual(self.parts()[0], [*INTRO, grouped_line(NEXT_DAY, 1, 2, 3, 7, 8, added)])

    def test_only_the_400_newest_lines_are_sent(self):
        ids = [f"{n:08x}" for n in range(1, 402)]
        lines = [f"- Bug number {n}. [{id_} 2026-12-{20 + n // 50} #{n}]" for n, id_ in enumerate(ids, 1)]
        self.write(ungrouped_file(lines))
        for again in (False, True):      # the second run asks again, because one line was never sent
            with self.subTest(again=again):
                self.answers(reply([(id_, None) for id_ in ids[1:]], []))
                p = self.run_tool("group")
                self.assertEqual(p.returncode, 0, p.stderr)
                prompt = self.asked()["stdin"]
                self.assertEqual([id_ for id_ in ids if id_ not in prompt], ids[:1])
                summary = r"\d+ lines? grouped, \d+ new patterns?, \d+ lines? left open"
                self.assertRegex(p.stdout, summary)
                self.assertRegex(re.sub(summary, "", p.stdout) + p.stderr, r"\b(1|400)\b")
                self.assertSections({OPEN: ([], lines)})

        # Without that line the open lines are the 400 that Claude saw.
        self.answers("not needed")
        self.write(self.read().decode("utf-8").replace(f"{lines[0]}\n", ""))
        self.assertEqual(self.ok("group").strip(), NOTHING_NEW)
        self.assertEqual(self.queries(), [])

    def test_due_counts_calendar_days(self):
        for success, now, until in (      # the last success, the time, the day before which nothing starts
                ("2026-12-27T08:31:04Z", "2026-12-29T08:30:10Z", None),       # not yet 48 hours
                ("2026-12-27T23:59:59Z", "2026-12-29T00:00:01Z", None),
                (None, DAY, None),
                ("2026-12-27T08:31:04Z", "2026-12-28T20:00:00Z", "2026-12-29"),
                ("2026-12-30T00:00:01Z", "2026-12-31T23:59:59Z", "2027-01-01")):
            with self.subTest(success=success, now=now):
                self.answers(THREE)
                self.write(START.replace("2026-12-27T08:31:04Z", success) if success else
                           ungrouped_file(LINE[n] for n in range(4, 9)))
                before = self.read()
                out = self.ok("group", "--due", now=now).strip()
                if until is None:
                    self.asked()
                    self.assertEqual(self.parts()[0], [*INTRO, grouped_line(now, 7, 8)])
                    continue
                self.assertEqual(out, f"not due until {until}")
                self.assertEqual(self.group("--due", now=now), {**IDLE, "result": "not-due", "open": 5})
                self.assertEqual(self.queries(), [])
                self.assertEqual(self.read(), before)

    # ------------------------------------------------------------ a failure
    def test_a_failure_keeps_the_patterns_and_says_why(self):
        self.write(START)
        below = self.below()
        unknown = reply([("deadbeef", "a"), ("0badc0de", 1)])
        for minute, (name, answer, settings, about) in enumerate((
                ("no claude", "", {}, r"(?i)claude"),
                ("no login", reply(EXAMPLE), dict(unsafe="subscription-status"), r"(?i)login"),
                ("not JSON", "Here are the patterns: a, b", {}, r"JSON"),
                ("only unknown ids", unknown, {}, r"(?i)line|\bid"),
                # An update, so that the check of #856, which has a time limit of its own, comes before the query.
                ("a run that hangs", reply(EXAMPLE), dict(mode="hang", version=UPDATE),
                 r"\Atimed out after 2 s\Z")), 40):
            with self.subTest(name):
                self.claude = os.path.join(self.tmp, "missing") if name == "no claude" else _FAKE["claude"]
                self.answers(answer, **settings)
                hangs = settings.get("mode") == "hang"
                if hangs:
                    self.started = False      # a real process, so that whatever it leaves behind is on its own
                now = f"2026-12-29T08:{minute}:10Z"
                reason, _err = self.fails(*(("--timeout", "2") if hangs else ()), now=now)
                self.assertRegex(reason, about)
                self.assertEqual(self.parts()[0], [*INTRO, GROUPED_BEFORE, f"Failed: {now} {reason}"])
                self.assertEqual(self.below(), below)
                if hangs:
                    # The fake would end itself only 15 seconds after its answer.
                    calls = invocations(_FAKE["root"])
                    self.assertTrue(calls, "the fake never ran")
                    self.assertTrue(wait_for(lambda: all(gone(call["pid"]) for call in calls), timeout=5),
                                    "Claude still runs")

        self.answers(reply(EXAMPLE))
        self.assertEqual(self.ok("group").strip(), SUMMARY)
        self.assertEqual(self.parts()[0], [*INTRO, grouped_line(DAY, 8)])

    def test_an_unreadable_file_is_not_touched(self):
        self.write(START.replace(LINE[5], f"some stray words\n{LINE[5]}"))
        before = self.read()
        number = before.decode("utf-8").splitlines().index("some stray words") + 1
        for said in self.fails():
            self.assertRegex(said, rf"\bline {number}\b")
        self.assertEqual(self.read(), before)
        self.assertEqual(self.queries(), [])

    def test_a_failed_run_is_due_again_the_next_day(self):
        self.write(START.replace(GROUPED_BEFORE, "Grouped: 2026-12-26T08:31:04Z, open 5b1e77a0\n"
                                                 "Failed: 2026-12-28T08:45:10Z timed out after 900 s"))
        self.assertEqual(self.ok("group", "--due").strip(), SUMMARY)
        self.asked()
        self.assertEqual(self.parts()[0], [*INTRO, grouped_line(DAY, 8)])
        self.assertSections(GROUPED)

    def test_a_held_subscription_starts_nothing(self):
        until = "2026-12-29T13:00:00Z"
        budgets = os.path.join(self.home, ".claude", "harness", "budgets.json")
        os.makedirs(os.path.dirname(budgets))
        with open(budgets, "w", encoding="utf-8") as fh:
            json.dump({"subscription": {"exhausted_until": until, "reason": "weekly limit"}}, fh)
        self.write(START)
        below = self.below()
        reason, _err = self.fails()
        self.assertIn(until, reason)
        self.assertEqual(self.parts()[0], [*INTRO, GROUPED_BEFORE, f"Failed: {DAY} {reason}"])
        self.assertEqual(self.below(), below)
        self.assertEqual(invocations(_FAKE["root"]), [])

        # The hold is over the next day, though its record is still there.
        self.assertEqual(self.ok("group", now=NEXT_DAY).strip(), SUMMARY)

    # ------------------------------------------------------------ the file changes meanwhile
    def test_a_line_added_during_the_run_is_kept(self):
        text = "A timeout is given in the wrong unit."
        self.write(START)
        self.answers(reply(EXAMPLE), during={"args": [sys.executable, TOOL, "add", text, "--repo", self.repo],
                                             "env": self.env()})
        self.assertEqual(self.group(), {**DONE, "open": 2})
        added = next(row["id"] for row in self.lines() if row["text"] == text)
        self.assertSections({**GROUPED, OPEN: ([], [LINE[8], f"- {text} [{added} 2026-12-29]"])})

        # Claude has not seen it yet, so the next run asks.
        self.assertNotIn(text, self.asked()["stdin"])
        self.answers(reply([(8, None), (added, None)], []))
        self.ok("group")
        self.assertIn(text, self.asked()["stdin"])

    def test_a_line_removed_during_the_run_is_skipped(self):
        self.write(START)
        self.answers(reply(EXAMPLE), during={"args": [sys.executable, "-c", REMOVE, self.file, LINE[7]],
                                             "env": self.env()})
        self.assertEqual(self.group(), {**DONE, "grouped": 3, "skipped": 1})
        self.asked()
        self.assertSections({**GROUPED, ONE: ([f"Change: {CHANGE}"], [LINE[n] for n in (1, 2, 3)])})


if __name__ == "__main__":
    unittest.main()
