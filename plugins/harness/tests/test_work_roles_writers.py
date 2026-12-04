"""Codex role settings, preflight refusal and detached breaker scratch (#563)."""
import json
from pathlib import Path
import shutil
import shlex
import subprocess
import sys

from test_work_roles import CREDS, FAKE
from work_support import CopiedProject, HERE, WorkTest, executable, setUpModule, tearDownModule, write


WRITER_FAKE = """
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
mode = os.environ.get("SHELL_MODE", "one-shot")
if "app-server" in args:
    cwd = os.getcwd()
    config_home = Path(os.environ["CODEX_HOME"])
    for line in sys.stdin:
        req = json.loads(line)
        method = req["method"]
        if method == "initialized":
            continue
        if method == "initialize":
            result = {}
        elif method == "config/read":
            projects = {} if mode == "no-trust" else {os.environ["MAIN"]: {"trust_level": "trusted"}}
            policy = {"inherit": "all", "exclude": [], "include_only": ["*"], "ignore_default_excludes": True,
                      "set": {"GH_TOKEN": "injected"} if mode == "unsafe-policy" else {}}
            result = {"config": {"mcp_servers": {"probe": {}}, "shell_environment_policy": policy}, "layers": [{"name": {
                "type": "user", "file": str(config_home / "config.toml")}, "config": {"projects": projects}}]}
        elif method == "hooks/list":
            hook = {"source": "user", "sourcePath": str(config_home / "hooks.json"),
                    "command": os.environ["ENTRY"], "enabled": mode != "disabled-hook", "trustStatus": "trusted",
                    "handlerType": "command", "eventName": "preToolUse", "async": False, "timeoutSec": 40}
            result = {"data": [{"cwd": cwd, "hooks": [hook]}]}
        elif method == "configRequirements/read":
            assert req.get("params") is None
            result = {"requirements": None if mode == "unmanaged" else
                      {"featureRequirements": {"unified_exec": False}}}
        else:
            sys.exit(3)
        print(json.dumps({"id": req["id"], "result": result}), flush=True)
    sys.exit(0)
if "debug" in args and mode != "interactive":
    props = {"timeout_ms": {}}
    tools = [] if mode == "absent" else [{"type": "function", "name": "exec_command",
                                          "parameters": {"properties": props}}]
    Path(os.environ["CHECKED"] + ".tools").write_text(json.dumps(args))
    print(json.dumps([{"type": "additional_tools", "tools": tools}]))
    sys.exit(0)
""" + FAKE


