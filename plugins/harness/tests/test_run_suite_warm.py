"""Tests for warm persistent multi-worker execution in scripts/run_suite.py (#789)."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
RUN_SUITE = os.path.join(REPO_ROOT, "scripts", "run_suite.py")


class WarmRunSuiteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="harness-warm-suite-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fake_root = self.tmp / "repo"
        self.tests_dir = self.fake_root / "plugins" / "harness" / "tests"
        self.scripts_dir = self.fake_root / "scripts"
        self.tests_dir.mkdir(parents=True)
        self.scripts_dir.mkdir(parents=True)
        shutil.copy2(RUN_SUITE, self.scripts_dir / "run_suite.py")

    def test_warm_workers_reuse_processes_across_modules_and_write_no_repo_pycache(self) -> None:
        """With -j 2 across 6 test modules, warm workers reuse <= 2 worker PIDs instead of spawning 6 processes,
        and leave zero __pycache__ folders inside the repository tree."""
        pid_log = self.tmp / "pids.jsonl"
        for i in range(6):
            (self.tests_dir / f"test_mod_{i}.py").write_text(
                "import json, os, unittest\n"
                f"LOG = {str(pid_log)!r}\n"
                f"class Mod{i}Test(unittest.TestCase):\n"
                "    def test_record_pid(self):\n"
                "        with open(LOG, 'a', encoding='utf-8') as fh:\n"
                f"            fh.write(json.dumps({{'mod': {i}, 'pid': os.getpid()}}) + '\\n')\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )

        p = subprocess.run(
            [sys.executable, str(self.scripts_dir / "run_suite.py"), "-j", "2"],
            cwd=str(self.fake_root),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("Ran 6 tests in", p.stdout)
        self.assertIn("OK", p.stdout)

        rows = [json.loads(line) for line in pid_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(rows), 6)
        distinct_pids = {row["pid"] for row in rows}
        self.assertLessEqual(
            len(distinct_pids), 2,
            f"Expected warm worker reuse (<=2 PIDs for -j 2), got {len(distinct_pids)} PIDs: {distinct_pids}",
        )
        pycaches = list(self.fake_root.rglob("__pycache__"))
        self.assertEqual(pycaches, [], f"run_suite left __pycache__ inside repo: {pycaches}")

    def test_failing_and_crashing_modules_report_failures_and_recover_worker_pool(self) -> None:
        """A failing assertion or a module crashing its worker via os._exit(2) fails the suite while still
        completing the remaining modules on a respawned worker."""
        (self.tests_dir / "test_a_crash.py").write_text(
            "import os, unittest\n"
            "class CrashTest(unittest.TestCase):\n"
            "    def test_die(self):\n"
            "        os._exit(2)\n",
            encoding="utf-8",
        )
        (self.tests_dir / "test_b_fail.py").write_text(
            "import unittest\n"
            "class FailTest(unittest.TestCase):\n"
            "    def test_bad(self):\n"
            "        self.assertEqual(1, 2)\n",
            encoding="utf-8",
        )
        (self.tests_dir / "test_c_pass.py").write_text(
            "import unittest\n"
            "class PassTest(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertEqual(2 + 2, 4)\n",
            encoding="utf-8",
        )
        p = subprocess.run(
            [sys.executable, str(self.scripts_dir / "run_suite.py"), "-j", "1"],
            cwd=str(self.fake_root),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("test_a_crash", p.stdout)
        self.assertIn("test_b_fail", p.stdout)
        self.assertIn("test_c_pass", p.stdout)
        self.assertIn("FAILED", p.stdout)

    def test_a_stopped_run_ends_at_once_and_leaves_no_worker(self) -> None:
        """Stopped while both workers are inside a module and two more modules wait: the runner exits long before a
        module would end, starts none of the waiting ones, and its workers are gone with it."""
        pids = self.tmp / "pids"
        for i in range(4):
            (self.tests_dir / f"test_slow_{i}.py").write_text(
                "import os, time, unittest\n"
                f"class Slow{i}Test(unittest.TestCase):\n"
                "    def test_wait(self):\n"
                f"        with open({str(pids)!r}, 'a', encoding='utf-8') as fh:\n"
                "            fh.write(f'{os.getpid()}\\n')\n"
                "        time.sleep(60)\n",
                encoding="utf-8",
            )

        def workers() -> list[int]:
            return [int(pid) for pid in pids.read_text(encoding="utf-8").split()] if pids.exists() else []

        def alive(pid: int) -> bool:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            return True

        def wait_until(condition, seconds: float) -> bool:
            deadline = time.monotonic() + seconds
            while not condition() and time.monotonic() < deadline:
                time.sleep(0.05)
            return condition()

        for stop in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(stop.name):
                pids.write_text("", encoding="utf-8")
                runner = subprocess.Popen(
                    [sys.executable, str(self.scripts_dir / "run_suite.py"), "-j", "2"],
                    cwd=str(self.fake_root),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                try:
                    self.assertTrue(wait_until(lambda: len(workers()) == 2, 30), "the workers never started")
                    runner.send_signal(stop)
                    wait_until(lambda: runner.poll() is not None, 20)
                    self.assertEqual(runner.poll(), 128 + stop, "None: still running 20 s after the signal")
                    self.assertTrue(wait_until(lambda: not any(map(alive, workers())), 20), "a worker outlived its runner")
                    self.assertEqual(len(workers()), 2, "a waiting module was started after the signal")
                finally:
                    runner.kill()
                    runner.wait()
                    for pid in filter(alive, workers()):
                        os.kill(pid, signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
