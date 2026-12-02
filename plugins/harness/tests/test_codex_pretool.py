"""Codex PreToolUse events through the adapter and the installed Claude guards."""
from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import sys

from guards_support import (
    BRANCH, HOOKS, GuardTestCase, content_hash, setUpModule, tearDownModule,
)


def patch(*operations):
    return "\n".join(("*** Begin Patch", *operations, "*** End Patch"))


def add(path):
    return f"*** Add File: {path}\n+hello"


class CodexPretoolTests(GuardTestCase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.ticket = self.worktree(self.repo)

    def invoke(self, stdin, role=None, env_role=None):
        args = ["--role", role] if role is not None else []
        env = dict(self.env)
        if env_role is not None:
            env["HARNESS_ROLE"] = env_role
        script = HOOKS / "codex_pretool.py"
        if self._ran_a_hook_process:
            return self.run_in_process(script, stdin, args=args, env=env)
        self._ran_a_hook_process = True
        return subprocess.run(
            [sys.executable, str(script), *args], input=stdin, text=True,
            capture_output=True, env=env, cwd=self.tmp, timeout=45,
        )

    def judge(self, command, *, tool="apply_patch", cwd=None, workdir=None, **roles):
        inputs = {"command": command}
        if workdir is not None:
            inputs["workdir"] = str(workdir)
        event = self.payload(tool, inputs, cwd or self.repo)
        event.update(permission_mode="bypassPermissions", model="codex", turn_id="turn-1")
        result = self.invoke(json.dumps(event), **roles)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        if result.stdout == "":
            return None
        reason = self.decision(result)
        self.assertIsInstance(reason, str)
        return reason

    def denied(self, reason, hook, path=None):
        self.assertIsNotNone(reason)
        self.assertIn(hook, reason)
        if path is not None:
            self.assertIn(str(path), reason)

    def test_shell_write_on_main_denied(self):
        self.denied(self.judge("touch hello", tool="Bash"), "branch_guard")

    def test_patch_add_on_main_denied(self):
        self.denied(self.judge(patch(add("hello"))), "branch_guard", self.repo / "hello")

    def test_read_only_shell_on_main_passes(self):
        self.assertIsNone(self.judge("git status", tool="Bash"))

    def record_red(self):
        key = hashlib.sha1(str(self.repo).encode()).hexdigest()[:12]
        state = self.home / ".claude/harness/repos" / key
        files = ["tests/test_app.py"]
        self.write(state / "red/t-12-fix-login.json", json.dumps({
            "branch": BRANCH, "kind": "assertion", "exit": 1, "test_files": files,
            "test_hash": content_hash(self.ticket, files), "base_sha": self.git(self.repo, "rev-parse", "HEAD"),
            "cmd": "python3 -m unittest", "tail": "AssertionError", "at": "2026-10-13T10:00:00Z",
        }))

    def test_role_rules_table(self):
        source = patch(add("src/new.py"))
        test = patch(add("tests/test_new.py"))
        self.denied(self.judge(source, cwd=self.ticket), "tests_first", self.ticket / "src/new.py")
        self.record_red()
        for role, text, tool, hook in (
            (None, source, "apply_patch", None),
            ("coder", test, "apply_patch", "tests_first"),
            ("test-breaker", test, "apply_patch", "tests_first"),
            ("test-author", source, "apply_patch", "tests_first"),
            ("test-author", test, "apply_patch", None),
            ("reviewer", "touch new.txt", "Bash", "readonly_bash"),
        ):
            with self.subTest(role=role, command=text):
                decision = self.judge(text, tool=tool, cwd=self.ticket, role=role)
                if hook:
                    self.denied(decision, hook)
                else:
                    self.assertIsNone(decision)

    def test_patch_with_one_denied_path_denied_whole(self):
        for paths in (("docs/agent/ok", "src/no"), ("src/no", "docs/agent/ok")):
            with self.subTest(paths=paths):
                self.denied(self.judge(patch(*(add(p) for p in paths))), "branch_guard", self.repo / "src/no")

    def test_move_judged_on_both_paths(self):
        for old, new in (("tests/test_app.py", "src/moved.py"), ("src/app.py", "tests/test_moved.py")):
            with self.subTest(old=old):
                text = patch(f"*** Update File: {old}", f"*** Move to: {new}", "@@", "-    pass", "+    return")
                denied_path = old if old.startswith("src/") else new
                self.denied(self.judge(text, cwd=self.ticket, role="test-author"), "tests_first", self.ticket / denied_path)

    def test_delete_judged_as_write(self):
        self.denied(self.judge(patch("*** Delete File: README.md")), "branch_guard", self.repo / "README.md")

    def test_shell_apply_patch_heredoc_judged_as_patch(self):
        text = patch(add("src/new.py"))
        for cmd in (f"apply_patch <<'PATCH'\n{text}\nPATCH", "apply_patch " + shlex.quote(text)):
            with self.subTest(cmd=cmd):
                self.denied(self.judge(cmd, tool="Bash", cwd=self.ticket), "tests_first", self.ticket / "src/new.py")

    def test_shell_applypatch_alias_checks_test_file_update(self):
        path = "tests/test_app.py"
        text = patch(f"*** Update File: {path}", "@@", "-    pass", "+    assert True")
        command = f"applypatch <<'PATCH'\n{text}\nPATCH"
        self.denied(self.judge(command, tool="Bash", cwd=self.ticket, role="coder"),
                    "tests_first", self.ticket / path)
        self.assertIsNone(self.judge(command, tool="Bash", cwd=self.ticket, role="test-author"))

    def test_workdir_resolves_relative_paths(self):
        cwd = self.repo
        workdir = "../wt/tests"
        self.assertIsNone(self.judge(patch(add("test_new.py")), cwd=cwd, workdir=workdir, role="test-author"))
        self.denied(self.judge(patch(add("../src/new.py")), cwd=cwd, workdir=workdir, role="test-author"),
                    "tests_first", self.ticket / "src/new.py")
        self.denied(self.judge("touch new.txt", tool="Bash", cwd=self.ticket, workdir="../proj"), "branch_guard")

    def test_docs_agent_and_ignored_paths_pass_on_main(self):
        self.write(self.repo / ".gitignore", "*.log\n")
        for path in ("docs/agent/notes.md", "scratch.log"):
            with self.subTest(path=path):
                self.assertIsNone(self.judge(patch(add(path))))

    def test_malformed_patch_denied(self):
        for text in ("plain text", patch(), "*** Begin Patch\n" + add("docs/agent/ok"),
                     patch("*** Delete File: "), patch(add("docs/agent/ok"), "*** Bogus directive")):
            with self.subTest(text=text):
                self.assertTrue(self.judge(text))

    def test_bad_input_fails_open(self):
        result = self.invoke("{")
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        self.assertEqual(len(result.stderr.strip().splitlines()), 1)

    def test_role_from_argument_or_environment(self):
        text = patch(add("tests/test_new.py"))
        self.denied(self.judge(text, cwd=self.ticket, env_role="coder"), "tests_first")
        self.assertIsNone(self.judge(text, cwd=self.ticket, role="test-author", env_role="coder"))

    def test_unknown_role_denied(self):
        for tool in ("Bash", "collaborationspawn_agent"):
            with self.subTest(tool=tool):
                self.assertTrue(self.judge("git status", tool=tool, role="typo"))

    def test_first_denial_in_hook_and_path_order(self):
        self.denied(self.judge("touch new.txt", tool="Bash", role="reviewer"), "readonly_bash")
        for paths in (("src/a", "src/b"), ("src/b", "src/a")):
            with self.subTest(paths=paths):
                self.denied(self.judge(patch(*(add(p) for p in paths))), "branch_guard", self.repo / paths[0])
