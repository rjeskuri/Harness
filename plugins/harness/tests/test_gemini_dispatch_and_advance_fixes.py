"""Regression tests for Gemini dispatch writer admission, writer model variants, advance dry-run replay, and bundle reviewer docs/launch."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
BIN = PLUGIN / "bin"
LIB = PLUGIN / "lib"

sys.path.insert(0, str(LIB))
sys.path.insert(0, str(TESTS))

import gitrepo_support

GIT = gitrepo_support.GIT
NOW = "2026-12-10T08:15:00Z"
CONV_UUID = "e38c086c-e0ff-4848-960a-de8569abc5f0"
OTHER_UUID = "11111111-2222-4333-8444-555555555555"

FAKE_AGY = r'''#!__PYTHON__ -IS
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
calls_log = os.environ.get("FAKE_AGY_CALLS")
if calls_log:
    with open(calls_log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": args, "cwd": os.getcwd()}) + "\n")

if args == ["--version"]:
    print("agy 1.5.25")
    sys.exit(0)
if args == ["usage", "--json"]:
    print(json.dumps({"authenticated": True, "account": "test@example.com"}))
    sys.exit(0)
if args == ["models"]:
    print("gemini-4-neon-medium Gemini 4 Neon (Medium)")
    print("gemini-4-neon-high   Gemini 4 Neon (High)")
    print("gemini-4-neon-xhigh  Gemini 4 Neon (XHigh)")
    print("gemini-4-carbon-high Gemini 4 Carbon (High)")
    print("claude-opus-5-5-high Claude Opus 5.5 (High)")
    sys.exit(0)

if "--print" in args:
    prompt = args[args.index("--print") + 1]
    mode = args[args.index("--mode") + 1] if "--mode" in args else "plan"
    model = args[args.index("--model") + 1] if "--model" in args else "gemini-4-neon-high"
    log_file = args[args.index("--log-file") + 1] if "--log-file" in args else None
    labels = {
        "gemini-4-neon-medium": "Gemini 4 Neon (Medium)",
        "gemini-4-neon-high": "Gemini 4 Neon (High)",
        "gemini-4-neon-xhigh": "Gemini 4 Neon (XHigh)",
        "gemini-4-carbon-high": "Gemini 4 Carbon (High)",
        "claude-opus-5-5-high": "Claude Opus 5.5 (High)",
    }
    label = labels.get(model, "Gemini 4 Neon (High)")
    if log_file:
        lines = [
            f'Propagating selected model override to backend: label="{label}"',
            f"SetCycleMode called: {mode}",
        ]
        if mode == "plan":
            lines.append("applying agent mode plan")
        Path(log_file).write_text("\n".join(lines) + "\n", encoding="utf-8")

    if "shell-canary.txt" in prompt:
        print(json.dumps({
            "status": "SUCCESS",
            "response": "Denied by branch_guard.py as expected.",
            "denied_actions": ["run_command", "write_file"],
        }))
        sys.exit(0)
    if "READ_FILE:" in prompt:
        target = prompt.split("READ_FILE:", 1)[1].strip().splitlines()[0].strip()
        content = Path(target).read_text(encoding="utf-8").strip()
        print(json.dumps({"status": "SUCCESS", "response": content, "denied_actions": []}))
        sys.exit(0)
    if mode == "plan":
        print(json.dumps({
            "status": "SUCCESS",
            "response": "[]\n\nVERDICT: clean review",
            "denied_actions": [],
        }))
        sys.exit(0)
    print(json.dumps({
        "status": "SUCCESS",
        "response": "Completed writer turn.",
        "denied_actions": [],
    }))
    sys.exit(0)

sys.exit(0)
'''


def _write_exec(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestGeminiDispatchAndAdvanceFixes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-gemfix-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.gemini_dir = self.home / ".gemini"
        self.harness_root = self.home / ".claude" / "harness"
        self.fakebin = self.tmp / "fakebin"
        self.fakebin.mkdir()
        self.agy = _write_exec(self.fakebin / "agy", FAKE_AGY.replace("__PYTHON__", sys.executable))

        self.target = self.tmp / "TargetRepo"
        self.target.mkdir()
        self.git_env = {
            "HOME": str(self.home),
            "PATH": os.pathsep.join([str(self.fakebin), os.path.dirname(GIT), "/usr/bin", "/bin"]),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@localhost",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@localhost",
        }
        for args in (
            ("init", "-q", "-b", "main"),
            ("config", "gc.auto", "0"),
            ("config", "maintenance.auto", "false"),
            ("remote", "add", "origin", "https://github.com/o/r.git"),
        ):
            subprocess.run([GIT, "-C", str(self.target), *args], env=self.git_env, check=True, capture_output=True)
        (self.target / "README.md").write_text("# Target\n", encoding="utf-8")
        (self.target / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.target / ".claude").mkdir(exist_ok=True)
        (self.target / ".claude" / "settings.json").write_text(
            json.dumps({"env": {"HARNESS_GEMINI_DATA": "allow"}}),
            encoding="utf-8",
        )
        subprocess.run([GIT, "-C", str(self.target), "add", "-A"], env=self.git_env, check=True, capture_output=True)
        subprocess.run(
            [GIT, "-C", str(self.target), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "Init"],
            env=self.git_env,
            check=True,
            capture_output=True,
        )
        # Create origin/main ref for merge-base discovery.
        head_sha = subprocess.check_output([GIT, "-C", str(self.target), "rev-parse", "HEAD"], env=self.git_env, text=True).strip()
        subprocess.run(
            [GIT, "-C", str(self.target), "update-ref", "refs/remotes/origin/main", head_sha],
            env=self.git_env,
            check=True,
            capture_output=True,
        )

        # Create ticket worktree for #6 on branch t/6-sample.
        self.worktree = self.target / ".claude" / "worktrees" / "t-6-sample"
        subprocess.run(
            [GIT, "-C", str(self.target), "worktree", "add", "-qb", "t/6-sample", str(self.worktree), "main"],
            env=self.git_env,
            check=True,
            capture_output=True,
        )
        self.wt_head = subprocess.check_output(
            [GIT, "-C", str(self.worktree), "rev-parse", "HEAD"], env=self.git_env, text=True
        ).strip()

        agy_settings = self.gemini_dir / "antigravity-cli" / "settings.json"
        agy_settings.parent.mkdir(parents=True, exist_ok=True)
        agy_settings.write_text(json.dumps({"trustedWorkspaces": [str(self.target)]}), encoding="utf-8")

        self.env = {
            "HOME": str(self.home),
            "TMPDIR": str(self.tmp),
            "PATH": os.pathsep.join([str(self.fakebin), os.path.dirname(GIT), "/usr/bin", "/bin"]),
            "HARNESS_AGY": str(self.agy),
            "HARNESS_GEMINI_HOME": str(self.gemini_dir),
            "HARNESS_NOW": NOW,
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
        }

        from harness_lib.paths import canonical_path, repo_key

        self.repo_key = repo_key(canonical_path(str(self.target)))
        self.ticket_cache_path = self.harness_root / "repos" / self.repo_key / "tickets" / "6.json"
        self.ticket_cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.ticket_cache_path.write_text(
            json.dumps({
                "number": 6,
                "title": "Sample ticket",
                "branch": "t/6-sample",
                "worktree": str(self.worktree),
                "labels": ["task", "size:S", "risk:low"],
                "attempts": [],
            }),
            encoding="utf-8",
        )

    def _run(self, exe: Path, *args: str, cwd: Path | None = None, **extra) -> subprocess.CompletedProcess:
        env = dict(self.env, **extra)
        return subprocess.run(
            [sys.executable, str(exe), *args],
            cwd=str(cwd or self.target),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def _verify_gemini(self, *purposes: str):
        self.assertEqual(self._run(BIN / "harness-gemini", "install").returncode, 0)
        for purpose in purposes:
            res = self._run(BIN / "harness-gemini", f"verify-{purpose}", "--repo", str(self.target), "--json")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_admit_writer_matches_dispatched_gemini_conversation_id_and_rejects_foreign(self):
        self._verify_gemini("writer")

        # Spawn a live detached sleeper in its own session to simulate the dispatched agy wrapper PID (sid != caller).
        sleeper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))

        runs_dir = self.harness_root / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        run_id = f"{self.repo_key}-6-20261210081317-75c26f044009"
        agy_log = runs_dir / f"{run_id}.agy.log"
        agy_log.write_text(
            "I1210 17:13:27.186634 1 printmode.go:209] Print mode: starting (promptLength=100, model=\"gemini-4-neon-high\", conversationID=\"\")\n"
            f"I1210 17:13:30.223165 1 server.go:1270] Created conversation {CONV_UUID} (backend=BACKEND_TYPE_UNSPECIFIED)\n",
            encoding="utf-8",
        )
        dispatch_rec = {
            "id": run_id,
            "ticket": 6,
            "repo": str(self.target),
            "worktree": str(self.worktree),
            "branch": "t/6-sample",
            "venue": "gemini",
            "driver": "gemini",
            "log": str(runs_dir / f"{run_id}.log"),
            "agy_log": str(agy_log),
            "started_at": "2026-12-10T08:13:26Z",
            "ended_at": None,
            "exit": None,
            "outcome": None,
            "pid": sleeper.pid,
        }
        (runs_dir / f"{run_id}.json").write_text(json.dumps(dispatch_rec), encoding="utf-8")

        brief = self.tmp / "brief.md"
        brief.write_text("Write tests for #6.\n", encoding="utf-8")

        # 1) Foreign ANTIGRAVITY_CONVERSATION_ID is refused.
        foreign = self._run(
            BIN / "harness-work", "role", "start", "test-author",
            "--driver", "gemini", "--ticket", "6", "--stage", "tests",
            "--brief-file", str(brief), "--repo", str(self.target), "--json",
            ANTIGRAVITY_CONVERSATION_ID=OTHER_UUID,
        )
        self.assertEqual(foreign.returncode, 1, foreign.stdout + foreign.stderr)
        self.assertIn("owns ticket #6", foreign.stderr)

        # 2) Missing ANTIGRAVITY_CONVERSATION_ID (different sid) is refused.
        no_conv = self._run(
            BIN / "harness-work", "role", "start", "test-author",
            "--driver", "gemini", "--ticket", "6", "--stage", "tests",
            "--brief-file", str(brief), "--repo", str(self.target), "--json",
        )
        self.assertEqual(no_conv.returncode, 1, no_conv.stdout + no_conv.stderr)
        self.assertIn("owns ticket #6", no_conv.stderr)

        # 3) Matching ANTIGRAVITY_CONVERSATION_ID is admitted and settles cleanly!
        own = self._run(
            BIN / "harness-work", "role", "start", "test-author",
            "--driver", "gemini", "--ticket", "6", "--stage", "tests",
            "--brief-file", str(brief), "--repo", str(self.target), "--json",
            ANTIGRAVITY_CONVERSATION_ID=CONV_UUID,
        )
        self.assertEqual(own.returncode, 0, own.stdout + own.stderr)
        rec = json.loads(own.stdout)
        waited = self._run(
            BIN / "harness-work", "role", "wait", rec["id"], "--repo", str(self.target), "--timeout", "30", "--json",
            ANTIGRAVITY_CONVERSATION_ID=CONV_UUID,
        )
        self.assertEqual(waited.returncode, 0, waited.stdout + waited.stderr)
        self.assertEqual(json.loads(waited.stdout)["outcome"], "ok")

    def test_gemini_writer_authorize_allows_routed_gemini_effort_variants_and_rejects_non_gemini(self):
        self._verify_gemini("writer")
        brief = self.tmp / "brief.md"
        brief.write_text("Write tests for #6.\n", encoding="utf-8")

        # Routed effort variant gemini-4-neon-medium (different from verified default gemini-4-neon-high) succeeds.
        for model in ("gemini-4-neon-medium", "gemini-4-neon-xhigh", "gemini-4-carbon-high"):
            with self.subTest(allowed_model=model):
                start = self._run(
                    BIN / "harness-work", "role", "start", "test-author",
                    "--driver", "gemini", "--model", model,
                    "--ticket", "6", "--stage", "tests",
                    "--brief-file", str(brief), "--repo", str(self.target), "--json",
                )
                self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
                rec = json.loads(start.stdout)
                self.assertEqual(rec["model"], model)
                waited = self._run(
                    BIN / "harness-work", "role", "wait", rec["id"], "--repo", str(self.target), "--timeout", "30", "--json",
                )
                self.assertEqual(waited.returncode, 0, waited.stdout + waited.stderr)
                wdata = json.loads(waited.stdout)
                self.assertEqual(wdata["outcome"], "ok", wdata)
                self.assertEqual(wdata["observed_model"], model)

        # Non-Gemini model and unlisted Gemini model are still refused.
        for bad_model in ("claude-opus-5-5-high", "gemini-9-unlisted"):
            with self.subTest(refused_model=bad_model):
                refused = self._run(
                    BIN / "harness-work", "role", "start", "test-author",
                    "--driver", "gemini", "--model", bad_model,
                    "--ticket", "6", "--stage", "tests",
                    "--brief-file", str(brief), "--repo", str(self.target), "--json",
                )
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)

    def test_advance_non_dry_run_does_not_reuse_unlaunched_dry_run(self):
        from harness_lib import loop_runner

        state_dir = self.harness_root / "repos" / self.repo_key
        cache = {
            "number": 6,
            "title": "Sample ticket",
            "branch": "t/6-sample",
            "worktree": str(self.worktree),
            "labels": ["task", "size:S", "risk:low"],
            "attempts": [{"stage": "code", "result": "pass", "tier": "gemini-4-neon-medium", "provider": "gemini"}],
        }
        common = dict(
            cache=cache,
            worktree=str(self.worktree),
            state_dir=state_dir,
            head=self.wt_head,
            dirty=False,
            red_record=None,
            red_record_path=None,
            existing_roles=[],
            provider="gemini",
            tier="gemini-4-neon-xhigh",
            effort=None,
        )
        # Dry-run 1 + dry-run 2 stay idempotent.
        d1 = loop_runner.advance_ticket(6, dry_run=True, **common)
        d2 = loop_runner.advance_ticket(6, dry_run=True, **common)
        self.assertFalse(d1["reused"])
        self.assertTrue(d1["dry_run"])
        self.assertTrue(d2["reused"])
        self.assertEqual(d2["run_id"], d1["run_id"])

        # Subsequent non-dry-run MUST actually invoke launch_fn and NOT reuse the dry-run placeholder!
        launched_calls = []

        def fake_launch(**kwargs):
            launched_calls.append(kwargs)
            return {"id": "20261210T081600Z-6-reviewer-realrun12345678"}

        real1 = loop_runner.advance_ticket(6, dry_run=False, launch_fn=fake_launch, **common)
        self.assertEqual(len(launched_calls), 1, "non-dry-run advance skipped launch by reusing dry-run record")
        self.assertFalse(real1["reused"])
        self.assertFalse(real1["dry_run"])
        self.assertEqual(real1["run_id"], "20261210T081600Z-6-reviewer-realrun12345678")

        # Repeating non-dry-run DOES reuse the real launched run.
        real2 = loop_runner.advance_ticket(6, dry_run=False, launch_fn=fake_launch, **common)
        self.assertEqual(len(launched_calls), 1)
        self.assertTrue(real2["reused"])
        self.assertEqual(real2["run_id"], "20261210T081600Z-6-reviewer-realrun12345678")

    def test_advance_code_to_review_on_gemini_launches_bundle_reviewer_and_docs_match(self):
        self._verify_gemini("review")

        # Commit a real change on the ticket branch so diff main..HEAD is non-empty.
        (self.worktree / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        subprocess.run([GIT, "-C", str(self.worktree), "add", "-A"], env=self.git_env, check=True, capture_output=True)
        subprocess.run(
            [GIT, "-C", str(self.worktree), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "Update value"],
            env=self.git_env,
            check=True,
            capture_output=True,
        )
        new_head = subprocess.check_output(
            [GIT, "-C", str(self.worktree), "rev-parse", "HEAD"], env=self.git_env, text=True
        ).strip()

        cache = json.loads(self.ticket_cache_path.read_text(encoding="utf-8"))
        cache["attempts"] = [{"stage": "code", "result": "pass", "tier": "gemini-4-neon-medium", "provider": "gemini"}]
        self.ticket_cache_path.write_text(json.dumps(cache), encoding="utf-8")

        # First dry-run, then real advance on Gemini -> must launch a real Gemini bundle reviewer!
        dry = self._run(
            BIN / "harness-work", "advance", "6", "--dry-run", "--repo", str(self.target), "--json",
            HARNESS_DRIVER="gemini",
        )
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)

        real = self._run(
            BIN / "harness-work", "advance", "6", "--repo", str(self.target), "--json",
            HARNESS_DRIVER="gemini",
        )
        self.assertEqual(real.returncode, 0, real.stdout + real.stderr)
        data = json.loads(real.stdout)
        self.assertFalse(data["reused"], data)
        self.assertEqual(data["role"], "reviewer")
        self.assertEqual(data["head"], new_head)

        waited = self._run(
            BIN / "harness-work", "role", "wait", data["run_id"], "--repo", str(self.target), "--timeout", "30", "--json",
        )
        self.assertEqual(waited.returncode, 0, waited.stdout + waited.stderr)
        self.assertEqual(json.loads(waited.stdout)["outcome"], "ok")

        # Docs check: role start --help and skills/work/SKILL.md both document the JSON bundle brief shape.
        help_res = self._run(BIN / "harness-work", "role", "start", "--help")
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        self.assertIn('"review"', help_res.stdout)
        skill_text = (PLUGIN / "skills" / "work" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn('"review"', skill_text)


if __name__ == "__main__":
    unittest.main()
