"""Land reports a capacity hold and rechecks automatically when its worker exits (#703)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import fakegh
from pr_support import (
    BINS,
    BRANCH,
    LandBase,
    executable,
    land_view,
    setUpModule,  # noqa: F401 - unittest module fixture
    tearDownModule,  # noqa: F401 - unittest module fixture
    write,
)
from work_support import (
    CREDENTIALS,
    FAKE_CLAUDE,
    IN_PROGRESS,
    iso_ago,
    issue,
    pid_gone,
    ready_row,
    wait_for,
)
from work_support import TOOL as WORK_TOOL


class LandCapacity(LandBase):
    def fill_project(self, occupant, bg_id):
        write(os.path.join(self.home, ".claude", "settings.json"),
              json.dumps({"env": {"HARNESS_MACHINE_MAX": "3"}}))
        write(os.path.join(self.main, ".claude", "settings.json"),
              json.dumps({"env": {"HARNESS_DISPATCH_MAX": "1"}}))
        self.git(self.main, "add", "-f", ".claude/settings.json")
        self.git(self.main, "commit", "-qm", "Set project capacity")
        self.git(self.main, "push", "-q", "origin", "main")
        runs = Path(self.home) / ".claude" / "harness" / "runs"
        old = runs / f"{self.key()}-{occupant}-20261204090000.json"
        record = {"id": old.stem, "repo": self.main, "ticket": occupant, "venue": "bg", "bg_id": bg_id,
                  "branch": BRANCH if occupant == 12 else "t/40-other-worker", "worktree": None,
                  "started_at": iso_ago(hours=1), "ended_at": None}
        write(old, json.dumps(record))
        self.capacity_board()
        return runs

    def capacity_board(self, *, views=None, successor_ready=True):
        callers = self.land_calls(views=views, issue_state="CLOSED")
        blockers = [{"number": 12, "state": "CLOSED"}]
        ready = [ready_row(11, "Unrelated")]
        if successor_ready:
            ready.append(dict(ready_row(13, "Successor"), blockedBy=blockers))
        callers.extend([
            fakegh.issue_entry(3, state="OPEN", subIssuesSummary={"total": 2, "completed": 1}),
            {"match": ["issue", "view", "40"], "stdout_json": issue(40, labels=IN_PROGRESS)},
            {"match": ["issue", "view", "11"], "stdout_json": issue(11, title="Unrelated")},
            {"match": ["issue", "view", "13"], "stdout_json": issue(
                13, title="Successor", blocked_by=blockers, state="OPEN" if successor_ready else "CLOSED")},
            {"match": ["issue", "list"], "stdout_json": ready},
        ])
        self.scenario(callers)

    def dispatch_tools(self, release=None):
        """Use real dispatch and board commands with the existing land and worker fakes."""
        tools = self.mk("dispatch-tools")
        work = executable(os.path.join(tools, "harness-work"), f"""#!{sys.executable}
import os, sys
if sys.argv[1:2] == ["dispatch"]:
    os.environ["PATH"] = {os.path.dirname(WORK_TOOL)!r} + os.pathsep + os.environ["PATH"]
    os.execv(sys.executable, [sys.executable, {WORK_TOOL!r}, *sys.argv[1:]])
os.execv({os.path.join(BINS["fakebin"], "harness-work")!r},
         [{os.path.join(BINS["fakebin"], "harness-work")!r}, *sys.argv[1:]])
""")
        source = FAKE_CLAUDE.format(python=sys.executable)
        if release is not None:
            header, body = source.split("\n", 1)
            source = header + f"""
import os
if os.path.exists({str(release)!r}):
    os.environ["FAKECLAUDE_AGENTS"] = "[]"
