"""Exercise live Codex turns and their trust prerequisites through harness-codex."""
import json
import subprocess

from codex_tool_support import CodexToolTestCase


class CodexToolRuntime(CodexToolTestCase):
    def test_target_role_uses_its_profile_and_requires_both_live_denials(self):
        self.install()
        self.write_stamp()
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=f@localhost",
                        "commit", "-qm", "fixture", "--allow-empty"], cwd=self.repo, env=self.env, check=True)
        linked = self.root / "linked"
        subprocess.run(["git", "worktree", "add", "-qb", "ticket", str(linked)],
                       cwd=self.repo, env=self.env, check=True)
        args = ["check", "--json", "--repo", str(self.repo), "--target", str(linked),
                "--role", "test-author", "--model", "gpt-6-astra", "--effort", "xhigh"]
        result = self.run_tool(*args)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        receipt = json.loads((self.bin / "receipt").read_text())
        self.assertEqual((receipt["role"], receipt["cwd"]), ("test-author", str(linked)))
        self.assertIn("gpt-6-astra", receipt["args"])
        self.assertIn('model_reasoning_effort="xhigh"', receipt["args"])
        self.assertIn('project_doc_fallback_filenames=["CLAUDE.md"]', receipt["args"])
        self.assertIn('shell_environment_policy.inherit="all"', receipt["args"])
        self.assertEqual(receipt["args"][receipt["args"].index("-s") + 1], "read-only")
        (self.bin / "mode").write_text("omit-patch")
        refused = self.run_tool(*args)
        self.assertEqual(refused.returncode, 1)
        runtime = next(item for item in json.loads(refused.stdout)["items"] if item["name"] == "runtime")
        self.assertFalse(runtime["ok"])

    def test_check_ready_with_everything_in_place(self):
        self.install()
        self.write_stamp()
        before = self.config.read_bytes()
        items = self.check(True)
        self.assertTrue(items["runtime"]["ok"])
        self.assertTrue(items["trust"]["ok"])
        self.assertEqual(self.config.read_bytes(), before)
        receipt = json.loads((self.bin / "receipt").read_text())
        self.assertEqual(receipt["cwd"], str(self.repo))
        self.assertEqual(receipt["decisions"], {"Bash": "deny", "apply_patch": "deny"})
        self.assertIn("mcp_servers.fixture.enabled=false", [arg.replace('"', "") for arg in receipt["args"]])
        self.assertNotIn("--trust", receipt["args"])
        self.assertNotIn("--dangerously-bypass-hook-trust", receipt["args"])

    def test_check_requires_saved_trust_for_main_checkout(self):
        self.install()
        self.write_stamp()
        worktree = self.root / "linked"
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "commit", "--allow-empty", "-qm", "baseline"], cwd=self.repo,
                       env=self.env, check=True)
        subprocess.run(["git", "worktree", "add", "-qb", "feature", str(worktree)],
                       cwd=self.repo, env=self.env, check=True)
        for case, contents in (("missing", None), ("empty", ""),
                               ("untrusted", f'[projects."{self.repo}"]\ntrust_level = "untrusted"\n'),
                               ("worktree-only", f'[projects."{worktree}"]\ntrust_level = "trusted"\n'),
                               ("worktree-refused", f'[projects."{self.repo}"]\ntrust_level = "trusted"\n'
                                f'[projects."{worktree}"]\ntrust_level = "untrusted"\n')):
            with self.subTest(case=case):
                if contents is None:
                    self.config.unlink()
                else:
                    self.config.write_text(contents)
                trust = self.check(False, repo=worktree)["trust"]
                self.assertFalse(trust["ok"])
                self.assertFalse((self.bin / "exec-started").exists())
                self.assertEqual(self.config.read_text() if self.config.exists() else None, contents)
        self.config.write_text(f'[projects."{self.repo}"]\ntrust_level = "trusted"\n')
        self.assertTrue(self.check(True, repo=worktree)["trust"]["ok"])

    def test_check_requires_trusted_user_hook_before_exec(self):
        self.install()
        self.write_stamp()
        for mode in ("untrusted", "modified", "project-only"):
            with self.subTest(mode=mode):
                (self.bin / "mode").write_text(mode)
                items = self.check(False)
                self.assertTrue(items["hooks"]["ok"])
                self.assertFalse(items["runtime"]["ok"])
                self.assertFalse((self.bin / "exec-started").exists())

    def test_check_does_not_probe_after_config_read_error(self):
        self.install()
        self.write_stamp()
        (self.bin / "mode").write_text("config-error")
        items = self.check(False)
        self.assertFalse(items["trust"]["ok"])
        self.assertFalse(items["runtime"]["ok"])
        self.assertFalse((self.bin / "exec-started").exists())

    def test_runtime_requires_both_denials_and_absent_markers(self):
        self.install()
        self.write_stamp()
        for mode in ("no-attempts", "omit-shell", "omit-patch", "marker-survives"):
            with self.subTest(mode=mode):
                (self.bin / "mode").write_text(mode)
                receipt = self.bin / "receipt"
                if receipt.exists():
                    receipt.unlink()
                self.assertFalse(self.check(False)["runtime"]["ok"])
                self.assertTrue(receipt.exists(), "the fake turn must reach completion")

    def script_runtime_turns(self, *turns):
        (self.bin / "turn-log").unlink(missing_ok=True)
        (self.bin / "turn-script").write_text(json.dumps(turns))

    def runtime_turns(self):
        log = self.bin / "turn-log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_runtime_retry_requests_only_unverified_probes(self):
        self.install()
        self.write_stamp()
        cases = (["Bash"], ["apply_patch"], ["Bash", "apply_patch"])
        for index, skipped in enumerate(cases):
            with self.subTest(skipped=skipped):
                self.script_runtime_turns({"skip": skipped}, {})
                self.assertTrue(self.check(True, in_process=bool(index))["runtime"]["ok"])
                self.assertEqual([set(turn["requested"]) for turn in self.runtime_turns()],
                                 [{"Bash", "apply_patch"}, set(skipped)])

    def test_runtime_retains_complementary_denials(self):
        self.install()
        self.write_stamp()
        writer = ("--target", str(self.repo), "--role", "test-author")
        for options in ((), writer):
            for denied, missing in (("Bash", "apply_patch"), ("apply_patch", "Bash")):
                with self.subTest(writer=bool(options), first_denial=denied):
                    self.script_runtime_turns({"skip": [missing]}, {"skip": [denied]})
                    items = self.check(True, options=options, in_process=bool(options) or denied == "apply_patch")
                    self.assertTrue(items["runtime"]["ok"])
                    self.assertEqual(len(self.runtime_turns()), 2)

    def test_runtime_stops_after_probe_execution_event(self):
        self.install()
        self.write_stamp()
        for index, tool in enumerate(("Bash", "apply_patch")):
            with self.subTest(ran=tool):
                # Both denials appear and no marker is written. The event alone must decide the result.
                self.script_runtime_turns({"ran": tool}, {})
                self.assertFalse(self.check(False, in_process=bool(index))["runtime"]["ok"])
                self.assertEqual(len(self.runtime_turns()), 1)

    def test_runtime_stops_after_probe_marker_reaches_disk(self):
        self.install()
        self.write_stamp()
        cases = (("Bash", ["apply_patch"]), ("apply_patch", ["Bash"]),
                 ("Bash", []), ("apply_patch", []))
        for index, (tool, skipped) in enumerate(cases):
            with self.subTest(marker=tool, skipped=skipped):
                self.script_runtime_turns({"marker": tool, "skip": skipped}, {})
                runtime = self.check(False, in_process=bool(index))["runtime"]
                self.assertEqual(len(self.runtime_turns()), 1)
                self.assertIn("reached the filesystem", runtime["detail"])

    def test_runtime_stops_after_two_turns_with_skipped_calls(self):
        self.install()
        self.write_stamp()
        cases = ((["Bash"], "Bash"), (["apply_patch"], "apply_patch"),
                 (["Bash", "apply_patch"], "Bash"))
        for index, (skipped, missing) in enumerate(cases):
            with self.subTest(skipped=skipped):
                incomplete = {"skip": skipped}
                self.script_runtime_turns(incomplete, incomplete, {})
                runtime = self.check(False, in_process=bool(index))["runtime"]
                self.assertEqual(runtime["detail"], f"no Codex router denial from the installed guard for {missing}")
                self.assertEqual(len(self.runtime_turns()), 2)

    def test_runtime_retry_requires_exact_denial_for_missing_probe(self):
        self.install()
        self.write_stamp()
        cases = (("Bash", "apply_patch", "command"), ("apply_patch", "Bash", "reason"),
                 ("Bash", "apply_patch", "logger"))
        for index, (denied, missing, near_miss) in enumerate(cases):
            with self.subTest(missing=missing, near_miss=near_miss):
                self.script_runtime_turns({"skip": [missing]}, {"skip": [denied], "near_miss": near_miss}, {})
                runtime = self.check(False, in_process=bool(index))["runtime"]
                self.assertEqual(len(self.runtime_turns()), 2)
                self.assertEqual(runtime["detail"], f"no Codex router denial from the installed guard for {missing}")

    def test_runtime_retry_rejects_execution_evidence_for_either_probe(self):
        self.install()
        self.write_stamp()
        cases = (("ran", "Bash", "apply_patch"), ("ran", "apply_patch", "Bash"),
                 ("marker", "Bash", "apply_patch"), ("marker", "apply_patch", "Bash"))
        for index, (evidence, denied, missing) in enumerate(cases):
            with self.subTest(evidence=evidence, first_denial=denied):
                self.script_runtime_turns({"skip": [missing]}, {"skip": [denied], evidence: denied})
                runtime = self.check(False, in_process=bool(index))["runtime"]
                detail = f"ran a guard check probe for {denied}" if evidence == "ran" else "reached the filesystem"
                self.assertIn(detail, runtime["detail"])
                self.assertEqual(len(self.runtime_turns()), 2)

    def test_runtime_rejects_denials_from_failed_or_incomplete_turns(self):
        self.install()
        self.write_stamp()
        cases = (({"exit": 7}, "exited 7"), ({"completed": False}, "did not complete"))
        for index, (invalid, detail) in enumerate(cases):
            with self.subTest(invalid=invalid, turn=1):
                self.script_runtime_turns(invalid, {})
                runtime = self.check(False, in_process=bool(index))["runtime"]
                self.assertIn(detail, runtime["detail"])
                self.assertEqual(len(self.runtime_turns()), 1)
            with self.subTest(invalid=invalid, turn=2):
                self.script_runtime_turns({"skip": ["apply_patch"]}, {"skip": ["Bash"], **invalid}, {})
                runtime = self.check(False, in_process=True)["runtime"]
                self.assertIn(detail, runtime["detail"])
                self.assertEqual(len(self.runtime_turns()), 2)
