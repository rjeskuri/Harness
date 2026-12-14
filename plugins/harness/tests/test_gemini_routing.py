"""Gemini model/escalation routing and stage_preview readiness wiring (#752)."""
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

PROVIDER_FAKE = r'''
import json, os, sys
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
out = set(os.environ.get("FAKE_PROVIDERS_OUT", "").split(","))
if args == ["--version"]:
    print("1.5.25")
    sys.exit(0)
if name == "claude" and args == ["auth", "status", "--json"]:
    print(json.dumps({"loggedIn": "claude" not in out, "authMethod": "claude.ai"}))
    sys.exit(0)
if name == "codex" and args == ["login", "status"]:
    print("Not logged in" if "codex" in out else "Logged in using ChatGPT", file=sys.stderr)
    sys.exit(1 if "codex" in out else 0)
if name == "agy" and args == ["usage", "--json"]:
    if "agy" in out:
        print('AGY_ERROR: {"status":"UNAUTHENTICATED","short_error":"Sign in"}', file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"command": {"data": {"groups": []}}}))
    sys.exit(0)
sys.exit(1)
'''

CHECKER = r'''
import argparse, hashlib, json, os, shutil, sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("cmd", choices=["check"])
parser.add_argument("--json", action="store_true", required=True)
parser.add_argument("--repo", required=True)
parser.add_argument("--purpose", choices=["planning", "review", "writer"], required=True)
args = parser.parse_args()
state = json.loads(Path(STATE).read_text(encoding="utf-8"))
binary = Path(shutil.which(os.environ.get("HARNESS_AGY") or "agy")).resolve(strict=True)
digest = hashlib.sha256(binary.read_bytes()).hexdigest()
current = {
    "executable": str(binary),
    "executable_sha256": digest,
    "version": "1.5.25",
    "model": "gemini-4-neon-xhigh" if args.purpose != "writer" else "gemini-4-neon-high",
    "mode": "plan" if args.purpose != "writer" else "accept-edits",
    "config_sha256": "a" * 64,
    "boundary_sha256": "b" * 64,
}
verified = args.purpose in state.get("verified", [])
checks = state["writer_checks"] if args.purpose == "writer" else state["reader_checks"]
evidence = {"verified_at": NOW, "tuple": current, "checks": {c: {"ok": True} for c in checks}} if verified else None
print(json.dumps({"trusted": True, "current": current, "evidence": evidence}))
'''