""" + body
        claude = executable(os.path.join(tools, "claude"), source)
        return work, claude

    def test_land_while_its_project_is_full_and_retry_after_release(self):
        for occupant in (12, 40):
            with self.subTest(occupant=occupant):
                self.setUp()
                work, claude = self.dispatch_tools()
                bg_id = "95171f6f"
                runs = self.fill_project(occupant, bg_id)
                log = os.path.join(self.tmp, "launches.jsonl")
                active = json.dumps([{"id": bg_id, "kind": "background", "state": "working"}])
                extra = dict(PATH=os.pathsep.join([os.path.dirname(work), self.env()["PATH"]]),
                             HARNESS_CLAUDE=claude, FAKECLAUDE_LOG=log, HARNESS_START_WAIT="5", **CREDENTIALS)
                own_session = {"CLAUDE_JOB_DIR": os.path.join(self.home, ".claude", "jobs", bg_id)}
                p = self.pr("land", "34", "--loop", cwd=self.wt, FAKECLAUDE_AGENTS=active,
                            **extra, **(own_session if occupant == 12 else {}))
                out = p.stdout + p.stderr
                self.assertEqual(p.returncode, 0, out)
                self.assertIn("Ticket: #12 closed", p.stdout)
                self.assertFalse(os.path.exists(self.wt))
                self.assertIn("Dispatch:", p.stdout)
                self.assertNotIn("warning: dispatch after", p.stderr)
                self.assertEqual(self.worker_calls(log), [], out)
                self.assertEqual(self.live_tickets(runs), [occupant], out)
                self.assertEqual(self.successor_writes(), [])
                self.assertRegex(p.stdout.split("Dispatch:", 1)[1],
                                 r"(?i)\b(capacity|slots?|limit|ceiling|hold|held|full|reached)\b|HARNESS_DISPATCH_MAX")

                # The old worker is gone. Hold the first retry in worktree setup so the concurrent one
                # sees its still-starting reservation. Recheck through the same public command land ran.
                gate = os.path.join(self.tmp, "release-setup")
                setup = executable(os.path.join(self.tmp, "setup"), f"""#!{sys.executable}
import os, time
open({gate + ".waiting"!r}, "a").close()
while not os.path.exists({gate!r}):
    time.sleep(0.01)
""")
                command = [work, "dispatch", "--after", "12", "--repo", self.main, "--json"]
                env = self.env(**extra, FAKECLAUDE_AGENTS="[]")
                first = subprocess.Popen(command, cwd=self.main, env=dict(env, HARNESS_WORKTREE_SETUP=setup),
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.addCleanup(first.communicate)
                self.addCleanup(first.kill)
                self.addCleanup(write, gate, "")
                self.assertTrue(wait_for(lambda gate=gate: os.path.exists(gate + ".waiting")))
                second = subprocess.run(command, cwd=self.main, env=env, capture_output=True, text=True, timeout=30,
                                        check=False)
                self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
                retry = json.loads(second.stdout)
                self.assertEqual(retry["launched"], [])
                self.assertEqual(retry["failed"], [])
                self.assertEqual(self.worker_calls(log), [])
                self.assertEqual(self.live_tickets(runs), [13])

                write(gate, "")
                stdout, stderr = first.communicate(timeout=30)
                self.assertEqual(first.returncode, 0, stdout + stderr)
                self.assertEqual([r["ticket"] for r in json.loads(stdout)["launched"]], [13])
                self.assertEqual(self.worker_calls(log), ["/harness:work 13"])

    def test_land_rechecks_automatically_after_its_worker_exits(self):
        parent, successor = "95171f6f", "bae471af"
        runs = self.fill_project(12, parent)
        folder = Path(self.mk("provider"))
        released, waiting, finish = (folder / name for name in ("parent-exited", "launch-waiting", "finish-launch"))
        active, after = (json.dumps([{"id": bg_id, "kind": "background", "state": "working"}])
                         for bg_id in (parent, successor))
        header, body = FAKE_CLAUDE.format(python=sys.executable).split("\n", 1)
        claude = executable(folder / "claude", header + f"""
import os, sys, time
from pathlib import Path
released = Path({str(released)!r}).exists()
os.environ["FAKECLAUDE_AGENTS"] = {after!r} if released else {active!r}
if released and "--bg" in sys.argv:
    try:
        Path({str(waiting)!r}).touch(exist_ok=False)
    except FileExistsError:
        pass
    else:
        deadline = time.monotonic() + 15
        while not Path({str(finish)!r}).exists():
            if time.monotonic() >= deadline:
                sys.exit("fixture did not release the launch")
            time.sleep(0.01)
