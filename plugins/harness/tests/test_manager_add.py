"""Tests for `harness-manager add` and `harness-manager start` (ticket #917): a task the owner typed in the manager chat
becomes a background chat in its project, or waits for a place on this machine.

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_add.py

The fixtures of the list and of a transcript are in manager_support.py. The commands run in the manager chat CHAT, whose
session id is in `tool_env` and whose transcript `types` writes. `watched_claude` stands in front of work_support's fake
`claude`. `starts` are the background sessions that it started, `tasks` the stored tasks.
"""

from __future__ import annotations

import itertools
import json
import os
import shutil
import sys
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from manager_support import (  # noqa: E402
    NOW, ManagerTest, ago, ahead, answered, chat, sections, session_id, setUpModule, squeezed, strings,
    tearDownModule, tool_result, typed)
from work_support import AUTODISPATCH, BINS, executable, read_text, routed_bins, write  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

CHAT = "e0000001"       # the manager chat's short id
PLAN = "/harness:plan --no-interview "
DARK, SORT = "add a dark mode", "sort the exports by date"
BOTH = f"In alpha please {DARK} and {SORT}."
UNCONFIRMED = "not confirmed, please type it again"
OLDER = r"(?i)\bolder message\b"
NO_PLACE = r"(?i)\b(places?|workers?|capacity|slots?|limit|full)\b"

# In front of the routed fake `claude`. Each `agents` and `--bg` call adds one line to <FAKECLAUDE_LOG>.watched: whether
# another process held the dispatch lock then ("held", "free", or "none" before the lock is there), and the files of the
# stored tasks. The call that FAKECLAUDE_FAIL names fails. With FAKECLAUDE_TOGETHER=N, `agents` answers once N processes
# have asked (or after five seconds), so that none of them has seen what another one starts. Every session that starts
# has an id of its own: c0000001, c0000002, ...
WATCHED_CLAUDE = """#!{python} -IS
import fcntl, glob, json, os, sys, time
argv, log, home = sys.argv[1:], os.environ["FAKECLAUDE_LOG"], os.path.join(os.environ["HOME"], ".claude", "harness")
call = "agents" if argv[:1] == ["agents"] else "--bg" if "--bg" in argv else None
if call:
    lock = "none"
    if os.path.exists(os.path.join(home, "dispatch.lock")):
        with open(os.path.join(home, "dispatch.lock"), "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock = "free"
            except BlockingIOError:
                lock = "held"
    tasks = {{}}
    for path in glob.glob(os.path.join(home, "manager", "tasks", "*.json")):
        with open(path, encoding="utf-8") as fh:
            tasks[os.path.basename(path)] = fh.read()
    with open(log + ".watched", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"call": call, "lock": lock, "tasks": tasks}}) + "\\n")
    if os.environ.get("FAKECLAUDE_FAIL") == call:
        sys.exit("Error: the supervisor is not reachable")
together = int(os.environ.get("FAKECLAUDE_TOGETHER") or 0)
if call == "agents" and together:
    open(log + ".asked.%d" % os.getppid(), "a").close()
    end = time.monotonic() + 5
    while len(glob.glob(glob.escape(log) + ".asked.*")) < together and time.monotonic() < end:
        time.sleep(0.01)
if call == "--bg":
    n = 1
    while True:
        try:
            os.mkdir(log + ".session.%d" % n)
            break
        except FileExistsError:
            n += 1
    os.environ["FAKECLAUDE_BG_ID"] = "c%07d" % n
os.execv({claude!r}, [{claude!r}] + argv)
"""


def watched_claude():
    """The path of WATCHED_CLAUDE, made once per module beside setUpModule's bins."""
    path = os.path.join(BINS["root"], "watchedbin", "claude")
    if not os.path.exists(path):
        executable(path, WATCHED_CLAUDE.format(python=sys.executable, claude=os.path.join(routed_bins(), "claude")))
    return path


