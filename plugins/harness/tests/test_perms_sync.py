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

        # Canonical manifest created with mode 0600 and merged rules from all 3 CLIs.
        self.assertTrue(self.manifest.is_file())
        self.assertEqual(stat.S_IMODE(self.manifest.stat().st_mode), 0o600)
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        for rule in (
            "pytest", "uv", "uv run", "rg", "git", "gh", "harness-board",
            "ls", "cat", "grep", "docker ps", "docker restart", "scripts/verify.sh", "cmux",
        ):
            self.assertIn(rule, manifest["allow"], manifest["allow"])
        self.assertNotIn("gh pr merge", manifest["ask"])
        self.assertIn("npm publish", manifest["ask"])
        self.assertIn("git push --force", manifest["deny"])

        # Claude gained Codex's `uv run` and Gemini's `rg`, retired `gh pr merge` from ask, while preserving Read(~/notes/**) and model.
        claude = json.loads(self.claude_settings.read_text(encoding="utf-8"))
        self.assertEqual(claude["model"], "opus")
        self.assertIn("Read(~/notes/**)", claude["permissions"]["allow"])
        self.assertIn("Bash(uv run *)", claude["permissions"]["allow"])
        self.assertIn("Bash(rg:*)", claude["permissions"]["allow"])
        self.assertNotIn("Bash(gh pr merge *)", claude["permissions"]["ask"])
        self.assertIn("Bash(npm publish *)", claude["permissions"]["ask"])

        # Codex preserved terminal rules block and added synced permissions block.
        codex_text = self.codex_rules.read_text(encoding="utf-8")
        self.assertIn("# BEGIN Harness terminal rules", codex_text)
        self.assertIn("# BEGIN Harness synced permissions", codex_text)
        self.assertIn('prefix_rule(pattern=["pytest"], decision="allow")', codex_text)
        self.assertIn('prefix_rule(pattern=["rg"], decision="allow")', codex_text)
        self.assertIn('prefix_rule(pattern=["uv", "run"], decision="allow")', codex_text)
        self.assertNotIn('prefix_rule(pattern=["gh", "pr", "merge"], decision="prompt")', codex_text)
        self.assertIn('prefix_rule(pattern=["npm", "publish"], decision="prompt")', codex_text)
        self.assertIn('prefix_rule(pattern=["git", "push", "--force"], decision="forbidden")', codex_text)

        # Gemini gained Claude's `pytest` and Codex's `uv run`, rewrote legacy `command(rg *)` to `command(rg)`,
        # kept trustedWorkspaces, and did not inject unknown keys like agentMode.
        gemini = json.loads(self.gemini_settings.read_text(encoding="utf-8"))
        self.assertEqual(gemini["trustedWorkspaces"], ["/Users/test/Projects"])
        self.assertNotIn("agentMode", gemini)
        self.assertIn("command(pytest)", gemini["permissions"]["allow"])
        self.assertIn("command(uv run)", gemini["permissions"]["allow"])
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


if __name__ == "__main__":
    unittest.main()
