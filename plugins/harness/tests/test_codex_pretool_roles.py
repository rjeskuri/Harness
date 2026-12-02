"""Codex process roles and configuration are bound outside the guarded session."""
import shlex

from codex_support import CodexTestCase, add, patch
from guards_support import setUpModule, tearDownModule


class CodexPretoolRoles(CodexTestCase):
    def shell(self, command, role=None):
        return self.judge(command, tool="Bash", cwd=self.ticket, role=role)

    def test_spawn_agent_denied(self):
        for role in (None, "coder"):
            with self.subTest(role=role):
                self.assertTrue(self.judge("delegate", tool="collaborationspawn_agent", role=role))

    def test_role_cannot_launch_agents_or_roles(self):
        for cmd in ("codex exec 'review'", "claude -p review", "harness-work role start coder",
                    "harness-work dispatch --after 12", "git status && harness-work dispatch"):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.shell(cmd, role="coder"))

    def test_main_session_keeps_role_and_dispatch(self):
        for cmd in ("harness-work role start coder", "harness-work dispatch --after 12"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.shell(cmd))

    def test_raw_codex_launch_denied_everywhere(self):
        for role in (None, "coder"):
            for args in ("exec 'review'", "--help exec", "login status --extra"):
                with self.subTest(role=role, args=args):
                    self.assertTrue(self.shell("codex " + args, role))
        for args in ("--version", "--help", "login status"):
            with self.subTest(args=args):
                self.assertIsNone(self.shell("codex " + args))

    def test_codex_config_writes_denied(self):
        config = self.tmp / "codex home"
        self.env["CODEX_HOME"] = str(config)
        skill = self.home / ".agents/skills/harness-work"
        self.write(skill / ".harness-generated", "fixture")
        for path in (config / "config.toml", config / "hooks.json", config / "requirements.toml",
                     skill / "SKILL.md", skill / ".harness-generated", "/etc/codex/requirements.toml"):
            with self.subTest(path=path):
                self.assertTrue(self.judge(patch(f"*** Update File: {path}", "@@", "-old", "+new"), cwd=self.ticket))
        for cmd in ('echo x > "$CODEX_HOME/hooks.json"', 'cp f ~/.agents/skills/harness-work/SKILL.md',
                    "touch /etc/codex/config.toml"):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.shell(cmd))
        del self.env["CODEX_HOME"]
        self.assertTrue(self.shell("touch ~/.codex/hooks.json"))

    def test_config_reads_pass(self):
        config = self.tmp / "codex"
        self.env["CODEX_HOME"] = str(config)
        self.assertIsNone(self.shell('cat "$CODEX_HOME/config.toml"'))
        self.assertIsNone(self.shell("echo " + shlex.quote("codex exec agent")))
        self.assertIsNone(self.judge(patch(add(self.home / ".agents/skills/personal/SKILL.md")), cwd=self.ticket))
