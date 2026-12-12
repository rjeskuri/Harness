"""Tests for #779: eliminate repeated SSH/compute/PR approval prompts in agy.

Covers:
- perms_sync.DEFAULT_ALLOW includes harness-compute, az, ssh, rsync and syncs cleanly to in_sync=True
- scripts/install.sh and harness-gemini install symlink harness-* binaries into ~/.local/bin
  and keep harness-perms in sync
- harness-compute probe [--log PATH] [--tail N] [--json] collects VM health, agents, processes,
  and optional log tail in a single prefix-approvable command without leaking IPs
- harness-compute sync supports safe shared data pulls (--shared / /data/...) without --delete
- harness-pr accepts --repo / --worktree uniformly across every subcommand
- user/CLAUDE.md documents metacharacter-free bare harness-* and harness-compute probe usage
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
REPO = PLUGIN.parents[1]
BIN = PLUGIN / "bin"
LIB = PLUGIN / "lib"

sys.path.insert(0, str(LIB))
sys.path.insert(0, str(TESTS))

from compute_support import FAKE_IP, make_env, read_jsonl, run_compute  # noqa: E402
from harness_lib import perms_sync, pr_cli  # noqa: E402


class TestAgyPrompts779(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-779-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()

    def test_perms_default_allow_includes_compute_ssh_rsync_az_and_syncs_in_sync(self):
        for cmd in ("harness-compute", "az", "ssh", "rsync", "harness-pr", "harness-board", "harness-work"):
            self.assertIn(cmd, perms_sync.DEFAULT_ALLOW, f"missing {cmd} in DEFAULT_ALLOW")

        home = self.tmp / "home-perms"
        home.mkdir()
        env = {
            "HOME": str(home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        sync_res = subprocess.run(
            [sys.executable, str(BIN / "harness-perms"), "sync", "--json"],
            env=env, capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(sync_res.returncode, 0, sync_res.stdout + sync_res.stderr)

        status_res = subprocess.run(
            [sys.executable, str(BIN / "harness-perms"), "status", "--json"],
            env=env, capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(status_res.returncode, 0, status_res.stdout + status_res.stderr)
        status = json.loads(status_res.stdout)
        self.assertTrue(status["in_sync"], status)

        gemini_cfg = json.loads((home / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
        allow = gemini_cfg["permissions"]["allow"]
        for cmd in ("harness-compute", "az", "ssh", "rsync", "harness-pr", "harness-board", "harness-work"):
            self.assertIn(f"command({cmd})", allow)

    def test_gemini_install_symlinks_harness_bins_into_local_bin_and_syncs_perms(self):
        home = self.tmp / "home-gemini"
        gemini_home = home / ".gemini"
        (gemini_home / "config").mkdir(parents=True)
        (gemini_home / "antigravity-cli").mkdir(parents=True)
        local_bin = home / ".local" / "bin"
        local_bin.mkdir(parents=True)
        # Pre-existing non-Harness regular file must be preserved untouched.
        user_tool = local_bin / "my-custom-tool"
        user_tool.write_text("#!/bin/sh\necho keep\n", encoding="utf-8")

        env = {
            "HOME": str(home),
            "PATH": os.pathsep.join([str(local_bin), "/usr/bin", "/bin"]),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        res = subprocess.run(
            [sys.executable, str(BIN / "harness-gemini"), "install", "--gemini-home", str(gemini_home), "--json"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        for name in ("harness-compute", "harness-board", "harness-pr", "harness-work", "harness-perms"):
            link = local_bin / name
            self.assertTrue(link.is_symlink(), f"expected symlink {link}")
            self.assertTrue(os.access(link, os.X_OK), f"expected executable {link}")
        self.assertEqual(user_tool.read_text(encoding="utf-8"), "#!/bin/sh\necho keep\n")

        status_res = subprocess.run(
            [sys.executable, str(BIN / "harness-perms"), "status", "--json"],
            env=env, capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(status_res.returncode, 0, status_res.stdout + status_res.stderr)
        self.assertTrue(json.loads(status_res.stdout)["in_sync"], status_res.stdout)

    def test_compute_probe_gathers_vm_health_agents_and_log_tail_in_one_ssh_call(self):
        env = make_env(str(self.tmp / "compute-probe"))
        up = run_compute(["up", "--json"], dict(env, HARNESS_NOW="2026-12-10T00:00:00Z"))
        self.assertEqual(up.returncode, 0, up.stderr)

        probe_payload = {
            "ram": {"total_mb": 32768, "used_mb": 8192, "avail_mb": 24576, "used_pct": 25.0},
            "cpu": {"cores": 4, "load_1m": 0.42, "load_5m": 0.35, "load_15m": 0.28},
            "data_mount": {"path": "/data", "mounted": True, "total_gb": 128.0, "free_gb": 94.5},
            "claude_agents": [{"id": "job-1", "state": "working"}],
            "processes": [{"pid": 1234, "cmd": "python3 train.py"}],
            "log": {"path": "/data/shared/train.log", "tail_lines": 25, "lines": [f"host {FAKE_IP} step 10"]},
        }
        res = run_compute(
            ["probe", "--log", "/data/shared/train.log", "--tail", "25", "--json"],
            dict(env, HARNESS_NOW="2026-12-10T00:01:00Z", FAKESSH_STDOUT=json.dumps(probe_payload)),
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn(FAKE_IP, res.stdout)

        data = json.loads(res.stdout)
        self.assertEqual(data["ram"]["used_pct"], 25.0)
        self.assertEqual(data["cpu"]["cores"], 4)
        self.assertTrue(data["data_mount"]["mounted"])
        self.assertEqual(data["claude_agents"], [{"id": "job-1", "state": "working"}])
        self.assertEqual(data["processes"][0]["pid"], 1234)
        self.assertEqual(data["log"]["path"], "/data/shared/train.log")
        self.assertIn("<redacted-ip>", data["log"]["lines"][0])

        ssh_calls = read_jsonl(env["FAKESSH_LOG"])
        self.assertEqual(len(ssh_calls), 1)
        self.assertIn("BatchMode=yes", ssh_calls[0]["argv"])

        # Reject path traversal in --log before invoking SSH.
        bad = run_compute(
            ["probe", "--log", "/data/shared/../../etc/shadow", "--json"],
            dict(env, HARNESS_NOW="2026-12-10T00:02:00Z"),
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertEqual(len(read_jsonl(env["FAKESSH_LOG"])), 1)

    def test_compute_sync_supports_shared_data_pull_without_delete(self):
        env = make_env(str(self.tmp / "compute-sync"))
        up = run_compute(["up", "--json"], dict(env, HARNESS_NOW="2026-12-10T00:00:00Z"))
        self.assertEqual(up.returncode, 0, up.stderr)

        local_dst = str(self.tmp / "shared-out")
        r1 = run_compute(
            ["sync", "--pull", "--shared", "models/run1/", "--to", local_dst, "--json"],
            dict(env, HARNESS_NOW="2026-12-10T00:01:00Z"),
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertNotIn(FAKE_IP, r1.stdout)
        calls = read_jsonl(env["FAKERSYNC_LOG"])
        self.assertEqual(len(calls), 1)
        argv1 = calls[0]["argv"]
        self.assertNotIn("--delete", argv1)
        self.assertTrue(any(tok in ("-azu", "-u") for tok in argv1), argv1)
        self.assertTrue(any(tok.endswith(":/data/shared/models/run1/") for tok in argv1), argv1)

        # Also support absolute /data/... paths via --from without needing --repo.
        r2 = run_compute(
            ["sync", "--pull", "--from", "/data/shared/features/", "--to", local_dst, "--json"],
            dict(env, HARNESS_NOW="2026-12-10T00:02:00Z"),
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        argv2 = read_jsonl(env["FAKERSYNC_LOG"])[-1]["argv"]
        self.assertNotIn("--delete", argv2)
        self.assertTrue(any(tok.endswith(":/data/shared/features/") for tok in argv2), argv2)

        # Reject traversal outside /data.
        bad = run_compute(
            ["sync", "--pull", "--shared", "../etc/passwd", "--to", local_dst, "--json"],
            dict(env, HARNESS_NOW="2026-12-10T00:03:00Z"),
        )
        self.assertNotEqual(bad.returncode, 0)

    def test_harness_pr_accepts_repo_and_worktree_flags_uniformly(self):
        ap = pr_cli.parser()
        cases = (
            (["gpt-status", "--repo", "/tmp/r1"], "worktree", "/tmp/r1"),
            (["open", "12", "--repo", "/tmp/r2"], "worktree", "/tmp/r2"),
            (["review", "12", "--findings", "f.json", "--repo", "/tmp/r3"], "repo", "/tmp/r3"),
            (["findings", "12", "--latest", "--repo", "/tmp/r4"], "worktree", "/tmp/r4"),
            (["checks", "12", "--repo", "/tmp/r5"], "repo", "/tmp/r5"),
            (["checks", "12", "--worktree", "/tmp/r5w"], "repo", "/tmp/r5w"),
            (["ready", "12", "--repo", "/tmp/r6"], "repo", "/tmp/r6"),
            (["comments", "12", "--repo", "/tmp/r7"], "repo", "/tmp/r7"),
            (["learn", "--repo", "/tmp/r8"], "repo", "/tmp/r8"),
            (["awaiting", "--repo", "/tmp/r9"], "repo", "/tmp/r9"),
            (["land", "12", "--repo", "/tmp/r10"], "repo", "/tmp/r10"),
            (["land", "12", "--worktree", "/tmp/r10w"], "repo", "/tmp/r10w"),
            (["gate", "12", "--repo", "/tmp/r11"], "repo", "/tmp/r11"),
            (["revert", "12", "--repo", "/tmp/r12"], "repo", "/tmp/r12"),
        )
        for argv, attr, expected in cases:
            with self.subTest(argv=argv):
                ns = ap.parse_args(argv)
                self.assertEqual(getattr(ns, attr), expected)

    def test_user_claude_md_documents_bare_harness_and_metacharacter_free_commands(self):
        text = (REPO / "user" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("harness-compute probe", text)
        self.assertIn("--repo", text)
        self.assertIn("uv --directory", text)
        self.assertIn(".venv/bin/", text)


if __name__ == "__main__":
    unittest.main()
