"""Offline tests for compute credit spend ledger, $20 warning, $5 start floor and standup/digest visibility (#710)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

from compute_support import (  # noqa: E402
    DIGEST,
    STANDUP,
    make_env,
    read_jsonl,
    run_compute,
)


class TestComputeBudget(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="harness-compute-budget-")
        self.addCleanup(self.tmp.cleanup)
        self.env = make_env(self.tmp.name)

    def _run_at(self, when: str, args: list[str], extra: dict | None = None):
        env = dict(self.env, HARNESS_NOW=when)
        if extra:
            env.update(extra)
        return run_compute(args, env)

    def test_spend_accumulates_across_sessions_and_live_uptime(self):
        # Start with $180 credit at 00:00Z, run 10h, deallocate at 10:00Z.
        r1 = self._run_at("2026-12-07T00:00:00Z", ["up", "--json"])
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = self._run_at("2026-12-07T10:00:00Z", ["down", "--json"])
        self.assertEqual(r2.returncode, 0, r2.stderr)

        # Restart at 12:00Z and inspect live budget at 22:00Z (another 10h live = 20h total at $0.29/hr = $5.80 + disk).
        r3 = self._run_at("2026-12-07T12:00:00Z", ["up", "--json"])
        self.assertEqual(r3.returncode, 0, r3.stderr)
        b = self._run_at("2026-12-07T22:00:00Z", ["budget", "--json"])
        self.assertEqual(b.returncode, 0, b.stderr)
        data = json.loads(b.stdout)
        self.assertEqual(data["status"], "ok")
        self.assertAlmostEqual(data["credit_usd"], 180.0, places=2)
        # 20 hours of Standard_E4as_v5 ($0.29/hr = $5.80) + 22 hours of 128 GB StandardSSD_LRS (~$0.33).
        self.assertGreater(data["spent_usd"], 5.8)
        self.assertLess(data["spent_usd"], 6.6)
        self.assertAlmostEqual(data["remaining_usd"], data["credit_usd"] - data["spent_usd"], places=2)
        self.assertGreater(data["burn_rate_usd_hr"], 0.28)

    def test_warn_at_20_dedupes_notification_and_blocks_start_at_5_unless_force(self):
        # Reconcile remaining credit to $20.50 (above $20 warn).
        s1 = self._run_at("2026-12-07T00:00:00Z", ["budget", "set", "--remaining", "20.50", "--json"])
        self.assertEqual(s1.returncode, 0, s1.stderr)
        self.assertEqual(read_jsonl(self.env["FAKENOTIFY_LOG"]), [])

        # Start VM -> running 2 hours burns ~$0.58 -> remaining ~$19.92 (<= $20 warn).
        up = self._run_at("2026-12-07T00:00:00Z", ["up", "--json"])
        self.assertEqual(up.returncode, 0, up.stderr)

        chk1 = self._run_at("2026-12-07T02:00:00Z", ["budget", "check", "--json"])
        self.assertEqual(chk1.returncode, 0, chk1.stderr)
        d1 = json.loads(chk1.stdout)
        self.assertEqual(d1["status"], "warn")
        self.assertLessEqual(d1["remaining_usd"], 20.0)
        self.assertTrue(d1["notified"])
        notes1 = read_jsonl(self.env["FAKENOTIFY_LOG"])
        self.assertEqual(len(notes1), 1)

        # Second check at 02:05Z does NOT spam a duplicate notification.
        chk2 = self._run_at("2026-12-07T02:05:00Z", ["budget", "check", "--json"])
        self.assertEqual(chk2.returncode, 0, chk2.stderr)
        d2 = json.loads(chk2.stdout)
        self.assertEqual(d2["status"], "warn")
        self.assertFalse(d2["notified"])
        self.assertEqual(len(read_jsonl(self.env["FAKENOTIFY_LOG"])), 1)

        # Deallocate and drop reconciled remaining to $4.50 (<= $5 hard floor).
        self._run_at("2026-12-07T02:10:00Z", ["down", "--json"])
        s2 = self._run_at("2026-12-07T02:11:00Z", ["budget", "set", "--remaining", "4.50", "--json"])
        self.assertEqual(s2.returncode, 0, s2.stderr)

        # `up` must be refused without touching `az vm start`, and trigger a floor notification.
        before_az = len(read_jsonl(self.env["FAKEAZ_LOG"]))
        blocked = self._run_at("2026-12-07T02:12:00Z", ["up", "--json"])
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("--force", blocked.stderr)
        after_calls = read_jsonl(self.env["FAKEAZ_LOG"])[before_az:]
        self.assertFalse(any(c["argv"][:2] in (["vm", "start"], ["vm", "create"]) for c in after_calls))

        # `up --force` overrides the $5 floor and starts the VM with a warning.
        forced = self._run_at("2026-12-07T02:13:00Z", ["up", "--force", "--json"])
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertEqual(json.loads(forced.stdout)["action"], "started")
        self.assertIn("warning", forced.stderr.lower())

        # Reconciling upward to $100 resets warning state so a later drop to <=$20 notifies again.
        self._run_at("2026-12-07T02:14:00Z", ["down", "--json"])
        self._run_at("2026-12-07T02:15:00Z", ["budget", "set", "--remaining", "100.00", "--json"])
        self._run_at("2026-12-07T02:16:00Z", ["budget", "set", "--remaining", "18.00", "--json"])
        before_notes = len(read_jsonl(self.env["FAKENOTIFY_LOG"]))
        chk3 = self._run_at("2026-12-07T02:17:00Z", ["budget", "check", "--json"])
        self.assertEqual(chk3.returncode, 0, chk3.stderr)
        self.assertTrue(json.loads(chk3.stdout)["notified"])
        self.assertEqual(len(read_jsonl(self.env["FAKENOTIFY_LOG"])), before_notes + 1)

    def test_standup_and_digest_surface_compute_locally_without_az_calls(self):
        # Write a fake claude that answers empty fleet so standup doesn't hit real claude.
        fakebin = os.path.dirname(self.env["HARNESS_AZ"])
        fake_claude = os.path.join(fakebin, "claude")
        with open(fake_claude, "w", encoding="utf-8") as fh:
            fh.write(f"#!{sys.executable}\nprint('[]')\n")
        os.chmod(fake_claude, 0o700)

        # Before compute is initialized, standup mentions no Compute section.
        st0 = subprocess.run([sys.executable, STANDUP], env=self.env, capture_output=True, text=True, check=False)
        self.assertEqual(st0.returncode, 0, st0.stderr)
        self.assertNotIn("## Compute", st0.stdout)

        # Initialize compute at $15 remaining (warn) and start VM.
        self._run_at("2026-12-07T00:00:00Z", ["budget", "set", "--remaining", "15.00", "--json"])
        self._run_at("2026-12-07T00:00:00Z", ["up", "--json"])

        before_az = len(read_jsonl(self.env["FAKEAZ_LOG"]))
        env_now = dict(self.env, HARNESS_NOW="2026-12-07T01:00:00Z")
        st1 = subprocess.run([sys.executable, STANDUP], env=env_now, capture_output=True, text=True, check=False)
        self.assertEqual(st1.returncode, 0, st1.stderr)
        self.assertIn("## Compute", st1.stdout)
        self.assertIn("warn", st1.stdout.lower())

        dg1 = subprocess.run([sys.executable, DIGEST], env=env_now, capture_output=True, text=True, check=False)
        self.assertEqual(dg1.returncode, 0, dg1.stderr)
        self.assertIn("## Compute", dg1.stdout)
        # Neither standup nor digest may invoke `az`.
        self.assertEqual(len(read_jsonl(self.env["FAKEAZ_LOG"])), before_az)


if __name__ == "__main__":
    unittest.main()
