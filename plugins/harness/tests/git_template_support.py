"""Reusable template git repository fixture helper (`TemplateGitRepo`, #804).

Builds a bare origin, main checkout, optional linked ticket worktree, and optional
secondary clone once per test class (`setUpClass`), then materializes clean, isolated
per-test copies via `gitrepo_support.copy_repo` + in-place config/worktree path rewriting
with zero `git` subprocess spawns per test method.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

import gitrepo_support

GIT = gitrepo_support.GIT


def _default_git_env(home: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("HARNESS_", "GIT_", "CLAUDE_", "CODEX_", "ANTIGRAVITY_"))
    }
    env.update(
        HOME=str(home),
        PATH=os.pathsep.join([os.path.dirname(GIT), "/usr/bin", "/bin"]),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@localhost",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@localhost",
    )
    return env


def _run_git(cwd: Path, env: Mapping[str, str], *args: str) -> str:
    done = subprocess.run(
        [
            GIT,
            "-C",
            str(cwd),
            "-c",
            "init.defaultBranch=main",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "gc.auto=0",
            "-c",
            "maintenance.auto=false",
            *args,
        ],
        env=dict(env),
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise AssertionError(f"template git {' '.join(args)} failed: {done.stderr}")
    return done.stdout.strip()


def _write_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _rewrite_prefix(path: Path, old_prefix: str, new_prefix: str) -> None:
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    updated = text.replace(old_prefix, new_prefix)
    if updated != text:
        path.write_text(updated, encoding="utf-8")


@dataclass(frozen=True)
class ClonedGitRepo:
    """Paths materialized by `TemplateGitRepo.clone_to()`."""

    root: Path
    origin: Path | None
    repo: Path
    worktree: Path | None = None
    extra_clone: Path | None = None


class TemplateGitRepo:
    """A template git fixture built once and cloned into per-test directories."""

    def __init__(
        self,
        root: Path,
        *,
        origin_name: str | None,
        repo_name: str,
        worktree_rel: str | None,
        extra_clone: str | None,
        base_sha: str,
        worktree_sha: str | None,
    ) -> None:
        self.root = root
        self.origin_name = origin_name
        self.repo_name = repo_name
        self.worktree_rel = worktree_rel
        self.extra_clone = extra_clone
        self.base_sha = base_sha
        self.worktree_sha = worktree_sha

    @classmethod
    def create(
        cls,
        *,
        files: Mapping[str, str] | None = None,
        executable_files: Sequence[str] = (),
        exclude_lines: Sequence[str] = (".claude/worktrees/",),
        branch: str | None = None,
        worktree_rel: str | None = None,
        worktree_files: Mapping[str, str] | None = None,
        push_branch: bool = False,
        track_branch: bool = True,
        extra_clone: str | None = None,
        with_origin: bool = True,
        origin_name: str = "origin.git",
        repo_name: str = "repo",
        commit_message: str = "Initial commit",
        worktree_commit_message: str = "Worktree commit",
        default_branch: str = "main",
        object_format: str | None = None,
    ) -> "TemplateGitRepo":
        root = Path(os.path.realpath(tempfile.mkdtemp(prefix="harness-git-tmpl-")))
        home = root / "_home"
        home.mkdir(parents=True, exist_ok=True)
        env = _default_git_env(home)

        origin = (root / origin_name) if with_origin else None
        repo = root / repo_name
        repo.mkdir(parents=True, exist_ok=True)

        fmt_args = (f"--object-format={object_format}",) if object_format else ()
        if origin is not None:
            origin.mkdir(parents=True, exist_ok=True)
            _run_git(origin, env, "init", "-q", "--bare", *fmt_args, "-b", default_branch)
            _run_git(origin, env, "config", "gc.auto", "0")
            _run_git(origin, env, "config", "maintenance.auto", "false")

        _run_git(repo, env, "init", "-q", *fmt_args, "-b", default_branch)
        _run_git(repo, env, "config", "gc.auto", "0")
        _run_git(repo, env, "config", "maintenance.auto", "false")

        initial_files = dict(files) if files is not None else {"README.md": "# template\n"}
        for rel, content in initial_files.items():
            _write_file(repo / rel, content)
        for rel in executable_files:
            target = repo / rel
            if target.exists():
                os.chmod(target, 0o755)

        if exclude_lines:
            exclude_path = repo / ".git" / "info" / "exclude"
            existing = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
            additions = "".join(
                line if line.endswith("\n") else line + "\n"
                for line in exclude_lines
                if line.strip() and line.strip() not in existing
            )
            if additions:
                exclude_path.parent.mkdir(parents=True, exist_ok=True)
                exclude_path.write_text(existing + additions, encoding="utf-8")

        _run_git(repo, env, "add", "-A")
        _run_git(repo, env, "commit", "-q", "-m", commit_message)
        base_sha = _run_git(repo, env, "rev-parse", "HEAD")
        if origin is not None:
            _run_git(repo, env, "remote", "add", "origin", str(origin))
            _run_git(repo, env, "push", "-q", "-u", "origin", default_branch)

        wt_sha: str | None = None
        if worktree_rel and branch:
            wt = repo / worktree_rel
            wt_args = ["worktree", "add", "-q"]
            use_track = track_branch and origin is not None
            if not use_track:
                wt_args.append("--no-track")
            wt_args += ["-b", branch, str(wt), f"origin/{default_branch}" if use_track else default_branch]
            _run_git(repo, env, *wt_args)
            if worktree_files:
                for rel, content in worktree_files.items():
                    _write_file(wt / rel, content)
                _run_git(wt, env, "add", "-A")
                _run_git(wt, env, "commit", "-q", "-m", worktree_commit_message)
            if push_branch and origin is not None:
                _run_git(wt, env, "push", "-q", "-u", "origin", branch)
            wt_sha = _run_git(wt, env, "rev-parse", "HEAD")

        if extra_clone and origin is not None:
            clone_dir = root / extra_clone
            _run_git(root, env, "clone", "-q", str(origin), str(clone_dir))
            _run_git(clone_dir, env, "config", "gc.auto", "0")
            _run_git(clone_dir, env, "config", "maintenance.auto", "false")

        return cls(
            root=root,
            origin_name=origin_name if origin is not None else None,
            repo_name=repo_name,
            worktree_rel=worktree_rel if (worktree_rel and branch) else None,
            extra_clone=extra_clone if (extra_clone and origin is not None) else None,
            base_sha=base_sha,
            worktree_sha=wt_sha,
        )

    def clone_to(self, dst: str | os.PathLike[str]) -> ClonedGitRepo:
        """Materialize an isolated copy under `dst` without invoking git."""
        dst_path = Path(os.path.realpath(str(dst)))
        dst_path.mkdir(parents=True, exist_ok=True)

        old_prefix = str(self.root) + os.sep
        new_prefix = str(dst_path) + os.sep

        origin_dst: Path | None = None
        if self.origin_name is not None:
            origin_dst = dst_path / self.origin_name
            gitrepo_support.copy_repo(self.root / self.origin_name, origin_dst)
        repo_dst = dst_path / self.repo_name
        gitrepo_support.copy_repo(self.root / self.repo_name, repo_dst)

        _rewrite_prefix(repo_dst / ".git" / "config", old_prefix, new_prefix)
        _rewrite_prefix(repo_dst / ".git" / "FETCH_HEAD", old_prefix, new_prefix)

        wt_dst: Path | None = None
        if self.worktree_rel:
            wt_dst = repo_dst / self.worktree_rel
            _rewrite_prefix(wt_dst / ".git", old_prefix, new_prefix)
            worktrees_admin = repo_dst / ".git" / "worktrees"
            if worktrees_admin.is_dir():
                for entry in worktrees_admin.iterdir():
                    if entry.is_dir():
                        _rewrite_prefix(entry / "gitdir", old_prefix, new_prefix)
                        _rewrite_prefix(entry / "FETCH_HEAD", old_prefix, new_prefix)

        extra_dst: Path | None = None
        if self.extra_clone:
            extra_dst = dst_path / self.extra_clone
            gitrepo_support.copy_repo(self.root / self.extra_clone, extra_dst)
            _rewrite_prefix(extra_dst / ".git" / "config", old_prefix, new_prefix)
            _rewrite_prefix(extra_dst / ".git" / "FETCH_HEAD", old_prefix, new_prefix)

        return ClonedGitRepo(
            root=dst_path,
            origin=origin_dst,
            repo=repo_dst,
            worktree=wt_dst,
            extra_clone=extra_dst,
        )

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
