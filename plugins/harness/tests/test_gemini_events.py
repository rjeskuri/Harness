"""Tests for plugins/harness/hooks/gemini_events.py (#750).

Covers agy's SessionStart (injectSteps systemMessage), PostToolUse (secret scan via after_edit.py),
and Stop (verify_on_stop.py translated to agy's continue/allow decision).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
HOOK = PLUGIN / "hooks" / "gemini_events.py"
GIT = shutil.which("git")


class GeminiEventsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="harness-gemini-events-")))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("# demo\n", encoding="utf-8")
        for args in (
            ["init", "-q"],
            ["symbolic-ref", "HEAD", "refs/heads/main"],
            ["add", "-A"],
            ["commit", "-q", "-m", "initial"],
        ):
            subprocess.run(
                [GIT, "-C", str(self.repo), "-c", "commit.gpgsign=false", *args],
                env=self.env(),
                capture_output=True,
                text=True,
                check=True,
            )

    def env(self, **extra):
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("HARNESS_", "CLAUDE_", "GIT_", "CODEX_"))
        }
        env.update(
            HOME=str(self.home),
            GIT_CEILING_DIRECTORIES=str(self.tmp),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="Test",
            GIT_AUTHOR_EMAIL="test@localhost",
            GIT_COMMITTER_NAME="Test",
            GIT_COMMITTER_EMAIL="test@localhost",
            PYTHONDONTWRITEBYTECODE="1",
        )
        env.update(extra)
        return env

    def run_hook(self, payload, **extra_env):
        res = subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload),
            cwd=str(self.repo),
            env=self.env(**extra_env),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("Traceback", res.stderr)
        data = json.loads(res.stdout) if res.stdout.strip() else {}
        return data, res.stderr

    def test_session_start_emits_agy_inject_steps_brief(self):
        data, err = self.run_hook(
            {
                "conversationId": "conv-start",
                "workspacePaths": [str(self.repo)],
                "cwd": str(self.repo),
                "modelName": "gemini-4-neon-high",
                "hookEventName": "SessionStart",
            }
        )
        self.assertEqual(err, "")
        steps = data.get("injectSteps")
        self.assertIsInstance(steps, list)
        self.assertTrue(steps, data)
        msg = steps[0].get("systemMessage", {}).get("systemMessage", "")
        self.assertIsInstance(msg, str)
        self.assertTrue(msg.strip(), data)

    def test_post_tool_use_scans_written_file_for_secrets(self):
        clean = self.repo / "clean.txt"
        clean.write_text("hello world\n", encoding="utf-8")
        data, _ = self.run_hook(
            {
                "conversationId": "conv-post",
                "cwd": str(self.repo),
                "hookEventName": "PostToolUse",
                "toolCall": {"id": "1", "name": "write_file", "args": {"Path": str(clean)}},
            }
        )
        self.assertEqual(data, {})

        secret = self.repo / "leaked.py"
        # Assemble a synthetic GitHub-token shape without storing a literal secret string.
        fake_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        secret.write_text(f'TOKEN = "{fake_token}"\n', encoding="utf-8")
        flagged, _ = self.run_hook(
            {
                "conversationId": "conv-post",
                "cwd": str(self.repo),
                "hookEventName": "PostToolUse",
                "toolCall": {"id": "2", "name": "write_file", "args": {"Path": str(secret)}},
            }
        )
        self.assertIn("overwriteResult", flagged)
        self.assertIn("leaked.py", flagged["overwriteResult"])

    def test_stop_passes_on_clean_repo_and_continues_on_verify_failure(self):
        clean, _ = self.run_hook(
            {
                "conversationId": "conv-stop",
                "cwd": str(self.repo),
                "hookEventName": "Stop",
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
            }
        )
        self.assertNotEqual(clean.get("decision"), "continue", clean)

        # Edit a source file (verify_on_stop skips docs-only changes) and record it via PostToolUse,
        # then verify Stop translates verify_on_stop's block into agy's "continue" decision.
        app = self.repo / "src" / "app.py"
        app.parent.mkdir(parents=True, exist_ok=True)
        app.write_text("x = 1\n", encoding="utf-8")
        self.run_hook(
            {
                "conversationId": "conv-stop",
                "cwd": str(self.repo),
                "hookEventName": "PostToolUse",
                "toolCall": {"id": "3", "name": "write_file", "args": {"Path": str(app)}},
            }
        )
        blocked, _ = self.run_hook(
            {
                "conversationId": "conv-stop",
                "cwd": str(self.repo),
                "hookEventName": "Stop",
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
            },
            CLAUDE_VERIFY_CMD="false",
        )
        self.assertEqual(blocked.get("decision"), "continue", blocked)
        self.assertTrue(blocked.get("reason", "").strip())

        # After MAX_CONSECUTIVE_BLOCKS (2) failures on the same dirty fingerprint, Stop lets the agent stop.
        second, _ = self.run_hook(
            {
                "conversationId": "conv-stop",
                "cwd": str(self.repo),
                "hookEventName": "Stop",
                "continuationActive": True,
                "terminationReason": "NO_TOOL_CALL",
            },
            CLAUDE_VERIFY_CMD="false",
        )
        self.assertEqual(second.get("decision"), "continue", second)
        third, _ = self.run_hook(
            {
                "conversationId": "conv-stop",
                "cwd": str(self.repo),
                "hookEventName": "Stop",
                "continuationActive": True,
                "terminationReason": "NO_TOOL_CALL",
            },
            CLAUDE_VERIFY_CMD="false",
        )
        self.assertNotEqual(third.get("decision"), "continue", third)
