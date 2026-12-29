"""harness-work stop N [--release] (#842): the owner stops a ticket's run, in any of the three CLIs, and nothing starts
that ticket again until the owner releases it or names it in `dispatch --only`.

The project is registered and opted in to autodispatch, so the watchdog, `dispatch`, `dispatch --all-projects` and
`dispatch --after` all consider #12. Launches go to the fake claude. A Codex, Gemini or headless Claude run is a record
over a process group this module started itself (`Session`), so a SIGTERM only ever reaches a process of the test. Each
test's first run is a process of its own; its later ones run in this process.

Run: python3 -m unittest discover -s plugins/harness/tests -p test_work_stop.py -v
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import unittest
from unittest import mock

import work_support
from work_roles_support import RoleFixture, WriterFixture
from work_support import (
    AUTODISPATCH,
    BINS,
    IN_PROGRESS,
    IN_REVIEW,
    READY,
    CopiedProject,
    WorkTest,
    executable,
    issue,
    iso_ago,
    pid_gone,
    ready_pr,
    ready_row,
    tearDownModule,
    wait_for,
    write,
)

__all__ = ["setUpModule", "tearDownModule"]

RELEASE = "harness-work stop 12 --release"
WHY = f"stopped by the owner; {RELEASE}"        # the ticket's Context gives the skip line word for word
SKIP = f"skip #12: {WHY}"
BG = "abc123"                                   # the fake claude's bg session id
LIMIT = 3                                       # the design's REDISPATCH_MAX: three counted tries in seven days

FAKE_NOTIFY = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["NOTIFY_LOG"], "a", encoding="utf-8") as fh:
    print(json.dumps(sys.argv[1:]), file=fh)
'''


def setUpModule():
    work_support.setUpModule()
    executable(os.path.join(BINS["root"], "notify", "terminal-notifier"), FAKE_NOTIFY)


def listing(state, bg_id=BG):
    """`claude agents --json` with the one session `bg_id` in `state`."""
    return json.dumps([{"id": bg_id, "kind": "background", "state": state}])


class Session:
    """A stand-in for a dispatched CLI process: a process group of its own, a leader and one child."""

    def __init__(self, test):
        self.proc = subprocess.Popen(["/bin/sh", "-c", "sleep 60 & echo $!; wait"], stdout=subprocess.PIPE,
                                     text=True, start_new_session=True)
        self.pid, self.child = self.proc.pid, int(self.proc.stdout.readline())
        threading.Thread(target=self.proc.wait, daemon=True).start()    # reaped at once, as launchd reaps a real one
        test.addCleanup(self.proc.stdout.close)
        test.addCleanup(self.kill)

    def alive(self):
        return self.proc.returncode is None and not pid_gone(self.child)

    def ended(self):
        return wait_for(lambda: self.proc.returncode is not None and pid_gone(self.child), timeout=5)

    def kill(self):
        if self.proc.returncode is None or not pid_gone(self.child):    # the group still holds a process of ours
            os.killpg(self.pid, signal.SIGKILL)
        self.ended()


class StopFixture(CopiedProject, WorkTest):
    """One registered project that opted in to autodispatch. #12 is the ticket, on t/12-x."""

    ran_a_process = False

    @classmethod
    def extend_template(cls, root, git, init):
        repo = os.path.join(root, "proj")
        write(os.path.join(repo, ".claude", "settings.json"), json.dumps({"env": {AUTODISPATCH: "1"}}))
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "Settings")
        git(repo, "push", "-q", "origin", "main")

    def setUp(self):
        super().setUp()
        self.notify_log = os.path.join(self.tmp, "notify.log")
        write(os.path.join(self.home, ".claude", "harness", "projects.json"),
              json.dumps({"version": 1, "projects": [{"path": self.repo, "name": "proj"}]}))

    def env(self, **extra):
        env = super().env()
        env.pop("PYTHONPATH", None)             # harness-red's: it would make every run a process of its own
        env.update(PATH=os.path.join(BINS["root"], "notify") + os.pathsep + env["PATH"], NOTIFY_LOG=self.notify_log,
                   FAKECLAUDE_AGENTS=listing("working"))        # a bg session works until its record is closed
        env.update(extra)
        return env

    def work(self, *args, env=None, cwd=None):
        env = dict(env or self.env())
        if not self.ran_a_process:
            env["HARNESS_TEST_SUBPROCESS"] = "1"
            self.ran_a_process = True
        return super().work(*args, env=env, cwd=cwd)

    # ----------------------------------------------------------- the board and the run records
    def board(self, status):
        """#12 on the board; the fake gh never changes a label by itself."""
        if status == "in progress":             # no commit, no pull request: the watchdog may roll it back to ready
            self.scenario(issues=[issue(labels=IN_PROGRESS)])
        elif status == "ready":                 # rolled back earlier: it comes through the ready list too
            self.scenario(issues=[issue(labels=READY)], ready=[ready_row(12)])
        else:                                   # in review, its session ended before the land
            self.scenario(issues=[issue(labels=IN_REVIEW)], prs=ready_pr(41))

    def bg_run(self, ticket=12, **fields):
        return self.write_run(ticket, **dict(dict(venue="bg", bg_id=BG, started_at=iso_ago(minutes=9)), **fields))

    def ended_run(self, outcome, name="ended", minutes=4):
        return self.bg_run(id=f"{self.key}-12-{name}", bg_id="b0", outcome=outcome,
                           started_at=iso_ago(minutes=minutes + 5), ended_at=iso_ago(minutes=minutes))

    def process_run(self, kind, ticket=12):
        """A live run of `kind` (codex, gemini, or headless for `claude -p`) over a process group: (record, Session)."""
        session = Session(self)
        driver = {} if kind == "headless" else {"driver": kind}
        return self.write_run(ticket, venue=kind, pid=session.pid, **driver), session

    def record(self, rid):
        return self.read_json(os.path.join(self.runs_dir(), f"{rid}.json"))

    def stopped_run(self, status="in progress"):
        """#12 `status` on the board, its live bg run stopped by the owner."""
        self.board(status)
        record = self.bg_run()
        self.ok("stop", "12")
        return record

    # ----------------------------------------------------------- what happened
    def watchdog(self, **extra):
        """One pass: its --json report."""
        return self.ok_json("watchdog", "--repo", self.repo, "--json", env=self.env(**extra))

    def launches(self):
        """The prompt of every session launched, in order."""
        return [c["argv"][-1] for c in self.claude_calls() if "--bg" in c["argv"] or "-p" in c["argv"]]

    def claude_stops(self):
        return [c["argv"] for c in self.claude_calls() if c["argv"][:1] == ["stop"]]

    def gh_writes(self):
        """Every gh call that changes an issue or a pull request."""
        return [a for a in self.gh_calls() if a[:1] in (["issue"], ["pr"]) and a[1] not in ("view", "list", "status")]

    def notifications(self):
        return work_support.read_text(self.notify_log).splitlines()

    def skips(self):
        """{ticket: why} of what plain dispatch would skip now, without starting anything."""
        data = self.ok_json("dispatch", "--dry-run", "--json")
        return {s["number"]: s["why"] for s in data["skipped"]}

    def ways(self, status):
        """Every command that starts tickets without the owner naming one. `--after` looks at the ready list only."""
        rows = [("watchdog",), ("dispatch",), ("dispatch", "--all-projects")]
        return rows + ([("dispatch", "--after", "11")] if status == "ready" else [])

    def assertNothingStarts(self, status):
        """Each way starts nothing for #12, says why, and leaves the board, the records and the owner alone."""
        before = self.launches(), self.gh_writes(), self.notifications(), self.run_records()
        for way in self.ways(status):
            with self.subTest(status=status, held=way):
                p = self.ok(*way)
                self.assertIn(SKIP, p.stdout.splitlines(), p.stderr)
                self.assertEqual((self.launches(), self.gh_writes(), self.notifications(), self.run_records()),
                                 before, p.stdout)
        report = self.watchdog()
        self.assertEqual([report[k] for k in ("rolled_back", "restarted", "exhausted", "blocked")], [[]] * 4, report)


