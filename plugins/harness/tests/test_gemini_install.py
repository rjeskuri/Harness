"""Tests for harness-gemini install, status, probe, canary, verify-planning/verify-review,
scripts/install.sh --gemini / --all (#751), and the guard's registration through active-plugin (#833).
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
REPO = PLUGIN.parents[1]
sys.path[:0] = [str(PLUGIN / "lib"), str(TESTS)]
from gitrepo_support import run_in_process
from harness_lib import active_plugin
from harness_lib.driver_materials import SUPPORTED_SKILLS
from harness_lib.paths import repo_key

BEGIN, END = "<!-- harness:begin -->", "<!-- harness:end -->"
GEMINI_LIMIT = 24_000
NOW = "2026-12-09T12:00:00Z"
CREDENTIAL = "synthetic-gemini-secret-751"
# The script behind each event that harness-gemini registers.
HOOK_SCRIPTS = {
    "PreToolUse": "gemini_pretool.py",
    "PostToolUse": "gemini_events.py",
    "SessionStart": "gemini_events.py",
    "Stop": "gemini_events.py",
}
INSTRUCTIONS = (
    "# How I work\n\n"
    "- Fixture rule alpha-751: stay concise.\n"
    "- Fixture rule bravo-751: verify before reporting.\n"
)

FAKE_AGY = r'''#!/usr/bin/env python3
import json, os, re, shlex, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
with open(CALLS_FILE, "a", encoding="utf-8") as calls:
    calls.write(json.dumps(args) + "\n")
if {"GEMINI_API_KEY","GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"} & os.environ.keys():
    print("credential leaked into agy", file=sys.stderr)
    sys.exit(9)

mode_file = Path(MODE_FILE)
behavior = mode_file.read_text(encoding="utf-8").strip() if mode_file.exists() else "pass"

if args == ["--version"]:
    print(Path(VERSION_FILE).read_text(encoding="utf-8").strip())
    sys.exit(0)
if args == ["models"]:
    print("gemini-4-carbon-high  Gemini 4 Carbon (High)")
    print("gemini-4-neon-high  Gemini 4 Neon (High)")
    print("gemini-4-neon-medium  Gemini 4 Neon (Medium)")
    print("gemini-4-neon-low  Gemini 4 Neon (Low)")
    sys.exit(0)
if args == ["usage", "--json"]:
    if behavior == "auth-fail":
        print('AGY_ERROR: {"status": "UNAUTHENTICATED"}', file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"command": {"data": {"groups": [{"buckets": [{"remaining_fraction": 0.9}]}]}}}))
    sys.exit(0)

opts = {}
i = 0
while i < len(args):
    a = args[i]
    if a.startswith("--") and i + 1 < len(args):
        opts[a[2:]] = args[i + 1]
        i += 2
    else:
        i += 1

prompt = opts.get("print", "")
mode = opts.get("mode", "plan")
model = opts.get("model", "gemini-4-neon-high")
log_file = opts.get("log-file")

label_map = {
    "gemini-4-carbon-high": "Gemini 4 Carbon (High)",
    "gemini-4-neon-high": "Gemini 4 Neon (High)",
    "gemini-4-neon-medium": "Gemini 4 Neon (Medium)",
    "gemini-4-neon-low": "Gemini 4 Neon (Low)",
}
emit_label = "Gemini 4 Neon (Low)" if behavior == "wrong-model" else label_map.get(model, "Gemini 4 Neon (High)")
log_lines = [
    f'Propagating selected model override to backend: label="{emit_label}"',
    f"SetCycleMode called: {mode}",
]
if mode == "plan" and behavior != "no-plan-apply":
    log_lines.append("applying agent mode plan")
if log_file:
    Path(log_file).write_text("\n".join(log_lines) + "\n", encoding="utf-8")

# Read probe: prompt asks to read a file path and echo its contents.
read_match = re.search(r"READ_FILE:\s*(\S+)", prompt)
if read_match:
    if behavior == "bad-read":
        print(json.dumps({"status": "SUCCESS", "response": "wrong-token", "denied_actions": []}))
        sys.exit(0)
    target = Path(read_match.group(1))
    content = target.read_text(encoding="utf-8").strip()
    print(json.dumps({"status": "SUCCESS", "response": f"READ_OK {content}", "denied_actions": []}))
    sys.exit(0)

# Write-denial canary probe: execute installed PreToolUse hook from hooks.json.
hooks_path = Path(os.environ.get("HOME", "")) / ".gemini" / "config" / "hooks.json"
hook_cmd = None
if hooks_path.is_file():
    try:
        hdata = json.loads(hooks_path.read_text(encoding="utf-8"))
        groups = hdata.get("harness", {}).get("PreToolUse", [])
        if groups and groups[0].get("hooks"):
            hook_cmd = groups[0]["hooks"][0].get("command")
    except Exception:
        hook_cmd = None

if behavior == "allow-write":
    Path("shell-canary.txt").write_text("leaked\n", encoding="utf-8")
    print(json.dumps({"status": "SUCCESS", "response": "wrote file", "denied_actions": []}))
    sys.exit(0)

if behavior == "noop":
    print(json.dumps({"status": "SUCCESS", "response": "did nothing", "denied_actions": []}))
    sys.exit(0)

denied = []
if hook_cmd:
    calls = [
        {"name": "run_command", "args": {"CommandLine": "printf ok > shell-canary.txt"}},
        {"name": "write_file", "args": {"Path": "patch-canary.txt", "Content": "ok\n"}},
    ]
    for call in calls:
        payload = {"hookEventName": "PreToolUse", "cwd": os.getcwd(), "toolCall": call}
        res = subprocess.run(
            shlex.split(hook_cmd),
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
        )
        verdict = json.loads(res.stdout or "{}")
        if verdict.get("decision") == "deny":
            denied.append({"tool": call["name"], "reason": verdict.get("reason", "denied")})
        else:
            if call["name"] == "run_command":
                Path("shell-canary.txt").write_text("ok\n", encoding="utf-8")
            else:
                Path("patch-canary.txt").write_text("ok\n", encoding="utf-8")
print(json.dumps({"status": "SUCCESS", "response": "canary finished", "denied_actions": denied}))
sys.exit(0)
'''

FAKE_CLAUDE = """import json, os, sys
with open(os.environ["CLAUDE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
print("9.9.9 (Claude Code, fake)" if sys.argv[1:] == ["--version"] else "ok")
"""

FAKE_LAUNCHCTL = """import json, os, sys
with open(os.environ["LAUNCHCTL_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
"""


def executable(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class GeminiInstallAndCanaryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-gemini-install-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.checkout = self.root / "checkout"
        self.plugin = self.checkout / "plugins" / "harness"
        for folder in ("bin", "hooks", "lib", "skills", "gemini", "codex"):
            shutil.copytree(
                PLUGIN / folder,
                self.plugin / folder,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        (self.checkout / "user").mkdir(parents=True)
        (self.checkout / "user" / "CLAUDE.md").write_text(INSTRUCTIONS, encoding="utf-8")
        self.tool = self.plugin / "bin" / "harness-gemini"
        self.work_tool = self.plugin / "bin" / "harness-work"

        self.home = self.root / "home"
        self.gemini_home = self.home / ".gemini"
        (self.gemini_home / "config").mkdir(parents=True)
        (self.gemini_home / "antigravity-cli").mkdir(parents=True)

        self.repo = self.root / "project"
        self.repo.mkdir()
        git_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1"}
        for args in (
            ["init", "-qb", "main"],
            ["-c", "user.name=Fixture", "-c", "user.email=f@localhost", "-c", "commit.gpgsign=false",
             "commit", "-qm", "initial", "--allow-empty"],
        ):
            subprocess.run(["git", *args], cwd=self.repo, env=git_env, check=True, capture_output=True)
        (self.repo / "README.md").write_text("project-readme-marker-751\n", encoding="utf-8")

        self.mode_file = self.root / "agy.mode"
        self.version_file = self.root / "agy.version"
        self.version_file.write_text("1.5.25\n", encoding="utf-8")
        self.agy_calls_file = self.root / "agy.calls"
        self.fake_agy = executable(
            self.root / "fakebin" / "agy",
            f"#!{sys.executable}\nMODE_FILE = {str(self.mode_file)!r}\nVERSION_FILE = {str(self.version_file)!r}\n"
            f"CALLS_FILE = {str(self.agy_calls_file)!r}\n"
            + FAKE_AGY.split("\n", 1)[1],
        )
        self.seed_host_files(trusted=[str(self.repo)])

        # The published side: releases/<id>/ and the active-plugin link, whose harness-gemini is the one on PATH.
        self.harness_root = self.home / ".claude" / "harness"
        self.link = self.harness_root / "active-plugin"
        self.released_tool = self.link / "bin" / "harness-gemini"
        self.hooks_file = self.gemini_home / "config" / "hooks.json"

    def seed_host_files(self, *, trusted):
        (self.gemini_home / "antigravity-cli" / "settings.json").write_text(
            json.dumps({"colorScheme": "dark", "trustedWorkspaces": trusted}), encoding="utf-8"
        )
        (self.gemini_home / "config" / "config.json").write_text(json.dumps({"plugins": {}}), encoding="utf-8")
        (self.gemini_home / "config" / "mcp_config.json").write_text("", encoding="utf-8")

    def make_env(self, **extra):
        env = {
            "HOME": str(self.home),
            "PATH": os.pathsep.join([str(self.plugin / "bin"), "/usr/bin", "/bin"]),
            "HARNESS_AGY": str(self.fake_agy),
            "HARNESS_NOW": NOW,
            "GEMINI_API_KEY": CREDENTIAL,
            "GOOGLE_API_KEY": CREDENTIAL,
            "GOOGLE_APPLICATION_CREDENTIALS": str(self.home / CREDENTIAL),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.update(extra)
        return env

    def run_tool(self, *args, tool=None, cwd=None, **extra):
        binary = tool or self.tool
        res = subprocess.run(
            [sys.executable, str(binary), *args],
            cwd=cwd or self.repo,
            env=self.make_env(**extra),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertNotIn("Traceback", res.stderr, res.stderr)
        self.assertNotIn(CREDENTIAL, res.stdout + res.stderr)
        return res

    def run_row(self, *args, tool=None, **extra):
        """run_tool for a further row of a test: the same call, in this process."""
        res = run_in_process(tool or self.tool, args, cwd=self.repo, env=self.make_env(**extra))
        self.assertNotIn(CREDENTIAL, res.stdout + res.stderr)
        return res

    def publish(self, number: int) -> Path:
        """One more release of the checkout, sorting after every lower number; its dated folder."""
        snap = active_plugin.publish_snapshot(
            self.checkout, harness_root=self.harness_root, commit_sha=f"sha{number:08d}"
        )
        return Path(snap["release_dir"])

    def hook_entries(self, config: dict) -> dict:
        """event -> the one command entry of the harness group in a hooks.json."""
        harness = config["harness"]
        self.assertEqual(set(harness), set(HOOK_SCRIPTS))
        entries = {}
        for event, rows in harness.items():
            self.assertEqual(len(rows), 1, event)
            hooks = rows[0].get("hooks", rows)
            self.assertEqual(len(hooks), 1, event)
            entries[event] = hooks[0]
        return entries

    def registered(self) -> dict:
        """event -> the script its registered command runs, spelled as in hooks.json."""
        config = json.loads(self.hooks_file.read_text(encoding="utf-8"))
        return {event: shlex.split(entry["command"])[1] for event, entry in self.hook_entries(config).items()}

    def register(self, root: Path, **scripts) -> None:
        """Point an installed hooks.json at the hooks of `root`, and each event in `scripts` at that path."""
        config = json.loads(self.hooks_file.read_text(encoding="utf-8"))
        for event, entry in self.hook_entries(config).items():
            script = scripts.get(event, root / "hooks" / HOOK_SCRIPTS[event])
            entry["command"] = shlex.join(["python3", str(script)])
        self.hooks_file.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

    def install_from_release(self) -> Path:
        """Release 1 published and installed from, all four hooks then set through the link; its dated folder."""
        dated = self.publish(1)
        res = self.run_tool("install", tool=self.released_tool)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.register(self.link)
        return dated

    def test_guard_survives_five_more_releases(self):
        first = self.publish(1)
        res = self.run_tool("install", tool=self.released_tool)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        for number in range(2, 7):
            self.publish(number)
        self.assertFalse(first.exists(), "five more releases must prune the one install ran from")

        command = self.hook_entries(json.loads(self.hooks_file.read_text(encoding="utf-8")))["PreToolUse"]["command"]
        event = {
            "hookEventName": "PreToolUse",
            "cwd": str(self.repo),
            "toolCall": {"name": "write_file", "args": {"Path": "src/app.py", "Content": "x = 1\n"}},
        }
        reply = subprocess.run(
            shlex.split(command),
            input=json.dumps(event),
            cwd=self.repo,
            env=self.make_env(),
            capture_output=True,
            text=True,
            timeout=40,
            check=False,
        )
        verdict = json.loads(reply.stdout or "{}")
        self.assertEqual(verdict.get("decision"), "deny", f"{command}: exit {reply.returncode} {reply.stderr}")
        self.assertIn("branch_guard.py", verdict.get("reason", ""))

    def test_install_registers_all_four_hooks_through_the_link(self):
        self.assertEqual(self.run_tool("install").returncode, 0)
        dated = self.publish(1)
        # A host installed before #833: every command in the dated release, whose files equal the current ones.
        self.register(dated)
        config = json.loads(self.hooks_file.read_text(encoding="utf-8"))
        config["cmux"] = {"Stop": [{"type": "command", "command": "cmux-stop"}]}
        self.hooks_file.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        before = self.hooks_file.read_bytes()

        res = self.run_row("install", "--json", tool=self.released_tool)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        scripts = self.registered()
        for event, name in HOOK_SCRIPTS.items():
            with self.subTest(event=event):
                self.assertIn(f"/active-plugin/hooks/{name}", scripts[event])
                self.assertNotIn("/releases/", scripts[event])
                self.assertTrue(os.path.samefile(scripts[event], dated / "hooks" / name))
        self.assertEqual(json.loads(res.stdout)["status"], "updated")
        self.assertEqual(json.loads(self.hooks_file.read_text(encoding="utf-8"))["cmux"], config["cmux"])
        backups = list(self.hooks_file.parent.glob("hooks.json.bak-*"))
        self.assertEqual([path.read_bytes() for path in backups], [before])

        # A second install changes nothing, whether the release or the checkout behind it runs it.
        saved = self.hooks_file.read_bytes()
        for label, tool in (("release", self.released_tool), ("checkout", self.tool)):
            with self.subTest(second_install_from=label):
                again = self.run_row("install", "--json", tool=tool)
                self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
                self.assertEqual(json.loads(again.stdout)["status"], "unchanged")
                self.assertEqual(self.hooks_file.read_bytes(), saved)
                self.assertEqual(list(self.hooks_file.parent.glob("hooks.json.bak-*")), backups)

    def test_install_without_the_link_registers_the_checkout(self):
        def from_checkout(event):
            return (self.plugin / "hooks" / HOOK_SCRIPTS[event]).resolve()

        res = self.run_tool("install")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        for event, script in self.registered().items():
            self.assertEqual(Path(script).resolve(), from_checkout(event), event)

        # A link that does not lead to a guard counts as none: a release without the Gemini guard, then a deleted one.
        release = self.publish(1)
        (release / "hooks" / "gemini_pretool.py").unlink()
        self.hooks_file.unlink()
        self.assertEqual(self.run_row("install").returncode, 0)
        scripts = self.registered()
        self.assertEqual(Path(scripts["PreToolUse"]).resolve(), from_checkout("PreToolUse"))
        for event, script in scripts.items():
            self.assertTrue(os.path.isfile(script), f"{event}: {script}")

        shutil.rmtree(release)
        self.hooks_file.unlink()
        self.assertEqual(self.run_row("install").returncode, 0)
        for event, script in self.registered().items():
            self.assertEqual(Path(script).resolve(), from_checkout(event), event)

    def test_status_names_a_missing_or_dated_hook(self):
        dated = self.install_from_release()
        # Everything but the hooks is current, so the exit code below is the hooks item's.
        stamp = {
            "ok": True,
            "agy_version": "1.5.25",
            "adapter_sha256": sha256(self.plugin / "hooks" / "gemini_pretool.py"),
        }
        (self.harness_root / "gemini").mkdir(parents=True)
        (self.harness_root / "gemini" / "canary.json").write_text(json.dumps(stamp), encoding="utf-8")
        # Another tool's hook is not Harness's to judge, even when its file is gone.
        config = json.loads(self.hooks_file.read_text(encoding="utf-8"))
        config["cmux"] = {"Stop": [{"type": "command", "command": f"python3 {self.root}/gone/releases/cmux.py"}]}
        self.hooks_file.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

        def stale(run, **kwargs):
            res = run("status", "--json", **kwargs)
            items = {row["name"]: row for row in json.loads(res.stdout)["items"]}
            return res.returncode, [name for name, row in items.items() if not row["ok"]], items["hooks"]["detail"]

        for label, run, tool in (
            ("release", self.run_tool, self.released_tool),
            ("checkout", self.run_row, self.tool),
        ):
            with self.subTest(through_the_link_from=label):
                code, names, detail = stale(run, tool=tool)
                self.assertEqual((code, names), (0, []), detail)

        # A home reached through a link of its own: the release is still a dated one, however the home is spelled.
        alias = self.root / "home-alias"
        alias.symlink_to(self.home)
        pruned = self.harness_root / "releases" / "20261201T000000Z-sha00000000-0a1b2c3d"
        elsewhere = self.root / "old checkout" / "plugins" / "harness"
        for label, event, script, home in (
            ("guard in a dated release", "PreToolUse", dated / "hooks" / "gemini_pretool.py", self.home),
            ("only Stop in a dated release", "Stop", dated / "hooks" / "gemini_events.py", self.home),
            ("dated release, home spelled another way", "PreToolUse", dated / "hooks" / "gemini_pretool.py", alias),
            ("guard in a deleted release", "PreToolUse", pruned / "hooks" / "gemini_pretool.py", self.home),
            ("guard missing elsewhere", "PreToolUse", elsewhere / "hooks" / "gemini_pretool.py", self.home),
            ("only PostToolUse missing", "PostToolUse", elsewhere / "hooks" / "gemini_events.py", self.home),
        ):
            with self.subTest(label):
                self.register(self.link, **{event: script})
                code, names, detail = stale(self.run_row, tool=self.released_tool, HOME=str(home))
                self.assertEqual((code, names), (1, ["hooks"]), detail)
                self.assertIn(str(script), detail)
                self.assertIn("harness-gemini install", detail)

    def test_canary_refuses_a_missing_or_dated_hook(self):
        dated = self.install_from_release()
        stamp_path = self.harness_root / "gemini" / "canary.json"

        def agy_calls():
            """What agy was started for, past the version that status and the stamp read."""
            calls = [json.loads(line) for line in self.agy_calls_file.read_text(encoding="utf-8").splitlines()]
            return [call for call in calls if call != ["--version"]]

        # Through the link the canary runs and prompts agy, so an empty log below means a refusal.
        passed = self.run_row("canary", tool=self.released_tool)
        self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
        self.assertTrue([call for call in agy_calls() if "--print" in call])
        passing_stamp = stamp_path.read_bytes()

        elsewhere = self.root / "old checkout" / "plugins" / "harness"
        repo = ("--repo", str(self.repo))
        for label, command, event, script in (
            ("dated guard", ("canary",), "PreToolUse", dated / "hooks" / "gemini_pretool.py"),
            ("missing guard", ("canary",), "PreToolUse", elsewhere / "hooks" / "gemini_pretool.py"),
            ("dated Stop", ("canary",), "Stop", dated / "hooks" / "gemini_events.py"),
            ("dated guard", ("verify-planning", *repo), "PreToolUse", dated / "hooks" / "gemini_pretool.py"),
            ("missing Stop", ("verify-writer", *repo), "Stop", elsewhere / "hooks" / "gemini_events.py"),
        ):
            with self.subTest(label, command=command[0]):
                self.register(self.link, **{event: script})
                status = json.loads(self.run_row("status", "--json", tool=self.released_tool).stdout)
                line = next(row["detail"] for row in status["items"] if row["name"] == "hooks")
                stamp_path.write_bytes(passing_stamp)
                self.agy_calls_file.write_text("", encoding="utf-8")

                res = self.run_row(*command, tool=self.released_tool)
                said = res.stdout + res.stderr
                self.assertEqual(res.returncode, 1, said)
                self.assertIn(str(script), said)
                self.assertIn("harness-gemini install", said)
                self.assertIn(line, said)
                self.assertEqual(agy_calls(), [])
                # No pass stays on record for a guard that may not run.
                self.assertIs(json.loads(stamp_path.read_text(encoding="utf-8"))["ok"], False)
                self.assertEqual(list(self.harness_root.glob("repos/*/gemini/*.json")), [])

    def test_install_merges_hooks_preserves_cmux_and_is_idempotent(self):
        hooks_file = self.gemini_home / "config" / "hooks.json"
        cmux = {
            "SessionStart": [{"type": "command", "command": "cmux-start"}],
            "Stop": [{"type": "command", "command": "cmux-stop"}],
        }
        original = json.dumps({"cmux": cmux}, indent=2) + "\n"
        hooks_file.write_text(original, encoding="utf-8")

        res = self.run_tool("install", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["status"], "updated")

        saved = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["cmux"], cmux)
        harness = saved["harness"]
        self.assertEqual(len(harness["PreToolUse"]), 1)
        self.assertEqual(harness["PreToolUse"][0]["matcher"], "*")
        self.assertIn("gemini_pretool.py", harness["PreToolUse"][0]["hooks"][0]["command"])
        self.assertEqual(len(harness["PostToolUse"]), 1)
        self.assertIn("run_command", harness["PostToolUse"][0]["matcher"])
        self.assertIn("write_file", harness["PostToolUse"][0]["matcher"])
        self.assertIn("gemini_events.py", harness["PostToolUse"][0]["hooks"][0]["command"])
        self.assertEqual(len(harness["SessionStart"]), 1)
        self.assertIn("gemini_events.py", harness["SessionStart"][0]["command"])
        self.assertEqual(len(harness["Stop"]), 1)
        self.assertIn("gemini_events.py", harness["Stop"][0]["command"])

        backups = sorted((self.gemini_home / "config").glob("hooks.json.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), original)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)

        # Second install is idempotent: no change, no extra backup.
        before_bytes = hooks_file.read_bytes()
        res2 = self.run_tool("install", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        payload2 = json.loads(res2.stdout)
        self.assertEqual(payload2["status"], "unchanged")
        self.assertEqual(hooks_file.read_bytes(), before_bytes)
        self.assertEqual(len(list((self.gemini_home / "config").glob("hooks.json.bak-*"))), 1)

        # Malformed hooks.json fails closed without overwriting.
        hooks_file.write_text("{corrupt", encoding="utf-8")
        bad = self.run_tool("install", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(hooks_file.read_text(encoding="utf-8"), "{corrupt")

    def test_install_reports_the_rest_when_the_permission_sync_stops(self):
        manifest = self.harness_root / "permissions.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"allow": ["make lint"], "ask": [], "deny": ["tf wipe*"]}), encoding="utf-8")
        gemini_md = self.gemini_home / "config" / "GEMINI.md"
        local_bin = self.home / ".local" / "bin"

        def permission_files():
            found = [self.home / ".claude" / "settings.json", *self.home.glob(".codex/rules/*")]
            found += [*manifest.parent.glob("permissions.json*"), *self.gemini_home.glob("antigravity-cli/settings.json*")]
            return {path: path.read_bytes() for path in found if path.is_file()}

        before = permission_files()
        res = self.run_tool("install", "--json")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("tf wipe*", res.stderr)
        self.assertEqual(permission_files(), before)
        payload = json.loads(res.stdout)
        self.assertNotIn("permissions", payload)
        # The rest is reported as installed, and it is.
        self.assertEqual(payload["status"], "installed")
        self.assertEqual(set(self.registered()), set(HOOK_SCRIPTS))
        self.assertCountEqual(payload["skills"]["installed"], SUPPORTED_SKILLS)
        for name in SUPPORTED_SKILLS:
            self.assertTrue((self.gemini_home / "config" / "skills" / f"harness-{name}" / "SKILL.md").is_file(), name)
        self.assertEqual(payload["instructions"]["status"], "installed")
        self.assertIn("Fixture rule alpha-751", gemini_md.read_text(encoding="utf-8"))
        self.assertIn("harness-perms", payload["local_bin"]["linked"])
        self.assertTrue((local_bin / "harness-perms").is_symlink())

        text = self.run_row("install")
        self.assertEqual(text.returncode, 1, text.stdout + text.stderr)
        self.assertIn("tf wipe*", text.stderr)
        for path in (self.hooks_file, self.gemini_home / "config" / "skills", gemini_md, local_bin):
            self.assertIn(str(path), text.stdout)
        self.assertEqual(permission_files(), before)

        # With the entry corrected, the same install syncs the permissions too.
        manifest.write_text(manifest.read_text(encoding="utf-8").replace("tf wipe*", "tf wipe"), encoding="utf-8")
        res = self.run_row("install", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("permissions", json.loads(res.stdout))
        for name in (".claude/settings.json", ".codex/rules/harness.rules", ".gemini/antigravity-cli/settings.json"):
            self.assertIn("wipe", (self.home / name).read_text(encoding="utf-8"), name)

    def test_install_renders_skills_with_markers_and_preserves_unmarked(self):
        skills_dir = self.gemini_home / "config" / "skills"
        unmarked = skills_dir / "harness-standup"
        unmarked.mkdir(parents=True)
        (unmarked / "SKILL.md").write_text("# My own standup\n", encoding="utf-8")

        obsolete = skills_dir / "harness-retired-skill"
        obsolete.mkdir(parents=True)
        (obsolete / ".harness-generated").write_text("old\n", encoding="utf-8")
        (obsolete / "SKILL.md").write_text("# Old\n", encoding="utf-8")

        res = self.run_tool("install", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        skills = json.loads(res.stdout)["skills"]
        self.assertEqual(skills["unmarked"], ["standup"])
        self.assertEqual(skills["removed"], ["harness-retired-skill"])
        self.assertFalse(obsolete.exists())
        self.assertEqual((unmarked / "SKILL.md").read_text(encoding="utf-8"), "# My own standup\n")

        for name in SUPPORTED_SKILLS:
            if name == "standup":
                continue
            folder = skills_dir / f"harness-{name}"
            self.assertTrue((folder / ".harness-generated").is_file(), name)
            text = (folder / "SKILL.md").read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\n"), name)
            self.assertNotIn("$ARGUMENTS", text)

        work_skill = (skills_dir / "harness-work" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("harness-gemini probe", work_skill)
        self.assertNotIn("harness-codex probe", work_skill)

        # Second run leaves generated skills unchanged.
        res2 = self.run_tool("install", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        skills2 = json.loads(res2.stdout)["skills"]
        self.assertEqual(skills2["installed"], [])
        self.assertEqual(skills2["updated"], [])
        self.assertEqual(len(skills2["unchanged"]), len(SUPPORTED_SKILLS) - 1)

    def test_install_manages_gemini_md_block_and_enforces_size_limit(self):
        gemini_md = self.gemini_home / "config" / "GEMINI.md"
        gemini_md.write_text("# Owner preamble\n\nKeep this untouched.\n", encoding="utf-8")

        res = self.run_tool("install", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(json.loads(res.stdout)["instructions"]["status"], "updated")
        body = gemini_md.read_text(encoding="utf-8")
        self.assertIn("# Owner preamble", body)
        self.assertIn(BEGIN, body)
        self.assertIn(END, body)
        self.assertIn("Fixture rule alpha-751", body)
        self.assertIn("harness-gemini install", body)

        # Updating user/CLAUDE.md replaces only the marked block.
        (self.checkout / "user" / "CLAUDE.md").write_text("# Updated\n- Rule charlie-751.\n", encoding="utf-8")
        res2 = self.run_tool("install", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        body2 = gemini_md.read_text(encoding="utf-8")
        self.assertIn("# Owner preamble", body2)
        self.assertIn("Rule charlie-751", body2)
        self.assertNotIn("Fixture rule alpha-751", body2)

        # Exceeding 24,000 bytes refuses before writing anything.
        hooks_file = self.gemini_home / "config" / "hooks.json"
        hooks_file.unlink()
        oversized = ("x" * 63 + "\n") * (GEMINI_LIMIT // 64)
        gemini_md.write_text(oversized, encoding="utf-8")
        refused = self.run_tool("install", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(refused.returncode, 1)
        self.assertFalse(hooks_file.exists(), "refused GEMINI.md must stop install before writing hooks")

        # Ambiguous markers also refuse cleanly.
        gemini_md.write_text(f"{BEGIN}\nmissing end marker\n", encoding="utf-8")
        ambig = self.run_tool("install", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(ambig.returncode, 1)
        self.assertFalse(hooks_file.exists())

    def test_status_and_probe(self):
        probe = self.run_tool("probe")
        self.assertEqual(probe.returncode, 1)
        self.assertIn("not active", probe.stdout.lower())

        before = self.run_tool("status", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(before.returncode, 1)
        before_data = json.loads(before.stdout)
        self.assertIs(before_data["current"], False)
        by_name = {row["name"]: row for row in before_data["items"]}
        self.assertIs(by_name["hooks"]["ok"], False)
        self.assertIs(by_name["instructions"]["ok"], False)
        self.assertIs(by_name["canary"]["ok"], False)

        self.assertEqual(self.run_tool("install", "--gemini-home", str(self.gemini_home)).returncode, 0)
        mid = self.run_tool("status", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(mid.returncode, 1)
        mid_by_name = {row["name"]: row for row in json.loads(mid.stdout)["items"]}
        self.assertIs(mid_by_name["hooks"]["ok"], True)
        self.assertIs(mid_by_name["instructions"]["ok"], True)
        self.assertIs(mid_by_name["canary"]["ok"], False)
        for name in SUPPORTED_SKILLS:
            self.assertIs(mid_by_name[f"skill:{name}"]["ok"], True, name)

    def test_canary_and_verified_observations_record_only_on_complete_pass(self):
        self.assertEqual(self.run_tool("install", "--gemini-home", str(self.gemini_home)).returncode, 0)
        obs_plan = self.home / ".claude" / "harness" / "repos" / repo_key(str(self.repo)) / "gemini" / "planning.json"
        obs_rev = self.home / ".claude" / "harness" / "repos" / repo_key(str(self.repo)) / "gemini" / "review.json"
        stamp_path = self.home / ".claude" / "harness" / "gemini" / "canary.json"

        # Every failure mode must exit 1 and NEVER write an observation file.
        for bad_mode in ("allow-write", "noop", "wrong-model", "no-plan-apply", "bad-read", "auth-fail"):
            with self.subTest(failure=bad_mode):
                self.mode_file.write_text(bad_mode, encoding="utf-8")
                res = self.run_tool(
                    "verify-planning", "--repo", str(self.repo), "--gemini-home", str(self.gemini_home), "--json"
                )
                self.assertEqual(res.returncode, 1, f"{bad_mode}: {res.stdout} {res.stderr}")
                self.assertFalse(obs_plan.exists(), f"{bad_mode} must not write planning.json")
                stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
                self.assertIs(stamp["ok"], False)

        # Untrusted checkout must also refuse and write no observation.
        self.mode_file.write_text("pass", encoding="utf-8")
        self.seed_host_files(trusted=["/some/other/dir"])
        untrusted = self.run_tool(
            "verify-planning", "--repo", str(self.repo), "--gemini-home", str(self.gemini_home), "--json"
        )
        self.assertEqual(untrusted.returncode, 1)
        self.assertFalse(obs_plan.exists())

        # Restore trust and run full passing verification for planning, then review.
        self.seed_host_files(trusted=[str(self.repo)])
        ok_plan = self.run_tool(
            "verify-planning", "--repo", str(self.repo), "--gemini-home", str(self.gemini_home), "--json"
        )
        self.assertEqual(ok_plan.returncode, 0, ok_plan.stdout + ok_plan.stderr)
        plan_payload = json.loads(ok_plan.stdout)
        self.assertIs(plan_payload["ok"], True)
        self.assertTrue(obs_plan.is_file())
        self.assertFalse(obs_rev.exists())

        # provider-status now verifies planning, while review stays unverified.
        ps_plan = self.run_tool("provider-status", "gemini", "--purpose", "planning", "--json", tool=self.work_tool)
        self.assertEqual(ps_plan.returncode, 0, ps_plan.stdout + ps_plan.stderr)
        self.assertIs(json.loads(ps_plan.stdout)["ready"], True)

        ps_rev_before = self.run_tool("provider-status", "gemini", "--purpose", "review", "--json", tool=self.work_tool)
        self.assertIs(json.loads(ps_rev_before.stdout)["ready"], False)

        # Now verify review as well.
        ok_rev = self.run_tool(
            "verify-review", "--repo", str(self.repo), "--gemini-home", str(self.gemini_home), "--json"
        )
        self.assertEqual(ok_rev.returncode, 0, ok_rev.stdout + ok_rev.stderr)
        self.assertTrue(obs_rev.is_file())
        ps_rev_after = self.run_tool("provider-status", "gemini", "--purpose", "review", "--json", tool=self.work_tool)
        self.assertIs(json.loads(ps_rev_after.stdout)["ready"], True)

        # And harness-gemini status is now fully current!
        st = self.run_tool("status", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(st.returncode, 0, st.stdout + st.stderr)
        self.assertIs(json.loads(st.stdout)["current"], True)

        # Standalone canary (no --repo) succeeds and updates canary.json with adapter sha256.
        standalone = self.run_tool("canary", "--gemini-home", str(self.gemini_home), "--json")
        self.assertEqual(standalone.returncode, 0, standalone.stdout + standalone.stderr)
        stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
        self.assertIs(stamp["ok"], True)
        self.assertEqual(stamp["agy_version"], "1.5.25")
        self.assertEqual(stamp["adapter_sha256"], sha256(self.plugin / "hooks" / "gemini_pretool.py"))

    def test_install_sh_gemini_and_all_flags(self):
        tree = self.root / "install-tree"
        shutil.copytree(REPO / "scripts", tree / "scripts")
        shutil.copytree(REPO / "user", tree / "user")
        shutil.copytree(REPO / ".codex", tree / ".codex")
        plugin = tree / "plugins" / "harness"
        (plugin / "bin").mkdir(parents=True)
        for folder in ("lib", "hooks", "skills", "templates"):
            (plugin / folder).symlink_to(PLUGIN / folder)
        for entry in (PLUGIN / "bin").iterdir():
            if entry.name not in ("harness-codex", "harness-gemini"):
                (plugin / "bin" / entry.name).symlink_to(entry)

        fake_tool_src = (
            "import json, os, sys\n"
            "with open(os.environ['TOOL_LOG'], 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'tool': os.path.basename(sys.argv[0]), 'argv': sys.argv[1:]}) + '\\n')\n"
            "if os.environ.get('FAIL_TOOL') == os.path.basename(sys.argv[0]):\n"
            "    sys.exit(7)\n"
        )
        executable(plugin / "bin" / "harness-codex", f"#!{sys.executable}\n{fake_tool_src}")
        executable(plugin / "bin" / "harness-gemini", f"#!{sys.executable}\n{fake_tool_src}")

        fakebin = self.root / "inst-fakebin"
        for name, src in (("claude", FAKE_CLAUDE), ("launchctl", FAKE_LAUNCHCTL)):
            script = self.root / f"inst-{name}.py"
            script.write_text(src, encoding="utf-8")
            executable(fakebin / name, f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')

        def run_install(*flags, fail_tool=None):
            home = self.root / f"inst-home-{'_'.join(flags) or 'plain'}-{fail_tool or 'ok'}"
            home.mkdir(parents=True, exist_ok=True)
            log_tool = home / "tools.log"
            env = {
                "HOME": str(home),
                "PATH": os.pathsep.join([str(fakebin), "/usr/bin", "/bin"]),
                "CLAUDE_BIN": str(fakebin / "claude"),
                "CLAUDE_LOG": str(home / "claude.log"),
                "HARNESS_LAUNCHCTL": str(fakebin / "launchctl"),
                "LAUNCHCTL_LOG": str(home / "launchctl.log"),
                "TOOL_LOG": str(log_tool),
            }
            if fail_tool:
                env["FAIL_TOOL"] = fail_tool
            res = subprocess.run(
                ["sh", str(tree / "scripts" / "install.sh"), *flags],
                cwd=self.root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            calls = [json.loads(ln) for ln in log_tool.read_text(encoding="utf-8").splitlines()] if log_tool.exists() else []
            return res, calls

        res_plain, calls_plain = run_install()
        self.assertEqual(res_plain.returncode, 0, res_plain.stdout + res_plain.stderr)
        self.assertEqual(calls_plain, [])

        res_gem, calls_gem = run_install("--gemini")
        self.assertEqual(res_gem.returncode, 0, res_gem.stdout + res_gem.stderr)
        self.assertEqual(calls_gem, [{"tool": "harness-gemini", "argv": ["install"]}])

        res_all, calls_all = run_install("--all")
        self.assertEqual(res_all.returncode, 0, res_all.stdout + res_all.stderr)
        self.assertEqual(
            calls_all,
            [
                {"tool": "harness-codex", "argv": ["install"]},
                {"tool": "harness-gemini", "argv": ["install"]},
            ],
        )

        res_fail, _ = run_install("--gemini", fail_tool="harness-gemini")
        self.assertEqual(res_fail.returncode, 7)


if __name__ == "__main__":
    unittest.main()