def pasted(text, opened=1, closed=1):
    """Pasted text in a typed message, as a transcript holds it."""
    return f'<pasted_content id="{opened}">{text}</pasted_content id="{closed}">'


class ManagerAdd(ManagerTest):
    PROJECTS = {"alpha": None, "beta": {AUTODISPATCH: "1"}}
    machine_max = "99"      # a test of the limit sets its own

    def setUp(self):
        super().setUp()
        self.claude = watched_claude()
        self.tool_env = {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli",
                         "CLAUDE_CODE_SESSION_ID": session_id(CHAT)}
        self.messages, self.ids = [], itertools.count(1)

    # ----------------------------------------------------------- the manager chat
    def types(self, text):
        """The owner types `text` in the manager chat, after all he typed there before; the id of the message."""
        n = next(self.ids)
        self.messages.append(typed(text, ahead(minutes=-30, seconds=n), f"u-{n}"))
        self.transcript(CHAT, *self.messages)
        return f"u-{n}"

    def add(self, words, project="alpha", kind="--code"):
        return self.manager("add", "--project", project, kind, "--words", words)

    def added(self, words, project="alpha", kind="--code"):
        """What an `add` that must succeed prints, warnings included."""
        p = self.add(words, project, kind)
        self.assertEqual(p.returncode, 0, f"add {words!r} for {project}: {p.stdout}{p.stderr}")
        return p.stdout + p.stderr

    def refused(self, words, project="alpha"):
        """The one line of an `add` that is refused: it starts and stores nothing."""
        before = self.started(), len(self.tasks())
        p = self.add(words, project)
        line = (p.stdout + p.stderr).strip()
        self.assertEqual((p.returncode, len(line.splitlines())), (1, 1), f"add {words!r} for {project}: {line}")
        self.assertEqual((self.started(), len(self.tasks())), before)
        return line

    # ----------------------------------------------------------- what it started and stored
    def starts(self):
        """The calls that started a background session, in order."""
        return [call for call in self.claude_calls() if "--bg" in call["argv"]]

    def started(self):
        """(project, prompt) of each background session that was started, in order."""
        return [(self.project_of(call["cwd"]), call["argv"][-1]) for call in self.starts()]

    def watched(self, call):
        """What WATCHED_CLAUDE noted at each `call`."""
        lines = [json.loads(line) for line in read_text(self.claude_log + ".watched").splitlines()]
        return [line for line in lines if line["call"] == call]

    def task_path(self, name=""):
        return os.path.join(self.state, "tasks", name)

    def tasks(self):
        names = sorted(os.listdir(self.task_path())) if os.path.isdir(self.task_path()) else []
        return [self.read_json(self.task_path(name)) for name in names if name.endswith(".json")]

    def states(self):
        """{words: state} of the stored tasks."""
        return {task["words"]: task["state"] for task in self.tasks()}

    def store(self, task, state, at, words=DARK, project="alpha", bg_id=None):
        """The file of a code task, as `add` leaves it."""
        write(self.task_path(f"{task}.json"), json.dumps({
            "project": project, "path": os.path.realpath(self.projects[project]), "kind": "code", "words": words,
            "message": f"m-{task}", "at": at, "state": state, "bg_id": bg_id, "plan": None, "result": None}))

    def only_row(self, data, section, words):
        """The one row of a `list --json` that has the words: it is in this section, for alpha."""
        found = [(key, row) for key in ("needs_you", "running", "next", "done", "proposals") for row in data[key]
                 if words in " ".join(strings(row))]
        self.assertEqual([(key, row["project"]) for key, row in found], [(section, "alpha")], data)
        return found[0][1]

    def dispatched(self, *args):
        """The tickets of beta that were started, once `harness-work dispatch` ran there from a terminal."""
        env = {name: value for name, value in self.at(NOW).items() if not name.startswith("CLAUDE")}
        p = self.work("dispatch", *args, "--json", cwd=self.projects["beta"], env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return [ticket for project, ticket in self.launches() if project == "beta"]

    def pressure(self, level):
        """What macOS says of its memory from now on: 1 normal, 4 critical."""
        self.tool_env["FAKESYSCTL_LEVELS"] = write(os.path.join(self.tmp, "pressure"), f"{level}\n")

    # ----------------------------------------------------------- add
    def test_add_starts_a_planning_chat_with_his_words(self):
        alpha = os.path.realpath(self.projects["alpha"])
        message = self.types("In alpha please add a dark mode.")
        out = self.added(DARK)
        self.assertEqual(self.started(), [("alpha", PLAN + DARK)])
        call = self.starts()[0]
        self.assertEqual(os.path.realpath(call["cwd"]), alpha)
        self.assertEqual(call["argv"][call["argv"].index("--permission-mode") + 1], "auto")
        for part in ("alpha", DARK, "c0000001"):
            self.assertIn(part, out)
        self.assertEqual(len(self.tasks()), 1)
        self.assertHas(self.tasks()[0], project="alpha", path=alpha, kind="code", words=DARK, message=message,
                       state="started", bg_id="c0000001")
        self.assertEmpty(self.listing(), "next")

        # A plain task: the same brief each time, and the words. He typed the second ones over two lines.
        self.types("Look at the logs of beta and sort  the\n  old papers by date")
        briefs = []
        for words in ("Look at the logs", "sort the old papers by date"):
            self.added(words, "beta", "--task")
            project, prompt = self.started()[-1]
            prompt = " ".join(prompt.split())
            self.assertEqual(project, "beta")
            self.assertIn(words, prompt)
            self.assertFalse(prompt.startswith(("/", words)), prompt)
            briefs.append(prompt.replace(words, "WORDS"))
        self.assertEqual(briefs[0], briefs[1])
        self.assertEqual(len(self.starts()), 3)

    def test_add_refuses_words_he_did_not_type(self):
        """Each row: his message, words that are refused, and words of the same message that start a chat."""
        light, old = "add a light mode", "delete the old exports"
        # What Claude, a tool and another agent wrote is not typed, and what he typed in another chat is not typed here.
        others = [*answered("1", ago(minutes=50), f"Shall I {light}?"),
                  {**tool_result(ago(minutes=49)), "toolUseResult": light},
                  typed(light, ago(minutes=1), "p-1", kind="peer"),
                  typed(light, ago(minutes=1), "p-2", queued=True, kind="task-notification")]
        self.transcript("e0000002", typed(light, ago(minutes=1), "o-1"))
        for name, message, wrong, right in (
                ("words he did not type", f"In alpha please {DARK}.", light, DARK),
                ("the first word is cut", f"In alpha please {DARK}.", "dd a dark", "add a dark"),
                ("the last word is cut", f"In alpha please {DARK}.", "add a dar", "a dark mode"),
                ("no word at all", f"In alpha please {DARK}.", " ", DARK),
                ("pasted", f"The log says {pasted(light)} so {DARK}", light, DARK),
                ("pasted, with the end of another block in it", f"{DARK} {pasted('a log', 1, 2)} {light}", light, DARK),
                ("pasted, without an end", f'{DARK} <pasted_content id="1">a log\n{light}', light, DARK),
                ("not", f"do not {old}", old, f"do not {old}"),
                ("not, on the line before", f"do not\n  {old}", old, f"not {old}"),
                ("don't", f"Don't {old}", old, f"Don't {old}"),
                ("don't, with a curly apostrophe", f"Don\u2019t {old}", old, f"Don\u2019t {old}"),
                ("a part of don't", f"Don't {old}", f"t {old}", f"Don't {old}"),
                ("never", f"Never {old}", old, f"Never {old}"),
                ("no", "There are no new exports", "new exports", "no new exports"),
                ("without", "Clean up without deleting the exports", "deleting the exports", "Clean up"),
                ("a negation that is not directly before the words",
                 f"Do not wait for me. For the casino {DARK}", light, DARK)):
            with self.subTest(name):
                self.messages = list(others)
                self.types(message)
                self.assertNotRegex(self.refused(wrong), OLDER)
                count = len(self.starts())
                self.added(right)
                self.assertEqual(self.started()[count:], [("alpha", PLAN + right)])

    def test_the_newest_message_counts(self):
        light = "add a light mode"
        for i, (older, newer, in_order) in enumerate(itertools.product((False, True), repeat=3)):
            with self.subTest(older_queued=older, newer_queued=newer, in_order=in_order):
                entries = [typed(f"In alpha please {light}.", ago(minutes=20), f"old-{i}", older),
                           typed(f"In alpha please {DARK}.", ago(minutes=10), f"new-{i}", newer)]
                self.transcript(CHAT, *(entries if in_order else entries[::-1]))
                self.assertRegex(self.refused(light), OLDER)
                self.assertNotRegex(self.refused("add a red mode"), OLDER)
                count = len(self.starts())
                self.added(DARK)
                self.assertEqual(self.started()[count:], [("alpha", PLAN + DARK)])

    def test_one_stretch_of_words_starts_one_chat(self):
        self.types(BOTH)
        self.added(DARK)
        first = [("alpha", PLAN + DARK)]
        self.assertEqual(self.started(), first)
        for words in (DARK, "a dark mode", f"please\n{DARK}", "dark mode and sort the exports"):
            with self.subTest(words):
                self.assertTrue(self.added(words).strip(), "add does not say that it started nothing")
                self.assertEqual(self.started(), first)
                self.assertEqual(len(self.tasks()), 1)
        # Other words of the message, the same ones for another project, and the same ones typed again.
        self.added(SORT)
        self.added(DARK, "beta")
        self.types(BOTH)
        self.added(DARK)
        self.assertEqual(self.started(), [*first, ("alpha", PLAN + SORT), ("beta", PLAN + DARK), *first])

    def test_add_works_only_in_the_manager_chat(self):
        self.types(BOTH)
        here = self.tool_env
        job = os.path.join(self.home, ".claude", "jobs", CHAT)
        for name, env in (
                ("a background session", {**here, "CLAUDE_JOB_DIR": job}),
                ("a headless run", {**here, "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}),
                ("no session id", {k: v for k, v in here.items() if k != "CLAUDE_CODE_SESSION_ID"}),
                ("a terminal", {}),
                ("a session without a transcript", {**here, "CLAUDE_CODE_SESSION_ID": session_id("e0000009")})):
            with self.subTest(name):
                self.tool_env = env
                self.refused(DARK)
        self.tool_env = here
        with self.subTest("an unknown project"):
            self.refused(DARK, "gamma")
        with self.subTest("a project on hold"):
            self.ok("hold", "alpha")
            self.refused(DARK)
        self.ok("release", "alpha")
        self.added(DARK)
        self.assertEqual(self.started(), [("alpha", PLAN + DARK)])

    # ----------------------------------------------------------- the places of this machine
    def test_manager_chats_count_as_workers(self):
        alpha, one = self.projects["alpha"], [("alpha", PLAN + DARK)]
        for name, fails in (("Claude lists the chat", ""), ("Claude does not list its sessions", "agents")):
            with self.subTest(name):
                self.setUp()
                self.machine_settings(HARNESS_MACHINE_MAX="2")
                self.tool_env["FAKECLAUDE_FAIL"] = fails
                # A ticket run takes a place, a chat that the manager did not start takes none.
                others = [self.session_of(self.run_of("alpha", 40, ago(hours=1))), chat("d0000001", "working", alpha)]
                self.sessions(*others)
                self.types(BOTH)
                self.added(DARK)
                self.assertEqual(self.started(), one)
                self.sessions(*others, chat("c0000001", "working", alpha))
                self.assertRegex(self.added(SORT), NO_PLACE)
                self.assertEqual(self.states(), {DARK: "started", SORT: "waiting"})
                self.ok("start")
                self.assertEqual(self.started(), one)
                data = self.listing()
                self.only_row(data, "next", SORT)
                self.assertEqual(data["footer"]["workers"], {"used": 2, "max": 2})
                self.board("beta", ready=(21,))
                self.assertEqual(self.dispatched(), [])
                self.assertEqual(self.dispatched("--all-projects"), [])
                self.assertEqual(self.started_in("beta"), [])

        # The chat waits for the owner, so its place is free.
        self.tool_env["FAKECLAUDE_FAIL"] = ""
        self.sessions(*others, chat("c0000001", "blocked", alpha))
        self.pressure(4)
        self.manager("start")
        self.assertEqual(self.started(), one, "at critical memory")
        self.pressure(1)
        self.ok("hold", "alpha")
        self.manager("start")
        self.assertEqual(self.started(), one, "on hold")
        self.ok("release", "alpha")
        self.ok("start")
        self.assertEqual(self.started(), [*one, ("alpha", PLAN + SORT)])
        self.assertEqual(self.states(), {DARK: "started", SORT: "started"})
        self.sessions(*others, chat("c0000001", "blocked", alpha), chat("c0000002", "working", alpha))
        self.assertEqual(self.dispatched(), [], "the second chat has the place")
        self.sessions(*others, chat("c0000001", "blocked", alpha), chat("c0000002", "blocked", alpha))
        self.assertEqual(self.dispatched(), [21], "both chats wait")

    def test_only_a_working_chat_takes_a_place(self):
        """One place, and a task that the manager started before: whether another one can start beside it."""
        self.machine_settings(HARNESS_MACHINE_MAX="1")
        for name, listed, state, minutes, fails, free in (
                ("its chat works", "working", "started", 60, "", False),
                ("its chat is at a question", "needs-input", "started", 60, "", True),
                ("its chat has ended", "done", "started", 60, "", True),
                ("Claude does not know its chat", None, "started", 60, "", True),
                ("its start is not confirmed yet", None, "starting", 4, "", False),
                ("its start was never confirmed", None, "starting", 6, "", True),
                ("Claude does not answer", "done", "started", 60, "agents", False),
                ("Claude does not answer, but the task has ended", "done", "ended", 60, "agents", True)):
            with self.subTest(name):
                shutil.rmtree(self.task_path(), True)
                self.tool_env["FAKECLAUDE_FAIL"] = fails
                self.sessions(*([chat("c0000077", listed, self.projects["alpha"])] if listed else []))
                self.store("a", state, ago(minutes=minutes), SORT, bg_id=None if state == "starting" else "c0000077")
                self.types(BOTH)
                count = len(self.starts())
                self.added(DARK)
                self.assertEqual(self.states()[DARK], "started" if free else "waiting")
                self.assertEqual(len(self.starts()) - count, int(free))

    def test_two_calls_at_once_take_one_place(self):
        """Two `add` calls that both ask Claude before either has started a chat."""
        for name, limit, words, states in (
                ("two tasks, one place", "2", (DARK, SORT), ["started", "waiting"]),
                ("one task twice", "9", (DARK, DARK), ["started"])):
            with self.subTest(name):
                self.setUp()
                self.machine_settings(HARNESS_MACHINE_MAX=limit)
                self.sessions(self.session_of(self.run_of("alpha", 40, ago(hours=1))))
                self.types(BOTH)
                self.tool_env["FAKECLAUDE_TOGETHER"] = "2"
                calls = [self.start("add", "--project", "alpha", "--code", "--words", text) for text in words]
                for call in calls:
                    out, err = call.communicate(timeout=60)
                    self.assertEqual(call.returncode, 0, out + err)
                self.assertEqual(len(self.starts()), 1)
                self.assertEqual(sorted(task["state"] for task in self.tasks()), states)
                self.assertEqual(self.states()[self.started()[0][1][len(PLAN):]], "started")

    # ----------------------------------------------------------- tasks that wait, and start
    def test_a_task_that_cannot_start_is_stored_and_listed(self):
        for name, reason, env, claude in (
                ("no free place", NO_PLACE, {}, None),
                ("critical memory", r"(?i)\b(memory|pressure)\b", {}, None),
                ("Claude refuses", "the supervisor is not reachable", {"FAKECLAUDE_FAIL": "--bg"}, None),
                ("Claude is not there", r"(?i)/nowhere/claude|no such file|not found", {}, "/nowhere/claude")):
            with self.subTest(name):
                self.setUp()
                if name == "no free place":
                    self.machine_settings(HARNESS_MACHINE_MAX="1")
                    self.sessions(self.session_of(self.run_of("beta", 40, ago(hours=1))))
                if name == "critical memory":
                    self.pressure(4)
                self.tool_env.update(env)
                self.claude = claude or self.claude
                self.types(BOTH)
                self.assertRegex(self.added(DARK), reason)
                self.assertEqual(self.started(), [])
                self.assertEqual(self.states(), {DARK: "waiting"})
                row = self.only_row(self.listing(), "next", DARK)
                lines = [line for line in map(squeezed, sections(self.ok("list"))["Next"]) if DARK in line]
                self.assertEqual([line.split()[0] for line in lines], [str(row["number"])], lines)
                self.assertIn("alpha", lines[0])
                self.assertIn(DARK, self.ok("show", str(row["number"])))
                self.added(DARK)        # a stored task has taken its words
                self.assertEqual(self.states(), {DARK: "waiting"})

                self.machine_settings(HARNESS_MACHINE_MAX="3")
                self.pressure(1)
                self.tool_env["FAKECLAUDE_FAIL"], self.claude = "", watched_claude()
                self.ok("start")
                self.assertHas(self.tasks()[0], state="started", bg_id="c0000001")
                self.sessions(chat("c0000001", "working", self.projects["alpha"]))
                self.ok("start")
                self.assertEqual(self.started(), [("alpha", PLAN + DARK)])
                self.assertEmpty(self.listing(), "next")

    def test_start_takes_the_oldest_first(self):
        """The names of the files are in another order than their times; the oldest task is in a project on hold."""
        self.machine_settings(HARNESS_MACHINE_MAX="3")
        run = self.session_of(self.run_of("alpha", 40, ago(hours=1)))
        self.sessions(run)
        for task, minutes, words, project in (("a", 10, "the third", "alpha"), ("b", 30, "the first", "alpha"),
                                              ("c", 20, "the second", "alpha"), ("d", 40, "the held one", "beta")):
            self.store(task, "waiting", ago(minutes=minutes), words, project)
        self.ok("hold", "beta")
        self.ok("start")
        self.assertEqual(self.started(), [("alpha", PLAN + "the first"), ("alpha", PLAN + "the second")])
        self.sessions(run, *(chat(short, "blocked", self.projects["alpha"]) for short in ("c0000001", "c0000002")))
        self.ok("release", "beta")
        self.ok("start")
        self.assertEqual(self.started()[2:], [("beta", PLAN + "the held one"), ("alpha", PLAN + "the third")])
        self.assertEqual(set(self.states().values()), {"started"})

    def test_an_unconfirmed_start_is_not_repeated(self):
        self.store("a", "starting", ago(minutes=6))
        self.store("b", "starting", ago(minutes=4), SORT)
        for _ in range(2):
            self.ok("start")
            self.assertEqual(self.starts(), [])
        self.assertEqual(self.states(), {DARK: "ended", SORT: "starting"})
        data = self.listing()
        self.assertEqual(self.only_row(data, "done", DARK)["result"], UNCONFIRMED)
        self.assertEqual(len(data["done"]), 1, "the other start can still be confirmed")
        lines = [line for line in sections(self.ok("list"))["Done"] if DARK in line]
        self.assertEqual([UNCONFIRMED in line for line in lines], [True], lines)

    def test_a_start_is_written_down_and_blocks_no_other_command(self):
        """While Claude starts the chat, the task is `starting` and the dispatch lock is free. When the command dies
        right then, the five minutes count from this start, not from the time of the task."""
        run = self.session_of(self.run_of("alpha", 40, ago(hours=1)))
        self.sessions(run)
        self.store("a", "waiting", ago(hours=1))
        self.ok("start")
        self.sessions(run, chat("c0000001", "working", self.projects["alpha"]))
        self.types(BOTH)
        self.added(SORT)
        self.assertEqual(self.started(), [("alpha", PLAN + DARK), ("alpha", PLAN + SORT)])
        seen = [{task["words"]: task["state"] for task in map(json.loads, call["tasks"].values())}
                for call in self.watched("--bg")]
        self.assertEqual(seen, [{DARK: "starting"}, {DARK: "started", SORT: "starting"}])
        self.assertTrue(self.watched("agents"), "Claude was not asked for its sessions")
        self.assertNotIn("held", [call["lock"] for name in ("agents", "--bg") for call in self.watched(name)])

        shutil.rmtree(self.task_path())
        for name, text in self.watched("--bg")[0]["tasks"].items():
            write(self.task_path(name), text)
        self.sessions(run)
        self.assertEmpty(self.listing(now=ahead(minutes=4)), "done")
        self.assertEqual(self.only_row(self.listing(now=ahead(minutes=6)), "done", DARK)["result"], UNCONFIRMED)

    def test_a_chat_starts_without_the_callers_settings(self):
        """The manager chat is a session of beta, whose settings are in its environment."""
        beta = self.elsewhere = os.path.realpath(self.projects["beta"])
        settings = {"HARNESS_DISPATCH_MCP": "none", "PAPERS_DATABASE": "beta.db", "CLAUDE_VERIFY_CMD": "make beta"}
        local = {"HARNESS_DRIVER_ORDER": "codex,claude"}
        self.commit_settings("beta", settings)
        write(os.path.join(beta, ".claude", "settings.local.json"), json.dumps({"env": local}))
        self.commit_settings("alpha", {"CLAUDE_VERIFY_CMD": "make alpha"})
        callers = {
            **settings, **local, "HARNESS_DRIVER": "codex", "HARNESS_ACTIVE_CLI": "codex",
            "HARNESS_DRIVER_FALLBACK": "codex", "HARNESS_DISPATCH_MAX": "1", "HARNESS_CODEX_DATA": "allow",
            "HARNESS_WORKTREE_SETUP": "make beta", "HARNESS_TEST_CMD": "make beta", "ANTIGRAVITY_AGENT": "1",
            "ANTIGRAVITY_CONVERSATION_ID": "a-1"}
        self.tool_env.update(callers, HARNESS_SESSION_PROJECT=beta, CLAUDE_PROJECT_DIR=beta)
        self.types(BOTH)
        self.store("a", "waiting", ago(minutes=10), SORT)
        self.added(DARK)
        self.ok("start")
        calls = {call["argv"][-1]: call["env"] for call in self.starts()}
        self.assertEqual(set(calls), {PLAN + DARK, PLAN + SORT})
        for prompt, env in calls.items():
            with self.subTest(prompt):
                kept = {name for name in (*callers, "CLAUDECODE", "CLAUDE_CODE_SESSION_ID") if name in env}
                self.assertLessEqual(kept, {"CLAUDE_VERIFY_CMD"})
                self.assertIn(env.get("CLAUDE_VERIFY_CMD"), (None, "make alpha"))

    def test_a_private_projects_tasks_stay_out_of_other_tools(self):
        self.commit_settings("alpha", {"HARNESS_SENSITIVE_PATHS": "data/**"})
        self.store("a", "waiting", ago(minutes=10), "sort the Payroll files")
        self.store("b", "starting", ago(minutes=10), "read the Payroll mail")
        data = self.listing()
        self.only_row(data, "next", "sort the Payroll files")
        self.only_row(data, "done", "read the Payroll mail")
        self.tool_env = {"HARNESS_ACTIVE_CLI": "codex"}
        self.assertNotIn("Payroll", self.ok("list", "--json") + self.ok("list"))


if __name__ == "__main__":
    unittest.main()
