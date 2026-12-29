"""Codex-only landing, permission and probe judgments through the installed adapter."""
import json
import subprocess

from codex_support import CodexTestCase
from guards_support import HOOKS
from land_support import add_origin, gh_env, setUpModule, tearDownModule, write_scenario
import test_land_owner as owner


class CodexPretoolRules(CodexTestCase):
    def setUp(self):
        super().setUp()
        add_origin(self.repo, self.env)
        self.env.update(gh_env(write_scenario(self.tmp / "gh.json", owner.gh_answers())))

    def shell(self, command, **kwargs):
        return self.judge(command, tool="Bash", cwd=self.ticket, **kwargs)

    def test_backup_ask_becomes_deny(self):
        self.env["HARNESS_BACKUP_CAP_MB"] = "0"
        self.record_red()
        self.write(self.ticket / "notes/draft", "draft")
        reason = self.shell("rm -r notes")
        self.denied(reason, "backup_gate")
        self.assertIn("cannot ask", reason.lower())
        self.assertIn("HARNESS_BACKUP_CAP_MB", reason)

    def test_backup_allow_keeps_snapshot(self):
        self.record_red()
        self.write(self.ticket / "draft", "draft")
        self.assertIsNone(self.shell("rm draft"))
        result = subprocess.run([str(HOOKS.parent / "bin/harness-work"), "backup", "list", "--json"],
                                cwd=self.ticket, env=self.env, capture_output=True, text=True, check=True)
        self.assertEqual(len(json.loads(result.stdout)), 1)

    def test_manual_land_denied_from_codex(self):
        """Of three pull requests with a green check and a review, the two that are `manual-land` are denied."""
        for pr in (57, 312, 58):
            transcript = owner.write_transcript(self.tmp / f"{pr}.jsonl", owner.owner_landing(pr), self.repo)
            for cmd in (f"harness-pr land {pr}", f"gh api repos/o/proj/pulls/{pr}/merge -X PUT",
                        f"gh pr merge {pr}"):
                with self.subTest(pr=pr, cmd=cmd):
                    reason = self.shell(cmd, transcript=transcript)
                    if pr == 58:
                        self.assertIsNone(reason)
                    else:
                        self.denied(reason, "land_owner")

    def test_role_cannot_merge_pr(self):
        self.assertTrue(self.shell("git status && gh pr merge 58", role="coder"))
        self.assertIsNone(self.shell('echo "gh pr merge 58"', role="coder"))

    def test_every_snippet_ask_rule_is_denied(self):
        snippet = HOOKS.parents[2] / "user/settings.snippet.json"
        for rule in json.loads(snippet.read_text())["permissions"]["ask"]:
            with self.subTest(rule=rule):
                self.assertRegex(rule, r"^Bash\(.+ \*\)$")
                self.assertTrue(self.shell(rule[5:-2] + "58"))

    def test_probe_denied_check_passes(self):
        self.denied(self.shell("harness-codex probe"), "guard hooks are active")
        self.assertIsNone(self.shell("harness-codex check"))