class Stop(StopFixture):
    def test_stop_ends_the_live_run_of_each_cli(self):
        for kind, driver in (("bg", "claude"), ("headless", "claude"), ("codex", "codex"), ("gemini", "gemini")):
            for as_json in (False, True):
                with self.subTest(run=kind, json=as_json):
                    self.setUp()
                    self.board("in progress")
                    tree = os.path.join(self.repo, ".claude", "worktrees", "t-12-x")
                    self.git(self.repo, "worktree", "add", "-q", "-b", "t/12-x", tree, "main")
                    write(os.path.join(tree, "wip.txt"), "uncommitted\n")
                    record, session = (self.bg_run(), None) if kind == "bg" else self.process_run(kind)
                    other, bystander = self.process_run("codex", ticket=13)

                    p = self.ok("stop", "12", *(["--json"] if as_json else []))
                    if as_json:
                        self.assertEqual(json.loads(p.stdout), {
                            "ticket": 12, "stopped": [{"id": record["id"], "driver": driver}], "roles": [],
                            "held": True})
                    else:
                        self.assertIn(record["id"], p.stdout)
                        self.assertIn(RELEASE, p.stdout)
                    if session is None:
                        self.assertEqual(self.claude_stops(), [["stop", BG]])
                    else:
                        self.assertTrue(session.ended(), "the run's process group is still alive")
                        self.assertEqual(session.proc.returncode, -signal.SIGTERM)
                        self.assertEqual(self.claude_stops(), [])
                    saved = self.record(record["id"])
                    self.assertEqual(saved["outcome"], "stopped", saved)
                    self.assertTrue(saved["ended_at"], saved)

                    # Another ticket's run, and #12's worktree, branch, pull request and labels, stay as they were.
                    self.assertTrue(bystander.alive())
                    self.assertEqual(self.record(other["id"]), other)
                    self.assertEqual(work_support.read_text(os.path.join(tree, "wip.txt")), "uncommitted\n")
                    self.assertEqual(self.git(tree, "branch", "--show-current"), "t/12-x")
                    self.assertEqual(self.gh_writes(), [])

                    # A later sweep does not judge the killed run again.
                    self.ok("runs", "--sweep", env=self.env(FAKECLAUDE_AGENTS=listing("stopped")))
                    self.assertEqual(self.record(record["id"]), saved)
                    self.assertEqual(self.skips(), {12: WHY})

    def test_a_stopped_ticket_is_not_started_again(self):
        for status in ("in progress", "ready", "in review"):
            for way in self.ways(status):       # the control: the same ticket, its run ended by itself
                with self.subTest(status=status, not_held=way):
                    self.setUp()
                    self.board(status)
                    self.ended_run("error")
                    p = self.ok(*way)
                    self.assertEqual(self.launches(), ["/harness:work 12"], p.stdout + p.stderr)
                    self.assertNotIn(SKIP, p.stdout)
        for status in ("in progress", "ready", "in review"):
            with self.subTest(status=status):
                self.setUp()
                self.stopped_run(status)
                self.assertNothingStarts(status)

    def test_a_held_ticket_does_not_hold_the_others(self):
        self.stopped_run("ready")
        self.scenario(issues=[issue(labels=READY), issue(13, labels=READY, title="Another one")],
                      ready=[ready_row(12), ready_row(13, title="Another one")])
        data = self.ok_json("dispatch", "--json")
        self.assertEqual([r["ticket"] for r in data["launched"]], [13], data)
        self.assertEqual([(s["number"], s["why"]) for s in data["skipped"]], [(12, WHY)], data)

    def test_after_passes_over_a_held_ticket(self):
        # #12 is what `--after 11` would pick: as the first ready ticket, then as the only one that #11 unblocked.
        for case, blockers in (("the first ready one", []), ("the unblocked one", [{"number": 11, "state": "CLOSED"}])):
            with self.subTest(held=case):
                self.setUp()
                self.stopped_run("ready")
                self.scenario(issues=[issue(labels=READY, blocked_by=blockers),
                                      issue(13, labels=READY, title="Another one")],
                              ready=[dict(ready_row(12), blockedBy=blockers), ready_row(13, title="Another one")])
                data = self.ok_json("dispatch", "--after", "11", "--dry-run", "--json")
                self.assertEqual(([r["number"] for r in data["plan"]], data["after"]["next"]), ([13], 13), data)
                p = self.ok("dispatch", "--after", "11")
                self.assertIn(SKIP, p.stdout.splitlines())
                self.assertEqual(self.launches(), ["/harness:work 13"], p.stdout)

    def test_release_and_an_explicit_only_start_it_again(self):
        for way in ("watchdog", "dispatch"):
            with self.subTest("--release", then=way):
                self.setUp()
                self.stopped_run()
                self.assertEqual(self.skips(), {12: WHY})
                p = self.work("stop", "12", "--release", "--repo", self.repo, "--json", cwd=self.home)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(json.loads(p.stdout), {"ticket": 12, "stopped": [], "roles": [], "held": False})
                self.assertEqual(self.launches(), [])           # a release starts nothing by itself
                self.ok(way)
                self.assertEqual(self.launches(), ["/harness:work 12"])

        with self.subTest("dispatch --only 12"):
            self.setUp()
            self.stopped_run()
            plan = self.ok_json("dispatch", "--only", "12", "--dry-run", "--json")["plan"]
            self.assertEqual([r["number"] for r in plan], [12])
            self.assertEqual(self.skips(), {12: WHY})           # a dry run releases nothing
            [run] = self.ok_json("dispatch", "--only", "12", "--json")["launched"]
            self.assertEqual(self.launches(), ["/harness:work 12"])
            # The run it started is an ordinary one: when it fails, the watchdog restarts it. Its start is put a minute
            # back, since of two runs started in the same second neither is the latest.
            self.write_run(**dict(self.record(run["id"]), started_at=iso_ago(minutes=1)))
            self.watchdog(FAKECLAUDE_AGENTS=listing("failed"))
            self.assertEqual(self.record(run["id"])["outcome"], "error")
            self.assertEqual(self.launches(), ["/harness:work 12"] * 2)

    def test_release_of_a_ticket_that_is_not_held(self):
        self.board("in progress")
        for case in ("no run on record", "a run that ended by itself"):
            with self.subTest(case=case):
                p = self.ok("stop", "12", "--release")
                self.assertRegex(p.stdout, r"#12\b.*\bnot\b")
                self.assertEqual(self.ok_json("stop", "12", "--release", "--json"),
                                 {"ticket": 12, "stopped": [], "roles": [], "held": False})
                self.assertEqual(self.skips(), {})
            self.ended_run("error")

    def test_release_keeps_the_count_of_restarts(self):
        # Two failed runs and the stopped one are the three tries. Held, #12 is not reported as out of tries; released,
        # it is, and it does not start.
        for status in ("in progress", "ready"):
            with self.subTest(status=status):
                self.setUp()
                for k in range(1, LIMIT):
                    self.ended_run("error", name=f"error{k}", minutes=60 * k)
                self.stopped_run(status)
                self.assertNothingStarts(status)
                self.ok("stop", "12", "--release")
                report = self.watchdog()
                self.assertEqual([(r["ticket"], r["runs"], r["alerted"]) for r in report["exhausted"]],
                                 [(12, LIMIT, True)], report)
                self.assertEqual((report["restarted"], self.launches()), ([], []), report)
                self.assertEqual(len(self.notifications()), 1)

    def test_a_session_ended_with_claude_stop_is_held_too(self):
        for state in ("failed", "stopped"):
            with self.subTest(state=state):
                self.setUp()
                self.board("in progress")
                record = self.bg_run()
                report = self.watchdog(FAKECLAUDE_AGENTS=listing(state))
                if state == "failed":           # the control: a session that failed by itself is restarted
                    self.assertEqual(self.launches(), ["/harness:work 12"], report)
                    continue
                self.assertEqual(self.record(record["id"])["outcome"], "stopped")
                self.assertEqual((self.launches(), self.gh_writes()), ([], []), report)
                self.assertNothingStarts("in progress")
                self.ok("stop", "12", "--release")
                self.watchdog()
                self.assertEqual(self.launches(), ["/harness:work 12"])

        with self.subTest("a newer run has ended since"):       # only the latest run holds a ticket
            self.setUp()
            self.board("in progress")
            self.ended_run("stopped", name="older", minutes=60)
            self.ended_run("error", name="newer")
            self.watchdog()
            self.assertEqual(self.launches(), ["/harness:work 12"])

    def test_stop_without_a_live_run(self):
        held = {"ticket": 12, "stopped": [], "roles": [], "held": True}
        cases = {
            "failed": ("in progress", lambda: self.ended_run("error")),
            "early": ("in progress", lambda: self.ended_run("early")),
            "ok, and ready again": ("ready", lambda: self.ended_run("ok")),
            "exited, not swept yet": ("in progress", lambda: self.write_run(
                12, venue="codex", driver="codex", pid=self.dead_pid(), started_at=iso_ago(minutes=5))),
        }
        for case, (status, seed) in cases.items():
            with self.subTest(ended=case):
                self.setUp()
                self.board(status)
                seed()
                self.assertEqual(self.ok_json("stop", "12", "--json"), held)
                self.assertIn(RELEASE, self.ok("stop", "12").stdout)    # stopping it again changes nothing
                self.assertEqual(self.claude_stops(), [])
                self.assertNothingStarts(status)

        with self.subTest("no run on record"):
            self.setUp()
            self.board("in progress")
            ended = dict(outcome="error", ended_at=iso_ago(minutes=4))
            self.bg_run(13, **ended)                                    # another ticket's run
            elsewhere = os.path.join(self.tmp, "other")                 # another repository's #12
            self.bg_run(12, id="0123456789ab-12-20261013120000", repo=elsewhere, **ended)
            before = self.run_records()
            self.assertOneLineError(self.work("stop", "12"), "#12")
            self.assertEqual((self.claude_stops(), self.run_records()), ([], before))
            self.assertEqual(self.skips(), {})

    def test_a_failed_stop_marks_nothing(self):
        with self.subTest("claude stop fails"):
            self.board("in progress")
            record = self.bg_run()
            p = self.work("stop", "12", env=self.env(FAKECLAUDE_STOP_FAIL=BG))
            self.assertOneLineError(p, "supervisor not reachable")
            self.assertEqual(self.claude_stops(), [["stop", BG]])
            self.assertEqual(self.record(record["id"]), record)
            # Not held: when the session fails later, the watchdog restarts it.
            self.watchdog(FAKECLAUDE_AGENTS=listing("failed"))
            self.assertEqual(self.launches(), ["/harness:work 12"])

        with self.subTest("the signal is refused"):                     # in this process: the patch reaches the tool
            self.setUp()
            self.board("in progress")
            record, session = self.process_run("codex")
            with mock.patch("os.killpg", side_effect=PermissionError(1, "Operation not permitted")):
                p = self.work("stop", "12")
            self.assertOneLineError(p, "Operation not permitted")
            self.assertTrue(session.alive())
            self.assertEqual(self.record(record["id"]), record)
            session.kill()
            plan = self.ok_json("dispatch", "--dry-run", "--json")["plan"]
            self.assertEqual([r["number"] for r in plan], [12])

    def test_a_live_cloud_run_is_refused(self):
        self.board("in progress")
        record = self.write_run(12, venue="cloud", cloud_id="session_012Cloud", started_at=iso_ago(minutes=9),
                                url="https://claude.ai/code/session_012Cloud?from=cli&m=0")
        for flags in ((), ("--json",)):
            with self.subTest(flags=flags):
                self.assertOneLineError(self.work("stop", "12", *flags), "#12", "cloud")
                self.assertEqual((self.record(record["id"]), self.claude_stops()), (record, []))
        # Not held: once that run has failed, dispatch plans #12 again.
        self.write_run(**dict(record, outcome="error", ended_at=iso_ago(minutes=1)))
        plan = self.ok_json("dispatch", "--dry-run", "--json")["plan"]
        self.assertEqual([r["number"] for r in plan], [12])

    def test_a_role_cannot_stop_a_ticket(self):
        self.board("in progress")
        record, session = self.process_run("codex")
        role = self.env(HARNESS_ROLE="coder")
        for flags in ((), ("--json",)):
            with self.subTest(flags=flags):
                self.assertOneLineError(self.work("stop", "12", *flags, env=role), "harness-work stop")
                self.assertTrue(session.alive())
                self.assertEqual(self.record(record["id"]), record)
        with self.subTest("--release"):
            self.ok("stop", "12")
            self.assertOneLineError(self.work("stop", "12", "--release", env=role), "harness-work stop")
            self.assertEqual(self.skips(), {12: WHY})


