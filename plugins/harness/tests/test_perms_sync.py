"""Tests for bidirectional 3-CLI permissions sync (harness-perms)."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
TOOL = PLUGIN / "bin" / "harness-perms"
sys.path.insert(0, str(TESTS))
from gitrepo_support import run_in_process

EVERYWHERE = {"manifest", "claude", "codex", "gemini"}
DECISIONS = {"allow": "allow", "ask": "prompt", "deny": "forbidden"}
# The harness's rules for its own command. The second ask is the tool's path inside the Harness checkout.
OWN_ASKS = ("harness-perms allow", "plugins/harness/bin/harness-perms allow")
OWN_ALLOWS = ("harness-perms report", "harness-perms status", "harness-perms sync")
# Entries that only their own tool can hold: a star glued to a word, a path glob, an absolute path, a word that needs
# quotes, a shell operator or a parenthesis (so also a wrapper typed twice). The tool, the list and the entry as its
# owner wrote it; for Codex, the words of the pattern.
ONE_TOOL_ONLY = (
    ("claude", "deny", "Bash(tf destroy*)"),
    ("claude", "deny", "Bash(tf wipe /data *)"),
    ("claude", "deny", "Bash(rm -rf /*)"),
    ("claude", "deny", 'Bash(say "it\'s" *)'),
    ("claude", "ask", "Bash(tf run ./*)"),
    ("claude", "ask", 'Bash(say "a b" *)'),
    ("claude", "ask", "Bash(say 'c\\d' *)"),
    ("codex", "deny", ["/opt/tf", "nuke"]),
    ("codex", "ask", ["say", "e f"]),
    ("gemini", "deny", "command(tools/*)"),
    ("gemini", "ask", 'command(say "g h")'),
    ("gemini", "allow", "command(kit/*)"),
    ("claude", "ask", "Bash(cd web && tf apply *)"),
    ("claude", "deny", "Bash(cat x | sh *)"),
    ("codex", "deny", ["tf", "drop;"]),
    ("gemini", "deny", "command(Bash(tf publish))"),
)


class PermsHome(unittest.TestCase):
    """A temporary home with the shared list and the files of the three tools, and the real command run in it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-perms-")
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name).resolve() / "home"
        self.home.mkdir()
        self.claude_settings = self.home / ".claude" / "settings.json"
        self.codex_rules = self.home / ".codex" / "rules" / "harness.rules"
        self.codex_personal = self.home / ".codex" / "rules" / "personal.rules"
        self.gemini_settings = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        self.manifest = self.home / ".claude" / "harness" / "permissions.json"

    def run_tool(self, *args, row=False):
        """The command in a process of its own, or in this one for a further row of a test."""
        env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if row:
            res = run_in_process(TOOL, args, env=env)
        else:
            res = subprocess.run(
                [sys.executable, str(TOOL), *args],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        self.assertNotIn("Traceback", res.stderr, res.stderr)
        # An exception nobody expected is printed as its type: a crash, even though it exits 1 like a refusal.
        self.assertNotRegex(res.stderr, r"^harness-perms: \w+(Error|Exception): ", f"{args} crashed")
        return res

    def ok(self, *args, row=False):
        res = self.run_tool(*args, row=row)
        self.assertEqual(res.returncode, 0, f"{args}: {res.stdout}{res.stderr}")
        return res.stdout

    def write_json(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def share(self, *allow):
        """The shared list holds these allows, and one sync has written them into the three files."""
        self.write_json(self.manifest, {"version": 1, "allow": list(allow), "ask": [], "deny": []})
        self.ok("sync")
        for rule in allow:
            self.assertEqual(self.places(rule), EVERYWHERE, rule)

    def places(self, rule, bucket="allow"):
        """Which of the shared list and the three files hold `rule` in `bucket`, in any spelling of the prefix."""
        found = set()
        if self.manifest.exists() and rule in json.loads(self.manifest.read_text(encoding="utf-8"))[bucket]:
            found.add("manifest")
        if self.claude_settings.exists():
            entries = json.loads(self.claude_settings.read_text(encoding="utf-8"))["permissions"].get(bucket, [])
            if {f"Bash({rule})", f"Bash({rule} *)", f"Bash({rule}:*)"} & set(entries):
                found.add("claude")
        if self.gemini_settings.exists():
            entries = json.loads(self.gemini_settings.read_text(encoding="utf-8"))["permissions"].get(bucket, [])
            if {f"command({rule})", f"command({rule} *)"} & set(entries):
                found.add("gemini")
        line = f'prefix_rule(pattern={json.dumps(rule.split())}, decision="{DECISIONS[bucket]}")'
        if self.codex_rules.exists() and line in self.codex_rules.read_text(encoding="utf-8").splitlines():
            found.add("codex")
        return found

    def files(self):
        """Every file under the temporary home, with its bytes."""
        return {str(p.relative_to(self.home)): p.read_bytes() for p in self.home.rglob("*") if p.is_file()}

    def restore(self, files):
        """The temporary home holds these files again, and no other."""
        for path in [p for p in self.home.rglob("*") if p.is_file()]:
            path.unlink()
        for name, data in files.items():
            (self.home / name).write_bytes(data)

    def assert_unchanged(self, before, msg=None):
        after = self.files()
        changed = sorted(name for name in {*before, *after} if before.get(name) != after.get(name))
        self.assertEqual(changed, [], msg)

    def entries(self, tool, bucket):
        """The entries of one list in Claude's or Gemini's file, as written there."""
        path = {"claude": self.claude_settings, "gemini": self.gemini_settings}[tool]
        return json.loads(path.read_text(encoding="utf-8"))["permissions"].get(bucket, [])

    def hold(self, tool, bucket, entry):
        """The owner writes an entry into one tool's own file by hand; for Codex, a rule in personal.rules."""
        if tool == "codex":
            self.codex_personal.parent.mkdir(parents=True, exist_ok=True)
            with self.codex_personal.open("a", encoding="utf-8") as fh:
                fh.write(f'prefix_rule(pattern={json.dumps(entry)}, decision="{DECISIONS[bucket]}")\n')
            return
        path = {"claude": self.claude_settings, "gemini": self.gemini_settings}[tool]
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        data.setdefault("permissions", {}).setdefault(bucket, []).append(entry)
        self.write_json(path, data)


class PermsSyncTest(PermsHome):
    def test_bidirectional_sync_mirrors_claude_codex_and_gemini(self):
        self.claude_settings.parent.mkdir(parents=True)
        self.claude_settings.write_text(
            json.dumps({
                "model": "opus",
                "permissions": {
                    "allow": ["Read(~/notes/**)", "Bash(pytest:*)"],
                    "ask": ["Bash(gh pr merge *)", "Bash(npm publish *)"],
                    "deny": [],
                },
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        self.codex_rules.parent.mkdir(parents=True)
        self.codex_rules.write_text(
            '# BEGIN Harness terminal rules\nprefix_rule(pattern=[["git", "gh"]], decision="allow")\n# END Harness terminal rules\n',
            encoding="utf-8",
        )
        self.codex_personal.write_text(
            'prefix_rule(pattern=["uv", "run"], decision="allow")\n',
            encoding="utf-8",
        )
        self.gemini_settings.parent.mkdir(parents=True)
        self.gemini_settings.write_text(
            json.dumps({
                "trustedWorkspaces": ["/Users/test/Projects"],
                "permissions": {"allow": ["command(rg *)"]},
            }, indent=2) + "\n",
            encoding="utf-8",
        )

        res = self.run_tool("sync", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["targets"]["claude"]["status"], "updated")
        self.assertEqual(payload["targets"]["codex"]["status"], "updated")
        self.assertEqual(payload["targets"]["gemini"]["status"], "updated")

        # Canonical manifest created with mode 0600: the defaults, and the asks and denies of all 3 CLIs.
        self.assertTrue(self.manifest.is_file())
        self.assertEqual(stat.S_IMODE(self.manifest.stat().st_mode), 0o600)
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        for rule in (
            "pytest", "uv", "rg", "git", "gh", "harness-board",
            "ls", "cat", "grep", "docker ps", "docker restart", "scripts/verify.sh", "cmux",
        ):
            self.assertIn(rule, manifest["allow"], manifest["allow"])
        self.assertNotIn("uv run", manifest["allow"])
        self.assertNotIn("gh pr merge", manifest["ask"])
        self.assertIn("npm publish", manifest["ask"])
        self.assertIn("git push --force", manifest["deny"])

        # Claude gained the default `rg` but not Codex's own `uv run`, retired `gh pr merge` from ask, while preserving Read(~/notes/**) and model.
        claude = json.loads(self.claude_settings.read_text(encoding="utf-8"))
        self.assertEqual(claude["model"], "opus")
        self.assertIn("Read(~/notes/**)", claude["permissions"]["allow"])
        self.assertNotIn("Bash(uv run *)", claude["permissions"]["allow"])
        self.assertIn("Bash(rg:*)", claude["permissions"]["allow"])
        self.assertNotIn("Bash(gh pr merge *)", claude["permissions"]["ask"])
        self.assertIn("Bash(npm publish *)", claude["permissions"]["ask"])

        # Codex preserved terminal rules block and added synced permissions block.
        codex_text = self.codex_rules.read_text(encoding="utf-8")
        self.assertIn("# BEGIN Harness terminal rules", codex_text)
        self.assertIn("# BEGIN Harness synced permissions", codex_text)
        self.assertIn('prefix_rule(pattern=["pytest"], decision="allow")', codex_text)
        self.assertIn('prefix_rule(pattern=["rg"], decision="allow")', codex_text)
        self.assertNotIn('prefix_rule(pattern=["uv", "run"], decision="allow")', codex_text)
        self.assertEqual(
            self.codex_personal.read_text(encoding="utf-8"), 'prefix_rule(pattern=["uv", "run"], decision="allow")\n'
        )
        self.assertNotIn('prefix_rule(pattern=["gh", "pr", "merge"], decision="prompt")', codex_text)
        self.assertIn('prefix_rule(pattern=["npm", "publish"], decision="prompt")', codex_text)
        self.assertIn('prefix_rule(pattern=["git", "push", "--force"], decision="forbidden")', codex_text)

        # Gemini gained the default `pytest` but not Codex's own `uv run`, rewrote legacy `command(rg *)` to `command(rg)`,
        # kept trustedWorkspaces, and did not inject unknown keys like agentMode.
        gemini = json.loads(self.gemini_settings.read_text(encoding="utf-8"))
        self.assertEqual(gemini["trustedWorkspaces"], ["/Users/test/Projects"])
        self.assertNotIn("agentMode", gemini)
        self.assertIn("command(pytest)", gemini["permissions"]["allow"])
        self.assertNotIn("command(uv run)", gemini["permissions"]["allow"])
        self.assertIn("command(rg)", gemini["permissions"]["allow"])
        self.assertNotIn("command(rg *)", gemini["permissions"]["allow"])
        self.assertIn("command(git)", gemini["permissions"]["allow"])
        self.assertIn("command(harness-board)", gemini["permissions"]["allow"])
        self.assertNotIn("command(gh pr merge)", gemini["permissions"]["ask"])
        self.assertIn("command(npm publish)", gemini["permissions"]["ask"])
        self.assertIn("command(git push --force)", gemini["permissions"]["deny"])

        # Second sync is completely idempotent (unchanged, no extra backups).
        res2 = self.run_tool("sync", "--json")
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        p2 = json.loads(res2.stdout)
        for cli in ("claude", "codex", "gemini"):
            self.assertEqual(p2["targets"][cli]["status"], "unchanged", cli)

    def test_deny_and_ask_precedence_never_downgraded(self):
        self.gemini_settings.parent.mkdir(parents=True)
        self.gemini_settings.write_text(
            json.dumps({
                "agentMode": "accept-edits",
                "permissions": {
                    "allow": ["command(git push --force *)", "command(npm publish *)", "command(make test *)"],
                    "ask": ["command(npm publish *)"],
                },
            }),
            encoding="utf-8",
        )
        res = self.run_tool("sync", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        gemini = json.loads(self.gemini_settings.read_text(encoding="utf-8"))
        # Existing explicit agentMode is preserved.
        self.assertEqual(gemini["agentMode"], "accept-edits")
        self.assertIn("command(make test)", gemini["permissions"]["allow"])
        self.assertNotIn("command(make test *)", gemini["permissions"]["allow"])
        self.assertNotIn("command(git push --force)", gemini["permissions"]["allow"])
        self.assertNotIn("command(npm publish)", gemini["permissions"]["allow"])
        self.assertIn("command(git push --force)", gemini["permissions"]["deny"])
        self.assertIn("command(npm publish)", gemini["permissions"]["ask"])

    def test_help_init_status_and_malformed_fails_closed(self):
        self.assertEqual(self.run_tool("--help").returncode, 0)

        init_res = self.run_tool("init", "--json")
        self.assertEqual(init_res.returncode, 0, init_res.stderr)
        self.assertTrue(self.manifest.is_file())
        self.assertFalse(self.gemini_settings.exists())

        st_before = self.run_tool("status", "--json")
        self.assertEqual(st_before.returncode, 0, st_before.stderr)
        self.assertIs(json.loads(st_before.stdout)["in_sync"], False)

        self.assertEqual(self.run_tool("sync", "--json").returncode, 0)
        st_after = self.run_tool("status", "--json")
        self.assertEqual(st_after.returncode, 0, st_after.stderr)
        self.assertIs(json.loads(st_after.stdout)["in_sync"], True)

        # Malformed Gemini settings fails closed without overwriting.
        self.gemini_settings.write_text("{broken", encoding="utf-8")
        bad = self.run_tool("sync", "--json")
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(self.gemini_settings.read_text(encoding="utf-8"), "{broken")

    def test_gemini_omits_empty_ask_bucket_to_match_agy_omitempty(self):
        # With an empty `ask`, syncing Gemini must omit `"ask"` rather than writing `"ask": []`, which agy's Go
        # omitempty strips on next launch (causing config_sha256 drift during verify-writer). The default asks fill
        # the list, and it is empty once the owner denies them all.
        for denied in ((), OWN_ASKS):
            with self.subTest(denied=denied):
                for rule in denied:
                    self.hold("gemini", "deny", f"command({rule})")
                self.ok("sync", "--json")
                gemini = json.loads(self.gemini_settings.read_text(encoding="utf-8"))
                self.assertEqual("ask" in gemini["permissions"], not denied, gemini["permissions"].get("ask"))
                # Re-syncing is a true no-op (`unchanged`).
                before = self.files()
                again = json.loads(self.ok("sync", "--json"))
                self.assertEqual(again["targets"]["gemini"]["status"], "unchanged")
                self.assert_unchanged(before, "second sync")

    def test_default_allow_covers_recurring_prompt_log_tools_and_syncs_all_clis(self):
        expected = (
            "python", "find", "mv", "cp", "pgrep", "ln", "tsc", "agy",
            "harness-gpt discover", "harness-gpt council", "harness-gpt release",
        )
        res = self.run_tool("sync", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        claude_allow = set(json.loads(self.claude_settings.read_text(encoding="utf-8"))["permissions"]["allow"])
        gemini_allow = set(json.loads(self.gemini_settings.read_text(encoding="utf-8"))["permissions"]["allow"])
        codex_text = self.codex_rules.read_text(encoding="utf-8")
        for cmd in expected:
            claude_pat = f"Bash({cmd} *)" if " " in cmd else f"Bash({cmd}:*)"
            self.assertIn(claude_pat, claude_allow)
            self.assertIn(f"command({cmd})", gemini_allow)
            self.assertIn(cmd.split()[0], codex_text)

    def test_default_allow_covers_horsetrack_os_utilities_and_readonly_gcloud(self):
        expected = (
            "caffeinate", "sed", "awk", "cut", "tr", "uniq",
            "echo", "printf", "touch", "tee", "du", "df", "lsof",
            "gcloud --version", "gcloud config", "gcloud auth list",
            "gcloud projects list", "gcloud organizations list",
            "gcloud billing accounts list", "gcloud billing accounts describe",
            "gcloud compute instances list", "gcloud compute ssh", "gcloud compute scp",
            "gcloud resource-manager folders list",
        )
        res = self.run_tool("sync", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        claude_allow = set(json.loads(self.claude_settings.read_text(encoding="utf-8"))["permissions"]["allow"])
        gemini_allow = set(json.loads(self.gemini_settings.read_text(encoding="utf-8"))["permissions"]["allow"])
        codex_text = self.codex_rules.read_text(encoding="utf-8")
        for cmd in expected:
            claude_pat = f"Bash({cmd} *)" if " " in cmd else f"Bash({cmd}:*)"
            self.assertIn(claude_pat, claude_allow)
            self.assertIn(f"command({cmd})", gemini_allow)
            self.assertIn(cmd.split()[0], codex_text)
        # Bare `gcloud` or mutating subcommands must NOT be auto-allowed.
        self.assertNotIn("Bash(gcloud:*)", claude_allow)
        self.assertNotIn("command(gcloud)", gemini_allow)
        self.assertNotIn("command(gcloud projects create)", gemini_allow)
        self.assertNotIn("command(gcloud compute instances create)", gemini_allow)
        self.assertNotIn("command(gcloud compute instances delete)", gemini_allow)

    def test_gemini_gets_hook_guarded_removers_without_leaking_to_claude_or_codex(self):
        res = self.run_tool("sync", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        claude_allow = set(json.loads(self.claude_settings.read_text(encoding="utf-8"))["permissions"]["allow"])
        gemini_allow = set(json.loads(self.gemini_settings.read_text(encoding="utf-8"))["permissions"]["allow"])
        manifest_allow = set(json.loads(self.manifest.read_text(encoding="utf-8"))["allow"])
        codex_text = self.codex_rules.read_text(encoding="utf-8")
        for cmd in ("rm", "unlink", "rmdir"):
            self.assertIn(f"command({cmd})", gemini_allow)
            self.assertNotIn(f"Bash({cmd}:*)", claude_allow)
            self.assertNotIn(cmd, manifest_allow)
            self.assertNotIn(f'pattern=["{cmd}"]', codex_text)
        # Re-checking status stays cleanly in_sync without leaking Gemini's hook-guarded removers back.
        st = self.run_tool("status", "--json")
        self.assertEqual(st.returncode, 0, st.stdout + st.stderr)
        payload = json.loads(st.stdout)
        self.assertTrue(payload["in_sync"], payload)
        self.assertEqual(payload["targets"]["gemini"]["status"], "in_sync")

    def test_harness_bugs_is_allowed_in_all_three(self):
        self.ok("sync", "--json")
        self.assertIn("Bash(harness-bugs:*)", self.entries("claude", "allow"))
        self.assertIn("command(harness-bugs)", self.entries("gemini", "allow"))
        self.assertIn(
            'prefix_rule(pattern=["harness-bugs"], decision="allow")',
            self.codex_rules.read_text(encoding="utf-8").splitlines(),
        )

    def test_harness_golden_is_a_default_rule(self):
        self.ok("sync", "--json")
        codex = self.codex_rules.read_text(encoding="utf-8").splitlines()
        for cli, rule, rules in (
            ("claude", "Bash(harness-golden:*)", self.entries("claude", "allow")),
            ("gemini", "command(harness-golden)", self.entries("gemini", "allow")),
            ("codex", 'prefix_rule(pattern=["harness-golden"], decision="allow")', codex),
        ):
            with self.subTest(cli=cli):
                self.assertIn(rule, rules)

    def test_a_forgotten_rule_stays_gone(self):
        self.share("just", "make lint", "make linter")
        for rule in ("just", "make lint"):  # one word and two: Claude spells them differently
            before = {p: p.read_bytes() for p in (self.claude_settings, self.codex_rules, self.gemini_settings)}
            self.ok("forget", rule)
            self.assertEqual(self.places(rule), set(), rule)
            for path, old in before.items():
                backups = [b.read_bytes() for b in path.parent.glob(path.name + ".bak-*")]
                self.assertIn(old, backups, f"no dated backup of {path.name} from before forget {rule}")
        for run in (1, 2):
            self.ok("sync")
            for rule in ("just", "make lint"):
                self.assertEqual(self.places(rule), set(), f"{rule} after sync {run}")
        # Its neighbour, which only starts with the same letters, is another rule.
        self.assertEqual(self.places("make linter"), EVERYWHERE)

    def test_a_rule_taken_out_of_the_shared_list_does_not_come_back(self):
        self.share("make lint", "make fmt")
        data = json.loads(self.manifest.read_text(encoding="utf-8"))
        data["allow"].remove("make lint")
        self.write_json(self.manifest, data)
        self.ok("sync")
        self.ok("sync")
        self.assertNotIn("manifest", self.places("make lint"))
        self.assertEqual(self.places("make fmt"), EVERYWHERE)

    def test_forget_refuses_a_default_rule(self):
        self.share("make lint")
        before = self.files()
        for rule in ("git", "docker ps"):
            res = self.run_tool("forget", rule)
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn("default", res.stderr.lower())
            self.assertEqual(self.files(), before, rule)

    def test_allow_shares_a_rule_with_every_tool(self):
        self.ok("sync")
        self.ok("allow", "make lint")
        self.ok("sync")
        self.assertEqual(self.places("make lint"), EVERYWHERE)
        self.ok("allow", "deploy $STAGE", row=True)  # a dollar sign is a plain character
        self.assertEqual(self.places("deploy $STAGE"), EVERYWHERE)
        before = self.files()
        for rule in (
            "*", "",  # either would allow every command
            'say "a b"', 'say "it\'s"',  # a word that needs quotes cannot be a rule of all three tools
            # A shell operator or a parenthesis, wherever it stands: that is not one command, so no tool ever matches it.
            "cd web && npm test", "cat x | sh", "a; b", "echo x > y", "sort < x", "(cd web)", "echo `id`", "make fmt&",
            'grep "a|b"',
        ):
            with self.subTest(refused=rule):
                self.restore(before)
                res = self.run_tool("allow", rule, row=True)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn(rule, res.stderr)
                self.assert_unchanged(before)

    def test_an_allow_in_one_tool_is_not_copied(self):
        self.write_json(self.claude_settings, {"permissions": {"allow": ["Bash(make lint *)"]}})
        self.codex_personal.parent.mkdir(parents=True)
        self.codex_personal.write_text('prefix_rule(pattern=["make", "fmt"], decision="allow")\n', encoding="utf-8")
        self.write_json(self.gemini_settings, {"permissions": {"allow": ["command(make docs)"]}})
        personal = self.codex_personal.read_bytes()
        self.ok("sync")
        self.ok("sync")
        self.assertEqual(self.places("make lint"), {"claude"})
        self.assertEqual(self.places("make fmt"), set())  # it stays in the owner's own rules file
        self.assertEqual(self.codex_personal.read_bytes(), personal)
        self.assertEqual(self.places("make docs"), {"gemini"})

        before = self.files()
        text = self.ok("status")
        as_json = self.ok("status", "--json")
        self.assertEqual(self.files(), before, "status changed a file")
        for rule, tool in (("make lint", "claude"), ("make fmt", "codex"), ("make docs", "gemini")):
            named = [line for line in text.splitlines() if rule in line]
            self.assertTrue(any(tool in line.lower() for line in named), f"{rule} of {tool} not named:\n{text}")
            self.assertIn(rule, as_json)
        # Not named: a shared rule, and the removers the harness itself gives to Gemini only.
        self.assertNotIn("docker ps", text)
        self.assertNotIn("rmdir", text)

    def test_ask_and_deny_rules_survive(self):
        self.write_json(self.claude_settings, {
            "permissions": {"ask": ["Bash(npm publish *)"], "deny": ["Bash(terraform destroy *)"]},
        })
        self.codex_personal.parent.mkdir(parents=True)
        self.codex_personal.write_text(
            'prefix_rule(pattern=["kubectl", "delete"], decision="prompt")\n'
            'prefix_rule(pattern=["kubectl", "drain"], decision="forbidden")\n',
            encoding="utf-8",
        )
        self.write_json(self.gemini_settings, {
            "permissions": {"ask": ["command(docker push)"], "deny": ["command(docker system prune)"]},
        })
        kept = (
            ("npm publish", "ask"), ("kubectl delete", "ask"), ("docker push", "ask"),
            ("terraform destroy", "deny"), ("kubectl drain", "deny"), ("docker system prune", "deny"),
            ("git push --force", "deny"),
        )

        def assert_kept(step):
            for rule, bucket in kept:
                self.assertEqual(self.places(rule, bucket), EVERYWHERE, f"{bucket} {rule} after {step}")
                self.assertEqual(self.places(rule), set(), f"{rule} is allowed after {step}")

        for step in (("sync",), ("allow", "make lint"), ("forget", "make lint")):
            self.ok(*step)
            assert_kept(step)
        # Aimed at an ask or a deny itself, neither command weakens it, whether it refuses or does nothing.
        for command in ("allow", "forget"):
            for rule in ("npm publish", "terraform destroy", "git push --force"):
                self.run_tool(command, rule)
                self.ok("sync")
                assert_kept((command, rule))

    def test_an_exact_rule_stays_exact(self):
        self.write_json(self.claude_settings, {"permissions": {"allow": ["Bash(make check)"]}})
        for step in (("sync",), ("allow", "make lint"), ("forget", "make lint"), ("sync",)):
            self.ok(*step)
            allow = json.loads(self.claude_settings.read_text(encoding="utf-8"))["permissions"]["allow"]
            self.assertEqual([e for e in allow if "make check" in e], ["Bash(make check)"], step)
            # The other files and the shared list only hold prefixes, so a copy there would be wider.
            self.assertEqual(self.places("make check"), {"claude"}, step)

    def test_an_exact_ask_or_deny_stays_beside_the_prefix_rule(self):
        own = {
            "deny": ["Bash(terraform destroy)", "Bash(terraform destroy *)", "Bash(git push --force)", "Bash(npm publish)"],
            "ask": ["Bash(kubectl delete)", "Bash(kubectl delete *)", "Bash(npm publish *)"],
        }
        self.write_json(self.claude_settings, {"permissions": own})
        self.ok("sync")
        for bucket, entries in own.items():
            held = self.entries("claude", bucket)
            self.assertEqual([e for e in entries if e not in held], [], f"{bucket} entries lost")
        # The exact entry does not hide the default deny of the whole prefix either.
        self.assertIn("Bash(git push --force *)", self.entries("claude", "deny"))
        before = self.files()
        self.ok("sync")
        self.assert_unchanged(before, "second sync")

    def test_forget_leaves_a_rule_that_is_not_shared(self):
        self.ok("sync")
        self.hold("claude", "allow", "Bash(make lint *)")
        self.hold("codex", "allow", ["make", "lint"])
        self.hold("gemini", "allow", "command(make lint)")
        before = self.files()
        out = self.ok("forget", "make lint")
        self.assert_unchanged(before, "forget changed a file")
        for named in ("Bash(make lint *)", "personal.rules", "command(make lint)"):
            self.assertIn(named, out)
        self.ok("sync")
        self.assert_unchanged(before, "sync after forget")

    def test_forget_names_every_entry_that_still_allows_the_rule(self):
        self.share("ma", "make", "make check", "make checker", "gh issue list", "rm -i")

        def lines_naming(word, out, rule):
            """The lines that name `word` as a whole, apart from the forgotten rule itself."""
            whole = re.compile(rf"(?<![\w/.-]){re.escape(word)}(?![\w/.-])")
            return [line for line in out.splitlines() if whole.search(line.replace(rule, ""))]

        with self.subTest("a shorter rule of the shared list"):
            out = self.ok("forget", "make checker")
            self.assertTrue(lines_naming("make", out, "make checker"), out)
            for other in ("ma", "make check"):  # the same letters, but not the same words
                self.assertEqual(lines_naming(other, out, "make checker"), [], out)
        with self.subTest("a shorter default"):
            out = self.ok("forget", "gh issue list")
            self.assertTrue(lines_naming("gh", out, "gh issue list"), out)
        with self.subTest("a remover that only Gemini holds"):
            out = self.ok("forget", "rm -i")
            self.assertTrue([x for x in lines_naming("rm", out, "rm -i") if "gemini" in x.lower()], out)
        with self.subTest("the tools' own entries"):
            still = {
                "claude": ["Bash(make check)", "Bash(make che*)", 'Bash(make  "check" *)'],
                "gemini": ["command(make  check)"],
            }
            for tool, entries in still.items():
                for entry in entries:
                    self.hold(tool, "allow", entry)
            self.hold("codex", "allow", ["make"])
            # None of these allows `make check`: an exact entry covers its own words only.
            self.hold("claude", "allow", "Bash(make)")
            self.hold("claude", "allow", "Bash(make fmt *)")
            self.hold("codex", "allow", ["make", "fmt"])
            out = self.ok("forget", "make check")
            self.assertNotIn("Bash(make check *)", self.entries("claude", "allow"))
            self.assertNotIn("command(make check)", self.entries("gemini", "allow"))
            for tool, entries in still.items():
                for entry in entries:
                    self.assertIn(entry, self.entries(tool, "allow"))
                    self.assertIn(entry, out)
            self.assertIn("personal.rules", out)
            for entry in ("Bash(make)", "make fmt"):
                self.assertNotIn(entry, out)

    def test_the_shared_list_keeps_its_other_keys_and_gets_a_backup(self):
        self.write_json(self.manifest, {"version": 1, "notes": "why", "allow": ["make lint"], "ask": [], "deny": []})
        for step in (("init",), ("allow", "make fmt"), ("forget", "make fmt"), ("sync",)):
            with self.subTest(step):
                if step == ("sync",):
                    self.hold("claude", "deny", "Bash(tf destroy *)")  # so that the sync has something to write
                old = self.manifest.read_bytes()
                self.ok(*step)
                self.assertNotEqual(self.manifest.read_bytes(), old, "the step must write the shared list")
                backups = list(self.manifest.parent.glob("permissions.json.bak-*"))
                self.assertIn(old, [b.read_bytes() for b in backups], "no dated backup from before the write")
                self.assertEqual({stat.S_IMODE(b.stat().st_mode) for b in backups}, {0o600})
                self.assertEqual(json.loads(self.manifest.read_text(encoding="utf-8")).get("notes"), "why")
        before = self.files()
        self.ok("sync")
        self.assert_unchanged(before, "second sync")

    def test_an_unreadable_entry_of_the_shared_list_stops_every_command(self):
        self.share("make lint")
        clean = self.files()

        def assert_stops(bucket, entry, *command):
            self.restore(clean)
            data = json.loads(self.manifest.read_text(encoding="utf-8"))
            data[bucket].append(entry)
            self.write_json(self.manifest, data)
            before = self.files()
            res = self.run_tool(*command)
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn(entry, res.stderr)
            self.assert_unchanged(before)

        for bucket, entry in (
            ("deny", "Bash(tf destroy:*)"), ("deny", "tf wipe*"), ("deny", "/opt/tf nuke"),
            ("ask", "tf apply*"), ("ask", 'say "a b"'), ("allow", 'say "it\'s"'), ("allow", "tools/*"),
            ("allow", "cd web && npm test"), ("deny", "tf (wipe)"),
        ):
            with self.subTest(bucket=bucket, entry=entry):
                assert_stops(bucket, entry, "sync")
        for command in (("init",), ("status",), ("allow", "make fmt"), ("forget", "make lint")):
            with self.subTest(command=command):
                assert_stops("deny", "tf wipe*", *command)


class OwnCommandRulesTest(PermsHome):
    """The harness's rules for `harness-perms` itself: its `allow` widens all three tools, so it always asks first."""

    def rules(self, bucket):
        """What each of the four files holds in `bucket`, in the file's own spelling and sorted."""
        codex = self.codex_rules.read_text(encoding="utf-8").splitlines()
        return {
            "manifest": sorted(json.loads(self.manifest.read_text(encoding="utf-8"))[bucket]),
            "claude": sorted(self.entries("claude", bucket)),
            "codex": sorted(x for x in codex if x.endswith(f'decision="{DECISIONS[bucket]}")')),
            "gemini": sorted(self.entries("gemini", bucket)),
        }

    def test_allow_asks_in_every_tool_and_only_three_commands_run_unasked(self):
        self.ok("sync")
        for bucket, rules in (("ask", OWN_ASKS), ("allow", OWN_ALLOWS)):
            with self.subTest(bucket):
                own = {name: [r for r in held if "harness-perms" in r] for name, held in self.rules(bucket).items()}
                self.assertEqual(own, {
                    "manifest": list(rules),
                    "claude": [f"Bash({r} *)" for r in rules],
                    "codex": [
                        f'prefix_rule(pattern={json.dumps(r.split())}, decision="{DECISIONS[bucket]}")' for r in rules
                    ],
                    "gemini": [f"command({r})" for r in rules],
                })

    def test_the_ask_stands_beside_the_owners_allow_of_the_whole_path(self):
        path = "plugins/harness/bin/harness-perms"
        self.share(path)
        before = self.files()
        self.ok("sync", row=True)
        self.assert_unchanged(before, "second sync")
        self.assertEqual(self.places(path), EVERYWHERE)
        self.assertEqual(self.places(f"{path} allow", "ask"), EVERYWHERE)

    def test_an_allow_against_the_ask_is_gone_after_the_next_sync(self):
        self.ok("sync")
        clean = self.files()
        for tool, entry in (
            ("claude", "Bash(harness-perms allow:*)"),  # Claude writes it for "don't ask again"
            ("claude", "Bash(plugins/harness/bin/harness-perms allow *)"),
            ("gemini", "command(harness-perms allow)"),
        ):
            with self.subTest(tool=tool, entry=entry):
                self.restore(clean)
                self.hold(tool, "allow", entry)
                self.ok("sync", row=True)
                self.assertNotIn(entry, self.entries(tool, "allow"))
                after = self.files()
                self.assertEqual([name for name in clean if after.get(name) != clean[name]], [])

    def test_an_owners_deny_beats_the_default_ask(self):
        self.ok("sync")
        clean = self.files()
        denied, other = OWN_ASKS
        for tool, entry in (
            ("claude", f"Bash({denied} *)"), ("codex", denied.split()), ("gemini", f"command({denied})"),
        ):
            with self.subTest(tool=tool):
                self.restore(clean)
                self.hold(tool, "deny", entry)
                self.ok("sync", row=True)
                self.assertEqual(self.places(denied, "deny"), EVERYWHERE)
                # Claude's file may keep the older ask: a deny beats it there.
                self.assertLessEqual(self.places(denied, "ask"), {"claude"})
                self.assertEqual(self.places(denied), set())
                self.assertEqual(self.places(other, "ask"), EVERYWHERE)

    def test_sync_retires_the_allow_of_the_whole_command(self):
        self.hold("claude", "ask", "Bash(npm publish *)")
        self.share("make lint")
        now = {bucket: self.rules(bucket) for bucket in DECISIONS}
        # The four files as the previous version left them: the bare allow, and none of the rules that replace it.
        shared = json.loads(self.manifest.read_text(encoding="utf-8"))
        claude, gemini = (json.loads(p.read_text(encoding="utf-8")) for p in (self.claude_settings, self.gemini_settings))
        for lists in (shared, claude["permissions"], gemini["permissions"]):
            for bucket in ("allow", "ask"):
                lists[bucket] = [r for r in lists[bucket] if "harness-perms" not in r]
        shared["allow"] = sorted([*shared["allow"], "harness-perms"])
        claude["permissions"]["allow"].append("Bash(harness-perms:*)")
        gemini["permissions"]["allow"].append("command(harness-perms)")
        self.write_json(self.manifest, shared)
        self.write_json(self.claude_settings, claude)
        self.write_json(self.gemini_settings, gemini)
        lines = self.codex_rules.read_text(encoding="utf-8").splitlines()
        lines = [x for x in lines if not (x.startswith("prefix_rule(") and "harness-perms" in x)]
        after = lines.index('prefix_rule(pattern=["harness-pr"], decision="allow")')  # the block is sorted
        lines.insert(after, 'prefix_rule(pattern=["harness-perms"], decision="allow")')
        self.codex_rules.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertEqual(self.places("harness-perms"), EVERYWHERE)

        data = json.loads(self.ok("status", "--json"))
        self.assertIs(data["in_sync"], False)
        self.assertEqual(data["unshared_allow"], {"claude": [], "codex": [], "gemini": []})

        self.ok("sync")
        self.assertEqual(self.places("harness-perms"), set())
        self.assertEqual({bucket: self.rules(bucket) for bucket in DECISIONS}, now)
        before = self.files()
        self.ok("sync")
        self.assert_unchanged(before, "second sync")

    def test_an_owners_ask_or_deny_of_the_whole_command_stays(self):
        self.ok("sync")
        clean = self.files()
        for tool, bucket, entry in (
            ("claude", "ask", "Bash(harness-perms *)"), ("gemini", "deny", "command(harness-perms)"),
        ):
            with self.subTest(bucket):
                self.restore(clean)
                self.hold(tool, bucket, entry)
                self.ok("sync", row=True)
                self.assertEqual(self.places("harness-perms", bucket), EVERYWHERE)
                self.assertEqual(self.places("harness-perms"), set())

    def test_allow_and_forget_refuse_the_commands_own_rules(self):
        self.ok("sync")
        before = self.files()
        for command, rule in (
            ("allow", "harness-perms"),  # the next sync would take it out again
            ("allow", "harness-perms allow"),
            ("allow", "harness-perms allow make"),
            ("allow", "plugins/harness/bin/harness-perms allow"),
            ("forget", "harness-perms allow"),
            ("forget", "harness-perms status"),
        ):
            with self.subTest(command=command, rule=rule):
                self.restore(before)
                res = self.run_tool(command, rule, row=True)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn(rule, res.stderr.replace("harness-perms: ", "", 1))  # not only the tool's own name
                self.assert_unchanged(before)


class OneToolEntriesTest(PermsHome):
    """Entries that are not the plain form of a rule: they stay as written and never pass for another rule."""

    def test_an_entry_only_one_tool_can_hold_stays_there_as_written(self):
        self.ok("sync")
        clean = self.files()
        for row in ONE_TOOL_ONLY:
            with self.subTest(row):
                self.restore(clean)
                self.hold(*row)
                before = self.files()
                self.ok("sync", row=True)
                self.assert_unchanged(before, "the entry was rewritten, or another rule was made of it")
        with self.subTest("all of them, with every command"):
            self.restore(clean)
            for row in ONE_TOOL_ONLY:
                self.hold(*row)
            before = self.files()
            for step in (("status",), ("init",), ("allow", "make lint"), ("forget", "make lint"), ("sync",), ("sync",)):
                self.ok(*step)
            # A rule shared and forgotten again leaves nothing behind but the dated backups.
            after = self.files()
            self.assertEqual([name for name in before if after.get(name) != before[name]], [])

    def test_another_spelling_does_not_stand_in_for_the_plain_rule(self):
        self.write_json(self.manifest, {"version": 1, "allow": ["make lint"], "ask": [], "deny": []})
        own = (
            ("claude", "deny", ['Bash(tf wipe "$HOME" *)', "Bash(tf wipe $HOME *)", 'Bash(tf "nuke" *)', "Bash(tf gone:*)"]),
            ("claude", "ask", ["Bash(tf  apply *)", "Bash(tf apply *)"]),
            ("claude", "allow", ['Bash(make "lint" *)']),
            ("gemini", "deny", ["command(tf nuke)", "command(tf  drop)"]),
            ("gemini", "allow", ["command(make  lint)"]),
        )
        for tool, bucket, entries in own:
            for entry in entries:
                self.hold(tool, bucket, entry)
        self.ok("sync")
        # What the sync adds beside the owner's entries; `Bash(tf gone:*)` is a plain form, so it needs nothing beside it.
        added = {
            ("claude", "deny"): ["Bash(tf nuke *)", "Bash(tf drop *)"],
            ("claude", "ask"): [],
            ("claude", "allow"): ["Bash(make lint *)"],
            ("gemini", "deny"): ["command(tf drop)", "command(tf wipe $HOME)", "command(tf gone)"],
            ("gemini", "allow"): ["command(make lint)"],
        }
        for tool, bucket, entries in own:
            with self.subTest(tool=tool, bucket=bucket):
                held = [e for e in self.entries(tool, bucket) if re.match(r"\w+\((tf|make) ", e)]
                self.assertCountEqual(held, entries + added[tool, bucket])
        for rule in ("tf wipe $HOME", "tf nuke", "tf drop", "tf gone"):
            self.assertEqual(self.places(rule, "deny"), EVERYWHERE, rule)
        self.assertEqual(self.places("tf apply", "ask"), EVERYWHERE)
        before = self.files()
        self.ok("sync")
        self.assert_unchanged(before, "second sync")

    def test_allow_refuses_a_prefix_that_such_an_entry_may_cover(self):
        self.ok("sync")
        clean = self.files()
        files = {"claude": ".claude/settings.json", "codex": "personal.rules", "gemini": "antigravity-cli/settings.json"}
        for tool, bucket, entry, prefixes in (
            ("claude", "deny", "Bash(tf destroy*)", ("tf destroy", "tf destroy all", "tf")),
            ("claude", "deny", "Bash(tf wipe /data *)", ("tf wipe",)),
            ("claude", "deny", "Bash(docker*)", ("docker",)),
            ("claude", "deny", "Bash(dock*)", ("docker",)),  # its star stands inside the word
            ("claude", "deny", "Bash(docker comp*)", ("docker", "docker compose")),
            ("claude", "ask", "Bash(* --force *)", ("tf plan",)),  # nothing before its star: it may cover any command
            ("claude", "ask", 'Bash(say "a b" *)', ("say",)),
            ("codex", "deny", ["tf", "wipe", "/data"], ("tf wipe",)),
            ("codex", "ask", ["say", "e f"], ("say",)),
            ("gemini", "ask", "command(tools/*)", ("tools/build",)),
        ):
            for prefix in prefixes:
                with self.subTest(tool=tool, entry=entry, prefix=prefix):
                    self.restore(clean)
                    self.hold(tool, bucket, entry)
                    before = self.files()
                    res = self.run_tool("allow", prefix, row=True)
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    for named in (*(entry if tool == "codex" else [entry]), files[tool]):
                        self.assertIn(named, res.stderr)
                    self.assert_unchanged(before)

    def test_allow_accepts_a_prefix_that_no_such_entry_covers(self):
        self.hold("claude", "deny", "Bash(tf destroy*)")
        self.hold("claude", "deny", "Read(./kit/**)")  # not a command
        self.hold("claude", "ask", "Bash(kit push *)")  # every tool can hold it, so it still wins over `kit`
        self.hold("claude", "allow", "Bash(kit run*)")
        self.hold("claude", "deny", "Bash(docker-compose down*)")  # another command than `docker`
        self.hold("gemini", "deny", "command(tools/*)")
        for prefix in ("tf plan", "kit", "docker"):
            self.ok("allow", prefix)
            self.assertEqual(self.places(prefix), EVERYWHERE, prefix)
        self.assertEqual(self.places("kit push", "ask"), EVERYWHERE)

    def test_status_names_the_asks_and_denies_only_one_tool_can_hold(self):
        self.hold("claude", "ask", "Bash(npm publish *)")
        self.hold("gemini", "deny", "command(docker push)")
        self.ok("sync")
        clean = self.files()
        strict = [row for row in ONE_TOOL_ONLY if row[1] != "allow"]

        def words(tool, entry):
            return entry if tool == "codex" else [entry]

        for tool, bucket, entry in strict:
            with self.subTest(tool=tool, bucket=bucket, entry=entry):
                self.restore(clean)
                self.hold(tool, bucket, entry)
                before = self.files()
                out = self.ok("status", row=True)
                self.assert_unchanged(before, "status changed a file")
                named = [x for x in out.splitlines() if all(word in x for word in words(tool, entry))]
                self.assertTrue([x for x in named if tool in x.lower() and re.search(rf"\b{bucket}\b", x)], out)
                for carried in ("npm publish", "docker push", "git push"):  # every tool holds these
                    self.assertNotIn(carried, out)

        with self.subTest("--json"):
            self.restore(clean)
            for row in strict:
                self.hold(*row)
            texts, todo = [], [json.loads(self.ok("status", "--json"))]
            while todo:
                item = todo.pop()
                if isinstance(item, str):
                    texts.append(item)
                elif isinstance(item, (dict, list)):
                    todo.extend(item.values() if isinstance(item, dict) else item)
            for tool, bucket, entry in strict:
                for word in words(tool, entry):
                    self.assertTrue([x for x in texts if word in x], f"{word} of {tool} is not in the JSON")

    def test_readonly_gcloud_and_harness_manager_defaults_sync_everywhere(self):
        new_defaults = (
            "gcloud compute instances describe",
            "gcloud compute instances get-serial-port-output",
            "gcloud compute images list",
            "gcloud compute firewall-rules list",
            "gcloud compute firewall-rules describe",
            "gcloud billing projects describe",
            "gcloud billing projects list",
            "gcloud storage ls",
            "gcloud storage buckets list",
            "harness-manager list",
            "harness-manager show",
        )
        self.ok("sync")
        for rule in new_defaults:
            with self.subTest(rule=rule):
                self.assertEqual(self.places(rule), EVERYWHERE, rule)
        status = json.loads(self.ok("status", "--json"))
        self.assertTrue(status["in_sync"], status)

        # An explicit ask or deny in one tool still overrides the default allow everywhere.
        self.hold("gemini", "ask", "command(gcloud storage ls)")
        self.ok("sync")
        self.assertEqual(self.places("gcloud storage ls", "ask"), EVERYWHERE)
        self.assertEqual(self.places("gcloud storage ls", "allow"), set())

    def test_the_reading_manager_commands_are_shared(self):
        self.ok("sync")
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        manager_rules = [r for r in manifest["allow"] if r == "harness-manager" or r.startswith("harness-manager ")]
        self.assertEqual(sorted(manager_rules), ["harness-manager list", "harness-manager show"])
        self.assertEqual(self.places("harness-manager list"), EVERYWHERE)
        self.assertEqual(self.places("harness-manager show"), EVERYWHERE)
        for forbidden in (
            "harness-manager",
            "harness-manager open",
            "harness-manager watch",
            "harness-manager hold",
            "harness-manager release",
        ):
            with self.subTest(not_shared=forbidden):
                self.assertEqual(self.places(forbidden), set())

        # Verify each CLI's synced file formats only `list` and `show`, never bare `harness-manager`.
        claude_allow = self.entries("claude", "allow")
        self.assertIn("Bash(harness-manager list *)", claude_allow)
        self.assertIn("Bash(harness-manager show *)", claude_allow)
        self.assertNotIn("Bash(harness-manager:*)", claude_allow)
        self.assertNotIn("Bash(harness-manager *)", claude_allow)

        codex_lines = self.codex_rules.read_text(encoding="utf-8").splitlines()
        self.assertIn('prefix_rule(pattern=["harness-manager", "list"], decision="allow")', codex_lines)
        self.assertIn('prefix_rule(pattern=["harness-manager", "show"], decision="allow")', codex_lines)
        self.assertNotIn('prefix_rule(pattern=["harness-manager"], decision="allow")', codex_lines)

        gemini_allow = self.entries("gemini", "allow")
        self.assertIn("command(harness-manager list)", gemini_allow)
        self.assertIn("command(harness-manager show)", gemini_allow)
        self.assertNotIn("command(harness-manager)", gemini_allow)

        # A pre-existing bare `harness-manager` allow from an older sync is retired across all targets.
        shared = json.loads(self.manifest.read_text(encoding="utf-8"))
        claude_data = json.loads(self.claude_settings.read_text(encoding="utf-8"))
        gemini_data = json.loads(self.gemini_settings.read_text(encoding="utf-8"))
        shared["allow"] = sorted([*shared["allow"], "harness-manager"])
        claude_data["permissions"]["allow"].append("Bash(harness-manager:*)")
        gemini_data["permissions"]["allow"].append("command(harness-manager)")
        self.write_json(self.manifest, shared)
        self.write_json(self.claude_settings, claude_data)
        self.write_json(self.gemini_settings, gemini_data)
        self.ok("sync")
        self.assertEqual(self.places("harness-manager"), set())
        self.assertEqual(self.places("harness-manager list"), EVERYWHERE)
        self.assertEqual(self.places("harness-manager show"), EVERYWHERE)


if __name__ == "__main__":
    unittest.main()
