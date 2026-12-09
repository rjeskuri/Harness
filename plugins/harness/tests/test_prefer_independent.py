"""HARNESS_REVIEW_DRIVER=prefer-independent: cross-family review with higher-reasoning fallback (#753)."""
from __future__ import annotations

import json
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


class PreferIndependentTest(WorkTest):
    def setUp(self):
        super().setUp()
        pdir = Path(self.mk("providers"))
        self.providers = {
            name: executable(pdir / name, f"#!{sys.executable} -IS\n" + PROVIDER_FAKE)
            for name in ("claude", "codex", "agy")
        }
        self.work_bin = PLUGIN_DIR / "bin" / "harness-work"
        self.board_bin = PLUGIN_DIR / "bin" / "harness-board"

    def review_env(self, out=(), **extra):
        return self.env(
            HARNESS_NOW=NOW,
            HARNESS_CLAUDE=str(self.providers["claude"]),
            HARNESS_CODEX=str(self.providers["codex"]),
            HARNESS_AGY=str(self.providers["agy"]),
            FAKE_PROVIDERS_OUT=",".join(out),
            **extra,
        )

    def run_bin(self, tool, *args, out=(), **extra):
        return subprocess.run(
            [sys.executable, str(tool), *args],
            cwd=self.repo,
            env=self.review_env(out=out, **extra),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def put_ticket(self, risk="low"):
        write(
            self.cache_path(12),
            json.dumps({
                "number": 12,
                "title": "Prefer-independent ticket",
                "type": "task",
                "size": "S",
                "risk": risk,
                "labels": ["task", "size:S", f"risk:{risk}"],
                "attempts": [{"stage": "code", "provider": "claude", "tier": "sonnet", "result": "pass", "at": NOW}],
            }),
        )

    def test_prefer_independent_picks_other_family_when_ready_else_falls_back(self):
        # Ready outside family -> selects codex with fallback_self_review=False.
        ok = self.run_bin(self.work_bin, "driver", "--stage", "review", "--json",
                          HARNESS_REVIEW_DRIVER="prefer-independent")
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        data = json.loads(ok.stdout)
        self.assertEqual((data["builder"], data["reviewer"], data["satisfied"]), ("claude", "codex", True))
        self.assertIs(data["independent_required"], True)
        self.assertIs(data["fallback_self_review"], False)

        # No outside family ready -> falls back to claude (builder) with fallback_self_review=True.
        fb = self.run_bin(self.work_bin, "driver", "--stage", "review", "--json", out=("codex",),
                          HARNESS_REVIEW_DRIVER="prefer-independent")
        self.assertEqual(fb.returncode, 0, fb.stdout + fb.stderr)
        fb_data = json.loads(fb.stdout)
        self.assertEqual((fb_data["builder"], fb_data["reviewer"], fb_data["satisfied"]), ("claude", "claude", True))
        self.assertIs(fb_data["independent_required"], False)
        self.assertIs(fb_data["fallback_self_review"], True)
        self.assertEqual([s["provider"] for s in fb_data["skipped"]], ["codex", "gemini"])

        # Codex builder with Claude logged out -> falls back to codex.
        codex_fb = self.run_bin(self.work_bin, "driver", "--stage", "review", "--json", out=("claude",),
                                HARNESS_DRIVER="codex", HARNESS_REVIEW_DRIVER="prefer-independent")
        self.assertEqual(codex_fb.returncode, 0, codex_fb.stdout + codex_fb.stderr)
        cf = json.loads(codex_fb.stdout)
        self.assertEqual((cf["builder"], cf["reviewer"], cf["fallback_self_review"]), ("codex", "codex", True))

        # Control: HARNESS_REVIEW_DRIVER=auto still fails closed.
        strict = self.run_bin(self.work_bin, "driver", "--stage", "review", "--json", out=("codex",),
                              HARNESS_REVIEW_DRIVER="auto")
        self.assertEqual(strict.returncode, 1, strict.stdout + strict.stderr)
        self.assertIsNone(json.loads(strict.stdout)["reviewer"])

    def test_fallback_uses_higher_reasoning_own_family_tier_without_auto_fable(self):
        self.put_ticket(risk="low")
        # Claude fallback on risk:low escalates review to opus xhigh (never fable unless explicitly set).
        tier = self.run_bin(self.board_bin, "tier", "12", "--stage", "review", "--json", out=("codex",),
                            HARNESS_REVIEW_DRIVER="prefer-independent")
        self.assertEqual(tier.returncode, 0, tier.stdout + tier.stderr)
        td = json.loads(tier.stdout)
        self.assertEqual((td["provider"], td["tier"], td["effort"]), ("claude", "opus", "xhigh"))
        self.assertIs(td.get("fallback_self_review"), True)

        # Codex fallback routes to gpt-6-astra.
        ctier = self.run_bin(self.board_bin, "tier", "12", "--stage", "review", "--json", out=("claude",),
                             HARNESS_DRIVER="codex", HARNESS_REVIEW_DRIVER="prefer-independent")
        self.assertEqual(ctier.returncode, 0, ctier.stdout + ctier.stderr)
        ctd = json.loads(ctier.stdout)
        self.assertEqual((ctd["provider"], ctd["tier"], ctd["effort"]), ("codex", "gpt-6-astra", "high"))
        self.assertIs(ctd.get("fallback_self_review"), True)

    def test_independence_allows_low_risk_fallback_and_requires_manual_land_for_high_risk(self):
        lib = str(PLUGIN_DIR / "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        from unittest.mock import patch

        from harness_lib import independence
        from harness_lib.paths import repo_key

        self.put_ticket(risk="high")
        key = repo_key(self.repo)
        head = "a" * 40
        rounds_path = Path(self.home, ".claude", "harness", "repos", key, "reviews", "12", "rounds.json")

        # Self-review round (same family claude).
        write(rounds_path, json.dumps([{"head": head, "primary": {"run": "r1", "family": "claude", "independent": False}}]))
        with patch.dict("os.environ", self.review_env(HARNESS_REVIEW_DRIVER="prefer-independent"), clear=True):
            # gap() does not block prefer-independent.
            self.assertIsNone(independence.gap(self.repo, key, lambda: [12], head))
            # risk:low self-review does NOT require manual-land.
            self.assertIsNone(independence.requires_manual_land(self.repo, key, [12], head, {12: ["task", "risk:low"]}))
            # risk:high self-review DOES require manual-land!
            why = independence.requires_manual_land(self.repo, key, [12], head, {12: ["task", "risk:high"]})
            self.assertIsNotNone(why)
            self.assertIn("self-review", why.lower())

        # Independent cross-family round (codex reviewing claude's build) -> no manual-land downgrade on risk:high.
        write(rounds_path, json.dumps([{
            "head": head,
            "primary": {"run": "r2", "family": "codex", "independent": True, "receipt_sha256": "b" * 64},
        }]))
        with patch.dict("os.environ", self.review_env(HARNESS_REVIEW_DRIVER="prefer-independent"), clear=True):
            self.assertIsNone(independence.requires_manual_land(self.repo, key, [12], head, {12: ["task", "risk:high"]}))
