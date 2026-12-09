"""Tests for deterministic Python ticket loop runner (`harness_lib/loop_runner.py` + `harness-work run`) (#782, #538)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
LIB = PLUGIN / "lib"
WORK_BIN = PLUGIN / "bin" / "harness-work"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))


class FakeLoopDeps:
    """In-memory deterministic harness tool adapter for testing loop_runner state transitions."""

    def __init__(self, tmp: Path, *, ticket: int = 42, risk: str = "low", size: str = "M",
                 no_tests: bool = False, waiting: bool = False):
        self.tmp = tmp
        self.repo_key = "deadbeef1234"
        self.worktree = str(tmp / "wt")
        os.makedirs(self.worktree, exist_ok=True)
        self.ticket = ticket
        self.risk = risk
        self.size = size
        self.no_tests = no_tests
        self.waiting = waiting
        self.head = "a" * 40
        self.pr = 99
        self.calls: list[tuple] = []
        self.role_seq = 0
        self.stage_fails: dict[str, int] = {}
        self.scripted_role: dict[str, list[dict]] = {}
        self.scripted_red_check: list[dict] = []
        self.scripted_local_tests: list[dict] = []
        self.scripted_ci_checks: list[dict] = []
        self.scripted_findings: list[dict] = []
        self.scripted_finish: list[dict] = []
        self.crash_after: str | None = None

    def _pop(self, queue: list[dict], default: dict) -> dict:
        return queue.pop(0) if queue else dict(default)

    def _bump_head(self, tag: str) -> str:
        n = len(self.calls) + 1
        self.head = f"{n:040x}"
        return self.head

    def start_ticket(self, ticket: int) -> dict:
        self.calls.append(("start", ticket))
        return {
            "number": ticket,
            "branch": f"t/{ticket}-slug",
            "worktree": self.worktree,
            "tier": "sonnet" if self.risk == "low" else "opus",
            "risk": self.risk,
            "size": self.size,
            "flags": ["no-tests"] if self.no_tests else [],
            "previous_status": "needs-input" if self.waiting else "ready",
            "waiting": self.waiting,
            "answers": [],
            "context": "## Request\nShip loop runner.\n## Definition of done\n- [ ] Works end-to-end\n",
            "resume": False,
            "pr": None,
        }

    def current_head(self, worktree: str) -> str:
        return self.head

    def is_clean(self, worktree: str) -> bool:
        return True

    def run_role(self, role: str, *, ticket: int, stage: str, brief_file: str,
                 head: str | None = None, tier: str | None = None, effort: str | None = None) -> dict:
        self.role_seq += 1
        rid = f"run-{self.role_seq}-{role}-{stage}"
        self.calls.append(("role", role, stage, head, tier, effort))
        res = self._pop(self.scripted_role.setdefault(f"{role}:{stage}", []), {"outcome": "ok", "output": "Done."})
        if res.get("outcome") == "ok" and role in ("test-author", "coder"):
            self._bump_head(role)
        out = dict(res, id=rid, head=self.head, brief_file=brief_file)
        if self.crash_after == f"role:{role}:{stage}":
            self.crash_after = None
            raise RuntimeError("simulated mid-loop crash")
        return out

    def red_check(self, worktree: str) -> dict:
        self.calls.append(("red_check", self.head))
        return self._pop(self.scripted_red_check, {"ok": True, "kind": "assertion", "test_files": ["tests/test_x.py"]})

    def run_local_tests(self, worktree: str) -> dict:
        self.calls.append(("local_tests", self.head))
        return self._pop(self.scripted_local_tests, {"ok": True, "output": "Ran 5 tests\nOK\n"})

    def open_pr(self, ticket: int, worktree: str) -> dict:
        self.calls.append(("open_pr", ticket, self.head))
        return {"number": self.pr, "url": f"https://github.com/o/r/pull/{self.pr}", "head": self.head}

    def push_branch(self, worktree: str) -> dict:
        self.calls.append(("push", self.head))
        return {"ok": True, "head": self.head}

    def check_pr_ci(self, pr: int, head: str) -> dict:
        self.calls.append(("ci_checks", pr, head))
        return self._pop(self.scripted_ci_checks, {"state": "success", "failed": [], "logs": []})

    def publish_findings(self, ticket: int, worktree: str, head: str, review_run: str) -> dict:
        self.calls.append(("findings", ticket, head, review_run))
        res = self._pop(self.scripted_findings, {
            "round": 1, "head": head, "blocking": [], "low": [], "outside": [],
            "files": {"blocking": str(self.tmp / "b.json"), "review": str(self.tmp / "r.json"),
                      "notes": str(self.tmp / "n.md")},
            "record": {"stage": "review", "result": "pass"},
        })
        if self.crash_after == "findings":
            self.crash_after = None
            raise RuntimeError("simulated crash after findings")
        return res

    def record_stage(self, ticket: int, stage: str, result: str, *, run_id: str | None = None) -> dict:
        self.calls.append(("stage", ticket, stage, result, run_id))
        if result == "pass":
            self.stage_fails[stage] = 0
            nxt = {"tests": "code", "breaker": "code", "code": "review", "review": "ci", "fix": "ci", "ci": "ready"}[stage]
            return {"action": "done", "next": nxt, "next_tier": None, "next_effort": None}
        count = self.stage_fails.get(stage, 0) + 1
        self.stage_fails[stage] = count
        if stage == "fix":
            if count == 1:
                return {"action": "retry", "next": "fix", "next_tier": None, "next_effort": None}
            return {"action": "park", "next": "park", "next_tier": None, "next_effort": None}
        if count == 1:
            return {"action": "retry", "next": stage, "next_tier": None, "next_effort": None}
        if count == 2:
            return {"action": "escalate", "next": stage, "next_tier": "opus", "next_effort": None}
        return {"action": "park", "next": "park", "next_tier": None, "next_effort": None}

    def finish_pr(self, ticket: int, pr: int) -> dict:
        self.calls.append(("finish", ticket, pr, self.head))
        return self._pop(self.scripted_finish, {"outcome": "landed", "evidence": {"land": {"merge_commit": "abc1234"}}})

    def post_needs_input(self, ticket: int, question: str, evidence: str = "") -> dict:
        self.calls.append(("needs_input", ticket, question))
        return {"url": f"https://github.com/o/r/issues/{ticket}#issuecomment-1"}

    def park_ticket(self, ticket: int, reason: str, evidence: str = "") -> dict:
        self.calls.append(("park", ticket, reason))
        return {"number": ticket, "reason": reason}


class LoopRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="harness-loop-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir()

    def _run(self, deps: FakeLoopDeps, **kw) -> dict:
        from harness_lib import loop_runner
        return loop_runner.run_ticket_loop(
            deps.ticket,
            deps=deps,
            state_dir=str(self.state_dir),
            **kw,
        )

    def test_full_green_path_reaches_landed_with_zero_orchestrator_turns(self) -> None:
        deps = FakeLoopDeps(self.tmp)
        res = self._run(deps)
        self.assertEqual(res["outcome"], "landed")
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["pr"], 99)
        roles_run = [(c[1], c[2]) for c in deps.calls if c[0] == "role"]
        self.assertEqual(roles_run, [("test-author", "tests"), ("coder", "code"), ("reviewer", "review")])
        # Checkpoint file persisted.
        cp = self.state_dir / "tickets" / "42.loop.json"
        self.assertTrue(cp.is_file())
        self.assertEqual(json.loads(cp.read_text(encoding="utf-8"))["outcome"], "landed")

    def test_fix_round_fixes_blocker_and_lands(self) -> None:
        deps = FakeLoopDeps(self.tmp)
        blocker = [{"path": "src/a.py", "line": 10, "severity": "high", "body": "Null dereference."}]
        deps.scripted_findings = [
            {"round": 1, "blocking": blocker, "low": [], "outside": [], "files": {},
             "record": {"stage": "review", "result": "pass"}},
            {"round": 2, "blocking": [], "low": [], "outside": [], "files": {},
             "record": {"stage": "fix", "result": "pass"}},
        ]
        res = self._run(deps)
        self.assertEqual(res["outcome"], "landed")
        roles_run = [(c[1], c[2]) for c in deps.calls if c[0] == "role"]
        self.assertEqual(
            roles_run,
            [("test-author", "tests"), ("coder", "code"), ("reviewer", "review"),
             ("coder", "fix"), ("reviewer", "fix")],
        )

    def test_red_ci_before_review_blocks_reviewer_and_routes_to_ci_fix(self) -> None:
        """#538 + #782: Fix rounds NEVER invoke a reviewer re-check on a head with red local tests or red CI."""
        deps = FakeLoopDeps(self.tmp)
        blocker = [{"path": "src/a.py", "line": 10, "severity": "high", "body": "Bug."}]
        deps.scripted_findings = [
            {"round": 1, "blocking": blocker, "low": [], "outside": [], "files": {},
             "record": {"stage": "review", "result": "pass"}},
            {"round": 2, "blocking": [], "low": [], "outside": [], "files": {},
             "record": {"stage": "fix", "result": "pass"}},
        ]
        # First fix push has RED CI -> reviewer must NOT be invoked on that head; routes directly to coder:fix!
        # Second fix push has GREEN CI -> reviewer:fix runs once and lands!
        deps.scripted_ci_checks = [
            {"state": "failure", "failed": ["CI/verify"], "logs": [{"name": "CI/verify", "tail": "AssertionError"}]},
            {"state": "success", "failed": [], "logs": []},
        ]
        res = self._run(deps)
        self.assertEqual(res["outcome"], "landed")
        roles_run = [(c[1], c[2]) for c in deps.calls if c[0] == "role"]
        self.assertEqual(
            roles_run,
            [("test-author", "tests"), ("coder", "code"), ("reviewer", "review"),
             ("coder", "fix"), ("coder", "fix"), ("reviewer", "fix")],
        )
        # Reviewer ran only ONCE in fix stage (on the green-CI head), never on the red-CI head!
        self.assertEqual(sum(1 for r in roles_run if r == ("reviewer", "fix")), 1)

    def test_interrupted_run_resumes_idempotently_without_duplicates(self) -> None:
        """Interrupted runs resume from tickets/<N>.loop.json without duplicate role launches or reviews."""
        deps = FakeLoopDeps(self.tmp)
        deps.crash_after = "role:coder:code"
        with self.assertRaises(RuntimeError):
            self._run(deps)
        # Resume from checkpoint: test-author and coder must NOT run again!
        res = self._run(deps)
        self.assertEqual(res["outcome"], "landed")
        roles_run = [(c[1], c[2]) for c in deps.calls if c[0] == "role"]
        self.assertEqual(roles_run, [("test-author", "tests"), ("coder", "code"), ("reviewer", "review")])
        # Calling again after landed is a pure no-op returning landed.
        before_calls = len(deps.calls)
        res2 = self._run(deps)
        self.assertEqual(res2["outcome"], "landed")
        self.assertEqual(len(deps.calls), before_calls)

    def test_manual_land_stops_without_merging_or_parking(self) -> None:
        deps = FakeLoopDeps(self.tmp)
        deps.scripted_finish = [{"outcome": "manual-land", "next": "PR #99 waits for /harness:land 99"}]
        res = self._run(deps)
        self.assertEqual(res["outcome"], "manual-land")
        self.assertEqual(res["exit_code"], 9)
        self.assertFalse(any(c[0] == "park" for c in deps.calls))

    def test_needs_input_escalation_posts_question_and_stops(self) -> None:
        deps = FakeLoopDeps(self.tmp)
        deps.scripted_role["coder:code"] = [
            {"outcome": "ok", "output": "Needs input: Should expired tokens fail closed or fall back?"},
        ]
        res = self._run(deps)
        self.assertEqual(res["outcome"], "needs-input")
        ni_calls = [c for c in deps.calls if c[0] == "needs_input"]
        self.assertEqual(len(ni_calls), 1)
        self.assertIn("expired tokens", ni_calls[0][2])

    def test_stage_cap_exhaustion_parks_ticket_with_evidence(self) -> None:
        deps = FakeLoopDeps(self.tmp)
        deps.scripted_role["coder:code"] = [
            {"outcome": "failed", "output": "err 1"},
            {"outcome": "failed", "output": "err 2"},
            {"outcome": "failed", "output": "err 3"},
        ]
        res = self._run(deps)
        self.assertEqual(res["outcome"], "park")
        self.assertEqual(res["exit_code"], 1)
        park_calls = [c for c in deps.calls if c[0] == "park"]
        self.assertEqual(len(park_calls), 1)
        self.assertIn("code", park_calls[0][2])

    def test_harness_work_run_and_advance_cli_help(self) -> None:
        for sub in ("run", "advance"):
            p = subprocess.run([sys.executable, str(WORK_BIN), sub, "--help"], capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("usage:", p.stdout)


if __name__ == "__main__":
    unittest.main()
