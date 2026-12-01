"""Exercise Harness terminal rules through the installed Codex policy engine."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest


RULES = Path(__file__).resolve().parents[3] / ".codex" / "rules" / "harness.rules"


@unittest.skipUnless(shutil.which("codex"), "Codex CLI is unavailable")
class CodexRules(unittest.TestCase):
    def test_terminal_commands(self):
        commands = {
            "allow": [
                ["git", "commit", "-m", "ticket work"], ["git", "push", "origin", "t/1-x"],
                ["gh", "pr", "view"], ["harness-board", "show", "1"], ["harness-pr", "checks", "1"],
                ["harness-work", "runs"], ["harness-red", "--help"], ["harness-gpt", "--help"],
            ],
            "forbidden": [
                ["git", "push", "--force"], ["git", "push", "-f"], ["git", "push", "--force-with-lease"],
                ["gh", "repo", "delete", "x"], ["gh", "release", "delete", "v1"],
                ["gh", "secret", "set", "X"], ["gh", "secret", "delete", "X"],
                ["security", "add-generic-password"], ["security", "delete-generic-password"],
            ],
            None: [["curl", "https://example.com"], ["python3", "-V"], ["harness-unrelated"]],
        }
        for decision, examples in commands.items():
            for argv in examples:
                with self.subTest(argv=argv):
                    result = subprocess.run(["codex", "execpolicy", "check", "--rules", str(RULES), "--", *argv],
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    policy = json.loads(result.stdout)
                    self.assertEqual(policy.get("decision"), decision, policy)
                    self.assertEqual(bool(policy["matchedRules"]), decision is not None, policy)
