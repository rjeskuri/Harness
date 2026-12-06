"""Provider policy and budget settlement through the work and consultation CLIs (#651)."""
import json
import os
from pathlib import Path
import subprocess
import sys

from work_roles_support import FAKE, RoleFixture
from work_support import TOOL, executable, issue, ready_row, setUpModule, tearDownModule, wait_for, write

__all__ = ["setUpModule", "tearDownModule"]

NOW = "2026-11-30T12:00:00Z"
RESET = "2026-11-30T14:00:00Z"
SENSITIVE = {"HARNESS_SENSITIVE_PATHS": "private/**"}
GPT = Path(TOOL).with_name("harness-gpt")

# The status probe has the same command.data.groups shape documented for agy usage. An empty groups list
# means the provider supplied no quota data. Any operation outside the safe probe surface leaves a receipt.
AGY = """
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("1.5.25")
elif args == ["models"]:
    print("gemini-4-neon-low  Gemini 4 Neon (Low)")
elif args == ["usage", "--json"]:
    if os.environ.get("AGY_AUTH") == "failed":
        print('AGY_ERROR: {"status":"UNAUTHENTICATED","short_error":"Sign in to view your quota"}', file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"command": {"data": {"groups": []}}}))
else:
    with Path(__file__).with_suffix(".calls").open("a") as log:
        print(json.dumps(args), file=log)
    sys.exit(1)
"""


