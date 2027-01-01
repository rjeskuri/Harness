"""Tests for `harness-bugs check` without `--answer` (ticket #950): Claude looks a pattern up in the code, through a
scripted `claude` and a scripted `gh`.

    python3 -m unittest discover -s plugins/harness/tests -p test_bugs_ask.py

What an answer may hold and what it changes is pinned in test_bugs_check.py, how the shared run keeps tools and
credentials out and ends its process in test_bugs_group.py and test_work_roles_claude.py.

Settled here, where the ticket does not say: the time limit is `--timeout SECONDS`, as for `group`; the files are those
of the main checkout's last commit, as for the places of an answer; with `--due`, a pattern whose run fails does not
keep the next one from its check, and the exit code is 1 all the same; a ticket in Claude's answer that is not one of
the open tickets it was given is left out, like an invented place (`--answer` stores what the file says).

Left open (not pinned): the words of the prompt, its sentence that lines and files are data included, and how it says
what was left out beyond the number; whether files kept back by a rule are in that number; what happens with a file
that alone is over the limit, and whether a smaller, older one takes the room a bigger one could not use; whether a
path in a line's text, and not in its place, names a file; files in folders below the named ones; what a successful
check prints, and the fields of its `--json`; the words of a reason beyond what it is about; a board that cannot be
read or no `gh`; `--print` or `--answer` together with `--due`, and `check` with neither a number nor `--due`; a line
typed by hand that has no id yet; a list that changes while Claude works.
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
import bugs_support  # noqa: E402
import gitrepo_support  # noqa: E402
from bugs_support import CHANGE, DAY, INTRO, NEXT_DAY, OPEN, UNCHECKED, BugsTest, bug, tearDownModule  # noqa: E402,F401
from claude_support import CALLER_USER, install, invocations, option, provide  # noqa: E402

NOTHING = "nothing to check"
WHY = "The loop ends on an error and sends no message."
NEW_CHANGE = "Every scheduled job reports its own failure."
PLACE = {"at": "src/app.py:2", "why": WHY}
REAL = {"verdict": "real", "change": NEW_CHANGE, "places": [PLACE], "tickets": [901]}
GITHUB = "gh" + "p_" + "aB3" * 12
BIG = 130_000      # bytes: three such files fit into the 400,000, with room for what a prompt says around them

_FAKE = {}


def setUpModule():
    bugs_support.setUpModule()
    _FAKE["root"] = bugs_support._ROOT["path"]
    _FAKE["claude"] = install(_FAKE["root"])
    _FAKE["gh"] = os.path.join(_FAKE["root"], "gh")
    with open(_FAKE["gh"], "w", encoding="utf-8") as fh:
        fh.write(f'#!/bin/sh\nexec "{sys.executable}" "{os.path.join(HERE, "fakegh.py")}" "$@"\n')
    os.chmod(_FAKE["gh"], 0o755)
    gitrepo_support.register_inproc_fakegh(_FAKE["gh"])


def mark(number):
    """A word that is in every line of pattern `number` and nowhere else."""
    return f"kind{number}x"


def noted(n, number=1, *, at=None, private=False):
    """Bug line `n` of pattern `number`, of a ticket of its own."""
    return (f"- Mistake {mark(number)} happens. [{bug(n)} 2026-12-24 #{100 + n}" + (" private" if private else "")
            + (f" at {at}" if at else "") + "]")


def ticket(number, title, state="OPEN", **more):
    """A ticket for `Ask.board`."""
    return {"number": number, "title": title, "state": state, "body": f"Body of {title}", **more}


def section(number, lines, *top):
    """Pattern `number` with these bug lines, or with as many as `lines` says."""
    if isinstance(lines, int):
        lines = [noted(10 * number + n, number) for n in range(lines)]
    return "\n".join([f"## {number}. Title of {mark(number)}", "", f"Change: {CHANGE}", *top, "", *lines])


def big(word):
    """A source file of BIG bytes that starts with `word`, in a third as many characters."""
    head = f"{word} = 1\n# "
    return head + "€" * ((BIG - len(head) - 1) // 3) + "\n"


class Ask(BugsTest):
    # ------------------------------------------------------------ helpers
    def env(self, now=DAY):
        # Always the scripted programs: without these the tool would look for the real ones on PATH.
        return {**super().env(now), "HARNESS_CLAUDE": self.claude, "USER": CALLER_USER,
                "ANTHROPIC_API_KEY": "synthetic-key", "HARNESS_GH": _FAKE["gh"],
                "FAKEGH_SCENARIO": os.path.join(self.tmp, "gh.json"), **self.extra}

    def setUp(self):
        self.claude, self.extra = _FAKE["claude"], {}
        super().setUp()
        self.git(self.repo, "remote", "add", "origin", "https://github.com/o/r.git")
        self.board([])
        self.answers(REAL)

    def board(self, tickets):
        """What GitHub has: `tickets` as `gh issue view --json` gives them, whichever way the tool lists them."""
        still_open = [{key: t[key] for key in ("number", "title")} for t in tickets
                      if t["state"] == "OPEN" and not t.get("pull_request")]
        with open(os.path.join(self.tmp, "gh.json"), "w", encoding="utf-8") as fh:
            json.dump({"calls": [{"match": ["issue", "list"], "stdout_json": still_open}, {"issue_list": tickets}]}, fh)

    def answers(self, reply, payload="", **settings):
        """What Claude answers from now on to a prompt with `payload` in it, a text as it is and anything else as
        JSON; its calls are forgotten."""
        provide(_FAKE["root"], [payload], reply=reply if isinstance(reply, str) else json.dumps(reply), **settings)

    def queries(self):
        return [call for call in invocations(_FAKE["root"]) if call.get("query") is True]

    def asked(self):
        """For each time that Claude got a prompt since `answers`, the patterns whose lines were in it."""
        return [[n for n in range(1, 10) if mark(n) in call["stdin"]] for call in self.queries()]

    def start(self, *sections):
        self.write("\n\n".join([*INTRO, *sections, OPEN]) + "\n")

    def commit(self, files, day):
        """Commit these files, {path: text}, on that day of December."""
        for path, text in files.items():
            full = os.path.join(self.repo, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(text)
        self.git(self.repo, "add", "-f", "--", *files)
        stamp = f"2026-12-{day:02d}T12:00:00Z"
        subprocess.run([gitrepo_support.GIT, "-C", self.repo, "commit", "-q", "-m", f"Day {day}", "--", *files],
                       env={**self.env(), "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}, check=True,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=60)

    def printed(self, **kw):
        """`check 1 --print`, which starts no model and writes nothing."""
        before = self.read()
        self.answers(REAL)
        prompt = self.ok("check", "1", "--print", **kw)
        self.assertEqual(invocations(_FAKE["root"]), [])
        self.assertEqual(self.read(), before)
        return prompt

    def assertOnly(self, expected, words, prompt):
        """Of these words, the prompt has the expected ones."""
        self.assertEqual([word for word in words if word in prompt], [word for word in words if word in expected])

    def states(self):
        """{number: what `list --json` says of the pattern's check}."""
        return {p["number"]: {key: p[key] for key in UNCHECKED}
                for p in json.loads(self.ok("list", "--json"))["patterns"]}

    # ------------------------------------------------------------ one pattern
    def test_claude_checks_a_pattern(self):
        self.commit({"src/app.py": "one = 1\ntwo = 2\nthree = 3\n"}, 1)
        self.board([ticket(901, "A job tells nobody")])
        start = section(1, [noted(1, at="src/app.py:1"), noted(2), noted(3, private=True), noted(4)])
        self.start(start)
        prompt = self.printed()
        self.assertIn("not checked yet", self.ok("show", "1"))

        partly = {**REAL, "verdict": "partly", "keep": [bug(1), bug(2), bug(3)], "tickets": []}
        for result, text in ((REAL, json.dumps(REAL)),
                             (partly, f"Here it is.\n\n```json\n{json.dumps(partly, indent=2)}\n```")):
            with self.subTest(result["verdict"]):
                self.start(start)
                self.answers(text)
                self.started = False      # a real process, whose Claude is a child of its own
                self.ok("check", "1")
                stored = self.read()

                self.assertEqual(self.asked(), [[1]])
                call = self.queries()[0]
                self.assertEqual(call["stdin"].strip(), prompt.strip())
                self.assertEqual(option(call["args"], "--tools"), "")
                self.assertNotIn("ANTHROPIC_API_KEY", call["env"])
                self.assertFalse(call["cwd"].startswith(self.repo), call["cwd"])

                shown = self.ok("show", "1")
                for part in (NEW_CHANGE, PLACE["at"], WHY):
                    self.assertIn(part, shown)
                self.assertNotIn("not checked yet", shown)
                # One line is private, so a public board gets neither it nor the place.
                public = self.ok("show", "1", "--public")
                for part in (PLACE["at"], WHY, bug(3)):
                    self.assertNotIn(part, public)

                # The same result from a file leaves the same list.
                self.start(start)
                self.ok("check", "1", "--answer", self.answer(result))
                self.assertEqual(stored, self.read())

    def test_an_invented_place_is_left_out(self):
        """The last commit counts: line 99 is only in the working file. A closed or unknown ticket is left out too."""
        self.commit({"src/app.py": "one = 1\ntwo = 2\nthree = 3\n"}, 1)
        with open(os.path.join(self.repo, "src", "app.py"), "a", encoding="utf-8") as fh:
            fh.write("more = 4\n" * 200)
        self.board([ticket(901, "A job tells nobody"), ticket(902, "A closed one", "CLOSED")])
        self.start(section(1, 3))
        self.answers({**REAL, "places": [{"at": "src/app.py:99", "why": WHY}, PLACE], "tickets": [902, 901, 999]})
        self.ok("check", "1")
        shown = json.loads(self.ok("show", "1", "--json"))
        self.assertEqual((shown["places"], shown["covered_by"]), ([PLACE], [901]))

    # ------------------------------------------------------------ what Claude gets
    def test_the_prompt_has_only_allowed_files(self):
        """Lines name files of every kind; what must stay here is left out also when it is named."""
        words = {"src/app.py": "app_text", "src/other.py": "other_text", "src/private.py": "private_text",
                 "src/login.py": "login_text", "src/.env": "env_text", "src/server.key": "key_text",
                 "src/api_key.py": "api_text", "data/rows.py": "data_text", "lib/far.py": "far_text"}
        self.commit({path: f"{word} = 1\n" for path, word in words.items()}, 1)
        drafts = {"src/app.py": "draft_text", "src/new.py": "new_text", "src/staged.py": "staged_text"}
        for path, word in drafts.items():
            with open(os.path.join(self.repo, path), "w", encoding="utf-8") as fh:
                fh.write(f"{word} = 1\n")
        self.git(self.repo, "add", "src/staged.py")
        named = ["src/app.py:1", "src/.env:1", "src/server.key", "src/api_key.py:1", "data/rows.py:1", "src/new.py:1",
                 "src/staged.py:1", "src/private.py:1"]
        self.start(section(1, [noted(n, at=at) for n, at in enumerate(named, 1)]))
        every = [*words.values(), *drafts.values(), "branch_text"]
        allowed = {"app_text", "other_text", "private_text", "login_text"}

        prompt = self.printed()
        self.assertOnly(allowed, every, prompt)
        self.assertIn("src/other.py", prompt)      # no line names it, and an answer has to

        # The same from a linked worktree: a place is looked up in the main checkout's last commit too.
        linked = os.path.join(self.tmp, "linked")
        self.git(self.repo, "worktree", "add", "-q", "-b", "t/1-linked", linked)
        with open(os.path.join(linked, "src", "app.py"), "w", encoding="utf-8") as fh:
            fh.write("branch_text = 1\n")
        self.git(linked, "commit", "-q", "-a", "-m", "Change it on a branch")
        self.assertOnly(allowed, every, self.printed(cwd=linked))

        self.extra = {"HARNESS_SENSITIVE_PATHS": "src/private.py"}
        self.assertOnly(allowed - {"private_text"}, every, self.printed())
        self.extra = {}
        self.assertOnly(allowed, every, self.printed())
        self.commit({".claude/settings.json": json.dumps({"env": {"HARNESS_SENSITIVE_PATHS": "src/private.py"}})}, 2)
        self.assertOnly(allowed - {"private_text"}, every, self.printed())

        # A file is left out whole as soon as something in it looks like a secret.
        self.commit({"src/login.py": f"login_text = 1\nkey = '{GITHUB}'\n"}, 3)
        prompt = self.printed()
        self.assertNotIn(GITHUB, prompt)
        self.assertOnly(allowed - {"private_text", "login_text"}, every, prompt)

    def test_named_files_come_first_then_the_newest_up_to_the_limit(self):
        self.git(self.repo, "rm", "-q", "README.md")      # so that every file is in a folder that a line names
        self.git(self.repo, "commit", "-q", "-m", "No readme")
        older = {f"src/old_{chr(97 + n)}.py": big(f"old_text_{chr(97 + n)}") for n in range(17)}
        self.commit({"src/app.py": big("app_text"), "lib/tool.py": "tool_text = 1\n", "src/zeta.py": "x = 1\n"}, 1)
        self.commit(older, 2)
        self.commit({"lib/mid.py": big("mid_text")}, 3)
        self.commit({"src/zeta.py": big("zeta_text")}, 4)      # the last change counts, not when it was added
        self.start(section(1, [noted(1, at="src/app.py:1"), noted(2, at="lib/tool.py"), noted(3)]))
        every = ["app_text", "tool_text", "new_text", "zeta_text", "mid_text", "old_text"]

        prompt = self.printed()
        self.assertOnly({"app_text", "tool_text", "zeta_text", "mid_text"}, every, prompt)
        self.assertLess(max(prompt.index("app_text"), prompt.index("tool_text")), prompt.index("zeta_text"))
        self.assertLess(prompt.index("zeta_text"), prompt.index("mid_text"))
        self.assertTrue(re.search(r"\b17\b", prompt), "the prompt does not say that 17 files were left out")

        # A newer file takes the place of the oldest one.
        self.commit({"src/new.py": big("new_text")}, 5)
        prompt = self.printed()
        self.assertOnly({"app_text", "tool_text", "new_text", "zeta_text"}, every, prompt)
        self.assertLess(prompt.index("new_text"), prompt.index("zeta_text"))
        self.assertTrue(re.search(r"\b18\b", prompt), "the prompt does not say that 18 files were left out")

    def test_without_a_named_file_the_last_changed_are_given(self):
        self.commit({"src/one.py": big("one_text")}, 1)
        self.commit({"lib/two.py": big("two_text")}, 2)
        self.commit({"bin/three.py": big("three_text")}, 3)
        self.commit({"tools/four.py": big("four_text"), "tools/.env": "env_text=1\n"}, 4)
        every = ["one_text", "two_text", "three_text", "four_text", "env_text"]
        for name, at in (("a file that is gone", "src/gone.py:3"), ("no place at all", None)):
            with self.subTest(name):
                self.start(section(1, [noted(n, at=at) for n in (1, 2, 3)]))
                self.assertOnly({"two_text", "three_text", "four_text"}, every, self.printed())

    def test_the_prompt_has_the_lines_and_the_open_tickets(self):
        """More tickets than one page of GitHub's answer, and nothing of a ticket but its number and title."""
        titles = {901 + n: f"Job {chr(97 + n // 26)}{chr(97 + n % 26)} tells nobody" for n in range(40)}
        self.board([*(ticket(number, title) for number, title in titles.items()),
                    ticket(951, "A closed one", "CLOSED"), ticket(952, "A pull request", pull_request=True)])
        self.start(section(1, [noted(1), noted(2, private=True), noted(3)]), section(2, 3))
        prompt = self.printed()
        self.assertEqual([number for number in titles if str(number) not in prompt], [])
        self.assertEqual([title for title in titles.values() if title not in prompt], [])
        for other in ("Body of", "A closed one", "A pull request", mark(2)):
            self.assertNotIn(other, prompt)
        # Every line, a private one too, with the id by which an answer's `keep` names it.
        self.assertEqual([n for n in (1, 2, 3) if bug(n) not in prompt], [])
        self.assertEqual(prompt.count(f"Mistake {mark(1)} happens."), 3)

    # ------------------------------------------------------------ the patterns that need it
    def test_due_takes_the_largest_first(self):
        """Pattern 4 was checked and has not grown by half since; pattern 3 has."""
        self.assertEqual(self.ok("check", "--due").strip(), NOTHING)      # there is no list yet
        self.start(section(1, 3), section(2, 5), section(3, 4, "Checked: 2026-12-20 real 2"),
                   section(4, 6, "Checked: 2026-12-20 real 5"))
        for asked in ([[2], [3]], [[1]]):
            self.answers({**REAL, "places": []})
            self.ok("check", "--due", "--max", "2")
            self.assertEqual(self.asked(), asked)
        self.assertEqual({n: state["check"]["date"] for n, state in self.states().items()},
                         {1: "2026-12-29", 2: "2026-12-29", 3: "2026-12-29", 4: "2026-12-20"})

        self.answers(REAL)
        before = self.read()
        self.assertEqual(self.ok("check", "--due", "--max", "2").strip(), NOTHING)
        self.assertEqual(invocations(_FAKE["root"]), [])
        self.assertEqual(self.read(), before)

    def test_due_checks_two_unless_max_says_otherwise(self):
        """Pattern 5, the largest, is a topic, which never needs a check."""
        self.start(section(1, 3), section(2, 6), section(3, 4), section(4, 5),
                   section(5, 7, "Checked: 2026-12-20 topic 3"))
        for args, asked in ((("--max", "1"), [[2]]), ((), [[4], [3]]), (("--max", "5"), [[1]])):
            with self.subTest(args=args):
                self.answers(REAL)
                self.ok("check", "--due", *args)
                self.assertEqual(self.asked(), asked)

    # ------------------------------------------------------------ a failure
    def test_a_failed_run_changes_nothing(self):
        self.start(section(1, 3))
        before = self.read()
        for name, answer, settings, about in (
                ("not JSON", "The pattern is real.", {}, r"JSON"),
                ("a refused answer", {**REAL, "verdict": "maybe"}, {}, r"verdict"),
                ("no login", REAL, dict(unsafe="subscription-status"), r"(?i)login"),
                ("no claude", REAL, {}, r"(?i)claude"),
                ("no such pattern", REAL, {}, r"\b9\b"),
                ("over its time", REAL, dict(mode="hang"), r"(?i)timed out|time limit")):
            with self.subTest(name):
                self.claude = os.path.join(self.tmp, "missing") if name == "no claude" else _FAKE["claude"]
                self.answers(answer, **settings)
                args = ("--timeout", "2") if name == "over its time" else ()
                err = self.refused("check", "9" if name == "no such pattern" else "1", *args)
                self.assertRegex(err, about)
                self.assertEqual(self.read(), before)
                if name in ("not JSON", "a refused answer"):
                    self.assertEqual(self.asked(), [[1]])
                if name == "no such pattern":
                    self.assertEqual(invocations(_FAKE["root"]), [])
        self.assertEqual(self.states(), {1: UNCHECKED})

    def test_a_failed_pattern_does_not_stop_the_others(self):
        """The largest one fails: the next is checked, and the next run asks for the failed one again."""
        self.start(section(1, 3), section(2, 5), section(3, 4))
        self.answers(REAL, payload=mark(3))      # any other prompt gets a word that is no answer
        self.assertRegex(self.refused("check", "--due", "--max", "2"), r"JSON")
        self.assertEqual(self.asked(), [[2], [3]])
        self.assertEqual({n: state["needs_check"] for n, state in self.states().items()},
                         {1: True, 2: True, 3: False})
        self.answers(REAL)
        self.ok("check", "--due", "--max", "1")
        self.assertEqual(self.asked(), [[2]])

    def test_a_held_subscription_starts_nothing(self):
        until = "2026-12-29T13:00:00Z"
        budgets = os.path.join(self.home, ".claude", "harness", "budgets.json")
        os.makedirs(os.path.dirname(budgets))
        with open(budgets, "w", encoding="utf-8") as fh:
            json.dump({"subscription": {"exhausted_until": until, "reason": "weekly limit"}}, fh)
        self.start(section(1, 3))
        before = self.read()
        for args in (("1",), ("--due",)):
            with self.subTest(args=args):
                self.assertIn(until, self.refused("check", *args))
                self.assertEqual(invocations(_FAKE["root"]), [])
                self.assertEqual(self.read(), before)

        # The hold is over the next day, though its record is still there.
        self.ok("check", "1", now=NEXT_DAY)
        self.assertEqual(self.states()[1]["check"], {"verdict": "real", "date": "2026-12-30", "count": 3})


if __name__ == "__main__":
    unittest.main()
