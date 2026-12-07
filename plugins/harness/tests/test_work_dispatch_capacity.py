"""Local worker admission across repositories, including the hourly tick (#703)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import ClassVar

from work_support import (
    AUTODISPATCH,
    CREDENTIALS,
    OBSERVE_ADMISSION,
    TOOL,
    ProjectsTest,
    executable,
    setUpModule,  # noqa: F401 - unittest module fixture
    sha12,
    tearDownModule,  # noqa: F401 - unittest module fixture
    wait_for,
    write,
)

CAPACITY = r"(?i)\b(?:capacity|slots?|limit|ceiling|hold|held|full|reached)\b|HARNESS_(?:MACHINE|DISPATCH)_MAX"


class DispatchCapacity(ProjectsTest):
    PROJECTS: ClassVar = {"alpha-app": {AUTODISPATCH: "1"}, "beta-app": {AUTODISPATCH: "1"}}
    machine_max = None

    def dispatch(self, project, *args, env=None):
        if project is None:
            args = ("--all-projects", *args)
        p = self.work("dispatch", *args, cwd=self.projects.get(project, self.elsewhere),
                      env=env or self.env(**CREDENTIALS))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def run_in(self, project, ticket, **fields):
        main = self.projects[project]
        worktree = os.path.join(main, ".claude", "worktrees", f"t-{ticket}-x")
        return self.write_run(ticket, repo=main, id=f"{sha12(main)}-{ticket}-20261204090000",
                              **{"worktree": worktree, **fields})

    def test_default_machine_cap_across_two_repositories(self):
        self.board("alpha-app", ready=(21,))
        self.board("beta-app", ready=(21, 31))
        first = self.env(FAKECLAUDE_BG_ID="alpha21", **CREDENTIALS)
        self.dispatch("alpha-app", env=first)
        self.assertEqual(self.launches(), [("alpha-app", 21)])

        env = self.env(FAKECLAUDE_AGENTS=self.agents({"alpha21": "working"}), **CREDENTIALS)
        before = self.runs_snapshot()
        # Ordinary --max remains project-local. Alpha's worker only uses a machine slot.
        narrow = json.loads(self.dispatch("beta-app", "--max", "1", "--dry-run", "--json", env=env).stdout)
        self.assertEqual([r["number"] for r in narrow["plan"]], [21], narrow)
        flags = ("--max", "9", "--json")
        plan = json.loads(self.dispatch("beta-app", *flags, "--dry-run", env=env).stdout)
        self.assertEqual(self.runs_snapshot(), before)
        self.assertEqual(self.started_in("beta-app"), [])
        self.assertEqual(self.launches(), [("alpha-app", 21)])
        self.assertEqual([r["number"] for r in plan["plan"]], [21], plan)
        self.assertEqual([s["number"] for s in plan["skipped"]], [31], plan)

        data = json.loads(self.dispatch("beta-app", *flags, env=env).stdout)
        self.assertEqual(data["failed"], [])
        self.assertEqual([r["ticket"] for r in data["launched"]], [21], data)
        self.assertEqual(self.launches(), [("alpha-app", 21), ("beta-app", 21)])
        self.assertEqual({(self.project_of(r["repo"]), r["ticket"]) for r in self.run_records()},
                         {("alpha-app", 21), ("beta-app", 21)})

    def test_tick_honors_repository_caps_and_the_owner_machine_setting(self):
        for machine, beta_tickets in ((None, [31]), (3, [31, 32])):
            with self.subTest(machine=machine):
                self.setUp()
                self.commit_settings("alpha-app", {AUTODISPATCH: "1", "HARNESS_DISPATCH_MAX": "1"})
                self.commit_settings("beta-app", {AUTODISPATCH: "1", "HARNESS_DISPATCH_MAX": "2"})
                if machine is not None:
                    self.machine_settings(HARNESS_MACHINE_MAX=str(machine))
                self.board("alpha-app", ready=(21, 22))
                self.board("beta-app", ready=(31, 32, 33))

                preview = json.loads(self.dispatch(None, "--max", "9", "--dry-run", "--json").stdout)
                self.assertEqual(self.runs_snapshot(), {})
                self.assertEqual(self.launches(), [])
                for project in self.projects:
                    self.assertEqual(self.started_in(project), [])
                plans = {p["name"]: [r["number"] for r in p["result"]["plan"]] for p in preview["projects"]}
                self.assertEqual(plans, {"alpha-app": [21], "beta-app": beta_tickets})

                actual = json.loads(self.dispatch(None, "--max", "9", "--json").stdout)
                self.assertTrue(all(not p["result"]["failed"] for p in actual["projects"]), actual)
                expected = [("alpha-app", 21)] + [("beta-app", n) for n in beta_tickets]
                self.assertEqual(self.launches(), expected)
                self.assertCountEqual([(self.project_of(r["repo"]), r["ticket"]) for r in self.run_records()], expected)

    def test_only_owner_can_raise_the_machine_ceiling(self):
        for source in ("flag", "repository settings", "injected environment"):
            with self.subTest(source=source):
                self.setUp()
                self.machine_settings(HARNESS_MACHINE_MAX="1")
                self.board("alpha-app", live=(40,))
                self.board("beta-app", ready=(21,))
                self.live_run("alpha-app", 40, "live40")
                settings = {AUTODISPATCH: "1", "HARNESS_DISPATCH_MAX": "9"}
                extra = {"HARNESS_SESSION_PROJECT": self.projects["beta-app"]}
                if source == "repository settings":
                    settings["HARNESS_MACHINE_MAX"] = "9"
                if source == "injected environment":
                    extra["HARNESS_MACHINE_MAX"] = "9"
                self.commit_settings("beta-app", settings)
                env = self.env(FAKECLAUDE_AGENTS=self.agents({"live40": "working"}), **extra, **CREDENTIALS)
                before = self.runs_snapshot()
                flags = ("--max", "9", "--json")
                preview = json.loads(self.dispatch("beta-app", *flags, "--dry-run", env=env).stdout)
                self.assertEqual(preview["plan"], [], preview)
                self.assertEqual([r["number"] for r in preview["skipped"]], [21], preview)
                self.assertEqual(self.runs_snapshot(), before)
                actual = json.loads(self.dispatch("beta-app", *flags, env=env).stdout)
                self.assertEqual(actual["launched"], [], actual)
                self.assertEqual(actual["failed"], [], actual)
                self.assertEqual(self.launches(), [])
                self.assertEqual(self.started_in("beta-app"), [])
                self.assertEqual(self.runs_snapshot(), before)

    def test_lower_invocation_limit_counts_live_workers_in_the_target_project(self):
        self.machine_settings(HARNESS_MACHINE_MAX="3")
        self.commit_settings("beta-app", {AUTODISPATCH: "1", "HARNESS_DISPATCH_MAX": "2"})
        self.board("beta-app", ready=(21, 22), live=(40,))
        self.live_run("beta-app", 40, "live40")
        env = self.env(FAKECLAUDE_AGENTS=self.agents({"live40": "working"}), **CREDENTIALS)
        before = self.runs_snapshot()
        held = json.loads(self.dispatch("beta-app", "--max", "1", "--json", env=env).stdout)
        self.assertEqual(held["launched"], [], held)
        self.assertEqual(held["failed"], [], held)
        self.assertEqual(self.started_in("beta-app"), [])
        self.assertEqual(self.launches(), [])
        self.assertEqual(self.runs_snapshot(), before)

        room = json.loads(self.dispatch("beta-app", "--max", "2", "--json", env=env).stdout)
        self.assertEqual(room["failed"], [], room)
        self.assertEqual([r["ticket"] for r in room["launched"]], [21], room)
        self.assertEqual(self.launches(), [("beta-app", 21)])

    def test_tick_at_capacity_counts_equal_issue_numbers_in_different_repositories(self):
        for project in self.projects:
            self.board(project, ready=(31,), live=(21,))
            self.live_run(project, 21, project + "-21")
        env = self.env(FAKECLAUDE_AGENTS=self.agents({p + "-21": "working" for p in self.projects}), **CREDENTIALS)
        before = self.runs_snapshot()
        for flags in (("--dry-run",), ()):
            with self.subTest(flags=flags):
                p = self.dispatch(None, "--max", "9", *flags, env=env)
                self.assertEqual(self.launches(), [], p.stdout)
                for project in self.projects:
                    self.assertEqual(self.started_in(project), [], p.stdout)
                self.assertEqual(self.runs_snapshot(), before)
                self.assertRegex(p.stdout + p.stderr, CAPACITY)
                self.assertNotIn("would start", p.stdout)

    def test_scoped_headless_dispatch_counts_local_workers_without_sweeping_them(self):
        for name, project, ticket, worker, expected in (
            ("legacy bg", "alpha-app", 21, {"venue": "bg", "bg_id": "live21"}, []),
            ("legacy headless", "alpha-app", 21, {"pid": os.getpid()}, []),
            ("starting", "alpha-app", 21, {"dispatch_pid": os.getpid(), "worktree": None, "branch": None}, []),
            ("Codex with uncertain PID", "alpha-app", 21, {"venue": "codex", "driver": "codex"}, []),
            ("same repo", "beta-app", 40, {"pid": os.getpid()}, []),
            ("dead headless", "alpha-app", 21, {"pid": None}, [21]),
        ):
            with self.subTest(worker=name):
                self.setUp()
                other = self.run_in(project, ticket, **worker)
                self.board("beta-app", ready=(21,))
                if project == "beta-app":
                    self.commit_settings("beta-app", {AUTODISPATCH: "1", "HARNESS_DISPATCH_MAX": "1"})
                else:
                    self.machine_settings(HARNESS_MACHINE_MAX="1")
                env = self.env(FAKECLAUDE_AGENTS=self.agents({"live21": "working"}), **CREDENTIALS)
                flags = ("--only", "21", "--sweep-ticket", "21", "--api", "--max", "9", "--json")
                before = self.runs_snapshot()
                plan = json.loads(self.dispatch("beta-app", *flags, "--dry-run", env=env).stdout)
                self.assertEqual(self.runs_snapshot(), before)
                self.assertEqual(self.started_in("beta-app"), [])
                self.assertEqual(self.launches(), [])
                self.assertEqual([r["number"] for r in plan["plan"]], expected, plan)

                data = json.loads(self.dispatch("beta-app", *flags, env=env).stdout)
                self.assertEqual(data["failed"], [])
                self.assertEqual([r["ticket"] for r in data["launched"]], expected, data)
                self.assertEqual(self.launches(), [("beta-app", n) for n in expected])
                self.assertEqual(self.runs_snapshot()[other["id"] + ".json"], before[other["id"] + ".json"])
                self.assertEqual(self.started_in("alpha-app"), [])
                if not expected:
                    self.assertEqual(self.started_in("beta-app"), [])
                    self.assertEqual(self.runs_snapshot(), before)

    def test_cloud_worker_keeps_its_ticket_and_leaves_local_capacity(self):
        self.board("alpha-app", ready=(21, 22))
        cloud = self.run_in("alpha-app", 21, venue="cloud", cloud_id="session_FakeCloud21")
        self.machine_settings(HARNESS_MACHINE_MAX="1")
        self.commit_settings("alpha-app", {AUTODISPATCH: "1", "HARNESS_DISPATCH_MAX": "1"})
        env = self.env(**CREDENTIALS)
        flags = ("--only", "21,22", "--max", "9", "--json")
        plan = json.loads(self.dispatch("alpha-app", *flags, "--dry-run", env=env).stdout)
        self.assertEqual([r["number"] for r in plan["plan"]], [22], plan)
        self.assertEqual(self.run_records(), [cloud])
        self.assertEqual(self.started_in("alpha-app"), [])
        data = json.loads(self.dispatch("alpha-app", *flags, env=env).stdout)
        self.assertEqual(data["failed"], [])
        self.assertEqual([r["ticket"] for r in data["launched"]], [22], data)
        self.assertEqual(self.launches(), [("alpha-app", 22)])
        self.assertIn(cloud, self.run_records())

    def test_cross_repository_dispatch_reserves_only_the_last_slot(self):
        self.board("alpha-app", ready=(21,), live=(40,))
        self.board("beta-app", ready=(21,))
        existing = self.live_run("alpha-app", 40, "live40")
        gate = os.path.join(self.tmp, "admission")
        wrapper = write(os.path.join(self.tmp, "observe.py"), OBSERVE_ADMISSION.format(tool=TOOL))
        setup = executable(os.path.join(self.tmp, "setup"), f"""#!{sys.executable}
