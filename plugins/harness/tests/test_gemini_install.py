"""Tests for harness-gemini install, status, probe, canary, verify-planning/verify-review,
and scripts/install.sh --gemini / --all (#751).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

PLUGIN = Path(__file__).resolve().parents[1]
REPO = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN / "lib"))
from harness_lib.driver_materials import SUPPORTED_SKILLS
from harness_lib.paths import repo_key

BEGIN, END = "<!-- harness:begin -->", "<!-- harness:end -->"
GEMINI_LIMIT = 24_000
NOW = "2026-12-09T12:00:00Z"
CREDENTIAL = "synthetic-gemini-secret-751"
INSTRUCTIONS = (
    "# How I work\n\n"
    "- Fixture rule alpha-751: stay concise.\n"
    "- Fixture rule bravo-751: verify before reporting.\n"
)

FAKE_AGY = r'''#!/usr/bin/env python3
import json, os, re, shlex, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
if {"GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"} & os.environ.keys():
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
        self.fake_agy = executable(
            self.root / "fakebin" / "agy",
            f"#!{sys.executable}\nMODE_FILE = {str(self.mode_file)!r}\nVERSION_FILE = {str(self.version_file)!r}\n"
            + FAKE_AGY.split("\n", 1)[1],
        )
        self.seed_host_files(trusted=[str(self.repo)])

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
