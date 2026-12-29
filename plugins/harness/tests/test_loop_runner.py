"""Tests of the harness-work commands in front of `harness_lib/loop_runner.py`: `advance` stays, `run` is gone (#849)."""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WORK_BIN = Path(__file__).resolve().parent.parent / "bin" / "harness-work"


class LoopRunnerCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="harness-loop-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()

    def _work(self, *args: str) -> subprocess.CompletedProcess:
        """harness-work in an empty folder with an empty home and no gh, so no command can reach a real ticket."""
        env = {"HOME": str(self.tmp), "PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1", "COLUMNS": "100"}
        return subprocess.run([sys.executable, str(WORK_BIN), *args], cwd=str(self.tmp), env=env,
                              capture_output=True, text=True, timeout=30)

    def test_run_is_no_longer_a_command(self) -> None:
        refused = self._work("run", "7")
        # Every harness tool turns an argparse error into one line and exit 1 (harness_lib/cli.py, Parser.error).
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertEqual(refused.stdout, "")
        self.assertIn("invalid choice: 'run'", refused.stderr)
        valid = set(re.findall(r"[a-z-]+", refused.stderr.split("choose from", 1)[-1]))
        self.assertLessEqual({"advance", "dispatch", "runs"}, valid)
        self.assertNotIn("run", valid)

    def test_help_lists_advance_and_not_run(self) -> None:
        shown = self._work("--help")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        usage = set(re.search(r"\{([^}]*)\}", shown.stdout).group(1).split(","))
        described = set(re.findall(r"^    ([a-z][a-z-]*)", shown.stdout, re.M))
        for where, commands in (("usage", usage), ("descriptions", described)):
            with self.subTest(where=where):
                self.assertLessEqual({"advance", "dispatch", "runs"}, commands)
                self.assertNotIn("run", commands)

    def test_harness_work_advance_cli_help(self) -> None:
        p = self._work("advance", "--help")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("usage:", p.stdout)


if __name__ == "__main__":
    unittest.main()
