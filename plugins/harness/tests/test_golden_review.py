"""Tests for the daily review of the golden documents: what it is sent (ticket #960, `harness-golden review --print`),
and the run of Claude that gets it (ticket #962, `harness-golden review`).

    python3 -m unittest discover -s plugins/harness/tests -p test_golden_review.py

The fixtures are in golden_support.py, with a scripted `gh` and a scripted `claude`. What an answer may hold and what it
changes is pinned in test_golden_findings.py, how a print session keeps tools and credentials out in
test_work_roles_claude.py. The tests look for a word that each part of the project holds, and for the number in front of
it on its line, never for the words or headings of the prompt itself.

Settled here for a run of Claude: `last_run` in findings.json is {"at", "outcome", "reason"}, `at` the UTC second as in
`reviewed`. `outcome` is `reviewed`, `failed`, or the word of a skip, `unchanged`, `no page` or `off`. `reason` is the
cause of a failure, otherwise null. A used-up subscription is a failure, exit 1, as for `harness-bugs group`, and so are
committed settings that cannot be read, also with `--due`. `--json` prints an object with the same `outcome` and
`reason` for every run, also for a failed one, whose reason is on stderr as well; for a review it also has the fields of
`review --answer --json`. A findings file that cannot be read is not touched, so that failure is only told, and no model
starts. The environment's HARNESS_GOLDEN_REVIEW counts as little as the working tree's.

Left open there: the words of a message beyond `unchanged`, `no page` and `off`, and of a reason beyond what it is
about; the `outcome` of a missing page without `--due`, and what `off` means without it; which word is told when two
fit, or when the subscription is used up as well; what else `--json` has when nothing was reviewed; whether
`review --answer` touches `last_run`; whether `at` is the start or the end of a run; `--due` or `--timeout` with
`--print` or `--answer`, and `--sha` without `--answer`; the default of 900 seconds, which no test waits for; a run that
is told to stop.

Settled here for the prompt, where the ticket does not say: a review at a commit is a good
`review --answer FILE --sha SHA`, also one that finds nothing;
a document is not sent a second time as a changed file, at least not one that is sent by section; a
quote of an open finding is text of its file, so it goes when the file is protected; a setting's value that looks like a
secret stays here whatever its name is, and so does the part of a secret that the cut of a ticket's body leaves over; a
line that looks like a heading inside a fenced block starts no section; the limit counts the bytes that are printed,
with their line numbers; a prompt that leaves files out for their size uses at least two thirds of it; that the tickets
could not be read is told where they would stand; settings that are committed broken stop the tool also when they are
repaired in the working tree, and the line on stderr names the settings.

Left open for the prompt (not pinned): every word of it, so also that it calls what follows data, asks for at most five
findings and asks whether each known one still holds; how the number of a line is set off from its text; which 20 paths
are named, and whether protected source files are counted or named; what gives way first when the tickets or documents
alone are over the limit, beyond that the entry page stays; how the sections of a large document that are not sent are
told, what stands before its first `## ` heading, and which sections go without an earlier review; whether a section
counts that names a deleted file, or the file of an open finding; a reviewed commit that is no ancestor of the main
branch or is gone; a settings file that is broken only in the working tree; a closed finding; a project without an entry
page or without `CLAUDE.md`; `--print` together with `--answer`, `--sha` or `--json`.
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
import gitrepo_support  # noqa: E402
import golden_support  # noqa: E402
from claude_support import CALLER_USER, install, invocations, option, provide  # noqa: E402
from golden_support import (ENTRY, PAGE, TOOL, GoldenTest, commit, environment, git, tearDownModule,  # noqa: E402,F401
                            write)
from work_support import wait_for  # noqa: E402

APP, RULES, DESIGN, SETTINGS = "src/app.py", "CLAUDE.md", "docs/design.md", ".claude/settings.json"
ON_PAGE = (f"{ENTRY}:3", "The parts are in")      # a place in the entry page of the template
GITHUB = "gh" + "p_" + "aB3" * 12
LIMIT = 600_000  # bytes of the whole prompt
WHOLE = 60_000  # bytes up to which a document is sent whole
MOST_PATHS = 20
# What an answer has to hold for `review --answer` (docs/contracts/bin-tools.md), so the prompt has to ask for it.
ANSWER = ("findings", "kind", "title", "change", "private", "proof", "quote", "known", "number", "holds", "why",
          "contradiction", "disagree", "rule", "decision")
NOTHING = {"findings": [], "known": []}      # a good answer
OFF = {"HARNESS_GOLDEN_REVIEW": "off"}
# What runs in Claude's folder before it answers: one writes down what is in there, one runs commands.
LISTING = "import json, os, sys\nwith open(sys.argv[1], 'w') as fh:\n    json.dump(os.listdir(), fh)"
COMMANDS = "import json, subprocess, sys\nfor args in json.loads(sys.argv[1]):\n    subprocess.run(args, check=True)"

_FAKE = {}


def setUpModule():
    golden_support.setUpModule()
    _FAKE["root"] = golden_support._ROOT["path"]
    _FAKE["claude"] = install(_FAKE["root"])
    _FAKE["gh"] = os.path.join(_FAKE["root"], "gh")
    with open(_FAKE["gh"], "w", encoding="utf-8") as fh:
        fh.write(f'#!/bin/sh\nexec "{sys.executable}" "{os.path.join(HERE, "fakegh.py")}" "$@"\n')
    os.chmod(_FAKE["gh"], 0o755)
    gitrepo_support.register_inproc_fakegh(_FAKE["gh"])


def settings(**env):
    return json.dumps({"env": env})


def ticket(number, title, body="Nothing more.", state="OPEN", **more):
    return {"number": number, "title": title, "state": state, "body": body, **more}


def finding(title, *proof, kind="contradiction"):
    return {"kind": kind, "title": title, "change": "Say it in one place.", "private": False,
            "proof": [{"at": at, "quote": quote} for at, quote in proof]}


def clock(minute):
    """A time for HARNESS_NOW."""
    return f"2027-01-02T05:{minute:02}:00Z"


def found(words, prompt):
    """Those of the words that the prompt has. Compare this, not the prompt: a failure would print all of it."""
    return [word for word in words if word in prompt]


def numbers(word, prompt):
    """The line numbers that the prompt gives the lines with this word: the last number before it on its line."""
    return {int(number) for line in prompt.split("\n") if word in line
            for number in re.findall(r"\d+", line.split(word)[0])[-1:]}


def line_of(word, text):
    """The number of the one line of `text` that has the word."""
    line, = [number for number, line in enumerate(text.split("\n"), 1) if word in line]
    return line


def sized(head, size, tail=""):
    """A text of `size` bytes from `head` to `tail`, in about a third as many characters."""
    room = size - len(f"{head}{tail}".encode())
    return head + "€" * (room // 3) + "x" * (room % 3) + tail


class Review(GoldenTest):
    """A project on GitHub, with no open ticket until `board` says so."""

    def setUp(self):
        super().setUp()
        git(self.repo, "remote", "add", "origin", "https://github.com/o/r.git")
        self.file = os.path.join(self.repo, ".git", "harness-golden", "findings.json")
        self.board()

    def run_tool(self, *args, cwd=None, **extra):
        # Always the scripted programs: without these the tool would look for the real ones on PATH.
        fakes = {"HARNESS_CLAUDE": _FAKE["claude"], "HARNESS_GH": _FAKE["gh"],
                 "FAKEGH_SCENARIO": os.path.join(self.tmp, "gh.json"),
                 "USER": CALLER_USER, "ANTHROPIC_API_KEY": "synthetic-key"}
        return super().run_tool(*args, cwd=cwd, **{**fakes, **extra})

    def board(self, *tickets, readable=True):
        """What GitHub has, whichever way the tool lists it; not `readable`, every call of gh fails."""
        still_open = [{key: row[key] for key in ("number", "title", "body")} for row in tickets
                      if row["state"] == "OPEN" and not row.get("pull_request")]
        calls = [{"match": ["issue", "list"], "stdout_json": still_open}, {"issue_list": tickets}]
        write(self.tmp, "gh.json", json.dumps({"calls": calls if readable else []}))

    def stored(self):
        """The bytes of the findings file, None without one."""
        if not os.path.exists(self.file):
            return None
        with open(self.file, "rb") as fh:
            return fh.read()

    def review(self, *findings, known=(), sha=None):
        """A review at the commit `sha`, or at the main branch, whose answer has these findings, all of them good."""
        write(self.tmp, "answer.json", json.dumps({"findings": findings, "known": known}))
        done = json.loads(self.ok("review", "--answer", os.path.join(self.tmp, "answer.json"), "--json",
                                  *(("--sha", sha) if sha else ())))
        self.assertEqual(len(done["new"]), len(findings), done)

    def printed(self, *args, **kw):
        """The prompt. Printing it starts no model and keeps nothing, so it is no review either."""
        before = self.stored()
        provide(_FAKE["root"], [""], reply="{}")
        prompt = self.ok("review", "--print", *args, **kw)
        self.assertEqual(invocations(_FAKE["root"]), [])
        self.assertEqual(self.stored(), before)
        return prompt

    def assertOnly(self, expected, words, prompt):
        """Of these words, the prompt has the expected ones."""
        self.assertEqual(found(words, prompt), [word for word in words if word in expected])

    # ------------------------------------------------------------ a run of Claude
    def answers(self, answer, **how):
        """What Claude answers from now on, a text as it is and anything else as JSON; its calls are forgotten."""
        provide(_FAKE["root"], [""], reply=answer if isinstance(answer, str) else json.dumps(answer), **how)

    def asked(self):
        """The one call in which Claude got a prompt since `answers`."""
        calls = [call for call in invocations(_FAKE["root"]) if call.get("query") is True]
        self.assertEqual(len(calls), 1, "how often Claude was asked")
        return calls[0]

    def state(self):
        """What is stored but for `last_run`: the findings and the reviewed commit."""
        return {key: value for key, value in json.loads(self.stored() or '{"findings": []}').items()
                if key != "last_run"}

    def assertRan(self, now, outcome):
        """The last run was at `now`, had this outcome, and a reason only when it failed; the reason."""
        last = json.loads(self.stored() or "{}").get("last_run", {})
        self.assertEqual({key: last.get(key, "missing") for key in ("at", "outcome")}, {"at": now, "outcome": outcome})
        reason = last.get("reason", "missing")
        if outcome == "failed":
            self.assertIsInstance(reason, str)
        else:
            self.assertIsNone(reason)
        return reason

    def assertReviews(self, now, *args, answer=NOTHING, **env):
        """`review` asks Claude once and keeps its answer; the prompt."""
        self.answers(answer)
        self.ok("review", *args, HARNESS_NOW=now, **env)
        prompt = self.asked()["stdin"]
        self.assertRan(now, "reviewed")
        return prompt

    def assertSkips(self, now, outcome):
        """`review --due` says so in one line, starts no model and changes nothing else."""
        self.answers(NOTHING)
        before = self.state()
        p = self.run_tool("review", "--due", HARNESS_NOW=now)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len((p.stdout + p.stderr).strip().splitlines()), 1, p.stdout + p.stderr)
        self.assertIn(outcome, p.stdout)
        self.assertEqual(invocations(_FAKE["root"]), [])
        self.assertRan(now, outcome)
        self.assertEqual(self.state(), before)

    def assertFails(self, now, about, *args, **env):
        """`review --json` exits 1, says why, which is `about` this, and stores nothing but that."""
        before = self.state()
        p = self.run_tool("review", "--json", *args, HARNESS_NOW=now, **env)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
        self.assertRegex(p.stderr, about)
        reason = self.assertRan(now, "failed")
        self.assertRegex(reason, about)
        self.assertTrue(p.stdout.strip(), f"no JSON on stdout, only {p.stderr.strip()!r} on stderr")
        data = json.loads(p.stdout)
        self.assertEqual((data.get("outcome"), data.get("reason")), ("failed", reason))
        self.assertEqual(self.state(), before)

    def project(self):
        """What a review must leave as it is."""
        return [git(self.repo, *args) for args in (("symbolic-ref", "HEAD"), ("for-each-ref",),
                                                   ("status", "--porcelain"), ("diff", "HEAD"))]

    def leftovers(self):
        """The commands of the processes that a run left: each has the scripted Claude's path in it."""
        p = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True, check=True, timeout=20)
        return [line for line in p.stdout.splitlines() if _FAKE["claude"] in line]

    def test_a_review_stores_proven_findings(self):
        start = git(self.repo, "rev-parse", "HEAD")
        self.board(ticket(901, "ticket_title"))
        hello = f"{APP}:1", "print('hello')"
        self.review(finding("ended_title", ON_PAGE, hello, kind="rule"))
        before = self.stored()
        answer = {"findings": [finding("proven_title", ON_PAGE, hello),
                               finding("wrong_title", ON_PAGE, (hello[0], "print('goodbye')"))],
                  "known": [{"number": 1, "holds": False, "why": "It is right now."}]}
        write(self.repo, APP, "draft = 1\n")      # the quote is in the commit, not in the working file
        write(self.repo, "notes.txt", "mine\n")
        prompt, project = self.printed(), self.project()

        listing, log = os.path.join(self.tmp, "listing.json"), os.path.join(self.tmp, "gh.log")
        self.answers(answer, during={"args": [sys.executable, "-c", LISTING, listing], "env": environment(self.home)})
        self.started = False      # a real process
        out = self.ok("review", HARNESS_NOW=clock(0), FAKEGH_LOG=log)
        for count in ("1 new", "1 closed", "1 refused"):
            self.assertRegex(out, rf"\b{count}\b")
        rows = json.loads(self.ok("list", "--json"))["findings"]
        self.assertEqual([(row["number"], row["title"], row["sha"]) for row in rows], [(2, "proven_title", start)])
        self.assertRan(clock(0), "reviewed")
        after = self.state()
        self.assertEqual(after["reviewed"], {"sha": start, "at": clock(0)})

        call = self.asked()
        self.assertTrue(call["stdin"].strip() == prompt.strip(), "Claude did not get what --print shows")
        self.assertEqual([option(call["args"], flag) for flag in ("--tools", "--model", "--effort")],
                         ["", "opus", "high"])
        self.assertNotIn("ANTHROPIC_API_KEY", call["env"])
        with open(listing, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), [], "Claude's folder is not empty")
        self.assertFalse(call["cwd"].startswith(self.repo), call["cwd"])
        self.assertFalse(os.path.exists(call["cwd"]), "the run left its folder behind")
        self.assertEqual(self.project(), project)
        calls = [entry["argv"] for entry in fakegh.log_entries(log)]
        self.assertTrue(calls, "gh was not asked for the tickets")
        self.assertEqual([argv for argv in calls if not fakegh.is_world_read(argv)], [])

        def again(*args, **kw):
            with open(self.file, "wb") as fh:
                fh.write(before)
            data = json.loads(self.ok("review", "--json", *args, HARNESS_NOW=clock(0), **kw))
            self.assertEqual(self.state(), after)
            return data

        # The same answer from a file is stored the same, and so is one in a code fence, as models like to give it.
        write(self.tmp, "answer.json", json.dumps(answer))
        done = again("--answer", os.path.join(self.tmp, "answer.json"))
        self.answers(f"Here it is.\n\n```json\n{json.dumps(answer, indent=2)}\n```")
        data = again("--repo", self.repo, cwd=self.tmp)
        self.asked()
        expected = {**done, "outcome": "reviewed", "reason": None}
        self.assertEqual({key: data.get(key, "missing") for key in expected}, expected)

    def test_an_unchanged_project_starts_no_model(self):
        self.assertReviews(clock(0), "--due")      # there was no review yet, so it is due
        self.assertSkips(clock(1), "unchanged")
        data = json.loads(self.ok("review", "--due", "--json", HARNESS_NOW=clock(2)))
        self.assertEqual((data.get("outcome"), data.get("reason", "missing")), ("unchanged", None))
        # The main branch counts, not what is checked out or edited.
        git(self.repo, "switch", "-q", "-c", "side")
        commit(self.repo, "Work on a branch", {APP: "side_code = 1\n"})
        write(self.repo, APP, "draft_code = 1\n")
        self.assertSkips(clock(3), "unchanged")
        self.assertReviews(clock(4))
        self.assertEqual(self.state()["reviewed"]["at"], clock(4))

        git(self.repo, "switch", "-q", "--discard-changes", "main")
        sha = commit(self.repo, "Change the program", {APP: "main_code = 1\n"})
        git(self.repo, "switch", "-q", "side")
        words = ["main_code", "side_code", "draft_code"]
        self.assertOnly(["main_code"], words, self.assertReviews(clock(5), "--due"))
        self.assertEqual(self.state()["reviewed"], {"sha": sha, "at": clock(5)})
        self.assertSkips(clock(6), "unchanged")

    def test_no_page_or_off_is_skipped(self):
        """What is only on another branch, which is checked out here, or in the environment does not count."""
        commit(self.repo, "Take the page away", {ENTRY: None})
        git(self.repo, "switch", "-q", "-c", "side")
        commit(self.repo, "Write a page", {ENTRY: PAGE, SETTINGS: settings(**OFF)})
        self.assertSkips(clock(0), "no page")
        self.answers(NOTHING)
        p = self.run_tool("review", HARNESS_NOW=clock(1))
        self.assertEqual((p.returncode, len(p.stderr.strip().splitlines())), (1, 1), p.stdout + p.stderr)
        self.assertEqual(invocations(_FAKE["root"]), [])
        self.assertEqual(self.state(), {"findings": []})
        self.assertEqual(json.loads(self.stored())["last_run"]["at"], clock(1))

        git(self.repo, "switch", "-q", "main")
        commit(self.repo, "Bring the page back", {ENTRY: PAGE})
        git(self.repo, "switch", "-q", "side")
        self.assertReviews(clock(2), "--due", **OFF)
        git(self.repo, "switch", "-q", "main")
        commit(self.repo, "Turn the review off", {SETTINGS: settings(**OFF)})
        write(self.repo, SETTINGS, settings())
        self.assertSkips(clock(3), "off")
        commit(self.repo, "Turn it on", {SETTINGS: settings(HARNESS_GOLDEN_REVIEW="on")})
        write(self.repo, SETTINGS, settings(**OFF))
        self.assertReviews(clock(4), "--due")

    def test_a_failed_review_is_tried_again(self):
        good = finding("proven_title", ON_PAGE, (f"{APP}:1", "print('hello')"))
        words = ["alpha_text", "bravo_text"]
        start = commit(self.repo, "Add two files", {"src/a.py": "alpha_text = 1\n", "src/b.py": "bravo_text = 1\n"})
        self.assertFails(clock(0), "(?i)claude", "--due", HARNESS_CLAUDE=os.path.join(self.tmp, "missing"))
        self.assertEqual(self.state(), {"findings": []})

        self.review(sha=start)
        sha = commit(self.repo, "Change one", {"src/b.py": "bravo_text = 2\n"})
        bad = {"findings": [good, {**good, "kind": "typo"}], "known": []}
        for minute, (name, answer, mode, about) in enumerate((
                ("no JSON", "Nothing to report today.", "ok", "JSON"),
                ("a bad finding after a good one", bad, "ok", "kind"),
                ("Claude ends with an error", NOTHING, "native-error", "."),
                ("over its time limit", NOTHING, "hang", "(?i)time")), 1):
            with self.subTest(name):
                self.answers(answer, mode=mode)
                self.assertFails(clock(minute), about, "--due", *(("--timeout", "1") if mode == "hang" else ()))
                if mode != "hang":      # that one may end before Claude has the prompt
                    self.assertOnly(["bravo_text"], words, self.asked()["stdin"])
        prompt = self.assertReviews(clock(10), "--due", answer={"findings": [good], "known": []})
        self.assertOnly(["bravo_text"], words, prompt)
        state = self.state()
        self.assertEqual((len(state["findings"]), state["reviewed"]), (1, {"sha": sha, "at": clock(10)}))

        # What goes wrong before Claude is asked is a failure too.
        self.answers(NOTHING)
        commit(self.repo, "Break the settings", {SETTINGS: '{"env": '})
        self.assertFails(clock(11), "(?i)settings", "--due")
        commit(self.repo, "Repair the settings", {SETTINGS: settings()})
        damaged = self.stored()[:-20]
        with open(self.file, "wb") as fh:
            fh.write(damaged)
        p = self.run_tool("review", "--due", HARNESS_NOW=clock(12))
        self.assertEqual((p.returncode, len(p.stderr.strip().splitlines())), (1, 1), p.stdout + p.stderr)
        self.assertEqual(self.stored(), damaged)
        self.assertEqual(invocations(_FAKE["root"]), [])

    def test_a_held_subscription_reviews_nothing(self):
        until = clock(30)
        write(self.home, ".claude/harness/budgets.json", json.dumps(
            {"subscription": {"exhausted_until": until, "reason": "weekly limit"}}))
        self.answers(NOTHING)
        for minute, args in enumerate(((), ("--due",))):
            with self.subTest(args=args):
                self.assertFails(clock(minute), until, *args)
                self.assertEqual(invocations(_FAKE["root"]), [])
        # When that time has passed the record of the hold is still there.
        self.assertReviews(clock(31), "--due")

    def test_a_late_review_leaves_nothing_running(self):
        self.answers(NOTHING, mode="hang")
        self.started = False      # a real process, so that whatever it leaves behind is on its own
        self.assertFails(clock(0), "(?i)time", "--timeout", "2")
        calls = invocations(_FAKE["root"])
        self.assertTrue(calls, "the scripted Claude never ran")
        # It would end itself only 15 seconds after its answer.
        self.assertTrue(wait_for(lambda: not self.leftovers(), timeout=5), "Claude still runs")
        self.assertEqual([call["cwd"] for call in calls if os.path.exists(call["cwd"])], [])

    def test_what_changes_while_claude_works(self):
        """A finding is dropped and the main branch moves on: the answer is about the commit that Claude was sent."""
        known = finding("dropped_title", ON_PAGE, (f"{ENTRY}:1", "# Golden"), kind="disagree")
        new = finding("new_title", ON_PAGE, (f"{APP}:1", "first_code = 1"))
        before = git(self.repo, "rev-parse", "HEAD")
        self.review(known)
        start = commit(self.repo, "Change the program", {APP: "first_code = 1\n"})
        write(self.repo, APP, "second_code = 1\n")
        meanwhile = [[sys.executable, TOOL, "drop", "1", "--why", "on purpose", "--repo", self.repo],
                     [gitrepo_support.GIT, "-C", self.repo, "commit", "-q", "-a", "-m", "Change it meanwhile"]]
        self.answers({"findings": [known, new], "known": [{"number": 1, "holds": True, "why": "Still so."}]},
                     during={"args": [sys.executable, "-c", COMMANDS, json.dumps(meanwhile)],
                             "env": environment(self.home)})
        self.ok("review", HARNESS_NOW=clock(0))
        words = ["first_code", "second_code"]
        self.assertOnly(["first_code"], words, self.asked()["stdin"])
        rows = json.loads(self.ok("list", "--all", "--json"))["findings"]
        self.assertEqual([(row["title"], row["state"], row["sha"]) for row in rows],
                         [("dropped_title", "dropped", before), ("new_title", "open", start)])
        self.assertEqual(self.state()["reviewed"], {"sha": start, "at": clock(0)})
        # So the next review is due, and gets what came meanwhile.
        self.assertOnly(["second_code"], ["second_code"], self.assertReviews(clock(1), "--due"))

    # ------------------------------------------------------------ the parts
    def test_print_has_documents_code_and_tickets(self):
        hidden = {"DEPLOY_TOKEN": "token_value", "API_KEY_FILE": "key_value", "SECRET_SALT": "salt_value",
                  "DB_PASSWORD": "password_value"}
        commit(self.repo, "Describe the project", {
            ENTRY: "# Golden\n\nThe entry_text.\nIt runs at six.\n", RULES: "# Rules\nThe rules_text.\n",
            DESIGN: "# Design\n\n\n\nThe design_text.\n", APP: "START = 'seven'\n\n\n\n\napp_text = True\n",
            SETTINGS: settings(HARNESS_GOLDEN_DOCS=DESIGN, CLAUDE_VERIFY_CMD="make setting_text", **hidden)})
        # The body is cut at 2,000 characters, which are more bytes here.
        self.board(ticket(901, "ticket_title", "é" * 1900 + " body_text " + "x" * 109 + "body_end"),
                   ticket(902, "A closed one", "closed_body", "CLOSED"),
                   ticket(903, "A pull request", "pull_body", pull_request=True))
        proof = (f"{ENTRY}:4", "It runs at six."), (f"{APP}:1", "START = 'seven'")
        self.review(finding("dropped_title", *proof), finding("closed_title", *proof, kind="rule"),
                    finding("open_title", *proof, kind="decision"))
        self.ok("drop", "1", "--why", "on purpose")
        self.review(known=[{"number": 2, "holds": False, "why": "It is right now."}])

        self.started = False      # a real process
        prompt = self.printed()
        parts = ["entry_text", "rules_text", "design_text", "setting_text", "ticket_title", "body_text", "open_title",
                 "app_text"]
        self.assertEqual(found([*parts, "dropped_title"], prompt), [*parts, "dropped_title"])
        self.assertEqual(sorted(parts, key=prompt.index), parts)
        self.assertLess(prompt.index("body_text"), prompt.index("dropped_title"))
        self.assertLess(prompt.index("dropped_title"), prompt.index("app_text"))
        lines = {"entry_text": {3}, "rules_text": {2}, "design_text": {5}, "app_text": {6}}
        self.assertEqual({word: numbers(word, prompt) for word in lines}, lines)
        self.assertEqual(found(["body_end", "closed_body", "pull_body", *hidden.values()], prompt), [])

        task = prompt[:prompt.index("entry_text")]
        self.assertEqual([word for word in ANSWER if not re.search(rf"\b{word}\b", task)], [])
        self.assertIn("901", prompt)
        # An answer names a known finding by its number, and the open one is number 3.
        at = prompt.index("open_title")
        self.assertRegex(prompt[max(0, at - 300):at + 300], r"\b3\b")

        # It is the main branch's commit, whatever is checked out or edited: origin/main as last fetched, else main.
        main, side = [*parts, "dropped_title"], ["side_page", "side_code"]
        git(self.repo, "switch", "-q", "-c", "side")
        sha = commit(self.repo, "Say it on a branch", {ENTRY: "# Golden\n\nThe side_page.\n", APP: "side_code = 1\n"})
        write(self.repo, APP, "draft_code = 1\n")
        words = [*main, *side, "draft_code"]
        self.assertOnly(main, words, self.printed("--repo", self.repo, cwd=self.tmp))
        git(self.repo, "update-ref", "refs/remotes/origin/main", sha)
        self.assertOnly([word for word in words if word not in ("entry_text", "app_text", "draft_code")], words,
                        self.printed())

    # ------------------------------------------------------------ what must stay here
    def test_protected_files_are_never_sent(self):
        """An open finding names src/people.py, which must not let it out either."""
        commit(self.repo, "Add the people", {
            "src/people.py": "people_text = 1\nquoted_text = 2\n", SETTINGS: settings(GREETING=GITHUB)})
        self.review(finding("It names people", ON_PAGE, ("src/people.py:2", "quoted_text = 2")))
        words = {APP: "app_text", ".env": "env_text", "data/rows.py": "data_text", "vendor/lib.py": "vendor_text",
                 "src/server.key": "key_text", "src/login.py": "login_text"}
        commit(self.repo, "Add files of every kind", {
            **{path: f"{word} = 1\n" for path, word in words.items()},
            "src/login.py": f"login_text = 1\nkey = '{GITHUB}'\n", ".gitignore": "ignored.py\n"})
        drafts = {APP: "draft_text", "src/new.py": "new_text", "src/staged.py": "staged_text",
                  "src/ignored.py": "ignored_text"}
        for path, word in drafts.items():
            write(self.repo, path, f"{word} = 1\n")
        git(self.repo, "add", "src/staged.py")
        self.board(ticket(901, f"The title has {GITHUB}"), ticket(902, "Its body has one", f"It is\n{GITHUB}\n"),
                   ticket(903, "The cut goes through one", "x" * 1980 + f" {GITHUB} is the key"))

        people = {"people_text", "quoted_text"}
        every = [*people, *words.values(), *drafts.values(), GITHUB[:10]]

        def assert_sent(name, expected, **env):
            with self.subTest(name):
                self.assertOnly(expected, every, self.printed(**env))

        private = "src/people.py"
        assert_sent("no path is private", {"app_text", *people})
        assert_sent("the environment says so", {"app_text"}, HARNESS_SENSITIVE_PATHS=private)
        write(self.repo, SETTINGS, settings(HARNESS_SENSITIVE_PATHS=private))
        assert_sent("the settings of the working tree say so", {"app_text"})
        git(self.repo, "commit", "-q", "-m", "Protect the people", "--", SETTINGS)
        write(self.repo, SETTINGS, settings())
        assert_sent("only the committed settings say so", {"app_text"})

    def test_a_protected_golden_document_is_left_out(self):
        secret = f"\nkey = '{GITHUB}'\n"
        texts = {ENTRY: "# Golden\n\nentry_text\n", RULES: "rules_text\n", DESIGN: "design_text\n",
                 "docs/private.md": "private_text\n", "data/notes.md": "notes_text\n", APP: "app_text = 1\n"}
        commit(self.repo, "Add the documents", {
            **texts, SETTINGS: settings(HARNESS_GOLDEN_DOCS="docs/*.md,data/*.md")})
        every = ["entry_text", "rules_text", "design_text", "private_text", "notes_text", "app_text", GITHUB]

        self.assertOnly(set(every) - {"notes_text", GITHUB}, every, self.printed())
        prompt = self.printed(HARNESS_SENSITIVE_PATHS="docs/priv*")
        self.assertOnly({"entry_text", "rules_text", "design_text", "app_text"}, every, prompt)
        self.assertEqual(found(["docs/private.md"], prompt), ["docs/private.md"])
        for path, word in ((ENTRY, "entry_text"), (RULES, "rules_text")):
            with self.subTest("its path is protected", path=path):
                self.assertOnly(set(every) - {"notes_text", GITHUB, word}, every,
                                self.printed(HARNESS_SENSITIVE_PATHS=path))

        commit(self.repo, "Write a key down", {path: texts[path] + secret for path in (RULES, DESIGN)})
        self.assertOnly({"entry_text", "private_text", "app_text"}, every, self.printed())
        commit(self.repo, "Write it somewhere else", {RULES: texts[RULES], ENTRY: texts[ENTRY] + secret})
        self.assertOnly({"rules_text", "private_text", "app_text"}, every, self.printed())

    def test_unreadable_settings_send_nothing(self):
        good = settings(CLAUDE_VERIFY_CMD="make setting_text")
        words = ["entry_text", "rules_text", "app_text", "setting_text"]
        commit(self.repo, "Describe the project", {
            ENTRY: "# Golden\n\nentry_text\n", RULES: "rules_text\n", APP: "app_text = 1\n", SETTINGS: good})
        no_tickets = self.printed()
        self.assertOnly(words, words, no_tickets)
        for name, broken in (("no JSON", good[:-1]), ("env is a list", '{"env": ["setting_text"]}'),
                             ("no object", '["setting_text"]')):
            commit(self.repo, "Break the settings", {SETTINGS: broken})
            for state in ("as committed", "repaired, but not committed"):
                with self.subTest(name, state=state):
                    if state != "as committed":
                        write(self.repo, SETTINGS, good)
                    p = self.run_tool("review", "--print")
                    self.assertEqual((p.returncode, p.stdout), (1, ""), p.stderr)
                    self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
                    self.assertRegex(p.stderr, "(?i)settings")
                    self.assertEqual(found(words, p.stderr), [])

        # Without the tickets the rest is there, and the prompt does not look as if there were none.
        commit(self.repo, "Repair the settings", {SETTINGS: good})
        self.board(readable=False)
        for name, env in (("gh fails", {}), ("there is no gh", {"HARNESS_GH": os.path.join(self.tmp, "missing")})):
            with self.subTest(name):
                prompt = self.printed(**env)
                self.assertOnly(words, words, prompt)
                self.assertTrue(prompt != no_tickets, "the prompt does not say that the tickets are missing")
                self.assertRegex(prompt[prompt.index("setting_text"):prompt.index("app_text")], "(?i)ticket")

    # ------------------------------------------------------------ which files
    def test_only_changed_files_after_a_review(self):
        every = ["alpha_text", "bravo_text", "charlie_text", "print('hello')"]
        start = commit(self.repo, "Add three files", {
            "src/a.py": "quoted = 1\nalpha_text = 1\n", "src/b.py": "bravo_text = 1\n",
            "src/c.py": "charlie_text = 1\n"})
        self.assertOnly(every, every, self.printed())      # no review yet: the files that changed last

        self.review(sha=start)
        commit(self.repo, "Change one", {"src/b.py": "bravo_text = 2\n"})
        self.assertOnly({"bravo_text"}, every, self.printed())
        commit(self.repo, "Change another and delete one", {"src/c.py": "charlie_text = 2\n", "src/old.py": None})
        prompt = self.printed()
        self.assertOnly({"bravo_text", "charlie_text"}, every, prompt)
        self.assertLess(prompt.index("charlie_text"), prompt.index("bravo_text"))

        # The file that an open finding names comes first; of its other one nothing is left.
        self.review(finding("It names a file", ON_PAGE, ("src/a.py:1", "quoted = 1"), ("src/old.py:1", "print('old')")),
                    sha=start)
        prompt = self.printed()
        self.assertOnly({"alpha_text", "bravo_text", "charlie_text"}, every, prompt)
        self.assertLess(prompt.index("alpha_text"), prompt.index("charlie_text"))
        self.assertLess(prompt.index("charlie_text"), prompt.index("bravo_text"))

        # The next review moves the commit on.
        self.review()
        self.assertOnly({"alpha_text"}, every, self.printed())

    # ------------------------------------------------------------ the limit
    def assertFits(self, prompt):
        self.assertLessEqual(len(prompt.encode()), LIMIT)
        self.assertEqual(found(["entry_text"], prompt), ["entry_text"])

    def test_the_limit_names_what_is_left_out(self):
        """Every review on the way leaves only what comes after it as changed."""
        commit(self.repo, "Set it up", {ENTRY: "# Golden\n\nentry_text\n",
                                        SETTINGS: settings(HARNESS_GOLDEN_DOCS="docs/*.md")})
        self.review()

        def source(word, size=40_000):
            return sized(f"{word}_start = 1\n# ", size, f"\n{word}_end = 1\n")

        older, newer = [f"old_{n:02}" for n in range(30)], [f"new_{n:02}" for n in range(20)]
        for message, names in (("Add many files", older), ("Add more", newer), ("Add the last", ["last"])):
            commit(self.repo, message, {f"src/{name}.py": source(name) for name in names})
        prompt = self.printed()
        self.assertFits(prompt)
        self.assertGreater(len(prompt.encode()), LIMIT * 2 // 3)
        sent = [name for name in (*older, *newer, "last") if f"{name}_start" in prompt]
        self.assertIn("last", sent)
        self.assertEqual([name for name in sent if f"{name}_end" not in prompt or name in older], [])
        left = [name for name in (*older, *newer) if name not in sent]
        self.assertTrue(re.search(rf"\b{len(left)}\b", prompt), f"the prompt does not say that it left out {len(left)}")
        self.assertEqual(len(found([f"src/{name}.py" for name in left], prompt)), MOST_PATHS)

        with self.subTest("the numbers of many short lines"):
            self.review()
            names = [f"short_{n}" for n in range(10)]
            commit(self.repo, "Add short lines", {f"src/{name}.py": f"{name}_start = 1\n" + "#\n" * 20_000
                                                  for name in names})
            prompt = self.printed()
            self.assertFits(prompt)
            self.assertTrue(found([f"{name}_start" for name in names], prompt))
            self.assertEqual(len(found([f"src/{name}.py" for name in names], prompt)), len(names))

        with self.subTest("many tickets"):
            self.review()
            self.board(*(ticket(1000 + n, f"ticket_{n:03}", "€" * 2000) for n in range(400)))
            prompt = self.printed()
            self.assertFits(prompt)
            self.assertTrue(found([f"ticket_{n:03}" for n in range(400)], prompt))

        with self.subTest("many documents"):
            self.board()
            names = [f"part_{n:02}" for n in range(15)]
            commit(self.repo, "Add documents", {f"docs/{name}.md": sized(f"# Part\n\n{name}_start\n", WHOLE - 1000)
                                                for name in names})
            self.review()
            prompt = self.printed()
            self.assertFits(prompt)
            self.assertTrue(found([f"{name}_start" for name in names], prompt))
            self.assertEqual(len(found([f"docs/{name}.md" for name in names], prompt)), len(names))

        with self.subTest("CLAUDE.md alone is over it"):
            commit(self.repo, "Write everything down", {RULES: sized("# Rules\n\n", LIMIT + 50_000)})
            self.assertFits(self.printed())

    def test_a_large_document_is_sent_by_section(self):
        filler = "€" * 7_000      # 21,000 bytes
        large = "\n".join(["# Large", "", "## Jobs", "jobs_text is about `src/b.py`.", "```", "## no heading", "```",
                           "after_text", filler, "## Times", "A line that goes.", "times_text", filler,
                           "## Pages", "pages_text is about `src/a.py`.", filler, ""])
        small = sized("# Small\n\n## First\nfirst_text\n", WHOLE, "\n## Last\nlast_text\n")
        self.assertEqual((len(small.encode()), len(large) < WHOLE < len(large.encode())), (WHOLE, True))
        commit(self.repo, "Add two documents", {
            "docs/large.md": large, "docs/small.md": small, "src/a.py": "alpha = 1\n", "src/b.py": "bravo = 1\n",
            SETTINGS: settings(HARNESS_GOLDEN_DOCS="docs/*.md")})
        self.review()
        commit(self.repo, "Change a file", {"src/b.py": "bravo = 2\n"})

        every = ["first_text", "last_text", "jobs_text", "after_text", "times_text", "pages_text"]
        whole = {"first_text": line_of("first_text", small), "last_text": line_of("last_text", small)}

        def assert_sections(document, *words):
            prompt = self.printed()
            self.assertOnly({*whole, *words}, every, prompt)
            self.assertEqual({word: numbers(word, prompt) for word in (*whole, *words)},
                             {**{word: {line} for word, line in whole.items()},
                              **{word: {line_of(word, document)} for word in words}})

        assert_sections(large, "jobs_text", "after_text")
        # A section that lost a line has changed; the one below it has only moved.
        shorter = large.replace("A line that goes.\n", "")
        commit(self.repo, "Take a line out", {"docs/large.md": shorter})
        assert_sections(shorter, "jobs_text", "after_text", "times_text")


if __name__ == "__main__":
    unittest.main()
