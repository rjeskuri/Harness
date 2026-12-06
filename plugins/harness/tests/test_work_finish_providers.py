"""Main Codex finish and provider-bound subrole refusals (#659, #644)."""
import os
import shlex

from test_work_finish import FINISH_CMD, HOOKS, FinishFixture, setUpModule, tearDownModule


class FinishProviders(FinishFixture):
    def test_bound_claude_coder_cannot_launch_roles_or_dispatch(self):
        for command in ("command harness-work role start reviewer --ticket 12",
                        "env HARNESS_DRIVER=codex harness-work dispatch --only 12"):
            with self.subTest(command=command):
                self.assertEqual(self.claude_denials(command, cwd=self.wt), [])
                self.assertTrue(self.claude_denials(command, agent="harness:coder", cwd=self.wt))
        self.assertEqual(self.mutations(), [])

    def test_main_codex_can_finish_manual_land_and_bound_roles_cannot(self):
        self.live(labels=["manual-land"])
        before = self.origin_refs(), self.live_state(), self.git(self.wt, "status", "--porcelain")
        command = "sh -c " + shlex.quote(FINISH_CMD)
        for labels in (["manual-land"], []):
            self.hook_gh(labels)
            with self.subTest(provider="Claude", labels=labels):
                self.assertTrue(self.claude_denials(command, agent="harness:coder", cwd=self.wt))
            for role in ("coder", "reviewer"):
                with self.subTest(provider="Codex", role=role, labels=labels):
                    self.assertIsNotNone(self.codex_denial(command, role, cwd=self.wt))
            with self.subTest(provider="Gemini", labels=labels):
                # Exercise the shared guard with an adapted, bound identity. No Gemini hook is installed here.
                event = self.event(command, self.wt, agent_id="gemini-role-fixture", agent_type="harness:reviewer")
                self.assertIsNotNone(self.denial(self.run_hook(os.path.join(HOOKS, "land_owner.py"), event)))
            self.assertEqual(self.mutations(), [])
            self.assertEqual((self.origin_refs(), self.live_state(), self.git(self.wt, "status", "--porcelain")),
                             before)

        self.hook_gh(["manual-land"])
        self.assertIsNone(self.codex_denial(command, cwd=self.wt))
        self.conversation()
        self.result(self.finish(HARNESS_DRIVER="codex", CODEX_THREAD_ID="fixture-main-codex"), 9, "manual-land")
        self.assertEqual(len(self.readies()), 1)
        self.assertEqual(self.effects(), self.NOTHING)
        self.assertEqual(self.origin_refs(), before[0])
        self.assertTrue(os.path.isdir(self.wt))
