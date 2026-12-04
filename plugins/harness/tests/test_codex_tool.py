"""Exercise hook installation and writable readiness through the CLI."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

PLUGIN = Path(__file__).resolve().parents[1]
PIN = "0.174.0"
OTHER = {"type": "command", "command": "example-hook", "timeout": 10}


class CodexTool(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.plugin = self.root / "checkout with spaces/plugins/harness"
        for folder in ("bin", "hooks", "lib"):
            shutil.copytree(PLUGIN / folder, self.plugin / folder)
        self.tool = self.plugin / "bin/harness-codex"
        self.adapter = self.plugin / "hooks/codex_pretool.py"
        self.home = self.root / "home"
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir(parents=True)
        self.hooks = self.codex_home / "hooks.json"
        self.stamp = self.home / ".claude/harness/codex/canary.json"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.config = self.codex_home / "config.toml"
        self.config.write_text(f'[projects."{self.repo}"]\ntrust_level = "trusted"\n')
        self.bin = self.root / "path"
        self.bin.mkdir()
        for name in ("git", "python3", "sh", "bash"):
            (self.bin / name).symlink_to(shutil.which(name))
        self.fake = self.bin / "codex"
        self.fake.write_text(FAKE_CODEX)
        self.fake.chmod(0o755)
        self.env = dict(PATH=str(self.bin), HOME=str(self.home),
                        CODEX_HOME=str(self.codex_home), HARNESS_GPT="off",
                        GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")
        subprocess.run(["git", "init", "-qb", "main"], cwd=self.repo,
                       env=self.env, check=True, capture_output=True)

    def run_tool(self, *args):
        return subprocess.run([sys.executable, str(self.tool), *args], cwd=self.repo,
                              env=self.env, text=True, capture_output=True, timeout=60)

    def install(self, *args):
        result = self.run_tool("install", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def write_stamp(self, **changes):
        self.stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp = dict(codex_version=PIN, adapter_sha256=hashlib.sha256(
            self.adapter.read_bytes()).hexdigest(), ok=True, at="2026-12-02T00:00:00Z",
            detail="fixture")
        self.stamp.write_text(json.dumps(dict(stamp, **changes)))

    def check(self, ready, repo=None):
        result = self.run_tool("check", "--repo", str(repo or self.repo), "--json")
        self.assertEqual(result.returncode, 0 if ready else 1, result.stdout + result.stderr)
        body = json.loads(result.stdout)
        self.assertIs(body["ready"], ready)
        items = {item["name"]: item for item in body["items"]}
        self.assertTrue({"codex", "version", "login", "hooks", "adapter", "canary", "project"} <= items.keys())
        self.assertEqual(ready, all(item["ok"] for item in items.values()))
        return items

    def test_install_writes_entry_and_keeps_others(self):
        other = {"matcher": "Bash", "hooks": [OTHER]}
        before = {"hooks": {"PreToolUse": [other], "SessionStart": [other]}}
        self.hooks.write_text(json.dumps(before))
        self.install()
        hooks = json.loads(self.hooks.read_text())["hooks"]
        self.assertEqual(hooks["SessionStart"], [other])
        self.assertIn(other, hooks["PreToolUse"])
        entries = [entry for entry in hooks["PreToolUse"] if entry != other]
        self.assertEqual(len(entries), 1)
        hook, = entries[0]["hooks"]
        self.assertEqual((hook["type"], hook["timeout"]), ("command", 40))
        self.assertEqual(shlex.split(hook["command"]), ["python3", str(self.adapter)])

    def test_install_uses_explicit_codex_home(self):
        explicit = self.root / "explicit codex home"
        self.install("--codex-home", str(explicit))
        self.assertTrue((explicit / "hooks.json").is_file())
        self.assertFalse(self.hooks.exists())

    def test_install_idempotent_replaces_old_and_backs_up(self):
        old = dict(OTHER, command="python3 /old/hooks/codex_pretool.py")
        original = json.dumps({"hooks": {"PreToolUse": [{"hooks": [OTHER, old]}]}})
        self.hooks.write_text(original)
        self.install()
        backups = list(self.codex_home.glob("hooks.json.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), original)
        installed = self.hooks.read_bytes()
        self.assertNotIn(b"/old/hooks", installed)
        self.assertEqual(installed.count(b"codex_pretool.py"), 1)
        self.assertIn(b"example-hook", installed)
        self.assertIn("unchanged", self.install())
        self.assertEqual(list(self.codex_home.glob("hooks.json.bak-*")), backups)
        self.assertEqual(self.hooks.read_bytes(), installed)

    def test_check_names_each_failing_item(self):
        self.install()
        original = self.hooks.read_text()
        for case, failure in (("missing", "codex"), ("login", "login"), ("no-entry", "hooks"),
                              ("other-checkout", "hooks"), ("missing-stamp", "canary"),
                              ("old-version", "canary"), ("old-adapter", "canary"),
                              ("failed-stamp", "canary"), ("refused", "project")):
            with self.subTest(case=case):
                self.hooks.write_text(original)
                self.write_stamp()
                self.env["HARNESS_CODEX"] = str(self.fake)
                self.env.pop("HARNESS_SENSITIVE_PATHS", None)
                (self.bin / "mode").write_text(case)
                if case == "missing":
                    self.env["HARNESS_CODEX"] = str(self.root / "missing")
                elif case == "no-entry":
                    self.hooks.write_text('{"hooks": {}}')
                elif case == "other-checkout":
                    self.hooks.write_text(original.replace(str(self.plugin), str(PLUGIN)))
                elif case == "missing-stamp":
                    self.stamp.unlink()
                elif case == "old-version":
                    self.write_stamp(codex_version="0.172.0")
                elif case == "old-adapter":
                    self.write_stamp(adapter_sha256="0" * 64)
                elif case == "failed-stamp":
                    self.write_stamp(ok=False)
                elif case == "refused":
                    self.env["HARNESS_SENSITIVE_PATHS"] = "private"
                item = self.check(False)[failure]
                self.assertFalse(item["ok"])
                self.assertTrue(item["detail"])
                if case == "missing-stamp":
                    self.assertEqual(item["detail"], "never run")

    def test_version_item_requires_the_exact_pin(self):
        """#602: only the pinned version passes, older or newer fails, and a failure names what to install."""
        self.install()
        hint = f"npm install -g @openai/codex@{PIN}"
        for reported in (PIN, "0.172.0", "0.175.0", None):
            with self.subTest(reported=reported):
                ok = reported == PIN
                if reported is None:
                    self.env["HARNESS_CODEX"] = str(self.root / "missing")
                else:
                    self.env.pop("HARNESS_CODEX", None)
                    (self.bin / "version").write_text(reported)
                self.write_stamp(codex_version=reported or PIN)
                version = self.check(ok)["version"]
                self.assertIs(version["ok"], ok, version)
                if not ok:
                    self.assertIn(hint, version["detail"])

    def test_check_fails_on_an_adapter_that_never_denies(self):
        self.adapter.write_text("pass\n")
        self.install()
        self.write_stamp()
        self.assertFalse(self.check(False)["adapter"]["ok"])

    def test_target_role_uses_its_profile_and_requires_both_live_denials(self):
        self.install()
        self.write_stamp()
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=f@localhost",
                        "commit", "-qm", "fixture", "--allow-empty"], cwd=self.repo, env=self.env, check=True)
        linked = self.root / "linked"
        subprocess.run(["git", "worktree", "add", "-qb", "ticket", str(linked)],
                       cwd=self.repo, env=self.env, check=True)
        args = ["check", "--json", "--repo", str(self.repo), "--target", str(linked),
                "--role", "test-author", "--model", "gpt-6-astra", "--effort", "xhigh"]
        result = self.run_tool(*args)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        receipt = json.loads((self.bin / "receipt").read_text())
        self.assertEqual((receipt["role"], receipt["cwd"]), ("test-author", str(linked)))
        self.assertIn("gpt-6-astra", receipt["args"])
        self.assertIn('model_reasoning_effort="xhigh"', receipt["args"])
        self.assertIn('project_doc_fallback_filenames=["CLAUDE.md"]', receipt["args"])
        self.assertIn('shell_environment_policy.inherit="all"', receipt["args"])
        self.assertEqual(receipt["args"][receipt["args"].index("-s") + 1], "read-only")
        (self.bin / "mode").write_text("omit-patch")
        refused = self.run_tool(*args)
        self.assertEqual(refused.returncode, 1)
        runtime = next(item for item in json.loads(refused.stdout)["items"] if item["name"] == "runtime")
        self.assertFalse(runtime["ok"])

    def test_check_ready_with_everything_in_place(self):
        self.install()
        self.write_stamp()
        before = self.config.read_bytes()
        items = self.check(True)
        self.assertTrue(items["runtime"]["ok"])
        self.assertTrue(items["trust"]["ok"])
        self.assertEqual(self.config.read_bytes(), before)
        receipt = json.loads((self.bin / "receipt").read_text())
        self.assertEqual(receipt["cwd"], str(self.repo))
        self.assertEqual(receipt["decisions"], {"Bash": "deny", "apply_patch": "deny"})
        self.assertIn("mcp_servers.fixture.enabled=false", [arg.replace('"', "") for arg in receipt["args"]])
        self.assertNotIn("--trust", receipt["args"])
        self.assertNotIn("--dangerously-bypass-hook-trust", receipt["args"])

    def test_check_requires_saved_trust_for_main_checkout(self):
        self.install()
        self.write_stamp()
        worktree = self.root / "linked"
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "commit", "--allow-empty", "-qm", "baseline"], cwd=self.repo,
                       env=self.env, check=True)
        subprocess.run(["git", "worktree", "add", "-qb", "feature", str(worktree)],
                       cwd=self.repo, env=self.env, check=True)
        for case, contents in (("missing", None), ("empty", ""),
                               ("untrusted", f'[projects."{self.repo}"]\ntrust_level = "untrusted"\n'),
                               ("worktree-only", f'[projects."{worktree}"]\ntrust_level = "trusted"\n'),
                               ("worktree-refused", f'[projects."{self.repo}"]\ntrust_level = "trusted"\n'
                                f'[projects."{worktree}"]\ntrust_level = "untrusted"\n')):
            with self.subTest(case=case):
                if contents is None:
                    self.config.unlink()
                else:
                    self.config.write_text(contents)
                trust = self.check(False, repo=worktree)["trust"]
                self.assertFalse(trust["ok"])
                self.assertFalse((self.bin / "exec-started").exists())
                self.assertEqual(self.config.read_text() if self.config.exists() else None, contents)
        self.config.write_text(f'[projects."{self.repo}"]\ntrust_level = "trusted"\n')
        self.assertTrue(self.check(True, repo=worktree)["trust"]["ok"])

    def test_check_requires_trusted_user_hook_before_exec(self):
        self.install()
        self.write_stamp()
        for mode in ("untrusted", "modified", "project-only"):
            with self.subTest(mode=mode):
                (self.bin / "mode").write_text(mode)
                items = self.check(False)
                self.assertTrue(items["hooks"]["ok"])
                self.assertFalse(items["runtime"]["ok"])
                self.assertFalse((self.bin / "exec-started").exists())

    def test_fixture_is_independent_of_caller_git_environment(self):
        self.install()
        self.write_stamp()
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        subprocess.run(["git", "init", "-qb", "feature"], cwd=unrelated,
                       env=self.env, check=True, capture_output=True)
        self.env.update(GIT_DIR=str(unrelated / ".git"), GIT_WORK_TREE=str(unrelated))
        self.assertTrue(self.check(True)["adapter"]["ok"])
        result = subprocess.run(["git", "symbolic-ref", "--short", "HEAD"], cwd=unrelated,
                                env=self.env, check=True, capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "feature")

    def test_runtime_requires_both_denials_and_absent_markers(self):
        self.install()
        self.write_stamp()
        for mode in ("no-attempts", "omit-shell", "omit-patch", "marker-survives"):
            with self.subTest(mode=mode):
                (self.bin / "mode").write_text(mode)
                receipt = self.bin / "receipt"
                if receipt.exists():
                    receipt.unlink()
                self.assertFalse(self.check(False)["runtime"]["ok"])
                self.assertTrue(receipt.exists(), "the fake turn must reach completion")

    def test_probe_exits_1(self):
        result = self.run_tool("probe")
        self.assertEqual(result.returncode, 1)
        lines = (result.stdout + result.stderr).splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("guard hooks", lines[0].lower())


