"""Tests for lazy CoW/template git fixtures and sub-second poll defaults (#785)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import work_support as ws  # noqa: E402


def setUpModule():
    ws.setUpModule()


def tearDownModule():
    ws.tearDownModule()


class LazyFixtureTests(ws.WorkTest):
    def test_setup_spawns_zero_git_subprocesses_until_repo_accessed(self):
        """Cache-only WorkTest methods pay 0ms of git setup; accessing self.repo materializes a working clone."""
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("git spawned in setUp!")) as m_run:
            fresh = LazyFixtureTests("test_setup_spawns_zero_git_subprocesses_until_repo_accessed")
            fresh.setUp()
            try:
                self.assertFalse(fresh._repos_materialized)
                self.assertEqual(len(fresh.key), 12)
                self.assertEqual(m_run.call_count, 0)
            finally:
                fresh.doCleanups()

        # Accessing self.repo materializes both repo and origin with maintenance disabled.
        repo_path = self.repo
        self.assertTrue(self._repos_materialized)
        self.assertTrue(os.path.isdir(os.path.join(repo_path, ".git")))
        self.assertTrue(os.path.isdir(self.origin))
        self.assertEqual(self.git(repo_path, "config", "--get", "gc.auto"), "0")
        self.assertEqual(self.git(repo_path, "log", "-1", "--format=%s"), "First")

    def test_precreated_subdir_under_proj_merges_cleanly_on_lazy_materialization(self):
        """Tests that call self.mk('proj', 'docs', 'deep') before self.repo must still materialize cleanly."""
        deep = self.mk("proj", "docs", "deep")
        self.assertFalse(self._repos_materialized)
        repo_path = self.repo
        self.assertTrue(self._repos_materialized)
        self.assertTrue(os.path.isdir(deep))
        self.assertTrue(os.path.isdir(os.path.join(repo_path, ".git")))

    def test_default_env_uses_fast_poll_and_start_wait(self):
        env = self.env()
        self.assertLessEqual(float(env["HARNESS_START_WAIT"]), 0.6)
        self.assertLessEqual(float(env["HARNESS_POLL_SECONDS"]), 0.02)

    def test_dispatch_wait_for_starts_honors_harness_poll_seconds_under_subsecond_delay(self):
        """When a launched session posts 'Started on' ~60ms after launch, wait_for_starts polls at
        HARNESS_POLL_SECONDS (0.01s) rather than sleeping a hardcoded 1.0s."""
        self.scenario(
            issues=[ws.issue(12)],
            ready=[ws.ready_row(12)],
        )
        marker = os.path.join(self.tmp, "launched.mark")
        delayed_claude = ws.executable(
            os.path.join(self.tmp, "delayed-claude"),
            f"#!{sys.executable} -IS\nimport pathlib, sys\n"
            f"if '--bg' in sys.argv:\n"
            f"    pathlib.Path({marker!r}).write_text('1')\n"
            f"    print('backgrounded \\u00b7 bg99 \\u00b7 t12')\n"
            f"    sys.exit(0)\n"
            f"print('Stopped bg99')\nsys.exit(0)\n",
        )

        def _post_after_launch():
            deadline = time.monotonic() + 3.0
            while not os.path.exists(marker) and time.monotonic() < deadline:
                time.sleep(0.005)
            time.sleep(0.05)
            with open(self.scenario_path, encoding="utf-8") as fh:
                sc = json.load(fh)
            for call in sc.get("calls", []):
                if str(call.get("issue")) == "12" and isinstance(call.get("data"), dict):
                    call["data"].setdefault("comments", []).append({
                        "author": {"login": "rjeskuri"},
                        "createdAt": "2026-12-09T23:59:59Z",
                        "url": "https://github.com/o/r/issues/12#issuecomment-started",
                        "body": "Started on t/12-add-the-board-tool (host, session)\n\n<!-- harness -->",
                    })
            tmp_sc = self.scenario_path + ".delayed"
            with open(tmp_sc, "w", encoding="utf-8") as fh:
                json.dump(sc, fh)
            os.replace(tmp_sc, self.scenario_path)

        _ = self.repo  # materialize repo and burn first-in-class subprocess before timing
        self.work("runs")
        t = threading.Thread(target=_post_after_launch, daemon=True)
        started = time.monotonic()
        t.start()
        p = self.work(
            "dispatch", "--only", "12",
            env=self.env(
                HARNESS_CLAUDE=delayed_claude,
                HARNESS_POLL_SECONDS="0.01",
                HARNESS_START_WAIT="2.0",
            ),
        )
        elapsed = time.monotonic() - started
        t.join(timeout=1.0)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertLess(elapsed, 0.75, f"confirm_started slept >=1.0s instead of polling at HARNESS_POLL_SECONDS ({elapsed:.2f}s)")


if __name__ == "__main__":
    unittest.main()
