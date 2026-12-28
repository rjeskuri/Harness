"""Stage accounting, board routes and launched roles under Codex."""
import json
from pathlib import Path
import subprocess
import sys

from test_work_roles import FAKE
from work_support import CopiedProject, HERE, WorkTest, executable, setUpModule, tearDownModule, write

BOARD = Path(HERE).parent / "bin/harness-board"
SOL = "gpt-6.2-sol"
ASTRA = "gpt-6.3-astra"


class CodexStages(CopiedProject, WorkTest):
    def setUp(self):
        super().setUp()
        self.cache = {"number": 12, "labels": ["task", "risk:low", "size:S"], "tier": "sonnet"}
        write(self.cache_path(), json.dumps(self.cache))
        self.codex = self.env(HARNESS_DRIVER="codex")

    def tier(self, *args, **env):
        p = subprocess.run([sys.executable, str(BOARD), "tier", "12", "--json", *args],
                           cwd=self.repo, env=self.env(**env), capture_output=True, text=True, check=True)
        return json.loads(p.stdout)

    def test_board_tier_under_codex(self):
        for size, risk, code_effort, review_effort in (("S", "low", "high", "high"),
                                                       ("L", "low", "xhigh", "high"),
                                                       ("S", "high", "xhigh", "xhigh")):
            self.cache["labels"] = ["task", f"size:{size}", f"risk:{risk}"]
            write(self.cache_path(), json.dumps(self.cache))
            for stage, args, model, effort in (("code", [], SOL, code_effort),
                                               ("review", ["--stage", "review"], ASTRA, review_effort)):
                with self.subTest(size=size, risk=risk, stage=stage):
                    result = self.tier(*args, HARNESS_DRIVER="codex", HARNESS_CODE_TIER="fable",
                                       HARNESS_CODE_EFFORT="low", HARNESS_REVIEW_TIER="sonnet")
                    self.assertEqual(result, {"number": 12, "tier": model, "source": "cache", "stage": stage,
                                              "from": "labels", "labels_tier": model, "effort": effort, "driver": "codex",
                                              "provider": "codex"})

    def test_board_tier_under_claude_unchanged(self):
        self.assertEqual(self.tier(HARNESS_DRIVER="claude"), {"number": 12, "tier": "sonnet", "source": "cache",
                         "stage": "code", "from": "labels", "labels_tier": "sonnet", "effort": "high",
                         "provider": "claude"})

    def test_stage_escalation_ladder_under_codex(self):
        for extra, answer in (([], "retry"), ([], "escalate " + SOL + " xhigh"),
                              (["--tier", SOL, "--effort", "xhigh"], "park")):
            result = self.ok("stage", "12", "code", "fail", *extra, env=self.codex)
            self.assertEqual(result.stdout.splitlines()[0], answer)

    def test_attempt_records_driver(self):
        self.ok("attempt", "12", "review", "pass", "--tier", ASTRA, env=self.codex)
        entry = self.read_json(self.cache_path())["attempts"][-1]
        self.assertEqual((entry["driver"], entry["tier"], entry["effort"]), ("codex", ASTRA, "high"))

        self.ok("attempt", "12", "code", "pass", "--tier", ASTRA, env=self.codex)
        entry = self.read_json(self.cache_path())["attempts"][-1]
        self.assertEqual((entry["tier"], entry["effort"]), (ASTRA, "high"))

    def test_cost_replays_codex_escalation_after_driver_handoff(self):
        for result, effort, answer in (("fail", "high", "retry"), ("fail", "high", "escalate " + SOL + " xhigh"),
                                       ("pass", "xhigh", "done")):
            attempt = self.ok("attempt", "12", "code", result, "--effort", effort, env=self.codex)
            self.assertEqual(attempt.stdout.strip(), answer)

        claude = self.env(HARNESS_DRIVER="claude")
        record = self.ok_json("cost", "12", "--json", env=claude)
        self.assertEqual(record["rounds"]["stages"]["code"],
                         {"runs": 3, "fails": 2, "retry": 1, "escalate": 1, "park": 0})
        markdown = self.ok("cost", "12", "--markdown", env=claude).stdout
        self.assertIn("retries 1, escalations 1, parked 0", markdown)

    def test_failures_count_across_drivers(self):
        self.ok("attempt", "12", "code", "fail", env=self.env(HARNESS_DRIVER="claude"))
        result = self.ok_json("attempt", "12", "code", "fail", "--json", env=self.codex)
        self.assertEqual((result["failures"], result["next_tier"], result["next_effort"]), (2, SOL, "xhigh"))
        self.assertNotIn("driver", self.read_json(self.cache_path())["attempts"][0])

    def test_role_start_defaults_to_route(self):
        fake = executable(str(Path(self.tmp) / "codex"), f"#!{sys.executable} -IS\n" + FAKE)
        brief = write(str(Path(self.tmp) / "brief"), "inspect\n")
        linked = str(Path(self.tmp) / "linked")
        self.git(self.repo, "worktree", "add", "-qb", "linked", linked)
        self.cache.update(labels=["task", "risk:high"], worktree=linked)
        write(self.cache_path(), json.dumps(self.cache))
        env = self.env(HARNESS_DRIVER="codex", HARNESS_CODEX=fake, CALLS=str(Path(self.tmp) / "calls"))
        for role, args, model, effort in (("planner", [], ASTRA, "xhigh"),
                                          ("reviewer", ["--ticket", "12"], ASTRA, "xhigh"),
                                          ("reviewer", ["--ticket", "12", "--effort", "low"], ASTRA, "low")):
            with self.subTest(role=role, args=args):
                start = self.ok_json("role", "start", role, "--brief-file", brief, "--json", *args, env=env)
                record = self.ok_json("role", "wait", start["id"], "--timeout", "5", "--json", env=env)
                self.assertEqual((record["model"], record["effort"]), (model, effort))