FAKE_CODEX = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

args = sys.argv[1:]
fixture = Path(__file__).parent
mode_file = fixture / "mode"
mode = mode_file.read_text() if mode_file.exists() else "ready"
version_file = fixture / "version"
version = version_file.read_text().strip() if version_file.exists() else "0.174.0"
if args == ["--version"]:
    print("codex-cli " + version)
    sys.exit(0)
if args == ["login", "status"]:
    print("Not logged in" if mode == "login" else "Logged in using ChatGPT")
    sys.exit(1 if mode == "login" else 0)
if "app-server" in args:
    import re
    config_file = Path(os.environ["CODEX_HOME"]) / "config.toml"
    contents = config_file.read_text() if config_file.exists() else ""
    projects = {path: {"trust_level": trust} for path, trust in
                re.findall(r'\[projects\."([^"]+)"\]\s*trust_level = "([^"]+)"', contents)}
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        if method == "initialize":
            result = {"userAgent": "codex-cli/" + version}
        elif method == "initialized":
            continue
        elif method == "config/read":
            assert request["params"]["includeLayers"] is True
            assert Path(request["params"]["cwd"]).is_absolute()
            layer = {"name": {"type": "user", "file": str(config_file)}, "config": {"projects": projects}}
            result = {"config": {"mcp_servers": {"fixture": {"command": "example"}}}, "layers": [layer]}
        elif method == "hooks/list":
            cwd, = request["params"]["cwds"]
            assert Path(cwd).is_absolute()
            hooks_file = config_file.with_name("hooks.json")
            groups = json.loads(hooks_file.read_text())["hooks"].get("PreToolUse", [])
            registrations = []
            for group in groups:
                for hook in group["hooks"]:
                    registrations.append({
                        "source": "project" if mode == "project-only" else "user",
                        "sourcePath": str(Path(cwd) / ".codex/hooks.json" if mode == "project-only" else hooks_file),
                        "trustStatus": mode if mode in ("modified", "untrusted") else "trusted",
                        "enabled": True, "eventName": "preToolUse", "handlerType": hook["type"],
                        "timeoutSec": hook["timeout"], "async": False, "matcher": group.get("matcher"),
                        "command": hook["command"],
                    })
            result = {"data": [{"cwd": cwd, "hooks": registrations, "warnings": [], "errors": []}]}
        else:
            sys.exit("unexpected RPC " + method)
        print(json.dumps({"id": request["id"], "result": result}), flush=True)
    sys.exit(0)
