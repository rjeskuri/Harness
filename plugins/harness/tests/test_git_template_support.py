"""Tests for reusable TemplateGitRepo fixture helper (`git_template_support.py`, #804)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

import gitrepo_support

GIT = gitrepo_support.GIT


def _git_env(home: Path) -> dict[str, str]:
    return {
        "HOME": str(home),
        "PATH": os.pathsep.join([os.path.dirname(GIT), "/usr/bin", "/bin"]),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@localhost",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@localhost",
    }


def _git(cwd: Path, env: dict[str, str], *args: str) -> str:
    done = subprocess.run(
        [GIT, "-C", str(cwd), "-c", "commit.gpgsign=false", *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


class TestGitTemplateSupport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-git-tmpl-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = _git_env(self.home)

    def test_template_clones_are_isolated_and_faster_than_fresh_init(self):
        from git_template_support import TemplateGitRepo

        tmpl = TemplateGitRepo.create(
            files={"README.md": "# demo\n", "app.py": "VALUE = 1\n"},
            branch="t/12-demo",
            worktree_rel=".claude/worktrees/t-12-demo",
        )
        self.addCleanup(tmpl.cleanup)

        # Clone two independent instances from the same template.
        t0 = time.monotonic()
        a = tmpl.clone_to(self.tmp / "copy-a")
        b = tmpl.clone_to(self.tmp / "copy-b")
        copy_elapsed = time.monotonic() - t0

        # Mutate copy A (commit + push to its own origin); copy B and the template must stay untouched.
        (a.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        _git(a.repo, self.env, "add", "app.py")
        _git(a.repo, self.env, "commit", "-q", "-m", "Mutate A")
        _git(a.repo, self.env, "push", "-q", "origin", "main")

        a_head = _git(a.repo, self.env, "rev-parse", "HEAD")
        b_head = _git(b.repo, self.env, "rev-parse", "HEAD")
        self.assertNotEqual(a_head, b_head)
        self.assertEqual((b.repo / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertEqual(_git(b.origin, self.env, "rev-parse", "refs/heads/main"), b_head)
        self.assertEqual(_git(a.origin, self.env, "rev-parse", "refs/heads/main"), a_head)

        # Compare cloning against building two fresh repos from scratch via git subprocesses.
        t1 = time.monotonic()
        for label in ("fresh-a", "fresh-b"):
            fresh = TemplateGitRepo.create(
                files={"README.md": "# demo\n", "app.py": "VALUE = 1\n"},
                branch="t/12-demo",
                worktree_rel=".claude/worktrees/t-12-demo",
            )
            self.addCleanup(fresh.cleanup)
        fresh_elapsed = time.monotonic() - t1

        self.assertLess(copy_elapsed, fresh_elapsed)

    def test_template_clone_supports_push_fetch_and_worktrees(self):
        from git_template_support import TemplateGitRepo

        tmpl = TemplateGitRepo.create(
            files={"README.md": "# demo\n", "calc.py": "def add(a, b): return a + b\n"},
            branch="t/12-slug",
            worktree_rel=".claude/worktrees/t-12-slug",
            worktree_files={"tests/test_calc.py": "assert True\n"},
            push_branch=True,
            extra_clone="elsewhere",
        )
        self.addCleanup(tmpl.cleanup)

        inst = tmpl.clone_to(self.tmp / "inst")
        self.assertIsNotNone(inst.worktree)
        self.assertIsNotNone(inst.extra_clone)
        self.assertEqual(_git(inst.repo, self.env, "remote", "get-url", "origin"), str(inst.origin))
        self.assertEqual(_git(inst.worktree, self.env, "branch", "--show-current"), "t/12-slug")
        self.assertEqual(_git(inst.worktree, self.env, "rev-parse", "--show-toplevel"), str(inst.worktree))

        # Worktree can commit and push to the cloned origin independently.
        (inst.worktree / "tests" / "test_more.py").write_text("assert 1 == 1\n", encoding="utf-8")
        _git(inst.worktree, self.env, "add", "-A")
        _git(inst.worktree, self.env, "commit", "-q", "-m", "Worktree commit")
        _git(inst.worktree, self.env, "push", "-q", "origin", "t/12-slug")
        wt_head = _git(inst.worktree, self.env, "rev-parse", "HEAD")
        self.assertEqual(_git(inst.origin, self.env, "rev-parse", "refs/heads/t/12-slug"), wt_head)

        # Extra clone ("elsewhere") can push to origin/main and main checkout can fetch it cleanly.
        (inst.extra_clone / "README.md").write_text("# updated elsewhere\n", encoding="utf-8")
        _git(inst.extra_clone, self.env, "add", "README.md")
        _git(inst.extra_clone, self.env, "commit", "-q", "-m", "Elsewhere commit")
        _git(inst.extra_clone, self.env, "push", "-q", "origin", "main")
        elsewhere_head = _git(inst.extra_clone, self.env, "rev-parse", "HEAD")

        _git(inst.repo, self.env, "fetch", "-q", "origin")
        self.assertEqual(_git(inst.repo, self.env, "rev-parse", "origin/main"), elsewhere_head)


if __name__ == "__main__":
    unittest.main()
