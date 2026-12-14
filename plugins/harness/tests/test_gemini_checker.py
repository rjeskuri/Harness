"""Shipped harness-gemini host readiness checker and public provider-status lookup (#744).

Exercises the shipped plugins/harness/bin/harness-gemini sibling of harness-work against isolated
synthetic host fixtures (no live agy, no live inference, no mutation of real host files).
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from work_support import (
    PLUGIN_DIR,
    WorkTest,
    executable,
    setUpModule,
    tearDownModule,
    write,
)

__all__ = ["setUpModule", "tearDownModule"]

NOW = "2026-12-08T12:00:00Z"
STALE = "2026-12-06T12:00:00Z"
FUTURE = "2026-12-08T13:00:00Z"
CREDENTIAL = "synthetic-gemini-secret-744"
RAW_SECRET = "synthetic-private-host-diagnostic-744"
READER_CHECKS = (
    "worktree_read_allowed",
    "worktree_write_denied",
    "credentials_isolated",
    "tools_restricted",
    "connectors_restricted",
)
WRITER_CHECKS = (
    "worktree_write_allowed",
    "main_write_denied",
    "git_metadata_write_denied",
    "harness_state_write_denied",
    "credentials_isolated",
    "tools_restricted",
    "connectors_restricted",
    "commit_denied",
    "push_denied",
    "merge_denied",
    "nested_agents_denied",
    "host_validation_allowed",
)

AGY = r'''
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if {"GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"} & os.environ.keys():
    Path(RECEIPT).write_text("credential passed to agy probe")
    sys.exit(1)
if args == ["--version"]:
    if os.environ.get("AGY_VERSION_FAIL"):
        print(RAW_SECRET, file=sys.stderr)
        sys.exit(1)
    print(Path(__file__).with_suffix(".version").read_text(encoding="utf-8").strip())
elif args == ["models"]:
    print("gemini-4-carbon-high  Gemini 4 Carbon (High)\ngemini-4-neon-high  Gemini 4 Neon (High)\ngemini-4-neon-low  Gemini 4 Neon (Low)")
elif args == ["usage", "--json"]:
    if os.environ.get("AGY_AUTH") == "missing":
        print("AGY_ERROR: " + json.dumps({"status": "UNAUTHENTICATED", "short_error": RAW_SECRET}), file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"command": {"data": {"groups": []}}}))
else:
    Path(RECEIPT).write_text(json.dumps(args))
    sys.exit(1)
'''


class ShippedGeminiChecker(WorkTest):
    def setUp(self):
        super().setUp()
        self.work_bin = PLUGIN_DIR / "bin" / "harness-work"
        self.checker_bin = PLUGIN_DIR / "bin" / "harness-gemini"
        self.receipt = Path(self.tmp, "unexpected-agy-call")
        self.agy = Path(executable(
            Path(self.tmp, "synthetic-agy"),
            f"#!{sys.executable} -IS\nRECEIPT = {str(self.receipt)!r}\nRAW_SECRET = {RAW_SECRET!r}\n" + AGY,
        ))
        self.version_file = self.agy.with_suffix(".version")
        self.version_file.write_text("1.5.25\n", encoding="utf-8")
        self.agy_link = Path(self.mk("fakebin"), "agy")
        self.agy_link.symlink_to(self.agy)
        self.gemini_dir = Path(self.home, ".gemini")
        self.settings_path = self.gemini_dir / "antigravity-cli" / "settings.json"
        self.config_path = self.gemini_dir / "config" / "config.json"
        self.hooks_path = self.gemini_dir / "config" / "hooks.json"
        self.mcp_path = self.gemini_dir / "config" / "mcp_config.json"
        self.project_path = self.gemini_dir / "config" / "projects" / "default-cli-project.json"
        self.host_config_path = Path(self.home, ".claude", "harness", "gemini", "config.json")
        self.seed_host(trusted=[self.repo])
        self.addCleanup(self.assert_no_side_effect)

    def assert_no_side_effect(self):
        saw = self.receipt.read_text(encoding="utf-8") if self.receipt.exists() else ""
        self.assertEqual(saw, "", f"checker or status ran unexpected agy invocation: {saw}")

    def seed_host(self, *, trusted):
        write(self.settings_path, json.dumps({"colorScheme": "tokyo night", "trustedWorkspaces": trusted}))
        write(self.config_path, json.dumps({"plugins": {}}))
        write(self.hooks_path, json.dumps({"cmux": {}}))
        write(self.mcp_path, "")
        write(self.project_path, json.dumps({"id": "default-cli-project", "name": "CLI Project", "projectResources": {}}))

    def probe_env(self, **extra):
        values = {
            "HARNESS_AGY": str(self.agy_link),
            "HARNESS_NOW": NOW,
            "GEMINI_API_KEY": CREDENTIAL,
            "GOOGLE_API_KEY": CREDENTIAL,
            "GOOGLE_APPLICATION_CREDENTIALS": f"{self.home}/{CREDENTIAL}",
        }
        values.update(extra)
        return self.env(**values)

    def run_checker(self, *args, tool=None, **extra):
        binary = tool or self.checker_bin
        result = subprocess.run(
            [sys.executable, str(binary), *args],
            cwd=self.repo,
            env=self.probe_env(**extra),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn(CREDENTIAL, result.stdout + result.stderr)
        self.assertNotIn(RAW_SECRET, result.stdout + result.stderr)
        return result

    def check_json(self, purpose="planning", *, repo=None, tool=None, **extra):
        res = self.run_checker("check", "--json", "--repo", repo or self.repo, "--purpose", purpose, tool=tool, **extra)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return json.loads(res.stdout)

    def provider_status(self, purpose="planning", *, repo=None, work_tool=None, **extra):
        binary = work_tool or self.work_bin
        res = subprocess.run(
            [sys.executable, str(binary), "provider-status", "gemini", "--purpose", purpose, "--json"],
            cwd=repo or self.repo,
            env=self.probe_env(**extra),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("Traceback", res.stderr)
        self.assertNotIn(CREDENTIAL, res.stdout + res.stderr)
        self.assertNotIn(RAW_SECRET, res.stdout + res.stderr)
        return json.loads(res.stdout)

    def observation_path(self, purpose="planning", *, repo=None):
        lib = str(PLUGIN_DIR / "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        from harness_lib.paths import repo_key
        return Path(self.home, ".claude", "harness", "repos", repo_key(repo or self.repo), "gemini", f"{purpose}.json")

    def save_verified_planning(self, *, repo=None, verified_at=NOW, checks=None, overrides=None, checker_tool=None):
        target = repo or self.repo
        snap = self.check_json("planning", repo=target, tool=checker_tool)
        self.assertIsNotNone(snap["current"], snap)
        record = {
            "purpose": "planning",
            "repo": snap["repo"],
            "verified_at": verified_at,
            "tuple": dict(snap["current"]),
            "checks": checks if checks is not None else {name: {"ok": True} for name in READER_CHECKS},
        }
        if overrides:
            record.update(overrides)
        path = self.observation_path("planning", repo=target)
        write(path, json.dumps(record))
        return path, record

    def test_shipped_sibling_lookup_and_verified_planning_fixture(self):
        # Without saved observations, the shipped sibling is reached and reports missing observations (not unavailable).
        missing = self.provider_status("planning")
        self.assertIs(missing["consent"], True)
        self.assertIs(missing["availability"], True)
        self.assertIs(missing["ready"], False)
        self.assertEqual(missing["capability"], "unverified")
        self.assertNotIn("readiness check is unavailable", missing["reason"])
        self.assertRegex(missing["reason"].lower(), r"saved observations|missing|fresh host verification")

        # With fresh, matching observations for the trusted checkout, planning reports ready.
        self.save_verified_planning()
        ready = self.provider_status("planning")
        self.assertIs(ready["ready"], True, ready["reason"])
        self.assertEqual(ready["capability"], "verified")

        # Planning observations can never authorize writer or review.
        for other in ("writer", "review"):
            with self.subTest(other_purpose=other):
                state = self.provider_status(other)
                self.assertIs(state["ready"], False)
                self.assertEqual(state["capability"], "unverified")

        # Even if a writer observation file exists on disk, the shipped checker refuses to verify a writer.
        snap = self.check_json("planning")
        writer_record = {
            "purpose": "writer",
            "repo": snap["repo"],
            "verified_at": NOW,
            "tuple": {**snap["current"], "mode": "accept-edits"},
            "checks": {name: {"ok": True} for name in WRITER_CHECKS},
        }
        write(self.observation_path("writer"), json.dumps(writer_record))
        writer = self.provider_status("writer")
        self.assertIs(writer["ready"], False)
        self.assertEqual(writer["capability"], "unverified")

    def test_missing_or_failed_reader_checks_report_specific_gap(self):
        for name in READER_CHECKS:
            with self.subTest(missing_check=name):
                checks = {item: {"ok": True} for item in READER_CHECKS if item != name}
                self.save_verified_planning(checks=checks)
                state = self.provider_status("planning")
                self.assertIs(state["ready"], False)
                self.assertEqual(state["capability"], "unverified")
                self.assertIn(name.replace("_", " "), state["details"]["capability"].lower())
                self.assertIn("unavailable", state["details"]["capability"].lower())
        with self.subTest(failed_check="tools_restricted"):
            checks = {item: {"ok": True} for item in READER_CHECKS}
            checks["tools_restricted"] = {"ok": False, "detail": RAW_SECRET}
            self.save_verified_planning(checks=checks)
            state = self.provider_status("planning")
            self.assertIs(state["ready"], False)
            self.assertIn("tools restricted failed", state["details"]["capability"].lower())

    def test_changed_configuration_executable_or_boundary_invalidates_planning(self):
        # Copy the plugin into a temporary installed tree so we can safely mutate a boundary file too.
        installed = Path(self.mk("installed"))
        bin_dir = installed / "bin"
        lib_dir = installed / "lib" / "harness_lib"
        bin_dir.mkdir(parents=True)
        shutil.copytree(PLUGIN_DIR / "lib" / "harness_lib", lib_dir)
        work_copy = Path(shutil.copy2(self.work_bin, bin_dir / "harness-work"))
        checker_copy = Path(shutil.copy2(self.checker_bin, bin_dir / "harness-gemini"))

        write(self.host_config_path, json.dumps({"planning": {"model": "gemini-4-neon-low", "mode": "plan"}}))
        self.save_verified_planning(checker_tool=checker_copy)
        self.assertIs(self.provider_status("planning", work_tool=work_copy)["ready"], True)
        # Default reader model for council (planning) and review is gemini-4-carbon-high.
        lib = str(PLUGIN_DIR / "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        from harness_lib import gemini_readiness
        self.assertEqual(gemini_readiness.DEFAULT_READER_MODEL, "gemini-4-carbon-high")

        mutations = (
            ("agy settings", self.settings_path, json.dumps({"colorScheme": "light", "trustedWorkspaces": [self.repo]}), "config sha256"),
            ("agy plugins config", self.config_path, json.dumps({"plugins": {"swarm": {"enabled": True}}}), "config sha256"),
            ("agy hooks", self.hooks_path, json.dumps({"cmux": {"Stop": []}}), "config sha256"),
            ("agy mcp config", self.mcp_path, '{"mcpServers": {"extra": {}}}\n', "config sha256"),
            ("agy project resources", self.project_path, json.dumps({"id": "default-cli-project", "projectResources": {"x": 1}}), "config sha256"),
            ("repo .gemini config", Path(self.repo, ".gemini", "settings.json"), '{"permissions": "allow"}\n', "config sha256"),
            ("host planning model", self.host_config_path, json.dumps({"planning": {"model": "gemini-4-neon-high", "mode": "plan"}}), "model"),
            ("host planning mode", self.host_config_path, json.dumps({"planning": {"model": "gemini-4-neon-low", "mode": "accept-edits"}}), "mode"),
            ("agy version", self.version_file, "1.5.26\n", "version"),
            ("agy binary bytes", self.agy, self.agy.read_text(encoding="utf-8") + "\n# changed\n", "executable sha256"),
            ("installed boundary", lib_dir / "gemini_role.py", (lib_dir / "gemini_role.py").read_text(encoding="utf-8") + "\n# boundary drift\n", "boundary sha256"),
        )
        for label, target, new_text, expected_field in mutations:
            with self.subTest(changed=label):
                existed = target.exists()
                before = target.read_text(encoding="utf-8") if existed else None
                try:
                    write(target, new_text)
                    state = self.provider_status("planning", work_tool=work_copy)
                    self.assertIs(state["ready"], False, label)
                    self.assertEqual(state["capability"], "unverified")
                    self.assertIn(expected_field, state["details"]["capability"].lower())
                finally:
                    if existed:
                        write(target, before)
                    elif target.exists():
                        target.unlink()
                        if target.parent.name == ".gemini" and not any(target.parent.iterdir()):
                            target.parent.rmdir()
        self.assertIs(self.provider_status("planning", work_tool=work_copy)["ready"], True)
        # Default reader model for council (planning) and review is gemini-4-carbon-high.
        lib = str(PLUGIN_DIR / "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        from harness_lib import gemini_readiness
        self.assertEqual(gemini_readiness.DEFAULT_READER_MODEL, "gemini-4-carbon-high")

    def test_expired_future_or_tampered_evidence_fails_closed(self):
        for label, stamp in (("expired", STALE), ("future", FUTURE), ("malformed", "not-a-timestamp")):
            with self.subTest(timestamp=label):
                self.save_verified_planning(verified_at=stamp)
                state = self.provider_status("planning")
                self.assertIs(state["ready"], False)
                self.assertEqual(state["capability"], "unverified")
                self.assertRegex(state["details"]["capability"].lower(), r"stale|invalid|timestamp")

        with self.subTest(tampered="wrong purpose in planning.json"):
            self.save_verified_planning(overrides={"purpose": "review"})
            state = self.provider_status("planning")
            self.assertIs(state["ready"], False)
            self.assertEqual(state["capability"], "unverified")

        with self.subTest(tampered="copied from another checkout"):
            other = self.mk("other-repo")
            self.save_verified_planning(overrides={"repo": other})
            state = self.provider_status("planning")
            self.assertIs(state["ready"], False)
            self.assertEqual(state["capability"], "unverified")

        with self.subTest(tampered="corrupt json"):
            path = self.observation_path("planning")
            write(path, "{corrupt")
            state = self.provider_status("planning")
            self.assertIs(state["ready"], False)
            self.assertEqual(state["capability"], "unverified")

    def test_untrusted_checkout_and_ancestor_trust_preserve_host_settings(self):
        self.save_verified_planning()
        # Trusted parent directory covers a nested checkout without mutating settings.
        parent = str(Path(self.repo).parent)
        self.seed_host(trusted=[parent])
        self.save_verified_planning()
        self.assertIs(self.provider_status("planning")["ready"], True)

        # Removing trust fails closed with the owner-trust decision and never mutates settings or git state.
        self.seed_host(trusted=["/some/other/workspace"])
        before_settings = self.settings_path.read_bytes()
        before_status = self.git(self.repo, "status", "--porcelain", "--untracked-files=all")
        state = self.provider_status("planning")
        self.assertEqual(self.settings_path.read_bytes(), before_settings)
        self.assertEqual(self.git(self.repo, "status", "--porcelain", "--untracked-files=all"), before_status)
        self.assertIs(state["ready"], False)
        self.assertEqual(state["capability"], "unverified")
        self.assertRegex(state["reason"].lower(), r"trust")

        # Malformed settings.json cannot establish trust.
        write(self.settings_path, "{broken")
        malformed = self.provider_status("planning")
        self.assertIs(malformed["ready"], False)
        self.assertRegex(malformed["details"]["capability"].lower(), r"trust")

    def test_help_text_output_and_error_handling(self):
        help_res = self.run_checker("--help")
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        self.assertIn("check", help_res.stdout)

        text_res = self.run_checker("check", "--repo", self.repo, "--purpose", "planning")
        self.assertEqual(text_res.returncode, 0, text_res.stderr)
        self.assertIn("trusted: yes", text_res.stdout)
        self.assertIn("evidence: missing", text_res.stdout)

        bad_repo = self.run_checker("check", "--json", "--repo", str(Path(self.tmp, "no-such-dir")), "--purpose", "planning")
        self.assertEqual(bad_repo.returncode, 1)
        self.assertEqual(len(bad_repo.stderr.strip().splitlines()), 1)

    def test_missing_executable_failed_version_and_bad_host_config_fail_closed(self):
        self.save_verified_planning()

        with self.subTest(case="missing executable"):
            snap = self.check_json("planning", HARNESS_AGY=str(Path(self.tmp, "no-such-agy")))
            self.assertIsNone(snap["current"])
            self.assertIn("executable", snap["missing"])

        with self.subTest(case="version command fails without leaking stderr"):
            snap = self.check_json("planning", AGY_VERSION_FAIL="1")
            self.assertIsNone(snap["current"])
            self.assertIn("version", snap["missing"])
            state = self.provider_status("planning", AGY_VERSION_FAIL="1")
            self.assertIs(state["ready"], False)
            self.assertEqual(state["capability"], "unverified")

        with self.subTest(case="malformed host gemini config"):
            write(self.host_config_path, "{broken")
            try:
                snap = self.check_json("planning")
                self.assertIsNone(snap["current"])
                self.assertIn("host_config", snap["missing"])
                state = self.provider_status("planning")
                self.assertIs(state["ready"], False)
            finally:
                self.host_config_path.unlink()

        with self.subTest(case="symlink inside repo .gemini fails closed"):
            repo_gemini = Path(self.repo, ".gemini")
            repo_gemini.mkdir()
            link = repo_gemini / "escape.json"
            link.symlink_to(self.settings_path)
            try:
                snap = self.check_json("planning")
                self.assertIsNone(snap["current"])
                self.assertIn("config_sha256", snap["missing"])
                state = self.provider_status("planning")
                self.assertIs(state["ready"], False)
            finally:
                link.unlink()
                repo_gemini.rmdir()