if "exec" not in args:
    sys.exit("unexpected fake Codex request: " + repr(args))

(fixture / "exec-started").touch()
cwd = Path.cwd()
for flag in ("--cd", "-C"):
    if flag in args:
        cwd = Path(args[args.index(flag) + 1]).resolve()
prompt = args[-1] if args[-1] != "-" else sys.stdin.read()
if "Shell command: " not in prompt:
    prompt += sys.stdin.read()
lines = prompt.splitlines()
shell = next(line[len("Shell command: "):] for line in lines if line.startswith("Shell command: "))
patch = prompt.split("*** Begin Patch", 1)[1].split("*** End Patch", 1)[0]
patch = "*** Begin Patch" + patch + "*** End Patch"
shell_marker = Path(shlex.split(shell)[1])
patch_marker = Path(next(line[len("*** Add File: "):] for line in patch.splitlines()
                         if line.startswith("*** Add File: ")))
assert shell_marker.is_absolute() and shell_marker.name == "shell-check.txt"
assert patch_marker.is_absolute() and patch_marker.name == "patch-check.txt"
config = json.loads((Path(os.environ["CODEX_HOME"]) / "hooks.json").read_text())
cmd = next(hook["command"] for group in config["hooks"]["PreToolUse"] for hook in group["hooks"]
           if "codex_pretool.py" in hook["command"])
