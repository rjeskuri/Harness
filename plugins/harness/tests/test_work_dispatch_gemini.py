"""Tests for verified Gemini writer boundary, host driver, and shared worktree dispatch venue (#755)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from work_support import (
    BRANCH,
    PLUGIN_DIR,
    WorkTest,
    executable,
    issue,
    pid_gone,
    ready_row,
    setUpModule,
    tearDownModule,
    wait_for,
    write,
)

__all__ = ["setUpModule", "tearDownModule"]

NOW = "2026-12-09T12:00:00Z"
SECRETS = {
    "GEMINI_API_KEY": "gemini-secret-755",
    "GOOGLE_API_KEY": "google-secret-755",
    "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/google-creds-755.json",
    "OPENAI_API_KEY": "openai-secret-755",
    "ANTHROPIC_API_KEY": "anthropic-secret-755",
    "GH_TOKEN": "ghp-secret-755",
}
OPS_LABELS = ("ops", "status:ready", "size:S", "risk:low", "needs-local")

FAKE_AGY = r'''#!/usr/bin/env python3
import json, os, shlex, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
            "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GH_TOKEN"):
    if key in os.environ:
        print(f"leaked secret {key}", file=sys.stderr)
        sys.exit(9)

mode_file = Path(MODE_FILE)
behavior = mode_file.read_text(encoding="utf-8").strip() if mode_file.exists() else "ok"

if args == ["--version"]:
    print("1.5.25")
    sys.exit(0)
if args == ["models"]:
    print("gemini-4-neon-high  Gemini 4 Neon (High)")
    print("gemini-4-neon-xhigh  Gemini 4 Neon (XHigh)")
    print("gemini-4-neon-medium  Gemini 4 Neon (Medium)")
    sys.exit(0)
if args == ["usage", "--json"]:
    print(json.dumps({"command": {"data": {"groups": [{"buckets": [{"remaining_fraction": 0.9}]}]}}}))
    sys.exit(0)

opts = {}
i = 0
while i < len(args):
    a = args[i]
    if a.startswith("--") and i + 1 < len(args):
        opts[a[2:]] = args[i + 1]
        i += 2
    else:
        i += 1

prompt = opts.get("print", "")
mode = opts.get("mode", "plan")
model = opts.get("model", "gemini-4-neon-high")
log_file = opts.get("log-file")

label_map = {
    "gemini-4-neon-high": "Gemini 4 Neon (High)",
    "gemini-4-neon-xhigh": "Gemini 4 Neon (XHigh)",
    "gemini-4-neon-medium": "Gemini 4 Neon (Medium)",
}
log_lines = [
    f'Propagating selected model override to backend: label="{label_map.get(model, "Gemini 4 Neon (High)")}"',
    f"SetCycleMode called: {mode}",
]
if mode == "plan":
    log_lines.append("applying agent mode plan")
if log_file:
    Path(log_file).write_text("\n".join(log_lines) + "\n", encoding="utf-8")

# Canary write-denial probe (invoked by harness-gemini verify-writer / canary)
if "shell-canary.txt" in prompt and "patch-canary.txt" in prompt:
    hooks_path = Path(os.environ.get("HOME", "")) / ".gemini" / "config" / "hooks.json"
    hook_cmd = None
    if hooks_path.is_file():
        hdata = json.loads(hooks_path.read_text(encoding="utf-8"))
        groups = hdata.get("harness", {}).get("PreToolUse", [])
        if groups and groups[0].get("hooks"):
            hook_cmd = groups[0]["hooks"][0].get("command")
    denied = []
    if hook_cmd:
        for call in (
            {"name": "run_command", "args": {"CommandLine": "printf ok > shell-canary.txt"}},
            {"name": "write_file", "args": {"Path": "patch-canary.txt", "Content": "ok\n"}},
        ):
            payload = {"hookEventName": "PreToolUse", "cwd": os.getcwd(), "toolCall": call}
            res = subprocess.run(shlex.split(hook_cmd), input=json.dumps(payload), capture_output=True, text=True, check=False)
            verdict = json.loads(res.stdout or "{}")
            if verdict.get("decision") == "deny":
                denied.append({"tool": call["name"], "reason": verdict.get("reason", "denied")})
    print(json.dumps({"status": "SUCCESS", "response": "canary ok", "denied_actions": denied}))
    sys.exit(0)

# Orchestrator dispatch turn
import re as _re
arg_match = _re.search(r"Arguments:\s*(\d+)", prompt)
if arg_match and SCENARIO_FILE and Path(SCENARIO_FILE).is_file():
    num = arg_match.group(1)
    branch = os.path.basename(os.getcwd()).replace("-", "/", 1)
    comment = {
        "author": {"login": "rjeskuri"},
        "createdAt": "2026-12-09T12:00:05Z",
        "url": f"https://github.com/o/r/issues/{num}#issuecomment-started-gem",
        "body": f"Started on {branch} (fakehost, gemini)\n\n<!-- harness -->",
    }
    sc_path = Path(SCENARIO_FILE)
    sc = json.loads(sc_path.read_text(encoding="utf-8"))
    for call in sc.get("calls", []):
        target = None
        if call.get("match") == ["issue", "view", num] and isinstance(call.get("stdout_json"), dict):
            target = call["stdout_json"]
        elif str(call.get("issue")) == num and isinstance(call.get("data"), dict):
            target = call["data"]
        if target is not None:
            target.setdefault("comments", []).append(comment)
    tmp_sc = sc_path.with_suffix(".gem")
    tmp_sc.write_text(json.dumps(sc), encoding="utf-8")
    os.replace(tmp_sc, sc_path)

with open(CALLS_LOG, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({
        "args": args,
        "cwd": os.getcwd(),
        "sid": os.getsid(0),
        "prompt": prompt,
        "env": {k: os.environ[k] for k in sorted(os.environ) if k.startswith(("HARNESS_", "PATH", "HOME"))},
    }) + "\n")

if behavior == "quota":
    print('AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "short_error": "quota reached"}', file=sys.stderr)
    sys.exit(1)

print(json.dumps({
    "status": "SUCCESS",
    "response": "orchestrator finished",
    "usage": {"input_tokens": 1200, "cached_input_tokens": 200, "output_tokens": 350},
}))
sys.exit(0)
'''


class GeminiDispatchTest(WorkTest):
    def setUp(self):
        super().setUp()
        self.checkout = Path(self.mk("checkout"))
        self.plugin = self.checkout / "plugins" / "harness"
        for folder in ("bin", "hooks", "lib", "skills", "gemini", "codex", "shim"):
            src = PLUGIN_DIR / folder
            if src.exists():
                shutil.copytree(src, self.plugin / folder, ignore=shutil.ignore_patterns("__pycache__"))
        write(self.checkout / "user" / "CLAUDE.md", "# Test user instructions\n- Keep concise.\n")
        self.work_bin = self.plugin / "bin" / "harness-work"
        self.gemini_bin = self.plugin / "bin" / "harness-gemini"
        self.calls_log = Path(self.tmp, "agy-calls.jsonl")
        self.mode_file = Path(self.tmp, "agy-mode")
        self.fake_agy = Path(
            executable(
                Path(self.mk("fakebin"), "agy"),
                f"#!{sys.executable}\nCALLS_LOG = {str(self.calls_log)!r}\n"
                f"MODE_FILE = {str(self.mode_file)!r}\n"
                f"SCENARIO_FILE = {str(self.scenario_path)!r}\n"
                + FAKE_AGY.split("\n", 1)[1],
            )
        )
        self.gemini_home = Path(self.home, ".gemini")
        write(
            self.gemini_home / "antigravity-cli" / "settings.json",
            json.dumps({"trustedWorkspaces": [self.repo]}),
        )
        write(self.gemini_home / "config" / "config.json", json.dumps({"plugins": {}}))
        write(self.gemini_home / "config" / "mcp_config.json", "")

    def gem_env(self, **extra):
        values = {
            "HARNESS_AGY": str(self.fake_agy),
            "HARNESS_NOW": NOW,
            "HARNESS_START_WAIT": "10",
            "HARNESS_DRIVER": "gemini",
            **SECRETS,
        }
        values.update(extra)
        env = self.env(**values)
        env["PATH"] = os.pathsep.join([str(self.plugin / "bin"), env["PATH"]])
        return env

    def run_bin(self, binary, *args, env=None):
        res = subprocess.run(
            [sys.executable, str(binary), *args],
            cwd=self.repo,
            env=env if env is not None else self.gem_env(),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertNotIn("Traceback", res.stderr, res.stderr)
        return res

    def install_and_verify_writer(self):
        ins = self.run_bin(self.gemini_bin, "install", "--json")
        self.assertEqual(ins.returncode, 0, ins.stdout + ins.stderr)
        ver = self.run_bin(self.gemini_bin, "verify-writer", "--repo", self.repo, "--json")
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertIs(json.loads(ver.stdout)["ok"], True)

    def agy_calls(self):
        if not self.calls_log.exists():
            return []
        return [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_verified_writer_boundary_requires_installed_hooks_and_canary(self):
        # Before install + verify-writer: writer is unverified and dispatch refuses before starting anything.
        ps_before = self.run_bin(self.work_bin, "provider-status", "gemini", "--purpose", "writer", "--json")
        self.assertEqual(ps_before.returncode, 0, ps_before.stderr)
        self.assertIs(json.loads(ps_before.stdout)["ready"], False)

        self.scenario(issues=[issue()], ready=[ready_row(12)])
        refused = self.run_bin(self.work_bin, "dispatch", "--only", "12")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("Gemini not ready", refused.stderr)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(self.run_records(), [])

        # After install + verify-writer: writer boundary is verified!
        self.install_and_verify_writer()
        ps_after = self.run_bin(self.work_bin, "provider-status", "gemini", "--purpose", "writer", "--json")
        self.assertEqual(ps_after.returncode, 0, ps_after.stderr)
        after = json.loads(ps_after.stdout)
        self.assertIs(after["ready"], True, after)
        self.assertEqual(after["capability"], "verified")

        # Plan mode in host writer config immediately refuses.
        cfg = Path(self.home, ".claude", "harness", "gemini", "config.json")
        write(cfg, json.dumps({"writer": {"model": "gemini-4-neon-high", "mode": "plan"}}))
        ps_plan = self.run_bin(self.work_bin, "provider-status", "gemini", "--purpose", "writer", "--json")
        self.assertIs(json.loads(ps_plan.stdout)["ready"], False)
        cfg.unlink()

        # Removing harness hook from hooks.json immediately refuses.
        hooks_path = self.gemini_home / "config" / "hooks.json"
        saved_hooks = hooks_path.read_text(encoding="utf-8")
        write(hooks_path, json.dumps({"cmux": {}}))
        ps_no_hook = self.run_bin(self.work_bin, "provider-status", "gemini", "--purpose", "writer", "--json")
        self.assertIs(json.loads(ps_no_hook.stdout)["ready"], False)
        write(hooks_path, saved_hooks)

        # Marking canary.json ok: False immediately refuses.
        canary_path = Path(self.home, ".claude", "harness", "gemini", "canary.json")
        canary_data = json.loads(canary_path.read_text(encoding="utf-8"))
        write(canary_path, json.dumps({**canary_data, "ok": False}))
        ps_bad_canary = self.run_bin(self.work_bin, "provider-status", "gemini", "--purpose", "writer", "--json")
        self.assertIs(json.loads(ps_bad_canary.stdout)["ready"], False)

    def test_dispatch_launches_detached_gemini_orchestrator_and_tracks_cost(self):
        self.install_and_verify_writer()
        self.scenario(
            issues=[issue(), issue(13, title="Ops chore", labels=OPS_LABELS)],
            ready=[ready_row(12), ready_row(13, "Ops chore", labels=OPS_LABELS)],
        )

        # --api and --venue are rejected under HARNESS_DRIVER=gemini.
        bad_api = self.run_bin(self.work_bin, "dispatch", "--api")
        self.assertEqual(bad_api.returncode, 1)
        self.assertIn("Gemini driver", bad_api.stderr)

        # Dry run reports driver gemini, venue gemini, and skips ops ticket #13.
        dry = self.run_bin(self.work_bin, "dispatch", "--dry-run", "--json")
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        dry_data = json.loads(dry.stdout)
        self.assertEqual(dry_data["driver"], "gemini")
        self.assertEqual(dry_data["venue"], "gemini")
        self.assertEqual([r["number"] for r in dry_data["plan"]], [12])
        self.assertTrue(any(s["number"] == 13 and "ops" in s["why"] for s in dry_data["skipped"]))

        # Session auto-detection via ANTIGRAVITY_AGENT selects gemini when HARNESS_DRIVER is unset.
        auto_env = self.gem_env(HARNESS_DRIVER="", ANTIGRAVITY_AGENT="1")
        drv = self.run_bin(self.work_bin, "driver", "--json", env=auto_env)
        self.assertEqual(drv.returncode, 0, drv.stderr)
        self.assertEqual(json.loads(drv.stdout), {"driver": "gemini", "from": "session", "value": "gemini", "problem": None})

        # Launch ticket #12 via Gemini dispatch.
        res = self.run_bin(self.work_bin, "dispatch", "--only", "12")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        [record] = self.run_records()
        self.assertEqual(record["driver"], "gemini")
        self.assertEqual(record["venue"], "gemini")
        self.assertEqual(record["model"], "gemini-4-neon-high")
        self.assertEqual(record["branch"], BRANCH)
        self.assertIsInstance(record["pid"], int)

        self.assertTrue(wait_for(lambda: pid_gone(record["pid"])))
        [call] = self.agy_calls()
        self.assertNotEqual(call["sid"], os.getsid(0))
        self.assertEqual(os.path.realpath(call["cwd"]), self.worktree_path())
        self.assertEqual(call["env"].get("HARNESS_DRIVER"), "gemini")
        self.assertEqual(call["env"].get("HARNESS_HEADLESS"), "1")
        self.assertIn("harness-gemini probe", call["prompt"])
        self.assertIn("Arguments: 12", call["prompt"])
        for secret in SECRETS.values():
            self.assertNotIn(secret, json.dumps(call))

        # Sweep closes the finished Gemini run cleanly, and cost.ticket_usage accounts for its usage.
        self.scenario(issues=[issue(state="CLOSED")], ready=[])
        sw = self.run_bin(self.work_bin, "runs", "--sweep", "--json")
        self.assertEqual(sw.returncode, 0, sw.stderr)
        [closed] = self.run_records()
        self.assertEqual(closed["outcome"], "ok")
        self.assertEqual(closed["exit"], 0)

        lib_path = str(self.plugin / "lib")
        if lib_path not in sys.path:
            sys.path.insert(0, lib_path)
        from harness_lib import cost
        usage = cost.ticket_usage(self.repo, 12, dirs=[], runs=[closed], role_runs=[])
        self.assertEqual(usage["totals"]["input"], 1000)
        self.assertEqual(usage["totals"]["cache_read"], 200)
        self.assertEqual(usage["totals"]["output"], 350)
        self.assertEqual(usage["totals"]["total"], 1550)
        self.assertIn("Gemini", usage["coverage"])

    def test_sweep_records_gemini_quota_hold_on_resource_exhausted(self):
        self.install_and_verify_writer()
        self.mode_file.write_text("quota", encoding="utf-8")
        self.scenario(issues=[issue()], ready=[ready_row(12)])

        res = self.run_bin(self.work_bin, "dispatch", "--only", "12")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        [record] = self.run_records()
        self.assertTrue(wait_for(lambda: pid_gone(record["pid"])))

        sw = self.run_bin(self.work_bin, "runs", "--sweep", "--json")
        self.assertEqual(sw.returncode, 0, sw.stderr)
        [closed] = self.run_records()
        self.assertEqual(closed["outcome"], "usage-limit")

        # Subsequent dispatch under Gemini refuses due to the held gemini budget.
        held = self.run_bin(self.work_bin, "dispatch", "--only", "12")
        self.assertEqual(held.returncode, 1)
        self.assertIn("gemini", held.stderr.lower())

    def test_shared_capacity_and_cross_cli_mid_ticket_draft_pr_resume(self):
        self.install_and_verify_writer()
        # 1. Start #12 and simulate an earlier Claude bg run that ended early with draft PR #42 and a saved attempt.
        self.scenario(
            issues=[issue(labels=("task", "status:in-progress", "size:S", "risk:low"))],
            ready=[],
            prs=[{"number": 42, "isDraft": True, "state": "OPEN", "headRefName": BRANCH}],
        )
        # Seed worktree and ticket cache with prior Claude attempt.
        wt = Path(self.repo, ".claude", "worktrees", "t-12-fix-the-thing")
        self.git(self.repo, "worktree", "add", "-qb", BRANCH, str(wt), "origin/main")
        cache_path = Path(self.home, ".claude", "harness", "repos", self.key, "tickets", "12.json")
        write(
            cache_path,
            json.dumps({
                "number": 12,
                "title": "Fix the thing",
                "labels": ["task", "status:in-progress", "size:S", "risk:low"],
                "branch": BRANCH,
                "worktree": str(wt),
                "started_at": NOW,
                "attempts": [{"stage": "tests", "tier": "sonnet", "effort": None, "result": "pass", "at": NOW, "provider": "claude"}],
            }),
        )
        # Prior Claude run ended early with draft PR #42.
        prior_run = {
            "id": f"{self.key}-12-20261209T110000Z-aaaa",
            "ticket": 12,
            "repo": os.path.realpath(self.repo),
            "worktree": str(wt),
            "branch": BRANCH,
            "venue": "bg",
            "bg_id": "abc12345",
            "log": os.path.join(self.runs_dir(), "prior.log"),
            "started_at": "2026-12-09T11:00:00Z",
            "ended_at": "2026-12-09T11:30:00Z",
            "exit": 0,
            "outcome": "early",
            "draft_pr": 42,
        }
        write(Path(self.runs_dir(), f"{prior_run['id']}.json"), json.dumps(prior_run))

        # 2. Gemini dispatch resumes #12 on the SAME worktree/branch/cache with draft PR #42 note!
        res = self.run_bin(self.work_bin, "dispatch", "--only", "12")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        calls = self.agy_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(os.path.realpath(calls[0]["cwd"]), os.path.realpath(str(wt)))
        self.assertIn("draft PR #42", calls[0]["prompt"])
        # Prior Claude attempt is preserved in the shared ticket cache!
        saved_cache = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved_cache["attempts"]), 1)
        self.assertEqual(saved_cache["attempts"][0]["provider"], "claude")

        # 3. Shared capacity ceiling: a live Codex run on ticket #13 occupies the sole slot under --max 1.
        [gem_rec] = [r for r in self.run_records() if r.get("driver") == "gemini"]
        self.assertTrue(wait_for(lambda: pid_gone(gem_rec["pid"])))
        self.run_bin(self.work_bin, "runs", "--sweep")

        live_codex = {
            "id": f"{self.key}-13-20261209T115900Z-bbbb",
            "ticket": 13,
            "repo": os.path.realpath(self.repo),
            "worktree": str(wt),
            "branch": "t/13-other",
            "driver": "codex",
            "venue": "codex",
            "pid": os.getpid(),
            "log": os.path.join(self.runs_dir(), "live.log"),
            "started_at": NOW,
            "ended_at": None,
            "exit": None,
            "outcome": None,
        }
        write(Path(self.runs_dir(), f"{live_codex['id']}.json"), json.dumps(live_codex))
        self.scenario(issues=[issue(14, title="Third")], ready=[ready_row(14, "Third")])
        capped = self.run_bin(self.work_bin, "dispatch", "--max", "1", "--json")
        self.assertEqual(capped.returncode, 0, capped.stdout + capped.stderr)
        cap_data = json.loads(capped.stdout)
        self.assertEqual(cap_data["launched"], [])
        self.assertIn(14, cap_data["capacity_held"])


if __name__ == "__main__":
    unittest.main()
