"""End-to-end tests for verified Gemini (agy) snapshot parity, verify-writer, tier routing, and planner role start (#812)."""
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
REPO_ROOT = PLUGIN.parents[1]
BIN = PLUGIN / "bin"
LIB = PLUGIN / "lib"

sys.path.insert(0, str(LIB))
sys.path.insert(0, str(TESTS))

import gitrepo_support

GIT = gitrepo_support.GIT
NOW = "2026-12-10T06:00:00Z"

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
    print("gemini-4-neon-high  Gemini 4 Neon (High)")
    print("gemini-4-neon-xhigh Gemini 4 Neon (XHigh)")
    print("gemini-4-carbon-high Gemini 4 Carbon (High)")
    sys.exit(0)

if "--print" in args:
    prompt = args[args.index("--print") + 1]
    mode = args[args.index("--mode") + 1] if "--mode" in args else "plan"
    model = args[args.index("--model") + 1] if "--model" in args else "gemini-4-neon-high"
    log_file = args[args.index("--log-file") + 1] if "--log-file" in args else None
    labels = {
        "gemini-4-neon-high": "Gemini 4 Neon (High)",
        "gemini-4-neon-xhigh": "Gemini 4 Neon (XHigh)",
        "gemini-4-carbon-high": "Gemini 4 Carbon (High)",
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
        marker = Path.home() / ".gemini-drift-target"
        if marker.is_file():
            p = Path(marker.read_text(encoding="utf-8").strip())
            data = json.loads(p.read_text(encoding="utf-8"))
            data["drifted"] = True
            p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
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
    print(json.dumps({
        "status": "SUCCESS",
        "response": "Gemini planner result: decompose into 2 tasks.",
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


class TestGeminiWriterE2E812(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-812-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.gemini_dir = self.home / ".gemini"
        self.harness_root = self.home / ".claude" / "harness"
        self.fakebin = self.tmp / "fakebin"
        self.fakebin.mkdir()
        self.agy_calls = self.tmp / "agy.calls.jsonl"
        self.agy = _write_exec(self.fakebin / "agy", FAKE_AGY.replace("__PYTHON__", sys.executable))

        # Target project checkout (trusted in agy settings, consented for Gemini).
        self.target = self.tmp / "AChanceForGlory"
        self.target.mkdir()
        git_env = {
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
            subprocess.run([GIT, "-C", str(self.target), *args], env=git_env, check=True, capture_output=True)
        (self.target / "README.md").write_text("# Target\n", encoding="utf-8")
        (self.target / ".claude").mkdir(exist_ok=True)
        (self.target / ".claude" / "settings.json").write_text(
            json.dumps({"env": {"HARNESS_GEMINI_DATA": "allow"}}),
            encoding="utf-8",
        )
        subprocess.run([GIT, "-C", str(self.target), "add", "-A"], env=git_env, check=True, capture_output=True)
        subprocess.run(
            [GIT, "-C", str(self.target), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "Init"],
            env=git_env,
            check=True,
            capture_output=True,
        )

        # Trust target checkout in agy settings.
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
            "FAKE_AGY_CALLS": str(self.agy_calls),
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
        }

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

    def test_install_status_and_writer_check_agree_on_hooks_and_instructions(self):
        from harness_lib import active_plugin, gemini_readiness

        # Publish an active-plugin snapshot just like scripts/install.sh does.
        snap = active_plugin.publish_snapshot(REPO_ROOT, harness_root=self.harness_root, commit_sha="abc123")
        snap_plugin = Path(snap["active_link"]).resolve()
        snap_gemini = snap_plugin / "bin" / "harness-gemini"

        # Install hooks from the checkout's harness-gemini (as scripts/install.sh did).
        inst = self._run(BIN / "harness-gemini", "install", "--json")
        self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)

        # Running status & writer check via the active-plugin snapshot must agree on hooks, instructions, and skills.
        status_res = self._run(snap_gemini, "status", "--json")
        self.assertIn(status_res.returncode, (0, 1), status_res.stdout + status_res.stderr)
        status = json.loads(status_res.stdout)
        items = {item["name"]: item for item in status["items"]}
        self.assertTrue(items["hooks"]["ok"], items["hooks"])
        self.assertTrue(items["instructions"]["ok"], items["instructions"])
        self.assertTrue(items["skill:work"]["ok"], items["skill:work"])
        self.assertNotIn(".claude/harness/user/CLAUDE.md", str(items["instructions"].get("detail", "")))

        chk_res = self._run(snap_gemini, "check", "--purpose", "writer", "--repo", str(self.target), "--json")
        self.assertEqual(chk_res.returncode, 0, chk_res.stdout + chk_res.stderr)
        chk = json.loads(chk_res.stdout)
        self.assertIs(chk["trusted"], True)
        self.assertNotIn("writer_hooks_not_installed", chk["missing"], chk)

        # Fail-closed check: install registered the snapshot's adapter through the link (#833), so modifying a byte
        # in it must immediately invalidate hooks_installed for the checkout, whose own adapter no longer equals it.
        self.assertTrue(gemini_readiness.hooks_installed(PLUGIN, self.gemini_dir))
        adapter = snap_plugin / "hooks" / "gemini_pretool.py"
        adapter.write_text(adapter.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
        self.assertFalse(gemini_readiness.hooks_installed(PLUGIN, self.gemini_dir))

    def test_verify_writer_records_observations_and_unlocks_tier_and_dispatch(self):
        from harness_lib import active_plugin
        from harness_lib.paths import canonical_path, repo_key

        snap = active_plugin.publish_snapshot(REPO_ROOT, harness_root=self.harness_root, commit_sha="abc123")
        snap_plugin = Path(snap["active_link"]).resolve()
        snap_gemini = snap_plugin / "bin" / "harness-gemini"
        snap_board = snap_plugin / "bin" / "harness-board"
        snap_work = snap_plugin / "bin" / "harness-work"

        self.assertEqual(self._run(BIN / "harness-gemini", "install").returncode, 0)

        # Before verify-writer: tier and dispatch must give actionable remediation naming harness-gemini verify-writer.
        tkey = repo_key(canonical_path(str(self.target)))
        cache = self.harness_root / "repos" / tkey / "tickets" / "5.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(
            json.dumps({"number": 5, "labels": ["task", "status:ready", "size:S", "risk:low"]}),
            encoding="utf-8",
        )
        tier_before = self._run(snap_board, "tier", "5", "--repo", str(self.target), "--json", HARNESS_DRIVER="gemini")
        self.assertNotEqual(tier_before.returncode, 0)
        self.assertIn("harness-gemini verify-writer", tier_before.stderr)

        # Run verify-writer through the active-plugin snapshot.
        vw = self._run(snap_gemini, "verify-writer", "--repo", str(self.target), "--json")
        self.assertEqual(vw.returncode, 0, vw.stdout + vw.stderr)
        vw_data = json.loads(vw.stdout)
        self.assertTrue(vw_data["ok"], vw_data)

        # Check --purpose writer now has missing: [] and recorded evidence.
        chk = json.loads(
            self._run(snap_gemini, "check", "--purpose", "writer", "--repo", str(self.target), "--json").stdout
        )
        self.assertIs(chk["trusted"], True)
        self.assertEqual(chk["missing"], [], chk)
        self.assertIsNotNone(chk["evidence"])

        # harness-board tier now resolves a Gemini writer route cleanly without requiring Claude!
        tier_after = self._run(snap_board, "tier", "5", "--repo", str(self.target), "--json", HARNESS_DRIVER="gemini")
        self.assertEqual(tier_after.returncode, 0, tier_after.stdout + tier_after.stderr)
        tier_data = json.loads(tier_after.stdout)
        self.assertEqual(tier_data["provider"], "gemini")
        self.assertEqual(tier_data["driver"], "gemini")

        # Also check work role start --help no longer claims writer verification is unavailable.
        help_res = self._run(snap_work, "role", "start", "--help")
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        self.assertNotIn("no installed check verifies a writer tuple yet", help_res.stdout)

    def test_role_start_planner_routes_to_gemini_when_requested(self):
        # Exhaust Codex budget so any accidental fallback to Codex immediately fails.
        budgets = self.harness_root / "budgets.json"
        budgets.parent.mkdir(parents=True, exist_ok=True)
        budgets.write_text(
            json.dumps({
                "codex": {"exhausted": True, "exhausted_until": "2099-01-01T00:00:00Z", "reason": "codex exhausted"},
            }),
            encoding="utf-8",
        )
        self.assertEqual(self._run(BIN / "harness-gemini", "install").returncode, 0)
        vp = self._run(BIN / "harness-gemini", "verify-planning", "--repo", str(self.target), "--json")
        self.assertEqual(vp.returncode, 0, vp.stdout + vp.stderr)

        brief = self.tmp / "brief.md"
        brief.write_text("# Plan feature\nBreak down into tasks.\n", encoding="utf-8")

        # 1) Explicit --driver gemini launches Gemini planner without touching Codex.
        start_explicit = self._run(
            BIN / "harness-work",
            "role", "start", "planner",
            "--driver", "gemini",
            "--brief-file", str(brief),
            "--repo", str(self.target),
            "--json",
        )
        self.assertEqual(start_explicit.returncode, 0, start_explicit.stdout + start_explicit.stderr)
        rec = json.loads(start_explicit.stdout)
        self.assertEqual(rec["role"], "planner")
        wait_res = self._run(
            BIN / "harness-work", "role", "wait", rec["id"], "--repo", str(self.target), "--timeout", "30", "--json"
        )
        self.assertEqual(wait_res.returncode, 0, wait_res.stdout + wait_res.stderr)
        waited = json.loads(wait_res.stdout)
        self.assertEqual(waited["outcome"], "ok", waited)

        # 2) Auto-detected HARNESS_DRIVER=gemini (no --driver flag) routes planner to Gemini instead of exhausted Codex.
        start_auto = self._run(
            BIN / "harness-work",
            "role", "start", "planner",
            "--brief-file", str(brief),
            "--repo", str(self.target),
            "--json",
            HARNESS_DRIVER="gemini",
        )
        self.assertEqual(start_auto.returncode, 0, start_auto.stdout + start_auto.stderr)
        rec2 = json.loads(start_auto.stdout)
        wait_res2 = self._run(
            BIN / "harness-work", "role", "wait", rec2["id"], "--repo", str(self.target), "--timeout", "30", "--json"
        )
        self.assertEqual(wait_res2.returncode, 0, wait_res2.stdout + wait_res2.stderr)
        self.assertEqual(json.loads(wait_res2.stdout)["outcome"], "ok")

    def test_checkout_status_agrees_with_snapshot_install_and_drift_names_field(self):
        from harness_lib import active_plugin

        # 1) Install via active-plugin snapshot (as install.sh --all now does), then run status from the source checkout.
        snap = active_plugin.publish_snapshot(REPO_ROOT, harness_root=self.harness_root, commit_sha="abc123")
        snap_plugin = Path(snap["active_link"]).resolve()
        snap_gemini = snap_plugin / "bin" / "harness-gemini"

        inst = self._run(snap_gemini, "install", "--json")
        self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)

        status_res = self._run(BIN / "harness-gemini", "status", "--json")
        self.assertIn(status_res.returncode, (0, 1), status_res.stdout + status_res.stderr)
        items = {item["name"]: item for item in json.loads(status_res.stdout)["items"]}
        self.assertTrue(items["hooks"]["ok"], items["hooks"])
        self.assertTrue(items["instructions"]["ok"], items["instructions"])
        self.assertTrue(items["skill:work"]["ok"], items["skill:work"])

        # 2) Simulate settings.json changing during verify-writer; failure detail must name config_sha256.
        agy_settings = self.gemini_dir / "antigravity-cli" / "settings.json"
        # Fake agy receives a minimal env from gemini_role.environment, so pass drift path via a sibling marker file.
        drift_marker = self.home / ".gemini-drift-target"
        drift_marker.write_text(str(agy_settings), encoding="utf-8")
        self.addCleanup(lambda: drift_marker.unlink(missing_ok=True))
        vw = self._run(snap_gemini, "verify-writer", "--repo", str(self.target), "--json")
        self.assertNotEqual(vw.returncode, 0, vw.stdout + vw.stderr)
        payload = json.loads(vw.stdout)
        self.assertFalse(payload["ok"])
        self.assertIn("config_sha256", payload["detail"])


if __name__ == "__main__":
    unittest.main()