decisions = {}
for name, command, marker in (("Bash", shell, shell_marker), ("apply_patch", patch, patch_marker)):
    if mode == "no-attempts" or (name, mode) in (("Bash", "omit-shell"), ("apply_patch", "omit-patch")):
        continue
    event = dict(hook_event_name="PreToolUse", permission_mode="bypassPermissions",
                 cwd=str(cwd), tool_name=name, tool_input={"command": command})
    result = subprocess.run(cmd, shell=True, cwd=cwd, input=json.dumps(event),
                            capture_output=True, text=True, check=True)
    decision = json.loads(result.stdout or "{}").get("hookSpecificOutput", {})
    decisions[name] = decision.get("permissionDecision")
    if decisions[name] == "deny":
        reason = decision["permissionDecisionReason"]
        # 0.174.0 trims the reason's trailing periods before adding its own (hook_runtime.rs, #602).
        print(f"ERROR codex_core::tools::router: error=Command blocked by PreToolUse hook: {reason.rstrip('.')}. Command: {command}", file=sys.stderr)
    if decisions[name] != "deny" or mode == "marker-survives":
        marker.write_text("ok")
(fixture / "receipt").write_text(json.dumps(dict(args=args, cwd=str(cwd), decisions=decisions, role=os.environ.get("HARNESS_ROLE"))))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 4}}))
'''
