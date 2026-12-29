"""Tests for warm persistent multi-worker execution in scripts/run_suite.py (#789)."""
from __future__ import annotations

import contextlib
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

    def write_module(self, name: str, body: str, padding: int = 0) -> None:
        """A module with one test, which notes its worker's process and then runs `body`. The largest file runs first."""
        (self.tests_dir / f"test_{name}.py").write_text(
            "import os, signal, time, unittest\n"
            f"class {name.title()}Test(unittest.TestCase):\n"
            "    def test_it(self):\n"
            f"        with open({str(self.tmp / 'pids')!r}, 'a', encoding='utf-8') as fh:\n"
            "            fh.write(f'{os.getpid()}\\n')\n"
            f"        {body}\n" + "#" * padding + "\n",
            encoding="utf-8",
        )

    def assert_stops(self, signals) -> None:
        """Two workers are inside a module and more modules wait. After `signals`, half a second apart, the runner exits
        long before a module would end, no waiting module has started, and no worker is left."""
        pids = self.tmp / "pids"
        pids.write_text("", encoding="utf-8")

        def workers() -> list[int]:
            return [int(pid) for pid in pids.read_text(encoding="utf-8").split()]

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

        runner = subprocess.Popen(
            [sys.executable, str(self.scripts_dir / "run_suite.py"), "-j", "2"],
            cwd=str(self.fake_root),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            self.assertTrue(wait_until(lambda: len(workers()) == 2, 30), "the workers never started")
            for i, sig in enumerate(signals):
                if i:
                    time.sleep(0.5)
                runner.send_signal(sig)
            wait_until(lambda: runner.poll() is not None, 20)
            expected = -signal.SIGKILL if signals[0] == signal.SIGKILL else 128 + signals[0]
            self.assertEqual(runner.poll(), expected, "None: still running 20 s after the signal")
            self.assertTrue(wait_until(lambda: not any(map(alive, workers())), 20), "a worker outlived its runner")
            self.assertEqual(len(workers()), 2, "a waiting module was started after the signal")
        finally:
            runner.kill()
            runner.wait()
            for pid in filter(alive, workers()):
                os.kill(pid, signal.SIGKILL)

    def test_a_stopped_run_ends_at_once_and_leaves_no_worker(self) -> None:
        for name in ("one", "two", "three", "four"):
            self.write_module(name, "time.sleep(60)")
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGKILL):  # SIGKILL: no clean-up of its own
            with self.subTest(sig.name):
                self.assert_stops([sig])

    def test_a_worker_that_ignores_the_signal_ends_too_and_lets_no_module_start(self) -> None:
        """The first worker has to be killed. Meanwhile the second one's module, which ends once the first has got the
        signal, would make room for another module, the signal comes once more, as when Ctrl-C is pressed twice, or the
        runner is gone without a word."""
        go = self.tmp / "go"
        deaf = f"signal.signal(signal.SIGTERM, lambda *_: open({str(go)!r}, 'w').close()); time.sleep(60)"
        self.write_module("deaf", deaf, padding=4000)
        self.write_module("short", f"for _ in range(1200): os.path.exists({str(go)!r}) or time.sleep(0.05)", padding=2000)
        self.write_module("waiting", "time.sleep(60)")
        for signals in ([signal.SIGTERM], [signal.SIGINT, signal.SIGINT], [signal.SIGKILL]):
            with self.subTest([sig.name for sig in signals]):
                go.unlink(missing_ok=True)
                self.assert_stops(signals)

    def test_a_worker_whose_runner_was_killed_before_it_looked_ends_too(self) -> None:
        """The runner puts the first module into the pipe of a worker that is still starting."""
        self.write_module("long", "time.sleep(60)")
        runner = subprocess.Popen([sys.executable, "-c", ""])
        runner.wait()
        worker = subprocess.Popen(
            [sys.executable, str(self.scripts_dir / "run_suite.py"), "--worker", str(self.tmp / "pycache"), str(runner.pid)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        try:
            worker.stdin.write(json.dumps({"module": "test_long"}) + "\n")
            worker.stdin.flush()
            with contextlib.suppress(subprocess.TimeoutExpired):
                worker.wait(timeout=20)
            self.assertEqual(worker.poll(), -signal.SIGTERM, "None: still running 20 s after its start")
        finally:
            worker.kill()
            worker.wait()
            worker.stdin.close()


if __name__ == "__main__":
    unittest.main()
