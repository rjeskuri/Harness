"""Tests for timing-balanced class/chunk test sharding in scripts/run_suite.py and .github/workflows/ci.yml (#802)."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parents[2]
RUN_SUITE = REPO / "scripts" / "run_suite.py"
WEIGHTS_FILE = REPO / "scripts" / "suite_weights.json"
CI_YML = REPO / ".github" / "workflows" / "ci.yml"


def load_run_suite():
    spec = importlib.util.spec_from_file_location("run_suite_mod", str(RUN_SUITE))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSuiteSharding(unittest.TestCase):
    def test_shards_form_exact_disjoint_partition_of_all_classes(self):
        rs = load_run_suite()
        weights = rs.load_weights()
        all_targets = rs.discover_targets([], weights=weights, split_classes=True)
        self.assertGreater(len(all_targets), 160, "expected discovered targets across all test modules")

        seen = []
        for k in range(1, 9):
            shard = rs.select_shard(all_targets, k, 8, weights)
            self.assertTrue(shard, f"shard {k}/8 must not be empty")
            seen.extend(shard)

        # Disjoint and exhaustive union across all 8 shards.
        self.assertEqual(len(seen), len(set(seen)), "duplicate target assigned to multiple shards")
        self.assertEqual(set(seen), set(all_targets), "union of shards does not match full target list")

        # Verify every single test_*.py module is represented in all_targets.
        on_disk = {p.stem for p in TESTS.glob("test_*.py")}
        covered_mods = {t.split(".", 1)[0] for t in all_targets}
        self.assertEqual(covered_mods, on_disk)

        # Verify actual unittest test count of split targets equals unsplit module on representative heavy modules.
        for mod_name in ("test_work_dispatch", "test_red", "test_scaffold"):
            mod_targets = [t for t in all_targets if t == mod_name or t.startswith(mod_name + ".")]
            self.assertGreater(len(mod_targets), 1, f"expected {mod_name} to split into multiple targets")
            full_suite = unittest.defaultTestLoader.loadTestsFromName(mod_name)
            split_count = sum(rs.load_target_suite(t).countTestCases() for t in mod_targets)
            self.assertEqual(split_count, full_suite.countTestCases(), f"test count mismatch for {mod_name}")

    def test_heavy_modules_split_across_multiple_shards(self):
        rs = load_run_suite()
        weights = rs.load_weights()
        self.assertTrue(WEIGHTS_FILE.is_file(), f"missing {WEIGHTS_FILE}")
        all_targets = rs.discover_targets([], weights=weights, split_classes=True)
        shard_of = {}
        for k in range(1, 9):
            for t in rs.select_shard(all_targets, k, 8, weights):
                shard_of[t] = k

        for mod_name in ("test_work_dispatch", "test_red", "test_work_dispatch_only", "test_scaffold"):
            mod_shards = {shard_of[t] for t in shard_of if t == mod_name or t.startswith(mod_name + ".")}
            self.assertGreaterEqual(
                len(mod_shards), 2, f"expected {mod_name} to span >= 2 shards, got {mod_shards}"
            )

    def test_invalid_shard_spec_exits_nonzero(self):
        for bad in ("0/4", "5/4", "1/0", "abc", "1/2/3"):
            with self.subTest(bad=bad):
                res = subprocess.run(
                    [sys.executable, str(RUN_SUITE), "--shard", bad, "--list-targets"],
                    cwd=str(REPO), capture_output=True, text=True, timeout=15, check=False,
                )
                self.assertNotEqual(res.returncode, 0, f"expected failure for --shard {bad}")

    def test_ci_workflow_runs_sharded_matrix_and_preserves_verify_job(self):
        text = CI_YML.read_text(encoding="utf-8")
        self.assertIn("--shard", text)
        self.assertIn("matrix:", text)
        self.assertIn("scripts/smoke.sh", text)
        self.assertIn("\n  verify:\n", text)
        self.assertIn("needs:", text)


if __name__ == "__main__":
    unittest.main()