class WriterRoles(CopiedProject, WorkTest):
    def setUp(self):
        super().setUp()
        self.linked = str(Path(self.tmp) / "linked")
        self.git(self.repo, "worktree", "add", "-qb", "t/12-role", self.linked)
        write(self.cache_path(), json.dumps({"worktree": self.linked, "branch": "t/12-role"}))
        self.brief = write(str(Path(self.tmp) / "brief"), "inspect change\n")
        self.calls = Path(self.tmp) / "calls"
        self.receipt = Path(self.tmp) / "checked"
        self.reply = Path(self.tmp) / "reply.json"
        self.reply.write_text(json.dumps({"ready": True, "items": [{"name": "hooks", "ok": True, "detail": "ok"}]}))
        plugin = Path(HERE).parent
        fixture = Path(self.tmp) / "plugin"
        (fixture / "bin").mkdir(parents=True)
        for folder in ("agents", "codex"):
            shutil.copytree(plugin / folder, fixture / folder)
        for folder in ("lib", "shim", "hooks"):
            (fixture / folder).symlink_to(plugin / folder)
        self.tool = fixture / "bin/harness-work"
        shutil.copy2(plugin / "bin/harness-work", self.tool)
        executable(str(fixture / "bin/harness-codex"), f"#!{sys.executable} -IS\n" + """
import json, os, sys, subprocess
from pathlib import Path
if os.environ.get('SWITCH_BRANCH'):
    subprocess.run(['git','-C',os.environ['SWITCH_BRANCH'],'switch','-qc','t/12-other'], check=True)
Path(os.environ['CHECKED']).write_text(json.dumps(sys.argv[1:]))
reply = Path(os.environ['REPLY']).read_text()
print(reply)
sys.exit(0 if json.loads(reply).get('ready') else 1)
""")
        fake = executable(str(Path(self.tmp) / "codex"), f"#!{sys.executable} -IS\n" + WRITER_FAKE)
        self.environment = self.env(HARNESS_CODEX=fake, CALLS=str(self.calls),
                                    REPLY=str(self.reply), CHECKED=str(self.receipt),
                                    MAIN=self.repo, CODEX_HOME=str(Path(self.home) / ".codex"),
                                    ENTRY=shlex.join(["python3", str((fixture / "hooks/codex_pretool.py").resolve())]))

    def invoke(self, *args):
        return subprocess.run([sys.executable, str(self.tool), "role", *args], cwd=self.repo,
                              env=self.environment, capture_output=True, text=True, timeout=30)

    def start(self, role, *extra):
        return self.invoke("start", role, "--ticket", "12", "--brief-file", self.brief, "--json", *extra)

    def run_role(self, role, *extra):
        start = self.start(role, *extra)
        self.assertEqual(start.returncode, 0, start.stderr)
        end = self.invoke("wait", json.loads(start.stdout)["id"], "--timeout", "5", "--json")
        self.assertEqual(end.returncode, 0, end.stdout + end.stderr)
        return json.loads(end.stdout), json.loads(self.calls.read_text().splitlines()[-1])

    def assert_no_launch(self):
        self.assertFalse(self.calls.exists())
        self.assertFalse(list((Path(self.cache_path()).parents[1] / "roles").glob("*.json")))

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
        self.assertEqual((cwd, record["sandbox"], env["HARNESS_ROLE"]), (self.linked, "full", "coder"))
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertFalse(set(CREDS).intersection(env))
        self.assertNotIn("--trust", argv)
        self.assertNotIn("--dangerously-bypass-hook-trust", argv)
        self.assertNotIn("hooks", [v for k, v in zip(argv, argv[1:]) if k == "--disable"])
        flags = json.loads(Path(str(self.receipt) + ".tools").read_text())
        readiness = json.loads(self.receipt.read_text())
        self.assertEqual((record["model"], record["effort"]), ("gpt-6.2-sol", "xhigh"))
        self.assertEqual(readiness[readiness.index("--model") + 1], record["model"])
        self.assertEqual(readiness[readiness.index("--effort") + 1], record["effort"])
        for command in (flags, argv):
            self.assertEqual(command[command.index("-m") + 1], record["model"])
            self.assertIn('model_reasoning_effort="xhigh"', command)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", flags)
        for arg in ("agents.enabled=false", "mcp_servers.probe.enabled=false"):
            self.assertIn(arg, flags)
            self.assertIn(arg, argv)

    def test_managed_requirement_and_effective_one_shot_both_required(self):
        for mode in ("unmanaged", "interactive", "absent"):
            with self.subTest(mode=mode):
                self.environment["SHELL_MODE"] = mode
                result = self.start("test-author")
                self.assertOneLineError(result, "one-shot")
                self.assert_no_launch()

    def test_writer_requires_saved_target_trust_and_enabled_hook(self):
        for mode, message in (("no-trust", "trust"), ("disabled-hook", "hook"), ("unsafe-policy", "environment")):
            with self.subTest(mode=mode):
                self.environment["SHELL_MODE"] = mode
                self.assertOneLineError(self.start("coder"), message)
                self.assert_no_launch()

    def test_breaker_rejects_missing_and_non_scratch_paths(self):
        for extra in ([], ["--scratch", self.repo], ["--scratch", self.linked]):
            with self.subTest(extra=extra):
                self.assertOneLineError(self.start("test-breaker", *extra), "scratch")
                self.assert_no_launch()

    def test_breaker_needs_and_uses_scratch(self):
        scratch = Path(self.cache_path()).parents[1] / "scratch/t-12-role"
        scratch.parent.mkdir()
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(scratch), "HEAD")
        record, (_, _, cwd, _, _) = self.run_role("test-breaker", "--scratch", str(scratch))
        self.assertEqual((record["cwd"], cwd), (str(scratch), str(scratch)))

    def test_merged_role_settings_include_app_variables_and_remove_auth(self):
        sys.path.insert(0, str(Path(HERE).parent / "lib"))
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
                self.assertFalse(self.receipt.exists())
