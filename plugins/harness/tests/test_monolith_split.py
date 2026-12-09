"""Contract tests for monolith decomposition (`harness-work`, `harness-pr`, `docs/design.md`) and wave overlap (#787)."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
REPO = PLUGIN.parent.parent
LIB = PLUGIN / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))


class MonolithSplitTests(unittest.TestCase):
    def test_bin_work_and_pr_are_thin_entrypoints(self) -> None:
        for name in ("harness-work", "harness-pr"):
            path = PLUGIN / "bin" / name
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(
                len(lines),
                150,
                f"plugins/harness/bin/{name} has {len(lines)} lines; expected thin entrypoint <= 150 lines",
            )
            proc = subprocess.run(
                [sys.executable, str(path), "--help"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("usage:", proc.stdout)

    def test_design_md_links_modular_contract_files(self) -> None:
        contracts_dir = REPO / "docs" / "contracts"
        self.assertTrue(contracts_dir.is_dir(), "expected docs/contracts/ directory")
        design = (REPO / "docs" / "design.md").read_text(encoding="utf-8")
        expected = (
            "bin-tools.md",
            "settings.md",
            "skills-and-agents.md",
            "openai-consultations.md",
            "templates-and-ops.md",
        )
        for fname in expected:
            target = contracts_dir / fname
            self.assertTrue(target.is_file(), f"missing contract doc {target}")
            self.assertGreater(len(target.read_text(encoding="utf-8").strip()), 100)
            self.assertIn(f"contracts/{fname}", design, f"docs/design.md must link contracts/{fname}")

    def test_waves_predict_and_partition_overlapping_tickets(self) -> None:
        from harness_lib import waves

        t1 = {"number": 101, "body": "Update `plugins/harness/bin/harness-work` and `docs/design.md`."}
        t2 = {"number": 102, "body": "Update `plugins/harness/bin/harness-pr`."}
        t3 = {"number": 103, "body": "Refactor `plugins/harness/bin/harness-work` flags."}
        t4 = {"number": 104, "body": "No explicit paths listed."}

        self.assertEqual(
            waves.predict_touched_paths(t1["body"]),
            {"plugins/harness/bin/harness-work", "docs/design.md"},
        )
        grouped = waves.partition_overlap_waves([t1, t2, t3, t4])
        self.assertEqual(len(grouped), 2, grouped)
        self.assertEqual([x["number"] for x in grouped[0]], [101, 102, 104])
        self.assertEqual([x["number"] for x in grouped[1]], [103])


if __name__ == "__main__":
    unittest.main()
