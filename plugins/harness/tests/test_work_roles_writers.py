"""Codex writer roles: the workspace-write sandbox, readiness and refusal, detached breaker scratch (#563, #594)."""
import json
from pathlib import Path
import sys

from work_roles_support import CREDS, PLUGIN, WriterFixture
from work_support import setUpModule, tearDownModule, write


BYPASS = "--dangerously-bypass-approvals-and-sandbox"


class WriterRoles(WriterFixture):
    def assert_never_asks(self, argv):
        """codex-cli 0.174.0 exec ignores the root `-a never`: the policy also follows `exec` as a session flag (#602)."""
        after = argv[argv.index("exec") + 1:]
        self.assertIn(("-c", 'approval_policy="never"'), list(zip(after, after[1:])))

    def assert_workspace_write(self, argv):
        """Codex's own workspace-write sandbox, network off and no extra writable roots, guard hooks on."""
        self.assertEqual(argv[argv.index("-s") + 1], "workspace-write")
        self.assertNotIn(BYPASS, argv)
        self.assertNotIn("hooks", [v for k, v in zip(argv, argv[1:]) if k == "--disable"])
        self.assertFalse([a for a in argv if "network_access" in a and "true" in a.lower()])
        self.assertFalse([a for a in argv if "writable_roots" in a and a.partition("=")[2].strip() != "[]"])

    def test_check_not_ready_refuses(self):
        self.reply.write_text(json.dumps({"ready": False, "items": [
            {"name": "hooks", "ok": False, "detail": "untrusted"},
            {"name": "canary", "ok": False, "detail": "never run"}]}))
        result = self.start("coder")
        self.assertOneLineError(result, "hooks", "canary")
        args = json.loads(self.receipt.read_text())
        self.assertEqual(args[:4], ["check", "--json", "--repo", self.repo])
        self.assertEqual(args[args.index("--target") + 1], self.linked)
        self.assertEqual(args[args.index("--role") + 1], "coder")
        self.assert_no_launch()

    def test_preflight_change_of_branch_at_same_head_refuses(self):
        self.environment["SWITCH_BRANCH"] = self.linked
        result = self.start("coder")
        self.assertOneLineError(result, "ticket")
        self.assert_no_launch()

    def test_writer_launch_flags_and_env(self):
        cache = self.read_json(self.cache_path())
        cache["labels"] = ["risk:high"]
        write(self.cache_path(), json.dumps(cache))
        record, (argv, _, cwd, env, _) = self.run_role("coder")
        self.assertEqual((cwd, record["sandbox"], env["HARNESS_ROLE"]), (self.linked, "workspace-write", "coder"))
        self.assert_workspace_write(argv)
        self.assertFalse(set(CREDS).intersection(env))
        self.assertNotIn("--trust", argv)
        self.assertNotIn("--dangerously-bypass-hook-trust", argv)
        readiness = json.loads(self.receipt.read_text())
        self.assertEqual((record["model"], record["effort"]), ("gpt-6.2-sol", "xhigh"))
        self.assertEqual(readiness[readiness.index("--model") + 1], record["model"])
        self.assertEqual(readiness[readiness.index("--effort") + 1], record["effort"])
        self.assertEqual(argv[argv.index("-m") + 1], record["model"])
        self.assertIn('model_reasoning_effort="xhigh"', argv)
        for arg in ("agents.enabled=false", "mcp_servers.probe.enabled=false"):
            self.assertIn(arg, argv)

    def test_every_writer_launches_in_workspace_write(self):
        scratch = self.make_scratch()
        for role, extra, where in (("test-author", (), self.linked),
                                   ("test-breaker", ("--scratch", str(scratch)), str(scratch))):
            with self.subTest(role=role):
                record, (argv, _, cwd, env, _) = self.run_role(role, *extra)
                self.assertEqual((cwd, record["sandbox"], env["HARNESS_ROLE"]), (where, "workspace-write", role))
                self.assert_workspace_write(argv)
                self.assert_never_asks(argv)

    def test_writer_launches_without_managed_policy_or_one_shot_shell(self):
        # No /etc/codex/requirements.toml (no managed requirements) and the stock interactive shell: with trust
        # and the guard hook in place a writer launches.
        for mode in ("unmanaged", "interactive"):
            with self.subTest(mode=mode):
                self.environment["SHELL_MODE"] = mode
                record, (argv, _, _, _, _) = self.run_role("test-author")
                self.assertEqual(record["outcome"], "ok")
                self.assert_workspace_write(argv)

    def test_writer_sandbox_refusals(self):
        extra_root = str(Path(self.tmp) / "extra")
        for forced, needles in (({"sandbox_mode": "danger-full-access"}, ("sandbox", "workspace-write")),
                                ({"sandbox_mode": "read-only"}, ("sandbox", "workspace-write")),
                                ({"sandbox_workspace_write": {"network_access": True}}, ("sandbox", "network")),
                                ({"sandbox_workspace_write": {"writable_roots": [extra_root]}}, ("sandbox", "writable"))):
            with self.subTest(forced=forced):
                self.environment["SANDBOX"] = json.dumps(forced)
                result = self.start("coder")
                self.assertOneLineError(result)
                self.assertTrue(any(n in result.stderr.lower() for n in needles), result.stderr)
                self.assert_no_launch()

    def test_writer_requires_saved_target_trust_and_enabled_hook(self):
        for mode, message in (("no-trust", "trust"), ("disabled-hook", "hook"), ("unsafe-policy", "environment")):
            with self.subTest(mode=mode):
                self.environment["SHELL_MODE"] = mode
                self.assertOneLineError(self.start("coder"), message)
                self.assert_no_launch()

    def test_role_flags_keep_full_for_the_orchestrator(self):
        sys.path.insert(0, str(PLUGIN / "lib"))
        try:
            from harness_lib import codex
        finally:
            sys.path.pop(0)
        self.assert_workspace_write(codex.role_flags("gpt-6.2-sol", "high", "workspace-write", self.linked))
        full = codex.role_flags("gpt-6.2-sol", "high", "full", self.linked)
        self.assertIn(BYPASS, full)
        self.assertNotIn("-s", full)

    def test_breaker_rejects_missing_and_non_scratch_paths(self):
        for extra in ([], ["--scratch", self.repo], ["--scratch", self.linked]):
            with self.subTest(extra=extra):
                self.assertOneLineError(self.start("test-breaker", *extra), "scratch")
                self.assert_no_launch()

    def test_breaker_needs_and_uses_scratch(self):
        scratch = self.make_scratch()
        record, (_, _, cwd, _, _) = self.run_role("test-breaker", "--scratch", str(scratch))
        self.assertEqual((record["cwd"], cwd), (str(scratch), str(scratch)))

    def test_merged_role_settings_include_app_variables_and_remove_auth(self):
        sys.path.insert(0, str(PLUGIN / "lib"))
        try:
            from harness_lib import codex
        finally:
            sys.path.pop(0)
        write(str(Path(self.home) / ".claude/settings.json"), json.dumps({"env": {
            "APP_REGION": "machine", "APP_PORT": 3000, "OPENAI_API_KEY": "machine-secret"}}))
        write(str(Path(self.linked) / ".claude/settings.json"), json.dumps({"env": {
            "APP_REGION": "project", "GH_TOKEN": "project-secret", "VENDOR_API_KEY": "project-key",
            "AWS_ACCESS_KEY_ID": "fixture-id", "NPM_TOKEN": "npm", "PROJECT_PASSWORD": "pw",
            "SERVICE_PASSWD": "pw"}}))
        write(str(Path(self.linked) / ".claude/settings.local.json"), json.dumps({"env": {
            "APP_REGION": "local", "HARNESS_SECRET_PROBE": "flag", "ANTHROPIC_AUTH_TOKEN": "local-secret"}}))
        env = codex.role_settings_env({"APP_REGION": "inherited", "GITHUB_TOKEN": "old-secret",
                                       "SERVICE_AUTH_TOKEN": "inherited", "AWS_SECRET_ACCESS_KEY": "fixture-secret",
                                       "NODE_AUTH_TOKEN": "node", "API_KEY": "api", "TOKEN": "token",
                                       "PASSWORD": "pw", "PASSWD": "pw"},
                                      self.home, self.linked)
        self.assertEqual(env, {"APP_REGION": "local", "APP_PORT": "3000", "HARNESS_SECRET_PROBE": "flag"})

    def test_settings_env_laid_in(self):
        self.environment.update(CLAUDE_VERIFY_CMD="inherited", HARNESS_TEST_CMD="inherited")
        for folder, filename, values in (
            (self.home, "settings.json", {"CLAUDE_VERIFY_CMD": "machine", "HARNESS_TEST_CMD": "machine"}),
            (self.linked, "settings.json", {"CLAUDE_VERIFY_CMD": "project", "OPENAI_API_KEY": "fixture-key"}),
            (self.linked, "settings.local.json", {"HARNESS_TEST_CMD": "local", "APP_REGION": "local", "GH_TOKEN": "fixture-token"}),
        ):
            write(str(Path(folder) / ".claude" / filename), json.dumps({"env": values}))
            if folder == self.linked:
                self.git(self.linked, "add", "-f", ".claude/" + filename)
                self.git(self.linked, "commit", "-qm", "fixture settings")
            with self.subTest(filename=filename, folder=folder):
                _, (argv, _, _, env, _) = self.run_role("reviewer")
                self.assertEqual(env["CLAUDE_VERIFY_CMD"], "machine" if folder == self.home else "project")
                self.assertEqual(env["HARNESS_TEST_CMD"], "local" if filename == "settings.local.json" else "machine")
                if filename == "settings.local.json":
                    self.assertEqual(env["APP_REGION"], "local")
                self.assertFalse(set(CREDS).intersection(env))
                self.assertNotIn("fixture-key", str(argv))
                self.assertNotIn("fixture-token", str(argv))

    def test_read_only_rejects_reintroduced_credentials(self):
        self.environment["SHELL_MODE"] = "unsafe-policy"
        self.assertOneLineError(self.start("reviewer"), "environment")
        self.assert_no_launch()

    def test_read_only_roles_stay_read_only(self):
        for role in ("planner", "reviewer"):
            with self.subTest(role=role):
                record, (argv, _, _, _, _) = self.run_role(role)
                self.assertEqual((record["sandbox"], argv[argv.index("-s") + 1]), ("read-only", "read-only"))
                self.assert_never_asks(argv)
                self.assertFalse(self.receipt.exists())
