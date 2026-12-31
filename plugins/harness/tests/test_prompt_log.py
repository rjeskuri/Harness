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
                reason="Codex exec_approval (approved)",
                source="codex_exec_approval",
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
        self.assertEqual(report["total_events"], 8)
        self.assertEqual(report["guard_refusals"], 1)

        clusters = report["clusters"]
        self.assertEqual(clusters[0]["count"], 3)
        self.assertEqual(clusters[0]["cause"], "vm_ssh_remote")
        self.assertIn("harness-compute", clusters[0]["suggestion"])

        chain_cluster = next(c for c in clusters if c["cause"] == "shell_metacharacter_chain")
        self.assertEqual(chain_cluster["count"], 2)

        jq_cluster = next(c for c in clusters if c["prefix"] == "jq")
        self.assertEqual(jq_cluster["count"], 2)

        ask_first = [c for c in clusters if c["cause"] == "ask_first_boundary"]
        self.assertEqual([c["sample_command"] for c in ask_first], ["gh secret set PROD_KEY"])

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
        # The owner is always asked before `allow`, by either name. `forget` and `init` have no such rule, so the
        # tool's name alone must not decide; being asked for them is no reason to allow them either.
        rows = (
            ("claude", "pretool_ask", 'harness-perms allow "make lint"', True),
            ("codex", "codex_exec_approval", 'plugins/harness/bin/harness-perms allow "make lint"', True),
            ("gemini", "pretool_ask", 'harness-perms forget "make lint"', False),
            ("claude", "notification", "harness-perms init", False),
        )
        self.seed(*((cli, source, "Harness", "Bash", command, "Approval requested") for cli, source, command, _ in rows))
        text, raw = self.perms_report()
        clusters = {c["sample_command"]: c for c in json.loads(raw)["clusters"]}
        advice = r"(?i)consider adding|DEFAULT_ALLOW|allow[-_ ]?(?:rule|list)|harness-perms (?:allow|sync)"
        for _, _, command, always_asks in rows:
            with self.subTest(command):
                self.assertIn(command, text)
                item = clusters[command]
                self.assertEqual(item["cause"] == "ask_first_boundary", always_asks, item)
                said = {key: value for key, value in item.items() if key not in ("sample_command", "prefix")}
                self.assertNotRegex(str(said), advice)
        # The plain text too, once the logged commands and their prefixes, which may name `allow`, are out of it.
        for item in clusters.values():
            text = text.replace(item["sample_command"], "").replace(f"`{item['prefix']}`", "", 1)
        self.assertNotRegex(text, advice)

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
        #    and a file-edit guard denial counts as a refusal, never as a prompt.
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

        refused = sum(e["source"] == "pretool_deny" for e in events) + 1  # and pat.py
        report = prompt_log.build_report(days=3650, path=log_file)
        cluster_keys = {(c["repo"], c["prefix"]) for c in report["clusters"]}
        self.assertNotIn(("fixture", "patch-canary.txt"), cluster_keys)
        self.assertNotIn(("AChanceForGlory", "harness-work role"), cluster_keys)
        self.assertNotIn("pat.py", {c["prefix"] for c in report["clusters"]})
        self.assertEqual(report["guard_refusals"], refused)

    def seed(self, *rows):
        """Write (cli, source, repo, tool, command, reason) rows straight to the log, as older versions left them."""
        from harness_lib import prompt_log
        from harness_lib.text import now_iso

        log_file = self.home / ".claude" / "harness" / "prompts" / "events.jsonl"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("w", encoding="utf-8") as fh:
            for cli, source, repo, tool, command, reason in rows:
                prefix, flags = prompt_log.analyze_command(command)
                fh.write(json.dumps({
                    "ts": now_iso(), "cli": cli, "repo": repo, "session_id": "s", "source": source, "tool": tool,
                    "prefix": prefix, "shape_flags": flags, "ask_first": prompt_log.is_ask_first(command, prefix),
                    "redacted_command": command, "reason": reason,
                }) + "\n")
        return log_file

    def perms_report(self):
        """(text, JSON text) of `harness-perms report`."""
        out = []
        for extra in ((), ("--json",)):
            res = subprocess.run([sys.executable, str(BIN / "harness-perms"), "report", *extra],
                                 capture_output=True, text=True, env=self.env, timeout=30)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            out.append(res.stdout)
        return out

    # Codex turns an "ask" into a denial, so its pretool_ask row is a refusal: nobody was asked.
    REFUSALS = (
        ("claude", "pretool_deny", "shop", "Bash", "refused-one --now", "branch_guard.py: main branch"),
        ("gemini", "pretool_deny", "blog", "run_command", "refused-two --now", "backup_gate.py: no backup"),
        ("codex", "pretool_deny", "shop", "Bash", "refused-three --now", "branch_guard.py: main branch"),
        ("codex", "pretool_ask", "blog", "Bash", "refused-four --now",
         "Codex cannot ask for approval. backup_gate.py: needs approval"),
    )
    # The self-test runs in its own scratch folder, its live turn in the checkout that is checked.
    SELF_TEST = (
        ("codex", "pretool_deny", "harness-codex-ab12cd34", "Bash",
         "touch /private/tmp/harness-codex-ab12cd34/shell-check.txt", "branch_guard.py: main branch"),
        ("codex", "pretool_deny", "shop", "apply_patch",
         "*** Begin Patch *** Add File: /private/tmp/harness-codex-ab12cd34/patch-check.txt +ok *** End Patch",
         "branch_guard.py: main branch"),
    )
    ASKED = (
        ("claude", "notification", "shop", "Bash", "terraform apply", "Claude needs your permission to use Bash"),
        ("gemini", "sandbox_bypass", "blog", "run_command", "rsync out/ host:/srv", "BypassSandbox approval requested"),
    )

    def test_the_report_puts_real_prompts_first(self):
        from harness_lib import prompt_log

        log_file = self.seed(*self.REFUSALS, *self.SELF_TEST, *self.ASKED)
        text, raw = self.perms_report()
        report = json.loads(raw)
        self.assertEqual(report["total_events"], 2)
        self.assertEqual(report["by_repo"], {"blog": 1, "shop": 1})
        self.assertEqual({(c["repo"], c["sample_command"], c["count"]) for c in report["clusters"]},
                         {("shop", "terraform apply", 1), ("blog", "rsync out/ host:/srv", 1)})
        self.assertEqual(report["guard_refusals"], 4)

        lines = text.strip().splitlines()
        self.assertRegex(lines[0], r"\b2\b")
        self.assertRegex(lines[-1], r"\b4\b")
        asked = "\n".join(lines[:-1])
        for shown in ("shop", "terraform apply", "blog", "rsync out/ host:/srv"):
            self.assertIn(shown, asked)
        for output in (text, raw):
            self.assertNotIn("refused-", output)
            self.assertNotIn("harness-codex-ab12cd34", output)

        summary = prompt_log.digest_summary(path=log_file)
        self.assertEqual((summary["total"], summary["guard_refusals"]), (2, 4))
        self.assertEqual({row["repo"] for row in summary["top"]}, {"shop", "blog"})

        # Nobody was asked: the refusals still get their one line, and none is listed.
        self.seed(*self.REFUSALS, *self.SELF_TEST)
        text, raw = self.perms_report()
        report = json.loads(raw)
        self.assertEqual((report["total_events"], report["clusters"], report["guard_refusals"]), (0, [], 4))
        self.assertRegex(text.strip().splitlines()[-1], r"\b4\b")
        self.assertNotIn("refused-", text)

    def test_every_way_of_asking_the_owner_counts_as_a_prompt(self):
        ways = (
            # A person's own `harness-codex` command is not a row of its self-test.
            ("claude", "notification", "harness-codex check --repo .", "Claude needs your permission to use Bash"),
            ("gemini", "pretool_ask", "asked1 --now", "backup_gate.py: needs approval"),
            ("gemini", "sandbox_bypass", "asked2 --now", "BypassSandbox approval requested"),
            ("codex", "codex_exec_approval", "asked3 --now", "Codex exec_approval (approved)"),
            ("gemini", "transcript", "asked4 --now", "BypassSandbox approval requested"),
        )
        self.seed(*((cli, source, "shop", "Bash", command, reason) for cli, source, command, reason in ways))
        report = json.loads(self.perms_report()[1])
        self.assertEqual({c["sample_command"] for c in report["clusters"]}, {way[2] for way in ways})
        self.assertEqual((report["total_events"], report["guard_refusals"]), (5, 0))

    def test_the_standup_and_the_digest_list_prompts_and_total_the_refusals(self):
        self.seed(*self.REFUSALS, *self.SELF_TEST, *self.ASKED)
        for tool in ("harness-standup", "harness-digest"):
            with self.subTest(tool=tool):
                res = subprocess.run([sys.executable, str(BIN / tool)], capture_output=True, text=True,
                                     env=dict(self.env, PATH="/usr/bin:/bin", HARNESS_NOTIFY_APP=""), timeout=60)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                section = res.stdout.partition("## Prompts")[2]
                for shown in ("shop", "terraform", "blog", "rsync"):
                    self.assertIn(shown, section)
                self.assertRegex(section, r"(?im)^.*(?:\b4\b.*refus|refus.*\b4\b)")
                self.assertNotIn("refused-", section)
                self.assertNotIn("harness-codex-ab12cd34", section)

    def test_no_advice_to_allow_a_command(self):
        self.seed(
            ("claude", "notification", "shop", "Bash", "wrangler deploy --env production", "Claude needs your permission"),
            ("codex", "codex_exec_approval", "shop", "Bash", "kubectl delete namespace shop", "Codex exec_approval (approved)"),
            ("gemini", "pretool_ask", "blog", "run_command", "frobnicate --all", "needs approval"),
        )
        for output in self.perms_report():
            for command in ("wrangler deploy", "kubectl delete", "frobnicate"):
                self.assertIn(command, output)
            self.assertNotRegex(output, r"(?i)consider adding|DEFAULT_ALLOW|allow[-_ ]?(?:rule|list)"
                                        r"|safe_to_auto_allow|harness-perms sync")

    def test_harness_bugs_commands_are_told_apart(self):
        from harness_lib import prompt_log

        log_file = self.home / ".claude" / "harness" / "prompts" / "events.jsonl"
        for command, prefix in (
            ('harness-bugs add "x"', "harness-bugs add"),
            ("harness-bugs list", "harness-bugs list"),
            ('harness-bugs add "the parser drops a line" --ticket 5', "harness-bugs add"),
        ):
            entry = prompt_log.record_prompt(
                "claude", repo="shop", cwd=str(self.repo), session_id="s", source="notification",
                command=command, reason="Claude needs your permission to use Bash", path=log_file,
            )
            self.assertEqual(entry["prefix"], prefix, command)
        report = json.loads(self.perms_report()[1])
        self.assertEqual({c["prefix"]: c["count"] for c in report["clusters"]},
                         {"harness-bugs add": 2, "harness-bugs list": 1})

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
        cause, suggestion = prompt_log.classify_event(ev)
        self.assertEqual(cause, "abs_bin_path")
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

    def test_multiword_allow_rules_and_quoted_operators_in_is_auto_allowed(self):
        from harness_lib import prompt_log

        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        try:
            perms_file = self.home / ".claude" / "harness" / "permissions.json"
            perms_file.parent.mkdir(parents=True, exist_ok=True)
            perms_file.write_text(
                json.dumps({"version": 1, "allow": ["make lint check"], "ask": [], "deny": []}),
                encoding="utf-8",
            )

            for allowed_cmd in (
                'gcloud compute instances list --format="table(name,zone)"',
                "gcloud compute instances describe vm-1 --zone us-central1-a",
                "gcloud compute ssh vm-1 --zone us-central1-a",
                "gcloud billing projects describe my-proj",
                "gcloud storage ls -lh gs://my-bucket/",
                "gcloud storage buckets list --format=json",
                "harness-manager list --json",
                "make lint check --strict",
                "python3 -c 'import json; print(1)'",
                'python3 -c "import json; print(1)"',
                "gh pr list --jq '.[] | .number'",
                'pgrep -af "foo|bar"',
                r'gh pr create --body "Fix \`foo\` and bar"',
                "git status &>/dev/null",
                "git status &>>out.log",
            ):
                with self.subTest(allowed=allowed_cmd):
                    self.assertTrue(prompt_log.is_auto_allowed(allowed_cmd), allowed_cmd)

            for ask_first_cmd in (
                "git -C /tmp/project push --force origin feature",
                "gh -R owner/project secret set PROD_KEY",
                "gh --repo=owner/project repo delete owner/project",
            ):
                with self.subTest(ask_first=ask_first_cmd):
                    self.assertTrue(prompt_log.is_ask_first(ask_first_cmd), ask_first_cmd)
                    self.assertFalse(prompt_log.is_auto_allowed(ask_first_cmd), ask_first_cmd)

            for prompted_cmd in (
                "make lint",
                "gcloud compute instances start vm-1 --zone us-central1-a",
                "gcloud projects create new-proj",
                "gh run view 123 --log-failed | tail -n 60",
                "git add -A && git status",
                "git status & wait",
                "cd /tmp && git status",
                'echo "$?"',
                'echo "$$"',
                'python3 -c "print($HOME)"',
                'python3 -c "print($(uname))"',
                'python3 -c "print(`uname`)"',
                "FOO=1 git status",
                "env git status",
                "ssh user@host 'ls'",
            ):
                with self.subTest(prompted=prompted_cmd):
                    self.assertFalse(prompt_log.is_auto_allowed(prompted_cmd), prompted_cmd)

            # Chained/expanding allowlisted commands classify consistently as shell_metacharacter_chain.
            for chained_cmd in (
                "gcloud storage ls -lh gs://my-bucket/ | head -n 40",
                "make lint check | tail -n 3",
                "git status & wait",
                'echo "$?"',
            ):
                with self.subTest(chained=chained_cmd):
                    prefix, flags = prompt_log.analyze_command(chained_cmd)
                    cause, _ = prompt_log.classify_event({
                        "tool": "run_command",
                        "prefix": prefix,
                        "shape_flags": flags,
                        "ask_first": False,
                        "redacted_command": chained_cmd,
                    })
                    self.assertEqual(cause, "shell_metacharacter_chain")

            # Multiline command: rejected by is_auto_allowed and preserved through logging -> build_report.
            log_file = self.home / ".claude" / "harness" / "prompts" / "events.jsonl"
            multiline_cmd = "gcloud storage ls\ngcloud compute instances start vm-1"
            self.assertFalse(prompt_log.is_auto_allowed(multiline_cmd))
            ml_entry = prompt_log.record_prompt(
                "gemini", repo="Harness", source="sandbox_bypass", tool="run_command",
                command=multiline_cmd, path=log_file,
            )
            self.assertTrue(ml_entry)
            ml_report = prompt_log.build_report(days=7, path=log_file)
            self.assertEqual(ml_report["total_events"], 1, ml_report)
            self.assertEqual(ml_report["clusters"][0]["cause"], "shell_metacharacter_chain")
            log_file.unlink()

            # record_prompt skips auto-allowed sandbox_bypass calls and records unallowed ones.
            log_file = self.home / ".claude" / "harness" / "prompts" / "events.jsonl"
            self.assertEqual(
                prompt_log.record_prompt(
                    "gemini", repo="Harness", source="sandbox_bypass", tool="run_command",
                    command='gcloud compute instances list --format="table(name,zone)"', path=log_file,
                ),
                {},
            )
            self.assertEqual(
                prompt_log.record_prompt(
                    "gemini", repo="Harness", source="sandbox_bypass", tool="run_command",
                    command="python3 -c 'import json; print(1)'", path=log_file,
                ),
                {},
            )
            kept = prompt_log.record_prompt(
                "gemini", repo="Harness", source="sandbox_bypass", tool="run_command",
                command="gcloud compute instances start vm-1 --zone us-central1-a", path=log_file,
            )
            self.assertTrue(kept)
            self.assertEqual(kept["prefix"], "gcloud compute")
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home

    def test_extract_primary_segment_respects_quotes_in_env_assignments(self):
        from harness_lib import prompt_log

        cases = (
            'HARNESS_TEST_CMD="ln -sfn /a/b node_modules && npm test -- {files}" harness-red reprove --worktree /tmp/wt',
            "HARNESS_TEST_CMD='[ -e node_modules ] || ln -s a b; vitest run {files}' harness-red reprove --worktree /tmp/wt",
            'HARNESS_TEST_CMD="ln -sfn a b\nnpm test" harness-red reprove --worktree /tmp/wt',
        )
        for cmd in cases:
            with self.subTest(cmd=cmd):
                prefix, _ = prompt_log.analyze_command(cmd)
                self.assertEqual(prefix, "harness-red reprove")
                self.assertFalse(prompt_log.is_auto_allowed(cmd))

    def test_repo_name_canonicalizes_cwd_case_variants(self):
        from unittest import mock
        from harness_lib import paths, prompt_log

        wt = self.tmp / "MixedCaseRepo" / ".claude" / "worktrees" / "t-1-demo"
        wt.mkdir(parents=True)
        self.assertEqual(prompt_log._repo_name("", str(wt)), "MixedCaseRepo")

        link = self.tmp / "alias-link"
        link.symlink_to(self.tmp / "MixedCaseRepo")
        self.assertEqual(prompt_log._repo_name("", str(link)), "MixedCaseRepo")

        lower_wt = Path(str(wt).replace("MixedCaseRepo", "mixedcaserepo"))
        if lower_wt.exists():
            self.assertEqual(prompt_log._repo_name("", str(lower_wt)), "MixedCaseRepo")

        # Deterministic PermissionError ancestor test: unlistable ancestor retains its spelling
        # while readable descendants still canonicalize on case-insensitive filesystems.
        real_listdir = os.listdir
        blocked_parent = str(self.tmp.parent)
        listed_dirs: list[str] = []

        def flaky_listdir(target):
            norm = os.path.normpath(str(target))
            listed_dirs.append(norm)
            if norm == os.path.normpath(blocked_parent):
                raise PermissionError(1, "Operation not permitted", str(target))
            return real_listdir(target)

        probe_target = str(lower_wt) if lower_wt.exists() else str(wt)
        with mock.patch("harness_lib.paths.os.listdir", side_effect=flaky_listdir):
            resolved = paths.canonical_path(probe_target)
        self.assertIn(os.path.normpath(str(self.tmp)), listed_dirs)
        self.assertIn("MixedCaseRepo", resolved)
        if lower_wt.exists():
            self.assertNotIn("mixedcaserepo", resolved)

    def test_scan_transcripts_parses_agy_planner_response_and_skips_full_and_allowed(self):
        from unittest import mock
        from harness_lib import prompt_log

        conv_id = "0bce2bd4-d1a5-4e8c-8d90-9b5c08110fa1"
        logs_dir = self.home / ".gemini" / "antigravity-cli" / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)

        planner_row_1 = {
            "step_index": 10,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-31T10:00:00Z",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": json.dumps("gcloud compute instances start vm-1 --zone us-central1-a"),
                        "BypassSandbox": "true",
                    },
                },
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": json.dumps("python3 -c 'import json; print(1)'"),
                        "BypassSandbox": "true",
                    },
                },
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": json.dumps("git status && ls"),
                        "BypassSandbox": "true",
                    },
                },
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": json.dumps("gcloud compute instances stop vm-1"),
                    },
                },
            ],
        }
        # Separate planner step retrying the same command must remain a distinct occurrence.
        planner_row_2 = {
            "step_index": 20,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-31T10:05:00Z",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": json.dumps("gcloud compute instances start vm-1 --zone us-central1-a"),
                        "BypassSandbox": "true",
                    },
                },
            ],
        }
        (logs_dir / "transcript.jsonl").write_text(
            json.dumps(planner_row_1) + "\n" + json.dumps(planner_row_2) + "\n",
            encoding="utf-8",
        )
        # Sibling transcript_full.jsonl with an extra entry must be skipped when transcript.jsonl exists.
        full_row = {
            "step_index": 11,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-31T10:01:00Z",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": json.dumps("curl https://example.com/from-full-only"),
                        "BypassSandbox": "true",
                    },
                },
            ],
        }
        (logs_dir / "transcript_full.jsonl").write_text(json.dumps(full_row) + "\n", encoding="utf-8")

        events = prompt_log.scan_transcripts(
            since_days=7,
            roots=[self.home / ".gemini" / "antigravity-cli" / "brain"],
        )
        cmds = [ev["redacted_command"] for ev in events]
        self.assertEqual(len(events), 3, events)
        self.assertEqual(sum("gcloud compute instances start" in c for c in cmds), 2, cmds)
        self.assertEqual(sum("git status && ls" in c for c in cmds), 1, cmds)
        self.assertFalse(any("python3 -c" in c for c in cmds), cmds)
        self.assertFalse(any("from-full-only" in c for c in cmds), cmds)
        for ev in events:
            self.assertEqual(ev["session_id"], conv_id)
            self.assertEqual(ev["cli"], "gemini")

        # Reconcile overlapping hook log + transcript scan: one hook event + two transcript calls
        # for the same command yields 2 total (not 3), keeping the hook event's real repo name.
        log_file = self.home / ".claude" / "harness" / "prompts" / "events.jsonl"
        prompt_log.record_prompt(
            "gemini",
            repo="RealRepo",
            session_id=conv_id,
            source="sandbox_bypass",
            tool="run_command",
            command="gcloud compute instances start vm-1 --zone us-central1-a",
            reason="BypassSandbox approval requested",
            path=log_file,
        )
        with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=events):
            merged = prompt_log.load_events(days=3650, include_transcripts=True, path=log_file)
        starts = [e for e in merged if "gcloud compute instances start" in e["redacted_command"]]
        self.assertEqual(len(starts), 2, starts)
        self.assertEqual(sum(e["repo"] == "RealRepo" for e in starts), 1, starts)
        self.assertEqual(sum(e["source"] == "transcript" for e in starts), 1, starts)

        # An expired transcript event outside the report window must NOT consume today's hook match.
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        today_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        old_iso = (now - dt.timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        log_file2 = self.home / ".claude" / "harness" / "prompts" / "events-cutoff.jsonl"
        prompt_log.record_prompt(
            "gemini",
            repo="RealRepo",
            session_id=conv_id,
            source="sandbox_bypass",
            tool="run_command",
            command="gcloud compute instances start vm-1 --zone us-central1-a",
            reason="BypassSandbox approval requested",
            ts=today_iso,
            path=log_file2,
        )
        base_tr = next(e for e in events if "gcloud compute instances start" in e["redacted_command"])
        cutoff_transcript = [dict(base_tr, ts=old_iso), dict(base_tr, ts=today_iso)]
        with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=cutoff_transcript):
            merged_7d = prompt_log.load_events(days=7, include_transcripts=True, path=log_file2)
        self.assertEqual(len(merged_7d), 1, merged_7d)
        self.assertEqual(merged_7d[0]["repo"], "RealRepo")

    def test_scan_codex_approvals_prefers_newest_logs_db_and_reads_patch_approval(self):
        import sqlite3
        import time
        from harness_lib import prompt_log

        codex_home = self.home / ".codex"
        sessions_dir = codex_home / "sessions" / "2026" / "12" / "31"
        sessions_dir.mkdir(parents=True)

        tid = "01a2cb5e-7c92-7af2-a10c-ca80124b1288"
        old_exec_id = "exec-00000000-0000-0000-0000-000000000009"
        exec_id = "exec-11111111-2222-3333-4444-555555555555"
        patch_id = "patch-66666666-7777-8888-9999-aaaaaaaaaaaa"
        now_ts = int(time.time())

        # Older logs_9.sqlite (lexically > logs_10.sqlite) holds a distinguishable row that must NOT win.
        con9 = sqlite3.connect(str(codex_home / "logs_9.sqlite"))
        con9.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY, ts INTEGER, thread_id TEXT, target TEXT, feedback_log_body TEXT)")
        con9.execute(
            "INSERT INTO logs (ts, thread_id, target, feedback_log_body) VALUES (?, ?, ?, ?)",
            (
                now_ts,
                tid,
                "codex_core::session::handlers",
                f'Submission thread_id={tid} operation="exec_approval" op=ExecApproval {{ id: "{old_exec_id}", decision: approved }}',
            ),
        )
        con9.commit()
        con9.close()

        # Newer logs_10.sqlite holds both an exec_approval and a patch_approval.
        con10 = sqlite3.connect(str(codex_home / "logs_10.sqlite"))
        con10.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY, ts INTEGER, thread_id TEXT, target TEXT, feedback_log_body TEXT)")
        con10.execute(
            "INSERT INTO logs (ts, thread_id, target, feedback_log_body) VALUES (?, ?, ?, ?)",
            (
                now_ts,
                tid,
                "codex_core::session::handlers",
                f'Submission thread_id={tid} operation="exec_approval" op=ExecApproval {{ id: "{exec_id}", decision: approved }}',
            ),
        )
        con10.execute(
            "INSERT INTO logs (ts, thread_id, target, feedback_log_body) VALUES (?, ?, ?, ?)",
            (
                now_ts,
                tid,
                "codex_core::session::handlers",
                f'Submission thread_id={tid} operation="patch_approval" op=PatchApproval {{ id: "{patch_id}", decision: approved }}',
            ),
        )
        con10.commit()
        con10.close()

        rollout = sessions_dir / f"rollout-2026-12-31T16-00-00-{tid}.jsonl"
        rollout.write_text(
            json.dumps({
                "timestamp": "2026-12-31T09:00:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "thread_id": tid,
                    "item": {
                        "type": "CommandExecution",
                        "id": exec_id,
                        "cwd": f"file://{self.repo}",
                        "command": ["/bin/zsh", "-lc", "jq .status state.json"],
                    },
                },
            }) + "\n",
            encoding="utf-8",
        )

        events = prompt_log.scan_codex_approvals(since_days=7, codex_home=codex_home)
        by_source = {ev["source"]: ev for ev in events}
        self.assertEqual(set(by_source), {"codex_exec_approval", "codex_patch_approval"}, events)
        self.assertEqual(by_source["codex_exec_approval"]["prefix"], "jq")
        self.assertEqual(by_source["codex_patch_approval"]["tool"], "apply_patch")
        self.assertEqual(by_source["codex_patch_approval"]["cli"], "codex")

    def test_scan_transcripts_skips_chunks_decodes_truncated_quotes_and_infers_repo(self):
        import datetime as dt
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            conv_id = "fcddad7c-6eab-4ebb-99f0-423be52a79e8"
            brain = self.home / ".gemini" / "antigravity-cli" / "brain"
            logs_dir = brain / conv_id / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            for sub in ("chunks/transcript", "chunks/transcript_full"):
                (logs_dir / sub).mkdir(parents=True)

            fake_proj = self.home / "Projects" / "OkinawaDream"
            fake_proj.mkdir(parents=True)
            # Compact agy transcripts can truncate long JSON-encoded CommandLine values mid-string,
            # including right after an escaped quote or before a chained `&&`.
            truncated_cmd = f'"node -e \'\\nimport {{ x }} from \\"{fake_proj}/src/index.ts\\";\\nconsole.log(x)'
            full_node_cmd = f'node -e \'\nimport {{ x }} from "{fake_proj}/src/index.ts";\nconsole.log(x)\'\n# extra trailing text beyond compact truncation'
            escaped_end_trunc = '"curl -s \\"https://example.com/api\\"'
            full_escaped_cmd = 'curl -s "https://example.com/api" --data-raw payload'
            truncated_chain = '"git diff -- README.md'
            full_chain_cmd = "git diff -- README.md && npm test"
            planner_row = json.dumps({
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-31T12:00:00Z",
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {
                            "BypassSandbox": "true",
                            "CommandLine": truncated_cmd,
                        },
                    },
                    {
                        "name": "run_command",
                        "args": {
                            "BypassSandbox": "true",
                            "CommandLine": truncated_cmd,
                        },
                    },
                    {
                        "name": "run_command",
                        "args": {
                            "BypassSandbox": "true",
                            "CommandLine": '"gcloud compute instances start vm-1 --zone us-central1-a"',
                        },
                    },
                    {
                        "name": "run_command",
                        "args": {
                            "BypassSandbox": "true",
                            "CommandLine": '"curl \'https://example.com/projects/demo?access_token=REDACTION_TEST\'"',
                        },
                    },
                    {
                        "name": "run_command",
                        "args": {
                            "BypassSandbox": "true",
                            "CommandLine": escaped_end_trunc,
                        },
                    },
                    {
                        "name": "run_command",
                        "args": {
                            "BypassSandbox": "true",
                            "CommandLine": escaped_end_trunc,
                        },
                    },
                    {
                        "name": "run_command",
                        "args": {
                            "BypassSandbox": "true",
                            "CommandLine": truncated_chain,
                        },
                    },
                    {
                        "name": "run_command",
                        "args": {
                            "BypassSandbox": "true",
                            "CommandLine": truncated_chain,
                        },
                    },
                ],
            }) + "\n"
            (logs_dir / "transcript.jsonl").write_text(planner_row, encoding="utf-8")
            (logs_dir / "transcript_full.jsonl").write_text(planner_row, encoding="utf-8")
            (logs_dir / "chunks" / "transcript" / "00000000.jsonl").write_text(planner_row, encoding="utf-8")
            (logs_dir / "chunks" / "transcript_full" / "00000000.jsonl").write_text(planner_row, encoding="utf-8")

            events = prompt_log.scan_transcripts(since_days=3650, roots=[brain])
            self.assertEqual(len(events), 8, events)
            by_prefix = {e["prefix"]: e for e in events}
            self.assertEqual(set(by_prefix), {"node", "gcloud compute", "curl", "git diff"}, events)
            self.assertEqual(by_prefix["node"]["repo"], "OkinawaDream")
            self.assertFalse(by_prefix["node"]["redacted_command"].startswith('"'))
            # Escaped quote at truncation edge decodes cleanly to `"` without a dangling `\`.
            escaped_ev = [e for e in events if "example.com/api" in e["redacted_command"]][0]
            self.assertEqual(escaped_ev["redacted_command"], 'curl -s "https://example.com/api"')
            # URLs with /projects/... must NEVER leak query params into repo name.
            url_ev = [e for e in events if "REDACTION_TEST" in e["redacted_command"] or "projects/demo" in e["redacted_command"]][0]
            self.assertEqual(url_ev["repo"], "unknown")
            self.assertNotIn("REDACTION_TEST", url_ev["repo"])

            # Legacy flat record with a quoted executable path keeps its real binary prefix.
            flat_file = brain / "flat.jsonl"
            flat_file.write_text(
                json.dumps({
                    "timestamp": "2026-12-31T12:00:00Z",
                    "tool": "run_command",
                    "args": {
                        "BypassSandbox": True,
                        "CommandLine": '"/Users/demo/Projects/Some Project/bin/tool" --version',
                    },
                }) + "\n",
                encoding="utf-8",
            )
            flat_events = prompt_log.scan_transcripts(since_days=3650, roots=[flat_file])
            self.assertEqual(len(flat_events), 1, flat_events)
            self.assertEqual(flat_events[0]["prefix"], "tool")

            # 1) A transcript event with no path hint inherits the real repo from same-session hook events,
            #    and `--repo` filtering matches the unfiltered aggregate count.
            # 2) One complete hook record reconciles 1-for-1 with one compact-truncated transcript copy
            #    (including escaped-quote edges and truncated auto-allow prefixes) without collapsing retries.
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            log_file = self.home / ".claude" / "harness" / "prompts" / "events-inherit.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="HorseTrackBetting",
                session_id=conv_id,
                source="sandbox_bypass",
                tool="run_command",
                command="gcloud compute instances stop vm-2 --zone asia-northeast1-b",
                ts=now_iso,
                path=log_file,
            )
            prompt_log.record_prompt(
                "gemini",
                repo="OkinawaDream",
                session_id=conv_id,
                source="sandbox_bypass",
                tool="run_command",
                command=full_node_cmd,
                ts=now_iso,
                path=log_file,
            )
            prompt_log.record_prompt(
                "gemini",
                repo="HorseTrackBetting",
                session_id=conv_id,
                source="sandbox_bypass",
                tool="run_command",
                command=full_escaped_cmd,
                ts=now_iso,
                path=log_file,
            )
            prompt_log.record_prompt(
                "gemini",
                repo="HorseTrackBetting",
                session_id=conv_id,
                source="sandbox_bypass",
                tool="run_command",
                command=full_chain_cmd,
                ts=now_iso,
                path=log_file,
            )
            fresh_events = [dict(e, ts=now_iso) for e in events]
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=fresh_events):
                report = prompt_log.build_report(days=7, include_transcripts=True, path=log_file)
                filtered = prompt_log.build_report(days=7, repo="HorseTrackBetting", include_transcripts=True, path=log_file)
            self.assertNotIn("unknown", report["by_repo"], report)
            # HorseTrackBetting: hook(stop) + start + curl_url + hook(escaped)+1 retry + hook(chain)+1 retry = 7
            # OkinawaDream: hook(full_node_cmd) + 1 retry = 2
            self.assertEqual(report["by_repo"], {"HorseTrackBetting": 7, "OkinawaDream": 2}, report)
            self.assertEqual(filtered["total_events"], report["by_repo"]["HorseTrackBetting"], filtered)

            # Two-pass reconciliation: an earlier truncated transcript must NOT steal a hook needed by a later exact match,
            # and a trailing `.` must not be stripped as a truncation marker.
            log_order = self.home / ".claude" / "harness" / "prompts" / "events-order.jsonl"
            for cmd in ("curl https://api.test/v1/items", "curl https://api.test/v1/items/extra"):
                prompt_log.record_prompt(
                    "gemini", repo="RealRepo", session_id="s-order", source="sandbox_bypass",
                    tool="run_command", command=cmd, ts=now_iso, path=log_order,
                )
            order_tr = [
                {
                    "ts": now_iso, "cli": "gemini", "repo": "RealRepo", "session_id": "s-order",
                    "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                    "ask_first": False, "redacted_command": "curl https://api.test/v1/items",
                    "reason": "BypassSandbox approval requested", "_truncated_command": True,
                },
                {
                    "ts": now_iso, "cli": "gemini", "repo": "RealRepo", "session_id": "s-order",
                    "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                    "ask_first": False, "redacted_command": "curl https://api.test/v1/items",
                    "reason": "BypassSandbox approval requested",
                },
            ]
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=order_tr):
                merged_order = prompt_log.load_events(days=7, include_transcripts=True, path=log_order)
            self.assertEqual(len(merged_order), 2, merged_order)

            log_dot = self.home / ".claude" / "harness" / "prompts" / "events-dot.jsonl"
            prompt_log.record_prompt(
                "gemini", repo="RealRepo", session_id="s-dot", source="sandbox_bypass",
                tool="run_command", command="curl https://example.com/apple.png", ts=now_iso, path=log_dot,
            )
            dot_tr = [{
                "ts": now_iso, "cli": "gemini", "repo": "RealRepo", "session_id": "s-dot",
                "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                "ask_first": False, "redacted_command": "curl https://example.com/app.",
                "reason": "BypassSandbox approval requested", "_truncated_command": True,
            }]
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=dot_tr):
                merged_dot = prompt_log.load_events(days=7, include_transcripts=True, path=log_dot)
            self.assertEqual(len(merged_dot), 2, merged_dot)

            # Longest-prefix-first reconciliation: overlapping truncated prefixes remain order-independent.
            log_overlap = self.home / ".claude" / "harness" / "prompts" / "events-overlap.jsonl"
            for cmd in ("curl https://api.test/v1/items/123", "curl https://api.test/v1/items/456"):
                prompt_log.record_prompt(
                    "gemini", repo="RealRepo", session_id="s-overlap", source="sandbox_bypass",
                    tool="run_command", command=cmd, ts=now_iso, path=log_overlap,
                )
            overlap_tr = [
                {
                    "ts": now_iso, "cli": "gemini", "repo": "RealRepo", "session_id": "s-overlap",
                    "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                    "ask_first": False, "redacted_command": "curl https://api.test/v1/items/",
                    "reason": "BypassSandbox approval requested", "_truncated_command": True,
                },
                {
                    "ts": now_iso, "cli": "gemini", "repo": "RealRepo", "session_id": "s-overlap",
                    "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                    "ask_first": False, "redacted_command": "curl https://api.test/v1/items/12",
                    "reason": "BypassSandbox approval requested", "_truncated_command": True,
                },
            ]
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=overlap_tr):
                merged_overlap = prompt_log.load_events(days=7, include_transcripts=True, path=log_overlap)
            self.assertEqual(len(merged_overlap), 2, merged_overlap)

            # Truncated JSON Unicode escapes (`\u00e9`) decode cleanly, and an unpaired high surrogate
            # truncated mid-emoji is dropped cleanly without UnicodeEncodeError.
            unicode_cmd, unicode_trunc = prompt_log._decode_agy_command('"curl https://example.com/caf\\u00e9/')
            self.assertTrue(unicode_trunc)
            self.assertEqual(unicode_cmd, "curl https://example.com/café/")
            surr_cmd, surr_trunc = prompt_log._decode_agy_command('"curl https://example.com/\\ud83d\\ude')
            self.assertTrue(surr_trunc)
            self.assertEqual(surr_cmd, "curl https://example.com/")
            surr_cmd.encode("utf-8")

    def test_expired_hook_does_not_suppress_current_transcript(self):
        import datetime as dt
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            now = dt.datetime.now(dt.timezone.utc)
            today_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            old_iso = (now - dt.timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            conv_id = "reverse-cutoff-session-1"
            cmd = "gcloud compute instances start vm-9 --zone us-central1-a"
            log_file = self.home / ".claude" / "harness" / "prompts" / "events-reverse-cutoff.jsonl"
            recorded = prompt_log.record_prompt(
                "gemini",
                repo="RealRepo",
                session_id=conv_id,
                source="sandbox_bypass",
                tool="run_command",
                command=cmd,
                ts=old_iso,
                path=log_file,
            )
            self.assertTrue(recorded)
            tr_event = {
                "ts": today_iso,
                "cli": "gemini",
                "repo": "RealRepo",
                "session_id": conv_id,
                "source": "transcript",
                "tool": "run_command",
                "prefix": "gcloud compute",
                "shape_flags": [],
                "ask_first": False,
                "redacted_command": cmd,
                "reason": "BypassSandbox approval requested",
            }
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=[tr_event]):
                merged = prompt_log.load_events(days=7, include_transcripts=True, path=log_file)
            self.assertEqual(len(merged), 1, merged)
            self.assertEqual(merged[0]["source"], "transcript")

    def test_multiline_quoted_mail_filename_and_readonly_gcloud(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # Single-line quoted python3 -c is auto-allowed, while multiline quoted python3 -c flags chain_newline.
            self.assertTrue(prompt_log.is_auto_allowed("python3 -c 'import json; print(1 | 2)'"))
            ml_py = "python3 -c '\nimport json\nprint(1)\n'"
            _, ml_flags = prompt_log.analyze_command(ml_py)
            self.assertIn("chain_newline", ml_flags)
            self.assertFalse(prompt_log.is_auto_allowed(ml_py))

            # Filenames containing `-mail.` must NOT trigger ask-first mail command detection,
            # even when classifying an older log entry that stored a stale ask_first=True flag.
            mail_test_cmd = "npm test -- tests/after-booking-mail.test.ts"
            self.assertFalse(prompt_log.is_ask_first(mail_test_cmd))
            cause, _ = prompt_log.classify_event({
                "tool": "run_command", "prefix": "npm test", "shape_flags": [], "ask_first": True,
                "redacted_command": mail_test_cmd,
            })
            self.assertNotEqual(cause, "ask_first_boundary")
            self.assertTrue(prompt_log.is_ask_first("echo hi | mail -s subject user@example.com"))
            self.assertTrue(prompt_log.is_ask_first("sendmail user@example.com < body.txt"))
            self.assertTrue(prompt_log.is_ask_first("cat body.txt && /usr/sbin/sendmail -t"))
            self.assertTrue(prompt_log.is_ask_first("timeout 30 mail -s subject user@example.com"))
            self.assertTrue(prompt_log.is_ask_first("echo user@example.com | xargs -n 1 mail -s subject"))
            self.assertTrue(prompt_log.is_ask_first("sudo /usr/sbin/sendmail -t"))
            self.assertTrue(prompt_log.is_ask_first("sudo -u root mail -s hi user@example.com"))
            self.assertTrue(prompt_log.is_ask_first("sudo -nu root mail -s hi user@example.com"))
            self.assertTrue(prompt_log.is_ask_first("sudo -nD /tmp mail -s hi user@example.com"))
            self.assertTrue(prompt_log.is_ask_first("sudo sh -c 'sendmail -t < /tmp/body'"))
            self.assertTrue(prompt_log.is_ask_first("bash -lc 'echo hi | mail -s hi user@example.com'"))
            self.assertTrue(prompt_log.is_ask_first("bash -euo pipefail -c 'echo hi | mail -s hi user@example.com'"))
            self.assertTrue(prompt_log.is_ask_first("bash -ce 'mail -s hi user@example.com'"))
            self.assertTrue(prompt_log.is_ask_first("eval mail -s hi user@example.com"))
            self.assertTrue(prompt_log.is_ask_first('eval "mail -s hi user@example.com"'))

            # Multiline command whose redaction collapsed newlines preserves its recorded ask_first boundary.
            ml_mail_log = self.home / ".claude" / "harness" / "prompts" / "events-ml-mail.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="Harness",
                source="sandbox_bypass",
                tool="run_command",
                command="git status\nmail -s hi user@example.com",
                path=ml_mail_log,
            )
            ml_report = prompt_log.build_report(days=7, path=ml_mail_log)
            self.assertEqual(ml_report["clusters"][0]["cause"], "ask_first_boundary", ml_report)

            # Newly added read-only gcloud inspection commands are auto-allowed.
            for ro_cmd in (
                "gcloud compute instances get-serial-port-output vm-1 --zone us-central1-a",
                "gcloud compute firewall-rules list --project my-proj",
                "gcloud compute firewall-rules describe allow-rdp",
                "gcloud billing projects list --billing-account 000000",
                "gcloud compute images list --project windows-cloud",
            ):
                with self.subTest(cmd=ro_cmd):
                    self.assertTrue(prompt_log.is_auto_allowed(ro_cmd), ro_cmd)

    def test_build_report_merges_case_variant_repo_names(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            log_file = self.home / ".claude" / "harness" / "prompts" / "events-case.jsonl"
            for repo_name in ("harness", "Harness", "horsetrackbetting", "HorseTrackBetting"):
                prompt_log.record_prompt(
                    "gemini",
                    repo=repo_name,
                    source="sandbox_bypass",
                    tool="run_command",
                    command="gcloud compute instances start vm-1 --zone us-central1-a",
                    path=log_file,
                )
            report = prompt_log.build_report(days=7, path=log_file)
            self.assertEqual(report["by_repo"], {"Harness": 2, "HorseTrackBetting": 2}, report)
            self.assertEqual(len(report["clusters"]), 2, report)

    def test_codex_round5_edge_cases(self):
        import datetime as dt
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1) Literal lone surrogates already decoded by the outer JSON parser must be sanitized
            # so text and JSON report formatting never raise UnicodeEncodeError.
            conv_id = "round5-surrogate-session"
            logs_dir = self.home / ".gemini" / "antigravity-cli" / "brain" / conv_id / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            rows = [
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": now_iso,
                    "tool_calls": [
                        {"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": '"curl x' + chr(0xD83D)}},
                        {"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": '"curl y\\ud83d"'}},
                        # 5) Raw planner command starting with a quoted executable must NOT be mistaken for truncated JSON.
                        {"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": '"git" status'}},
                    ],
                },
            ]
            (logs_dir / "transcript.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
            )
            tr_events = prompt_log.scan_transcripts(
                since_days=7, roots=[self.home / ".gemini" / "antigravity-cli" / "brain"]
            )
            self.assertEqual(len(tr_events), 2, tr_events)
            self.assertFalse(any("git" in ev["prefix"] for ev in tr_events), tr_events)
            log_file = self.home / ".claude" / "harness" / "prompts" / "events-r5.jsonl"
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=tr_events):
                report = prompt_log.build_report(days=7, include_transcripts=True, path=log_file)
            prompt_log.format_report_text(report).encode("utf-8")
            json.dumps(report, ensure_ascii=False).encode("utf-8")

            # 2) Child-shell options: combined -eoc with option arg, and --rcfile with value arg.
            self.assertTrue(prompt_log.is_ask_first("bash -eoc pipefail 'mail -s hi user@example.com'"))
            self.assertTrue(prompt_log.is_ask_first("bash --rcfile /dev/null -c 'mail -s hi user@example.com'"))

            # 3) uv run, gcloud compute ssh --command, and shell heredocs invoking mail/sendmail.
            for cmd in (
                "uv run sendmail -t < message.txt",
                "uv --directory /tmp run sendmail -t < message.txt",
                "gcloud compute ssh vm --command='sendmail -t < message.txt'",
                "bash <<'EOF'\nmail -s hi user@example.com\nEOF",
                "cat <<'EOF' | sh\nsendmail -t\nEOF",
            ):
                with self.subTest(cmd=cmd):
                    self.assertTrue(prompt_log.is_ask_first(cmd), cmd)
                    self.assertFalse(prompt_log.is_auto_allowed(cmd), cmd)
            # Non-shell heredoc mentioning mail stays non-ask-first.
            self.assertFalse(prompt_log.is_ask_first("cat <<'EOF' > notes.txt\nmail reminder\nEOF"))

            # 4) Redacted IP placeholder in `sudo -h <redacted-ip> mail ...` preserves ask_first_boundary.
            sudo_log = self.home / ".claude" / "harness" / "prompts" / "events-r5-sudo.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="Harness",
                source="sandbox_bypass",
                tool="run_command",
                command="sudo -h 192.0.2.1 mail -s hi user@example.com",
                path=sudo_log,
            )
            sudo_report = prompt_log.build_report(days=7, path=sudo_log)
            self.assertEqual(sudo_report["clusters"][0]["cause"], "ask_first_boundary", sudo_report)

            # 6) Compact truncation midway through a UUID or IPv4 still reconciles with the redacted hook record.
            rec_sess = "round5-redact-trunc-session"
            rec_log = self.home / ".claude" / "harness" / "prompts" / "events-r5-rec.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="Harness",
                session_id=rec_sess,
                source="sandbox_bypass",
                tool="run_command",
                command="curl https://192.168.10.25/api/jobs/12345678-1234-1234-1234-123456789abc",
                ts=now_iso,
                path=rec_log,
            )
            prompt_log.record_prompt(
                "gemini",
                repo="Harness",
                session_id=rec_sess,
                source="sandbox_bypass",
                tool="run_command",
                command="curl https://10.20.30.40/health",
                ts=now_iso,
                path=rec_log,
            )
            rec_logs_dir = self.home / ".gemini" / "antigravity-cli" / "brain" / rec_sess / ".system_generated" / "logs"
            rec_logs_dir.mkdir(parents=True)
            rec_rows = [
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": now_iso,
                    "tool_calls": [
                        {
                            "name": "run_command",
                            "args": {
                                "BypassSandbox": "true",
                                "CommandLine": '"curl https://192.168.10.25/api/jobs/12345678-1234...',
                            },
                        },
                        {
                            "name": "run_command",
                            "args": {
                                "BypassSandbox": "true",
                                "CommandLine": '"curl https://10.20.30',
                            },
                        },
                    ],
                }
            ]
            (rec_logs_dir / "transcript.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rec_rows) + "\n", encoding="utf-8"
            )
            rec_tr = prompt_log.scan_transcripts(
                since_days=7, roots=[self.home / ".gemini" / "antigravity-cli" / "brain" / rec_sess]
            )
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=rec_tr):
                merged_rec = prompt_log.load_events(days=7, include_transcripts=True, path=rec_log)
            self.assertEqual(len(merged_rec), 2, merged_rec)

            # 7) `sudo -D /tmp mail ...` reports prefix `mail`, not `tmp`.
            sudo_prefix, _ = prompt_log.analyze_command("sudo -D /tmp mail -s hi user@example.com")
            self.assertEqual(sudo_prefix, "mail")

    def test_codex_round6_edge_cases(self):
        import datetime as dt
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1) Compact truncation inside a quoted multiline password/secret must not leak subsequent lines.
            for raw_compact in (
                '"curl --password \\"first\\nsecond',
                '"TOOL_SECRET=\\"first\\nsecond',
            ):
                decoded, is_trunc = prompt_log._decode_agy_command(raw_compact)
                self.assertTrue(is_trunc)
                redacted = prompt_log.redact_text(decoded)
                self.assertNotIn("first", redacted, redacted)
                self.assertNotIn("second", redacted, redacted)
                self.assertIn("<redacted-secret>", redacted, redacted)
            # Complete quoted multiline password still preserves following arguments.
            full_pw = prompt_log.redact_text('curl --password "first\nsecond" https://example.org')
            self.assertEqual(full_pw, "curl --password <redacted-secret> https://example.org")

            # 2) Escaped lone surrogate mid-command must drop only the surrogate, preserving trailing ask-first command.
            mid_surr, mid_trunc = prompt_log._decode_agy_command('"curl x\\ud83d && mail -s hi user@example.com')
            self.assertTrue(mid_trunc)
            self.assertEqual(mid_surr, "curl x && mail -s hi user@example.com")
            self.assertTrue(prompt_log.is_ask_first(mid_surr))

            # 3) uv run global options (--color, --cache-dir) must still unwrap to sendmail.
            for uv_cmd in (
                "uv run --color never sendmail -t",
                "uv run --cache-dir /tmp/uv sendmail -t",
            ):
                with self.subTest(cmd=uv_cmd):
                    self.assertTrue(prompt_log.is_ask_first(uv_cmd), uv_cmd)
                    self.assertFalse(prompt_log.is_auto_allowed(uv_cmd), uv_cmd)

            # 4) gcloud compute ssh --command='bash -s' with mail heredoc is ask-first;
            # `bash parse.sh <<EOF\nmail reminder\nEOF` (file script, not stdin) is NOT ask-first.
            ssh_hd = "gcloud compute ssh vm --command='bash -s' <<EOF\nsendmail -t\nEOF"
            self.assertTrue(prompt_log.is_ask_first(ssh_hd))
            self.assertFalse(prompt_log.is_auto_allowed(ssh_hd))
            self.assertFalse(prompt_log.is_ask_first("bash parse.sh <<EOF\nmail reminder\nEOF"))

            # 5) Impossible UUID prefix (2026-12-31) or IPv4 prefix (999.1.2) must NOT reconcile against redacted hooks.
            bad_sess = "round6-bad-prefix-session"
            bad_log = self.home / ".claude" / "harness" / "prompts" / "events-r6-bad.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="Harness",
                session_id=bad_sess,
                source="sandbox_bypass",
                tool="run_command",
                command="curl https://example.com/jobs/12345678-1234-1234-1234-123456789abc",
                ts=now_iso,
                path=bad_log,
            )
            prompt_log.record_prompt(
                "gemini",
                repo="Harness",
                session_id=bad_sess,
                source="sandbox_bypass",
                tool="run_command",
                command="curl https://10.20.30.40/health",
                ts=now_iso,
                path=bad_log,
            )
            bad_tr = [
                {
                    "ts": now_iso,
                    "cli": "gemini",
                    "repo": "Harness",
                    "session_id": bad_sess,
                    "source": "transcript",
                    "tool": "run_command",
                    "prefix": "curl",
                    "shape_flags": [],
                    "ask_first": False,
                    "redacted_command": "curl https://example.com/jobs/2026-12-31",
                    "reason": "BypassSandbox approval requested",
                    "_truncated_command": True,
                },
                {
                    "ts": now_iso,
                    "cli": "gemini",
                    "repo": "Harness",
                    "session_id": bad_sess,
                    "source": "transcript",
                    "tool": "run_command",
                    "prefix": "curl",
                    "shape_flags": [],
                    "ask_first": False,
                    "redacted_command": "curl https://999.1.2",
                    "reason": "BypassSandbox approval requested",
                    "_truncated_command": True,
                },
            ]
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=bad_tr):
                merged_bad = prompt_log.load_events(days=7, include_transcripts=True, path=bad_log)
            self.assertEqual(len(merged_bad), 4, merged_bad)

            # 6) Redacted-prefix reconciliation must be order-independent regardless of hook order.
            for order_idx, cmds in enumerate((
                ("curl https://10.20.30.40/api", "curl https://example.com/api"),
                ("curl https://example.com/api", "curl https://10.20.30.40/api"),
            )):
                ord_sess = f"round6-order-{order_idx}"
                ord_log = self.home / ".claude" / "harness" / "prompts" / f"events-r6-ord-{order_idx}.jsonl"
                for c in cmds:
                    prompt_log.record_prompt(
                        "gemini",
                        repo="Harness",
                        session_id=ord_sess,
                        source="sandbox_bypass",
                        tool="run_command",
                        command=c,
                        ts=now_iso,
                        path=ord_log,
                    )
                ord_tr = [
                    {
                        "ts": now_iso,
                        "cli": "gemini",
                        "repo": "Harness",
                        "session_id": ord_sess,
                        "source": "transcript",
                        "tool": "run_command",
                        "prefix": "curl",
                        "shape_flags": [],
                        "ask_first": False,
                        "redacted_command": "curl https://10.20.30",
                        "reason": "BypassSandbox approval requested",
                        "_truncated_command": True,
                    },
                    {
                        "ts": now_iso,
                        "cli": "gemini",
                        "repo": "Harness",
                        "session_id": ord_sess,
                        "source": "transcript",
                        "tool": "run_command",
                        "prefix": "curl",
                        "shape_flags": [],
                        "ask_first": False,
                        "redacted_command": "curl https://",
                        "reason": "BypassSandbox approval requested",
                        "_truncated_command": True,
                    },
                ]
                with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=ord_tr):
                    merged_ord = prompt_log.load_events(days=7, include_transcripts=True, path=ord_log)
                self.assertEqual(len(merged_ord), 2, (order_idx, merged_ord))

            # 7) Session repo inheritance prefers hook events, allows unambiguous transcript-only sessions,
            # and does NOT guess when transcript events in the same session name conflicting repos.
            ambig_events = [
                {"ts": now_iso, "cli": "gemini", "repo": "RepoA", "session_id": "s-ambig", "source": "transcript",
                 "tool": "run_command", "prefix": "curl", "shape_flags": [], "ask_first": False,
                 "redacted_command": "curl https://a.example"},
                {"ts": now_iso, "cli": "gemini", "repo": "RepoB", "session_id": "s-ambig", "source": "transcript",
                 "tool": "run_command", "prefix": "curl", "shape_flags": [], "ask_first": False,
                 "redacted_command": "curl https://b.example"},
                {"ts": now_iso, "cli": "gemini", "repo": "unknown", "session_id": "s-ambig", "source": "transcript",
                 "tool": "run_command", "prefix": "curl", "shape_flags": [], "ask_first": False,
                 "redacted_command": "curl https://c.example"},
                {"ts": now_iso, "cli": "gemini", "repo": "RepoA", "session_id": "s-hook", "source": "transcript",
                 "tool": "run_command", "prefix": "curl", "shape_flags": [], "ask_first": False,
                 "redacted_command": "curl https://a.example"},
                {"ts": now_iso, "cli": "gemini", "repo": "RealHookRepo", "session_id": "s-hook", "source": "sandbox_bypass",
                 "tool": "run_command", "prefix": "curl", "shape_flags": [], "ask_first": False,
                 "redacted_command": "curl https://hook.example"},
                {"ts": now_iso, "cli": "gemini", "repo": "unknown", "session_id": "s-hook", "source": "transcript",
                 "tool": "run_command", "prefix": "curl", "shape_flags": [], "ask_first": False,
                 "redacted_command": "curl https://u.example"},
            ]
            with mock.patch("harness_lib.prompt_log.load_events", return_value=ambig_events):
                rep_ambig = prompt_log.build_report(days=7, path=self.tmp / "none.jsonl")
            self.assertEqual(
                rep_ambig["by_repo"],
                {"RepoA": 2, "RepoB": 1, "unknown": 1, "RealHookRepo": 2},
                rep_ambig,
            )

    def test_codex_round7_edge_cases(self):
        import datetime as dt
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1) Truncated multiline env secret must NOT leak second line into `prefix`.
            env_prefix, _ = prompt_log.analyze_command('TOOL_SECRET="first\nsecond')
            self.assertNotIn("second", env_prefix)
            self.assertNotIn("first", env_prefix)

            # 2) Backslash before newline or at truncation boundary must not break double-quoted redaction.
            self.assertEqual(
                prompt_log.redact_text('curl --password "first\nsecond\\'),
                "curl --password <redacted-secret>",
            )
            self.assertEqual(
                prompt_log.redact_text('curl --password "first\\\nsecond" https://example.org'),
                "curl --password <redacted-secret> https://example.org",
            )

            # 3) uv run short/index value flags (-w, --find-links) unwrap to sendmail.
            for uv_cmd in (
                "uv run -w requests sendmail -t",
                "uv run --find-links /tmp/wheels sendmail -t",
            ):
                with self.subTest(cmd=uv_cmd):
                    self.assertTrue(prompt_log.is_ask_first(uv_cmd), uv_cmd)
                    self.assertFalse(prompt_log.is_auto_allowed(uv_cmd), uv_cmd)

            # 4) bash /dev/stdin executes mail heredoc; bash - /dev/null does NOT.
            self.assertTrue(prompt_log.is_ask_first("bash /dev/stdin <<EOF\nmail -s hi user@example.com\nEOF"))
            self.assertFalse(prompt_log.is_ask_first("bash - /dev/null <<EOF\nmail reminder\nEOF"))

            # 5) Equal-length truncated prefixes must reconcile identically regardless of transcript order.
            eq_sess = "round7-eq-order"
            eq_log = self.home / ".claude" / "harness" / "prompts" / "events-r7-eq.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="Harness",
                session_id=eq_sess,
                source="sandbox_bypass",
                tool="run_command",
                command="curl https://10.20.30.40/api",
                ts=now_iso,
                path=eq_log,
            )
            eq_tr_a = {
                "ts": now_iso, "cli": "gemini", "repo": "RepoA", "session_id": eq_sess,
                "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                "ask_first": False, "redacted_command": "curl https://10.20.30",
                "reason": "BypassSandbox approval requested", "_truncated_command": True,
            }
            eq_tr_b = {
                "ts": now_iso, "cli": "gemini", "repo": "RepoB", "session_id": eq_sess,
                "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                "ask_first": False, "redacted_command": "curl https://20.30.40",
                "reason": "BypassSandbox approval requested", "_truncated_command": True,
            }
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=[eq_tr_a, eq_tr_b]):
                rep_fwd = prompt_log.build_report(days=7, repo="RepoB", include_transcripts=True, path=eq_log)
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=[eq_tr_b, eq_tr_a]):
                rep_rev = prompt_log.build_report(days=7, repo="RepoB", include_transcripts=True, path=eq_log)
            self.assertEqual(rep_fwd["total_events"], rep_rev["total_events"], (rep_fwd, rep_rev))

            # 6) Reconciled transcript repo evidence must NOT be lost before session inheritance.
            ev_sess = "round7-repo-evidence"
            ev_log = self.home / ".claude" / "harness" / "prompts" / "events-r7-ev.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="unknown",
                session_id=ev_sess,
                source="sandbox_bypass",
                tool="run_command",
                command="curl https://a.example",
                ts=now_iso,
                path=ev_log,
            )
            ev_tr = [
                {"ts": now_iso, "cli": "gemini", "repo": "RepoA", "session_id": ev_sess,
                 "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                 "ask_first": False, "redacted_command": "curl https://a.example",
                 "reason": "BypassSandbox approval requested"},
                {"ts": now_iso, "cli": "gemini", "repo": "RepoB", "session_id": ev_sess,
                 "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                 "ask_first": False, "redacted_command": "curl https://b.example",
                 "reason": "BypassSandbox approval requested"},
                {"ts": now_iso, "cli": "gemini", "repo": "unknown", "session_id": ev_sess,
                 "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                 "ask_first": False, "redacted_command": "curl https://c.example",
                 "reason": "BypassSandbox approval requested"},
            ]
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=ev_tr):
                rep_ev = prompt_log.build_report(days=7, include_transcripts=True, path=ev_log)
            self.assertNotEqual(rep_ev["by_repo"], {"RepoB": 3}, rep_ev)
            self.assertEqual(rep_ev["by_repo"], {"RepoB": 1, "unknown": 2}, rep_ev)

            # 7) Non-ASCII superscript digit (`²`) must not crash IPv4 prefix reconciliation.
            uni_sess = "round7-unicode-digit"
            uni_log = self.home / ".claude" / "harness" / "prompts" / "events-r7-uni.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="Harness",
                session_id=uni_sess,
                source="sandbox_bypass",
                tool="run_command",
                command="curl https://10.20.30.40/api",
                ts=now_iso,
                path=uni_log,
            )
            uni_tr = [{
                "ts": now_iso, "cli": "gemini", "repo": "Harness", "session_id": uni_sess,
                "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                "ask_first": False, "redacted_command": "curl https://²",
                "reason": "BypassSandbox approval requested", "_truncated_command": True,
            }]
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=uni_tr):
                merged_uni = prompt_log.load_events(days=7, include_transcripts=True, path=uni_log)
            self.assertEqual(len(merged_uni), 2, merged_uni)

            # 8) 1,050 repeated matching truncated prefixes in one session must not hit RecursionError.
            big_sess = "round7-large-bipartite"
            big_log = self.home / ".claude" / "harness" / "prompts" / "events-r7-big.jsonl"
            big_lines = []
            big_tr = []
            for n in range(1050):
                big_lines.append(json.dumps({
                    "ts": now_iso, "cli": "gemini", "repo": "Harness", "session_id": big_sess,
                    "source": "sandbox_bypass", "tool": "run_command", "prefix": "curl",
                    "shape_flags": [], "ask_first": False,
                    "redacted_command": f"curl https://example.com/item/{n}",
                    "reason": "BypassSandbox approval requested",
                }))
                big_tr.append({
                    "ts": now_iso, "cli": "gemini", "repo": "Harness", "session_id": big_sess,
                    "source": "transcript", "tool": "run_command", "prefix": "curl",
                    "shape_flags": [], "ask_first": False,
                    "redacted_command": "curl https://example.com/item/",
                    "reason": "BypassSandbox approval requested", "_truncated_command": True,
                })
            big_log.parent.mkdir(parents=True, exist_ok=True)
            big_log.write_text("\n".join(big_lines) + "\n", encoding="utf-8")
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=big_tr):
                merged_big = prompt_log.load_events(days=7, include_transcripts=True, path=big_log)
            self.assertEqual(len(merged_big), 1050)

    def test_codex_round8_edge_cases(self):
        import datetime as dt
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1) Empty secret env assignment (`GH_TOKEN= `) must NOT consume the following token or assignment.
            self.assertEqual(prompt_log.analyze_command("GH_TOKEN= git status")[0], "git status")
            red_empty = prompt_log.redact_text('GH_TOKEN= TOOL_SECRET="first\nsecond', shell_command=True)
            self.assertNotIn("first", red_empty, red_empty)
            self.assertNotIn("second", red_empty, red_empty)
            self.assertEqual(red_empty, "GH_TOKEN= TOOL_SECRET=<redacted-secret>")
            red_full = prompt_log.redact_text('GH_TOKEN= TOOL_SECRET="first\\\nsecond" git status', shell_command=True)
            self.assertEqual(red_full, "GH_TOKEN= TOOL_SECRET=<redacted-secret> git status")
            self.assertEqual(prompt_log.analyze_command('GH_TOKEN= TOOL_SECRET="first\\\nsecond" git status')[0], "git status")

            # 2) uv run --config-settings (plural alias) still unwraps to sendmail.
            uv_plural = "uv run --config-settings build-dir=build sendmail -t"
            self.assertTrue(prompt_log.is_ask_first(uv_plural))
            self.assertFalse(prompt_log.is_auto_allowed(uv_plural))

            # 3) Identically-redacted compact truncated commands from different repos reconcile deterministically.
            det_sess = "round8-exact-trunc-order"
            det_log = self.home / ".claude" / "harness" / "prompts" / "events-r8-det.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="Harness",
                session_id=det_sess,
                source="sandbox_bypass",
                tool="run_command",
                command='curl --password "test dummy"',
                ts=now_iso,
                path=det_log,
            )
            det_a = {
                "ts": now_iso, "cli": "gemini", "repo": "RepoA", "session_id": det_sess,
                "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                "ask_first": False, "redacted_command": "curl --password <redacted-secret>",
                "reason": "BypassSandbox approval requested", "_truncated_command": True,
            }
            det_b = {
                "ts": now_iso, "cli": "gemini", "repo": "RepoB", "session_id": det_sess,
                "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                "ask_first": False, "redacted_command": "curl --password <redacted-secret>",
                "reason": "BypassSandbox approval requested", "_truncated_command": True,
            }
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=[det_a, det_b]):
                rep_fwd = prompt_log.build_report(days=7, include_transcripts=True, path=det_log)
            with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=[det_b, det_a]):
                rep_rev = prompt_log.build_report(days=7, include_transcripts=True, path=det_log)
            self.assertEqual(rep_fwd["by_repo"], rep_rev["by_repo"], (rep_fwd, rep_rev))

            # 4) Piped here-string into stdin-reading shell detects ask-first mail command.
            self.assertTrue(prompt_log.is_ask_first("cat <<< 'mail -s hi user@example.com' | bash /dev/stdin"))

    def test_codex_round9_edge_cases(self):
        import datetime as dt
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1) Assignments with whitespace on one side of `=` must still redact while empty `GH_TOKEN= ` stays intact.
            self.assertEqual(prompt_log.redact_text('password= "DEMO_VALUE"'), "password= <redacted-secret>")
            self.assertEqual(prompt_log.redact_text("API_KEY =DEMO_VALUE"), "API_KEY =<redacted-secret>")
            self.assertEqual(prompt_log.redact_text("API_KEY = DEMO_VALUE"), "API_KEY = <redacted-secret>")
            self.assertEqual(prompt_log.analyze_command("GH_TOKEN= git status")[0], "git status")

            # 2) Same-command/repo/ts events differing in ask_first/shape_flags reconcile deterministically and preserve ask_first.
            eq_sess = "round9-ask-order"
            eq_log = self.home / ".claude" / "harness" / "prompts" / "events-r9-ask.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="Workspace",
                session_id=eq_sess,
                source="sandbox_bypass",
                tool="run_command",
                command="/bin/echo mail -s hi user@example.com",
                ts=now_iso,
                path=eq_log,
            )
            tr_plain = {
                "ts": now_iso, "cli": "gemini", "repo": "Workspace", "session_id": eq_sess,
                "source": "transcript", "tool": "run_command", "prefix": "echo",
                "shape_flags": ["abs_bin_path"], "ask_first": False,
                "redacted_command": "/bin/echo mail -s hi user@example.com",
                "reason": "BypassSandbox approval requested",
            }
            tr_ml = {
                "ts": now_iso, "cli": "gemini", "repo": "Workspace", "session_id": eq_sess,
                "source": "transcript", "tool": "run_command", "prefix": "echo",
                "shape_flags": ["abs_bin_path", "chain_newline"], "ask_first": True,
                "redacted_command": "/bin/echo mail -s hi user@example.com",
                "reason": "BypassSandbox approval requested",
            }
            for seq in ([tr_plain, tr_ml], [tr_ml, tr_plain]):
                with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=seq):
                    rep = prompt_log.build_report(days=7, include_transcripts=True, path=eq_log)
                causes = sorted((c["cause"], c["count"]) for c in rep["clusters"])
                self.assertEqual(causes, [("abs_bin_path", 1), ("ask_first_boundary", 1)], rep)

            # 3) RepoB hook + RepoA/RepoB identically redacted transcripts matches RepoB to RepoB (keeping RepoA).
            rep_sess = "round9-repo-affinity"
            rep_log = self.home / ".claude" / "harness" / "prompts" / "events-r9-repo.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="RepoB",
                session_id=rep_sess,
                source="sandbox_bypass",
                tool="run_command",
                command="curl --password dummy",
                ts=now_iso,
                path=rep_log,
            )
            tr_a = {
                "ts": now_iso, "cli": "gemini", "repo": "RepoA", "session_id": rep_sess,
                "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                "ask_first": False, "redacted_command": "curl --password <redacted-secret>",
                "reason": "BypassSandbox approval requested",
            }
            tr_b = {
                "ts": now_iso, "cli": "gemini", "repo": "RepoB", "session_id": rep_sess,
                "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                "ask_first": False, "redacted_command": "curl --password <redacted-secret>",
                "reason": "BypassSandbox approval requested",
            }
            for seq in ([tr_a, tr_b], [tr_b, tr_a]):
                with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=seq):
                    rep_aff = prompt_log.build_report(days=7, include_transcripts=True, path=rep_log)
                self.assertEqual(rep_aff["by_repo"], {"RepoA": 1, "RepoB": 1}, rep_aff)

            # 3b) Case-variant transcript repos (`RepoA` vs `repoa`) with unknown hook prefer mixed-case deterministically.
            case_sess = "round9-case-order"
            case_log = self.home / ".claude" / "harness" / "prompts" / "events-r9-case.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="unknown",
                session_id=case_sess,
                source="sandbox_bypass",
                tool="run_command",
                command="curl --password dummy",
                ts=now_iso,
                path=case_log,
            )
            tr_upper = dict(tr_a, session_id=case_sess, repo="RepoA")
            tr_lower = dict(tr_a, session_id=case_sess, repo="repoa")
            for seq in ([tr_upper, tr_lower], [tr_lower, tr_upper]):
                with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=seq):
                    rep_case = prompt_log.build_report(days=7, include_transcripts=True, path=case_log)
                self.assertEqual(rep_case["by_repo"], {"RepoA": 2}, rep_case)

            # 4) Piped here-string into subshell running stdin-reading shell detects mail, while unrelated `; bash` does not.
            self.assertTrue(prompt_log.is_ask_first("cat <<< 'mail -s hi user@example.com' | (bash /dev/stdin)"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail reminder' | (echo a); bash /dev/stdin"))

    def test_codex_round10_edge_cases(self):
        import datetime as dt
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1) One-sided whitespace inside quoted args (`curl --data 'password= DEMO_VALUE'`) must still redact,
            # while empty shell env assignments (`GH_TOKEN= git status`, `GH_TOKEN= TOOL_SECRET="a\nb`) stay intact.
            self.assertEqual(
                prompt_log.redact_text("curl --data 'password= DEMO_VALUE' https://example.org"),
                "curl --data 'password= <redacted-secret>' https://example.org",
            )
            self.assertEqual(prompt_log.analyze_command("GH_TOKEN= git status")[0], "git status")
            self.assertEqual(
                prompt_log.redact_text('GH_TOKEN= TOOL_SECRET="first\nsecond', shell_command=True),
                "GH_TOKEN= TOOL_SECRET=<redacted-secret>",
            )

            # 2) Truncated reconciliation prefers same-repo and same-ask_first affinity even when a weaker candidate sorts earlier.
            tr_sess = "round10-trunc-affinity"
            tr_log = self.home / ".claude" / "harness" / "prompts" / "events-r10-aff.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="RepoB",
                session_id=tr_sess,
                source="sandbox_bypass",
                tool="run_command",
                command="curl https://example.com/long-endpoint",
                ts=now_iso,
                path=tr_log,
            )
            t_a = {
                "ts": now_iso, "cli": "gemini", "repo": "RepoA", "session_id": tr_sess,
                "source": "transcript", "tool": "run_command", "prefix": "curl", "shape_flags": [],
                "ask_first": False, "redacted_command": "curl https://example.com/long",
                "reason": "BypassSandbox approval requested", "_truncated_command": True,
            }
            t_b = dict(t_a, repo="RepoB")
            for seq in ([t_a, t_b], [t_b, t_a]):
                with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=seq):
                    rep_aff = prompt_log.build_report(days=7, include_transcripts=True, path=tr_log)
                self.assertEqual(rep_aff["by_repo"], {"RepoA": 1, "RepoB": 1}, rep_aff)

            # 2b) Truncated RepoA/repoa with differing ask_first preserves ask_first_boundary in both orders.
            ask_sess = "round10-trunc-ask"
            ask_log = self.home / ".claude" / "harness" / "prompts" / "events-r10-ask.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="RepoA",
                session_id=ask_sess,
                source="sandbox_bypass",
                tool="run_command",
                command="/bin/echo mail -s hi user@example.com --extra",
                ts=now_iso,
                path=ask_log,
            )
            ta_ml = {
                "ts": now_iso, "cli": "gemini", "repo": "RepoA", "session_id": ask_sess,
                "source": "transcript", "tool": "run_command", "prefix": "echo",
                "shape_flags": ["abs_bin_path", "chain_newline"], "ask_first": True,
                "redacted_command": "/bin/echo mail -s hi user@example.com",
                "reason": "BypassSandbox approval requested", "_truncated_command": True,
            }
            ta_plain = {
                "ts": now_iso, "cli": "gemini", "repo": "repoa", "session_id": ask_sess,
                "source": "transcript", "tool": "run_command", "prefix": "echo",
                "shape_flags": ["abs_bin_path"], "ask_first": False,
                "redacted_command": "/bin/echo mail -s hi user@example.com",
                "reason": "BypassSandbox approval requested", "_truncated_command": True,
            }
            for seq in ([ta_ml, ta_plain], [ta_plain, ta_ml]):
                with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=seq):
                    rep_ask = prompt_log.build_report(days=7, include_transcripts=True, path=ask_log)
                causes = sorted((c["cause"], c["count"]) for c in rep_ask["clusters"])
                self.assertEqual(causes, [("abs_bin_path", 1), ("ask_first_boundary", 1)], rep_ask)

            # 3) Pipelines continuing past a subshell detect ask-first; `; (bash /dev/stdin)` does not.
            self.assertTrue(prompt_log.is_ask_first("cat <<< 'mail demo' | (cat) | (bash /dev/stdin)"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | (cat); (bash /dev/stdin)"))

            # 4) Redirected subshell stdin (`</dev/null`) does NOT read piped here-string as script.
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail reminder' | (bash /dev/stdin </dev/null)"))

    def test_codex_round11_edge_cases(self):
        import datetime as dt
        from itertools import permutations
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1) Base64-padded secret value (`GH_TOKEN=DEMO_VALUE==`) must redact cleanly.
            self.assertEqual(
                prompt_log.redact_text("GH_TOKEN=DEMO_VALUE== git status"),
                "GH_TOKEN=<redacted-secret> git status",
            )

            # 2) Quoted `&` inside URL query string must NOT trick empty-env check (`password= DEMO_VALUE`).
            self.assertEqual(
                prompt_log.redact_text("curl --data 'user=demo&password= DEMO_VALUE'"),
                "curl --data 'user=demo&password= <redacted-secret>'",
            )

            # 3) `env GH_TOKEN= git status` preserves `git status` prefix (empty env assignment behind `env`).
            self.assertEqual(prompt_log.analyze_command("env GH_TOKEN= git status")[0], "git status")

            # 4) SPFA cost-improving eviction: hooks [A, B] + identical truncated [A, A, B] -> {A: 2, B: 1}
            # for every permutation of hooks and transcripts (and ask_first never double-counts).
            c_base = "curl https://example.com/long"
            ev_sess = "round11-evict-repo"
            hook_recs = [
                ("RepoA", c_base + "-endpoint"),
                ("RepoB", c_base + "-endpoint"),
            ]
            tr_specs = [
                ("RepoA", c_base),
                ("RepoA", c_base),
                ("RepoB", c_base),
            ]
            for h_idx, h_perm in enumerate(permutations(hook_recs)):
                h_log = self.home / ".claude" / "harness" / "prompts" / f"events-r11-repo-{h_idx}.jsonl"
                for h_repo, h_cmd in h_perm:
                    prompt_log.record_prompt(
                        "gemini", repo=h_repo, session_id=ev_sess, source="sandbox_bypass",
                        tool="run_command", command=h_cmd, ts=now_iso, path=h_log,
                    )
                for t_perm in permutations(tr_specs):
                    trs = [
                        {
                            "ts": now_iso, "cli": "gemini", "repo": tr_repo, "session_id": ev_sess,
                            "source": "transcript", "tool": "run_command", "prefix": "curl",
                            "shape_flags": [], "ask_first": False, "redacted_command": tr_cmd,
                            "reason": "BypassSandbox approval requested", "_truncated_command": True,
                        }
                        for tr_repo, tr_cmd in t_perm
                    ]
                    with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=trs):
                        rep = prompt_log.build_report(days=7, include_transcripts=True, path=h_log)
                    self.assertEqual(rep["by_repo"], {"RepoA": 2, "RepoB": 1}, (h_perm, t_perm, rep))

            ask_sess = "round11-evict-ask"
            f_cmd = "/bin/echo mail demo"
            t_cmd = "/bin/echo\nmail demo"
            ask_log = self.home / ".claude" / "harness" / "prompts" / "events-r11-ask.jsonl"
            for h_cmd in (f_cmd + " --extra", t_cmd + " --extra"):
                prompt_log.record_prompt(
                    "gemini", repo="RepoA", session_id=ask_sess, source="sandbox_bypass",
                    tool="run_command", command=h_cmd, ts=now_iso, path=ask_log,
                )
            ask_trs = [
                {
                    "ts": now_iso, "cli": "gemini", "repo": "RepoA", "session_id": ask_sess,
                    "source": "transcript", "tool": "run_command", "prefix": "echo",
                    "shape_flags": ["abs_bin_path"], "ask_first": False, "redacted_command": f_cmd,
                    "reason": "BypassSandbox approval requested", "_truncated_command": True,
                },
                {
                    "ts": now_iso, "cli": "gemini", "repo": "RepoA", "session_id": ask_sess,
                    "source": "transcript", "tool": "run_command", "prefix": "echo",
                    "shape_flags": ["abs_bin_path"], "ask_first": False, "redacted_command": f_cmd,
                    "reason": "BypassSandbox approval requested", "_truncated_command": True,
                },
                {
                    "ts": now_iso, "cli": "gemini", "repo": "RepoA", "session_id": ask_sess,
                    "source": "transcript", "tool": "run_command", "prefix": "echo",
                    "shape_flags": ["abs_bin_path", "chain_newline"], "ask_first": True, "redacted_command": f_cmd,
                    "reason": "BypassSandbox approval requested", "_truncated_command": True,
                },
            ]
            for seq in permutations(ask_trs):
                with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=list(seq)):
                    rep_a = prompt_log.build_report(days=7, include_transcripts=True, path=ask_log)
                causes = sorted((c["cause"], c["count"]) for c in rep_a["clusters"])
                self.assertEqual(causes, [("abs_bin_path", 2), ("ask_first_boundary", 1)], rep_a)

            # 5) FD 3 redirection leaves stdin connected; subshell-wrapped source feeds pipe;
            # trailing `</dev/null` on subshell disconnects stdin.
            self.assertTrue(prompt_log.is_ask_first("cat <<< 'mail demo' | (bash /dev/stdin 3</dev/null)"))
            self.assertTrue(prompt_log.is_ask_first("(cat <<< 'mail demo') | (bash /dev/stdin)"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | (bash /dev/stdin) </dev/null"))

    def test_codex_round12_edge_cases(self):
        import datetime as dt
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1) ANSI-C quoted secret (`GH_TOKEN=$'DEMO_VALUE=='`) must redact the full value.
            self.assertEqual(
                prompt_log.redact_text("GH_TOKEN=$'DEMO_VALUE==' git status", shell_command=True),
                "GH_TOKEN=<redacted-secret> git status",
            )
            self.assertEqual(
                prompt_log.redact_text("curl --password $'DEMO_VALUE==' https://example.org", shell_command=True),
                "curl --password <redacted-secret> https://example.org",
            )

            # 2) Free-form approval `reason="password= DEMO_VALUE"` must redact (empty-env exemption is command-only).
            reason_log = self.home / ".claude" / "harness" / "prompts" / "events-r12-reason.jsonl"
            prompt_log.record_prompt(
                "gemini",
                repo="Harness",
                source="sandbox_bypass",
                tool="run_command",
                command="curl https://example.org",
                reason="password= DEMO_VALUE",
                ts=now_iso,
                path=reason_log,
            )
            reason_rep = prompt_log.build_report(days=7, path=reason_log)
            self.assertNotIn("DEMO_VALUE", json.dumps(reason_rep))
            self.assertIn("<redacted-secret>", reason_rep["clusters"][0]["sample_reason"])

            # 3) Subshell-wrapped pipeline and multiline heredoc feeding `(bash /dev/stdin)` detect ask-first.
            self.assertTrue(prompt_log.is_ask_first("(cat <<< 'mail demo' | cat) | (bash /dev/stdin)"))
            self.assertTrue(prompt_log.is_ask_first("(cat <<'END'\nmail demo\nEND\n) | (bash /dev/stdin)"))

            # 4) `2>&1 0</dev/null` after subshell does NOT stop at `&` in `2>&1`, so stdin is recognized as redirected.
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | (bash /dev/stdin) 2>&1 0</dev/null"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | (bash /dev/stdin) 0</dev/null 2>&1"))

            # 5) Conflicting hook repos [RepoA, RepoB] in one session must NOT inherit first hook onto `unknown`.
            conf_sess = "round12-conflicting-hooks"
            for h_idx, hook_repos in enumerate((("RepoA", "RepoB"), ("RepoB", "RepoA"))):
                conf_log = self.home / ".claude" / "harness" / "prompts" / f"events-r12-conf-{h_idx}.jsonl"
                for hr in hook_repos:
                    prompt_log.record_prompt(
                        "gemini", repo=hr, session_id=conf_sess, source="sandbox_bypass",
                        tool="run_command", command="curl https://example.com/long-endpoint",
                        ts=now_iso, path=conf_log,
                    )
                conf_trs = [
                    {
                        "ts": now_iso, "cli": "gemini", "repo": tr_r, "session_id": conf_sess,
                        "source": "transcript", "tool": "run_command", "prefix": "curl",
                        "shape_flags": [], "ask_first": False,
                        "redacted_command": "curl https://example.com/long",
                        "reason": "BypassSandbox approval requested", "_truncated_command": True,
                    }
                    for tr_r in ("RepoA", "RepoB", "unknown")
                ]
                with mock.patch("harness_lib.prompt_log.scan_transcripts", return_value=conf_trs):
                    rep_conf = prompt_log.build_report(days=7, include_transcripts=True, path=conf_log)
                self.assertEqual(rep_conf["by_repo"], {"RepoA": 1, "RepoB": 1, "unknown": 1}, rep_conf)

            # 6) `env -- GH_TOKEN= git status` skips env assignment after `--` and reports prefix `git status`.
            self.assertEqual(prompt_log.analyze_command("env -- GH_TOKEN= git status")[0], "git status")

    def test_codex_round13_edge_cases(self):
        import datetime as dt
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1) Single-padded base64 and `=`-containing secrets in free-form reasons must redact completely.
            for raw_reason in ("password= YWJjZGU=", "password= foo=bar"):
                r_log = self.home / ".claude" / "harness" / "prompts" / f"events-r13-{hash(raw_reason) & 0xffff}.jsonl"
                prompt_log.record_prompt(
                    "gemini",
                    repo="Harness",
                    source="sandbox_bypass",
                    tool="run_command",
                    command="curl https://example.org",
                    reason=raw_reason,
                    ts=now_iso,
                    path=r_log,
                )
                rep = prompt_log.build_report(days=7, path=r_log)
                self.assertEqual(rep["clusters"][0]["sample_reason"], "password= <redacted-secret>", rep)

            # 2) Concatenated ANSI-C / quoted shell values must not leak unquoted suffixes.
            self.assertEqual(
                prompt_log.redact_text("GH_TOKEN=$'DEMO_'VALUE== git status", shell_command=True),
                "GH_TOKEN=<redacted-secret> git status",
            )
            self.assertEqual(
                prompt_log.redact_text("curl --password $'DEMO_'VALUE== https://example.org", shell_command=True),
                "curl --password <redacted-secret> https://example.org",
            )

            # 3) Subshell multiline heredoc pipe and redirected subshell source still detect ask-first;
            # intermediate subshell disconnecting stdin (`0</dev/null`) breaks the pipe so ask-first is False.
            self.assertTrue(prompt_log.is_ask_first("(cat <<'END' | cat\nmail demo\nEND\n) | (bash /dev/stdin)"))
            self.assertTrue(prompt_log.is_ask_first("(cat <<< 'mail demo') 2>/dev/null | (bash /dev/stdin)"))
            self.assertFalse(prompt_log.is_ask_first("(cat <<< 'mail demo') 2>/dev/null; (bash /dev/stdin)"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | (cat) 2>&1 0</dev/null | (bash /dev/stdin)"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | cat </dev/null | bash /dev/stdin"))

            # 4) Quoted executable after empty env assignment preserves prefix and ask_first classification.
            self.assertEqual(prompt_log.analyze_command('env -- GH_TOKEN= "git" status')[0], "git status")
            hp_cmd = 'env -- GH_TOKEN= "harness-perms" allow git'
            self.assertEqual(prompt_log.analyze_command(hp_cmd)[0], "harness-perms allow")
            self.assertTrue(prompt_log.is_ask_first(hp_cmd))

    def test_codex_round14_edge_cases(self):
        import datetime as dt
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1) Unquoted-first ANSI-C concatenation must redact the full value.
            self.assertEqual(
                prompt_log.redact_text("GH_TOKEN=DEMO_$'VALUE==' git status", shell_command=True),
                "GH_TOKEN=<redacted-secret> git status",
            )
            self.assertEqual(
                prompt_log.redact_text("curl --password DEMO_$'VALUE==' https://example.org", shell_command=True),
                "curl --password <redacted-secret> https://example.org",
            )

            # 2) Free-form reasons with quoted suffixes (`foo="bar"`) or backtick values (`` `YWJjZGU=` ``) must redact fully.
            self.assertEqual(prompt_log.redact_text('password= foo="bar"'), "password= <redacted-secret>")
            self.assertEqual(prompt_log.redact_text("password= `YWJjZGU=`"), "password= <redacted-secret>")

            # 3) Heredoc payload lines containing `password= "DEMO_VALUE"` must NOT be treated as empty shell env assignments.
            hd_cmd = "curl --data-binary @- <<'END'\npassword= \"DEMO_VALUE\"\nEND"
            hd_red = prompt_log.redact_text(hd_cmd, shell_command=True)
            self.assertNotIn("DEMO_VALUE", hd_red, hd_red)
            self.assertIn("<redacted-secret>", hd_red, hd_red)

            # 4) `sudo env -- GH_TOKEN= "harness-perms" allow git` preserves prefix and ask_first.
            sudo_hp = 'sudo env -- GH_TOKEN= "harness-perms" allow git'
            self.assertEqual(prompt_log.analyze_command(sudo_hp)[0], "harness-perms allow")
            self.assertTrue(prompt_log.is_ask_first(sudo_hp))

            # 5) Subshell pipeline edges: inner `0</dev/null` severs pipe, `1>/dev/null` severs stdout,
            # while trailing `;` inside subshell still feeds the pipe.
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | (cat 0</dev/null) | bash /dev/stdin"))
            self.assertFalse(prompt_log.is_ask_first("(cat <<< 'mail demo') 1>/dev/null | bash /dev/stdin"))
            self.assertTrue(prompt_log.is_ask_first("(cat <<< 'mail demo' | cat;) | bash /dev/stdin"))
            self.assertTrue(prompt_log.is_ask_first("(cat <<'END' | cat;\nmail demo\nEND\n) | (bash /dev/stdin)"))

    def test_codex_round15_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Unquoted-first concatenations with whitespace inside quotes or truncated quotes redact fully.
            self.assertEqual(prompt_log.redact_text('password= foo="bar baz"'), "password= <redacted-secret>")
            self.assertEqual(
                prompt_log.redact_text('curl --password DEMO_"VALUE', shell_command=True),
                "curl --password <redacted-secret>",
            )

            # 2) Quoted secret inside outer single quotes must NOT swallow the next argument's secret key.
            multi = "curl --data 'password=\"ONE\"' --data 'api_key= \"DEMO_VALUE\"'"
            multi_red = prompt_log.redact_text(multi, shell_command=True)
            self.assertNotIn("ONE", multi_red, multi_red)
            self.assertNotIn("DEMO_VALUE", multi_red, multi_red)
            self.assertEqual(
                multi_red,
                "curl --data 'password=<redacted-secret>' --data 'api_key= <redacted-secret>'",
            )

            # 3) Heredoc body line `END)` does NOT terminate heredoc `<<'END'`; subsequent secret redacts.
            hd_paren = "cat <<'END'\nEND)\npassword= \"DEMO_VALUE\"\nEND\n"
            hd_red = prompt_log.redact_text(hd_paren, shell_command=True)
            self.assertNotIn("DEMO_VALUE", hd_red, hd_red)
            self.assertIn("<redacted-secret>", hd_red, hd_red)

            # 4) `2>&1` and `2>>/dev/null` preserve stdout into the pipe; inner pipe FD-0/FD-1 disconnects sever it.
            self.assertTrue(prompt_log.is_ask_first("(cat <<< 'mail demo') 2>&1 | bash /dev/stdin"))
            self.assertTrue(prompt_log.is_ask_first("(cat <<< 'mail demo') 2>>/dev/null | bash /dev/stdin"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | (cat 0</dev/null | cat) | bash /dev/stdin"))
            self.assertFalse(prompt_log.is_ask_first("(cat <<< 'mail demo' | cat 1>/dev/null;) | bash /dev/stdin"))

    def test_codex_round16_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Quoted flag starting with `&`, concatenated `'password='DEMO_VALUE`, and escaped semicolon `\;` redact fully.
            for cmd, secret in (
                ("mysql '--password=&DEMO_VALUE'", "DEMO_VALUE"),
                ("curl --data 'password='DEMO_VALUE", "DEMO_VALUE"),
                (r"mysql --password=DEMO\;VALUE", "VALUE"),
            ):
                red = prompt_log.redact_text(cmd, shell_command=True)
                self.assertNotIn(secret, red, (cmd, red))
                self.assertIn("<redacted-secret>", red, (cmd, red))

            # 2) ANSI-C outer quote `$'password=ONE'` must NOT swallow following `--data 'api_key= "DEMO_VALUE"'`.
            ansi_multi = "curl --data $'password=ONE' --data 'api_key= \"DEMO_VALUE\"'"
            ansi_red = prompt_log.redact_text(ansi_multi, shell_command=True)
            self.assertNotIn("ONE", ansi_red, ansi_red)
            self.assertNotIn("DEMO_VALUE", ansi_red, ansi_red)
            self.assertEqual(
                ansi_red,
                "curl --data $'password=<redacted-secret>' --data 'api_key= <redacted-secret>'",
            )

            # 3) FD duplication `1>&2` diverts stdout away from the pipe.
            self.assertFalse(prompt_log.is_ask_first("(cat <<< 'mail demo') 1>&2 | bash /dev/stdin"))

            # 4) Inner subshell pipe disconnects (`0</dev/null | bash` and `cat 1>/dev/null;`) sever propagation,
            # while connected inner pipe `(cat | bash /dev/stdin)` still detects ask-first.
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | (cat 0</dev/null | bash /dev/stdin)"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | (cat 1>/dev/null;) | bash /dev/stdin"))
            self.assertTrue(prompt_log.is_ask_first("cat <<< 'mail demo' | (cat | bash /dev/stdin)"))

    def test_codex_round17_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Mid-word closing quote (`'password='DEMO_VALUE`) must preserve balanced quotes so later `--token` redacts.
            two_tok = "tool --data 'password='DEMO_VALUE --data 'user=demo' --token '&DEMO_OTHER'"
            two_red = prompt_log.redact_text(two_tok, shell_command=True)
            self.assertNotIn("DEMO_VALUE", two_red, two_red)
            self.assertNotIn("DEMO_OTHER", two_red, two_red)

            # 2) Quoted flag values containing whitespace (`--password=& DEMO_VALUE` and `--password= &DEMO_VALUE`) redact fully.
            for cmd in ("mysql '--password=& DEMO_VALUE'", "mysql '--password= &DEMO_VALUE'"):
                red = prompt_log.redact_text(cmd, shell_command=True)
                self.assertNotIn("DEMO_VALUE", red, (cmd, red))
                self.assertIn("<redacted-secret>", red, (cmd, red))

            # 3) Left-to-right FD duplication: `2>&1 1>&2` and `1>&1` keep stdout connected to the pipe.
            self.assertTrue(prompt_log.is_ask_first("(cat <<< 'mail demo') 2>&1 1>&2 | bash /dev/stdin"))
            self.assertTrue(prompt_log.is_ask_first("(cat <<< 'mail demo') 1>&1 | bash /dev/stdin"))

            # 4) Nested subshells and `||` inside subshells track pipe connectivity accurately.
            self.assertTrue(prompt_log.is_ask_first("cat <<< 'mail demo' | ( (cat) | bash /dev/stdin )"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | (cat 0</dev/null | (bash /dev/stdin))"))
            self.assertTrue(prompt_log.is_ask_first("cat <<< 'mail demo' | (false || bash /dev/stdin)"))

    def test_codex_round18_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Quoted KV assignment starting with `&` (`env 'PASSWORD=&DEMO_VALUE' tool`) must redact completely.
            kv_amp = prompt_log.redact_text("env 'PASSWORD=&DEMO_VALUE' tool", shell_command=True)
            self.assertNotIn("DEMO_VALUE", kv_amp, kv_amp)
            self.assertIn("<redacted-secret>", kv_amp, kv_amp)

            # 2) Double-quoted flag with apostrophe + escaped quote (`mysql "--password=O'Brien\" DEMO_VALUE"`) redacts cleanly.
            for cmd in (
                'mysql "--password=O\'Brien\\" DEMO_VALUE"',
                'mysql "--password=O\'Brien\\"&DEMO_VALUE" --token \'&DEMO_OTHER\'',
            ):
                red = prompt_log.redact_text(cmd, shell_command=True)
                self.assertNotIn("DEMO_VALUE", red, (cmd, red))
                self.assertNotIn("DEMO_OTHER", red, (cmd, red))
                self.assertNotIn("Brien", red, (cmd, red))

            # 3) Nested subshell edge cases: double parens, `((cat) | bash) </dev/null`, and `( (cat) 1>&2 | (bash) )`.
            self.assertTrue(prompt_log.is_ask_first("cat <<< 'mail demo' | ( (cat) ) | bash /dev/stdin"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | ((cat) | bash /dev/stdin) </dev/null"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | ( (cat) 1>&2 | (bash /dev/stdin))"))

    def test_codex_round19_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Quoted KV containing `&&` or `&` redacts the full quoted value (no splitting on `&` inside quotes).
            amp2 = prompt_log.redact_text("env 'PASSWORD=&&DEMO_VALUE' tool", shell_command=True)
            self.assertEqual(amp2, "env 'PASSWORD=<redacted-secret>' tool")
            qs = prompt_log.redact_text("curl --data 'password=ONE&user=demo'", shell_command=True)
            self.assertEqual(qs, "curl --data 'password=<redacted-secret>'")

            # 2) Doubly-nested source pipeline, inner `1>&2` disconnect, adjacent `/dev/fd/0</dev/null`, and `<&-`.
            self.assertTrue(prompt_log.is_ask_first("( (cat <<< 'mail demo' | cat) ) | bash /dev/stdin"))
            self.assertFalse(prompt_log.is_ask_first("( (cat <<< 'mail demo') 1>&2 ) | bash /dev/stdin"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | ( (cat) ) | bash /dev/fd/0</dev/null"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | ( (cat) ) | (bash /dev/stdin) <&-"))

    def test_codex_round20_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Base64-padded value after `&&` (`env 'PASSWORD=&&DEMO_VALUE==' tool`) must not split at `&DEMO_VALUE==`.
            self.assertEqual(
                prompt_log.redact_text("env 'PASSWORD=&&DEMO_VALUE==' tool", shell_command=True),
                "env 'PASSWORD=<redacted-secret>' tool",
            )
            self.assertEqual(
                prompt_log.redact_text("env 'PASSWORD=&YWJjZGU=' tool", shell_command=True),
                "env 'PASSWORD=<redacted-secret>' tool",
            )

            # 2) Stderr-only redir between nested closing parens preserves pipe connectivity.
            self.assertTrue(prompt_log.is_ask_first("( (cat <<< 'mail demo' | cat) 2>/dev/null ) | bash /dev/stdin"))
            self.assertFalse(prompt_log.is_ask_first("( (cat <<< 'mail demo' | cat) 1>/dev/null ) | bash /dev/stdin"))

            # 3) Subsequent FD-0 override (`</dev/null` or `<&-`) after `<<<` overrides the here-string,
            # while a preceding `</dev/null` before `<<<` does not.
            self.assertFalse(prompt_log.is_ask_first("bash /dev/fd/0 <<< 'mail demo' </dev/null"))
            self.assertFalse(prompt_log.is_ask_first("bash /dev/stdin <<< 'mail demo' <&-"))
            self.assertTrue(prompt_log.is_ask_first("bash /dev/stdin </dev/null <<< 'mail demo'"))

    def test_codex_round21_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Quoted env value containing `&tag=...` must redact completely without splitting on `&`.
            self.assertEqual(
                prompt_log.redact_text("env 'PASSWORD=abc&tag=DEMO_VALUE' tool", shell_command=True),
                "env 'PASSWORD=<redacted-secret>' tool",
            )

            # 2) Left-to-right FD-0 evaluation: last `<<<` wins, `3<&0 </dev/null <&3` restores stdin,
            # `3</dev/null <&3` overrides stdin, and `3<<<` leaves FD 0 connected.
            self.assertFalse(prompt_log.is_ask_first("bash /dev/stdin <<< 'mail demo' <<< 'echo ok'"))
            self.assertTrue(prompt_log.is_ask_first("bash /dev/stdin <<< 'mail demo' 3<&0 </dev/null <&3"))
            self.assertFalse(prompt_log.is_ask_first("bash /dev/stdin <<< 'mail demo' 3</dev/null <&3"))
            self.assertTrue(prompt_log.is_ask_first("cat <<< 'mail demo' | bash /dev/stdin 3<<< 'notes'"))

            # 3) Intervening command after inner subshell inside outer piped subshell still forwards earlier stdout.
            self.assertTrue(
                prompt_log.is_ask_first("( (cat <<< 'mail demo' | cat) 2>/dev/null; echo done >&2 ) | bash /dev/stdin")
            )

    def test_codex_round22_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Whitespace inside quoted KV secret values (`env 'PASSWORD=abc&tag= DEMO_VALUE' tool`)
            # must redact the full quoted value without leaking trailing tokens.
            self.assertEqual(
                prompt_log.redact_text("env 'PASSWORD=abc&tag= DEMO_VALUE' tool", shell_command=True),
                "env 'PASSWORD=<redacted-secret>' tool",
            )
            self.assertEqual(
                prompt_log.redact_text('env "PASSWORD=abc&tag= DEMO_VALUE" tool', shell_command=True),
                'env "PASSWORD=<redacted-secret>" tool',
            )

            # 2) ANSI-C here-strings (`<<< $'echo ok\nmail demo'`) decode `\n` escapes properly.
            self.assertTrue(prompt_log.is_ask_first("bash /dev/stdin <<< $'echo ok\\nmail demo'"))

            # 3) Reopening `/dev/stdin` (`<<< 'mail demo' </dev/stdin`) preserves current FD 0 instead of dropping it,
            # while `</dev/null </dev/stdin` keeps FD 0 on `/dev/null`.
            self.assertTrue(prompt_log.is_ask_first("bash /dev/stdin <<< 'mail demo' </dev/stdin"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | bash /dev/stdin </dev/null </dev/stdin"))

            # 4) Heredoc FD-0 override on downstream shell (`cat <<< 'mail demo' | bash /dev/stdin <<'EOF'\necho ok\nEOF`)
            # disconnects upstream pipe, while non-FD-0 heredoc (`3<<'EOF'`) preserves it.
            self.assertFalse(
                prompt_log.is_ask_first("cat <<< 'mail demo' | bash /dev/stdin <<'EOF'\necho ok\nEOF")
            )
            self.assertTrue(
                prompt_log.is_ask_first("cat <<< 'mail demo' | bash /dev/stdin 3<<'EOF'\necho ok\nEOF")
            )

            # 5) Intervening command after a piped command inside an enclosing subshell still forwards earlier stdout.
            self.assertTrue(
                prompt_log.is_ask_first("(cat <<< 'mail demo' | cat; echo done >&2) | bash /dev/stdin")
            )
            self.assertFalse(
                prompt_log.is_ask_first("cat <<< 'mail demo' | cat; (bash /dev/stdin)")
            )

    def test_codex_round23_edge_cases(self):
        import datetime as dt
        import sqlite3
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            now = dt.datetime.now(dt.timezone.utc)
            now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1) Quoted secrets inside heredocs and after `# don't` comments must redact completely.
            hd_env = "cat <<'EOF'\nenv 'PASSWORD=abc DEMO_VALUE'\nEOF"
            hd_env_red = prompt_log.redact_text(hd_env, shell_command=True)
            self.assertNotIn("DEMO_VALUE", hd_env_red, hd_env_red)
            self.assertIn("<redacted-secret>", hd_env_red, hd_env_red)

            comment_pw = "# don't log\nPASSWORD='abc DEMO_VALUE'"
            comment_pw_red = prompt_log.redact_text(comment_pw, shell_command=True)
            self.assertNotIn("DEMO_VALUE", comment_pw_red, comment_pw_red)
            self.assertIn("<redacted-secret>", comment_pw_red, comment_pw_red)

            # 2) Codex argv list flattening must preserve argument boundaries so spaces in secrets don't leak.
            codex_home = self.home / ".codex-r23"
            sess_dir = codex_home / "sessions" / "2026" / "12" / "31"
            sess_dir.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(codex_home / "logs_2.sqlite")
            con.execute(
                "CREATE TABLE logs (ts INTEGER, thread_id TEXT, target TEXT, feedback_log_body TEXT)"
            )
            con.execute(
                "INSERT INTO logs VALUES (?, ?, ?, ?)",
                (
                    int(now.timestamp()),
                    "tid-r23",
                    "codex_core::session::handlers",
                    'Submission thread_id=tid-r23 operation="exec_approval" op=ExecApproval { id: "exec-r23", decision: approved }',
                ),
            )
            con.commit()
            con.close()
            (sess_dir / "rollout-tid-r23.jsonl").write_text(
                json.dumps({
                    "timestamp": now_iso,
                    "payload": {
                        "item": {
                            "type": "CommandExecution",
                            "id": "exec-r23",
                            "cwd": str(self.home / "repo"),
                            "command": ["env", "PASSWORD=alpha DEMO_TAIL", "tool"],
                        }
                    },
                }) + "\n",
                encoding="utf-8",
            )
            codex_events = prompt_log.scan_codex_approvals(since_days=7, codex_home=codex_home)
            self.assertEqual(len(codex_events), 1, codex_events)
            self.assertEqual(codex_events[0]["prefix"], "tool", codex_events[0])
            self.assertNotIn("DEMO_TAIL", codex_events[0]["redacted_command"], codex_events[0])
            self.assertIn("<redacted-secret>", codex_events[0]["redacted_command"], codex_events[0])

            # 3) Redacting `$VALUE` inside a recorded `sandbox_bypass` prompt must NOT cause build_report() to drop it.
            exp_log = self.home / ".claude" / "harness" / "prompts" / "events-r23-exp.jsonl"
            recorded = prompt_log.record_prompt(
                "gemini",
                repo="Harness",
                source="sandbox_bypass",
                tool="run_command",
                command='python3 app.py "PASSWORD=abc $VALUE"',
                ts=now_iso,
                path=exp_log,
            )
            self.assertTrue(recorded)
            exp_rep = prompt_log.build_report(days=7, path=exp_log)
            self.assertEqual(exp_rep["total_events"], 1, exp_rep)
            self.assertNotIn("$VALUE", json.dumps(exp_rep))

            # 4) Redirections inside `$(...)` / backticks must NOT disconnect downstream shell stdin,
            # while `< <(echo 'echo ok')` process-substitution redirection DOES override FD 0.
            self.assertTrue(
                prompt_log.is_ask_first("cat <<< 'mail demo' | bash /dev/stdin $(wc -l < /dev/null)")
            )
            self.assertTrue(
                prompt_log.is_ask_first('cat <<< \'mail demo\' | bash /dev/stdin "$(wc -l < /dev/null)"')
            )
            self.assertTrue(
                prompt_log.is_ask_first("cat <<< 'mail demo' | bash /dev/stdin `wc -l < /dev/null`")
            )
            self.assertFalse(
                prompt_log.is_ask_first("cat <<< 'mail demo' | bash /dev/stdin < <(echo 'echo ok')")
            )

            # 5) Non-stdin-forwarding commands (`true`, `echo`) do not pass piped payload to downstream shell.
            self.assertFalse(
                prompt_log.is_ask_first("(cat <<< 'mail demo' | true; echo done >&2) | bash /dev/stdin")
            )
            self.assertFalse(
                prompt_log.is_ask_first("(cat <<< 'mail demo' | echo 'echo ok'; echo done >&2) | bash /dev/stdin")
            )
            self.assertFalse(
                prompt_log.is_ask_first("cat <<< 'mail demo' | (echo 'echo ok') | bash /dev/stdin")
            )

            # 6) Subshell-level `<<<` and `<<` redirections feed inner stdin shells and downstream pipes.
            self.assertTrue(prompt_log.is_ask_first("(bash /dev/stdin) <<< 'mail demo'"))
            self.assertTrue(prompt_log.is_ask_first("(cat) <<< 'mail demo' | bash /dev/stdin"))
            self.assertTrue(prompt_log.is_ask_first("(bash /dev/stdin) <<'EOF'\nmail demo\nEOF"))
            self.assertFalse(prompt_log.is_ask_first("(bash /dev/stdin </dev/null) <<< 'mail demo'"))
            self.assertFalse(prompt_log.is_ask_first("cat <<< 'mail demo' | (bash /dev/stdin) <<< 'echo ok'"))

    def test_codex_round24_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Comment on a heredoc opener line must NOT bypass pending heredoc body handling,
            # and quoted secrets inside comments must not leak trailing words.
            hd_comment = "cat <<'EOF' # note\npassword= \"DEMO_VALUE\"\nEOF"
            hd_comment_red = prompt_log.redact_text(hd_comment, shell_command=True)
            self.assertNotIn("DEMO_VALUE", hd_comment_red, hd_comment_red)
            self.assertIn("<redacted-secret>", hd_comment_red, hd_comment_red)

            in_comment = "tool # env 'PASSWORD=abc DEMO_TAIL'"
            in_comment_red = prompt_log.redact_text(in_comment, shell_command=True)
            self.assertNotIn("DEMO_TAIL", in_comment_red, in_comment_red)
            self.assertIn("<redacted-secret>", in_comment_red, in_comment_red)

            in_comment_apos = "tool # don't log PASSWORD='abc DEMO_TAIL'"
            in_comment_apos_red = prompt_log.redact_text(in_comment_apos, shell_command=True)
            self.assertNotIn("DEMO_TAIL", in_comment_apos_red, in_comment_apos_red)
            self.assertIn("<redacted-secret>", in_comment_apos_red, in_comment_apos_red)

            # 2) Command substitutions and backticks inside non-FD-0 redirect targets must NOT disconnect FD 0.
            self.assertTrue(
                prompt_log.is_ask_first("cat <<< 'mail demo' | bash /dev/stdin 3<$(echo /dev/null </dev/null)")
            )
            self.assertTrue(
                prompt_log.is_ask_first('cat <<< \'mail demo\' | bash /dev/stdin 3<"$(echo /dev/null </dev/null)"')
            )
            self.assertTrue(
                prompt_log.is_ask_first("cat <<< 'mail demo' | bash /dev/stdin 3<`echo /dev/null </dev/null`")
            )

            # 3) Redirect-only parts after a non-passthrough subshell must NOT forward stdin to downstream shell.
            self.assertFalse(
                prompt_log.is_ask_first("(true) <<< 'mail demo' 2>/dev/null | bash /dev/stdin")
            )
            self.assertTrue(
                prompt_log.is_ask_first("(cat) <<< 'mail demo' 2>/dev/null | bash /dev/stdin")
            )

            # 4) Parentheses inside an earlier heredoc body must NOT shift subshell marker alignment.
            self.assertTrue(
                prompt_log.is_ask_first("cat <<EOF\nprint(1)\nEOF\n(bash) <<< 'mail demo'")
            )
            self.assertTrue(
                prompt_log.is_ask_first("cat <<EOF # note\nprint(1)\nEOF\n(bash) <<< 'mail demo'")
            )

    def test_codex_round25_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Possessive/stray apostrophes inside comments or heredocs must NOT leak quoted secret suffixes.
            for cmd in (
                "tool # users' PASSWORD='abc DEMO_TAIL'",
                "cat <<'EOF' # note\n# users' PASSWORD='abc DEMO_TAIL'\nEOF",
                "tool # 'stray PASSWORD='abc DEMO_TAIL'",
            ):
                red = prompt_log.redact_text(cmd, shell_command=True)
                self.assertNotIn("DEMO_TAIL", red, (cmd, red))
                self.assertIn("<redacted-secret>", red, (cmd, red))

            # 2) Subshell here-string payloads inside command substitutions `$(...)` track passthrough accurately.
            self.assertTrue(
                prompt_log.is_ask_first("out=$( (cat) <<< 'mail demo' 2>/dev/null | bash )")
            )
            self.assertFalse(
                prompt_log.is_ask_first("out=$( (true) <<< 'mail demo' 2>/dev/null | bash )")
            )
            self.assertTrue(
                prompt_log.is_ask_first("out=$( (bash) <<< 'mail demo' )")
            )
            self.assertFalse(
                prompt_log.is_ask_first("out=$( cat <<< 'mail demo' | (bash) </dev/null )")
            )

            # 3) ANSI-C heredoc delimiters (`<<$'EOF'`) decode to `EOF` so subsequent subshells are found.
            self.assertTrue(
                prompt_log.is_ask_first("cat <<$'EOF' # note\nok\nEOF\n(bash) <<< 'mail demo'")
            )

            # 4) Redirections inside opener-line comments (`# note </dev/null` / `# >/dev/null`) are ignored.
            self.assertTrue(
                prompt_log.is_ask_first("bash <<EOF # note </dev/null\nmail demo\nEOF")
            )
            self.assertTrue(
                prompt_log.is_ask_first("(cat <<< 'mail demo' # >/dev/null\n) | bash /dev/stdin")
            )

    def test_codex_round26_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Attached quotes (`curl -d'...'`) and stray apostrophes with truncated/ANSI-C secrets
            # inside comments/heredocs must all redact without leaking trailing words.
            for cmd in (
                "tool # curl -d'password=abc DEMO_TAIL'",
                "cat <<'EOF'\ncurl -d'password=abc DEMO_TAIL'\nEOF",
                "tool # curl -d' password=abc DEMO_TAIL'",
                "cat <<'EOF'\ncurl -d' password=abc DEMO_TAIL'\nEOF",
                "tool # curl -d'--password=abc DEMO_TAIL'",
                "tool # 'stray PASSWORD='abc DEMO_TAIL",
                "tool # 'stray PASSWORD=$'abc DEMO_TAIL'",
                "tool # users' PASSWORD='abc DEMO_TAIL'",
            ):
                red = prompt_log.redact_text(cmd, shell_command=True)
                self.assertNotIn("DEMO_TAIL", red, (cmd, red))
                self.assertIn("<redacted-secret>", red, (cmd, red))

            # 2) Parentheses inside `${label:-(none)}` must NOT shift subsequent subshell markers.
            self.assertTrue(
                prompt_log.is_ask_first("echo ${label:-(none)}; (bash) <<< 'mail demo'")
            )

            # 3) `cat` with explicit non-stdin file operands (`/dev/null`) does not forward stdin,
            # while `cat -` and `cat -n` still do.
            self.assertFalse(
                prompt_log.is_ask_first("(cat /dev/null) <<< 'mail demo' | bash /dev/stdin")
            )
            self.assertTrue(
                prompt_log.is_ask_first("(cat - /dev/null) <<< 'mail demo' | bash /dev/stdin")
            )
            self.assertTrue(
                prompt_log.is_ask_first("(cat -n) <<< 'mail demo' | bash /dev/stdin")
            )

            # 4) Command substitution inheriting subshell stdin (`(echo "$(bash)") <<< 'mail demo'`) detects ask-first,
            # while `$(bash </dev/null)` does not.
            self.assertTrue(prompt_log.is_ask_first('(echo "$(bash)") <<< \'mail demo\''))
            self.assertFalse(prompt_log.is_ask_first('(echo "$(bash </dev/null)") <<< \'mail demo\''))

            # 5) Subshell containing ANSI-C heredoc with unmatched `)` still attaches trailing `<<< 'mail demo'`.
            self.assertTrue(
                prompt_log.is_ask_first("(cat <<$'EOF'\n)\nEOF\nbash\n) <<< 'mail demo'")
            )

            # 6) Escaped whitespace before `#` (`arg\ #1`) is NOT a comment; trailing `<<< 'mail demo'` still runs.
            self.assertTrue(prompt_log.is_ask_first(r"bash -s -- issue\ #42 <<< 'mail demo'"))
            self.assertFalse(prompt_log.is_ask_first(r"bash -s -- issue\\ #42 <<< 'mail demo'"))

    def test_codex_round27_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Contractions before quoted secrets in comments, heredocs, and free-form approval reasons
            # must NOT leak trailing words while preserving attached option quote redaction (`curl -d'...'`).
            for cmd, is_shell in (
                ("tool # don't log 'PASSWORD=abc DEMO_TAIL'", True),
                ("cat <<'EOF'\ndon't log 'PASSWORD=abc DEMO_TAIL'\nEOF", True),
                ("don't log PASSWORD='abc DEMO_TAIL'", False),
                ("don't log 'PASSWORD=abc DEMO_TAIL'", False),
                ("tool # curl -d'password=abc DEMO_TAIL'", True),
            ):
                red = prompt_log.redact_text(cmd, shell_command=is_shell)
                self.assertNotIn("DEMO_TAIL", red, (cmd, red))
                self.assertIn("<redacted-secret>", red, (cmd, red))

            # 2) `#` inside `${...}` parameter expansion is NOT a comment.
            self.assertTrue(
                prompt_log.is_ask_first("(echo ${label:-(#42)}; bash) <<< 'mail demo'")
            )
            self.assertTrue(
                prompt_log.is_ask_first("(echo ${label:-issue #42}; bash) <<< 'mail demo'")
            )

            # 3) Wrapped stdin passthrough (`sh -c cat <<< 'mail demo' | bash`) still forwards stdin,
            # while `sh -c true` and `sh -c 'cat /dev/null'` do not.
            self.assertTrue(prompt_log.is_ask_first("sh -c cat <<< 'mail demo' | bash"))
            self.assertFalse(prompt_log.is_ask_first("sh -c true <<< 'mail demo' | bash"))
            self.assertFalse(prompt_log.is_ask_first("sh -c 'cat /dev/null' <<< 'mail demo' | bash"))

            # 4) POSIX substitution expansion order: word expansion runs before the command's own redirs
            # (so `(echo "$(bash)" </dev/null) <<< 'mail demo'` inherits subshell stdin, while
            # `echo "$(bash)" <<< 'mail demo'` does not, and `$(cat /dev/null | bash)` disconnects stdin).
            self.assertTrue(prompt_log.is_ask_first('(echo "$(bash)" </dev/null) <<< \'mail demo\''))
            self.assertFalse(prompt_log.is_ask_first('echo "$(bash)" <<< \'mail demo\''))
            self.assertFalse(prompt_log.is_ask_first('(echo "$(cat /dev/null | bash)") <<< \'mail demo\''))
            self.assertTrue(prompt_log.is_ask_first('(echo "$(cat | bash)") <<< \'mail demo\''))

    def test_codex_round28_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Hyphenated possessive (`end-user's`) before quoted secret in comment/heredoc/reason must redact fully.
            for cmd, is_shell in (
                ("tool # don't log the end-user's 'PASSWORD=abc DEMO_TAIL'", True),
                ("cat <<'EOF'\ndon't log the end-user's 'PASSWORD=abc DEMO_TAIL'\nEOF", True),
                ("don't log the end-user's 'PASSWORD=abc DEMO_TAIL'", False),
            ):
                red = prompt_log.redact_text(cmd, shell_command=is_shell)
                self.assertNotIn("DEMO_TAIL", red, (cmd, red))
                self.assertIn("<redacted-secret>", red, (cmd, red))

            # 2) `#` inside `${...}` must NOT start a comment in heredoc/substitution/quote scanners.
            hd_brace = ": ${label:-issue #42}; cat <<'END'\nPASSWORD= 'abc DEMO_TAIL'\nEND"
            hd_brace_red = prompt_log.redact_text(hd_brace, shell_command=True)
            self.assertNotIn("DEMO_TAIL", hd_brace_red, hd_brace_red)
            self.assertIn("<redacted-secret>", hd_brace_red, hd_brace_red)
            self.assertTrue(
                prompt_log.is_ask_first('(echo ${label:-issue #42} "$(bash)") <<< \'mail demo\'')
            )
            self.assertTrue(
                prompt_log.is_ask_first("(echo ${label:-issue #42}; bash) <<'END'\nmail demo\nEND")
            )

            # 3) Wrapped pipeline passthrough tracks inner pipe connectivity accurately.
            self.assertFalse(prompt_log.is_ask_first("sh -c 'cat /dev/null | cat' <<< 'mail demo' | bash"))
            self.assertFalse(prompt_log.is_ask_first("sh -c 'cat | true' <<< 'mail demo' | bash"))
            self.assertFalse(prompt_log.is_ask_first("sh -c 'true | cat' <<< 'mail demo' | bash"))
            self.assertTrue(prompt_log.is_ask_first("sh -c 'cat | cat' <<< 'mail demo' | bash"))

            # 4) Subshell inside piped command substitution preserves disconnected stdin state.
            self.assertFalse(prompt_log.is_ask_first('(echo "$(cat /dev/null | (bash))") <<< \'mail demo\''))
            self.assertTrue(prompt_log.is_ask_first('(echo "$(cat | (bash))") <<< \'mail demo\''))

            # 5) Redirection-target substitutions evaluate left-to-right with preceding redirections.
            self.assertTrue(prompt_log.is_ask_first(': <<< \'mail demo\' 3<"/dev/null$(bash >&2)"'))
            self.assertFalse(prompt_log.is_ask_first(': 3<"/dev/null$(bash >&2)" <<< \'mail demo\''))
            self.assertFalse(prompt_log.is_ask_first('(echo </dev/null 3<"/dev/null$(bash >&2)") <<< \'mail demo\''))
            self.assertTrue(prompt_log.is_ask_first('(echo 3<"/dev/null$(bash >&2)" </dev/null) <<< \'mail demo\''))

    def test_codex_round29_edge_cases(self):
        from unittest import mock
        from harness_lib import prompt_log

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            # 1) Alphanumeric hyphenated possessives (`3rd-party's`) before quoted secrets redact fully.
            for cmd, is_shell in (
                ("tool # 3rd-party's 'PASSWORD=abc DEMO_TAIL'", True),
                ("cat <<'EOF'\n3rd-party's 'PASSWORD=abc DEMO_TAIL'\nEOF", True),
                ("3rd-party's 'PASSWORD=abc DEMO_TAIL'", False),
            ):
                red = prompt_log.redact_text(cmd, shell_command=is_shell)
                self.assertNotIn("DEMO_TAIL", red, (cmd, red))
                self.assertIn("<redacted-secret>", red, (cmd, red))

            # 2) Double-quoted parameter expansions with inner quotes (`"${label:-"issue #42"}"`)
            # must NOT close the outer double quote early or turn `#42` into a comment.
            dq_hd = ': "${label:-"issue #42"}"; cat <<\'END\'\nPASSWORD= \'abc DEMO_TAIL\'\nEND'
            dq_hd_red = prompt_log.redact_text(dq_hd, shell_command=True)
            self.assertNotIn("DEMO_TAIL", dq_hd_red, dq_hd_red)
            self.assertIn("<redacted-secret>", dq_hd_red, dq_hd_red)
            self.assertTrue(
                prompt_log.is_ask_first('(echo "${label:-"issue #42"}" "$(bash)") <<< \'mail demo\'')
            )

            # 3) Wrapped pipelines with subshells (`sh -c 'cat /dev/null | (cat)'`) track subshell stdin.
            self.assertFalse(prompt_log.is_ask_first("sh -c 'cat /dev/null | (cat)' <<< 'mail demo' | bash"))
            self.assertTrue(prompt_log.is_ask_first("sh -c 'cat | (cat)' <<< 'mail demo' | bash"))

            # 4) Subshell pipes inside command substitutions (`(cat /dev/null) | (bash)` and `(cat) 2>/dev/null | bash`).
            self.assertFalse(prompt_log.is_ask_first('(echo "$( (cat /dev/null) | (bash))") <<< \'mail demo\''))
            self.assertTrue(prompt_log.is_ask_first('(echo "$( (cat) 2>/dev/null | bash)") <<< \'mail demo\''))

            # 5) Subshell suffix redirection-target substitutions (`(:) <<< 'mail demo' 3<"/dev/null$(bash >&2)"`).
            self.assertTrue(prompt_log.is_ask_first('(:) <<< \'mail demo\' 3<"/dev/null$(bash >&2)"'))
            self.assertFalse(prompt_log.is_ask_first('(:) 3<"/dev/null$(bash >&2)" <<< \'mail demo\''))

            # 6) Process substitutions inside subshells (`(cat <(echo "$(bash)")) <<< 'mail demo'`) still inspect nested shells.
            self.assertTrue(prompt_log.is_ask_first('(cat <(echo "$(bash)")) <<< \'mail demo\''))


if __name__ == "__main__":
    unittest.main()
