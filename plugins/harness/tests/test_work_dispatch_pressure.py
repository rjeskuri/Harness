"""Local dispatch holds new workers while macOS reports memory pressure (#704).

The probe is HARNESS_SYSCTL, an executable read as `sysctl [-n] kern.memorystatus_vm_pressure_level` (1 normal,
2 warning, 4 critical); the tests point it at fakesysctl.py, whose answers come from FAKESYSCTL_LEVELS. The owner's
switch is HARNESS_MEM_GUARD=off in ~/.claude/settings.json; it turns off only the pressure gate."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from typing import ClassVar

from work_support import (
    AUTODISPATCH,
    CREDENTIALS,
    TOOL,
    ProjectsTest,
    setUpModule,  # noqa: F401 - unittest module fixture
    tearDownModule,  # noqa: F401 - unittest module fixture
    wait_for,
    write,
)

CAPACITY = r"(?i)\b(?:capacity|slots?|limit|ceiling|hold|held|full|reached)\b|HARNESS_(?:MACHINE|DISPATCH)_MAX"
PRESSURE = r"(?i)\bpressure\b"
LEVELS = {"2": "warning", "4": "critical"}


class DispatchPressure(ProjectsTest):
    PROJECTS: ClassVar = {"alpha-app": {AUTODISPATCH: "1"}, "beta-app": {AUTODISPATCH: "1"}}
    machine_max = None

    def env(self, **extra):
        return super().env(FAKESYSCTL_LEVELS=os.path.join(self.tmp, "pressure"), **CREDENTIALS, **extra)

    def pressure(self, *answers):
        """The fake probe's answers from now on (one answer: a constant level), its call log cleared."""
        path = os.path.join(self.tmp, "pressure")
        write(path, " ".join(answers) + "\n")
        if os.path.exists(path + ".calls"):
            os.unlink(path + ".calls")

    def probes(self):
        path = os.path.join(self.tmp, "pressure.calls")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def dispatch(self, project, *args, env=None):
        if project is None:
            args = ("--all-projects", *args)
        p = self.work("dispatch", *args, cwd=self.projects.get(project, self.elsewhere), env=env or self.env())
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def assertPressureHold(self, data, numbers, level):
        held = {s["number"]: s["why"] for s in data["skipped"] if s["number"] in numbers}
        self.assertEqual(sorted(held), sorted(numbers), data)
        for why in held.values():
            self.assertRegex(why, PRESSURE, data)
            self.assertRegex(why, rf"(?i)\b{LEVELS[level]}\b", data)

    def assertNothingStarted(self, before):
        self.assertEqual(self.launches(), [])
        for project in self.projects:
            self.assertEqual(self.started_in(project), [])
        self.assertEqual(self.runs_snapshot(), before)

    # ----------------------------------------------------------- known levels
    def test_known_pressure_holds_new_work_and_leaves_live_workers(self):
        for level, flags in (("1", ()), ("2", ()), ("4", ("--only", "21"))):
            with self.subTest(level=level, flags=flags):
                self.setUp()
                self.pressure(level)
                self.board("alpha-app", ready=(21,), live=(40,))
                self.live_run("alpha-app", 40, "live40")
                env = self.env(FAKECLAUDE_AGENTS=self.agents({"live40": "working"}))
                before = self.runs_snapshot()

                preview = json.loads(self.dispatch("alpha-app", *flags, "--json", "--dry-run", env=env).stdout)
                self.assertNothingStarted(before)
                self.assertTrue(self.probes(), "dispatch never read the pressure level")
                self.assertTrue(all("kern.memorystatus_vm_pressure_level" in p["argv"] for p in self.probes()))
                if level == "1":
                    self.assertEqual([r["number"] for r in preview["plan"]], [21], preview)
                    data = json.loads(self.dispatch("alpha-app", *flags, "--json", env=env).stdout)
                    self.assertEqual(data["failed"], [], data)
                    self.assertEqual([r["ticket"] for r in data["launched"]], [21], data)
                    self.assertEqual(self.launches(), [("alpha-app", 21)])
                    continue
                self.assertEqual(preview["plan"], [], preview)
                self.assertPressureHold(preview, [21], level)

                data = json.loads(self.dispatch("alpha-app", *flags, "--json", env=env).stdout)
                self.assertEqual((data["launched"], data["failed"]), ([], []), data)
                self.assertPressureHold(data, [21], level)
                self.assertEqual(data["capacity_held"], [21], data)
                # The live worker's record is untouched and the held ticket keeps its board state (no edit).
                self.assertNothingStarted(before)

                text = self.dispatch("alpha-app", *flags, env=env)
                self.assertRegex(text.stdout, rf"(?im)^.*#21\b.*\bpressure\b.*\b{LEVELS[level]}\b"
                                              rf"|^.*#21\b.*\b{LEVELS[level]}\b.*\bpressure\b", text.stdout)
                self.assertNotIn("would start", text.stdout)
                self.assertNothingStarted(before)

    def test_healthy_plan_then_warning_at_reservation_admits_nothing(self):
        self.board("alpha-app", ready=(21, 22))
        for flags in (("--json",), ()):
            with self.subTest(flags=flags):
                self.pressure("1", "2")       # the first reading normal, every later one warning
                p = self.dispatch("alpha-app", "--max", "9", *flags)
                self.assertNothingStarted({})
                calls = self.probes()
                self.assertGreaterEqual(len(calls), 2, "no recheck of the pressure level at reservation")
                self.assertEqual([c["lock"] for c in calls if c["lock"] == "held"], [],
                                 "the pressure probe ran while the dispatch lock was held")
                if flags:
                    data = json.loads(p.stdout)
                    self.assertEqual((data["launched"], data["failed"]), ([], []), data)
                    self.assertPressureHold(data, [21, 22], "2")
                    self.assertCountEqual(data["capacity_held"], [21, 22], data)
                else:
                    self.assertRegex(p.stdout, r"(?im)^.*#21\b.*\bpressure\b", p.stdout)

    def test_pressure_rising_while_waiting_for_the_lock_admits_nothing(self):
        """A reading taken before a wait for the dispatch lock does not admit: pressure that rises while another
        process holds the lock holds the ticket once the lock is free (review finding on 195b634)."""
        self.board("alpha-app", ready=(21,))
        self.pressure("1")
        lock_path = write(os.path.join(self.home, ".claude", "harness", "dispatch.lock"), "")
        with open(lock_path) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            proc = subprocess.Popen([sys.executable, TOOL, "dispatch", "--max", "9", "--json"],
                                    cwd=self.projects["alpha-app"], env=self.env(), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                # Both normal readings taken (the plan's and the recheck before reservation), then the dispatcher
                # waits on the lock, with the lock file open.
                read = wait_for(lambda: len(self.probes()) >= 2 or proc.poll() is not None, timeout=20)
                self.assertTrue(read and proc.poll() is None, "dispatch never read the pressure level")
                waiting = wait_for(lambda: proc.poll() is not None or os.path.realpath(lock_path) in subprocess.run(
                    ["lsof", "-a", "-p", str(proc.pid), "-Fn"], capture_output=True, text=True).stdout, timeout=3)
                self.assertTrue(waiting and proc.poll() is None, "dispatch is not waiting for the dispatch lock")
                write(os.path.join(self.tmp, "pressure"), "2\n")     # every later reading: warning
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
            out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, out + err)
        data = json.loads(out)
        self.assertEqual((data["launched"], data["failed"]), ([], []), data)
        self.assertEqual(data["capacity_held"], [21], data)
        self.assertPressureHold(data, [21], "2")
        self.assertNothingStarted({})

    # ----------------------------------------------------------- recovery of a held post-land dispatch
    def test_held_after_request_resumes_once_after_recovery(self):
        self.board("alpha-app", ready=(13,))
        env = self.env(FAKECLAUDE_BG_ID="succ13", FAKECLAUDE_AGENTS=self.agents({"succ13": "working"}))
        self.pressure("2")
        # As harness-pr land asks after landing #12.
        land = self.dispatch("alpha-app", "--after", "12", "--defer-after", env=env)
        self.assertRegex(land.stdout, r"(?im)^.*#13\b.*\bpressure\b", land.stdout)
        self.assertNothingStarted({})
        saved = self.handoffs()
        self.assertTrue(saved, "the pressure hold queued no post-land recheck")

        # A dry run at warning plans nothing and changes no recovery state.
        preview = json.loads(self.dispatch("alpha-app", "--after", "12", "--dry-run", "--json", env=env).stdout)
        self.assertEqual(preview["plan"], [], preview)
        self.assertEqual(preview["after"].get("successor"), 13, preview)
        self.assertPressureHold(preview, [13], "2")
        self.assertEqual(self.handoffs(), saved)
        self.assertNothingStarted({})

        # Pressure recovers: the saved successor launches once, whoever rechecks first (this retry or the waiter).
        self.pressure("1")
        data = json.loads(self.dispatch("alpha-app", "--after", "12", "--json", env=env).stdout)
        self.assertEqual(data["failed"], [], data)
        self.assertTrue(wait_for(lambda: self.launches() == [("alpha-app", 13)]), self.launches())
        again = json.loads(self.dispatch("alpha-app", "--after", "12", "--json", env=env).stdout)
        self.assertEqual((again["launched"], again["failed"]), ([], []), again)
        self.assertEqual(self.launches(), [("alpha-app", 13)])
        self.assertEqual(len([r for r in self.run_records() if r["ticket"] == 13 and not r.get("ended_at")]), 1)
        self.assertEqual([a for a in self.project_gh_calls("alpha-app") if "status:blocked" in a], [])

    def handoffs(self):
        """{name: bytes} of the saved post-land dispatch requests."""
        folder = os.path.join(self.home, ".claude", "harness", "dispatch")
        out = {}
        for root, _, names in os.walk(folder):
            for name in sorted(names):
                if name.endswith(".json"):
                    with open(os.path.join(root, name), "rb") as fh:
                        out[name] = fh.read()
        return out

    # ----------------------------------------------------------- unknown readings
    def test_unknown_readings_warn_and_keep_the_numeric_caps(self):
        for answer in ("lots", "unsupported", "missing", "slow"):
            with self.subTest(answer=answer):
                self.setUp()
                self.machine_settings(HARNESS_MACHINE_MAX="2")
                self.board("alpha-app", ready=(21, 22))
                self.board("beta-app", live=(40,))
                self.live_run("beta-app", 40, "live40")
                extra = {"HARNESS_SYSCTL": os.path.join(self.tmp, "no-sysctl")} if answer == "missing" else {}
                self.pressure("1" if answer == "missing" else answer)
                env = self.env(FAKECLAUDE_AGENTS=self.agents({"live40": "working"}), **extra)
                started = time.monotonic()
                p = self.dispatch("alpha-app", "--max", "9", "--json", env=env)
                elapsed = time.monotonic() - started
                data = json.loads(p.stdout)
                # Fail open on pressure: one machine slot is left, so #21 launches and #22 waits for capacity.
                self.assertEqual(data["failed"], [], data)
                self.assertEqual([r["ticket"] for r in data["launched"]], [21], data)
                self.assertEqual(self.launches(), [("alpha-app", 21)])
                held = [s for s in data["skipped"] if s["number"] == 22]
                self.assertEqual(len(held), 1, data)
                self.assertRegex(held[0]["why"], CAPACITY)
                self.assertRegex(p.stderr + p.stdout, PRESSURE, "no warning that the pressure level is unknown")
                self.assertLess(elapsed, 30, "a slow pressure probe stalled the dispatch")
                self.assertEqual([c for c in self.probes() if c["lock"] == "held"], [],
                                 "the pressure probe ran while the dispatch lock was held")

    # ----------------------------------------------------------- the owner's switch
    def test_owner_switch_disables_only_the_pressure_gate(self):
        for name, where, full, expected in (
            ("machine setting, room", "machine", None, [21]),
            ("machine setting, machine full", "machine", "machine", []),
            ("machine setting, project full", "machine", "project", []),
            ("repository setting", "repository", None, []),
            ("injected environment", "environment", None, []),
        ):
            with self.subTest(name):
                self.setUp()
                self.pressure("4")
                self.board("alpha-app", ready=(21,), live=(40,) if full == "project" else ())
                self.board("beta-app", live=(40,) if full == "machine" else ())
                settings = {AUTODISPATCH: "1"}
                extra = {}
                if where == "machine":
                    self.machine_settings(HARNESS_MEM_GUARD="off")
                elif where == "repository":
                    settings["HARNESS_MEM_GUARD"] = "off"
                else:
                    extra["HARNESS_MEM_GUARD"] = "off"
                if full == "machine":
                    self.machine_settings(HARNESS_MACHINE_MAX="1")
                    self.live_run("beta-app", 40, "live40")
                if full == "project":
                    settings["HARNESS_DISPATCH_MAX"] = "1"
                    self.live_run("alpha-app", 40, "live40")
                if settings != self.PROJECTS["alpha-app"]:
                    self.commit_settings("alpha-app", settings)
                env = self.env(FAKECLAUDE_AGENTS=self.agents({"live40": "working"}), **extra)
                before = self.runs_snapshot()
                data = json.loads(self.dispatch("alpha-app", "--max", "9", "--json", env=env).stdout)
                self.assertEqual(data["failed"], [], data)
                self.assertEqual([r["ticket"] for r in data["launched"]], expected, data)
                self.assertEqual(self.launches(), [("alpha-app", n) for n in expected])
                if expected:
                    continue
                self.assertNothingStarted(before)
                why = [s["why"] for s in data["skipped"] if s["number"] == 21]
                self.assertEqual(len(why), 1, data)
                self.assertRegex(why[0], CAPACITY if full else PRESSURE, data)

    # ----------------------------------------------------------- the hourly tick
    def test_tick_holds_every_project_under_pressure_and_resumes_after(self):
        self.board("alpha-app", ready=(21,))
        self.board("beta-app", ready=(31,))
        self.pressure("2")
        preview = json.loads(self.dispatch(None, "--max", "9", "--dry-run", "--json").stdout)
        self.assertEqual([p for p in preview["projects"] if (p.get("result") or {}).get("plan")], [], preview)
        self.assertNothingStarted({})
        for flags in (("--json",), ()):
            p = self.dispatch(None, "--max", "9", *flags)
            self.assertNothingStarted({})
            self.assertRegex(p.stdout + p.stderr, PRESSURE)
            self.assertNotIn("would start", p.stdout)

        self.pressure("1")
        data = json.loads(self.dispatch(None, "--max", "9", "--json").stdout)
        self.assertTrue(all(not (p["result"] or {}).get("failed") for p in data["projects"]), data)
        self.assertEqual(self.launches(), [("alpha-app", 21), ("beta-app", 31)])
