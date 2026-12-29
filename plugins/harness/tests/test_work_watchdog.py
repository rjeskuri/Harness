"""Tests for Gemini startup liveness, clean-start rollback + failure alerts, and self-healing `harness-work watchdog`."""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

import fakegh
import launchd_support
from gitrepo_support import run_in_process
from work_support import (
    AUTODISPATCH,
    IN_PROGRESS,
    PLUGIN_DIR,
    READY,
    TOOL,
    ProjectsTest,
    WorkTest,
    draft,
    executable,
    issue,
    pid_gone,
    ready_row,
    setUpModule,
    sha12,
    tearDownModule,
    wait_for,
    write,
)

__all__ = ["setUpModule", "tearDownModule"]

NOW = "2026-12-21T09:00:00Z"
WATCHDOG_LABEL = "com.ryaneskuri.harness-watchdog"
LIMIT = 3                           # the ticket (#836): counted tries of a ticket in seven days

FAKE_NOTIFY = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["NOTIFY_LOG"], "a", encoding="utf-8") as fh:
    print(json.dumps(sys.argv[1:]), file=fh)
'''

FAKE_LAUNCHCTL = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["LAUNCHCTL_LOG"], "a", encoding="utf-8") as fh:
    print(json.dumps(["launchctl", *sys.argv[1:]]), file=fh)
sys.exit(0)
'''

FAKE_AGY = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("1.5.25")
    sys.exit(0)
if args == ["models"]:
    print("gemini-4-neon-high  Gemini 4 Neon (High)")
    sys.exit(0)
if args == ["usage", "--json"]:
    print(json.dumps({"command": {"data": {"groups": [{"buckets": [{"remaining_fraction": 0.9}]}]}}}))
    sys.exit(0)

opts = {}
i = 0
while i < len(args):
    a = args[i]
    if a.startswith("--") and i + 1 < len(args):
        opts[a[2:]] = args[i + 1]
        i += 2
    else:
        i += 1

log_file = opts.get("log-file")
model = opts.get("model", "gemini-4-neon-high")
mode = opts.get("mode", "accept-edits")
if log_file:
    Path(log_file).write_text(
        f'Propagating selected model override to backend: label="Gemini 4 Neon (High)"\n'
        f"SetCycleMode called: {mode}\n"
        f"Created conversation 0d84951d-25fb-4e76-ab0d-8f40977e48be\n"
        f"URL: https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse\n",
        encoding="utf-8",
    )

with open(os.environ["AGY_CALLS"], "a", encoding="utf-8") as fh:
    print(json.dumps({"cwd": os.getcwd(), "mode": mode, "model": model, "args": args}), file=fh)

# Simulate harness-work start posting "Started on" by appending to FAKEGH_SCENARIO
import re as _re
arg_match = _re.search(r"Arguments:\s*(\d+)", opts.get("print", ""))
sc_file = os.environ.get("FAKEGH_SCENARIO")
if arg_match and sc_file and Path(sc_file).is_file():
    num = arg_match.group(1)
    sc_path = Path(sc_file)
    sc = json.loads(sc_path.read_text(encoding="utf-8"))
    comment = {
        "author": {"login": "rjeskuri"},
        "createdAt": "2026-12-21T09:00:05Z",
        "url": f"https://github.com/o/r/issues/{num}#issuecomment-started-wd",
        "body": f"Started on t/{num}-wd (fakehost, gemini)\n\n<!-- harness -->",
    }
    for call in sc.get("calls", []):
        target = None
        if call.get("match") == ["issue", "view", num] and isinstance(call.get("stdout_json"), dict):
            target = call["stdout_json"]
        elif str(call.get("issue")) == num and isinstance(call.get("data"), dict):
            target = call["data"]
        if target is not None:
            target.setdefault("comments", []).append(comment)
    tmp_sc = sc_path.with_suffix(".wd")
    tmp_sc.write_text(json.dumps(sc), encoding="utf-8")
    os.replace(tmp_sc, sc_path)

if os.path.exists(os.environ["AGY_CALLS"] + ".refuse"):      # the session starts, then the quota refuses it
    print('AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "short_error": "quota reached"}')
    sys.exit(1)
