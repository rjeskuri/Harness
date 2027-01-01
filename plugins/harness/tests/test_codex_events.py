"""Codex SessionStart and PostToolUse events through the events adapter (#573).

The adapter is plugins/harness/hooks/codex_events.py, run with no arguments: it reads one Codex hook event on
stdin and dispatches on its hook_event_name. A SessionStart runs session_brief.py with a Claude-shaped event and
hands its brief back as context; a PostToolUse for a shell (Bash) or apply_patch call runs after_edit.py with
Claude-shaped events, one per patch path, and hands a secret finding back as feedback. `harness-codex install`
registers the adapter under both events in <codex home>/hooks.json, and `status` counts them in its "hooks" item.

Fixtures are temporary git repos and a temporary HOME (guards_support.GuardTestCase). Each test's first adapter run
is a real process, its further rows run in process (gitrepo_support.run_in_process). Codex may take the brief as a
JSON hookSpecificOutput.additionalContext or as plain stdout, and a finding as exit 2 with stderr or as a JSON
decision "block" with its reason; the helpers accept each of those forms and pin only what reaches the model.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from gitrepo_support import run_in_process
from guards_support import HOOKS, GuardTestCase, setUpModule, tearDownModule  # noqa: F401

ADAPTER = HOOKS / "codex_events.py"
TOOL = HOOKS.parent / "bin" / "harness-codex"
# Split so this file holds no whole secret.
AWS_KEY = "AKIA" + "Q7R2M5K9T3W8Z4B6"
GITHUB_TOKEN = "ghp" + "_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
SLACK_TOKEN = "xox" + "b-1234567890-abcdefghij"
FAKE_CODEX = """#!/usr/bin/env python3
import sys
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.174.0")
    sys.exit(0)
