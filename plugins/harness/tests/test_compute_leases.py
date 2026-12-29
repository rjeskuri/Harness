"""Offline tests for cross-repo compute leases, modeling-task lookahead, 15-min cooldown and watchdog (#711)."""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

import launchd_support  # noqa: E402
from compute_support import (  # noqa: E402
    TOOL,
    make_env,
    read_jsonl,
    run_compute,
    write_exe,
)
from gitrepo_support import GIT, run_in_process  # noqa: E402

FAKE_GH_COMPUTE = r'''
import json, os, sys

cfg_path = os.environ["FAKEGH_COMPUTE_CFG"]
with open(cfg_path, encoding="utf-8") as fh:
    cfg = json.load(fh)

if cfg.get("fail"):
    sys.stderr.write(cfg["fail"] + "\n")
    sys.exit(1)

argv = sys.argv[1:]
for tok in argv:
    if tok.startswith("repos/") and "/issues" in tok:
        slug = "/".join(tok.split("/")[1:3])
        print(json.dumps(cfg.get("issues", {}).get(slug, [])))
        sys.exit(0)
print("[]")
'''

FAKE_LAUNCHCTL = r'''
import json, os, sys

with open(os.environ["FAKELAUNCHCTL_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:]}) + "\n")
'''


def _init_git_repo(path: str, slug: str, compute_enabled: bool) -> None:
    os.makedirs(path, exist_ok=True)
    subprocess.run([GIT, "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run([GIT, "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run([GIT, "config", "user.name", "Test"], cwd=path, check=True)
    subprocess.run([GIT, "remote", "add", "origin", f"https://github.com/{slug}.git"], cwd=path, check=True)
    os.makedirs(os.path.join(path, ".claude"), exist_ok=True)
    env_cfg = {"HARNESS_COMPUTE": "1"} if compute_enabled else {}
    with open(os.path.join(path, ".claude", "settings.json"), "w", encoding="utf-8") as fh:
        json.dump({"env": env_cfg}, fh)
    subprocess.run([GIT, "add", ".claude/settings.json"], cwd=path, check=True)
    subprocess.run([GIT, "commit", "-q", "-m", "init"], cwd=path, check=True)


class TestComputeLeases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="harness-compute-leases-")
        self.addCleanup(self.tmp.cleanup)
        self.env = make_env(self.tmp.name)

        self.repo_a = os.path.join(self.tmp.name, "HorseTrackBetting")
        self.repo_b = os.path.join(self.tmp.name, "FantasyGolf")
        self.repo_c = os.path.join(self.tmp.name, "DocsOnly")
        _init_git_repo(self.repo_a, "o/HorseTrackBetting", compute_enabled=True)
        _init_git_repo(self.repo_b, "o/FantasyGolf", compute_enabled=True)
        _init_git_repo(self.repo_c, "o/DocsOnly", compute_enabled=False)

        # Register the projects in HOME/.claude/harness/projects.json
        reg_dir = os.path.join(self.env["HOME"], ".claude", "harness")
        os.makedirs(reg_dir, exist_ok=True)
        with open(os.path.join(reg_dir, "projects.json"), "w", encoding="utf-8") as fh:
            json.dump({
                "version": 1,
                "projects": [
                    {"name": "HorseTrackBetting", "path": self.repo_a},
                    {"name": "FantasyGolf", "path": self.repo_b},
                    {"name": "DocsOnly", "path": self.repo_c},
                ],
            }, fh)

        fakebin = os.path.dirname(self.env["HARNESS_AZ"])
        self.fake_gh = write_exe(fakebin, "gh", FAKE_GH_COMPUTE)
        self.fake_launchctl = write_exe(fakebin, "launchctl", FAKE_LAUNCHCTL)
        self.gh_cfg = os.path.join(self.tmp.name, "gh_cfg.json")
        self._set_gh({"issues": {}})
        self.env["HARNESS_GH"] = self.fake_gh
        self.env["FAKEGH_COMPUTE_CFG"] = self.gh_cfg
        self.env["HARNESS_LAUNCHCTL"] = self.fake_launchctl
        self.env["FAKELAUNCHCTL_LOG"] = os.path.join(self.tmp.name, "launchctl.log")

    def _set_gh(self, data: dict):
        with open(self.gh_cfg, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    def _run_at(self, when: str, args: list[str], extra: dict | None = None):
        env = dict(self.env, HARNESS_NOW=when)
        if extra:
            env.update(extra)
        return run_compute(args, env)

    def test_cross_repo_leases_keep_warm_and_cooldown_before_deallocate(self):
        # Spin up VM at 00:00Z via lease acquire --ensure-up from Repo A.
        a = self._run_at("2026-12-07T00:00:00Z", [
            "lease", "acquire", "--repo", self.repo_a, "--ticket", "1275",
            "--pid", str(os.getpid()), "--ensure-up", "--json",
        ])
        self.assertEqual(a.returncode, 0, a.stderr)
        la = json.loads(a.stdout)
        self.assertTrue(la["id"])

        # Repo B acquires a concurrent lease on the same VM.
        b = self._run_at("2026-12-07T00:05:00Z", [
            "lease", "acquire", "--repo", self.repo_b, "--ticket", "14",
            "--pid", str(os.getpid()), "--json",
        ])
        self.assertEqual(b.returncode, 0, b.stderr)
        lb = json.loads(b.stdout)

        lst = self._run_at("2026-12-07T00:06:00Z", ["lease", "list", "--json"])
        self.assertEqual(len(json.loads(lst.stdout)["leases"]), 2)

        # Repo A releases its lease: Repo B still holds one -> keep-warm (active-leases).
        self._run_at("2026-12-07T00:10:00Z", ["lease", "release", la["id"], "--json"])
        ic1 = self._run_at("2026-12-07T00:11:00Z", ["idle-check", "--json"])
        self.assertEqual(ic1.returncode, 0, ic1.stderr)
        d1 = json.loads(ic1.stdout)
        self.assertEqual(d1["decision"], "keep-warm")
        self.assertEqual(d1["reason"], "active-leases")

        # Repo B releases at 00:20Z -> 10 minutes later (00:30Z) still within 15-min cooldown -> keep-warm.
        self._run_at("2026-12-07T00:20:00Z", ["lease", "release", lb["id"], "--json"])
        ic2 = self._run_at("2026-12-07T00:30:00Z", ["idle-check", "--json"])
        d2 = json.loads(ic2.stdout)
        self.assertEqual(d2["decision"], "keep-warm")
        self.assertEqual(d2["reason"], "idle-cooldown")

        # Dry run after 16 minutes (00:36Z) reports would-deallocate without calling az vm deallocate.
        before_az = len(read_jsonl(self.env["FAKEAZ_LOG"]))
        ic_dry = self._run_at("2026-12-07T00:36:00Z", ["idle-check", "--dry-run", "--json"])
        self.assertEqual(json.loads(ic_dry.stdout)["decision"], "would-deallocate")
        self.assertFalse(any(c["argv"][:2] == ["vm", "deallocate"] for c in read_jsonl(self.env["FAKEAZ_LOG"])[before_az:]))

        # Real idle-check at 00:36Z deallocates the VM cleanly.
        ic3 = self._run_at("2026-12-07T00:36:00Z", ["idle-check", "--json"])
        d3 = json.loads(ic3.stdout)
        self.assertEqual(d3["decision"], "deallocated")
        self.assertEqual(d3["reason"], "idle-timeout")

    def test_keep_warm_for_queued_compute_tickets_live_runs_manual_hold_and_gh_fail_warm(self):
        self._run_at("2026-12-07T00:00:00Z", ["up", "--json"])

        # 1. Manual hold keeps VM warm past 15-min cooldown.
        self._run_at("2026-12-07T00:01:00Z", ["hold", "--minutes", "60", "--reason", "modeling sprint", "--json"])
        ic_hold = self._run_at("2026-12-07T00:30:00Z", ["idle-check", "--json"])
        self.assertEqual(json.loads(ic_hold.stdout)["reason"], "manual-hold")
        self._run_at("2026-12-07T00:31:00Z", ["unhold", "--json"])

        # 2. Live run in ~/.claude/harness/runs/ for a compute repo keeps VM warm.
        runs_dir = os.path.join(self.env["HOME"], ".claude", "harness", "runs")
        os.makedirs(runs_dir, exist_ok=True)
        run_file = os.path.join(runs_dir, "run-htb-1.json")
        with open(run_file, "w", encoding="utf-8") as fh:
            json.dump({"id": "run-htb-1", "repo": self.repo_a, "ticket": 1275, "ended_at": None}, fh)
        ic_run = self._run_at("2026-12-07T00:50:00Z", ["idle-check", "--json"])
        self.assertEqual(json.loads(ic_run.stdout)["reason"], "live-compute-run")
        os.unlink(run_file)

        # 3. Ready `compute`-labeled ticket in FantasyGolf (another repo!) keeps VM warm.
        self._set_gh({
            "issues": {
                "o/FantasyGolf": [
                    {"number": 42, "title": "Fit multi-season model",
                     "labels": [{"name": "status:ready"}, {"name": "compute"}]}
                ]
            }
        })
        ic_board = self._run_at("2026-12-07T01:20:00Z", ["idle-check", "--json"])
        db = json.loads(ic_board.stdout)
        self.assertEqual(db["decision"], "keep-warm")
        self.assertEqual(db["reason"], "queued-compute-work")
        self.assertTrue(any("FantasyGolf#42" in item for item in db["queued"]))

        # 4. Transient gh failure fails warm with warning rather than killing the box.
        self._set_gh({"fail": "HTTP 503 Service Unavailable"})
        ic_err = self._run_at("2026-12-07T02:00:00Z", ["idle-check", "--json"])
        de = json.loads(ic_err.stdout)
        self.assertEqual(de["decision"], "keep-warm")
        self.assertEqual(de["reason"], "lookahead-error-fail-warm")
        self.assertIn("warning", ic_err.stderr.lower())

        # 5. Once board is clear and >15m past last_active_at, idle-check deallocates.
        self._set_gh({"issues": {}})
        ic_down = self._run_at("2026-12-07T02:30:00Z", ["idle-check", "--json"])
        self.assertEqual(json.loads(ic_down.stdout)["decision"], "deallocated")

    def test_dead_pid_and_expired_leases_are_pruned(self):
        self._run_at("2026-12-07T00:00:00Z", ["up", "--json"])
        # Acquire with a definitely-dead PID (99999999).
        r = self._run_at("2026-12-07T00:01:00Z", [
            "lease", "acquire", "--repo", self.repo_a, "--pid", "99999999", "--ttl", "60", "--json",
        ])
        self.assertEqual(r.returncode, 0, r.stderr)
        lst = self._run_at("2026-12-07T00:02:00Z", ["lease", "list", "--json"])
        self.assertEqual(len(json.loads(lst.stdout)["leases"]), 0)

    def test_watchdog_launchd_and_systemd(self):
        inst = self._run_at("2026-12-07T00:00:00Z", ["watchdog", "--install-launchd"])
        self.assertEqual(inst.returncode, 0, inst.stderr)
        plist = os.path.join(self.env["HOME"], "Library", "LaunchAgents",
                             "com.ryaneskuri.harness-compute-watchdog.plist")
        self.assertTrue(os.path.isfile(plist))
        with open(plist, "rb") as fh:
            own = plistlib.load(fh)
        self.assertEqual(own["ProgramArguments"][1:], [os.path.realpath(TOOL), "idle-check"])
        calls = read_jsonl(self.env["FAKELAUNCHCTL_LOG"])
        self.assertTrue(any("bootstrap" in c["argv"] for c in calls))

        un = self._run_at("2026-12-07T00:01:00Z", ["watchdog", "--uninstall-launchd"])
        self.assertEqual(un.returncode, 0, un.stderr)
        self.assertFalse(os.path.exists(plist))

        sd = self._run_at("2026-12-07T00:02:00Z", ["watchdog", "--print-systemd"])
        self.assertEqual(sd.returncode, 0, sd.stderr)
        self.assertIn("[Service]", sd.stdout)
        self.assertIn("[Timer]", sd.stdout)
        self.assertIn("idle-check", sd.stdout)

        # #838: once a release is published the program is the link's, whichever file ran; the rest stays
        home = self.env["HOME"]
        linked = dict(own, ProgramArguments=[own["ProgramArguments"][0],
                                             launchd_support.linked(home, "harness-compute"), "idle-check"])
        for how, script in launchd_support.starts(home, "harness-compute"):
            with self.subTest(started_from=how):
                p = run_in_process(script, ["watchdog", "--install-launchd"], cwd=self.tmp.name, env=self.env)
                self.assertEqual(p.returncode, 0, p.stderr)
                with open(plist, "rb") as fh:
                    self.assertEqual(plistlib.load(fh), linked)

    def test_idle_check_keeps_vm_warm_for_live_remote_runs_and_deallocates_after_end_or_floor(self):
        # #729: live dispatched ticket runs on the VM keep the VM warm with no hold;
        # SSH probe failure fails warm; ended runs deallocate; credit floor still deallocates.
        self._run_at("2026-12-07T00:00:00Z", ["up", "--json"])

        # 1. Live remote runs on VM (no hold, no local leases, past 15-min cooldown) -> keep-warm.
        live_out = json.dumps(["HorseTrackBetting#1300", "HorseTrackBetting#1278"]) + "\n"
        ic_live = self._run_at(
            "2026-12-07T01:00:00Z",
            ["idle-check", "--json"],
            extra={"FAKESSH_STDOUT": live_out},
        )
        self.assertEqual(ic_live.returncode, 0, ic_live.stderr)
        dl = json.loads(ic_live.stdout)
        self.assertEqual(dl["decision"], "keep-warm")
        self.assertEqual(dl["reason"], "live-remote-run")
        self.assertEqual(dl["runs"], ["HorseTrackBetting#1300", "HorseTrackBetting#1278"])

        # 2. Transient SSH probe failure fails warm with warning rather than deallocating under active work.
        ic_err = self._run_at(
            "2026-12-07T01:30:00Z",
            ["idle-check", "--json"],
            extra={"FAKESSH_EXIT": "255", "FAKESSH_STDERR": "ssh: connect timed out\n"},
        )
        self.assertEqual(ic_err.returncode, 0, ic_err.stderr)
        de = json.loads(ic_err.stdout)
        self.assertEqual(de["decision"], "keep-warm")
        self.assertEqual(de["reason"], "remote-check-error-fail-warm")
        self.assertIn("warning", ic_err.stderr.lower())

        # 3. Once remote runs have ended ([]) and cooldown elapsed, idle-check deallocates.
        ic_done = self._run_at(
            "2026-12-07T02:00:00Z",
            ["idle-check", "--json"],
            extra={"FAKESSH_STDOUT": "[]\n"},
        )
        self.assertEqual(ic_done.returncode, 0, ic_done.stderr)
        dd = json.loads(ic_done.stdout)
        self.assertEqual(dd["decision"], "deallocated")
        self.assertEqual(dd["reason"], "idle-timeout")

        # 4. Budget floor still deallocates even when live remote runs are reported.
        self._run_at("2026-12-07T03:00:00Z", ["up", "--json"])
        self._run_at("2026-12-07T03:01:00Z", ["budget", "set", "--remaining", "3.00", "--json"])
        ic_floor = self._run_at(
            "2026-12-07T03:05:00Z",
            ["idle-check", "--json"],
            extra={"FAKESSH_STDOUT": live_out},
        )
        self.assertEqual(ic_floor.returncode, 0, ic_floor.stderr)
        df = json.loads(ic_floor.stdout)
        self.assertEqual(df["decision"], "deallocated")
        self.assertEqual(df["reason"], "budget-floor")


if __name__ == "__main__":
    unittest.main()
