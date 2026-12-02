"""Codex PreToolUse events through the adapter and the installed Claude guards."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys

from guards_support import (
    BRANCH, HOOKS, GuardTestCase, content_hash,
)


def patch(*operations):
    return "\n".join(("*** Begin Patch", *operations, "*** End Patch"))


def add(path):
    return f"*** Add File: {path}\n+hello"


class CodexTestCase(GuardTestCase):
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

    def judge(self, command, *, tool="apply_patch", cwd=None, workdir=None, transcript=None, **roles):
        inputs = {"command": command}
        if workdir is not None:
            inputs["workdir"] = str(workdir)
        event = self.payload(tool, inputs, cwd or self.repo)
        event.update(permission_mode="bypassPermissions", model="codex", turn_id="turn-1")
        if transcript is not None:
            event["transcript_path"] = str(transcript)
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

    def record_red(self):
        key = hashlib.sha1(str(self.repo).encode()).hexdigest()[:12]
        state = self.home / ".claude/harness/repos" / key
        files = ["tests/test_app.py"]
        self.write(state / "red/t-12-fix-login.json", json.dumps({
            "branch": BRANCH, "kind": "assertion", "exit": 1, "test_files": files,
            "test_hash": content_hash(self.ticket, files), "base_sha": self.git(self.repo, "rev-parse", "HEAD"),
            "cmd": "python3 -m unittest", "tail": "AssertionError", "at": "2026-10-13T10:00:00Z",
        }))