sys.exit(1)
"""


def patch(*operations):
    return "\n".join(("*** Begin Patch", *operations, "*** End Patch"))


def add(path, line="x = 1"):
    return f"*** Add File: {path}\n+{line}"


def update(path, old="x = 1", new="x = 2"):
    return f"*** Update File: {path}\n@@\n-{old}\n+{new}"


def accepts(matcher, name):
    """Whether a Codex matcher (absent, empty, * or a regex) selects `name`."""
    return matcher in (None, "", "*") or re.fullmatch(matcher, name) is not None


class CodexEventsTests(GuardTestCase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        key = hashlib.sha1(str(self.repo).encode()).hexdigest()[:12]
        self.state = self.home / ".claude/harness/repos" / key

    # ---- running the adapter

    def adapter(self, event, env=None):
        stdin = json.dumps(event)
        if self._ran_a_hook_process:
            return self.run_in_process(ADAPTER, stdin, env=env)
        self._ran_a_hook_process = True
        return subprocess.run(
            [sys.executable, str(ADAPTER)], input=stdin, text=True, capture_output=True,
            env=dict(self.env, **(env or {})), cwd=str(self.tmp), timeout=60,
        )

    @staticmethod
    def session_event(cwd):
        return {
            "session_id": "codex-sess-1", "transcript_path": "/dev/null", "cwd": str(cwd),
            "hook_event_name": "SessionStart", "model": "gpt-6.2-sol", "source": "startup",
        }

    @staticmethod
    def post_event(cwd, tool, command, workdir=None):
        inputs = {"command": command}
        if workdir is not None:
            inputs["workdir"] = workdir
        return {
            "session_id": "codex-sess-1", "transcript_path": "/dev/null", "cwd": str(cwd),
            "hook_event_name": "PostToolUse", "permission_mode": "bypassPermissions", "model": "gpt-6.2-sol",
            "turn_id": "turn-1", "tool_name": tool, "tool_input": inputs, "tool_use_id": "call_1",
            "tool_response": "Success",
        }

    def context(self, result):
        """The context the session gets from a SessionStart run."""
        self.assertEqual(result.returncode, 0, result.stderr)
        text = result.stdout
        try:
            out = json.loads(text)
        except ValueError:
            return text
        if isinstance(out, dict) and isinstance(out.get("hookSpecificOutput"), dict):
            specific = out["hookSpecificOutput"]
            self.assertEqual(specific.get("hookEventName"), "SessionStart")
            return specific.get("additionalContext") or ""
        return text

    def feedback(self, result):
        """The secret finding the model sees after a PostToolUse run, or None when there is none."""
        if result.returncode == 2:
            self.assertTrue(result.stderr.strip())
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        if not result.stdout.strip():
            return None
        out = json.loads(result.stdout)
        self.assertIsInstance(out, dict)
        parts = []
        if out.get("decision") == "block":
            parts.append(out.get("reason") or "")
        specific = out.get("hookSpecificOutput")
        if isinstance(specific, dict) and specific.get("additionalContext"):
            parts.append(specific["additionalContext"])
        return "\n".join(parts) or None

    # ---- fixtures

    def cache_ticket(self, number, title, status, tier, dod):
        ticket = {
            "number": number, "title": title, "type": "task", "status": status, "tier": tier, "flags": [],
            "labels": ["task", f"status:{status}"],
            "sections": {"definition_of_done": dod, "tests": [], "request": "r"},
        }
        self.write(self.state / f"tickets/{number}.json", json.dumps(ticket))

    def cache_red(self, branch, kind, at):
        record = {"branch": branch, "test_files": ["tests/test_app.py"], "test_hash": "0" * 64, "exit": 1,
                  "kind": kind, "at": at}
        self.write(self.state / f"red/{branch.replace('/', '-')}.json", json.dumps(record))

    # ---- SessionStart

    def test_session_start_returns_brief(self):
        wt12 = self.worktree(self.repo, "t/12-fix-login", "wt")
        wt34 = self.worktree(self.repo, "t/34-add-export", "export")
        self.cache_ticket(12, "Fix login", "in-progress", "opus", ["Login accepts a valid user", "Bad passwords fail"])
        self.cache_red("t/12-fix-login", "assertion", "2026-10-13T10:00:00Z")
        self.cache_ticket(34, "Add export", "ready", "sonnet", ["Export writes CSV"])
        rows = (
            (wt12, ["## Session brief: wt on t/12-fix-login", "Ticket #12: Fix login (in-progress, tier opus)",
                    "- Login accepts a valid user", "- Bad passwords fail",
                    "Red run: assertion at 2026-10-13T10:00:00Z"], ["Ticket #34"]),
            (wt34, ["## Session brief: export on t/34-add-export", "Ticket #34: Add export (ready, tier sonnet)",
                    "- Export writes CSV", "Red run: none"], ["Ticket #12", "Red run: assertion"]),
            (self.repo, ["## Session brief: proj"], ["Ticket #", "Red run:"]),
        )
        for cwd, present, absent in rows:
            with self.subTest(cwd=cwd.name):
                text = self.context(self.adapter(self.session_event(cwd)))
                lines = text.splitlines()
                self.assertTrue(lines, text)
                for line in present:
                    if line.startswith("## "):
                        self.assertTrue(any(ln.startswith(line) for ln in lines), text)
                    else:
                        self.assertIn(line, lines, text)
                for fragment in absent:
                    self.assertNotIn(fragment, text)

    def test_session_start_names_the_golden_page(self):
        page, ticket = "docs/golden.md", "Ticket #12: Fix login (in-progress, tier opus)"
        wt = self.worktree(self.repo, "t/12-fix-login", "wt")
        self.cache_ticket(12, "Fix login", "in-progress", "opus", ["Login accepts a valid user"])
        self.write(wt / page, "# Zanzibar ledger\n")

        def split(cwd):
            """(the lines of the session's context that name the page, its other lines)"""
            lines = self.context(self.adapter(self.session_event(cwd))).splitlines()
            return [ln for ln in lines if page in ln], [ln for ln in lines if page not in ln]

        for cwd in (wt, wt / "src"):
            with self.subTest(cwd=str(cwd.relative_to(self.tmp))):
                named, others = split(cwd)
                self.assertEqual(len(named), 1, named)
                self.assertIn(ticket, others)
        named, others = split(self.repo)  # the main checkout, which has no page
        self.assertEqual(named, [])
        self.assertTrue(others)
        own = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "true"}]}]}}
        self.write(wt / ".claude/settings.json", json.dumps(own))
        named, others = split(wt)
        self.assertEqual((len(named), others), (1, []))

    # ---- PostToolUse

    def test_post_patch_runs_secret_scan_per_path(self):
        wt = self.worktree(self.repo)
        self.write(wt / "src/clean.py", "x = 1\n")
        self.write(wt / "src/keys.py", f'KEY = "{AWS_KEY}"\n')
        self.write(wt / "config/tokens.env", f"TOKEN={GITHUB_TOKEN}\n")
        self.write(wt / "src/moved.py", f'SLACK = "{SLACK_TOKEN}"\n')
        self.write(wt / "src/allowed.py", f'# harness: allow-secrets\nKEY = "{AWS_KEY}"\n')
        keys, tokens, moved, clean = (wt / "src/keys.py", wt / "config/tokens.env", wt / "src/moved.py",
                                      wt / "src/clean.py")
        rows = (
            ("secrets among clean paths",
             patch(add("src/clean.py"), add("src/keys.py", "KEY = 1"), update("config/tokens.env"),
                   "*** Delete File: src/gone.py"),
             None, [keys, tokens], [clean]),
            ("secret path first", patch(update("config/tokens.env"), add("src/clean.py")), None, [tokens], [clean, keys]),
            ("clean patch", patch(add("src/clean.py")), None, [], []),
            ("move destination", patch("*** Update File: src/old.py", "*** Move to: src/moved.py", "@@",
                                       "-x = 1", "+x = 2"), None, [moved], [keys]),
            ("allow marker kept", patch(add("src/allowed.py")), None, [], []),
            ("workdir resolves paths", patch(add("keys.py")), "src", [keys], [tokens]),
        )
        for case, text, workdir, flagged, unflagged in rows:
            with self.subTest(case=case):
                found = self.feedback(self.adapter(self.post_event(wt, "apply_patch", text, workdir)))
                if not flagged:
                    self.assertIsNone(found)
                    continue
                self.assertIsNotNone(found)
                for path in flagged:
                    self.assertIn(str(path), found)
                for path in unflagged:
                    self.assertNotIn(str(path), found)

        shell = self.worktree(self.repo, "t/13-shell", "shell")
        self.write(shell / "leak.txt", f"aws {AWS_KEY}\n")
        found = self.feedback(self.adapter(self.post_event(shell, "Bash", f"printf 'aws {AWS_KEY[:4]}' > leak.txt")))
        self.assertIsNotNone(found)
        self.assertIn("leak.txt", found)
        quiet = self.worktree(self.repo, "t/14-quiet", "quiet")
        self.write(quiet / "notes.txt", "nothing here\n")
        self.assertIsNone(self.feedback(self.adapter(self.post_event(quiet, "Bash", "printf hi > notes.txt"))))

    # ---- install and status

    def test_install_wires_events(self):
        codex_home = self.home / ".codex"
        skills = self.home / ".agents/skills"
        hooks = codex_home / "hooks.json"
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "python3").symlink_to(sys.executable)
        fake = bin_dir / "codex"
        fake.write_text(FAKE_CODEX, encoding="utf-8")
        fake.chmod(0o755)
        env = dict(self.env, PATH=f"{bin_dir}{os.pathsep}{self.env['PATH']}", CODEX_HOME=str(codex_home),
                   HARNESS_CODEX=str(fake), HARNESS_GPT="off")
        owner_hook = {"type": "command", "command": "echo owner-session-hook-573"}
        self.write(hooks, json.dumps({"hooks": {"SessionStart": [{"hooks": [owner_hook]}]}}))
        flags = ["--codex-home", str(codex_home), "--skills-dir", str(skills)]
        ran = []

        def tool(*args):
            if ran:
                return run_in_process(TOOL, args=args, cwd=self.tmp, env=env)
            ran.append(True)
            return subprocess.run([sys.executable, str(TOOL), *args], cwd=self.tmp, env=env, text=True,
                                  capture_output=True, timeout=60)

        def hooks_ok():
            result = tool("status", "--json", *flags)
            self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
            items = {item["name"]: item["ok"] for item in json.loads(result.stdout)["items"]}
            return items["hooks"]

        result = tool("install", *flags)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads(hooks.read_text(encoding="utf-8"))["hooks"]
        commands = {}
        for event, names in (("SessionStart", ("startup", "resume")), ("PostToolUse", ("Bash", "apply_patch"))):
            entries = [(group, hook) for group in data.get(event, []) for hook in group.get("hooks", [])
                       if "codex_events.py" in hook.get("command", "")]
            self.assertEqual(len(entries), 1, (event, data.get(event)))
            group, hook = entries[0]
            argv = shlex.split(hook["command"])
            self.assertIn(str(ADAPTER), argv, hook)
            for name in names:
                self.assertTrue(accepts(group.get("matcher"), name), (event, group))
            commands[event] = argv
        self.assertIn(owner_hook, [h for g in data["SessionStart"] for h in g["hooks"]])
        pretool = [h for g in data.get("PreToolUse", []) for h in g["hooks"] if "codex_pretool.py" in h["command"]]
        self.assertEqual(len(pretool), 1, data.get("PreToolUse"))

        before = hooks.read_bytes()
        self.assertEqual(tool("install", *flags).returncode, 0)
        self.assertEqual(hooks.read_bytes(), before)  # a second install changes nothing
        self.assertTrue(hooks_ok())

        # The registered commands themselves give the brief and flag a secret.
        brief = subprocess.run(commands["SessionStart"], input=json.dumps(self.session_event(self.repo)),
                               text=True, capture_output=True, env=env, cwd=str(self.tmp), timeout=60)
        self.assertIn("## Session brief: proj", self.context(brief))
        wt = self.worktree(self.repo)
        self.write(wt / "src/keys.py", f'KEY = "{AWS_KEY}"\n')
        post = subprocess.run(commands["PostToolUse"],
                              input=json.dumps(self.post_event(wt, "apply_patch", patch(add("src/keys.py")))),
                              text=True, capture_output=True, env=env, cwd=str(self.tmp), timeout=60)
        self.assertIn(str(wt / "src/keys.py"), self.feedback(post) or "")

        for event in ("SessionStart", "PostToolUse"):
            with self.subTest(missing=event):
                trimmed = json.loads(before)
                trimmed["hooks"][event] = [
                    dict(g, hooks=[h for h in g["hooks"] if "codex_events.py" not in h.get("command", "")])
                    for g in trimmed["hooks"][event]
                ]
                hooks.write_text(json.dumps(trimmed), encoding="utf-8")
                try:
                    self.assertFalse(hooks_ok())
                finally:
                    hooks.write_bytes(before)
        self.assertTrue(hooks_ok())
