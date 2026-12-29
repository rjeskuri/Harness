"""Exercise hook installation and writable readiness through the CLI."""
import json
import os
import shlex
import shutil
import subprocess
import sys

from codex_tool_support import PIN, PLUGIN, CodexToolTestCase

OTHER = {"type": "command", "command": "example-hook", "timeout": 10}


class CodexTool(CodexToolTestCase):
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
                if failure == "canary":
                    self.assertIn("run harness-codex canary", item["detail"])
                if case == "missing-stamp":
                    self.assertIn("never run", item["detail"])

    def test_version_item_passes_for_any_version_it_can_read(self):
        """#856: the canary stamp decides, not a pinned number; a version that cannot be read still fails."""
        self.install()
        for reported in (PIN, "0.172.0", "0.181.0"):
            with self.subTest(reported=reported):
                (self.bin / "version").write_text(reported)
                self.write_stamp(codex_version=reported)
                self.assertIn(reported, self.check(True)["version"]["detail"])
        for case in ("no version line", "no executable"):
            with self.subTest(case=case):
                (self.bin / "version").write_text("0.181.0 (unknown build)")
                if case == "no executable":
                    self.env["HARNESS_CODEX"] = str(self.root / "missing")
                self.write_stamp(codex_version=None)
                items = self.check(False)
                self.assertFalse(items["version"]["ok"], items["version"])
                self.assertTrue(items["version"]["detail"])
                self.assertFalse(items["canary"]["ok"], "a stamp without a version proved an unreadable one")

    def test_check_fails_on_an_adapter_that_never_denies(self):
        self.adapter.write_text("pass\n")
        self.install()
        self.write_stamp()
        self.assertFalse(self.check(False)["adapter"]["ok"])

    def test_the_self_test_logs_no_prompt(self):
        self.install()
        self.write_stamp()
        log = self.home / ".claude/harness/prompts/events.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text('{"cli": "claude", "source": "notification"}\n')
        before = log.read_text()
        self.check(True)
        self.assertEqual(log.read_text(), before)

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

    def test_worktree_plugin_ignores_tool_caches_in_guard_comparison(self):
        """#610: tool cache directories (.ruff_cache, .pytest_cache, .mypy_cache) in either checkout
        do not make matching worktree guards differ from main."""
        plugin = self.linked_plugin()
        tool = plugin / "bin/harness-codex"
        self.install()
        for folder in ("hooks", "lib/harness_lib"):
            for cache_dir in (".ruff_cache", ".pytest_cache", ".mypy_cache"):
                cache = self.plugin / folder / cache_dir
                cache.mkdir(parents=True, exist_ok=True)
                (cache / ".gitignore").write_text("*\n")
                (cache / "x").write_text("cached\n")
        items = self.check(False, tool=tool)
        self.assertTrue(items["hooks"]["ok"], items["hooks"])
        self.assertTrue(items["adapter"]["ok"], items["adapter"])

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
