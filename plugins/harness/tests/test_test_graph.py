"""Tests for AST import-graph impacted-test discovery and persistent red-worktree reuse (#789)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
REPO_ROOT = os.path.dirname(os.path.dirname(PLUGIN))
LIB = os.path.join(PLUGIN, "lib")
RED_BIN = os.path.join(PLUGIN, "bin", "harness-red")
if HERE not in sys.path:
    sys.path.insert(0, HERE)
if LIB not in sys.path:
    sys.path.insert(0, LIB)

import gitrepo_support as gs  # noqa: E402


class TestGraphAndCachedWorktreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="harness-tgraph-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_ast_graph_discovers_direct_and_transitive_test_modules(self) -> None:
        """Editing a library module finds both direct unit tests and transitive CLI/support-driven tests."""
        from harness_lib import test_graph

        # 1. Library -> CLI (harness-gpt / harness-work) -> support (gpt_support) -> test_gpt_followup
        gemini_imp = test_graph.impacted_tests(
            REPO_ROOT, ["plugins/harness/lib/harness_lib/gemini_role.py"]
        )
        self.assertIn("plugins/harness/tests/test_work_roles_gemini.py", gemini_imp)
        self.assertIn("plugins/harness/tests/test_gpt_followup.py", gemini_imp)

        # 2. Hook -> direct hook test
        hook_imp = test_graph.impacted_tests(
            REPO_ROOT, ["plugins/harness/hooks/gemini_pretool.py"]
        )
        self.assertIn("plugins/harness/tests/test_gemini_pretool.py", hook_imp)

        # 3. Shared test support -> dependent test modules
        supp_imp = test_graph.impacted_tests(
            REPO_ROOT, ["plugins/harness/tests/pr_findings_support.py"]
        )
        self.assertIn("plugins/harness/tests/test_pr_findings_post.py", supp_imp)
        self.assertIn("plugins/harness/tests/test_pr_findings_providers.py", supp_imp)

    def test_harness_red_impacted_cli_outputs_json_and_lines(self) -> None:
        """`harness-red impacted` lists impacted runnable test files as text or JSON, even on detached HEAD."""
        res = gs.run_in_process(
            RED_BIN,
            args=("impacted", "--json", "plugins/harness/hooks/gemini_pretool.py"),
            cwd=REPO_ROOT,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        payload = json.loads(res.stdout)
        self.assertIn("plugins/harness/tests/test_gemini_pretool.py", payload["files"])

        # Simulate GitHub Actions detached-HEAD checkout.
        detached = self.tmp / "detached"
        detached.mkdir()
        env = {
            "HOME": str(self.tmp),
            "PATH": f"{os.path.dirname(gs.GIT)}:{os.path.dirname(sys.executable)}:/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@localhost",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@localhost",
        }
        for cmd in (
            ("init", "-q", "-b", "main"),
            ("commit", "--allow-empty", "-q", "-m", "init"),
            ("checkout", "-q", "--detach", "HEAD"),
        ):
            subprocess.run([gs.GIT, "-C", str(detached), "-c", "commit.gpgsign=false", *cmd],
                           env=env, check=True, capture_output=True, text=True)
        (detached / "plugins" / "harness" / "lib" / "harness_lib").mkdir(parents=True)
        (detached / "plugins" / "harness" / "lib" / "harness_lib" / "foo.py").write_text("X = 1\n", encoding="utf-8")
        (detached / "plugins" / "harness" / "tests").mkdir(parents=True)
        (detached / "plugins" / "harness" / "tests" / "test_foo.py").write_text(
            "from harness_lib import foo\n", encoding="utf-8"
        )
        det_res = gs.run_in_process(
            RED_BIN,
            args=("impacted", "--json", "plugins/harness/lib/harness_lib/foo.py"),
            cwd=str(detached),
            env=env,
        )
        self.assertEqual(det_res.returncode, 0, det_res.stdout + det_res.stderr)
        self.assertEqual(json.loads(det_res.stdout)["files"], ["plugins/harness/tests/test_foo.py"])

    def test_reprove_creates_and_reuses_persistent_red_worktree(self) -> None:
        """`harness-red reprove --reuse` maintains and cleans a reusable detached worktree under
        ~/.claude/harness/repos/<key>/red-worktree without polluting `git worktree list`."""
        home = self.tmp / "home"
        home.mkdir()
        proj = self.tmp / "proj"
        proj.mkdir()
        env = {
            "HOME": str(home),
            "PATH": f"{os.path.dirname(gs.GIT)}:{os.path.dirname(sys.executable)}:/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@localhost",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@localhost",
        }

        def git(*args: str) -> str:
            p = subprocess.run([gs.GIT, "-C", str(proj), "-c", "commit.gpgsign=false", *args],
                               env=env, check=True, capture_output=True, text=True)
            return p.stdout.strip()

        git("init", "-q", "-b", "main")
        (proj / "calc.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
        git("add", "calc.py")
        git("commit", "-q", "-m", "Initial")

        git("checkout", "-q", "-b", "t/12-add")
        (proj / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        tests_dir = proj / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_calc.py").write_text(
            "import unittest, calc\n"
            "class CalcTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(calc.add(2, 3), 5)\n",
            encoding="utf-8",
        )
        git("add", "-A")
        git("commit", "-q", "-m", "Implement and test add")
        wt_before = git("worktree", "list", "--porcelain")

        r1 = subprocess.run(
            [sys.executable, RED_BIN, "reprove", "--reuse", "--base", "main", "--worktree", str(proj), "--json"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertEqual(git("worktree", "list", "--porcelain"), wt_before)
        from harness_lib.paths import repo_key
        key = repo_key(str(proj))
        red_wt = home / ".claude" / "harness" / "repos" / key / "red-worktree"
        self.assertTrue(red_wt.is_dir(), f"expected persistent red-worktree at {red_wt}")
        # Temporary branch test file must be cleaned out after reprove finishes.
        self.assertFalse((red_wt / "tests" / "test_calc.py").exists())
        ino_before = red_wt.stat().st_ino

        # Second reprove reuses the exact same worktree directory cleanly.
        (tests_dir / "test_calc.py").write_text(
            "import unittest, calc\n"
            "class CalcTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(calc.add(4, 5), 9)\n",
            encoding="utf-8",
        )
        r2 = subprocess.run(
            [sys.executable, RED_BIN, "reprove", "--reuse", "--base", "main", "--worktree", str(proj), "--json"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertEqual(git("worktree", "list", "--porcelain"), wt_before)
        self.assertEqual(red_wt.stat().st_ino, ino_before)
        self.assertFalse((red_wt / "tests" / "test_calc.py").exists())


if __name__ == "__main__":
    unittest.main()
