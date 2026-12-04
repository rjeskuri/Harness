"""Independent Claude and Codex holds through the role, dispatch and budget CLIs."""
import json
import subprocess
import sys
from pathlib import Path

from work_roles_support import RoleFixture
from work_support import TOOL, wait_for, issue, ready_row, setUpModule, tearDownModule, write


class CodexBudget(RoleFixture):
    def setUp(self):
        super().setUp()
        self.environment.update(HARNESS_NOW="2026-11-30T12:00:00Z", TZ="UTC")

    def budget(self, *args):
        return self.ok_json("budget", *args, "--json", env=self.environment)

    def test_exhaust_reset_status_codex(self):
        exhausted = self.budget("exhaust", "codex", "--reason", "credits", "--hours", "2")["codex"]
        self.assertEqual(exhausted, dict(exhausted=True, exhausted_until="2026-11-30T14:00:00Z", reason="credits"))
        self.assertEqual(self.budget("status")["codex"], exhausted)
        self.assertIn("codex: exhausted until", self.ok("budget", "status", env=self.environment).stdout)
        self.assertFalse(self.budget("reset", "codex")["codex"]["exhausted"])

    def test_old_budgets_file_reads_codex_clear(self):
        write(self.budgets_path(), json.dumps({"cloud": {"exhausted_until": None, "reason": ""}}))
        self.assertEqual(self.budget("status")["codex"], dict(exhausted=False, exhausted_until=None, reason=""))

    def test_usage_limit_marks_codex(self):
        for retry, expiry, later in (("Try again at 3:15 PM.", "2026-11-30T15:15:00Z", False),
                                    ("Try again at Dec 1st, 2026 4:20 AM.", "2026-12-01T04:20:00Z", False),
                                    ("Try again later.", "2026-11-30T17:00:00Z", False),
                                    ("Try again later.", "2026-11-30T21:00:00Z", True)):
            with self.subTest(retry=retry, later=later):
                self.environment.update(MODE="quota", QUOTA_RETRY=retry)
                run = self.start("planner", "--ticket", "12")
                if later:
                    self.budget("exhaust", "codex", "--hours", "9", "--reason", "existing")
                self.assertEqual(self.wait(run, 1)["outcome"], "usage-limit")
                hold = self.budget("status")["codex"]
                self.assertEqual(hold["exhausted_until"], expiry)
                self.assertEqual(hold["reason"], "existing" if later else "Codex usage limit (#12 planner)")
                self.budget("reset", "codex")
                self.wait(run, 1)
                self.assertFalse(self.budget("status")["codex"]["exhausted"])

    def test_role_start_refused_while_exhausted(self):
        self.budget("exhaust", "codex", "--hours", "1", "--reason", "hold")
        for role in ("planner", "reviewer"):
            p = self.work("role", "start", role, "--ticket", "12", "--brief-file", self.brief, env=self.environment)
            self.assertOneLineError(p, "2026-11-30T13:00:00Z", "harness-work budget reset codex")
        self.assertFalse(self.calls.exists())
        self.assertFalse(list((Path(self.cache_path()).parents[1] / "roles").glob("*.json")))

    def test_hold_reported_during_discovery_prevents_launch(self):
        self.environment.update(MODE="quota", QUOTA_RETRY="Try again later.")
        limited = self.start("planner", "--ticket", "12")
        gate = Path(self.tmp, "release")
        proc = subprocess.Popen([sys.executable, TOOL, "role", "start", "planner", "--brief-file", self.brief],
                                cwd=self.repo, env=dict(self.environment, MCP_GATE=str(gate)),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertTrue(wait_for(gate.with_suffix(".waiting").exists))
            self.wait(limited, 1)
        finally:
            gate.touch()
            out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 1, out + err)
        self.assertIn("budget reset codex", err)
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)

    def test_holds_are_independent(self):
        self.budget("exhaust", "subscription", "--reason", "Claude")
        self.assertEqual(self.wait(self.start())["outcome"], "ok")
        self.assertTrue(self.budget("status")["subscription"]["exhausted"])
        self.budget("reset", "subscription")
        self.budget("exhaust", "codex", "--reason", "Codex")
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        self.ok("dispatch", "--only", "12", env=self.environment)
        self.assertIn("/harness:work 12", [c["argv"][-1] for c in self.claude_calls()])
        self.assertTrue(self.budget("status")["codex"]["exhausted"])
