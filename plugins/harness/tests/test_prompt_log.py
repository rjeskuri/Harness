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

    def test_report_never_advises_a_rule_for_a_command_with_a_default_ask(self):
        from harness_lib import prompt_log

        log_file = self.home / ".claude" / "harness" / "prompts" / "events.jsonl"
        # One tool each, so that every command keeps a row of its own in the report. The owner is always asked before
        # `allow`, by either name; `forget` has no such rule, so the tool's name alone must not decide.
        rows = (
            ("claude", 'harness-perms allow "make lint"', True),
            ("codex", 'plugins/harness/bin/harness-perms allow "make lint"', True),
            ("gemini", 'harness-perms forget "make lint"', False),
        )
        for cli, command, _ in rows:
            prompt_log.record_prompt(
                cli, repo="Harness", command=command, reason="Approval requested", source="pretool_ask", path=log_file
            )
        res = subprocess.run(
            [sys.executable, str(BIN / "harness-perms"), "report", "--days", "7", "--json"],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        clusters = {c["sample_command"]: c for c in json.loads(res.stdout)["clusters"]}
        for _, command, always_asks in rows:
            with self.subTest(command):
                item = clusters[command]
                self.assertEqual(item["cause"] == "ask_first_boundary", always_asks, item)
                if always_asks:
                    self.assertFalse(item["safe_to_auto_allow"])
                    self.assertNotIn("DEFAULT_ALLOW", item["suggestion"])

    def test_filters_canary_fixtures_auto_allowed_sandbox_bypass_and_file_edit_recommendations(self):
        from harness_lib import prompt_log

        log_file = self.home / ".claude" / "harness" / "prompts" / "events.jsonl"

        # 1) HARNESS_PROMPT_LOG=off and canary fixture paths do not log to events.jsonl.
        canary_dir = self.tmp / "harness-gemini-canary-xyz123" / "fixture"
        canary_dir.mkdir(parents=True)
        for tool, args, extra_env in (
            ("run_command", {"CommandLine": "printf ok > shell-canary.txt"}, {"HARNESS_PROMPT_LOG": "off"}),
            ("write_file", {"Path": "patch-canary.txt", "Content": "ok\n"}, {}),
        ):
            payload = {"toolCall": {"name": tool, "args": args}, "cwd": str(canary_dir), "conversationId": "c1"}
            res = subprocess.run(
                [sys.executable, str(HOOKS / "gemini_pretool.py")],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=dict(self.env, **extra_env),
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(log_file.exists(), "canary fixture should not create events.jsonl")

        # 2) Clean single-step auto-allowed commands on BypassSandbox=True are NOT logged;
        #    non-allowed commands, chained commands, and ssh_vm commands ARE logged.
        for cmd in (
            "harness-work role start coder --ticket 5 --brief-file brief.md --json",
            "gh pr view 12 --repo rjeskuri/Harness",
            "jq .status state.json",
            "cd /tmp && git status",
            "ssh azureuser@198.51.100.11 'ps aux'",
        ):
            payload = {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd, "BypassSandbox": True}},
                "cwd": str(self.repo),
                "conversationId": "g-live",
            }
            res = subprocess.run(
                [sys.executable, str(HOOKS / "gemini_pretool.py")],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=self.env,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stderr)

        events = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        prefixes = [e["prefix"] for e in events]
        self.assertNotIn("harness-work role", prefixes)
        self.assertNotIn("gh pr", prefixes)
        self.assertIn("jq", prefixes)
        self.assertIn("git status", prefixes)
        self.assertIn("ssh", prefixes)

        # 3) Legacy noisy rows in events.jsonl (canary fixture + auto-allowed sandbox_bypass) are filtered by build_report,
        #    and file-edit guard denials never recommend adding filenames like pat.py to DEFAULT_ALLOW.
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": "2026-12-10T10:00:00Z", "cli": "gemini", "repo": "fixture", "session_id": "",
                "source": "pretool_deny", "tool": "write_file", "prefix": "patch-canary.txt",
                "shape_flags": [], "ask_first": False, "redacted_command": "patch-canary.txt",
                "reason": "branch_guard.py: main branch",
            }) + "\n")
            fh.write(json.dumps({
                "ts": "2026-12-10T10:00:01Z", "cli": "gemini", "repo": "AChanceForGlory", "session_id": "s2",
                "source": "sandbox_bypass", "tool": "run_command", "prefix": "harness-work role",
                "shape_flags": [], "ask_first": False, "redacted_command": "harness-work role start coder --ticket 5 --json",
                "reason": "BypassSandbox approval requested",
            }) + "\n")
            fh.write(json.dumps({
                "ts": "2026-12-10T10:00:02Z", "cli": "gemini", "repo": "HorseTrackBetting", "session_id": "s3",
                "source": "pretool_deny", "tool": "write_file", "prefix": "pat.py",
                "shape_flags": [], "ask_first": False, "redacted_command": "/repo/src/pat.py",
                "reason": "tests_first.py: write tests first",
            }) + "\n")

        report = prompt_log.build_report(days=30, path=log_file)
        cluster_keys = {(c["repo"], c["prefix"]) for c in report["clusters"]}
        self.assertNotIn(("fixture", "patch-canary.txt"), cluster_keys)
        self.assertNotIn(("AChanceForGlory", "harness-work role"), cluster_keys)
        pat_cluster = next(c for c in report["clusters"] if c["prefix"] == "pat.py")
        self.assertEqual(pat_cluster["cause"], "harness_guard_or_sandbox")
        self.assertFalse(pat_cluster["safe_to_auto_allow"])
        self.assertNotIn("DEFAULT_ALLOW", pat_cluster["suggestion"])

    def test_abs_bin_path_is_not_auto_allowed_and_gcloud_mutations_are_ask_first(self):
        from harness_lib import prompt_log

        venv_cmd = "/Users/test/Projects/HorseTrackBetting/.venv/bin/python -c 'print(1)'"
        self.assertFalse(prompt_log.is_auto_allowed(venv_cmd))
        ev = {
            "tool": "run_command",
            "prefix": "python",
            "shape_flags": ["abs_bin_path"],
            "ask_first": False,
            "redacted_command": venv_cmd,
        }
        cause, safe, suggestion = prompt_log.classify_event(ev)
        self.assertEqual(cause, "abs_bin_path")
        self.assertFalse(safe)
        self.assertIn("uv", suggestion)

        self.assertTrue(prompt_log.is_ask_first("gcloud projects create htb-nar-1211"))
        self.assertFalse(prompt_log.is_ask_first("gcloud projects list --configuration=horsetrack"))

    def test_scan_codex_approvals_correlates_logs_sqlite_and_rollout(self):
        import sqlite3
        import time
        from harness_lib import prompt_log

        codex_home = self.home / ".codex"
        sessions_dir = codex_home / "sessions" / "2026" / "12" / "16"
        sessions_dir.mkdir(parents=True)

        tid = "01a27c6f-6c14-7131-a7cf-f3036efd064e"
        exec_id = "exec-c9d21bed-54d6-4798-a3bb-455ba39ef7b7"
        now_ts = int(time.time())

        db = codex_home / "logs_2.sqlite"
        con = sqlite3.connect(str(db))
        con.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY, ts INTEGER, thread_id TEXT, target TEXT, feedback_log_body TEXT)")
        con.execute(
            "INSERT INTO logs (ts, thread_id, target, feedback_log_body) VALUES (?, ?, ?, ?)",
            (
                now_ts,
                tid,
                "codex_core::session::handlers",
                f'Submission thread_id={tid} operation="exec_approval" op=ExecApproval {{ id: "{exec_id}", decision: approved }}',
            ),
        )
        con.commit()
        con.close()

        rollout = sessions_dir / f"rollout-2026-12-16T10-20-06-{tid}.jsonl"
        rollout.write_text(
            json.dumps({
                "timestamp": "2026-12-16T04:30:35Z",
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "thread_id": tid,
                    "item": {
                        "type": "CommandExecution",
                        "id": exec_id,
                        "cwd": "file:///Users/test/Projects/HorseTrackBetting",
                        "command": ["/bin/zsh", "-lc", "uv run python -c 'import sys; print(1)'"],
                    },
                },
            }) + "\n",
            encoding="utf-8",
        )

        events = prompt_log.scan_codex_approvals(since_days=7, codex_home=codex_home)
        self.assertEqual(len(events), 1, events)
        ev = events[0]
        self.assertEqual(ev["cli"], "codex")
        self.assertEqual(ev["source"], "codex_exec_approval")
        self.assertEqual(ev["repo"], "HorseTrackBetting")
        self.assertEqual(ev["prefix"], "uv run")
        self.assertIn("chain_semi", ev["shape_flags"])
        self.assertIn("uv run python", ev["redacted_command"])


if __name__ == "__main__":
    unittest.main()
