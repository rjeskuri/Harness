"""Detached read-only Codex roles (#562)."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

from work_roles_support import CREDS, FAKE as FAKE, PLUGIN, RoleFixture
from work_support import setUpModule, tearDownModule, write


class WorkRoles(RoleFixture):
    def test_start_launches_read_only_reviewer(self):
        head = self.git(self.linked, "rev-parse", "HEAD")
        run = self.start("reviewer", "--ticket", "12", "--stage", "review", "--head", head)
        record = self.wait(run)
        self.assertEqual(record["outcome"], "ok")
        self.assertEqual(record["head"], head)
        self.assertEqual(record["stage"], "review")
        self.assertEqual(record["brief_sha256"], hashlib.sha256(Path(self.brief).read_bytes()).hexdigest())
        argv, prompt, cwd, env, _ = json.loads(self.calls.read_text())
        self.assertEqual((cwd, argv[argv.index("-C")+1], argv[argv.index("-s")+1]), (self.linked, cwd, "read-only"))
        self.assertEqual(argv[argv.index("-m")+1], "gpt-6.3-astra")
        self.assertEqual(argv[-1], "-")
        self.assertNotIn("--trust", argv)
        self.assertNotIn("--dangerously-bypass-hook-trust", argv)
        for value in ('model_provider="openai"', 'forced_login_method="chatgpt"',
                      'openai_base_url="https://chatgpt.com/backend-api/codex"',
                      'chatgpt_base_url="https://chatgpt.com/backend-api/"', 'model_reasoning_effort="high"', 'web_search="disabled"', "agents.enabled=false",
                      "apps", "plugins", "hooks", "unified_exec_tty", "unified_exec"):
            self.assertIn(value, argv)
        self.assertTrue(any("mcp_servers" in v and "probe" in v and "enabled=false" in v for v in argv))
        self.assertIn("generated from agents/reviewer.md", prompt)
        self.assertTrue(prompt.endswith(Path(self.brief).read_text()))
        self.assertEqual([env[k] for k in ("HARNESS_ROLE","HARNESS_DRIVER","HARNESS_TICKET","HARNESS_SESSION_PROJECT")],
                         ["reviewer","codex","12",self.repo])
        self.assertEqual(env["PATH"].split(os.pathsep)[:2], [str(PLUGIN/"bin"), str(PLUGIN/"shim")])
        self.assertFalse(set(CREDS).intersection(env))

    def test_planner_runs_in_main_checkout(self):
        run = self.start("planner", "--repo", self.linked, "--model", "custom", "--effort", "low")
        record = self.wait(run)
        self.assertEqual((record["cwd"], record["sandbox"], record["ticket"]), (self.repo, "read-only", None))
        self.assertEqual((run["model"],run["effort"]), ("custom","low"))

    def test_wait_outcomes_table(self):
        for mode, outcome, code in (("ok","ok",0), ("empty","failed",1), ("error","failed",1),
                                    ("sleep",None,8), ("quota","usage-limit",1)):
            with self.subTest(mode=mode):
                self.environment["MODE"] = mode
                run = self.start()
                record = self.wait(run, code, 1)
                if mode == "sleep":
                    self.ok("role", "stop", run["id"], env=self.environment)
                else:
                    self.assertEqual(record["outcome"], outcome)
                    self.assertEqual(record["exit"], int(mode in ("quota","error")))
                    if mode == "quota":
                        self.assertIn("3 PM", record["error"])

    def test_stop_records_stopped(self):
        self.environment["MODE"] = "sleep"
        run = self.start()
        self.wait(run, 8, 1)
        lease = self.calls.with_suffix(".child").open()
        self.addCleanup(lease.close)
        with self.assertRaises(BlockingIOError):
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.ok("role", "stop", run["id"], env=self.environment)
        self.assertEqual(self.wait(run, 1)["outcome"], "stopped")
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_read_only_roles_start_with_stock_interactive_shell(self):
        for role, options in (("reviewer", ("--ticket", "12")), ("planner", ())):
            with self.subTest(role=role):
                record = self.wait(self.start(role, *options))
                self.assertEqual(record["outcome"], "ok")
                argv = json.loads(self.calls.read_text().splitlines()[-1])[0]
                self.assertEqual(argv[argv.index("-s") + 1], "read-only")
                self.assertFalse(self.calls.with_suffix(".probe").exists())

    def test_completion_ends_remaining_group_members(self):
        self.environment["MODE"] = "orphan"
        run = self.start()
        self.assertEqual(self.wait(run)["outcome"], "ok")
        self.ok("role", "stop", run["id"], env=self.environment)
        with self.calls.with_suffix(".child").open() as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_checkout_changes_during_discovery(self):
        for change in ("commit", "dirty"):
            with self.subTest(change=change):
                self.environment["MCP_CHANGE"] = change
                head = self.git(self.linked, "rev-parse", "HEAD")
                p = self.work("role", "start", "reviewer", "--ticket", "12", "--head", head,
                              "--brief-file", self.brief, env=self.environment)
                self.assertOneLineError(p)
                self.assertFalse(self.calls.exists())
                self.assertFalse(list((Path(self.cache_path()).parents[1] / "roles").glob("*.json")))

    def test_refusals_launch_nothing(self):
        def refused(role, *args):
            p = self.work("role","start",role,"--brief-file",self.brief,*args,env=self.environment)
            self.assertOneLineError(p)
            self.assertFalse(self.calls.exists())
            self.assertFalse(list((Path(self.cache_path()).parents[1]/"roles").glob("*.json")))
        for role in ("unknown", "test-author", "test-breaker", "coder", "reviewer"):
            refused(role)
        refused("reviewer","--ticket","13")
        refused("reviewer","--ticket","12","--head","deadbeef")
        Path(self.linked,"dirty").touch()
        refused("reviewer","--ticket","12")
        write(self.cache_path(), json.dumps({"worktree": self.linked + "-missing"}))
        refused("reviewer","--ticket","12")
        self.environment["HARNESS_SENSITIVE_PATHS"] = "private/"
        refused("planner")

    def test_ids_unique_in_one_second(self):
        self.environment["HARNESS_NOW"] = "2026-11-30T12:00:00Z"
        runs = [self.start() for _ in range(2)]
        self.assertNotEqual(runs[0]["id"], runs[1]["id"])
        for run in runs:
            self.wait(run)

    def test_codex_env_drops_api_credentials(self):
        with patch.object(sys, "path", [str(PLUGIN/"lib"), *sys.path]):
            from harness_lib.codex import codex_env
        self.assertEqual(codex_env(dict(PATH="bin", **dict.fromkeys(CREDS,"secret"))), {"PATH":"bin"})
