"""Detached read-only Codex roles (#562)."""
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

from work_support import CopiedProject, WorkTest, HERE, executable, setUpModule, tearDownModule, write

PLUGIN = Path(HERE).parent
CREDS = ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
FAKE = """
import json, os, signal, subprocess, sys, time
from pathlib import Path
args = sys.argv[1:]
if "mcp" in args:
    print(json.dumps([{"name":"probe","enabled":True}]))
    sys.exit(0)
mode = os.environ.get("MODE", "ok")
if mode == "sleep":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"])
with open(os.environ["CALLS"], "a") as f:
    print(json.dumps([args, sys.stdin.read(), os.getcwd(), dict(os.environ),
                      child.pid if mode == "sleep" else None]), file=f)
if mode == "sleep":
    time.sleep(90)
Path(args[args.index("-o")+1]).write_text("" if mode == "empty" else "review")
if mode == "quota":
    print(json.dumps({"type":"turn.failed","error":{"message":"You’ve hit your usage limit. Try again at 3 PM."}}))
sys.exit(1 if mode in ("quota", "error") else 0)
"""


class WorkRoles(CopiedProject, WorkTest):
    def setUp(self):
        super().setUp()
        self.brief = write(os.path.join(self.tmp, "brief"), "inspect this change\n")
        self.calls = Path(self.tmp, "calls")
        self.fake = executable(os.path.join(self.tmp, "codex"), f"#!{sys.executable} -IS\n" + FAKE)
        self.linked = os.path.join(self.tmp, "linked")
        self.git(self.repo, "worktree", "add", "-qb", "linked", self.linked)
        write(self.cache_path(), json.dumps({"worktree": self.linked}))
        self.environment = self.env(HARNESS_CODEX=self.fake, CALLS=str(self.calls),
                                    **dict.fromkeys(CREDS, "secret"))

    def start(self, role="planner", *args):
        return self.ok_json("role", "start", role, "--json", "--brief-file", self.brief,
                            *args, env=self.environment)

    def wait(self, run, code=0, seconds=5):
        p = self.work("role", "wait", run["id"], "--json", "--timeout", str(seconds), env=self.environment)
        self.assertEqual(p.returncode, code, p.stderr + p.stdout)
        return json.loads(p.stdout)

    def test_start_launches_read_only_reviewer(self):
        head = self.git(self.linked, "rev-parse", "HEAD")
        run = self.start("reviewer", "--ticket", "12", "--stage", "review", "--head", head)
        record = self.wait(run)
        self.assertEqual(record["outcome"], "ok")
        self.assertEqual(record["head"], head)
        self.assertEqual(record["stage"], "review")
        self.assertEqual(record["brief_sha256"], hashlib.sha256(Path(self.brief).read_bytes()).hexdigest())
        argv, prompt, cwd, env, _ = json.loads(self.calls.read_text())
        self.assertEqual((cwd, argv[argv.index("-C")+1], argv[argv.index("-s")+1]), (self.linked, cwd, "read-only"))
        self.assertEqual(argv[argv.index("-m")+1], "gpt-6-astra")
        self.assertEqual(argv[-1], "-")
        for value in ('model_reasoning_effort="high"', 'web_search="disabled"', "agents.enabled=false",
                      "apps", "plugins", "unified_exec_tty", "unified_exec"):
            self.assertIn(value, argv)
        self.assertTrue(any("mcp_servers" in v and "probe" in v and "enabled=false" in v for v in argv))
        self.assertIn("generated from agents/reviewer.md", prompt)
        self.assertTrue(prompt.endswith(Path(self.brief).read_text()))
        self.assertEqual([env[k] for k in ("HARNESS_ROLE","HARNESS_DRIVER","HARNESS_TICKET","HARNESS_SESSION_PROJECT")],
                         ["reviewer","codex","12",self.repo])
        self.assertEqual(env["PATH"].split(os.pathsep)[:2], [str(PLUGIN/"bin"), str(PLUGIN/"shim")])
        self.assertFalse(set(CREDS).intersection(env))

    def test_planner_runs_in_main_checkout(self):
        run = self.start("planner", "--repo", self.linked, "--model", "custom", "--effort", "low")
        record = self.wait(run)
        self.assertEqual((record["cwd"], record["sandbox"], record["ticket"]), (self.repo, "read-only", None))
        self.assertEqual((run["model"],run["effort"]), ("custom","low"))

    def test_wait_outcomes_table(self):
        for mode, outcome, code in (("ok","ok",0), ("empty","failed",1), ("error","failed",1),
                                    ("quota","usage-limit",1), ("sleep",None,8)):
            with self.subTest(mode=mode):
                self.environment["MODE"] = mode
                run = self.start()
                record = self.wait(run, code, 1)
                if mode == "sleep":
                    self.ok("role", "stop", run["id"], env=self.environment)
                else:
                    self.assertEqual(record["outcome"], outcome)
                    self.assertEqual(record["exit"], int(mode in ("quota","error")))
                    if mode == "quota":
                        self.assertIn("3 PM", record["error"])

    def test_stop_records_stopped(self):
        self.environment["MODE"] = "sleep"
        run = self.start()
        self.wait(run, 8, 1)
        child = json.loads(self.calls.read_text())[4]
        self.ok("role", "stop", run["id"], env=self.environment)
        self.assertEqual(self.wait(run, 1)["outcome"], "stopped")
        import subprocess
        state = subprocess.run(["ps","-o","stat=","-p",str(child)],capture_output=True,text=True).stdout.strip()
        self.assertTrue(not state or state.startswith("Z"), state)

    def test_refusals_launch_nothing(self):
        def refused(role, *args):
            p = self.work("role","start",role,"--brief-file",self.brief,*args,env=self.environment)
            self.assertOneLineError(p)
            self.assertFalse(self.calls.exists())
            self.assertFalse(list((Path(self.cache_path()).parents[1]/"roles").glob("*.json")))
        for role in ("unknown", "test-author", "test-breaker", "coder", "reviewer"):
            refused(role)
        refused("reviewer","--ticket","13")
        refused("reviewer","--ticket","12","--head","deadbeef")
        Path(self.linked,"dirty").touch()
        refused("reviewer","--ticket","12")
        write(self.cache_path(), json.dumps({"worktree": self.linked + "-missing"}))
        refused("reviewer","--ticket","12")
        self.environment["HARNESS_SENSITIVE_PATHS"] = "private/"
        refused("planner")

    def test_ids_unique_in_one_second(self):
        self.environment["HARNESS_NOW"] = "2026-11-30T12:00:00Z"
        runs = [self.start() for _ in range(2)]
        self.assertNotEqual(runs[0]["id"], runs[1]["id"])
        for run in runs:
            self.wait(run)

    def test_codex_env_drops_api_credentials(self):
        with patch.object(sys, "path", [str(PLUGIN/"lib"), *sys.path]):
            from harness_lib.codex import codex_env
        self.assertEqual(codex_env(dict(PATH="bin", **dict.fromkeys(CREDS,"secret"))), {"PATH":"bin"})
