"""Tests for the plans of the owner's typed tasks (ticket #942): `harness-board plan apply` in the chat of a code task
approves a small plan, `harness-manager start` starts its first ticket, and every other plan of such a chat waits for
the owner.

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_plans.py

The fixtures are in manager_support.py. GitHub is `live_github`, so that one tool reads what another one wrote: the
issues of alpha count from 50 on, those of beta from 60. PLANNER is the chat of the task DARK (`planning`), and `apply`
runs `plan apply` in it. The sessions that are started are c0000001, c0000002, ... (`launched`). `waiting` is what waits
for a start in starts.json.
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
    DARK, NOW, PLAN, SORT, TasksTest, ago, answered, chat, numbered, proposed, ready, sections, session_id,
    setUpModule, task, tearDownModule)
from gitrepo_support import run_in_process  # noqa: E402
from work_support import wait_for, write  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

BOARD = os.path.join(os.path.dirname(HERE), "bin", "harness-board")
PLANNER, OTHER = "c0000071", "c0000072"     # the chats of two tasks that the manager started
BODY = "## Request\nDo it.\n"


def plan(count, *questions, title="Dark mode"):
    """What the planner hands to `plan apply`: an epic with `count` tickets. The first of them waits for the second, so
    it is opened last and cannot start first."""
    return {"epic": {"title": title, "body": "## Goal\nEasy on the eyes.\n", "size": "M", "risk": "low"},
            "tasks": [{"index": i, "title": f"{title}, part {i}", "body": BODY, "type": "task", "size": "S",
                       "risk": "low", "flags": [], "blocked_by": [2] if i == 1 < count else []}
                      for i in range(1, count + 1)],
            "open_questions": list(questions)}


class ManagerPlans(TasksTest):
    machine_max = "2"
    board_ran = False

    def setUp(self):
        super().setUp()
        self.live_github("alpha", new=50)
        self.live_github("beta", new=60)

    # ----------------------------------------------------------- the chat of a task, and its plan
    def planning(self, kind="code"):
        """The task DARK, whose chat PLANNER works in alpha."""
        self.store("a", "started", ago(minutes=40), bg_id=PLANNER, kind=kind)
        self.sessions(chat(PLANNER, "working", self.projects["alpha"]))

    def run_board(self, *args, project="alpha", **session):
        """harness-board in the project's main checkout; without `session`, the environment of a session, it is run
        from the owner's terminal."""
        cwd, env = self.projects[project], {**self.at(NOW), **session}
        if self.board_ran:
            return run_in_process(BOARD, args, cwd=cwd, env=env)
        self.board_ran = True
        return subprocess.run([sys.executable, BOARD, *args], cwd=cwd, env=env, capture_output=True, text=True,
                              encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)

    def apply(self, spec, short=PLANNER, project="alpha", code=0):
        """`plan apply --json`, as the plan skill calls it, in the background session `short`; what it printed."""
        path = write(os.path.join(self.tmp, "plan.json"), json.dumps(spec))
        p = self.run_board("plan", "apply", "--file", path, "--json", project=project, CLAUDECODE="1",
                           CLAUDE_CODE_SESSION_ID=session_id(short),
                           CLAUDE_JOB_DIR=os.path.join(self.home, ".claude", "jobs", short))
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        if not code:
            self.assertEqual(json.loads(p.stdout)["epic"]["title"], spec["epic"]["title"])
        return p.stdout + p.stderr

    # ----------------------------------------------------------- what waits, and what was started
    def waiting(self):
        path = os.path.join(self.state, "starts.json")
        return [entry["ticket"] for entry in self.read_json(path)] if os.path.exists(path) else []

    def let_wait(self, *tickets):
        """starts.json with these tickets, each as (name, minutes before NOW)."""
        write(os.path.join(self.state, "starts.json"), json.dumps(
            [{"ticket": name, "at": ago(minutes=minutes)} for name, minutes in tickets]))

    def launched(self):
        """What each session was started for, in order: a ticket as `alpha#51`, a code task as its words."""
        found = [(project, prompt, re.match(r"/harness:work (\d+)", prompt)) for project, prompt in self.started()]
        return [f"{project}#{work[1]}" if work else prompt.replace(PLAN, "") for project, prompt, work in found]

    def run_session(self, ticket, state="working"):
        """The session of the run that was started for alpha's ticket, as Claude lists it."""
        record = next(record for record in self.run_records() if record["ticket"] == ticket)
        return self.session_of(record, state)

    # ----------------------------------------------------------- what must hold
    def assertStartedByItself(self, *names):
        """These sessions were started without a further call, and what started them is through with it."""
        def through():
            try:
                return (self.launched() == list(names) and not self.waiting()
                        and not any("dispatch_pid" in record for record in self.run_records()))
            except ValueError:      # a line that is being written
                return False
        wait_for(through, timeout=60)
        self.assertEqual((self.launched(), self.waiting()), (list(names), []))

    def assertNotApproved(self, project="alpha", launched=()):
        """Every ticket of the project is proposed, and nothing waits for a start, so that `start` starts nothing."""
        self.assertEqual(set(self.statuses(project).values()), {"proposed"}, self.statuses(project))
        self.assertEqual(self.waiting(), [])
        self.manager("start")
        self.assertEqual(self.launched(), list(launched))

    def assertPlans(self, data, *epics):
        """What needs the owner is one `plan` item for each of these epics of alpha, and no chat."""
        self.assertCountEqual([(item["kind"], item["project"], item["ticket"]) for item in data["needs_you"]],
                              [("plan", "alpha", epic) for epic in epics])

    def assertEnded(self, data, epic, approved):
        """The task has one line under Done, which names the epic and says whether code approved it."""
        rows = [row for row in numbered(data) if row["kind"] == "task"]
        self.assertEqual([(row["title"], row in data["done"]) for row in rows], [(DARK, True)])
        result = rows[0]["result"]
        self.assertRegex(result, rf"#{epic}\b")
        if approved:
            self.assertRegex(result, r"(?i)\bapproved\b")
            self.assertNotRegex(result, r"(?i)\b(not|proposed|unapproved)\b")
        else:
            self.assertRegex(result, r"(?i)\b(not approved|proposed|unapproved)\b")
        lines = [line for line in sections(self.ok("list"))["Done"] if DARK in line]
        self.assertEqual([bool(re.search(rf"#{epic}\b", line)) for line in lines], [True], lines)

    # ----------------------------------------------------------- plan apply
    def test_a_small_plan_is_approved_by_code(self):
        with self.subTest("three tickets, no open question"):
            # The planning chat and the chat of another task have both places. The plan ends the first one's task.
            alpha = self.projects["alpha"]
            self.planning()
            self.store("b", "started", ago(minutes=50), SORT, bg_id=OTHER)
            other = chat(OTHER, "working", alpha)
            self.sessions(chat(PLANNER, "working", alpha), other)
            out = self.apply(plan(3))
            self.assertEqual({n: status for n, status in self.statuses("alpha").items() if n != 51},
                             {50: "ready", 52: "ready", 53: "ready"})
            self.assertRegex(out, r"(?i)\bapproved\b")
            self.assertIn("harness-manager start", out)
            self.assertStartedByItself("alpha#51")
            self.assertEqual(self.statuses("alpha"), {50: "ready", 51: "in-progress", 52: "ready", 53: "ready"})

            # Claude lists a chat that ended on the next step for the owner as `blocked`.
            self.transcript(PLANNER, *answered("1", ago(minutes=1), "Three tickets. Shall I go on?"))
            self.sessions(chat(PLANNER, "blocked", alpha), other, self.run_session(51))
            data = self.listing()
            self.assertPlans(data)
            self.assertEqual([row["id"] for row in numbered(data) if row["kind"] == "chat"], [f"chat:{OTHER}"])
            self.assertEqual(data["footer"]["workers"], {"used": 2, "max": 2})
            self.assertEnded(data, 50, approved=True)

            # Code approves one plan of a task.
            self.apply(plan(1, title="Light mode"))
            self.assertEqual({n: self.statuses("alpha")[n] for n in (54, 55)}, {54: "proposed", 55: "proposed"})
            self.assertEqual((self.waiting(), self.launched()), ([], ["alpha#51"]))
            self.assertPlans(self.listing(), 54)

        for name, spec, kind in (("four tickets", plan(4), "code"),
                                 ("an open question", plan(1, "Which colours?"), "code"),
                                 ("a plain task", plan(1), "task"),
                                 ("a project on hold", plan(1), "code")):
            with self.subTest(name):
                self.setUp()
                self.planning(kind)
                if name == "a project on hold":
                    self.ok("hold", "alpha")
                self.apply(spec)
                self.assertNotApproved()
                self.sessions(chat(PLANNER, "blocked", self.projects["alpha"]))
                if name == "a project on hold":
                    self.assertEmpty(self.listing(), "needs_you")
                    self.ok("release", "alpha")
                    self.assertNotApproved()
                data = self.listing()
                self.assertPlans(data, 50)
                self.assertEnded(data, 50, approved=False)

    def test_code_approves_only_the_plan_of_his_own_task(self):
        """A small plan without an open question, which stays proposed all the same."""
        small = plan(1, title="Light mode")
        with self.subTest("another session"):
            self.planning()
            self.apply(small, short="c0000099")
            self.assertNotApproved()
            self.assertEqual([each["state"] for each in self.tasks()], ["started"])
            self.sessions(chat(PLANNER, "blocked", self.projects["alpha"]))
            self.assertEqual([item["kind"] for item in self.listing()["needs_you"]], ["chat"])
        with self.subTest("it comes after a big one of the same chat"):
            self.setUp()
            self.planning()
            self.apply(plan(4))
            self.apply(small)
            self.assertNotApproved()
            self.assertPlans(self.listing(), 50, 55)
        with self.subTest("it is for another project than the task"):
            self.setUp()
            self.planning()
            self.apply(small, project="beta")
            self.assertNotApproved("beta")
        with self.subTest("nobody knows what is on hold"):
            self.setUp()
            self.planning()
            self.ok("hold", "alpha")
            self.damage("holds.json", lambda content: content[:-4])
            path = write(os.path.join(self.tmp, "plan.json"), json.dumps(small))
            self.run_board("plan", "apply", "--file", path, CLAUDE_CODE_SESSION_ID=session_id(PLANNER))
            self.assertNotApproved()

    def test_a_plan_is_approved_once_it_is_whole(self):
        """GitHub fails at the last ticket: nothing is approved. The second call completes the plan, and the third one,
        with the same file, finds it done."""
        self.planning()
        path = self.scenario_of("alpha")
        world = self.read_json(path)
        failure = {"contains": ["issue", "create", "Dark mode, part 1"], "exit": 1, "stderr": "HTTP 502: Bad gateway\n"}
        write(path, json.dumps({**world, "calls": [failure, *world["calls"]]}))
        self.apply(plan(3), code=1)
        self.assertEqual(sorted(self.statuses("alpha")), [50, 51, 52])
        self.assertNotApproved()

        world = self.read_json(path)
        write(path, json.dumps({**world, "calls": [call for call in world["calls"] if call != failure]}))
        self.apply(plan(3))
        self.assertEqual([self.statuses("alpha")[n] for n in (50, 52, 53)], ["ready"] * 3)
        self.assertStartedByItself("alpha#51")
        approved = {50: "ready", 51: "in-progress", 52: "ready", 53: "ready"}
        self.assertEqual(self.statuses("alpha"), approved)
        self.sessions(chat(PLANNER, "blocked", self.projects["alpha"]), self.run_session(51))
        self.apply(plan(3))
        self.assertEqual((self.statuses("alpha"), self.waiting()), (approved, []))
        self.assertPlans(self.listing())
        self.assertEqual(self.launched(), ["alpha#51"])

    def test_an_approved_ticket_waits_for_a_place(self):
        self.live_github("alpha", task(40, "in-progress"), new=50)
        self.live_github("beta", task(41, "in-progress"))
        runs = [self.session_of(self.run_of(name, n, ago(hours=1))) for name, n in (("alpha", 40), ("beta", 41))]
        self.planning()
        self.sessions(*runs, chat(PLANNER, "working", self.projects["alpha"]))
        out = self.apply(plan(3))
        self.assertEqual(self.statuses("alpha"), {40: "in-progress", **dict.fromkeys((50, 51, 52, 53), "ready")})
        self.assertIn("harness-manager start", out)
        self.assertRegex(out, r"#51\b")
        starts = [{"ticket": "alpha#51", "at": NOW}]
        self.assertEqual(self.read_json(os.path.join(self.state, "starts.json")), starts)
        self.assertRegex(self.ok("start"), r"#51\b")
        self.assertEqual(self.launched(), [])
        self.assertEqual(self.read_json(os.path.join(self.state, "starts.json")), starts)

        self.sessions(dict(runs[0], state="done"), runs[1])
        self.ok("start")
        self.assertEqual((self.launched(), self.waiting()), (["alpha#51"], []))

    def test_a_plan_waits_for_the_owner(self):
        """The item of a plan that code did not approve: what `show` and `watch` do with it, and when it goes."""
        alpha = self.projects["alpha"]
        self.planning()
        self.apply(plan(4))
        self.assertEqual(self.listing()["footer"]["workers"], {"used": 0, "max": 2}, "the chat of an ended task")
        self.transcript(PLANNER, *answered("1", ago(minutes=9), "I read the code first."),
                        *answered("2", ago(minutes=2), "Four tickets, the switch first.", "Next step: approve #50."))
        self.sessions(chat(PLANNER, "blocked", alpha))
        data = self.listing()
        self.assertPlans(data, 50)
        self.assertPrinted(data, self.ok("list"))
        number = data["needs_you"][0]["number"]
        self.tool_env = {"CMUX_WORKSPACE_ID": ""}       # outside cmux, where `watch` prints its command
        for listed in ("blocked", None):        # also when Claude has forgotten the chat
            with self.subTest(listed=listed):
                self.sessions(*([chat(PLANNER, listed, alpha)] if listed else []))
                data = self.listing()
                self.assertPlans(data, 50)
                self.assertEqual(data["needs_you"][0]["number"], number)
                text = self.ok("show", str(number))
                for part in ("Four tickets, the switch first.", "Next step: approve #50."):
                    self.assertIn(part, text)
                self.assertNotIn("I read the code first.", text)
                p = self.manager("watch", str(number))
                self.assertEqual((p.returncode, len(p.stderr.splitlines())), (1, 1), p.stdout + p.stderr)
                self.assertRegex(p.stderr, rf"\battach {PLANNER}\b")

        self.apply(plan(1, title="Light mode"))
        self.assertPlans(self.listing(), 50, 55)
        self.assertEqual(self.run_board("promote", "50").returncode, 0)
        data = self.listing()
        self.assertPlans(data, 55)
        self.assertEqual([row["ticket"] for row in data["next"]], [51, 52, 53])
        self.assertEqual(self.run_board("close", "55").returncode, 0)
        self.assertPlans(self.listing())

    # ----------------------------------------------------------- start
    def test_start_takes_tasks_and_tickets_oldest_first(self):
        self.live_github("alpha", ready(51))
        self.live_github("beta", ready(61))
        self.let_wait(("beta#61", 10), ("alpha#51", 30))
        self.store("a", "waiting", ago(minutes=20), SORT)
        self.store("b", "waiting", ago(minutes=40), DARK)
        self.ok("start")
        self.assertEqual((self.launched(), self.waiting()), ([DARK, "alpha#51"], ["beta#61"]))
        self.sessions(chat("c0000001", "blocked", self.projects["alpha"]), self.run_session(51, "done"))
        self.ok("start")
        self.assertEqual((self.launched()[2:], self.waiting()), ([SORT, "beta#61"], []))

    def test_start_leaves_out_what_may_not_start(self):
        self.live_github("beta", ready(61))
        self.live_github("alpha", ready(51), task(52, "blocked"), proposed(53), task(54, "in-progress"), ready(55),
                         ready(56), ready(57))
        self.assertEqual(self.run_board("close", "51").returncode, 0)
        self.ok("hold", "beta")
        live = self.session_of(self.run_of("alpha", 54, ago(hours=1)))      # the owner started it himself
        self.sessions(live)
        stopped = {"at": ago(hours=2), "released_at": None}
        self.ended_run("alpha", 55, 2, outcome="stopped")
        self.ended_run("alpha", 56, 2, owner_stop=stopped)
        self.ended_run("alpha", 57, 2, outcome="stopped", owner_stop={**stopped, "released_at": ago(hours=1)})
        before = {record["ticket"]: record for record in self.run_records()}
        tickets = ["beta#61", *(f"alpha#{n}" for n in range(51, 58))]
        self.let_wait(*((name, 90 - i) for i, name in enumerate(tickets)))
        self.ok("start")
        self.assertEqual(self.launched(), ["alpha#57"], "the one that he released again")
        self.assertEqual(set(self.waiting()) - {"alpha#55", "alpha#56"}, {"beta#61"})
        for record in self.run_records():
            if record["ticket"] in (55, 56):
                self.assertEqual(record, before[record["ticket"]], "his stop is released")
        self.assertEqual(self.statuses("beta"), {61: "ready"})

        self.ok("release", "beta")
        self.sessions(live, *(self.session_of(record, "done") for record in self.run_records()
                              if record["ticket"] == 57 and not record["ended_at"]))
        self.ok("start")
        self.assertEqual(self.launched(), ["alpha#57", "beta#61"])

    def test_start_uses_the_projects_own_tool(self):
        """Called in a session of beta, whose settings are in the environment: beta names Codex, which this Mac does not
        have, and alpha names no tool."""
        self.machine_settings(HARNESS_MACHINE_MAX="9")
        beta = self.elsewhere = os.path.realpath(self.projects["beta"])
        settings = {"HARNESS_DRIVER": "codex", "HARNESS_CODE_EFFORT": "low"}
        self.commit_settings("beta", settings)
        self.commit_settings("alpha", {"HARNESS_CODE_EFFORT": "medium"})
        self.live_github("alpha", *map(ready, range(51, 55)))
        self.live_github("beta", ready(61))
        for n, (name, mark) in enumerate((("the setting alone", {}), ("Codex", {"CODEX_THREAD_ID": "t-1"}),
                                          ("Gemini", {"ANTIGRAVITY_AGENT": "1"}),
                                          ("a tool that is named", {"HARNESS_ACTIVE_CLI": "codex"})), 51):
            with self.subTest(name):
                self.tool_env = {**settings, **mark, "HARNESS_SESSION_PROJECT": beta}
                self.let_wait((f"alpha#{n}", 30), ("beta#61", 20))
                self.manager("start")
                self.assertEqual(self.launched(), [f"alpha#{done}" for done in range(51, n + 1)])
                argv = self.starts()[-1]["argv"]
                self.assertEqual(argv[argv.index("--effort") + 1], "medium")


if __name__ == "__main__":
    unittest.main()