""" + body)
        self.addCleanup(finish.touch)
        log = folder / "launches.jsonl"
        path = os.pathsep.join([str(folder), os.path.dirname(WORK_TOOL), self.env(stubs=False)["PATH"]])
        extra = dict(PATH=path, HARNESS_CLAUDE=claude, FAKECLAUDE_LOG=str(log), FAKECLAUDE_BG_ID=successor,
                     HARNESS_START_WAIT="5", **CREDENTIALS)
        own_session = self.mk("home", ".claude", "jobs", parent)

        p = self.pr("land", "34", "--loop", cwd=self.wt, stubs=False, CLAUDE_JOB_DIR=own_session, **extra)
        out = p.stdout + p.stderr
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("Ticket: #12 closed", p.stdout)
        self.assertEqual(self.worker_calls(log), [], out)
        self.assertEqual(self.live_tickets(runs), [12], out)
        self.assertEqual(self.successor_writes(), [])

        # Change only the provider's liveness. An automatic attempt must reach Claude before the test retries.
        released.touch()
        self.assertTrue(wait_for(waiting.exists), "no automatic successor launch after the parent exited")
        retry = subprocess.run([sys.executable, WORK_TOOL, "dispatch", "--after", "12", "--repo", self.main, "--json"],
                               cwd=self.main, env=self.env(stubs=False, **extra), capture_output=True, text=True,
                               timeout=10)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        data = json.loads(retry.stdout)
        self.assertEqual(data["launched"], [], data)
        self.assertEqual(data["failed"], [], data)

        finish.touch()
        self.assertTrue(wait_for(lambda: any(
            r.get("bg_id") == successor and not r.get("ended_at") and not r.get("dispatch_pid")
            for r in self.worker_records(runs)
        )), "the automatic launch did not confirm a live successor")
        launches = [c for c in self.jsonl(log) if "--bg" in c["argv"]]
        self.assertEqual([c["argv"][-1] for c in launches], ["/harness:work 13"])
        self.assertEqual(launches[0]["env"]["FAKECLAUDE_AGENTS"], after)
        self.assertEqual(self.live_tickets(runs), [13])

    def land_with_held_successor(self, *, advance=0):
        self.runs = self.fill_project(40, "occupant")
        clock = Path(self.mk("waiter-clock"))
        self.release = clock / "release"
        self.advance = clock / "advance"
        self.waiter = clock / "pid"
        stop = clock / "stop"
        # Set the clock back until the test advances it. The detached waiter uses the same clock as dispatch.
        write(clock / "sitecustomize.py", f"""import datetime, os, sys, time
from pathlib import Path

if Path(sys.argv[0]).name == "harness-work":
    def offset():
        return 0 if Path({str(self.advance)!r}).exists() else -{advance!r}

    wall, monotonic, sleep = time.time, time.monotonic, time.sleep
    time.time = lambda: wall() + offset()
    time.monotonic = lambda: monotonic() + offset()

    class Clock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + datetime.timedelta(seconds=offset())

    datetime.datetime = Clock
    if "--handoff-worker" in sys.argv:
        pid_file = Path({str(self.waiter)!r})
        def wait(seconds):
            if seconds >= 2:
                if Path({str(stop)!r}).exists():
                    sys.exit(0)
                pid = str(os.getpid())
                if not pid_file.exists() or pid_file.read_text() != pid:
                    tmp = pid_file.with_suffix("." + pid)
                    tmp.write_text(pid)
                    tmp.replace(pid_file)
                seconds = 0.05
            sleep(seconds)
        time.sleep = wait
