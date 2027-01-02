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

from land_support import RULE, TERMINAL, add_origin, gh_env, pull, setUpModule, tearDownModule, write_scenario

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

    def test_a_plain_merge_follows_the_land_rule(self):
        """land_owner.py holds the main Gemini session's plain merge to the rule of `harness-pr land` (#845)."""
        add_origin(self.repo, self.env())
        for name, facts, why in RULE:
            with self.subTest(name):
                gh = gh_env(write_scenario(self.tmp / "gh.json", pull(57, **facts)))
                answer, _ = self.run_hook("run_command", {"CommandLine": "gh pr merge 57 --squash"}, **gh)
                if why:
                    self.assertEqual(answer.get("decision"), "deny", answer)
                    self.assertIn("land_owner", answer.get("reason", ""))
                    self.assertRegex(answer["reason"], why)
                    self.assertRegex(answer["reason"], TERMINAL)
                else:
                    self.assertEqual(answer, {})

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

    def test_a_sandbox_bypass_counts_as_a_prompt_only_where_a_person_can_be_asked(self):
        agy_settings = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        agy_settings.parent.mkdir(parents=True)
        agy_settings.write_text(json.dumps({"permissions": {"allow": ["command(terraform plan)"]}}), encoding="utf-8")
        log = self.home / ".claude" / "harness" / "prompts" / "events.jsonl"
        for session, extra_env, prompts in (
            ("headless", {"HARNESS_HEADLESS": "1"}, 0),
            ("role", {"HARNESS_ROLE": "coder"}, 0),
            ("interactive", {}, 1),
        ):
            with self.subTest(session=session):
                log.unlink(missing_ok=True)
                decision, _ = self.run_hook(
                    "run_command",
                    {"CommandLine": "cd src && terraform plan", "BypassSandbox": True},
                    **extra_env,
                )
                self.assertEqual(decision, {})
                report = subprocess.run(
                    [sys.executable, str(PLUGIN / "bin" / "harness-perms"), "report", "--json"],
                    env=self.env(), capture_output=True, text=True, timeout=30, check=True,
                )
                counts = json.loads(report.stdout)
                # The call went through, so it is no guard refusal either.
                self.assertEqual((counts["total_events"], counts["guard_refusals"]), (prompts, 0))

    def test_backup_gate_allow_forwarded_for_safe_worktree_rm_and_never_overrides_denials(self):
        # Set up a linked worktree under .claude/worktrees/t-81-test (the exact layout where agy's
        # macOS sandbox rejects rm and headless print mode retries with BypassSandbox=true).
        wt = self.repo / ".claude" / "worktrees" / "t-81-test"
        wt.parent.mkdir(parents=True)
        self.git("worktree", "add", "-q", "-b", "t/81-test", str(wt))
        test_file = wt / "tests" / "app.test.ts"
        test_file.parent.mkdir(parents=True)
        test_file.write_text("expect(1).toBe(2);\n", encoding="utf-8")
        subprocess.run(
            [GIT, "-C", str(wt), "-c", "commit.gpgsign=false", "add", "tests/app.test.ts"],
            env=self.env(),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [GIT, "-C", str(wt), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "add test"],
            env=self.env(),
            check=True,
            capture_output=True,
        )
        diag = wt / "_diag_tmp.ts"
        diag.write_text("console.log('diag');\n", encoding="utf-8")

        # 1) WITHOUT red proof: tests_first deny MUST beat backup_gate allow for both orchestrator and coder.
        for role_env in ({}, {"HARNESS_ROLE": "coder"}):
            no_red, _ = self.run_hook(
                "run_command",
                {"CommandLine": "rm -f _diag_tmp.ts", "BypassSandbox": True},
                cwd=wt,
                **role_env,
            )
            self.assertEqual(no_red.get("decision"), "deny", no_red)
            self.assertIn("tests_first.py", no_red.get("reason", ""))

        # Record a valid red proof for tests/app.test.ts so source edits/removals are permitted.
        lib_dir = str(PLUGIN / "lib")
        if lib_dir not in sys.path:
            sys.path.insert(0, lib_dir)
        from harness_lib.paths import repo_key
        from harness_lib.redproof import read_files, tests_hash

        state_dir = self.home / ".claude" / "harness" / "repos" / repo_key(str(self.repo))
        (state_dir / "red").mkdir(parents=True, exist_ok=True)
        (state_dir / "red" / "t-81-test.json").write_text(
            json.dumps({
                "branch": "t/81-test",
                "kind": "assertion",
                "test_files": ["tests/app.test.ts"],
                "test_hash": tests_hash(read_files(str(wt), ["tests/app.test.ts"])),
            }),
            encoding="utf-8",
        )

        # 2) Orchestrator (role=None) WITH valid red proof: safe in-worktree rm gets backed up and
        #    forwarded as decision="allow", without logging a false sandbox_bypass prompt event.
        res, _ = self.run_hook(
            "run_command",
            {"CommandLine": "rm -f _diag_tmp.ts", "BypassSandbox": True},
            cwd=wt,
        )
        self.assertEqual(res.get("decision"), "allow", res)
        self.assertIn("backup_gate.py", res.get("reason", ""))
        self.assertIn("Backed up", res.get("reason", ""))
        prompt_log = self.home / ".claude" / "harness" / "prompt-events.jsonl"
        if prompt_log.is_file():
            self.assertNotIn("sandbox_bypass", prompt_log.read_text(encoding="utf-8"))

        # 3) Coder role WITH valid red proof: safe non-test rm gets decision="allow".
        coder_ok, _ = self.run_hook(
            "run_command",
            {"CommandLine": "rm -f _diag_tmp.ts", "BypassSandbox": True},
            cwd=wt,
            HARNESS_ROLE="coder",
        )
        self.assertEqual(coder_ok.get("decision"), "allow", coder_ok)
        self.assertIn("backup_gate.py", coder_ok.get("reason", ""))

        # 4) Coder role WITH valid red proof deleting a test file: tests_first deny MUST beat allow.
        coder_test_rm, _ = self.run_hook(
            "run_command",
            {"CommandLine": "rm -f tests/app.test.ts", "BypassSandbox": True},
            cwd=wt,
            HARNESS_ROLE="coder",
        )
        self.assertEqual(coder_test_rm.get("decision"), "deny", coder_test_rm)
        self.assertIn("tests_first.py", coder_test_rm.get("reason", ""))

        # 5) Coder role deleting outside its worktree: check_writer_boundary MUST deny.
        coder_outside, _ = self.run_hook(
            "run_command",
            {"CommandLine": f"rm -f {self.source}", "BypassSandbox": True},
            cwd=wt,
            HARNESS_ROLE="coder",
        )
        self.assertEqual(coder_outside.get("decision"), "deny", coder_outside)

        # 6) Main branch rm: branch_guard deny MUST beat backup_gate allow.
        main_rm, _ = self.run_hook(
            "run_command",
            {"CommandLine": "rm -f src/app.py", "BypassSandbox": True},
            cwd=self.repo,
        )
        self.assertEqual(main_rm.get("decision"), "deny", main_rm)
        self.assertIn("branch_guard.py", main_rm.get("reason", ""))

        # 7) Out-of-project rm by interactive orchestrator: never allowed, and force_ask overrides permissions.allow.
        #    The file lies outside /tmp and $TMPDIR, where a removal does not ask (#993).
        outside_dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="harness-gemini-outside-", dir="/var/tmp")))
        self.addCleanup(shutil.rmtree, outside_dir, True)
        outside = outside_dir / "outside.txt"
        outside.write_text("keep\n", encoding="utf-8")
        out_rm, _ = self.run_hook(
            "run_command",
            {"CommandLine": f"rm -f {outside}", "BypassSandbox": True},
            cwd=wt,
        )
        self.assertEqual(out_rm.get("decision"), "force_ask", out_rm)

        # 8) Out-of-project rm in headless orchestrator: recoverable deny instead of print-mode cancel.
        out_rm_headless, _ = self.run_hook(
            "run_command",
            {"CommandLine": f"rm -f {outside}", "BypassSandbox": True},
            cwd=wt,
            HARNESS_HEADLESS="1",
        )
        self.assertEqual(out_rm_headless.get("decision"), "deny", out_rm_headless)

        # 9) Headless BypassSandbox pre-check against agy settings.json permissions.allow:
        #    un-allowlisted commands get a recoverable PreToolUse deny instead of canceling the cascade,
        #    while allowlisted commands (and backed-up rm when command(rm) is allowlisted) pass cleanly.
        agy_settings = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        agy_settings.parent.mkdir(parents=True, exist_ok=True)
        agy_settings.write_text(
            json.dumps({"permissions": {"allow": ["command(harness-work)", "command(rm)"]}}),
            encoding="utf-8",
        )
        unallowed_bypass, _ = self.run_hook(
            "run_command",
            {"CommandLine": "chmod +x script.sh", "BypassSandbox": True},
            cwd=wt,
            HARNESS_HEADLESS="1",
        )
        self.assertEqual(unallowed_bypass.get("decision"), "deny", unallowed_bypass)
        self.assertIn("permissions.allow", unallowed_bypass.get("reason", ""))

        unallowed_coder, _ = self.run_hook(
            "run_command",
            {"CommandLine": "chmod +x script.sh", "BypassSandbox": True},
            cwd=wt,
            HARNESS_ROLE="coder",
        )
        self.assertEqual(unallowed_coder.get("decision"), "deny", unallowed_coder)

        allowed_bypass, _ = self.run_hook(
            "run_command",
            {"CommandLine": "harness-work start 81 --json", "BypassSandbox": True},
            cwd=wt,
            HARNESS_HEADLESS="1",
        )
        self.assertEqual(allowed_bypass, {}, allowed_bypass)

        allowed_rm_headless, _ = self.run_hook(
            "run_command",
            {"CommandLine": "rm -f _diag_tmp.ts", "BypassSandbox": True},
            cwd=wt,
            HARNESS_HEADLESS="1",
        )
        self.assertEqual(allowed_rm_headless.get("decision"), "allow", allowed_rm_headless)
