"""Tests for bidirectional 3-CLI permissions sync (harness-perms)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
TOOL = PLUGIN / "bin" / "harness-perms"


EVERYWHERE = {"manifest", "claude", "codex", "gemini"}


class PermsSyncTest(unittest.TestCase):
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

    def run_tool(self, *args):
        env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        res = subprocess.run(
            [sys.executable, str(TOOL), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertNotIn("Traceback", res.stderr, res.stderr)
        return res

    def ok(self, *args):
        res = self.run_tool(*args)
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
        decision = {"allow": "allow", "ask": "prompt", "deny": "forbidden"}[bucket]
        line = f'prefix_rule(pattern={json.dumps(rule.split())}, decision="{decision}")'
        if self.codex_rules.exists() and line in self.codex_rules.read_text(encoding="utf-8").splitlines():
            found.add("codex")
        return found

    def files(self):
        """Every file under the temporary home, with its bytes."""
        return {str(p.relative_to(self.home)): p.read_bytes() for p in self.home.rglob("*") if p.is_file()}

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
        # Default canonical rules have empty `ask`; syncing Gemini must omit `"ask"` rather than writing `"ask": []`,
        # which agy's Go omitempty strips on next launch (causing config_sha256 drift during verify-writer).
        res = self.run_tool("sync", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        gemini = json.loads(self.gemini_settings.read_text(encoding="utf-8"))
        self.assertNotIn("ask", gemini["permissions"])
        # Re-syncing is a true no-op (`unchanged`).
        res2 = self.run_tool("sync", "--json")
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        self.assertEqual(json.loads(res2.stdout)["targets"]["gemini"]["status"], "unchanged")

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
        before = self.files()
        for rule in ("*", ""):  # would allow every command
            res = self.run_tool("allow", rule)
            self.assertEqual(res.returncode, 1, f"{rule!r}: {res.stdout}{res.stderr}")
            self.assertEqual(self.files(), before, repr(rule))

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


if __name__ == "__main__":
    unittest.main()