print(json.dumps({"conversation_id": "0d84951d-25fb-4e76-ab0d-8f40977e48be", "status": "SUCCESS", "response": "done"}))
'''


def exited(pid):
    """`pid_gone`, reaping `pid` first when it is this process's child (a tool call run in process launched it):
    an exited child stays a zombie, which `pid_gone` alone takes for a live process."""
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:           # not our child: a tool call in a process of its own launched it
        pass
    return pid_gone(pid)


class WatchdogAndLivenessTest(WorkTest):
    def setUp(self):
        super().setUp()
        self.notify_log = os.path.join(self.tmp, "notify.log")
        self.launch_log = os.path.join(self.tmp, "launchctl.log")
        self.agy_log_calls = os.path.join(self.tmp, "agy.calls")
        self.stub_bin = os.path.join(self.tmp, "wd-stubs")
        os.makedirs(self.stub_bin, exist_ok=True)
        executable(os.path.join(self.stub_bin, "terminal-notifier"), FAKE_NOTIFY)
        self.launchctl = executable(os.path.join(self.stub_bin, "launchctl"), FAKE_LAUNCHCTL)
        self.agy = executable(os.path.join(self.stub_bin, "agy"), FAKE_AGY)
        self.lib_path = str(PLUGIN_DIR / "lib")
        if self.lib_path not in sys.path:
            sys.path.insert(0, self.lib_path)

    def wd_env(self, **extra):
        env = self.env(
            HARNESS_NOW=NOW,
            HARNESS_START_WAIT="0.4",
            HARNESS_POLL_SECONDS="0.05",
            HARNESS_AGY=self.agy,
            HARNESS_LAUNCHCTL=self.launchctl,
            NOTIFY_LOG=self.notify_log,
            LAUNCHCTL_LOG=self.launch_log,
            AGY_CALLS=self.agy_log_calls,
            PATH=self.stub_bin + os.pathsep + os.environ.get("PATH", ""),
        )
        env.update(extra)
        return env

    def notifications(self):
        if not os.path.exists(self.notify_log):
            return []
        with open(self.notify_log, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def agy_calls(self):
        if not os.path.exists(self.agy_log_calls):
            return []
        with open(self.agy_log_calls, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def seed_gemini_verified_writer(self):
        """Seed host ~/.gemini + ~/.claude/harness verification records so Gemini preflight succeeds."""
        from harness_lib import gemini_readiness, providers
        from harness_lib.paths import canonical_path, repo_key

        gemini_dir = Path(self.home, ".gemini")
        harness_dir = Path(self.home, ".claude", "harness")
        (gemini_dir / "antigravity-cli").mkdir(parents=True, exist_ok=True)
        (gemini_dir / "config").mkdir(parents=True, exist_ok=True)
        repo_canon = canonical_path(self.repo)
        write(
            gemini_dir / "antigravity-cli" / "settings.json",
            json.dumps({"trustedWorkspaces": [repo_canon], "permissions": {"allow": []}}),
        )
        adapter = PLUGIN_DIR / "hooks" / "gemini_pretool.py"
        write(
            gemini_dir / "config" / "hooks.json",
            json.dumps({
                "harness": {
                    "enabled": True,
                    "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": f"python3 {adapter}"}]}],
                }
            }),
        )
        write(
            harness_dir / "gemini" / "canary.json",
            json.dumps({
                "ok": True,
                "agy_version": "1.5.25",
                "adapter_sha256": gemini_readiness.sha256_file(adapter),
                "at": NOW,
            }),
        )
        old_home = os.environ.get("HOME")
        old_agy = os.environ.get("HARNESS_AGY")
        try:
            os.environ["HOME"] = self.home
            os.environ["HARNESS_AGY"] = self.agy
            snap = gemini_readiness.check(repo_canon, "writer", plugin_root=PLUGIN_DIR, gemini_root=gemini_dir)
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
            if old_agy is None:
                os.environ.pop("HARNESS_AGY", None)
            else:
                os.environ["HARNESS_AGY"] = old_agy
        self.assertIsNotNone(snap["current"], snap)
        obs = {
            "purpose": "writer",
            "repo": repo_canon,
            "verified_at": NOW,
            "tuple": dict(snap["current"]),
            "checks": {name: {"ok": True} for name in providers.GEMINI_WRITER_CHECKS},
        }
        write(harness_dir / "repos" / repo_key(repo_canon) / "gemini" / "writer.json", json.dumps(obs))

    def test_gemini_start_wait_default_and_streaming_liveness_prevents_sigterm(self):
        from harness_lib import work_core, work_runs

        old_wait = os.environ.pop("HARNESS_START_WAIT", None)
        try:
            self.assertEqual(work_runs.start_wait([{"venue": "gemini"}]), work_core.GEMINI_START_WAIT)
            self.assertGreaterEqual(work_core.GEMINI_START_WAIT, 180.0)
            self.assertEqual(work_runs.start_wait([{"venue": "bg"}]), work_core.START_WAIT)
            os.environ["HARNESS_START_WAIT"] = "3.5"
            self.assertEqual(work_runs.start_wait([{"venue": "gemini"}]), 3.5)
        finally:
            if old_wait is None:
                os.environ.pop("HARNESS_START_WAIT", None)
            else:
                os.environ["HARNESS_START_WAIT"] = old_wait

        # Spawn a live detached child process and write an active .agy.log with streamGenerateContent.
        def _cleanup_proc(proc):
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.SubprocessError:
                    pass

        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(_cleanup_proc, proc)
        agy_log = os.path.join(self.runs_dir(), "stream-live.agy.log")
        write(
            agy_log,
            "Created conversation 0d84951d-25fb-4e76-ab0d-8f40977e48be\n"
            "URL: https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse\n",
        )
        record = {
            "id": f"{self.key}-144-20261221085137-live",
            "ticket": 144,
            "repo": os.path.realpath(self.repo),
            "worktree": self.repo,
            "branch": "t/144-live",
            "venue": "gemini",
            "driver": "gemini",
            "pid": proc.pid,
            "started_at": work_core.iso(work_core.now()),
            "ended_at": None,
            "outcome": None,
            "log": os.path.join(self.runs_dir(), "stream-live.log"),
            "agy_log": agy_log,
        }
        self.scenario(issues=[issue(144, labels=["task", "status:in-progress", "size:S", "risk:low"])])

        old_env = {k: os.environ.get(k) for k in ("HOME", "HARNESS_START_WAIT", "HARNESS_POLL_SECONDS", "HARNESS_GH", "FAKEGH_SCENARIO", "FAKEGH_LOG")}
        try:
            os.environ.update(
                HOME=self.home,
                HARNESS_START_WAIT="0.15",
                HARNESS_POLL_SECONDS="0.05",
                HARNESS_GH=self.env()["HARNESS_GH"],
                FAKEGH_SCENARIO=self.scenario_path,
                FAKEGH_LOG=self.gh_log,
            )
            repo = work_core.Repo(self.repo)
            work_runs.save_run(record)
            bad = work_runs.confirm_started(repo, [(record, 0)])
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.assertEqual(bad, {}, f"streaming Gemini run should not be timed out: {bad}")
        self.assertIsNone(record.get("ended_at"))
        self.assertFalse(pid_gone(proc.pid), "confirm_started must NOT SIGTERM an actively streaming agy process")

    def test_hung_dispatch_timeout_rolls_back_clean_ticket_and_notifies_but_keeps_dirty_worktree(self):
        from harness_lib import work_core, work_runs

        # Create clean linked worktree for #144 and dirty linked worktree for #145.
        wt_clean = os.path.join(self.repo, ".claude", "worktrees", "t-144-clean")
        wt_dirty = os.path.join(self.repo, ".claude", "worktrees", "t-145-dirty")
        self.git(self.repo, "worktree", "add", "-q", "-b", "t/144-clean", wt_clean, "main")
        self.git(self.repo, "worktree", "add", "-q", "-b", "t/145-dirty", wt_dirty, "main")
        write(os.path.join(wt_dirty, "wip.txt"), "uncommitted progress\n")

        def _cleanup_proc(proc):
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.SubprocessError:
                    pass

        proc_clean = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        proc_dirty = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(_cleanup_proc, proc_clean)
        self.addCleanup(_cleanup_proc, proc_dirty)

        rec_clean = {
            "id": f"{self.key}-144-20261221085137-hung",
            "ticket": 144,
            "repo": os.path.realpath(self.repo),
            "worktree": wt_clean,
            "branch": "t/144-clean",
            "venue": "gemini",
            "driver": "gemini",
            "pid": proc_clean.pid,
            "started_at": work_core.iso(work_core.now()),
            "ended_at": None,
            "outcome": None,
            "log": os.path.join(self.runs_dir(), "hung144.log"),
            "agy_log": os.path.join(self.runs_dir(), "hung144.agy.log"),
        }
        rec_dirty = {
            "id": f"{self.key}-145-20261221085137-hung",
            "ticket": 145,
            "repo": os.path.realpath(self.repo),
            "worktree": wt_dirty,
            "branch": "t/145-dirty",
            "venue": "gemini",
            "driver": "gemini",
            "pid": proc_dirty.pid,
            "started_at": work_core.iso(work_core.now()),
            "ended_at": None,
            "outcome": None,
            "log": os.path.join(self.runs_dir(), "hung145.log"),
            "agy_log": os.path.join(self.runs_dir(), "hung145.agy.log"),
        }
        self.scenario(issues=[
            issue(144, labels=["task", "status:in-progress", "size:S", "risk:low"]),
            issue(145, labels=["task", "status:in-progress", "size:S", "risk:low"]),
        ])

        old_env = {k: os.environ.get(k) for k in ("HOME", "PATH", "NOTIFY_LOG", "HARNESS_START_WAIT", "HARNESS_POLL_SECONDS", "HARNESS_GH", "FAKEGH_SCENARIO", "FAKEGH_LOG")}
        try:
            os.environ.update(
                HOME=self.home,
                PATH=self.stub_bin + os.pathsep + os.environ.get("PATH", ""),
                NOTIFY_LOG=self.notify_log,
                HARNESS_START_WAIT="0.15",
                HARNESS_POLL_SECONDS="0.05",
                HARNESS_GH=self.env()["HARNESS_GH"],
                FAKEGH_SCENARIO=self.scenario_path,
                FAKEGH_LOG=self.gh_log,
            )
            repo = work_core.Repo(self.repo)
            work_runs.save_run(rec_clean)
            work_runs.save_run(rec_dirty)
            bad = work_runs.confirm_started(repo, [(rec_clean, 0), (rec_dirty, 0)])
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.assertIn(144, bad)
        self.assertIn(145, bad)
        self.assertTrue(wait_for(lambda: proc_clean.poll() is not None, timeout=5))
        self.assertTrue(wait_for(lambda: proc_dirty.poll() is not None, timeout=5))
        self.assertTrue(rec_clean.get("rolled_back_to_ready"), rec_clean)
        self.assertFalse(rec_dirty.get("rolled_back_to_ready"), rec_dirty)
        # gh issue edit rolled #144 back to status:ready, and did NOT roll #145 back.
        edits = [a for a in self.gh_calls() if a[:2] == ["issue", "edit"]]
        self.assertTrue(any(a[2] == "144" and "status:ready" in a for a in edits), edits)
        self.assertFalse(any(a[2] == "145" and "status:ready" in a for a in edits), edits)
        # macOS notification fired so startup failure never goes quiet.
        notes = self.notifications()
        self.assertTrue(any("144" in " ".join(n) for n in notes), notes)

    def test_watchdog_rolls_back_and_restarts_stranded_gemini_run(self):
        self.seed_gemini_verified_writer()
        wt = os.path.join(self.repo, ".claude", "worktrees", "t-144-stranded")
        self.git(self.repo, "worktree", "add", "-q", "-b", "t/144-stranded", wt, "main")

        stranded = {
            "id": f"{self.key}-144-20261221085137-err1",
            "ticket": 144,
            "repo": os.path.realpath(self.repo),
            "worktree": wt,
            "branch": "t/144-stranded",
            "venue": "gemini",
            "driver": "gemini",
            "model": "gemini-4-neon-high",
            "mode": "accept-edits",
            "pid": 999999,
            "started_at": "2026-12-21T08:51:53Z",
            "ended_at": "2026-12-21T08:52:54Z",
            "exit": None,
            "outcome": "error",
            "error": "the session did not start within 60 s",
            "log": os.path.join(self.runs_dir(), "err1.log"),
        }
        write(Path(self.runs_dir(), f"{stranded['id']}.json"), json.dumps(stranded))
        self.scenario(
            issues=[issue(144, title="Retune flight", labels=["task", "status:in-progress", "size:S", "risk:low"])],
            ready=[],
        )

        # Dry-run plans rollback + restart without touching gh or launching agy.
        dry = self.work("watchdog", "--repo", self.repo, "--dry-run", "--json", env=self.wd_env())
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        dry_data = json.loads(dry.stdout)
        self.assertTrue(dry_data["dry_run"])
        self.assertEqual([r["ticket"] for r in dry_data["rolled_back"]], [144], dry_data)
        self.assertEqual([r["ticket"] for r in dry_data["restarted"]], [144], dry_data)
        self.assertEqual(self.agy_calls(), [])

        # Live watchdog rolls #144 back to status:ready and restarts it on Gemini!
        live = self.work("watchdog", "--repo", self.repo, "--json", env=self.wd_env())
        self.assertEqual(live.returncode, 0, live.stdout + live.stderr)
        live_data = json.loads(live.stdout)
        self.assertEqual([r["ticket"] for r in live_data["rolled_back"]], [144], live_data)
        self.assertEqual([r["ticket"] for r in live_data["restarted"]], [144], live_data)
        self.assertEqual(live_data["restarted"][0]["driver"], "gemini")
        self.assertTrue(wait_for(lambda: len(self.agy_calls()) == 1, timeout=10))

    def test_watchdog_alerts_once_when_retries_exhausted_and_never_loops(self):
        self.seed_gemini_verified_writer()
        wt = os.path.join(self.repo, ".claude", "worktrees", "t-144-capped")
        self.git(self.repo, "worktree", "add", "-q", "-b", "t/144-capped", wt, "main")

        for idx, ts in enumerate(("08:10:00Z", "08:30:00Z", "08:50:00Z"), start=1):
            rec = {
                "id": f"{self.key}-144-20261221{idx}-err",
                "ticket": 144,
                "repo": os.path.realpath(self.repo),
                "worktree": wt,
                "branch": "t/144-capped",
                "venue": "gemini",
                "driver": "gemini",
                "pid": 999990 + idx,
                "started_at": f"2026-12-21T{ts}",
                "ended_at": f"2026-12-21T{ts}",
                "exit": 1,
                "outcome": "error",
                "error": f"failure #{idx}",
                "log": os.path.join(self.runs_dir(), f"err{idx}.log"),
            }
            write(Path(self.runs_dir(), f"{rec['id']}.json"), json.dumps(rec))

        self.scenario(
            issues=[issue(144, title="Capped ticket", labels=["task", "status:in-progress", "size:S", "risk:low"])],
            ready=[],
        )

        first = self.work("watchdog", "--repo", self.repo, "--json", env=self.wd_env())
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        data1 = json.loads(first.stdout)
        self.assertEqual(data1["restarted"], [])
        self.assertEqual([r["ticket"] for r in data1["exhausted"]], [144], data1)
        self.assertTrue(data1["exhausted"][0]["alerted"])
        self.assertEqual(self.agy_calls(), [])
        notes1 = self.notifications()
        self.assertEqual(len(notes1), 1, notes1)
        self.assertIn("144", " ".join(notes1[0]))
        comments1 = [a for a in self.gh_calls() if a[:3] == ["issue", "comment", "144"]]
        self.assertEqual(len(comments1), 1, comments1)

        # Second watchdog tick must NOT re-alert or re-comment for the same exhausted run.
        second = self.work("watchdog", "--repo", self.repo, "--json", env=self.wd_env())
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        data2 = json.loads(second.stdout)
        self.assertEqual(data2["restarted"], [])
        self.assertFalse(data2["exhausted"][0]["alerted"])
        self.assertEqual(len(self.notifications()), 1)
        comments2 = [a for a in self.gh_calls() if a[:3] == ["issue", "comment", "144"]]
        self.assertEqual(len(comments2), 1)

    # ----------------------------------------------------------- #836: every restart the watchdog makes counts
    # #12 is a ticket whose earlier run left a draft pull request, so it stays in progress between runs; the fake gh
    # never changes a label by itself. Each watchdog pass is five minutes after the one before (`tick`).
    clock = dt.datetime.strptime(NOW, "%Y-%m-%dT%H:%M:%SZ")

    def tick(self, **delta):
        self.clock += dt.timedelta(**(delta or {"minutes": 5}))

    def at(self, **delta):
        return (self.clock + dt.timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def pass_env(self, **delta):
        """wd_env at the test's clock, with the fakes' own git and python3 first (fast) and every bg session of the
        fake claude still at work until its record is closed. Without harness-red's PYTHONPATH, which would make every
        pass a process of its own."""
        bins = os.pathsep.join([self.stub_bin, self.env()["PATH"]])
        working = json.dumps([{"id": "abc123", "kind": "background", "state": "working"}])
        env = self.wd_env(HARNESS_NOW=self.at(**delta), PATH=bins, FAKECLAUDE_AGENTS=working)
        env.pop("PYTHONPATH", None)
        return env

    def ended_run(self, outcome, name="first", **fields):
        """A run of #12 that somebody other than the watchdog started, ended `outcome` a minute ago."""
        self.tick()
        fields = dict(dict(venue="bg", bg_id="b0", started_at=self.at(minutes=-4), ended_at=self.at(minutes=-1)),
                      **fields)
        return self.write_run(12, id=f"{self.key}-12-{name}", outcome=outcome, **fields)

    def in_progress(self):
        self.scenario(issues=[issue(labels=IN_PROGRESS)], prs=draft(41))

    def watchdog(self, *flags, **extra):
        """One pass, five minutes after the last: its --json report."""
        self.tick()
        return self.ok_json("watchdog", "--repo", self.repo, "--json", *flags,
                            env=dict(self.pass_env(), **extra))

    def end_run(self, rid, outcome="usage-limit"):
        """The session of run `rid` ends with `outcome`: its record closed as the sweep closes one."""
        path = os.path.join(self.runs_dir(), f"{rid}.json")
        record = self.read_json(path)
        self.assertIsNone(record["ended_at"], record)
        record.update(ended_at=self.at(minutes=1), outcome=outcome)
        write(path, json.dumps(record))

    def restart(self, outcome="usage-limit"):
        """One pass that must restart #12; the new run then ends with `outcome`."""
        report = self.watchdog()
        self.assertEqual([r["ticket"] for r in report["restarted"]], [12], report)
        self.assertEqual(report["exhausted"], [], report)
        self.end_run(report["restarted"][0]["run"], outcome)

    def launches(self):
        """How many sessions were launched, of either driver."""
        return len([c for c in self.claude_calls() if "--bg" in c["argv"]]) + len(self.agy_calls())

    def alert_comments(self):
        return [a for a in self.gh_calls() if a[:3] == ["issue", "comment", "12"]]

    def assertStopped(self):
        """#12 is at the limit: two more passes start nothing and tell the owner once, by one notification and one
        comment, with every try counted once."""
        runs, launches = [r["id"] for r in self.run_records()], self.launches()
        notes, comments = len(self.notifications()), len(self.alert_comments())
        for alerted in (True, False):
            report = self.watchdog()
            self.assertEqual((report["restarted"], report["blocked"]), ([], []), report)
            self.assertEqual([(r["ticket"], r["runs"], r["alerted"]) for r in report["exhausted"]],
                             [(12, LIMIT, alerted)], report)
        self.assertEqual(self.launches(), launches)
        self.assertEqual([r["id"] for r in self.run_records()], runs)
        self.assertEqual(len(self.notifications()) - notes, 1, self.notifications())
        self.assertEqual(len(self.alert_comments()) - comments, 1, self.alert_comments())

    def assertDispatchSees(self, capped):
        """Plain `dispatch` counts as the watchdog does: it plans #12, or skips it at the limit."""
        data = self.ok_json("dispatch", "--dry-run", "--json", env=self.pass_env(minutes=2))
        self.assertEqual([r["number"] for r in data["plan"]], [] if capped else [12], data)
        self.assertEqual([(s["number"], s.get("runs")) for s in data["skipped"]], [(12, LIMIT)] if capped else [], data)

    def test_restarts_that_end_on_a_budget_still_count(self):
        # Whole path on Gemini: agy starts, its quota refuses it, the sweep closes the run `usage-limit` and holds the
        # budget, and the owner's reset lets the next pass start again.
        self.seed_gemini_verified_writer()
        write(self.agy_log_calls + ".refuse", "")
        self.in_progress()
        self.ended_run("usage-limit", venue="gemini", driver="gemini", pid=self.dead_pid())
        for done in range(LIMIT):
            self.assertDispatchSees(capped=False)
            report = self.watchdog()
            self.assertEqual([(r["ticket"], r["driver"]) for r in report["restarted"]], [(12, "gemini")], report)
            self.assertEqual(len(self.agy_calls()), done + 1)
            path = os.path.join(self.runs_dir(), report["restarted"][0]["run"] + ".json")
            record = self.read_json(path)
            self.assertTrue(wait_for(lambda pid=record["pid"]: exited(pid)))
            ended = self.clock.replace(tzinfo=dt.timezone.utc).timestamp() + 60
            os.utime(record["log"], (ended, ended))
            env = self.pass_env(minutes=2)
            self.ok("runs", "--sweep", "--json", env=env)
            self.assertEqual(self.read_json(path)["outcome"], "usage-limit")
            self.ok("budget", "reset", "gemini", env=env)
        self.assertDispatchSees(capped=True)
        self.assertStopped()

    def test_a_failed_start_counts(self):
        def folder_in_the_way():
            write(os.path.join(self.worktree_path(), "stray.txt"), "not a worktree\n")
            return {}

        def board_refuses():            # rolled back to ready earlier: the start is the ready list's, and gh fails
            self.scenario(issues=[issue(labels=READY)], ready=[ready_row(12)])
            self.add_calls({"match": ["issue", "edit"], "exit": 1, "stderr": "HTTP 502: Bad gateway\n"})
            return {}

        def never_starts():             # the session is launched and stopped; its record is kept, and counts once
            return {"FAKECLAUDE_NO_START": "1", "HARNESS_START_WAIT": "0.05"}

        for first, failing, tries in (("usage-limit", folder_in_the_way, 3), ("error", board_refuses, 2),
                                      ("error", never_starts, 2)):
            with self.subTest(first=first, failing=failing.__name__):
                self.setUp()                            # a fresh project
                self.in_progress()
                self.ended_run(first)
                extra = failing()
                for _ in range(tries):
                    report = self.watchdog(**extra)
                    self.assertEqual((report["restarted"], report["exhausted"]), ([], []), report)
                    self.assertEqual([b["ticket"] for b in report["blocked"]], [12], report)
                if failing is folder_in_the_way:        # nothing is in the way any more: still no further try
                    shutil.rmtree(self.worktree_path())
                    self.assertDispatchSees(capped=True)
                elif failing is board_refuses:
                    self.scenario(issues=[issue(labels=READY)], ready=[ready_row(12)])
                self.assertStopped()

    def test_failed_starts_leave_the_count_after_seven_days(self):
        self.in_progress()
        self.ended_run("usage-limit")
        write(os.path.join(self.worktree_path(), "stray.txt"), "not a worktree\n")
        for _ in range(LIMIT):
            self.assertEqual([b["ticket"] for b in self.watchdog()["blocked"]], [12])
        self.tick(days=6)
        shutil.rmtree(self.worktree_path())
        self.ended_run("error", name="owner")           # the owner's own run, six days later
        self.assertEqual([r["ticket"] for r in self.watchdog()["exhausted"]], [12])
        self.tick(days=1)
        self.restart()                                  # the owner's run is the only one left in the window
        self.restart()
        self.assertStopped()

    def test_a_budget_hold_is_not_a_restart(self):
        self.in_progress()
        self.ended_run("usage-limit")
        self.restart()
        runs = [r["id"] for r in self.run_records()]
        self.write_budget("subscription", 24 * 365)
        for _ in range(LIMIT - 1):                      # with the restart above, enough to reach the limit if counted
            report = self.watchdog()
            self.assertEqual((report["restarted"], report["exhausted"]), ([], []), report)
        self.ok("budget", "reset", "subscription", env=self.pass_env())
        # Nor is any other pass that starts nothing: critical memory pressure, a dry run.
        levels = write(os.path.join(self.tmp, "levels"), "4")
        for flags, extra in (((), {"FAKESYSCTL_LEVELS": str(levels)}), (("--dry-run",), {})):
            for _ in range(LIMIT - 1):
                self.assertEqual(self.watchdog(*flags, **extra)["exhausted"], [], (flags, extra))
        self.assertEqual([r["id"] for r in self.run_records()], runs)
        self.assertEqual(self.launches(), 1)
        self.restart()                                  # the two tries that were left are still there, and no more
        self.restart()
        self.assertStopped()

    def test_budget_ended_runs_the_watchdog_did_not_start_stay_uncounted(self):
        self.in_progress()
        for outcome in ("billing", "auth", "usage-limit"):
            self.ended_run(outcome, name=outcome)
        self.restart()
        for _ in range(LIMIT):                          # the owner's or the hourly job's dispatch, ended on a budget
            self.tick()
            [run] = self.ok_json("dispatch", "--only", "12", "--json",
                                 env=self.pass_env())["launched"]
            self.end_run(run["id"])
        self.restart()
        self.assertDispatchSees(capped=False)
        self.restart()
        self.assertDispatchSees(capped=True)
        self.assertStopped()

    def test_restarts_through_the_ready_list_count_in_an_autodispatch_repo(self):
        # Rolled back to ready, #12 is also in the list that a pass dispatches for an opted-in repository.
        self.commit_settings({AUTODISPATCH: "1"})
        self.scenario(issues=[issue(labels=READY)], ready=[ready_row(12)])
        self.ended_run("usage-limit")
        for _ in range(LIMIT):
            self.restart()
        self.assertStopped()
        # The limit is #12's own: a ready ticket that never ran still starts.
        self.scenario(issues=[issue(labels=READY), issue(13, labels=READY, title="Another one")],
                      ready=[ready_row(12), ready_row(13, title="Another one")])
        report = self.watchdog()
        self.assertEqual([r["ticket"] for r in report["restarted"]], [13], report)

    def test_watchdog_install_and_uninstall_launchd(self):
        uid = os.getuid()
        plist = os.path.join(self.home, "Library", "LaunchAgents", f"{WATCHDOG_LABEL}.plist")
        log = os.path.join(self.home, ".claude", "harness", "dispatch", "watchdog.log")

        p = self.work("watchdog", "--install-launchd", env=self.wd_env())
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(os.path.isfile(plist))
        with open(plist, "rb") as fh:
            job = plistlib.load(fh)
        self.assertEqual(job.get("Label"), WATCHDOG_LABEL)
        self.assertEqual(job.get("StartInterval"), 300)
        self.assertIs(job.get("RunAtLoad"), True)
        self.assertEqual(job.get("ProgramArguments")[1:], [os.path.realpath(TOOL), "watchdog", "--max", "8"])
        self.assertEqual((job.get("StandardOutPath"), job.get("StandardErrorPath")), (log, log))

        p2 = self.work("watchdog", "--uninstall-launchd", env=self.wd_env())
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        self.assertFalse(os.path.exists(plist))
        with open(self.launch_log, encoding="utf-8") as fh:
            calls = [json.loads(line) for line in fh if line.strip()]
        self.assertIn(["launchctl", "bootstrap", f"gui/{uid}", plist], calls)
        self.assertIn(["launchctl", "bootout", f"gui/{uid}/{WATCHDOG_LABEL}"], calls)

        # #838: once a release is published the program is the link's, whichever file ran; the rest stays
        linked = dict(job, ProgramArguments=[job["ProgramArguments"][0],
                                             launchd_support.linked(self.home, "harness-work"),
                                             "watchdog", "--max", "8"])
        for how, script in launchd_support.starts(self.home, "harness-work"):
            with self.subTest(started_from=how):
                p = run_in_process(script, ["watchdog", "--install-launchd"], cwd=self.repo, env=self.wd_env())
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                with open(plist, "rb") as fh:
                    self.assertEqual(plistlib.load(fh), linked)


class WatchdogSummaryTest(ProjectsTest):
    """#855: the last line of a tick is true and carries its time, and a dead post-land dispatch is set aside once.
    Two registered projects that did not opt in to autodispatch, so a tick starts only what a case puts on record."""

    PROJECTS = {"alpha-app": None, "beta-app": None}

    def tick(self, *flags):
        p = self.work("watchdog", *flags, cwd=self.elsewhere, env=self.env(HARNESS_NOW=NOW))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def assertSummary(self, p, text):
        """The last line of the tick `p` says `text` at the tool's clock, and calls nothing healthy unless `text`
        does."""
        last = p.stdout.splitlines()[-1]
        self.assertIn(text, last)
        self.assertIn(NOW, last)
        self.assertEqual("healthy" in last, "healthy" in text, last)

    def assertTick(self, text, unread=(), projects=2):
        """The last line of a live tick, then what `--json` reports (a dry run, which changes nothing)."""
        self.assertSummary(self.tick(), text)
        report = json.loads(self.tick("--dry-run", "--json").stdout)
        self.assertEqual((report.get("at"), report.get("unread"), report.get("projects")),
                         (NOW, list(unread), projects), report)

    def ended_run(self, name, number):
        """A run of project `name`'s ticket that failed two minutes before the tick."""
        main = os.path.realpath(self.projects[name])
        self.write_run(number, id=f"{sha12(main)}-{number}-first", repo=main, venue="bg", bg_id=f"b{number}",
                       worktree=os.path.join(main, ".claude", "worktrees", f"t-{number}-x"), outcome="error",
                       started_at="2026-12-21T08:50:00Z", ended_at="2026-12-21T08:58:00Z")

    def unreadable_ticket(self, name, number):
        """A ticket with an ended run whose issue gh cannot read."""
        self.ended_run(name, number)
        data = self.read_json(self.scenario_of(name))
        data["calls"] = fakegh.as_rest([{"match": ["issue", "view", str(number)], "exit": 1,
                                         "stderr": "check your internet connection\n"}]) + data["calls"]
        write(self.scenario_of(name), json.dumps(data))

    def handoff(self, repo, parent, **ago):
        """A saved post-land dispatch of `repo` that expired `ago`, by the real clock as `save_handoff` writes it:
        (its path, its bytes)."""
        path = Path(self.home, ".claude", "harness", "dispatch", "handoffs", f"{sha12(repo)}-{parent}.json")
        write(path, json.dumps({"repo": repo, "parent": parent, "ticket": 13, "parents": [], "known": [],
                                "env_limit": None, "driver": None,
                                "expires": time.time() - dt.timedelta(**ago).total_seconds()}))
        return path, path.read_bytes()

    def set_aside(self):
        """{name: bytes} of the side folder."""
        folder = Path(self.home, ".claude", "harness", "dispatch", "handoffs-dead")
        return {p.name: p.read_bytes() for p in folder.glob("*")}

    def test_an_unread_project_is_not_healthy(self):
        def one_list():
            self.board("beta-app", failing=True)

        def two_tickets_of_one_project():
            self.unreadable_ticket("beta-app", 31)
            self.unreadable_ticket("beta-app", 32)

        def both_lists():
            self.board("alpha-app", failing=True)
            self.board("beta-app", failing=True)

        for broken, unread in ((one_list, ["beta-app"]), (two_tickets_of_one_project, ["beta-app"]),
                               (both_lists, ["alpha-app", "beta-app"])):
            with self.subTest(broken=broken.__name__):
                self.setUp()
                broken()
                self.assertTick(f"could not read {len(unread)} of 2 projects", unread)

    def test_the_summary_says_what_the_tick_did_and_when(self):
        # A project with an open incident was read; #21 is a ticket the tick restarts.
        for beta, restarts, text, unread in (
                ({}, False, "all queues healthy", []),
                ({"incidents": (5,)}, False, "all queues healthy", []),
                ({}, True, "restarted 1", []),
                ({"failing": True}, True, "restarted 1, could not read 1 of 2 projects", ["beta-app"])):
            with self.subTest(beta=beta, restarts=restarts):
                self.setUp()
                self.board("beta-app", **beta)
                if restarts:
                    self.board("alpha-app", ready=(21,))
                    self.ended_run("alpha-app", 21)
                self.assertTick(text, unread)
                self.assertEqual(self.launches(), [("alpha-app", 21)] if restarts else [])

    def test_a_locked_tick_carries_its_time(self):
        lock = write(os.path.join(self.home, ".claude", "harness", "dispatch", "watchdog.lock"), "")
        with open(lock, encoding="utf-8") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            self.assertSummary(self.tick(), "locked")
            report = json.loads(self.tick("--json").stdout)
        self.assertEqual({k: report.get(k) for k in ("skipped", "at", "unread", "projects")},
                         {"skipped": "locked", "at": NOW, "unread": [], "projects": 0})

    def test_a_folder_that_is_no_project_is_skipped_silently(self):
        self.mk("plain-folder")
        self.projects["no-origin"] = self.mk("no-origin")
        self.git(self.projects["no-origin"], "init", "-q", "-b", "main")
        write(self.scenario_of("no-origin"), json.dumps(        # as gh answers in a repository without a remote
            {"calls": [{"match": ["api"], "exit": 1, "stderr": "no git remotes found\n"}]}))
        skipped = ("moved-away", "plain-folder", "no-origin")
        self.register(*skipped, "alpha-app")
        self.assertEqual(self.tick().stderr, "")
        self.assertTick("all queues healthy", projects=1)
        self.register(*skipped, "alpha-app", "beta-app")
        self.board("beta-app", failing=True)            # nor do they count beside a project that was not read
        self.assertTick("could not read 1 of 2 projects", ["beta-app"])

    def test_a_dead_handoff_is_set_aside_once(self):
        path, content = self.handoff(os.path.join(self.tmp, "moved-away"), 41, minutes=1)
        self.tick("--dry-run")                          # moves nothing
        self.assertEqual((path.exists(), self.set_aside()), (True, {}))
        warnings = [line for _ in range(2) for line in self.tick().stderr.splitlines()]
        self.assertEqual(len(warnings), 1, warnings)
        self.assertEqual((path.exists(), self.set_aside()), (False, {path.name: content}))

    def test_a_handoff_is_retried_for_seven_days(self):
        for ago, dead in (({"days": 6, "hours": 23}, False), ({"days": 7, "hours": 1}, True)):
            with self.subTest(ago=ago):
                self.setUp()
                self.board("alpha-app", ready=(13,))
                path, content = self.handoff(os.path.realpath(self.projects["alpha-app"]), 12, **ago)
                self.tick()
                self.assertEqual(self.launches(), [] if dead else [("alpha-app", 13)])
                self.assertEqual((path.exists(), self.set_aside()), (not dead, {path.name: content} if dead else {}))


if __name__ == "__main__":
    unittest.main()