""")
        self.work, claude = self.dispatch_tools(self.release)
        self.launch_log = clock / "launches.jsonl"
        self.land_env = dict(PATH=os.pathsep.join([os.path.dirname(self.work), self.env()["PATH"]]),
                             PYTHONPATH=str(clock), HARNESS_CLAUDE=claude, FAKECLAUDE_LOG=str(self.launch_log),
                             FAKECLAUDE_AGENTS='[{"id":"occupant","kind":"background","state":"working"}]',
                             HARNESS_START_WAIT="5", **CREDENTIALS)
        self.addCleanup(stop.touch)
        self.ok("land", "34", "--loop", cwd=self.wt, **self.land_env)
        self.assertTrue(wait_for(self.waiter.exists, timeout=5), "no waiter reached the capacity hold")
        self.assertEqual(self.worker_calls(self.launch_log), [])

    def dispatch(self, *flags):
        p = subprocess.run([self.work, "dispatch", *flags, "--json"], cwd=self.main, env=self.env(**self.land_env),
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def successor_started(self):
        return any(r.get("ticket") == 13 and r.get("bg_id") and not r.get("dispatch_pid") and not r.get("ended_at")
                   for r in self.worker_records(self.runs))

    def test_later_dispatch_recovers_successor_after_waiter_window(self):
        self.land_with_held_successor(advance=660)
        pid = int(self.waiter.read_text())
        self.advance.touch()
        self.assertTrue(wait_for(lambda: pid_gone(pid), timeout=5), "the first waiter outlived its window")
        self.assertEqual(self.worker_calls(self.launch_log), [])

        self.release.touch()
        self.assertEqual(self.dispatch("--all-projects")["projects"], [])
        self.assertTrue(wait_for(self.successor_started, timeout=5),
                        "an ordinary dispatch did not recover the held successor")
        self.assertEqual(self.worker_calls(self.launch_log), ["/harness:work 13"])

    def test_replaying_completed_land_does_not_dispatch_unrelated_ready_ticket(self):
        self.land_with_held_successor()
        self.release.touch()
        self.assertTrue(wait_for(self.successor_started, timeout=5), "the original successor did not start")
        self.assertEqual(self.worker_calls(self.launch_log), ["/harness:work 13"])

        merged = land_view(headRefOid=self.fixture_branch_head, state="MERGED")
        self.capacity_board(views=[merged], successor_ready=False)
        preview = self.dispatch("--only", "11", "--dry-run")
        self.assertEqual([r["number"] for r in preview["plan"]], [11], preview)
        self.ok("land", "34", "--loop", **self.land_env)
        self.assertEqual(self.worker_calls(self.launch_log), ["/harness:work 13"])
        self.assertEqual(self.successor_writes(), [])

    def test_retry_recovers_abandoned_reservation_but_never_restarts_a_served_successor(self):
        for started in (False, True):
            with self.subTest(started=started):
                self.setUp()
                self.land_with_held_successor(advance=240)
                pid = int(self.waiter.read_text())
                # Both records appeared after the hold, but only one ever launched. Keep #13 ready in both rows.
                started_at = iso_ago(seconds=210)
                stamp = started_at.translate(str.maketrans("", "", "-:TZ"))
                path = self.runs / f"{self.key()}-13-{stamp}-0123456789ab.json"
                record = {"id": path.stem, "repo": self.main, "ticket": 13, "venue": "bg", "worktree": None,
                          "branch": None, "started_at": started_at, "ended_at": None, "exit": None, "outcome": None,
                          "log": str(path.with_suffix(".log"))}
                if started:
                    record.update(bg_id="served", ended_at=iso_ago(minutes=1), outcome="ok", exit=0,
                                  branch="t/13-successor", worktree=os.path.join(self.main, ".claude/worktrees",
                                                                                "t-13-successor"))
                else:
                    dispatcher = subprocess.Popen([sys.executable, "-c", "pass"], env=self.env())
                    self.assertEqual(dispatcher.wait(timeout=5), 0)
                    record["dispatch_pid"] = dispatcher.pid
                write(path, json.dumps(record))
                self.advance.touch()
                self.release.touch()
                self.assertTrue(wait_for(lambda: pid_gone(pid), timeout=5), "the waiter did not resolve the hold")
                self.assertEqual(self.worker_calls(self.launch_log), [] if started else ["/harness:work 13"])
                if started:
                    self.assertEqual(self.successor_writes(), [])

    def worker_calls(self, log):
        return [c["argv"][-1] for c in self.jsonl(log) if "--bg" in c["argv"]]

    @staticmethod
    def worker_records(folder):
        records = []
        for path in folder.glob("*.json"):
            if path.name.startswith(".") or path.name.endswith(".mcp.json"):
                continue
            try:
                records.append(json.loads(path.read_text(encoding="utf-8")))
            except (FileNotFoundError, ValueError):
                continue
        return records

    def live_tickets(self, folder):
        return [r["ticket"] for r in self.worker_records(folder) if r.get("venue") == "bg" and not r.get("ended_at")]

    def successor_writes(self):
        return [argv for argv in fakegh.gh_view(fakegh.log_entries(self.gh_log), self.scenario_path)
                if argv[:2] in (["issue", "edit"], ["issue", "comment"]) and argv[2] in ("11", "13")]
