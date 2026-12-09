"""Offline tests for remote agnostic Harness bootstrap, remote dispatch and HARNESS_SKIP_LOCAL (#713)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

from compute_support import (  # noqa: E402
    BIN,
    FAKE_IP,
    make_env,
    read_jsonl,
    run_compute,
    write_exe,
)
from gitrepo_support import GIT  # noqa: E402

WORK_TOOL = os.path.join(BIN, "harness-work")

FAKE_BOARD_FOR_SKIP = r'''
import json, os, sys

argv = sys.argv[1:]
if "ready" in argv:
    with open(os.environ["FAKEBOARD_READY"], encoding="utf-8") as fh:
        print(fh.read())
    sys.exit(0)
if "tier" in argv:
    print(json.dumps({"tier": "opus", "effort": None, "from": "labels"}))
    sys.exit(0)
print("{}")
'''


def _make_git_repo(path: str) -> None:
    os.makedirs(path, exist_ok=True)
    subprocess.run([GIT, "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run([GIT, "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run([GIT, "config", "user.name", "Test"], cwd=path, check=True)
    subprocess.run([GIT, "remote", "add", "origin", "https://github.com/o/HorseTrackBetting.git"], cwd=path, check=True)
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as fh:
        fh.write("hi\n")
    subprocess.run([GIT, "add", "README.md"], cwd=path, check=True)
    subprocess.run([GIT, "commit", "-q", "-m", "init"], cwd=path, check=True)


class TestComputeBootstrapAndRemoteHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="harness-compute-bootstrap-")
        self.addCleanup(self.tmp.cleanup)
        self.env = make_env(self.tmp.name)
        self.repo = os.path.join(self.tmp.name, "HorseTrackBetting")
        _make_git_repo(self.repo)

    def _run_at(self, when: str, args: list[str], extra: dict | None = None):
        env = dict(self.env, HARNESS_NOW=when)
        if extra:
            env.update(extra)
        return run_compute(args, env)

    def test_bootstrap_dry_run_and_live_ssh_never_copy_local_credentials(self):
        # 1. Dry-run previews plan without touching az or ssh and contains no Mac credential paths.
        dry = self._run_at("2026-12-07T00:00:00Z", ["bootstrap", "--dry-run", "--json"])
        self.assertEqual(dry.returncode, 0, dry.stderr)
        d = json.loads(dry.stdout)
        self.assertTrue(d["dry_run"])
        self.assertEqual(d["remote_harness_dir"], "/data/harness")
        self.assertIn("HARNESS_SKIP_LOCAL", d["script"])
        self.assertNotIn("security find-generic-password", d["script"])
        self.assertNotIn(".credentials.json", d["script"])
        self.assertNotIn("hosts.yml", d["script"])
        self.assertEqual(read_jsonl(self.env["FAKESSH_LOG"]), [])

        # 2. Live bootstrap ensures VM is up, runs idempotent SSH setup, returns login steps, and releases lease.
        boot = self._run_at("2026-12-07T00:01:00Z", [
            "bootstrap", "--ensure-up", "--install-systemd", "--json",
        ])
        self.assertEqual(boot.returncode, 0, boot.stderr)
        bd = json.loads(boot.stdout)
        self.assertEqual(bd["action"], "bootstrapped")
        self.assertTrue(any("gh auth login" in step for step in bd["next_steps"]))
        self.assertTrue(any("codex login" in step for step in bd["next_steps"]))
        self.assertNotIn(FAKE_IP, boot.stdout)

        ssh_calls = read_jsonl(self.env["FAKESSH_LOG"])
        self.assertEqual(len(ssh_calls), 1)
        remote_cmd = ssh_calls[0]["argv"][-1]
        self.assertIn("/data/harness", remote_cmd)
        self.assertIn("HARNESS_SKIP_LOCAL", remote_cmd)
        self.assertIn("systemd", remote_cmd)

        # Lease released after bootstrap finishes.
        leases = json.loads(self._run_at("2026-12-07T00:02:00Z", ["lease", "list", "--json"]).stdout)["leases"]
        self.assertEqual(leases, [])

    def test_remote_dispatch_launches_harness_work_with_skip_local_and_releases_lease(self):
        res = self._run_at("2026-12-07T00:00:00Z", [
            "dispatch", "--repo", self.repo, "--driver", "codex",
            "--only", "1275,1276", "--max", "2", "--sync", "--dry-run",
        ])
        self.assertEqual(res.returncode, 0, res.stderr)

        # Should sync repo first, then invoke harness-work dispatch --skip-local over SSH.
        rsync_calls = read_jsonl(self.env["FAKERSYNC_LOG"])
        self.assertEqual(len(rsync_calls), 1)
        ssh_calls = read_jsonl(self.env["FAKESSH_LOG"])
        self.assertEqual(len(ssh_calls), 1)
        remote = ssh_calls[0]["argv"][-1]
        self.assertIn("/data/harness/plugins/harness/bin/harness-work", remote)
        self.assertIn("--skip-local", remote)
        self.assertIn("HARNESS_SKIP_LOCAL=1", remote)
        self.assertIn("HARNESS_DRIVER=codex", remote)
        self.assertIn("--only 1275,1276", remote)
        self.assertIn("--max 2", remote)
        self.assertIn("--dry-run", remote)
        self.assertIn("/data/repos/HorseTrackBetting", remote)

        # Lease is released after dispatch returns, leaving VM warm for the running tickets / cooldown.
        leases = json.loads(self._run_at("2026-12-07T00:01:00Z", ["lease", "list", "--json"]).stdout)["leases"]
        self.assertEqual(leases, [])
        status = json.loads(self._run_at("2026-12-07T00:01:00Z", ["status", "--json"]).stdout)
        self.assertEqual(status["power_state"], "running")

    def test_harness_work_skip_local_flag_and_env_filter_needs_local_and_ops(self):
        fakebin = os.path.dirname(self.env["HARNESS_AZ"])
        write_exe(fakebin, "harness-board", FAKE_BOARD_FOR_SKIP)
        write_exe(fakebin, "claude", "import sys\nprint('[]')\n")
        ready_file = os.path.join(self.tmp.name, "ready.json")
        with open(ready_file, "w", encoding="utf-8") as fh:
            json.dump([
                {"number": 101, "title": "Normal compute task", "type": "task", "size": "M", "risk": "low", "flags": []},
                {"number": 102, "title": "Local PAT task", "type": "task", "size": "S", "risk": "low", "flags": ["needs-local"]},
                {"number": 103, "title": "Ops record update", "type": "ops", "size": "S", "risk": "low", "flags": ["needs-local"]},
            ], fh)

        base_env = dict(self.env, FAKEBOARD_READY=ready_file)
        # Put fakebin ahead of plugins/harness/bin so harness-work picks up fake harness-board via PATH?
        # harness-work checks PATH first (shutil.which("harness-board")), so fakebin on PATH works directly!

        # 1. Default (no --skip-local, no HARNESS_SKIP_LOCAL): all 3 candidates appear in bg dry-run plan (up to cap).
        d0 = subprocess.run(
            [sys.executable, WORK_TOOL, "dispatch", "--repo", self.repo, "--dry-run", "--json"],
            env=base_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(d0.returncode, 0, d0.stderr)
        p0 = json.loads(d0.stdout)
        planned0 = {row["number"] for row in p0.get("plan", [])}
        self.assertIn(101, planned0)
        self.assertIn(102, planned0)

        # 2. With --skip-local: #102 (needs-local) and #103 (ops) are skipped, #101 is planned.
        d1 = subprocess.run(
            [sys.executable, WORK_TOOL, "dispatch", "--repo", self.repo, "--skip-local", "--dry-run", "--json"],
            env=base_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(d1.returncode, 0, d1.stderr)
        p1 = json.loads(d1.stdout)
        self.assertEqual([row["number"] for row in p1["plan"]], [101])
        skipped1 = {row["number"]: row["why"] for row in p1["skipped"]}
        self.assertIn(102, skipped1)
        self.assertIn("needs-local", skipped1[102])
        self.assertIn(103, skipped1)
        self.assertIn("ops", skipped1[103])

        # 3. With HARNESS_SKIP_LOCAL=1 in environment: same filtering without the CLI flag.
        d2 = subprocess.run(
            [sys.executable, WORK_TOOL, "dispatch", "--repo", self.repo, "--dry-run", "--json"],
            env=dict(base_env, HARNESS_SKIP_LOCAL="1"), capture_output=True, text=True, check=False,
        )
        self.assertEqual(d2.returncode, 0, d2.stderr)
        p2 = json.loads(d2.stdout)
        self.assertEqual([row["number"] for row in p2["plan"]], [101])
        skipped2 = {row["number"]: row["why"] for row in p2["skipped"]}
        self.assertIn(102, skipped2)
        self.assertIn(103, skipped2)

    def test_remote_dispatch_and_bootstrap_are_3cli_agnostic_with_remote_path(self):
        # #724: dispatch accepts claude, codex, and gemini and exports an agnostic PATH
        # including ~/.local/bin and ~/.npm-global/bin over non-interactive SSH;
        # bootstrap checks all 3 CLIs (claude, codex, agy).
        dry = self._run_at("2026-12-07T00:00:00Z", ["bootstrap", "--dry-run", "--json"])
        self.assertEqual(dry.returncode, 0, dry.stderr)
        bd = json.loads(dry.stdout)
        self.assertIn("$HOME/.local/bin", bd["script"])
        self.assertIn("$HOME/.npm-global/bin", bd["script"])
        for cli in ("claude", "codex", "agy"):
            self.assertIn(cli, bd["script"])
        self.assertTrue(any("agy" in step or "harness-gemini" in step for step in bd["next_steps"]))

        for driver in ("claude", "codex", "gemini"):
            with self.subTest(driver=driver):
                res = self._run_at("2026-12-07T00:05:00Z", [
                    "dispatch", "--repo", self.repo, "--driver", driver, "--dry-run",
                ])
                self.assertEqual(res.returncode, 0, res.stderr)
                remote = read_jsonl(self.env["FAKESSH_LOG"])[-1]["argv"][-1]
                self.assertIn("/data/harness/plugins/harness/bin", remote)
                self.assertIn("$HOME/.local/bin", remote)
                self.assertIn("$HOME/.npm-global/bin", remote)
                self.assertIn(f"HARNESS_DRIVER={driver}", remote)


if __name__ == "__main__":
    unittest.main()