class StopRoles(RoleFixture):
    def test_stop_ends_the_tickets_live_role_runs(self):
        other = os.path.join(self.tmp, "other")
        self.git(self.repo, "worktree", "add", "-qb", "other", other)
        write(self.cache_path(13), json.dumps({"worktree": other}))
        head = self.git(self.repo, "rev-parse", "HEAD")

        def reviewer(ticket):
            run = self.start("reviewer", "--ticket", str(ticket), "--stage", "review", "--head", head)
            self.addCleanup(self.work, "role", "stop", run["id"], env=self.environment)
            return run

        ended = reviewer(12)
        self.wait(ended)
        self.environment["MODE"] = "sleep"
        live, bystander = reviewer(12), reviewer(13)
        self.assertIsNone(self.wait(live, 8, 0)["outcome"])
        run = self.write_run(12, venue="bg", bg_id=BG)

        data = self.ok_json("stop", "12", "--json", env=dict(self.environment, FAKECLAUDE_AGENTS=listing("working")))
        self.assertEqual(data, {"ticket": 12, "stopped": [{"id": run["id"], "driver": "claude"}],
                                "roles": [live["id"]], "held": True})
        self.assertEqual(self.wait(live, 1)["outcome"], "stopped")
        self.assertEqual(self.wait(ended)["outcome"], "ok")
        self.assertIsNone(self.wait(bystander, 8, 0)["outcome"])