class ProviderStatus(RoleFixture):
    def setUp(self):
        super().setUp()
        executable(self.fake, f"#!{sys.executable} -IS\n" + """
import sys
if sys.argv[1:] == ["login", "status"]:
    print("Logged in using ChatGPT", file=sys.stderr)
    sys.exit(0)
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.174.0")
    sys.exit(0)
""" + FAKE)
        self.agy = Path(executable(os.path.join(self.tmp, "agy"), f"#!{sys.executable} -IS\n" + AGY))
        claude = executable(os.path.join(self.tmp, "claude"), f"#!{sys.executable} -IS\n" + f"""
import json, os, sys
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}}))
elif sys.argv[1:] == ["--version"]:
    print("2.1.259 (Claude Code)")
else:
    os.execv({self.environment['HARNESS_CLAUDE']!r}, sys.argv)
""")
        self.environment.update(HARNESS_NOW=NOW, TZ="UTC", PATH=self.tmp + os.pathsep + self.environment["PATH"],
                                HARNESS_CLAUDE=claude, HARNESS_AGY=str(self.agy),
                                GEMINI_API_KEY="synthetic-key", GOOGLE_API_KEY="synthetic-key")

    def settings(self, values, commit=False):
        write(Path(self.repo, ".claude", "settings.json"), json.dumps({"env": values}))
        if commit:
            self.git(self.repo, "add", ".claude/settings.json")
            self.git(self.repo, "commit", "-qm", "Project policy")

    def provider(self, name, purpose="planning", **env):
        return self.ok_json("provider-status", name, "--purpose", purpose, "--json",
                            env=dict(self.environment, **env))

    def budget(self, *args):
        return self.ok_json("budget", *args, "--json", env=self.environment)

    def attempt(self, *flags, **env):
        return self.work("role", "start", "planner", "--brief-file", self.brief, *flags,
                         env=dict(self.environment, **env))

    def test_consent_and_holds_are_provider_scoped(self):
        self.settings(dict(SENSITIVE, HARNESS_GEMINI_DATA="allow"), commit=True)
        write(self.budgets_path(), json.dumps({"gemini": {"exhausted_until": RESET, "reason": "Gemini test hold"}}))
        for provider, purpose, consent, held in (("claude", "planning", True, False),
                                                 ("codex", "review", False, False),
                                                 ("gemini", "planning", True, True)):
            with self.subTest(provider=provider, purpose=purpose):
                state = self.provider(provider, purpose)
                self.assertTrue({"consent", "availability", "capability", "hold", "reason"} <= state.keys())
                self.assertIs(state["consent"], consent)
                self.assertIs(state["availability"], True)
                self.assertIs(state["hold"]["exhausted"], held)
                if provider == "codex":
                    self.assertIn("HARNESS_CODEX_DATA", state["reason"])
                if held:
                    self.assertEqual(state["hold"]["exhausted_until"], RESET)
                    self.assertRegex(state["reason"].lower(), r"hold|budget|exhaust")

        self.assertOneLineError(self.attempt(), "HARNESS_CODEX_DATA=allow")
        with self.subTest(launch="held Gemini"):
            held = self.attempt("--provider", "gemini")
            self.assertEqual(held.returncode, 1, held.stdout + held.stderr)
            self.assertIn("gemini", held.stderr.lower())
            self.assertRegex(held.stderr.lower(), r"hold|budget|exhaust")
        self.assertFalse(self.calls.exists(), "Codex received a prompt")
        self.assertFalse(self.agy.with_suffix(".calls").exists(), "agy received a non-probe invocation")
        self.assertEqual(self.claude_calls(), [], "status submitted a Claude prompt")

        self.scenario(issues=[issue()], ready=[ready_row(12)])
        self.ok("dispatch", "--only", "12", env=self.environment)
        self.assertIn("/harness:work 12", [call["argv"][-1] for call in self.claude_calls()])
        with self.subTest(budget="explicit Gemini hold"):
            hold = self.budget("exhaust", "gemini", "--hours", "3", "--reason", "manual hold")["gemini"]
            self.assertEqual(hold, {"exhausted": True, "exhausted_until": "2026-11-30T15:00:00Z",
                                    "reason": "manual hold"})

    def test_committed_consent_and_openai_off_are_preserved(self):
        self.settings(dict(SENSITIVE, HARNESS_CODEX_DATA_CONSENT="allow"), commit=True)
        self.settings(dict(SENSITIVE, HARNESS_CODEX_DATA="allow", HARNESS_GEMINI_DATA="allow"))
        for provider in ("codex", "gemini"):
            with self.subTest(provider=provider):
                state = self.provider(provider, "writer", HARNESS_CODEX_DATA_CONSENT="allow")
                self.assertIs(state["consent"], False)
                self.assertIn(f"HARNESS_{provider.upper()}_DATA", state["reason"])
        self.assertOneLineError(self.attempt(HARNESS_CODEX_DATA_CONSENT="allow"), "HARNESS_CODEX_DATA=allow")
        self.assertFalse(self.calls.exists())

        self.settings(dict(SENSITIVE, HARNESS_CODEX_DATA="allow"), commit=True)
        with self.subTest(policy="committed opt-in and provider isolation"):
            self.assertIs(self.provider("codex")["consent"], True)
            self.assertIs(self.provider("gemini")["consent"], False)
            self.assertIs(self.provider("gemini", HARNESS_GEMINI_DATA="allow")["consent"], True)
        with self.subTest(launch="Codex has consent but Gemini does not"):
            self.assertOneLineError(self.attempt("--provider", "gemini"), "HARNESS_GEMINI_DATA=allow")
        self.assertFalse(self.agy.with_suffix(".calls").exists())

        off = dict(self.environment, HARNESS_GPT="off", HARNESS_DRIVER="codex")
        for purpose in ("planning", "review"):
            with self.subTest(opt_out=purpose):
                self.assertIn("HARNESS_GPT=off", self.provider("codex", purpose, HARNESS_GPT="off")["reason"])
        consultation = subprocess.run([sys.executable, str(GPT), "architect", "--brief", "Synthetic project brief"],
                                      cwd=self.repo, env=off, capture_output=True, text=True, timeout=15)
        self.assertEqual(consultation.returncode, 75, consultation.stdout + consultation.stderr)
        self.assertIn("HARNESS_GPT=off", consultation.stderr)
        self.assertFalse(self.calls.exists(), "opted-out consultation submitted a prompt")
        run = self.ok_json("role", "start", "planner", "--brief-file", self.brief, "--json", env=off)
        self.assertEqual(self.wait(run)["outcome"], "ok")
        [call] = self.calls.read_text().splitlines()
        self.assertIn(Path(self.brief).read_text(), json.loads(call)[1])

        gate = Path(self.tmp, "discovery")
        with subprocess.Popen([sys.executable, TOOL, "role", "start", "planner", "--brief-file", self.brief],
                              cwd=self.repo, env=dict(off, MCP_GATE=str(gate)), text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as start:
            try:
                self.assertTrue(wait_for(gate.with_suffix(".waiting").exists, timeout=5))
                self.settings(SENSITIVE, commit=True)
            finally:
                gate.touch()
                stdout, stderr = start.communicate(timeout=15)
        self.assertOneLineError(subprocess.CompletedProcess(start.args, start.returncode, stdout, stderr),
                                "HARNESS_CODEX_DATA=allow")
        self.assertEqual(self.calls.read_text().splitlines(), [call], "revoked consent still allowed a prompt")

    def test_provider_limit_is_recorded_once(self):
        before = self.budget("status")
        # A completed role can be observed by several waiters. Seed the detached runner's public result and its
        # synthetic event log without enabling Gemini execution on this otherwise unverified fixture.
        role_id = "synthetic-gemini-quota"
        log = Path(self.runs_dir(), role_id, "events.jsonl")
        error = "Gemini rate limit exceeded"
        write(log, "AGY_ERROR: " + json.dumps({"status": "RESOURCE_EXHAUSTED", "short_error": error}) + "\n")
        role_file = Path(self.cache_path()).parents[1] / "roles" / (role_id + ".json")
        write(role_file, json.dumps(dict(id=role_id, ticket=None, role="planner", driver="gemini",
                                         log=str(log), exit=1, ended_at=NOW, outcome="usage-limit", error=error)))
        self.assertEqual(self.wait({"id": role_id}, 1)["outcome"], "usage-limit")
        after = self.budget("status")
        for name in ("subscription", "codex", "api", "cloud"):
            self.assertEqual(after[name], before[name], f"Gemini's quota event changed {name}")
        self.assertIs(after["gemini"]["exhausted"], True)
        self.assertIsNone(after["gemini"]["exhausted_until"])
        self.assertFalse(self.budget("reset", "gemini")["gemini"]["exhausted"])
        for _ in range(2):
            self.assertEqual(self.wait({"id": role_id}, 1)["outcome"], "usage-limit")
            self.assertFalse(self.budget("status")["gemini"]["exhausted"])

    def test_unknown_usage_and_auth_failure_are_not_success(self):
        self.settings(dict(SENSITIVE, HARNESS_GEMINI_DATA="allow"), commit=True)
        for purpose, auth, available in (("writer", "ok", True), ("planning", "ok", True),
                                         ("planning", "failed", False)):
            with self.subTest(purpose=purpose, auth=auth):
                state = self.provider("gemini", purpose, AGY_AUTH=auth)
                self.assertIs(state["consent"], True)
                self.assertIs(state["availability"], available)
                self.assertEqual(state["capability"], "unverified")
                self.assertIsNone(state.get("usage"))
                self.assertIsNone(state.get("cost"))
                self.assertIsNone(state["hold"]["exhausted_until"])
                self.assertFalse(state["hold"]["exhausted"])
                if not available:
                    self.assertRegex(state["reason"].lower(), r"auth|login|sign[ -]in")
        for auth, reason in (("ok", r"unverified|capability"), ("failed", r"auth|login|sign[ -]in")):
            with self.subTest(launch=auth):
                refused = self.attempt("--provider", "gemini", AGY_AUTH=auth)
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                self.assertRegex(refused.stderr.lower(), reason)
        self.assertFalse(self.agy.with_suffix(".calls").exists(), "agy received a non-probe invocation")
        self.assertFalse(self.calls.exists(), "Gemini refusal submitted a prompt to Codex")
        self.assertEqual(self.claude_calls(), [], "Gemini refusal submitted a prompt to Claude")
        budgets = self.budget("status")
        self.assertIn("gemini", budgets)
        self.assertFalse(budgets["gemini"]["exhausted"])
