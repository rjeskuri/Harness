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

        # Codex fallback routes to gpt-6.3-astra.
        ctier = self.run_bin(self.board_bin, "tier", "12", "--stage", "review", "--json", out=("claude",),
                             HARNESS_DRIVER="codex", HARNESS_REVIEW_DRIVER="prefer-independent")
        self.assertEqual(ctier.returncode, 0, ctier.stdout + ctier.stderr)
        ctd = json.loads(ctier.stdout)
        self.assertEqual((ctd["provider"], ctd["tier"], ctd["effort"]), ("codex", "gpt-6.3-astra", "high"))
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

    def test_pr_findings_allows_own_family_higher_effort_gemini_review_under_prefer_independent(self):
        """Under HARNESS_REVIEW_DRIVER=prefer-independent, harness-pr findings --review-run publishes an own-family
        higher-effort Gemini review (e.g. gemini-4-neon-xhigh reviewing a gemini build) with independent=False,
        whereas strict HARNESS_REVIEW_DRIVER=auto still refuses it."""
        from harness_lib.paths import repo_key
        from harness_lib.snapshot import digest, json_bytes

        self.put_ticket(risk="low")
        key = repo_key(self.repo)
        # Create a ticket branch with one changed file so harness-pr findings can verify the manifest.
        self.git(self.repo, "checkout", "-q", "-b", "t/12-neon-review")
        base_sha = self.git(self.repo, "rev-parse", "main").strip()
        (Path(self.repo) / "hello.py").write_text("x = 1\n", encoding="utf-8")
        self.git(self.repo, "add", "hello.py")
        self.git(self.repo, "commit", "-q", "-m", "Add hello")
        head_sha = self.git(self.repo, "rev-parse", "HEAD").strip()

        # Record that Gemini built ticket #12.
        tcache = Path(self.home, ".claude", "harness", "repos", key, "tickets", "12.json")
        ticket_data = json.loads(tcache.read_text(encoding="utf-8"))
        ticket_data["attempts"] = [{"stage": "code", "provider": "gemini"}]
        tcache.write_text(json.dumps(ticket_data), encoding="utf-8")

        # Create a completed Gemini bundle reviewer run (gemini-4-neon-xhigh).
        run_id = "20261209T100000Z-12-reviewer-deadbeef12345678"
        rdir = Path(self.home, ".claude", "harness", "runs", run_id)
        rdir.mkdir(parents=True, exist_ok=True)
        brief_sha = digest(b"brief")
        ev_sha = digest(b"evidence")
        manifest_bytes = json_bytes({"head": head_sha, "files": [{"path": "hello.py"}], "missing": []})
        manifest_sha = digest(manifest_bytes)
        (rdir / "manifest.json").write_bytes(manifest_bytes)
        out_bytes = b"[]\n"
        out_sha = digest(out_bytes)
        (rdir / "output.txt").write_bytes(out_bytes)
        binding = {"head": head_sha, "brief_sha256": brief_sha, "evidence_sha256": ev_sha, "manifest_sha256": manifest_sha}
        receipt_sha = digest(json_bytes(binding))
        record = {
            "id": run_id,
            "ticket": 12,
            "role": "reviewer",
            "stage": "review",
            "driver": "gemini",
            "head": head_sha,
            "base": base_sha,
            "model": "gemini-4-neon-xhigh",
            "observed_model": "gemini-4-neon-xhigh",
            "effort": None,
            "outcome": "ok",
            "exit": 0,
            "ended_at": NOW,
            "output": str(rdir / "output.txt"),
            "output_sha256": out_sha,
            "brief_sha256": brief_sha,
            "evidence_sha256": ev_sha,
            "manifest_sha256": manifest_sha,
            "receipt_sha256": receipt_sha,
        }
        (rdir / "run.json").write_text(json.dumps(record), encoding="utf-8")
        role_rec = Path(self.home, ".claude", "harness", "repos", key, "roles", f"{run_id}.json")
        role_rec.parent.mkdir(parents=True, exist_ok=True)
        role_rec.write_text(json.dumps(record), encoding="utf-8")

        write(self.scenario_path, json.dumps({"calls": [
            {"match": ["pr", "list"], "stdout_json": [{"number": 93, "url": "https://github.com/o/r/pull/93", "headRefOid": head_sha}]},
            {"match": ["repo", "view"], "stdout_json": {"nameWithOwner": "o/r"}},
            {"match": ["api", "repos/o/r/pulls/93/reviews"], "stdout_json": {"id": 501, "html_url": "https://github.com/o/r/pull/93#pullrequestreview-501"}},
            {"match": ["api"], "stdout_json": []},
        ]}))
        pr_bin = PLUGIN_DIR / "bin" / "harness-pr"
        # 1. Strict auto STILL refuses same-family gemini reviewing gemini.
        strict = self.run_bin(
            pr_bin, "findings", "12", "--head", head_sha, "--review-run", run_id, "--json",
            HARNESS_REVIEW_DRIVER="auto",
        )
        self.assertEqual(strict.returncode, 1, strict.stdout + strict.stderr)
        self.assertIn("independent", (strict.stdout + strict.stderr).lower())

        # 2. prefer-independent ALLOWS publishing the higher-effort own-family Gemini review (independent=False).
        pref = self.run_bin(
            pr_bin, "findings", "12", "--head", head_sha, "--review-run", run_id, "--json",
            HARNESS_REVIEW_DRIVER="prefer-independent",
        )
        self.assertEqual(pref.returncode, 0, pref.stdout + pref.stderr)
        rounds = json.loads(
            Path(self.home, ".claude", "harness", "repos", key, "reviews", "12", "rounds.json").read_text(encoding="utf-8")
        )
        self.assertEqual(rounds[-1]["primary"]["model"], "gemini-4-neon-xhigh")
        self.assertIs(rounds[-1]["primary"]["independent"], False)