import os, time
open({gate + ".setup"!r}, "a").close()
while not os.path.exists({gate + ".finish"!r}):
    time.sleep(0.02)
""")
        self.addCleanup(write, gate + ".finish", "")
        self.addCleanup(write, gate, "")
        env = self.env(RACE_GATE=gate, FAKECLAUDE_AGENTS=self.agents({"live40": "working"}), **CREDENTIALS)

        def start(project, role, **extra):
            proc = subprocess.Popen([sys.executable, wrapper, "dispatch", "--only", "21", "--max", "9"],
                                    cwd=self.projects[project], env=dict(env, RACE_ROLE=role, **extra),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(proc.communicate)
            self.addCleanup(proc.kill)
            return proc

        first = start("alpha-app", "first", HARNESS_WORKTREE_SETUP=setup)
        self.assertTrue(wait_for(lambda: os.path.exists(gate + ".first")))
        second = start("beta-app", "second")
        self.assertTrue(wait_for(lambda: any(os.path.exists(gate + suffix) for suffix in (".blocked", ".second"))))
        write(gate, "")
        self.assertTrue(wait_for(lambda: os.path.exists(gate + ".setup")))
        out, err = second.communicate(timeout=30)
        self.assertEqual(second.returncode, 0, out + err)
        self.assertEqual(self.launches(), [], out + err)
        self.assertEqual(self.started_in("beta-app"), [], out + err)
        self.assertCountEqual([(r["repo"], r["ticket"]) for r in self.run_records()],
                              [(existing["repo"], 40), (self.projects["alpha-app"], 21)])
        self.assertRegex(out + err, CAPACITY)

        write(gate + ".finish", "")
        out, err = first.communicate(timeout=30)
        self.assertEqual(first.returncode, 0, out + err)
        self.assertEqual(self.launches(), [("alpha-app", 21)], out + err)