class GeminiRoutingTest(WorkTest):
    def setUp(self):
        super().setUp()
        self.installed = Path(self.mk("installed"))
        self.inst_bin = self.installed / "bin"
        self.inst_bin.mkdir()
        (self.installed / "lib").symlink_to(PLUGIN_DIR / "lib")
        self.work_bin = Path(shutil.copy2(PLUGIN_DIR / "bin" / "harness-work", self.inst_bin / "harness-work"))
        self.board_bin = Path(shutil.copy2(PLUGIN_DIR / "bin" / "harness-board", self.inst_bin / "harness-board"))
        self.state_path = Path(self.tmp, "checker-state.json")
        self.set_verified()
        executable(
            self.inst_bin / "harness-gemini",
            f"#!{sys.executable} -IS\nSTATE = {str(self.state_path)!r}\nNOW = {NOW!r}\n" + CHECKER,
        )
        pdir = Path(self.mk("providers"))
        self.providers = {
            name: executable(pdir / name, f"#!{sys.executable} -IS\n" + PROVIDER_FAKE)
            for name in ("claude", "codex", "agy")
        }

    def set_verified(self, *purposes):
        write(
            self.state_path,
            json.dumps({
                "verified": list(purposes),
                "reader_checks": list(READER_CHECKS),
                "writer_checks": list(WRITER_CHECKS),
            }),
        )

    def routing_env(self, out=(), **extra):
        return self.env(
            HARNESS_NOW=NOW,
            HARNESS_CLAUDE=self.providers["claude"],
            HARNESS_CODEX=self.providers["codex"],
            HARNESS_AGY=self.providers["agy"],
            FAKE_PROVIDERS_OUT=",".join(out),
            **extra,
        )

    def run_bin(self, tool, *args, out=(), **extra):
        return subprocess.run(
            [sys.executable, str(tool), *args],
            cwd=self.repo,
            env=self.routing_env(out=out, **extra),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def put_ticket(self, kind="task", size="S", risk="low"):
        write(
            self.cache_path(12),
            json.dumps({
                "number": 12,
                "title": "Synthetic Gemini routing ticket",
                "type": kind,
                "size": size,
                "risk": risk,
                "labels": [kind, f"size:{size}", f"risk:{risk}"],
                "attempts": [],
            }),
        )

    def test_routing_lib_gemini_tiers_and_escalation_ladder(self):
        lib = str(PLUGIN_DIR / "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        from harness_lib import routing

        self.assertEqual(routing.gemini_code_route("task", "S", "low")["tier"], "gemini-4-neon-medium")
        self.assertEqual(routing.gemini_code_route("bug", "S", "low")["tier"], "gemini-4-neon-high")
        self.assertEqual(routing.gemini_code_route("task", "M", "low")["tier"], "gemini-4-neon-high")
        self.assertEqual(routing.gemini_code_route("task", "L", "low")["tier"], "gemini-4-carbon-high")
        self.assertEqual(routing.gemini_code_route("task", "S", "high")["tier"], "gemini-4-carbon-high")
        self.assertEqual(routing.gemini_review_route("low")["tier"], "gemini-4-carbon-high")
        self.assertEqual(routing.gemini_review_route("high")["tier"], "gemini-4-carbon-high")
        self.assertEqual(routing.next_attempt_route("gemini-4-neon-medium", None, "gemini"), ("gemini-4-neon-high", None))
        self.assertEqual(routing.next_attempt_route("gemini-4-neon-high", None, "gemini"), ("gemini-4-carbon-high", None))
        self.assertIsNone(routing.next_attempt_route("gemini-4-carbon-high", None, "gemini"))

    def test_stage_preview_and_board_tier_select_verified_gemini_and_refuse_unverified(self):
        self.put_ticket("task", "S", "low")
        # Unverified Gemini is skipped by HARNESS_REVIEW_DRIVER=auto when Codex is out.
        res = self.run_bin(self.work_bin, "driver", "--stage", "review", "--json", out=("codex",), HARNESS_REVIEW_DRIVER="auto")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        data = json.loads(res.stdout)
        self.assertIsNone(data["reviewer"])
        self.assertEqual([s["provider"] for s in data["skipped"]], ["codex", "gemini"])

        # Once harness-gemini verifies review, HARNESS_REVIEW_DRIVER=auto selects gemini and board tier routes to xhigh.
        self.set_verified("review")
        res = self.run_bin(self.work_bin, "driver", "--stage", "review", "--json", out=("codex",), HARNESS_REVIEW_DRIVER="auto")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual((data["builder"], data["reviewer"], data["satisfied"]), ("claude", "gemini", True))

        tier = self.run_bin(self.board_bin, "tier", "12", "--stage", "review", "--json", out=("codex",), HARNESS_REVIEW_DRIVER="auto")
        self.assertEqual(tier.returncode, 0, tier.stdout + tier.stderr)
        tier_data = json.loads(tier.stdout)
        self.assertEqual((tier_data["provider"], tier_data["tier"], tier_data["effort"]), ("gemini", "gemini-4-carbon-high", None))

        # Review verification still refuses a Gemini builder's code stage.
        unverified_code = self.run_bin(self.board_bin, "tier", "12", "--json", HARNESS_BUILD_DRIVER="gemini")
        self.assertEqual(unverified_code.returncode, 1, unverified_code.stdout + unverified_code.stderr)

        # Once writer is verified, Gemini code stage routes according to size/risk and escalates on the Gemini ladder.
        self.set_verified("writer")
        code_tier = self.run_bin(self.board_bin, "tier", "12", "--json", HARNESS_BUILD_DRIVER="gemini")
        self.assertEqual(code_tier.returncode, 0, code_tier.stdout + code_tier.stderr)
        self.assertEqual(json.loads(code_tier.stdout)["tier"], "gemini-4-neon-medium")

        # Record two failed Gemini coder runs -> retry, then escalate medium -> high.
        roles_dir = Path(self.cache_path(12)).parents[1] / "roles"
        for idx in (1, 2):
            rid = f"gem-code-{idx}"
            write(roles_dir / f"{rid}.json", json.dumps({
                "id": rid, "ticket": 12, "role": "coder", "stage": "code", "driver": "gemini",
                "model": "gemini-4-neon-medium", "effort": None, "observed_model": "gemini-4-neon-medium",
                "ended_at": NOW, "outcome": "failed",
            }))
        first = self.run_bin(self.work_bin, "attempt", "12", "code", "fail", "--run", "gem-code-1", "--json",
                             HARNESS_BUILD_DRIVER="gemini")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(json.loads(first.stdout)["action"], "retry")
        second = self.run_bin(self.work_bin, "attempt", "12", "code", "fail", "--run", "gem-code-2", "--json",
                              HARNESS_BUILD_DRIVER="gemini")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        sec_data = json.loads(second.stdout)
        self.assertEqual((sec_data["action"], sec_data["next_tier"], sec_data["next_effort"]),
                         ("escalate", "gemini-4-neon-high", None))
