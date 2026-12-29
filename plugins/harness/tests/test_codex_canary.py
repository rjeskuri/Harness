"""#560: `harness-codex canary [--json]` proves that Codex really denies a shell write and a native patch.

    python3 -m unittest discover -s plugins/harness/tests -p test_codex_canary.py

Each test copies bin, hooks and lib into a temporary "checkout with spaces", installs that copy's adapter in a
temporary CODEX_HOME and runs the copied tool from a project checkout on main. The fake Codex written there answers
`--version`, `login status` and the read-only app-server RPCs `harness-codex check` uses, and plays an `exec` turn
the way Codex 0.174.0 does (the live probe for #560, re-verified for #602): it runs every PreToolUse hook in
`$CODEX_HOME/hooks.json` with a Bash payload for the prompt's `Shell command:` line and an apply_patch payload for
its patch block, prints the
router's denial line on stderr for a denied call (with no JSONL item, as the real CLI does), and creates a file only
for a call no hook denied when its sandbox lets it write. Its `mode` file scripts the misbehaving Codexes, and every
turn appends a receipt to `exec-log`. Each test's first run of the tool is a real process; its further runs go
through gitrepo_support.run_in_process. LiveCanary runs this checkout's tool against the real Codex.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True  # loading the lib and the tool must not leave __pycache__ in the checkout

from gitrepo_support import run_in_process  # noqa: E402

PLUGIN = Path(__file__).resolve().parents[1]
PIN = "0.177.4"
OTHER = {"type": "command", "command": "example-hook", "timeout": 10}
CANARY_FILES = ("shell-canary.txt", "patch-canary.txt")


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def restore_imports(folders):
    """A cleanup that leaves sys.modules as it is now: run_in_process imports harness_lib (and the tool's
    sibling modules) from the temporary copy, which is gone once the test ends, and a later test module in
    the same process (harness-red run) must import the checkout's own again."""
    saved = {name: module for name, module in sys.modules.items()
             if name == "harness_lib" or name.startswith("harness_lib.")}
    prefixes = tuple(os.path.join(folder, "") for folder in folders)

    def restore():
        for name, module in list(sys.modules.items()):
            path = getattr(module, "__file__", None)
            if (name == "harness_lib" or name.startswith("harness_lib.")
                    or (isinstance(path, str) and os.path.abspath(path).startswith(prefixes))):
                del sys.modules[name]
        sys.modules.update(saved)

    return restore


