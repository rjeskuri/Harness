"""Tests for the in-process CLI execution driver (`inproc_runner.py`) for harness-work and harness-pr (#803)."""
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
BIN = PLUGIN / "bin"
LIB = PLUGIN / "lib"

sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(LIB))


class TestInprocCliRunner(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-inproc-cli-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()

    def _base_env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def test_inproc_work_and_pr_match_subprocess_output_and_exit(self):
        import inproc_runner

        work_bin = str(BIN / "harness-work")
        pr_bin = str(BIN / "harness-pr")
        env = self._base_env()

        cases = (
            (work_bin, ("budget", "status", "--json")),
            (work_bin, ("start", "notanumber")),
            (pr_bin, ("--help",)),
            (pr_bin, ("checks", "notanumber")),
        )
        for tool, args in cases:
            with self.subTest(tool=Path(tool).name, args=args):
                sub = subprocess.run(
                    [sys.executable, tool, *args],
                    cwd=str(self.tmp),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                fast = inproc_runner.run_cli(tool, args=args, cwd=str(self.tmp), env=env)
                self.assertEqual(fast.returncode, sub.returncode, (fast.stdout, fast.stderr, sub.stdout, sub.stderr))
                self.assertEqual(fast.stdout, sub.stdout)
                self.assertEqual(fast.stderr, sub.stderr)

    def test_inproc_restores_env_cwd_argv_and_state_on_error(self):
        import inproc_runner
        from harness_lib import pr_core, work_core

        before_cwd = os.getcwd()
        before_argv = list(sys.argv)
        before_env = dict(os.environ)

        env = dict(self._base_env(), INPROC_MARKER="transient-803")
        res = inproc_runner.run_cli(str(BIN / "harness-work"), args=("start", "notanumber"), cwd=str(self.tmp), env=env)
        self.assertNotEqual(res.returncode, 0)

        self.assertEqual(os.getcwd(), before_cwd)
        self.assertEqual(sys.argv, before_argv)
        self.assertNotIn("INPROC_MARKER", os.environ)
        self.assertEqual(dict(os.environ), before_env)
        self.assertIsNone(work_core._WORK_STATE.get())
        self.assertIsNone(work_core._WORK_HOST.get())
        self.assertIsNone(pr_core._PR_HOST.get())

    def test_inproc_falls_back_for_custom_wrapper_or_sitecustomize(self):
        import inproc_runner

        work_bin = str(BIN / "harness-work")
        pr_bin = str(BIN / "harness-pr")
        clean_env = self._base_env()

        self.assertTrue(inproc_runner.can_run_inproc(work_bin, ("dispatch", "--dry-run"), clean_env))
        self.assertTrue(inproc_runner.can_run_inproc(pr_bin, ("checks", "12", "--json"), clean_env))

        # Must decline for custom wrapper paths, sitecustomize/PYTHONPATH, escape hatch, or process-level modes.
        self.assertFalse(inproc_runner.can_run_inproc(str(self.tmp / "custom-harness-work"), ("runs",), clean_env))
        self.assertFalse(inproc_runner.can_run_inproc(work_bin, ("runs",), dict(clean_env, PYTHONPATH="/tmp/clock")))
        self.assertFalse(inproc_runner.can_run_inproc(work_bin, ("runs",), dict(clean_env, HARNESS_TEST_SUBPROCESS="1")))
        self.assertFalse(inproc_runner.can_run_inproc(pr_bin, ("land", "12"), dict(clean_env, SMOKE_KILL="1")))
        self.assertFalse(inproc_runner.can_run_inproc(pr_bin, ("land", "12"), dict(clean_env, LIVEGH_SCENARIO="/tmp/x")))
        self.assertFalse(inproc_runner.can_run_inproc(work_bin, ("cloud", "12"), clean_env))
        self.assertFalse(inproc_runner.can_run_inproc(work_bin, ("role", "start", "coder"), clean_env))
        self.assertFalse(inproc_runner.can_run_inproc(work_bin, ("dispatch", "--api"), clean_env))


if __name__ == "__main__":
    unittest.main()
