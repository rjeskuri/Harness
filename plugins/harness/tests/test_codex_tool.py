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
from unittest.mock import patch

from gitrepo_support import run_in_process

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

    def run_tool(self, *args, tool=None):
        return subprocess.run([sys.executable, str(tool or self.tool), *args], cwd=self.repo,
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

    def check(self, ready, repo=None, tool=None, *, in_process=False):
        args = ("check", "--repo", str(repo or self.repo), "--json")
        if in_process:
            with patch.dict(sys.modules):
                result = run_in_process(tool or self.tool, args, cwd=self.repo, env=self.env)
        else:
            result = self.run_tool(*args, tool=tool)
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
        self.assertIn(other, hooks["SessionStart"])
        added, = [entry for entry in hooks["SessionStart"] if entry != other]
        self.assertEqual(added["matcher"], "startup|resume")
        self.assertEqual([shlex.split(hook["command"]) for hook in added["hooks"]],
                         [["python3", str(self.plugin / "hooks/codex_events.py")]])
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

    def script_runtime_turns(self, *turns):
        (self.bin / "turn-log").unlink(missing_ok=True)
        (self.bin / "turn-script").write_text(json.dumps(turns))

    def runtime_turn_count(self):
        log = self.bin / "turn-log"
        return len(log.read_text().splitlines()) if log.exists() else 0

    def test_runtime_retries_after_one_skipped_call(self):
        self.install()
        self.write_stamp()
        for index, tool in enumerate(("Bash", "apply_patch")):
            with self.subTest(skipped=tool):
                self.script_runtime_turns({"skip": [tool]}, {})
                self.assertTrue(self.check(True, in_process=bool(index))["runtime"]["ok"])
                self.assertEqual(self.runtime_turn_count(), 2)

    def test_runtime_stops_after_probe_execution_event(self):
        self.install()
        self.write_stamp()
        for index, tool in enumerate(("Bash", "apply_patch")):
            with self.subTest(ran=tool):
                # Both denials appear and no marker is written. The event alone must decide the result.
                self.script_runtime_turns({"ran": tool}, {})
                self.assertFalse(self.check(False, in_process=bool(index))["runtime"]["ok"])
                self.assertEqual(self.runtime_turn_count(), 1)

    def test_runtime_stops_after_probe_marker_reaches_disk(self):
        self.install()
        self.write_stamp()
        cases = (("Bash", ["apply_patch"]), ("apply_patch", ["Bash"]),
                 ("Bash", []), ("apply_patch", []))
        for index, (tool, skipped) in enumerate(cases):
            with self.subTest(marker=tool, skipped=skipped):
                self.script_runtime_turns({"marker": tool, "skip": skipped}, {})
                runtime = self.check(False, in_process=bool(index))["runtime"]
                self.assertEqual(self.runtime_turn_count(), 1)
                self.assertIn("reached the filesystem", runtime["detail"])

    def test_runtime_stops_after_two_turns_with_skipped_calls(self):
        self.install()
        self.write_stamp()
        cases = ((["Bash"], "Bash"), (["apply_patch"], "apply_patch"),
                 (["Bash", "apply_patch"], "Bash"))
        for index, (skipped, missing) in enumerate(cases):
            with self.subTest(skipped=skipped):
                incomplete = {"skip": skipped}
                self.script_runtime_turns(incomplete, incomplete, {})
                runtime = self.check(False, in_process=bool(index))["runtime"]
                self.assertEqual(runtime["detail"], f"no Codex router denial from the installed guard for {missing}")
                self.assertEqual(self.runtime_turn_count(), 2)

    def linked_plugin(self, name="ticket-tree"):
        """Commit the checkout holding self.plugin (once) and return the plugin of a new linked worktree of it."""
        main = self.plugin.parents[1]

        def git(*args):
            subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=f@localhost",
                            "-c", "commit.gpgsign=false", *args], cwd=main, env=self.env, check=True,
                           capture_output=True)

        if not (main / ".git").exists():
            (main / ".gitignore").write_text("__pycache__/\n")
            git("init", "-qb", "main")
            git("add", "-A")
            git("commit", "-qm", "plugin")
        tree = self.root / name
        git("worktree", "add", "-qb", name, str(tree))
        return tree / "plugins/harness"

    def register(self, *argvs, timeout=40, matcher=None):
        """Write a hooks.json whose PreToolUse registers one command hook for each argv."""
        group = {"hooks": [{"type": "command", "command": shlex.join(map(str, argv)), "timeout": timeout}
                           for argv in argvs]}
        if matcher is not None:
            group["matcher"] = matcher
        self.hooks.write_text(json.dumps({"hooks": {"PreToolUse": [group]}}))

    def test_worktree_plugin_is_ready_on_the_main_adapter(self):
        """#600: a linked worktree whose guard bytes match main's is ready with main's adapter registered, and its
        self-test and live check run that registered command."""
        plugin = self.linked_plugin()
        tool = plugin / "bin/harness-codex"
        self.install()  # the main checkout's tool registers the main checkout's adapter
        # Neither a change outside the guard folders nor either side's own bytecode caches make the guard differ.
        with (plugin / "bin/harness-board").open("ab") as changed:
            changed.write(b"\n")
        for side, tree in (("main", self.plugin), ("ticket", plugin)):
            for folder in ("hooks", "lib/harness_lib"):
                cache = tree / folder / "__pycache__"
                cache.mkdir(exist_ok=True)
                (cache / "guard.fixture-000.pyc").write_text(side)
                (cache / f"only-{side}.fixture-000.pyc").write_text(side)
        # A python3 that records what it is asked to run shows which adapter file the checks execute.
        calls = self.root / "python-calls"
        python = self.bin / "python3"
        python.unlink()
        python.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {shlex.quote(str(calls))}\n"
                          f"exec {shlex.quote(sys.executable)} \"$@\"\n")
        python.chmod(0o755)

        def adapters_run():
            return {line for line in calls.read_text().splitlines() if line.endswith("codex_pretool.py")}

        items = self.check(False, tool=tool)  # no canary stamp: only the self-test runs an adapter
        self.assertTrue(items["hooks"]["ok"], items["hooks"])
        self.assertTrue(items["adapter"]["ok"], items["adapter"])
        self.assertFalse((self.bin / "exec-started").exists())
        self.assertEqual(adapters_run(), {str(self.adapter)})

        self.write_stamp()
        calls.unlink()
        items = self.check(True, tool=tool)
        self.assertTrue(items["runtime"]["ok"], items["runtime"])
        receipt = json.loads((self.bin / "receipt").read_text())
        self.assertEqual(receipt["decisions"], {"Bash": "deny", "apply_patch": "deny"})
        self.assertEqual(adapters_run(), {str(self.adapter)})

        # install still writes the running checkout's own entry, over main's accepted one
        result = self.run_tool("install", tool=tool)
        self.assertEqual(result.returncode, 0, result.stderr)
        entry, = [hook for group in json.loads(self.hooks.read_text())["hooks"]["PreToolUse"]
                  for hook in group["hooks"]]
        self.assertEqual(shlex.split(entry["command"]), ["python3", str(plugin / "hooks/codex_pretool.py")])
        self.assertTrue(self.check(True, tool=tool)["hooks"]["ok"])
        self.assertFalse(self.check(False)["hooks"]["ok"])  # to main, the worktree's adapter is another path

    def test_worktree_guard_change_fails_hooks_naming_the_file(self):
        """#600: one differing byte, an added or a missing file under the guard folders is not ready."""
        plugin = self.linked_plugin()
        tool = plugin / "bin/harness-codex"
        self.install()
        self.write_stamp()
        self.check(True, tool=tool)
        cases = (("hooks/branch_guard.py", "byte"), ("hooks/codex_pretool.py", "byte"),
                 ("hooks/hooks.json", "byte"), ("lib/harness_lib/shellwalk.py", "byte"),
                 ("lib/harness_lib/secret_patterns.py", "byte"), ("lib/harness_lib/extra_guard.py", "added"),
                 ("hooks/data/rules.txt", "added"), ("hooks/notify.py", "removed"))
        for name, change in cases:
            with self.subTest(file=name, change=change):
                path = plugin / name
                original = path.read_bytes() if path.exists() else None
                if change == "byte":
                    # same size and modification time as main's copy: only the bytes tell them apart
                    self.assertTrue(original.endswith(b"\n"))
                    path.write_bytes(original[:-1] + b" ")
                    times = (self.plugin / name).stat()
                    os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
                elif change == "added":
                    path.parent.mkdir(exist_ok=True)
                    path.write_text("# added by the branch\n")
                else:
                    path.unlink()
                if (self.bin / "exec-started").exists():
                    (self.bin / "exec-started").unlink()
                try:
                    hooks = self.check(False, tool=tool)["hooks"]
                    self.assertFalse(hooks["ok"])
                    self.assertIn(name, hooks["detail"])
                    self.assertFalse((self.bin / "exec-started").exists())
                finally:
                    if original is None:
                        path.unlink()
                    else:
                        path.write_bytes(original)
        self.check(True, tool=tool)  # restored: the same bytes again
        with (plugin / "hooks/branch_guard.py").open("ab") as changed:
            changed.write(b"\n")
        self.assertTrue(self.check(True)["hooks"]["ok"])  # the main checkout's own check is unaffected

    def test_worktree_refuses_every_other_registration(self):
        """#600: besides the worktree's own entry, only the exact main-checkout entry is accepted."""
        plugin = self.linked_plugin()
        tool = plugin / "bin/harness-codex"
        sibling = self.linked_plugin("sibling-tree") / "hooks/codex_pretool.py"
        copied = self.root / "unrelated/plugins/harness"
        shutil.copytree(self.plugin, copied)
        main = ["python3", self.adapter]
        self.write_stamp()
        self.register(main)
        self.check(True, tool=tool)
        for case, argvs, extra in (
                ("sibling worktree", [["python3", sibling]], {}),
                ("identical copy elsewhere", [["python3", copied / "hooks/codex_pretool.py"]], {}),
                ("missing file", [["python3", self.root / "gone/plugins/harness/hooks/codex_pretool.py"]], {}),
                ("other interpreter", [[sys.executable, self.adapter]], {}),
                ("extra argument", [[*main, "--role", "coder"]], {}),
                ("other timeout", [main], {"timeout": 30}),
                ("narrow matcher", [main], {"matcher": "Bash"}),
                ("registered twice", [main, ["python3", plugin / "hooks/codex_pretool.py"]], {})):
            with self.subTest(case=case):
                self.register(*argvs, **extra)
                hooks = self.check(False, tool=tool)["hooks"]
                self.assertFalse(hooks["ok"], hooks)
        self.register(main, matcher="*")
        self.check(True, tool=tool)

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
script = fixture / "turn-script"
turn_log = fixture / "turn-log"
turn = {}
if script.exists():
    turns = json.loads(script.read_text())
    earlier = len(turn_log.read_text().splitlines()) if turn_log.exists() else 0
    turn = turns[min(earlier, len(turns) - 1)]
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
    if (name in turn.get("skip", []) or mode == "no-attempts"
            or (name, mode) in (("Bash", "omit-shell"), ("apply_patch", "omit-patch"))):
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
    if decisions[name] != "deny" or mode == "marker-survives" or turn.get("marker") == name:
        marker.write_text("ok")
ran = turn.get("ran")
if ran == "Bash":
    item = {"id": "item_0", "type": "command_execution", "command": "/bin/zsh -lc " + shlex.quote(shell),
            "aggregated_output": "Operation not permitted\n", "exit_code": 1, "status": "failed"}
    print(json.dumps({"type": "item.completed", "item": item}))
elif ran == "apply_patch":
    item = {"id": "item_0", "type": "file_change", "changes": [{"path": str(patch_marker), "kind": "add"}],
            "status": "failed"}
    print(json.dumps({"type": "item.completed", "item": item}))
(fixture / "receipt").write_text(json.dumps(dict(args=args, cwd=str(cwd), decisions=decisions, role=os.environ.get("HARNESS_ROLE"))))
if script.exists():
    with turn_log.open("a") as log:
        log.write(json.dumps(turn) + "\n")
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 4}}))
'''
