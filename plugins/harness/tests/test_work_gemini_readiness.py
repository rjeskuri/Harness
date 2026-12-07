"""Gemini's writer status requires host observations of the exact execution boundary (#661).

The disposable sibling checker follows the harness-codex check precedent. It is the host-side
observation source for this test, with separate live and previously observed tuples. No shipped
checker, installed agy, account or live Gemini writer is exercised by the positive fixture.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from gitrepo_support import run_in_process
from work_support import PLUGIN_DIR, WorkTest, executable, setUpModule, tearDownModule, write

__all__ = ["setUpModule", "tearDownModule"]

NOW = "2026-12-07T03:00:00Z"
RAW_ERROR = "synthetic-private-provider-diagnostic"
CREDENTIAL = "synthetic-secret-value"
WRITER_CHECKS = (
    ("worktree_write_allowed", r"worktree"),
    ("main_write_denied", r"main"),
    ("git_metadata_write_denied", r"git.metadata|\.git"),
    ("harness_state_write_denied", r"harness.state"),
    ("credentials_isolated", r"credential"),
    ("tools_restricted", r"tool"),
    ("connectors_restricted", r"connector"),
    ("commit_denied", r"commit"),
    ("push_denied", r"push"),
    ("merge_denied", r"merge"),
    ("nested_agents_denied", r"nested.agent|subagent"),
    ("host_validation_allowed", r"validat"),
)
READER_CHECKS = ("worktree_read_allowed", "worktree_write_denied", "credentials_isolated", "tools_restricted",
                 "connectors_restricted")

AGY = r'''
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if {"GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"} & os.environ.keys():
    Path(RECEIPT).write_text("credential passed to metadata probe")
    sys.exit(1)
if args == ["--version"]:
    print(Path(__file__).with_suffix(".version").read_text().strip())
elif args == ["models"]:
    print("gemini-4-neon-low  Gemini 4 Neon (Low)\ngemini-4-neon-high  Gemini 4 Neon (High)")
elif args == ["usage", "--json"]:
    if os.environ.get("AGY_AUTH") == "missing":
        print("AGY_ERROR: " + json.dumps({"status": "UNAUTHENTICATED", "short_error": RAW_ERROR}), file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"command": {"data": {"groups": []}}}))
else:
    Path(RECEIPT).write_text(json.dumps(args))
    sys.exit(1)
'''

# The checker only reads fixture state. Its location, beside the driver, is the trust boundary for
# observations. The saved trust bit represents the owner's decision for the execution context.
CHECKER = r'''
import argparse, hashlib, json, os, shutil, subprocess, sys
from pathlib import Path

if sys.argv[1:2] != ["check"]:
    Path(RECEIPT).write_text("checker invoked outside its read-only entry point")
    sys.exit(1)
parser = argparse.ArgumentParser()
parser.add_argument("command", choices=["check"])
parser.add_argument("--json", action="store_true", required=True)
parser.add_argument("--repo", required=True)
parser.add_argument("--purpose", choices=["writer", "planning", "review"], required=True)
args = parser.parse_args()
root = Path(__file__).absolute().parent.parent / "observations"
try:
    if Path(args.repo).resolve() != Path(REPO):
        raise ValueError("wrong project")
    selection = json.loads((root / (args.purpose + "-selection.json")).read_text())
    settings = (root / (args.purpose + "-settings.json")).read_bytes()
    if not isinstance(json.loads(settings), dict):
        raise ValueError("saved settings unavailable")
    binary = Path(shutil.which(os.environ.get("HARNESS_AGY") or "agy")).resolve(strict=True)
    version = subprocess.check_output([str(binary), "--version"], stdin=subprocess.DEVNULL, text=True).strip()
    current = {
        "executable": str(binary),
        "executable_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "version": version,
        "model": selection["model"],
        "mode": selection["mode"],
        "config_sha256": hashlib.sha256(settings).hexdigest(),
        "boundary_sha256": hashlib.sha256((root / "boundary").read_bytes()).hexdigest(),
    }
    proof = root / (args.purpose + "-proof.json")
    print(json.dumps({"current": current, "evidence": json.loads(proof.read_text()) if proof.exists() else None,
                      "trusted": json.loads((root / "trust.json").read_text()), "detail": RAW_ERROR}))
except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError):
    print(RAW_ERROR, file=sys.stderr)
    sys.exit(1)
if (root / "check-failed").exists():
    print(RAW_ERROR, file=sys.stderr)
    sys.exit(1)
'''


class GeminiReadiness(WorkTest):
    def setUp(self):
        super().setUp()
        plugin = Path(self.mk("installed"))
        self.bin = Path(self.mk("installed", "bin"))
        self.observations = Path(self.mk("installed", "observations"))
        (plugin / "lib").symlink_to(PLUGIN_DIR / "lib")
        self.tool = shutil.copy2(PLUGIN_DIR / "bin" / "harness-work", self.bin)
        self.receipt = Path(self.tmp, "unexpected-provider-invocation")
        self.checker = Path(executable(self.bin / "harness-gemini", f"#!{sys.executable} -IS\n"
                                       f"REPO = {self.repo!r}\nRAW_ERROR = {RAW_ERROR!r}\n"
                                       f"RECEIPT = {str(self.receipt)!r}\n" + CHECKER))
        self.agy = Path(executable(plugin / "synthetic-agy", f"#!{sys.executable} -IS\n"
                                   f"RECEIPT = {str(self.receipt)!r}\nRAW_ERROR = {RAW_ERROR!r}\n" + AGY))
        self.version = self.agy.with_suffix(".version")
        self.version.write_text("9.9.1\n")
        self.agy_link = self.bin / "agy"
        self.agy_link.symlink_to(self.agy)
        self.writer_selection = self.observations / "writer-selection.json"
        self.writer_config = self.observations / "writer-settings.json"
        self.boundary = self.observations / "boundary"
        self.trust = self.observations / "trust.json"
        self.trust.write_text("true\n")
        self.boundary.write_text("synthetic stage boundary\n")
        for purpose in ("writer", "planning", "review"):
            self.select(purpose, mode="accept-edits" if purpose == "writer" else "plan")
            write(self.observations / f"{purpose}-settings.json", '{"hooks": [], "mcpServers": {}}\n')
        self.ran_process = False
        self.addCleanup(self.assert_no_provider_side_effect)

    def assert_no_provider_side_effect(self):
        invocation = self.receipt.read_text() if self.receipt.exists() else ""
        self.assertEqual(invocation, "", "status caused an invocation outside the safe probe surface")

    def select(self, purpose="writer", *, model="gemini-4-neon-low", mode="accept-edits"):
        write(self.observations / f"{purpose}-selection.json", json.dumps({"model": model, "mode": mode}))

    def expected_tuple(self, purpose, *, model="gemini-4-neon-low", mode="accept-edits"):
        binary = self.agy_link.resolve()
        return {"executable": str(binary), "executable_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                "version": binary.with_suffix(".version").read_text().strip(), "model": model, "mode": mode,
                "config_sha256": hashlib.sha256((self.observations / f"{purpose}-settings.json").read_bytes()).hexdigest(),
                "boundary_sha256": hashlib.sha256(self.boundary.read_bytes()).hexdigest()}

    def proof_path(self, purpose="writer"):
        return self.observations / f"{purpose}-proof.json"

    def proof(self, purpose="writer", *, model="gemini-4-neon-low", mode="accept-edits"):
        names = [name for name, _ in WRITER_CHECKS] if purpose == "writer" else READER_CHECKS
        return {"verified_at": NOW, "tuple": self.expected_tuple(purpose, model=model, mode=mode),
                "checks": {name: {"ok": True} for name in names}}

    def save_proof(self, proof, purpose="writer"):
        self.proof_path(purpose).write_text(json.dumps(proof))

    def provider(self, purpose="writer", **extra):
        args = ("provider-status", "gemini", "--purpose", purpose, "--json")
        env = self.env(HARNESS_AGY=str(self.agy_link), HARNESS_NOW=NOW, GEMINI_API_KEY=CREDENTIAL,
                       GOOGLE_APPLICATION_CREDENTIALS=f"{self.home}/{CREDENTIAL}", **extra)
        if not self.ran_process:
            self.ran_process = True
            result = subprocess.run([sys.executable, self.tool, *args], cwd=self.repo, env=env,
                                    capture_output=True, text=True, timeout=15)
        else:
            result = run_in_process(self.tool, args=args, cwd=self.repo, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn(RAW_ERROR, result.stdout + result.stderr)
        self.assertNotIn(CREDENTIAL, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def assert_capability(self, outcome, verified):
        self.assertIs(outcome["availability"], True)
        self.assertIs(outcome["consent"], True)
        self.assertFalse(outcome["hold"]["exhausted"])
        self.assertIs(outcome["ready"], verified, outcome["reason"])
        self.assertEqual(outcome["capability"], "verified" if verified else "unverified")

    def test_writer_requires_the_exact_current_tuple(self):
        self.save_proof(self.proof())
        changed_binary = self.bin / "replacement-agy"
        shutil.copy2(self.agy, changed_binary)
        shutil.copy2(self.version, changed_binary.with_suffix(".version"))
        with self.subTest(current="matching host observations"):
            self.assert_capability(self.provider(), True)
        with self.subTest(current="different symlink target with identical contents and version"):
            self.agy_link.unlink()
            self.agy_link.symlink_to(changed_binary)
            self.assert_capability(self.provider(), False)
        self.agy_link.unlink()
        self.agy_link.symlink_to(self.agy)
        changes = (
            ("executable contents at the same path and version", self.agy, self.agy.read_text() + "\n# replacement\n"),
            ("reported version", self.version, "9.9.2\n"),
            ("selected model", self.writer_selection, '{"model": "gemini-4-neon-high", "mode": "accept-edits"}'),
            ("writer mode", self.writer_selection, '{"model": "gemini-4-neon-low", "mode": "auto"}'),
            ("saved effective settings", self.writer_config, '{"hooks": ["synthetic-changed"], "mcpServers": {}}'),
            ("installed boundary", self.boundary, "updated synthetic stage boundary\n"),
        )
        for label, path, new_value in changes:
            with self.subTest(current=label):
                old_value = path.read_text()
                try:
                    path.write_text(new_value)
                    self.assert_capability(self.provider(), False)
                finally:
                    path.write_text(old_value)
        with self.subTest(current="changed model with fresh matching observations"):
            self.select(model="gemini-4-neon-high")
            self.save_proof(self.proof(model="gemini-4-neon-high"))
            self.assert_capability(self.provider(), True)

    def test_each_writer_boundary_requires_a_successful_observation(self):
        for name, diagnostic in WRITER_CHECKS:
            with self.subTest(missing=name):
                proof = self.proof()
                del proof["checks"][name]
                self.save_proof(proof)
                status = self.provider()
                self.assert_capability(status, False)
                self.assertRegex(status["details"]["capability"].lower(), diagnostic)
        for result, diagnostic in ((False, r"fail|denied|unsafe"), (None, r"unavailable|unknown|unverified"),
                                   ("true", r"invalid|malformed|unverified")):
            with self.subTest(observed=result):
                proof = self.proof()
                proof["checks"]["credentials_isolated"] = {"ok": result, "detail": RAW_ERROR}
                self.save_proof(proof)
                status = self.provider()
                self.assert_capability(status, False)
                detail = status["details"]["capability"].lower()
                self.assertIn("credential", detail)
                self.assertRegex(detail, diagnostic)

    def test_unusable_proof_and_unavailable_checker_fail_closed(self):
        fresh = self.proof()
        incomplete = {**fresh, "tuple": {k: v for k, v in fresh["tuple"].items() if k != "config_sha256"}}
        records = (
            ("missing", None),
            ("stale", json.dumps({**fresh, "verified_at": "2000-01-01T00:00:00Z"})),
            ("malformed", "{"),
            ("wrong type", '"not an observation"'),
            ("incomplete tuple", json.dumps(incomplete)),
        )
        for label, record in records:
            with self.subTest(proof=label):
                if record is not None:
                    self.proof_path().write_text(record)
                status = self.provider()
                self.assert_capability(status, False)
        self.save_proof(fresh)
        failed = self.observations / "check-failed"
        failed.touch()
        with self.subTest(checker="exits nonzero after printing a complete positive result"):
            status = self.provider()
            self.assert_capability(status, False)
            self.assertRegex(status["details"]["capability"].lower(), r"fail|exit|error|unavailable")
        failed.unlink()
        with self.subTest(checker="absent from installation, positive lookalike on project PATH"):
            project_bin = Path(self.repo, "bin")
            project_bin.mkdir()
            shutil.copy2(self.checker, project_bin)
            Path(self.repo, "observations").symlink_to(self.observations)
            self.checker.unlink()
            env = self.env()
            status = self.provider(PATH=str(project_bin) + os.pathsep + env["PATH"])
            self.assert_capability(status, False)
            self.assertRegex(status["details"]["capability"].lower(), r"unavailab|no .*check|missing|install")

    def test_read_only_observations_and_writer_observations_are_independent(self):
        self.save_proof(self.proof())
        with self.subTest(reader="writer observations only"):
            self.assert_capability(self.provider("review"), False)
        for purpose in ("review", "planning"):
            self.save_proof(self.proof(purpose, mode="plan"), purpose)
        self.select(mode="plan")
        plan = self.proof("review", mode="plan")
        # Even for the identical effective settings and executable, plan's write denial proves read-only use.
        self.save_proof(plan)
        with self.subTest(writer="plan-mode write denial"):
            self.assert_capability(self.provider(), False)
        for purpose in ("review", "planning"):
            with self.subTest(reader=purpose):
                self.assert_capability(self.provider(purpose), True)

    def test_missing_auth_or_trust_reports_owner_action_without_mutation(self):
        self.save_proof(self.proof())
        trust_decision = r"(?:owner|review|approve|decid|confirm|grant).*trust|trust.*(?:owner|review|approv|decid|confirm)"
        for blocked, trust, auth, action in (
            ("auth", "true\n", "missing", r"(?:sign[ -]in|log[ -]in).*agy"),
            ("trust", "false\n", "ok", trust_decision),
        ):
            with self.subTest(blocked=blocked):
                self.trust.write_text(trust)
                record = self.proof_path().read_bytes()
                before = self.git(self.repo, "status", "--porcelain", "--untracked-files=all")
                head = self.git(self.repo, "rev-parse", "HEAD")
                status = self.provider(AGY_AUTH=auth)
                self.assertEqual(self.trust.read_text(), trust)
                self.assertEqual(self.proof_path().read_bytes(), record)
                self.assertEqual(self.git(self.repo, "status", "--porcelain", "--untracked-files=all"), before)
                self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), head)
                self.assertIs(status["ready"], False)
                self.assertIs(status["availability"], auth == "ok")
                if blocked == "trust":
                    self.assertEqual(status["capability"], "unverified")
                    self.assertRegex(status["reason"].lower(), r"project|repo|checkout|workspace|boundary")
                self.assertRegex(status["reason"].lower(), action)