class StopWriter(WriterFixture):
    @staticmethod
    def kill_group(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def test_stop_from_another_host_ends_a_live_writer(self):
        """The owner stops #12 from a session of his own: the coder that #12's run started ends too, though
        `role stop` refuses another host's writer (test_work_roles_ownership)."""
        host, owner = "12345678-1234-4000-8000-000000000001", "87654321-1234-4000-8000-000000000002"
        self.scenario(issues=[issue(labels=IN_PROGRESS)])
        self.environment.update(CLAUDE_CODE_SESSION_ID=host, MODE="sleep",
                                FAKECLAUDE_AGENTS=listing("working", host[:8]))
        run = self.write_run(12, venue="bg", bg_id=host[:8], branch="t/12-role", worktree=self.linked,
                             started_at=iso_ago(minutes=9))
        started = self.start("coder")
        self.assertEqual(started.returncode, 0, started.stderr)
        coder = json.loads(started.stdout)
        self.addCleanup(self.kill_group, coder["pid"])
        path = os.path.join(os.path.dirname(os.path.dirname(self.cache_path())), "roles", coder["id"] + ".json")
        self.assertEqual(self.read_json(path)["writer_owner"], {"CLAUDE_CODE_SESSION_ID": host})
        self.assertTrue(wait_for(lambda: work_support.read_text(self.calls).endswith("\n")))
        child = json.loads(self.calls.read_text())[-1]          # the provider's own child, the end of the tree
        self.assertFalse(pid_gone(coder["pid"]) or pid_gone(child))

        elsewhere = dict(self.environment, CLAUDE_CODE_SESSION_ID=owner)
        data = self.ok_json("stop", "12", "--json", env=dict(elsewhere, HARNESS_TEST_SUBPROCESS="1"))
        self.assertEqual(data, {"ticket": 12, "stopped": [{"id": run["id"], "driver": "claude"}],
                                "roles": [coder["id"]], "held": True})
        self.assertTrue(wait_for(lambda: pid_gone(coder["pid"]) and pid_gone(child), timeout=5))
        self.assertEqual(self.read_json(path)["outcome"], "stopped")

        def dispatch():
            return self.ok_json("dispatch", "--dry-run", "--json", env=elsewhere)

        self.assertEqual([(s["number"], s["why"]) for s in dispatch()["skipped"]], [(12, WHY)])
        self.ok("stop", "12", "--release", env=elsewhere)       # and the stopped writer does not keep #12 from starting
        self.assertEqual([r["number"] for r in dispatch()["plan"]], [12])


if __name__ == "__main__":
    unittest.main()