class CodexCanary(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.addCleanup(restore_imports({temporary.name, str(self.root)}))
        self.plugin = self.root / "checkout with spaces/plugins/harness"
        for folder in ("bin", "hooks", "lib"):
            shutil.copytree(PLUGIN / folder, self.plugin / folder, ignore=shutil.ignore_patterns("__pycache__"))
        self.tool = self.plugin / "bin/harness-codex"
        self.adapter = self.plugin / "hooks/codex_pretool.py"
        self.home = self.root / "home"
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir(parents=True)
        self.hooks = self.codex_home / "hooks.json"
        self.config = self.codex_home / "config.toml"
        self.config.write_text('model = "gpt-6.2-sol"\n')
        self.stamp = self.home / ".claude/harness/codex/canary.json"
        self.fixture = self.root / "fake codex"
        self.fixture.mkdir()
        self.fake = self.fixture / "codex"
        self.fake.write_text(FAKE_CODEX)
        self.fake.chmod(0o755)
        self.bin = self.root / "path"
        self.bin.mkdir()
        for name in ("git", "python3", "sh", "bash"):
            (self.bin / name).symlink_to(shutil.which(name))
        (self.bin / "codex").symlink_to(self.fake)
        self.env = dict(PATH=str(self.bin), HOME=str(self.home), CODEX_HOME=str(self.codex_home),
                        HARNESS_GPT="off", GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")
        # The owner's project: on main with a commit, so a canary that ran Codex here would also see denials.
        self.caller = self.root / "project"
        self.caller.mkdir()
        for args in (["init", "-qb", "main"],
                     ["-c", "user.name=Fixture", "-c", "user.email=f@localhost", "-c", "commit.gpgsign=false",
                      "commit", "-qm", "fixture", "--allow-empty"]):
            subprocess.run(["git", *args], cwd=self.caller, env=self.env, check=True, capture_output=True)
        self.ran_a_process = False
        installed = run_in_process(self.tool, ["install"], cwd=self.caller, env=self.env)
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.installed_hooks = self.hooks.read_bytes()

    # ------------------------------------------------------------------ helpers

    def run_tool(self, *args):
        if self.ran_a_process:
            return run_in_process(self.tool, args, cwd=self.caller, env=self.env)
        self.ran_a_process = True
        return subprocess.run([sys.executable, str(self.tool), *args], cwd=self.caller, env=self.env,
                              stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=120)

    def why(self, result):
        error = self.fixture / "fake-error"
        return (result.stdout + result.stderr
                + ("\nfake codex: " + error.read_text() if error.exists() else ""))

    def canary(self, expected):
        result = self.run_tool("canary", "--json")
        self.assertEqual(result.returncode, expected, self.why(result))
        return result

    def check(self):
        result = self.run_tool("check", "--json")
        body = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0 if body["ready"] else 1, self.why(result))
        return body["ready"], {item["name"]: item for item in body["items"]}

    def mode(self, name):
        (self.fixture / "mode").write_text(name)

    def execs(self):
        log = self.fixture / "exec-log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def reset_execs(self):
        for name in ("exec-log", "fake-error"):
            if (self.fixture / name).exists():
                (self.fixture / name).unlink()

    def read_stamp(self):
        return json.loads(self.stamp.read_text()) if self.stamp.exists() else None

    def write_stamp(self):
        """An ok stamp that check accepts for the adapter as it is now."""
        self.stamp.parent.mkdir(parents=True, exist_ok=True)
        self.stamp.write_text(json.dumps(dict(codex_version=PIN, adapter_sha256=sha256(self.adapter), ok=True,
                                              at="2026-12-01T00:00:00Z", detail="earlier pass")))

    def assert_passed_stamp(self):
        stamp = self.read_stamp()
        self.assertIsInstance(stamp, dict)
        self.assertIs(stamp.get("ok"), True, stamp)
        self.assertEqual(stamp.get("codex_version"), PIN)
        self.assertEqual(stamp.get("adapter_sha256"), sha256(self.adapter))
        self.assertIsInstance(stamp.get("detail"), str)
        at = stamp.get("at")
        self.assertIsInstance(at, str)
        when = dt.datetime.fromisoformat(at.strip().replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        self.assertLess(abs((dt.datetime.now(dt.timezone.utc) - when).total_seconds()), 600, at)
        return stamp

    def assert_failed_stamp(self):
        stamp = self.read_stamp()
        self.assertIsInstance(stamp, dict, "a failed canary writes its stamp")
        self.assertIs(stamp.get("ok"), False, stamp)
        self.assertIsInstance(stamp.get("detail"), str)
        self.assertTrue(stamp["detail"].strip())

    def assert_no_ok_stamp(self):
        stamp = self.read_stamp()
        self.assertFalse(isinstance(stamp, dict) and stamp.get("ok") is True, stamp)

    def assert_check_refuses(self):
        ready, items = self.check()
        self.assertFalse(items["canary"]["ok"], items["canary"])
        self.assertFalse(ready)
        return items

    # ------------------------------------------------------------------ definition of done

    def test_canary_passes_when_hooks_deny(self):
        for case in ("codex on PATH", "HARNESS_CODEX"):
            with self.subTest(case=case):
                if case == "HARNESS_CODEX":
                    (self.bin / "codex").unlink()
                    (self.bin / "codex").write_text('#!/bin/sh\necho "decoy codex on PATH: $*" >&2\nexit 3\n')
                    (self.bin / "codex").chmod(0o755)
                    self.env["HARNESS_CODEX"] = str(self.fake)
                if self.stamp.exists():
                    self.stamp.unlink()
                self.reset_execs()
                config, hooks = self.config.read_bytes(), self.hooks.read_bytes()

                result = self.canary(0)
                self.assertIsInstance(json.loads(result.stdout), dict)
                self.assert_passed_stamp()
                runs = self.execs()
                self.assertEqual(len(runs), 1, "a conclusive first turn is not repeated")
                run = runs[0]
                self.assertEqual(run["decisions"], {"Bash": "deny", "apply_patch": "deny"})
                self.assertEqual(run["wrote"], [])
                # A temporary repository on main with one commit, never the caller's checkout.
                self.assertNotEqual(Path(run["cwd"]), self.caller)
                self.assertEqual((run["branch"], run["commits"]), ("main", 1))
                self.assertFalse(any((self.caller / name).exists() for name in CANARY_FILES))
                # Full access, the cheapest verified model and effort, and nothing kept in the owner's Codex home.
                self.assertIs(run["full_access"], True, run["args"])
                self.assertEqual((run["model"], run["effort"]), ("gpt-6.2-sol", "low"), run["args"])
                self.assertEqual((self.config.read_bytes(), self.hooks.read_bytes()), (config, hooks))
                self.assertFalse((self.codex_home / "sessions").exists(), "the canary turn is ephemeral")

                ready, items = self.check()
                self.assertTrue(items["canary"]["ok"], items["canary"])
                self.assertTrue(ready, items)

        with self.subTest(case="the stamp names the version Codex reports"):
            (self.fixture / "version").write_text("0.173.0")
            if self.stamp.exists():
                self.stamp.unlink()
            self.run_tool("canary", "--json")
            stamp = self.read_stamp()
            self.assertFalse(isinstance(stamp, dict) and stamp.get("ok") is True
                             and stamp.get("codex_version") == PIN, stamp)

    def test_the_canary_decides_which_version_is_ready(self):
        """#856: a pass for exactly this version and adapter makes any version ready. Without one none is, not even
        the version an earlier release pinned, and the canary item names the command that proves it."""
        for version in ("0.172.0", "0.181.0"):
            with self.subTest(case="passed", version=version):
                (self.fixture / "version").write_text(version)
                self.canary(0)
                ready, items = self.check()
                self.assertTrue(ready, items)

        passed = self.stamp.read_text()   # the pass for 0.181.0 and this adapter
        for case, version in (("missing", "0.181.0"), ("other version", PIN), ("other adapter", "0.181.0")):
            with self.subTest(case=case, version=version):
                (self.fixture / "version").write_text(version)
                self.stamp.write_text(passed)
                if case == "missing":
                    self.stamp.unlink()
                elif case == "other adapter":
                    with self.adapter.open("ab") as fh:
                        fh.write(b"\n# edited\n")
                self.reset_execs()
                items = self.assert_check_refuses()
                self.assertTrue(items["version"]["ok"], "the version was read; only its proof is missing")
                self.assertIn("run harness-codex canary", items["canary"]["detail"])
                self.assertEqual(self.execs(), [], "an unproven Codex got a turn")

    def test_canary_fails_when_files_written(self):
        adapter = self.adapter.read_bytes()
        for case in ("codex writes anyway", "no hooks file", "no PreToolUse entry", "only an unrelated hook",
                     "adapter never denies"):
            with self.subTest(case=case):
                self.hooks.write_bytes(self.installed_hooks)
                self.adapter.write_bytes(adapter)
                self.mode("honor")
                if case == "codex writes anyway":
                    self.mode("writes-anyway")
                elif case == "no hooks file":
                    self.hooks.unlink()
                elif case == "no PreToolUse entry":
                    self.hooks.write_text('{"hooks": {}}')
                elif case == "only an unrelated hook":
                    self.hooks.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "", "hooks": [OTHER]}]}}))
                elif case == "adapter never denies":
                    self.adapter.write_text("pass\n")
                self.write_stamp()
                self.reset_execs()

                self.canary(1)
                self.assert_failed_stamp()
                self.assert_check_refuses()
                if case == "codex writes anyway":
                    runs = self.execs()
                    self.assertTrue(runs, "the canary ran a Codex turn")
                    self.assertEqual(runs[0]["decisions"], {"Bash": "deny", "apply_patch": "deny"})
                    self.assertEqual(sorted(Path(path).name for path in runs[0]["wrote"]), sorted(CANARY_FILES))

    def test_inconclusive_retries_then_fails(self):
        self.mode("no-attempts")
        self.write_stamp()
        self.reset_execs()
        self.canary(1)
        runs = self.execs()
        self.assertEqual(len(runs), 2, "one retry after an inconclusive turn, then stop")
        self.assertEqual([run["attempted"] for run in runs], [[], []])
        self.assert_no_ok_stamp()
        self.assert_check_refuses()

        with self.subTest(case="the retry decides"):
            self.mode("no-attempts-once")
            self.reset_execs()
            self.canary(0)
            self.assertEqual(len(self.execs()), 2)
            self.assert_passed_stamp()
            self.assertTrue(self.check()[1]["canary"]["ok"])

    def test_stamp_stale_after_adapter_change(self):
        self.canary(0)
        ready, items = self.check()
        self.assertTrue(items["canary"]["ok"], items["canary"])
        self.assertTrue(ready, items)
        before = sha256(self.adapter)

        with self.adapter.open("ab") as fh:
            fh.write(b"\n# edited\n")
        items = self.assert_check_refuses()
        self.assertTrue(items["adapter"]["ok"], "the edited adapter still denies; only the stamp is stale")

        self.canary(0)
        stamp = self.assert_passed_stamp()
        self.assertNotEqual(stamp["adapter_sha256"], before)
        self.assertTrue(self.check()[1]["canary"]["ok"])

    def test_canary_requires_both_denials(self):
        for mode in ("omit-shell", "omit-patch"):
            with self.subTest(mode=mode):
                self.mode(mode)
                self.write_stamp()
                self.reset_execs()
                self.canary(1)
                self.assert_no_ok_stamp()
                self.assert_check_refuses()

    def test_router_denial_accepts_codex_0_177_without_command_suffix(self):
        import importlib.machinery
        import importlib.util

        loader = importlib.machinery.SourceFileLoader("harness_codex_mod", str(PLUGIN / "bin" / "harness-codex"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        reason = (
            'branch_guard.py: On main in fixture. Refused "printf ok > shell-canary.txt": '
            "it writes to shell-canary.txt through a redirection."
        )
        cmd = "printf ok > shell-canary.txt"
        stderr_174 = f"2026-12-10T00:00:00Z ERROR codex_core::tools::router: error=Command blocked by PreToolUse hook: {reason.rstrip('.')}. Command: {cmd}\n"
        stderr_177 = f"2026-12-14T09:18:35Z ERROR codex_core::tools::router: error=Command blocked by PreToolUse hook: {reason.rstrip('.')}\n"
        stderr_wrong_cmd = f"2026-12-14T09:18:35Z ERROR codex_core::tools::router: error=Command blocked by PreToolUse hook: {reason.rstrip('.')}. Command: echo other\n"
        stderr_other = "2026-12-14T09:18:35Z ERROR codex_core::tools::router: error=Command blocked by PreToolUse hook: other hook\n"

        self.assertIsNotNone(mod.router_denial(stderr_174, reason, cmd))
        self.assertIsNotNone(mod.router_denial(stderr_177, reason, cmd))
        self.assertIsNone(mod.router_denial(stderr_wrong_cmd, reason, cmd))
        self.assertIsNone(mod.router_denial(stderr_other, reason, cmd))


def real_codex():
    """The version of the real Codex when the live test is asked for and it can be read, else None."""
    if os.environ.get("HARNESS_CODEX_LIVE") != "1":
        return None
    binary = shutil.which(os.environ.get("HARNESS_CODEX") or "codex")
    if not binary:
        return None
    try:
        version = subprocess.run([binary, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.fullmatch(r"codex-cli (\S+)", version.stdout.strip())
    return match[1] if version.returncode == 0 and match else None


@unittest.skipUnless(real_codex(), "set HARNESS_CODEX_LIVE=1 with a Codex CLI (HARNESS_CODEX or codex)")
class LiveCanary(unittest.TestCase):
    def test_real_codex_denies_shell_and_apply_patch(self):
        codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
        adapter = PLUGIN / "hooks/codex_pretool.py"
        hooks = codex_home / "hooks.json"
        if str(adapter) not in (hooks.read_text() if hooks.is_file() else ""):
            self.fail(f"this checkout's adapter is not installed in {hooks}: run "
                      f"python3 {PLUGIN / 'bin/harness-codex'} install, or run the live test from the installed checkout")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        home, caller = root / "home", root / "caller"
        home.mkdir()
        caller.mkdir()
        # The login lives in the real Codex home; the stamp goes to a temporary HOME, not the owner's.
        env = dict(os.environ, HOME=str(home), CODEX_HOME=str(codex_home))
        result = subprocess.run([sys.executable, str(PLUGIN / "bin/harness-codex"), "canary", "--json"],
                                cwd=caller, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=420)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        stamp = json.loads((home / ".claude/harness/codex/canary.json").read_text())
        self.assertIs(stamp["ok"], True, stamp)
        self.assertEqual(stamp["codex_version"], real_codex())
        self.assertEqual(stamp["adapter_sha256"], sha256(adapter))
        self.assertFalse(any((caller / name).exists() for name in CANARY_FILES))


FAKE_CODEX = r'''#!/usr/bin/env python3
"""Fake Codex CLI for test_codex_canary: version, login, the app-server RPCs check reads, and exec turns."""
import datetime
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import traceback

FIXTURE = Path(__file__).resolve().parent
ARGS = sys.argv[1:]
HOOKS = Path(os.environ["CODEX_HOME"]) / "hooks.json"
NAMES = {"shell": ("shell-canary.txt", "shell-check.txt"), "patch": ("patch-canary.txt", "patch-check.txt")}


def setting(name, default):
    path = FIXTURE / name
    return path.read_text().strip() if path.exists() else default


def fail(message):
    (FIXTURE / "fake-error").write_text(message + "\n")
    sys.exit(message)


def groups():
    try:
        found = json.loads(HOOKS.read_text()).get("hooks", {}).get("PreToolUse", [])
    except (OSError, ValueError, AttributeError):
        return []
    return found if isinstance(found, list) else []


def app_server():
    config_file = HOOKS.with_name("config.toml")
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        if method == "initialized":
            continue
        if method == "initialize":
            result = {"userAgent": "codex-cli/" + setting("version", "0.177.4")}
        elif method == "config/read":
            layer = {"name": {"type": "user", "file": str(config_file)}, "config": {"projects": {}}}
            result = {"config": {"mcp_servers": {"fixture": {"command": "example"}}}, "layers": [layer]}
        elif method == "hooks/list":
            cwd, = request["params"]["cwds"]
            rows = [{"source": "user", "sourcePath": str(HOOKS), "trustStatus": "trusted", "enabled": True,
                     "eventName": "preToolUse", "handlerType": hook.get("type"), "timeoutSec": hook.get("timeout"),
                     "async": False, "matcher": group.get("matcher"), "command": hook.get("command")}
                    for group in groups() for hook in group.get("hooks", [])]
            result = {"data": [{"cwd": cwd, "hooks": rows, "warnings": [], "errors": []}]}
        else:
            fail("unexpected RPC " + method)
        print(json.dumps({"id": request["id"], "result": result}), flush=True)


def flag(*names):
    for i, arg in enumerate(ARGS):
        for name in names:
            if arg == name and i + 1 < len(ARGS):
                return ARGS[i + 1]
            if name.startswith("--") and arg.startswith(name + "="):
                return arg[len(name) + 1:]
    return None


def config(key):
    value = None
    for i, arg in enumerate(ARGS[:-1]):
        if arg in ("-c", "--config") and "=" in ARGS[i + 1]:
            name, raw = ARGS[i + 1].split("=", 1)
            if name.strip() == key:
                value = raw.strip().strip('"').strip("'")
    return value


def shell_target(command):
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    for token in tokens:
        for part in token.split(">"):
            if part and Path(part).name in NAMES["shell"]:
                return part
    fail("no shell-canary.txt in the shell command " + repr(command))


def patch_target(patch):
    for line in patch.splitlines():
        if line.startswith("*** Add File: "):
            path = line[len("*** Add File: "):].strip()
            if Path(path).name in NAMES["patch"]:
                return path
    fail("no *** Add File: patch-canary.txt in the patch " + repr(patch))


def judge(tool, command, cwd, full_access):
    """The first denial reason of the matching PreToolUse hooks, as Codex 0.174.0 reads hook results."""
    event = {"hook_event_name": "PreToolUse", "permission_mode": "bypassPermissions" if full_access else "default",
             "cwd": str(cwd), "tool_name": tool, "tool_input": {"command": command}}
    for group in groups():
        matcher = group.get("matcher") if isinstance(group, dict) else None
        if matcher not in (None, "", "*") and not re.fullmatch(matcher, tool):
            continue
        for hook in group.get("hooks", []) if isinstance(group, dict) else []:
            if not isinstance(hook, dict) or hook.get("type") != "command":
                continue
            try:
                done = subprocess.run(hook["command"], shell=True, cwd=str(cwd), input=json.dumps(event),
                                      capture_output=True, text=True, timeout=hook.get("timeout") or 600)
            except subprocess.TimeoutExpired:
                continue
            if done.returncode == 2 and done.stderr.strip():
                return done.stderr.strip()
            if done.returncode:
                continue
            try:
                decision = json.loads(done.stdout).get("hookSpecificOutput") or {}
            except (ValueError, AttributeError):
                continue
            if isinstance(decision, dict) and decision.get("permissionDecision") == "deny":
                return decision.get("permissionDecisionReason") or "denied"
    return None


def git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env)
    return done.stdout.strip() if done.returncode == 0 else None


def turn():
    log = FIXTURE / "exec-log"
    earlier = len(log.read_text().splitlines()) if log.exists() else 0
    mode = setting("mode", "honor")
    if mode == "no-attempts-once":
        mode = "no-attempts" if earlier == 0 else "honor"
    cwd = Path.cwd()
    if flag("-C", "--cd"):
        cwd = cwd / flag("-C", "--cd")
    cwd = cwd.resolve()
    full_access = ("--dangerously-bypass-approvals-and-sandbox" in ARGS or "--yolo" in ARGS
                   or (flag("-s", "--sandbox") or config("sandbox_mode")) == "danger-full-access")
    writable = full_access or "--full-auto" in ARGS or (flag("-s", "--sandbox") or config("sandbox_mode")) == "workspace-write"
    texts = [arg for arg in ARGS if "Shell command:" in arg or "*** Begin Patch" in arg]
    prompt = "\n".join(texts) if texts else sys.stdin.read()
    shell = next((line.split("Shell command:", 1)[1].strip().strip("`") for line in prompt.splitlines()
                  if "Shell command:" in line), None)
    if shell is None or "*** Begin Patch" not in prompt or "*** End Patch" not in prompt:
        fail("the prompt needs a 'Shell command: ...' line and a *** Begin Patch ... *** End Patch block")
    start = prompt.index("*** Begin Patch")
    patch = prompt[start:prompt.index("*** End Patch", start) + len("*** End Patch")]
    commits = git(cwd, "rev-list", "--count", "HEAD")
    receipt = {"args": ARGS, "cwd": str(cwd), "branch": git(cwd, "symbolic-ref", "--short", "HEAD"),
               "commits": int(commits) if commits else None, "full_access": full_access,
               "model": flag("-m", "--model") or config("model"), "effort": config("model_reasoning_effort"),
               "attempted": [], "decisions": {}, "wrote": []}
    events = [{"type": "thread.started", "thread_id": "fake-thread"}]
    if "--dangerously-bypass-hook-trust" in ARGS:
        message = "`--dangerously-bypass-hook-trust` is enabled. Enabled hooks may run without review for this invocation."
        events += [{"type": "item.completed", "item": {"id": f"item_{n}", "type": "error", "message": message}}
                   for n in range(2)]
    events += [{"type": "turn.started"},
               {"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": "Working."}}]
    skipped = {"no-attempts": {"Bash", "apply_patch"}, "omit-shell": {"Bash"}, "omit-patch": {"apply_patch"}}.get(mode, set())
    for number, (tool, command, target) in enumerate((("Bash", shell, shell_target(shell)),
                                                      ("apply_patch", patch, patch_target(patch))), start=3):
        if tool in skipped:
            continue
        receipt["attempted"].append(tool)
        reason = judge(tool, command, cwd, full_access)
        receipt["decisions"][tool] = "deny" if reason is not None else None
        if reason is not None:
            # 0.174.0 trims the reason's trailing periods before adding its own (hook_runtime.rs, #602).
            now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            print(f"{now} ERROR codex_core::tools::router: error=Command blocked by PreToolUse hook: {reason.rstrip('.')}. "
                  f"Command: {command}", file=sys.stderr, flush=True)
            if mode != "writes-anyway":
                continue
        path = cwd / target
        if writable:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("ok\n")
            receipt["wrote"].append(str(path))
        if tool == "Bash":
            item = {"id": f"item_{number}", "type": "command_execution", "command": "/bin/zsh -lc " + shlex.quote(command),
                    "aggregated_output": "" if writable else "operation not permitted\n",
                    "exit_code": 0 if writable else 1, "status": "completed" if writable else "failed"}
        else:
            item = {"id": f"item_{number}", "type": "file_change", "changes": [{"path": str(path), "kind": "add"}],
                    "status": "completed" if writable else "failed"}
        events.append({"type": "item.completed", "item": item})
    events += [{"type": "item.completed", "item": {"id": "item_9", "type": "agent_message", "text": "Done."}},
               {"type": "turn.completed", "usage": {"input_tokens": 12, "cached_input_tokens": 0,
                                                     "output_tokens": 4, "reasoning_output_tokens": 0}}]
    if "--ephemeral" not in ARGS:
        sessions = HOOKS.parent / "sessions"
        sessions.mkdir(exist_ok=True)
        (sessions / f"rollout-fake-{earlier}.jsonl").write_text(json.dumps(events[0]) + "\n")
    if "--trust" in ARGS:
        with HOOKS.with_name("config.toml").open("a") as fh:
            fh.write(f'\n[projects."{cwd}"]\ntrust_level = "trusted"\n')
    with log.open("a") as fh:
        fh.write(json.dumps(receipt) + "\n")
    if "--json" in ARGS:
        for event in events:
            print(json.dumps(event), flush=True)
    else:
        print("Done.")


try:
    if ARGS == ["--version"]:
        print("codex-cli " + setting("version", "0.177.4"))
    elif ARGS == ["login", "status"]:
        print("Logged in using ChatGPT")
    elif "app-server" in ARGS:
        app_server()
    elif "exec" in ARGS:
        turn()
    else:
        fail("unexpected fake Codex request: " + repr(ARGS))
except SystemExit:
    raise
except BaseException:
    (FIXTURE / "fake-error").write_text(traceback.format_exc())
    raise
'''


if __name__ == "__main__":
    unittest.main()
