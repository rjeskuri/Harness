"""Tests for automatic cross-CLI quota failover, active-plugin atomic snapshot, and narrowed boundary digest (#786)."""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
LIB = PLUGIN / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))


class ProviderFailoverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="harness-failover-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.budgets = self.tmp / "budgets"
        self.budgets.mkdir()

    def test_failover_records_hold_and_selects_next_ready_provider(self) -> None:
        from harness_lib import provider_failover

        now = dt.datetime(2026, 12, 9, 12, 0, 0, tzinfo=dt.timezone.utc)
        readiness = {
            "claude": {"ready": False, "reason": "exhausted", "consent": True, "availability": True},
            "gemini": {"ready": True, "reason": "Gemini is ready", "consent": True, "availability": True},
            "codex": {"ready": True, "reason": "Codex is ready", "consent": True, "availability": True},
        }
        decision = provider_failover.failover_on_usage_limit(
            "claude",
            purpose="writer",
            reason="subscription usage_limit_reached",
            budgets_dir=self.budgets,
            status_fn=lambda p, _purpose, _hold: readiness[p],
            clock=now,
            hold_hours=5.0,
        )
        self.assertEqual(decision["action"], "failover")
        self.assertEqual(decision["from_provider"], "claude")
        self.assertEqual(decision["to_provider"], "gemini")
        self.assertEqual(decision["recorded_hold"]["budget"], "subscription")
        # Hold file persisted in budgets/subscription.json
        hold_file = self.budgets / "subscription.json"
        self.assertTrue(hold_file.is_file())
        saved = json.loads(hold_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["reason"], "subscription usage_limit_reached")
        self.assertEqual(saved["exhausted_until"], "2026-12-09T17:00:00Z")

    def test_failover_respects_consent_and_parks_when_all_exhausted(self) -> None:
        from harness_lib import provider_failover

        now = dt.datetime(2026, 12, 9, 12, 0, 0, tzinfo=dt.timezone.utc)
        readiness = {
            "claude": {"ready": False, "reason": "exhausted", "consent": True},
            "gemini": {"ready": False, "reason": "HARNESS_GEMINI_DATA not allowed", "consent": False},
            "codex": {"ready": False, "reason": "codex budget exhausted", "consent": True},
        }
        decision = provider_failover.failover_on_usage_limit(
            "claude",
            purpose="writer",
            reason="subscription limit",
            budgets_dir=self.budgets,
            status_fn=lambda p, _purpose, _hold: readiness[p],
            clock=now,
        )
        self.assertEqual(decision["action"], "park")
        self.assertIsNone(decision["to_provider"])
        self.assertIn("gemini", decision["skipped"])
        self.assertIn("codex", decision["skipped"])

    def test_loop_runner_fails_over_on_usage_limit_without_parking(self) -> None:
        from harness_lib import loop_runner
        from test_loop_runner import FakeLoopDeps

        class FailoverDeps(FakeLoopDeps):
            def __init__(self, tmp: Path):
                super().__init__(tmp)
                self.active_driver = "claude"
                self.failover_calls: list[tuple] = []

            def failover_provider(self, current_driver: str, stage: str, reason: str = "") -> dict:
                self.failover_calls.append((current_driver, stage, reason))
                if current_driver == "claude":
                    self.active_driver = "gemini"
                    return {"action": "failover", "from_provider": "claude", "to_provider": "gemini"}
                return {"action": "park", "from_provider": current_driver, "to_provider": None}

        deps = FailoverDeps(self.tmp)
        deps.scripted_role["coder:code"] = [
            {"outcome": "usage-limit", "output": "subscription usage_limit_reached"},
            {"outcome": "ok", "output": "Implemented on failover provider."},
        ]
        state_dir = self.tmp / "state"
        state_dir.mkdir()
        res = loop_runner.run_ticket_loop(deps.ticket, deps=deps, state_dir=str(state_dir), driver="claude")
        self.assertEqual(res["outcome"], "landed")
        self.assertEqual(len(deps.failover_calls), 1)
        self.assertEqual(deps.failover_calls[0][0], "claude")
        self.assertFalse(any(c[0] == "park" for c in deps.calls))


class ActivePluginSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="harness-active-plugin-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def _make_checkout(self) -> Path:
        checkout = self.tmp / "checkout"
        plugin = checkout / "plugins" / "harness"
        (plugin / "hooks").mkdir(parents=True)
        (plugin / "bin").mkdir(parents=True)
        (plugin / "lib" / "harness_lib").mkdir(parents=True)
        (plugin / "hooks" / "gemini_pretool.py").write_text("# v1 hook\n", encoding="utf-8")
        (plugin / "bin" / "harness-work").write_text("#!/usr/bin/env python3\n# v1\n", encoding="utf-8")
        (plugin / "lib" / "harness_lib" / "gemini_role.py").write_text("# v1 role\n", encoding="utf-8")
        (plugin / "lib" / "harness_lib" / "gemini_readiness.py").write_text("# v1 readiness\n", encoding="utf-8")
        (plugin / "lib" / "harness_lib" / "providers.py").write_text("# v1 providers\n", encoding="utf-8")
        return checkout

    def test_atomic_snapshot_isolates_live_files_from_checkout_edits(self) -> None:
        from harness_lib import active_plugin

        checkout = self. _make_checkout()
        harness_root = self.tmp / "harness_home"
        snap = active_plugin.publish_snapshot(checkout, harness_root=harness_root, commit_sha="abc123456789")
        link = harness_root / "active-plugin"
        self.assertTrue(link.is_symlink())
        self.assertTrue((link / "hooks" / "gemini_pretool.py").is_file())
        self.assertEqual((link / "hooks" / "gemini_pretool.py").read_text(encoding="utf-8"), "# v1 hook\n")

        # Mutating the checkout (e.g., switching to a t/* branch) MUST NOT mutate active-plugin!
        (checkout / "plugins" / "harness" / "hooks" / "gemini_pretool.py").write_text("# branch edit\n", encoding="utf-8")
        self.assertEqual((link / "hooks" / "gemini_pretool.py").read_text(encoding="utf-8"), "# v1 hook\n")

        # Publishing a new snapshot atomically swaps active-plugin and prunes beyond KEEP_RELEASES.
        for idx in range(7):
            active_plugin.publish_snapshot(checkout, harness_root=harness_root, commit_sha=f"sha{idx:08d}")
        self.assertEqual((link / "hooks" / "gemini_pretool.py").read_text(encoding="utf-8"), "# branch edit\n")
        releases = [p for p in (harness_root / "releases").iterdir() if p.is_dir()]
        self.assertLessEqual(len(releases), active_plugin.KEEP_RELEASES)
        self.assertTrue(Path(snap["active_link"]).is_symlink())

    def test_narrowed_boundary_digest_ignores_non_boundary_helpers(self) -> None:
        from harness_lib import gemini_readiness

        checkout = self._make_checkout()
        plugin = checkout / "plugins" / "harness"
        before = gemini_readiness.boundary_digest(plugin)
        self.assertIsNotNone(before)

        # Editing non-boundary helper providers.py MUST NOT invalidate boundary_sha256!
        (plugin / "lib" / "harness_lib" / "providers.py").write_text("# non-boundary edit\n", encoding="utf-8")
        after_helper = gemini_readiness.boundary_digest(plugin)
        self.assertEqual(after_helper, before)

        # Editing security-boundary gemini_pretool.py or gemini_role.py MUST invalidate boundary_sha256!
        (plugin / "hooks" / "gemini_pretool.py").write_text("# boundary hook changed\n", encoding="utf-8")
        after_hook = gemini_readiness.boundary_digest(plugin)
        self.assertNotEqual(after_hook, before)

        (plugin / "hooks" / "gemini_pretool.py").write_text("# v1 hook\n", encoding="utf-8")
        (plugin / "lib" / "harness_lib" / "gemini_role.py").write_text("# boundary role changed\n", encoding="utf-8")
        after_role = gemini_readiness.boundary_digest(plugin)
        self.assertNotEqual(after_role, before)


if __name__ == "__main__":
    unittest.main()
