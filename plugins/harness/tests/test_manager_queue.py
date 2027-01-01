"""Tests for the pass of the queue (ticket #940): while `harness-manager queue` is on, each `harness-work watchdog` tick
starts the lines of the owner's order, over all registered projects, until no worker's place is free.

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_queue.py

The fixtures are in manager_support.py. This Mac has two places. `tick` is one run of the watchdog, `launched` names what
was started, in order: a ticket as `alpha#21`, a stored task by its words. GitHub is live_github's, so a ticket that was
started is in progress for the next tick. `placed` writes the owner's order, with the queue on.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fakegh  # noqa: E402
from manager_support import (  # noqa: E402
    DARK, NOW, SORT, TasksTest, ago, ahead, issue, plan, proposed, ready, setUpModule, task, tearDownModule)
from work_support import AUTODISPATCH, sha12, wait_for, write  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

BROKEN = {"exit": 1, "stderr": "HTTP 502: Bad gateway (https://api.github.com/graphql)\n"}


class ManagerQueue(TasksTest):
    PROJECTS = {"alpha": None, "beta": None, "gamma": None, "delta": None}
    machine_max = "2"

    def setUp(self):
        super().setUp()
        self.tool_env = {"FAKECLAUDE_LIST_STARTED": "1"}        # what a tick starts works from then on
        self.queue_path = os.path.join(self.state, "queue.json")
        for name in self.PROJECTS:
            self.live_github(name)

    # ----------------------------------------------------------- the order, and what a tick finds
    def placed(self, *lines, on=True):
        write(self.queue_path, json.dumps({"version": 1, "on": on, "lines": list(lines)}))

    def lines(self):
        return self.read_json(self.queue_path)["lines"]

    def saved_start(self, name, parent, number, left):
        """A start of project `name`'s ticket `number` that was saved for later when `parent` landed. By itself it is
        tried again for `left` more seconds of the real clock, and below zero only by a tick or a dispatch."""
        main = os.path.realpath(self.projects[name])
        write(os.path.join(self.home, ".claude", "harness", "dispatch", "handoffs", f"{sha12(main)}-{parent}.json"),
              json.dumps({"repo": main, "parent": parent, "ticket": number, "parents": [], "known": [],
                          "env_limit": None, "driver": None, "expires": time.time() + left}))

    def saved_starts_are_over(self):
        """Wait for the process that tries the saved starts again, when a tick has started one."""
        path = os.path.join(self.home, ".claude", "harness", "dispatch", "handoffs.lock")

        def over():
            if not os.path.exists(path):
                return True
            with open(path, "a", encoding="utf-8") as lease:
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
            return True
        wait_for(over, timeout=30)

    def live_role(self, name, number):
        """A role of project `name`'s ticket that still runs, while the ticket has no run."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"], start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        main = os.path.realpath(self.projects[name])
        rid = f"20261231085000-{number}-coder-00112233aabbccdd"
        folder = os.path.join(self.runs_dir(), rid)
        write(os.path.join(self.home, ".claude", "harness", "repos", sha12(main), "roles", f"{rid}.json"), json.dumps(
            {"id": rid, "ticket": number, "role": "coder", "stage": "code", "driver": "codex", "model": "m",
             "effort": "high", "sandbox": "full", "head": None, "cwd": main, "brief_sha256": "0" * 64,
             "log": write(os.path.join(folder, "events.jsonl"), ""), "output": os.path.join(folder, "output.txt"),
             "started_at": ago(minutes=10), "ended_at": None, "exit": None, "outcome": None, "error": None,
             "pid": proc.pid}))

    def landed(self, name, number):
        """Project `name`'s ticket is closed and its run has ended."""
        self.assertEqual(self.run_board("close", str(number), project=name).returncode, 0)
        record = self.run_of_ticket(number)
        write(os.path.join(self.runs_dir(), record["id"] + ".json"),
              json.dumps({**record, "ended_at": NOW, "outcome": "ok"}))

    def run_of_ticket(self, number):
        """The one run record of ticket `number`."""
        [record] = [record for record in self.run_records() if record["ticket"] == number]
        return record

    # ----------------------------------------------------------- the tools
    def harness_work(self, *args, now=NOW, cwd=None):
        """harness-work in the environment of the manager's tests, from a folder in no repository."""
        return self.work(*args, cwd=cwd or self.elsewhere, env=self.at(now))

    def tick(self, *flags, now=NOW, cwd=None):
        p = self.harness_work("watchdog", *flags, now=now, cwd=cwd)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    # ----------------------------------------------------------- the tests that the ticket names
    def test_the_pass_follows_his_order(self):
        self.live_github("alpha", ready(21), ready(22))
        self.live_github("beta", ready(9))
        self.ok("move", "beta#9", "first")
        self.ok("move", "alpha#22", "after", "beta#9")
        self.ok("queue", "on")
        self.tick("--dry-run")
        self.assertEqual(self.launched(), [])
        self.tick()
        self.assertEqual(self.launched(), ["beta#9", "alpha#22"])
        self.assertEqual((self.statuses("alpha"), self.statuses("beta")),
                         ({21: "ready", 22: "in-progress"}, {9: "in-progress"}))

        # What he never placed comes after his lines, as Next shows it.
        self.landed("beta", 9)
        self.tick(now=ahead(minutes=5))
        self.assertEqual(self.launched(), ["beta#9", "alpha#22", "alpha#21"])

    def test_labels_decide_what_may_run(self):
        self.live_github("alpha", proposed(21), ready(22, blocked_by=[21]))
        self.live_github("beta", ready(9))
        self.placed("alpha#21", "alpha#22", "beta#9")
        self.tick()
        self.assertEqual(self.launched(), ["beta#9"])
        self.assertEqual(self.statuses("alpha"), {21: "proposed", 22: "ready"})
        self.assertEqual(self.lines(), ["alpha#21", "alpha#22", "beta#9"])

    def test_off_changes_nothing(self):
        def no_file():
            pass

        def switched_off():
            self.placed("beta#9", "task:a", "alpha#21", on=False)

        def damaged():
            write(self.queue_path, '{"version": 1, "on": true, "lines": ["beta#9", "al')

        for queue, command in ((no_file, ("watchdog",)), (switched_off, ("watchdog",)), (damaged, ("watchdog",)),
                               (switched_off, ("dispatch", "--all-projects"))):
            with self.subTest(queue.__name__, command=command):
                self.setUp()
                self.commit_settings("alpha", {AUTODISPATCH: "1"})
                self.live_github("alpha", ready(21))
                self.live_github("beta", ready(9))
                self.store("a", "waiting", ago(minutes=20), DARK)
                queue()
                p = self.harness_work(*command)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(self.launched(), ["alpha#21"])

    def test_what_the_pass_leaves_out(self):
        self.live_github("alpha", ready(22), ready(23), ready(24))
        self.live_github("gamma", issue(5, "incident"), ready(7))
        self.live_github("delta", ready(31), task(32, "in-progress"), ready(33), ready(34))
        self.sessions(self.session_of(self.run_of("alpha", 22, ago(hours=1))))
        p = self.harness_work("stop", "22", "--repo", self.projects["alpha"])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.sessions()
        stopped = self.run_of_ticket(22)
        for hours in (3, 5, 7):
            self.ended_run("alpha", 23, hours, outcome="error")
        self.ended_run("delta", 32, 2, outcome="error")
        self.saved_start("delta", 30, 33, left=-60)     # a tick tries this one itself
        self.saved_start("delta", 29, 34, left=3)       # and starts a process that tries this one
        self.store("g", "waiting", ago(minutes=20), DARK, project="gamma")
        self.store("d", "waiting", ago(minutes=20), SORT, project="delta")
        self.ok("hold", "delta")
        lines = ["delta#31", "gamma#7", "alpha#22", "alpha#23", "alpha#24"]
        self.placed(*lines)
        self.tick()
        self.saved_starts_are_over()
        self.assertEqual(self.launched(), ["alpha#24"])
        self.assertEqual(self.run_of_ticket(22), stopped, "his stop is released")
        self.assertEqual(self.lines(), lines)

        # When the file is damaged nobody knows what is on hold, and delta still is.
        write(os.path.join(self.state, "holds.json"), '{"projects": [')
        self.harness_work("watchdog", now=ahead(minutes=5))
        self.assertEqual([name for name in self.launched() if name == SORT or name.startswith("delta")], [])

    def test_a_refused_line_does_not_stop_the_pass(self):
        """alpha #21 is the first line and cannot start now: the Claude ticket behind it starts."""
        def codex_is_not_ready():
            self.commit_settings("alpha", {"HARNESS_DRIVER": "codex"})

        def gemini_is_not_ready():
            self.commit_settings("alpha", {"HARNESS_DRIVER": "gemini"})

        def its_subscription_is_used_up():
            self.commit_settings("alpha", {"HARNESS_DRIVER": "codex"})
            self.write_budget("codex", 5)

        def the_limit_of_its_project():
            self.commit_settings("alpha", {"HARNESS_DISPATCH_MAX": "1"})
            self.live_github("alpha", ready(21), task(40, "in-progress"))
            self.sessions(self.session_of(self.run_of("alpha", 40, ago(hours=1))))

        def a_role_still_runs():
            self.live_role("alpha", 21)

        def its_project_cannot_be_read():
            write(self.scenario_of("alpha"), json.dumps({"calls": [], "default": BROKEN}))

        def its_start_fails():
            data = self.read_json(self.scenario_of("alpha"))
            data["calls"].insert(0, fakegh.rest_entry("issues/21/labels", **BROKEN))
            write(self.scenario_of("alpha"), json.dumps(data))

        def two_tickets():
            self.setUp()
            self.live_github("alpha", ready(21))
            self.live_github("beta", ready(9))
            self.placed("alpha#21", "beta#9")

        for refused in (codex_is_not_ready, gemini_is_not_ready, its_subscription_is_used_up, the_limit_of_its_project,
                        a_role_still_runs, its_project_cannot_be_read, its_start_fails):
            with self.subTest(refused.__name__):
                two_tickets()
                refused()
                self.tick()
                self.assertEqual(self.launched(), ["beta#9"])
                self.assertEqual(self.lines(), ["alpha#21", "beta#9"])

        with self.subTest("Codex hit its usage limit, and the project names Claude as its next tool"):
            two_tickets()
            self.commit_settings("alpha", {"HARNESS_DRIVER": "codex", "HARNESS_DRIVER_ORDER": "codex,claude"})
            self.write_budget("codex", 5)
            until = self.read_json(self.budgets_path())["codex"]["exhausted_until"]
            self.ended_run("alpha", 40, 2, outcome="usage-limit", driver="codex", venue="codex",
                           usage_limit={"at": ago(hours=2), "until": until})
            self.tick()
            self.assertEqual(self.launched(), ["alpha#21", "beta#9"])

    def test_a_stored_task_is_a_line(self):
        self.live_github("alpha", ready(21))
        self.live_github("beta", ready(9))
        self.store("a", "waiting", ago(minutes=20), DARK)
        self.placed("task:a", "alpha#21", "beta#9")
        level = self.tool_env["FAKESYSCTL_LEVELS"] = os.path.join(self.tmp, "pressure")
        for name, flags, pressure in (("a dry run", ["--dry-run"], 1), ("critical memory", [], 4)):
            with self.subTest(name):
                write(level, f"{pressure}\n")
                self.tick(*flags)
                self.assertEqual((self.launched(), self.tasks()[0]["state"]), ([], "waiting"))
        write(level, "1\n")
        self.tick()
        self.assertEqual(self.launched(), [DARK, "alpha#21"])
        self.assertHas(self.tasks()[0], state="started", bg_id="c0000001")

        # Both work, so the next tick starts no second chat for the task, and not the next line.
        self.tick(now=ahead(minutes=5))
        self.assertEqual(self.launched(), [DARK, "alpha#21"])

    def test_a_full_machine_costs_no_reading(self):
        def asked():
            """What GitHub was asked so far, for every project."""
            return [(name, entry["argv"]) for name in self.PROJECTS
                    for entry in fakegh.log_entries(self.gh_log_of(name))]

        self.live_github("alpha", ready(21), task(40, "in-progress"))
        self.live_github("beta", ready(9), task(41, "in-progress"))
        self.sessions(*(self.session_of(self.run_of(name, number, ago(hours=1)))
                        for name, number in (("alpha", 40), ("beta", 41))))
        self.placed("beta#9", "alpha#21", on=False)
        self.tick()
        before = asked()
        self.assertTrue(before, "a tick reads GitHub, with the queue off too")
        for name in self.PROJECTS:
            os.unlink(self.gh_log_of(name))
        self.placed("beta#9", "alpha#21")
        self.tick()
        self.assertEqual(self.launched(), [])
        self.assertEqual([call for call in asked() if call not in before], [], "the pass read GitHub for no place")

        self.landed("alpha", 40)
        self.tick()
        self.assertEqual(self.launched(), ["beta#9"])

    # ----------------------------------------------------------- what else the definition of done says
    def test_the_queue_is_the_one_starter(self):
        """alpha opted in to the watchdog's own start. It has a start that was saved for later and a run that
        crashed, which a tick starts again before the first line."""
        for command, expected in ((("watchdog",), ["alpha#30", "beta#9"]), (("dispatch", "--all-projects"), [])):
            with self.subTest(command=command):
                self.setUp()
                self.commit_settings("alpha", {AUTODISPATCH: "1"})
                self.live_github("alpha", ready(21), ready(22), task(30, "in-progress"))
                self.live_github("beta", ready(9))
                self.ended_run("alpha", 30, 1, outcome="error")
                self.saved_start("alpha", 20, 22, left=-60)
                self.placed("beta#9", "alpha#21")
                p = self.harness_work(*command)
                self.assertEqual(self.launched(), expected, p.stdout + p.stderr)
                if not expected:
                    self.assertRegex(p.stdout + p.stderr, r"(?i)\bqueue\b")

    def test_a_plan_that_waits_for_him_keeps_its_line(self):
        self.live_github("beta", ready(9))
        self.planning()
        self.placed("task:a", "beta#9")
        self.tick()
        self.assertEqual((self.launched(), self.lines()), (["beta#9"], ["task:a", "beta#9"]), "its chat plans it")
        self.apply(plan(4))             # code approves three tickets at most
        self.tick(now=ahead(minutes=5))
        self.assertEqual((self.launched(), self.lines()), (["beta#9"], ["task:a", "beta#9"]), "it waits for him")
        self.assertEqual(set(self.statuses("alpha").values()), {"proposed"})

        self.assertEqual(self.run_board("promote", "50").returncode, 0)
        self.tick(now=ahead(minutes=10))
        started = self.launched()
        self.assertEqual((started[0], len(started)), ("beta#9", 2), started)
        self.assertRegex(started[1], r"^alpha#5[123]$")     # alpha #54 waits for #51

    def test_the_callers_settings_stay_in_its_project(self):
        """The watchdog runs in a Codex session of beta, which names Codex: this Mac does not have it. alpha names no
        tool, so its tickets start under Claude and with its own settings."""
        beta = os.path.realpath(self.projects["beta"])
        settings = {"HARNESS_DRIVER": "codex", "HARNESS_CODE_EFFORT": "low", "HARNESS_DISPATCH_MAX": "1",
                    "PAPERS_DATABASE": "beta.db", "CLAUDE_VERIFY_CMD": "make beta"}
        self.commit_settings("beta", settings)
        self.commit_settings("alpha", {"HARNESS_CODE_EFFORT": "medium", "CLAUDE_VERIFY_CMD": "make alpha"})
        self.live_github("alpha", ready(21), ready(22))
        self.live_github("beta", ready(9))
        self.placed("beta#9", "alpha#21", "alpha#22")
        self.tool_env.update(settings, CODEX_THREAD_ID="t-1", HARNESS_ACTIVE_CLI="codex", ANTIGRAVITY_AGENT="1",
                             HARNESS_SESSION_PROJECT=beta, CLAUDE_PROJECT_DIR=beta)
        self.tick(cwd=beta)
        self.assertEqual(self.launched(), ["alpha#21", "alpha#22"])
        for call in self.starts():
            self.assertEqual(call["argv"][call["argv"].index("--effort") + 1], "medium")
            self.assertEqual({name: call["env"].get(name) for name in ("HARNESS_DRIVER", "PAPERS_DATABASE")},
                             {"HARNESS_DRIVER": None, "PAPERS_DATABASE": None})
            self.assertIn(call["env"].get("CLAUDE_VERIFY_CMD"), (None, "make alpha"))


if __name__ == "__main__":
    unittest.main()
