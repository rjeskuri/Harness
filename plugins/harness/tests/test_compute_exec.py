"""Offline tests for cross-repo rsync sync and leased SSH exec (#712)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

from compute_support import (  # noqa: E402
    FAKE_IP,
    make_env,
    read_jsonl,
    run_compute,
)


class TestComputeExecAndSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="harness-compute-exec-")
        self.addCleanup(self.tmp.cleanup)
        self.env = make_env(self.tmp.name)
        self.repo_a = os.path.join(self.tmp.name, "HorseTrackBetting")
        self.repo_b = os.path.join(self.tmp.name, "FantasyGolf")
        os.makedirs(self.repo_a, exist_ok=True)
        os.makedirs(self.repo_b, exist_ok=True)
        with open(os.path.join(self.repo_a, ".computeignore"), "w", encoding="utf-8") as fh:
            fh.write("# comment\nraw_holdout/\n*.tmp\n")

    def _run_at(self, when: str, args: list[str], extra: dict | None = None):
        env = dict(self.env, HARNESS_NOW=when)
        if extra:
            env.update(extra)
        return run_compute(args, env)

    def test_sync_excludes_secrets_never_deletes_and_isolates_repo_namespaces(self):
        self._run_at("2026-12-07T00:00:00Z", ["up", "--json"])

        r_a = self._run_at("2026-12-07T00:01:00Z", ["sync", "--repo", self.repo_a, "--json"])
        self.assertEqual(r_a.returncode, 0, r_a.stderr)
        r_b = self._run_at("2026-12-07T00:02:00Z", ["sync", "--repo", self.repo_b, "--json"])
        self.assertEqual(r_b.returncode, 0, r_b.stderr)

        calls = read_jsonl(self.env["FAKERSYNC_LOG"])
        self.assertEqual(len(calls), 2)
        argv_a = calls[0]["argv"]
        argv_b = calls[1]["argv"]
        self.assertNotIn("--delete", argv_a)
        self.assertIn("--partial", argv_a)
        # Default secret & venv exclusions + .computeignore rules.
        for pat in (".env", ".env.*", "credentials/", "*.pem", "*.key", ".venv/", ".git/", "raw_holdout/", "*.tmp"):
            self.assertIn(f"--exclude={pat}", argv_a)
        # Isolated remote repo paths.
        self.assertTrue(any(tok.endswith("/data/repos/HorseTrackBetting/") for tok in argv_a))
        self.assertTrue(any(tok.endswith("/data/repos/FantasyGolf/") for tok in argv_b))
        # Ensure IP does not leak in stdout JSON.
        self.assertNotIn(FAKE_IP, r_a.stdout)

        # Pull mode reverses direction cleanly and still omits --delete.
        local_out = os.path.join(self.tmp.name, "pulled")
        r_pull = self._run_at("2026-12-07T00:03:00Z", [
            "sync", "--repo", self.repo_a, "--pull", "--from", "outputs/", "--to", local_out, "--json",
        ])
        self.assertEqual(r_pull.returncode, 0, r_pull.stderr)
        pull_argv = read_jsonl(self.env["FAKERSYNC_LOG"])[-1]["argv"]
        self.assertNotIn("--delete", pull_argv)
        self.assertTrue(any(tok.endswith("/data/repos/HorseTrackBetting/outputs/") for tok in pull_argv))

    def test_exec_acquires_lease_runs_ssh_pulls_and_releases_leaving_vm_warm(self):
        out_dir = os.path.join(self.tmp.name, "results")
        res = self._run_at("2026-12-07T00:00:00Z", [
            "exec", "--repo", self.repo_a, "--ticket", "1275", "--sync",
            "--pull", f"reports/out.parquet:{out_dir}",
            "--", "uv", "run", "pytest", "-q",
        ])
        self.assertEqual(res.returncode, 0, res.stderr)

        # Should have pushed repo via rsync, executed via ssh, then pulled reports/out.parquet via rsync.
        rsync_calls = read_jsonl(self.env["FAKERSYNC_LOG"])
        self.assertEqual(len(rsync_calls), 2)
        ssh_calls = read_jsonl(self.env["FAKESSH_LOG"])
        self.assertGreaterEqual(len(ssh_calls), 1)
        self.assertTrue(any("uv run pytest -q" in " ".join(c["argv"]) for c in ssh_calls))
        remote_cmd = ssh_calls[-1]["argv"][-1]
        self.assertIn("/data/harness/plugins/harness/bin", remote_cmd)
        self.assertIn("$HOME/.local/bin", remote_cmd)
        self.assertIn("$HOME/.npm-global/bin", remote_cmd)

        # Lease must be released after exec finishes, AND VM stays running (not deallocated!).
        leases = json.loads(self._run_at("2026-12-07T00:01:00Z", ["lease", "list", "--json"]).stdout)["leases"]
        self.assertEqual(leases, [])
        status = json.loads(self._run_at("2026-12-07T00:01:00Z", ["status", "--json"]).stdout)
        self.assertEqual(status["power_state"], "running")

    def test_exec_propagates_remote_exit_releases_lease_and_respects_budget_floor(self):
        # Remote failure (exit 2) must still propagate exit 2 AND release the lease.
        res = self._run_at(
            "2026-12-07T00:00:00Z",
            ["exec", "--repo", self.repo_a, "--", "python3", "fail.py"],
            extra={"FAKESSH_EXIT": "2"},
        )
        self.assertEqual(res.returncode, 2)
        leases = json.loads(self._run_at("2026-12-07T00:01:00Z", ["lease", "list", "--json"]).stdout)["leases"]
        self.assertEqual(leases, [])

        # Deallocate and set budget below $5 floor -> exec must fail BEFORE calling az vm start or ssh.
        self._run_at("2026-12-07T00:02:00Z", ["down", "--json"])
        self._run_at("2026-12-07T00:03:00Z", ["budget", "set", "--remaining", "3.00", "--json"])
        before_ssh = len(read_jsonl(self.env["FAKESSH_LOG"]))
        blocked = self._run_at("2026-12-07T00:04:00Z", ["exec", "--repo", self.repo_a, "--", "echo", "hi"])
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("--force", blocked.stderr)
        self.assertEqual(len(read_jsonl(self.env["FAKESSH_LOG"])), before_ssh)


if __name__ == "__main__":
    unittest.main()
