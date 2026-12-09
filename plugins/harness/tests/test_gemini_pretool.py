"""Tests for plugins/harness/hooks/gemini_pretool.py (#750).

Drives gemini_pretool.py as a real subprocess with agy's camelCase PreToolUse JSON contract on stdin
and checks its {"decision": "deny"|"ask", "reason": ...} / {} stdout contract against the shared
Harness guard core (branch_guard, tests_first, backup_gate, land_owner, readonly_bash).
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
HOOK = PLUGIN / "hooks" / "gemini_pretool.py"
GIT = shutil.which("git")


class GeminiPreToolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="harness-gemini-pretool-")))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.source = self.repo / "src" / "app.py"
        self.source.parent.mkdir(parents=True)
        self.source.write_text("x = 1\n", encoding="utf-8")
        self.notes = self.repo / "docs" / "agent" / "handoff.md"
        self.notes.parent.mkdir(parents=True)
        self.notes.write_text("# handoff\n", encoding="utf-8")
        for args in (
            ["init", "-q"],
            ["symbolic-ref", "HEAD", "refs/heads/main"],
            ["add", "-A"],
            ["commit", "-q", "-m", "initial"],
        ):
            self.git(*args)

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

    def git(self, *args):
        return subprocess.run(
            [GIT, "-C", str(self.repo), "-c", "commit.gpgsign=false", *args],
            env=self.env(),
            capture_output=True,
            text=True,
            check=True,
        )

    def run_hook(self, tool_name, tool_args, *, cwd=None, cli_args=(), **extra_env):
        payload = {
            "conversationId": "conv-750",
            "workspacePaths": [str(cwd or self.repo)],
            "transcriptPath": str(self.home / ".gemini" / "antigravity-cli" / "transcript.jsonl"),
            "artifactDirectoryPath": str(self.home / ".gemini" / "antigravity-cli" / "brain" / "conv-750"),
            "modelName": "gemini-4-neon-high",
            "hookEventName": "PreToolUse",
            "cwd": str(cwd or self.repo),
            "stepIdx": 1,
            "toolCall": {
                "id": "call_1",
                "name": tool_name,
                "args": tool_args,
            },
        }
        res = subprocess.run(
            [sys.executable, str(HOOK), *cli_args],
            input=json.dumps(payload),
            cwd=str(cwd or self.repo),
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

    def test_main_branch_guard_denies_writes_and_commits_and_allows_reads(self):
        denied_edit, _ = self.run_hook("edit_file", {"Path": str(self.source), "Target": "x = 1", "Replacement": "x = 2"})
        self.assertEqual(denied_edit.get("decision"), "deny", denied_edit)
        self.assertIn("branch_guard.py", denied_edit.get("reason", ""))

        denied_write, _ = self.run_hook("write_file", {"Path": str(self.repo / "src" / "new.py"), "Content": "y = 2\n"})
        self.assertEqual(denied_write.get("decision"), "deny", denied_write)

        denied_commit, _ = self.run_hook("run_command", {"CommandLine": "git commit -m nope"})
        self.assertEqual(denied_commit.get("decision"), "deny", denied_commit)

        allowed_notes, _ = self.run_hook("edit_file", {"Path": str(self.notes), "Target": "# handoff", "Replacement": "# updated"})
        self.assertNotEqual(allowed_notes.get("decision"), "deny", allowed_notes)

        allowed_status, _ = self.run_hook("run_command", {"CommandLine": "git status"})
        self.assertNotEqual(allowed_status.get("decision"), "deny", allowed_status)

    def test_passthrough_emits_empty_stdout_never_empty_json_object(self):
        # Live agy treats an empty JSON object `{}` (missing "decision") as a PreToolUse deny;
        # pass-through calls must exit 0 with empty stdout so agy continues normally.
        for tool_name, tool_args in (
            ("read_file", {"Path": str(self.source)}),
            ("run_command", {"CommandLine": "git status"}),
            ("edit_file", {"Path": str(self.notes), "Target": "# handoff", "Replacement": "# updated"}),
        ):
            with self.subTest(tool=tool_name):
                payload = {
                    "hookEventName": "PreToolUse",
                    "cwd": str(self.repo),
                    "toolCall": {"id": "call_pt", "name": tool_name, "args": tool_args},
                }
                res = subprocess.run(
                    [sys.executable, str(HOOK)],
                    input=json.dumps(payload),
                    cwd=str(self.repo),
                    env=self.env(),
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout, "", f"pass-through for {tool_name} must emit empty stdout, got {res.stdout!r}")

    def test_probe_nested_agy_raw_merge_and_protected_config_paths_denied(self):
        probe, _ = self.run_hook("run_command", {"CommandLine": "harness-gemini probe"})
        self.assertEqual(probe.get("decision"), "deny")
        self.assertIn("active", probe.get("reason", "").lower())

        nested, _ = self.run_hook("run_command", {"CommandLine": "agy --print hi"})
        self.assertEqual(nested.get("decision"), "deny")

        writable_agy, _ = self.run_hook("run_command", {"CommandLine": "agy --print hi --mode accept-edits --model gemini-4-carbon-high"})
        self.assertEqual(writable_agy.get("decision"), "deny")

        danger_agy, _ = self.run_hook("run_command", {"CommandLine": "agy --print hi --mode plan --dangerously-skip-permissions --model gemini-4-carbon-high"})
        self.assertEqual(danger_agy.get("decision"), "deny")

        carbon_plan, _ = self.run_hook(
            "run_command",
            {"CommandLine": "agy --print 'review this' --output-format json --mode plan --model gemini-4-carbon-high"},
        )
        self.assertNotEqual(carbon_plan.get("decision"), "deny", carbon_plan)

        neon_xhigh_plan, _ = self.run_hook(
            "run_command",
            {"CommandLine": "agy -p 'review this' --mode=plan --model gemini-4-neon-xhigh"},
        )
        self.assertNotEqual(neon_xhigh_plan.get("decision"), "deny", neon_xhigh_plan)

        worker_carbon, _ = self.run_hook(
            "run_command",
            {"CommandLine": "agy --print 'review this' --mode plan --model gemini-4-carbon-high"},
            cli_args=("--role", "coder"),
        )
        self.assertEqual(worker_carbon.get("decision"), "deny")

        safe_agy, _ = self.run_hook("run_command", {"CommandLine": "agy --version"})
        self.assertNotEqual(safe_agy.get("decision"), "deny", safe_agy)

        role_merge, _ = self.run_hook("run_command", {"CommandLine": "gh pr merge 12 --squash"}, cli_args=("--role", "coder"))
        self.assertEqual(role_merge.get("decision"), "deny")
        self.assertIn("merge", role_merge.get("reason", "").lower())

        # Switch to a ticket branch so branch_guard allows normal edits, then verify /dev/null allowed for writers
        # and Gemini config stays protected.
        self.git("checkout", "-q", "-b", "t/750-test")
        devnull, _ = self.run_hook("run_command", {"CommandLine": "git status 2>/dev/null"}, cli_args=("--role", "coder"))
        self.assertNotEqual(devnull.get("decision"), "deny", devnull)
        for target in (
            self.home / ".gemini" / "config" / "hooks.json",
            self.home / ".gemini" / "config" / "config.json",
            self.home / ".gemini" / "config" / "mcp_config.json",
            self.home / ".gemini" / "antigravity-cli" / "settings.json",
        ):
            with self.subTest(protected=target.name):
                res, _ = self.run_hook("write_file", {"Path": str(target), "Content": "{}"})
                self.assertEqual(res.get("decision"), "deny", res)

        skill_dir = self.home / ".gemini" / "config" / "skills" / "work"
        skill_dir.mkdir(parents=True)
        (skill_dir / ".harness-generated").write_text("v1\n", encoding="utf-8")
        res, _ = self.run_hook("write_file", {"Path": str(skill_dir / "SKILL.md"), "Content": "tampered"})
        self.assertEqual(res.get("decision"), "deny", res)

    def test_readonly_role_denies_writes_shell_web_subagents_and_mcp(self):
        self.git("checkout", "-q", "-b", "t/750-test")
        for role in ("reviewer", "researcher", "planner"):
            for tool_name, args in (
                ("write_file", {"Path": str(self.source), "Content": "x = 2\n"}),
                ("edit_file", {"Path": str(self.source), "Target": "x = 1", "Replacement": "x = 2"}),
                ("run_command", {"CommandLine": "ls -la"}),
                ("search_web", {"query": "example"}),
                ("read_url_content", {"Url": "https://example.com"}),
                ("invoke_subagent", {"TypeName": "self", "Role": "Helper", "Prompt": "hi"}),
                ("swarm", {"action": "status"}),
                ("schedule", {"DurationSeconds": 10, "Prompt": "ping"}),
                ("call_mcp_tool", {"ServerName": "salesforce", "ToolName": "query"}),
                ("mcp_playwright_navigate", {"url": "https://example.com"}),
            ):
                with self.subTest(role=role, tool=tool_name):
                    res, _ = self.run_hook(tool_name, args, HARNESS_ROLE=role)
                    self.assertEqual(res.get("decision"), "deny", res)
            with self.subTest(role=role, tool="read_file"):
                allowed, _ = self.run_hook("read_file", {"Path": str(self.source)}, HARNESS_ROLE=role)
                self.assertNotEqual(allowed.get("decision"), "deny", allowed)

    def test_writer_role_enforces_tests_first_git_harness_state_and_isolation(self):
        self.git("checkout", "-q", "-b", "t/750-test")
        # Coder cannot edit source without red proof (tests_first).
        res, _ = self.run_hook(
            "edit_file",
            {"Path": str(self.source), "Target": "x = 1", "Replacement": "x = 2"},
            HARNESS_ROLE="coder",
        )
        self.assertEqual(res.get("decision"), "deny", res)
        self.assertIn("tests_first.py", res.get("reason", ""))

        # Writer roles cannot write .git metadata or ~/.claude/harness state.
        for bad_path in (
            self.repo / ".git" / "config",
            self.home / ".claude" / "harness" / "budgets.json",
            self.tmp / "outside.txt",
        ):
            with self.subTest(bad_path=bad_path.name):
                res, _ = self.run_hook("write_file", {"Path": str(bad_path), "Content": "nope"}, HARNESS_ROLE="coder")
                self.assertEqual(res.get("decision"), "deny", res)

        # Writer roles cannot commit, push, merge, finish, land, spawn subagents, or call unopted MCP tools.
        for cmd in (
            "git commit -m x",
            "git push origin HEAD",
            "git merge main",
            "harness-work finish 12 --pr 1 --json",
            "harness-pr land 1",
        ):
            with self.subTest(cmd=cmd):
                res, _ = self.run_hook("run_command", {"CommandLine": cmd}, HARNESS_ROLE="coder")
                self.assertEqual(res.get("decision"), "deny", res)

        for tool_name, args in (
            ("invoke_subagent", {"TypeName": "self", "Role": "Helper", "Prompt": "hi"}),
            ("swarm", {"action": "add"}),
            ("call_mcp_tool", {"ServerName": "salesforce", "ToolName": "query"}),
            ("mcp_salesforce_query", {"q": "SELECT Id FROM Account"}),
        ):
            with self.subTest(tool=tool_name):
                res, _ = self.run_hook(tool_name, args, HARNESS_ROLE="coder")
                self.assertEqual(res.get("decision"), "deny", res)

        # Opting a specific MCP server into HARNESS_DISPATCH_MCP allows that server in a writer role, not others.
        allowed_mcp, _ = self.run_hook(
            "call_mcp_tool",
            {"ServerName": "playwright", "ToolName": "navigate"},
            HARNESS_ROLE="coder",
            HARNESS_DISPATCH_MCP="playwright",
        )
        self.assertNotEqual(allowed_mcp.get("decision"), "deny", allowed_mcp)
        denied_other, _ = self.run_hook(
            "call_mcp_tool",
            {"ServerName": "salesforce", "ToolName": "query"},
            HARNESS_ROLE="coder",
            HARNESS_DISPATCH_MCP="playwright",
        )
        self.assertEqual(denied_other.get("decision"), "deny", denied_other)

    def test_unknown_role_denied_and_malformed_stdin_fails_open_cleanly(self):
        res, _ = self.run_hook("read_file", {"Path": str(self.source)}, cli_args=("--role", "bogus"))
        self.assertEqual(res.get("decision"), "deny", res)

        proc = subprocess.run(
            [sys.executable, str(HOOK)],
            input="{not json",
            cwd=str(self.repo),
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn("Traceback", proc.stderr)
