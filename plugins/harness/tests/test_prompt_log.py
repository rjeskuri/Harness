"""Tests for cross-CLI approval prompt logging, reporting, and safe recommendations (#810)."""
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
HOOKS = PLUGIN / "hooks"
LIB = PLUGIN / "lib"

sys.path.insert(0, str(LIB))
sys.path.insert(0, str(TESTS))


class TestPromptLog(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-prompt-log-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = self.tmp / "HorseTrackBetting"
        self.repo.mkdir()
        self.env = {
            "HOME": str(self.home),
            "TMPDIR": str(self.tmp / "tmpdir"),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        (self.tmp / "tmpdir").mkdir()

    def test_redacts_secrets_ips_and_tokens_before_writing(self):
        from harness_lib import prompt_log

        log_file = self.home / ".claude" / "harness" / "prompts" / "events.jsonl"
        fake_ant = "sk" + "-ant-fake1234567890abcd"
        fake_gh = "ghp" + "_abc1234567890xyz"
        raw_cmd = (
            f"ANTHROPIC_API_KEY={fake_ant} "
            f"ssh ubuntu@203.0.113.42 'curl -H \"Authorization: Bearer {fake_gh}\" "
            "https://user:supersecret@example.com/api?sub=12345678-1234-1234-1234-123456789abc'"
        )
        entry = prompt_log.record_prompt(
            "gemini",
            repo="HorseTrackBetting",
            cwd=str(self.repo),
            session_id="sess-1",
            source="pretool_ask",
            tool="run_command",
            command=raw_cmd,
            reason=f"Requires approval for 203.0.113.42 with token {fake_ant}",
            path=log_file,
        )
        raw_disk = log_file.read_text(encoding="utf-8")
        for forbidden in (
            fake_ant,
            "203.0.113.42",
            fake_gh,
            "supersecret",
            "12345678-1234-1234-1234-123456789abc",
        ):
            self.assertNotIn(forbidden, raw_disk)
            self.assertNotIn(forbidden, json.dumps(entry))
        self.assertIn("<redacted-ip>", entry["redacted_command"])
        self.assertIn("ssh_vm", entry["shape_flags"])

    def test_captures_claude_codex_and_gemini_prompt_events(self):
        from harness_lib import prompt_log

        # 1) Claude Notification (permission_prompt) via hooks/notify.py
        # Seed a recent Bash command for the session so notify.py correlates it.
        old_tmp = os.environ.get("TMPDIR")
        os.environ["TMPDIR"] = self.env["TMPDIR"]
        try:
            prompt_log.remember_last_command(str(self.repo), "claude-s1", "ssh azureuser@198.51.100.10 'tail -n 20 /data/train.log'")
        finally:
            if old_tmp is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = old_tmp

        notify_payload = {
            "notification_type": "permission_prompt",
            "title": "Claude Code",
            "message": "Claude needs your permission to use Bash",
            "cwd": str(self.repo),
            "session_id": "claude-s1",
        }
        p_claude = subprocess.run(
            [sys.executable, str(HOOKS / "notify.py")],
            input=json.dumps(notify_payload),
            capture_output=True,
            text=True,
            env=dict(self.env, HARNESS_NOTIFY_APP=""),
            timeout=30,
        )
        self.assertEqual(p_claude.returncode, 0, p_claude.stderr)

        # 2) Gemini PreToolUse BypassSandbox approval via hooks/gemini_pretool.py
        gemini_payload = {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "ssh azureuser@198.51.100.11 'ps aux'", "BypassSandbox": True},
            },
            "cwd": str(self.repo),
            "conversationId": "gemini-s1",
        }
        p_gem = subprocess.run(
            [sys.executable, str(HOOKS / "gemini_pretool.py")],
            input=json.dumps(gemini_payload),
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
        )
        self.assertEqual(p_gem.returncode, 0, p_gem.stderr)

        # 3) Codex PreToolUse denial via hooks/codex_pretool.py
        codex_payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "codex exec 'nested'"},
            "cwd": str(self.repo),
            "session_id": "codex-s1",
        }
        p_codex = subprocess.run(
            [sys.executable, str(HOOKS / "codex_pretool.py")],
            input=json.dumps(codex_payload),
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
        )
        self.assertEqual(p_codex.returncode, 0, p_codex.stderr)

        log_file = self.home / ".claude" / "harness" / "prompts" / "events.jsonl"
        self.assertTrue(log_file.is_file(), "expected prompt log file to be written")
        events = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        clis = {e["cli"] for e in events}
        self.assertEqual(clis, {"claude", "gemini", "codex"}, events)

        claude_ev = next(e for e in events if e["cli"] == "claude")
        self.assertEqual(claude_ev["repo"], "HorseTrackBetting")
        self.assertIn("<redacted-ip>", claude_ev["redacted_command"])
        self.assertIn("ssh_vm", claude_ev["shape_flags"])

    def test_report_clusters_vm_ssh_and_metacharacter_prompts_and_refuses_ask_first_rules(self):
        from harness_lib import prompt_log

        log_file = self.home / ".claude" / "harness" / "prompts" / "events.jsonl"
        # 3x SSH VM prompts in HorseTrackBetting
        for _ in range(3):
            prompt_log.record_prompt(
                "gemini",
                repo="HorseTrackBetting",
                command="ssh azureuser@198.51.100.7 'tail -n 50 /data/train.log'",
                reason="Sandbox bypass needed for SSH",
                source="transcript",
                path=log_file,
            )
        # 2x shell metacharacter chain using an already-allowed binary (git)
        for _ in range(2):
            prompt_log.record_prompt(
                "claude",
                repo="HorseTrackBetting",
                command="cd /tmp && git status | head -n 5",
                reason="Permission prompt",
                source="notification",
                path=log_file,
            )
        # 2x missing allow prefix (safe read-only CLI)
        for _ in range(2):
            prompt_log.record_prompt(
                "codex",
                repo="Harness",
                command="jq .status state.json",
                reason="Approval requested",
                source="pretool_ask",
                path=log_file,
            )
        # 2x ask-first boundary commands that MUST NEVER be recommended for auto-allow
        prompt_log.record_prompt(
            "claude",
            repo="HorseTrackBetting",
            command="git push --force origin main",
            reason="Force push blocked",
            source="pretool_deny",
            path=log_file,
        )
        prompt_log.record_prompt(
            "gemini",
            repo="HorseTrackBetting",
            command="gh secret set PROD_KEY",
            reason="Secret mutation",
            source="pretool_ask",
            path=log_file,
        )

        # Also test transcript fallback scanner for agy BypassSandbox calls.
        transcript = self.tmp / "transcript.jsonl"
        transcript.write_text(
            json.dumps({
                "tool": "run_command",
                "args": {"CommandLine": "rsync -azu vm:/data/out .", "BypassSandbox": True},
                "cwd": str(self.repo),
            }) + "\n",
            encoding="utf-8",
        )
        scanned = prompt_log.scan_transcripts(roots=[self.tmp])
        self.assertTrue(any("rsync" in ev["prefix"] for ev in scanned), scanned)

        # CLI report via `harness-perms report --json`
        res = subprocess.run(
            [sys.executable, str(BIN / "harness-perms"), "report", "--days", "7", "--json"],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        report = json.loads(res.stdout)
        self.assertEqual(report["total_events"], 9)

        clusters = report["clusters"]
        self.assertEqual(clusters[0]["count"], 3)
        self.assertEqual(clusters[0]["cause"], "vm_ssh_remote")
        self.assertIn("harness-compute", clusters[0]["suggestion"])

        chain_cluster = next(c for c in clusters if c["cause"] == "shell_metacharacter_chain")
        self.assertEqual(chain_cluster["count"], 2)

        missing_cluster = next(c for c in clusters if c["cause"] == "missing_allow_rule")
        self.assertEqual(missing_cluster["prefix"], "jq")
        self.assertTrue(missing_cluster["safe_to_auto_allow"])

        ask_first = [c for c in clusters if c["cause"] == "ask_first_boundary"]
        self.assertEqual(len(ask_first), 2)
        for item in ask_first:
            self.assertFalse(item["safe_to_auto_allow"])
            self.assertNotIn("DEFAULT_ALLOW", item["suggestion"])

        # Human-readable report succeeds cleanly too.
        text_res = subprocess.run(
            [sys.executable, str(BIN / "harness-perms"), "report", "--days", "7"],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
        )
        self.assertEqual(text_res.returncode, 0, text_res.stdout + text_res.stderr)
        self.assertIn("HorseTrackBetting", text_res.stdout)
        self.assertIn("vm_ssh_remote", text_res.stdout)


if __name__ == "__main__":
    unittest.main()
