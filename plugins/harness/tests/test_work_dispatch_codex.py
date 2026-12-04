"""harness-work dispatch under the Codex driver (#567): one detached `codex exec` orchestrator per ticket, its run
record, its refusals and the sweep that closes it.

Each test copies harness-work into a plugin folder of its own beside a fake `harness-codex check` (the readiness its
check.json gives) and runs work_support.FAKE_CODEX as HARNESS_CODEX, so nothing reaches the real Codex CLI, the
network or ~/.codex. A dispatch that may launch is always a process of its own: the orchestrator it leaves behind must
not be a child of this one.

Run: python3 -m unittest discover -s plugins/harness/tests -p "test_work_dispatch_codex.py" -v
"""

from __future__ import annotations

import shlex
import signal
import unittest
from pathlib import Path
from unittest.mock import patch

from work_support import *  # noqa: F401,F403

PLUGIN = Path(HERE).parent
SOL = "gpt-6.2-sol"                 # the orchestrator's model, at high effort, whatever the ticket's labels
SECRETS = {"OPENAI_API_KEY": "sk-openai-fake-1", "CODEX_API_KEY": "codex-fake-2", "ANTHROPIC_API_KEY": "sk-ant-fake-3",
           "GH_TOKEN": "ghp-fake-4", "GITHUB_TOKEN": "ghs-fake-5", "CLAUDE_CODE_OAUTH_TOKEN": "oauth-fake-6"}
READY = {"ready": True, "items": [{"name": "hooks", "ok": True, "detail": "installed and trusted"},
                                  {"name": "canary", "ok": True, "detail": "current"}]}
NOT_READY = {"ready": False, "items": [{"name": "hooks", "ok": True, "detail": "installed and trusted"},
                                       {"name": "canary", "ok": False, "detail": "never run"}]}
OPS_LABELS = ("ops", "status:ready", "size:S", "risk:low", "needs-local")
ARGUMENTS_RE = r"(?m)^Arguments: {}\s*$"
RENDERED = {}


def work_skill(root):
    """The work skill as harness_lib.driver_materials renders it for Codex from the plugin at `root`."""
    if root not in RENDERED:
        with patch.object(sys, "path", [str(PLUGIN / "lib"), *sys.path]):
            from harness_lib.driver_materials import render_skill
        RENDERED[root] = render_skill(root, "work")
    return RENDERED[root]


class CodexDispatch(CopiedProject, WorkTest):
    ran_a_process = False

    def setUp(self):
        super().setUp()
        self.fake_dir = Path(self.mk("fakecodex"))
        self.plugin = Path(self.tmp) / "plugin"
        (self.plugin / "bin").mkdir(parents=True)
        for folder in ("agents", "codex", "skills"):        # copied: rendered material must stay under the root
            shutil.copytree(PLUGIN / folder, self.plugin / folder)
        for folder in ("lib", "shim", "hooks"):
            (self.plugin / folder).symlink_to(PLUGIN / folder)
        self.tool = str(self.plugin / "bin" / "harness-work")
        shutil.copy2(PLUGIN / "bin" / "harness-work", self.tool)
        (self.plugin / "bin" / "harness-board").symlink_to(PLUGIN / "bin" / "harness-board")
        executable(str(self.plugin / "bin" / "harness-codex"),
                   f"#!{sys.executable} -IS\nSTATE = {str(self.fake_dir)!r}\n" + FAKE_CODEX_CHECK)
        self.codex = executable(str(self.fake_dir / "codex"), f"#!{sys.executable} -IS\n" + FAKE_CODEX)
        self.config = {"main": os.path.realpath(self.repo), "scenario": self.scenario_path, "modes": {},
                       "entry": shlex.join(["python3", str((self.plugin / "hooks" / "codex_pretool.py").resolve())])}
        self.set_modes({})
        self.set_ready(READY)
        self.addCleanup(self.kill_fakes)

    # ----------------------------------------------------------- the fakes
    def set_modes(self, modes):
        self.config["modes"] = {str(n): mode for n, mode in modes.items()}
        write(str(self.fake_dir / "fakecodex.json"), json.dumps(self.config))

    def set_ready(self, reply):
        write(str(self.fake_dir / "check.json"), json.dumps(reply))

    def lines_of(self, name):
        return [json.loads(line) for line in read_text(str(self.fake_dir / name)).splitlines() if line.strip()]

    def exec_calls(self):
        """Each `codex exec` the fake saw, in order: {argv, stdin, cwd, env, pid, pgid, sid, child}."""
        return self.lines_of("codex.log")

    def check_calls(self):
        """The argv of each `harness-codex` call."""
        return self.lines_of("check.log")

    def kill_fakes(self):
        """Whatever a failed test left running: each fake's process group, never this one's, and its child."""
        for call in self.exec_calls():
            if call.get("pgid") and call["pgid"] != os.getpgid(0):
                try:
                    os.killpg(call["pgid"], signal.SIGKILL)
                except OSError:
                    pass
            if call.get("child") and call["child"] != os.getpid():
                try:
                    os.kill(call["child"], signal.SIGKILL)
                except OSError:
                    pass

    # ----------------------------------------------------------- running harness-work
    def codex_env(self, **extra):
        return self.env(HARNESS_DRIVER="codex", HARNESS_CODEX=self.codex,
                        CODEX_HOME=os.path.join(self.home, ".codex"), **extra)

    def work(self, *args, env=None, cwd=None):
        """The copied harness-work: its first run, and every dispatch that may launch, a process of its own; the
        rest in this process."""
        launching = tuple(args[:1]) == ("dispatch",) and "--dry-run" not in args
        if launching or not self.ran_a_process:
            self.ran_a_process = True
            p = subprocess.run([sys.executable, self.tool, *args], cwd=cwd or self.repo, env=env or self.env(),
                               capture_output=True, text=True, timeout=120)
        else:
            p = run_in_process(self.tool, args=args, cwd=cwd or self.repo, env=env or self.env())
        self.assertNotIn("Traceback", p.stderr)
        return p

    def dispatch(self, *flags, env=None):
        return self.work("dispatch", *flags, env=env or self.codex_env())

    # ----------------------------------------------------------- what happened
    def started_tickets(self):
        """Tickets whose start comment or status edit reached the board."""
        return {int(argv[2]) for argv in self.gh_calls() if argv[:2] in (["issue", "edit"], ["issue", "comment"])}

    def assertNothingStarted(self):
        self.assertEqual(self.exec_calls(), [])
        self.assertEqual(self.run_records(), [])
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".claude", "worktrees")))
        self.assertEqual(self.started_tickets(), set())
        self.assertEqual(self.claude_calls(), [])

    def assertPrompt(self, call, n):
        """The orchestrator's stdin: the rendered work skill, then its `Arguments: N` line. Returns what follows the
        skill."""
        rendered = work_skill(self.plugin)
        self.assertTrue(call["stdin"].startswith(rendered), call["stdin"][:300])
        rest = call["stdin"][len(rendered):]
        self.assertRegex(rest, ARGUMENTS_RE.format(n))
        return rest

    # ----------------------------------------------------------- the launch
    def test_dispatch_only_launches_orchestrator(self):
        self.scenario(issues=[issue(), issue(13, title="Second")], ready=[ready_row(12), ready_row(13, "Second")])
        p = self.dispatch("--only", "12", env=self.codex_env(**SECRETS))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        [call] = self.exec_calls()
        [record] = self.run_records()
        wt = self.worktree_path()
        argv = call["argv"]
        self.assertIn("exec", argv)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertEqual(os.path.realpath(argv[argv.index("-C") + 1]), wt)
        self.assertEqual(argv[argv.index("-m") + 1], SOL)
        self.assertIn('model_reasoning_effort="high"', argv)
        self.assertIn("--json", argv)
        self.assertEqual(os.path.realpath(argv[argv.index("-o") + 1]),
                         os.path.realpath(os.path.join(self.runs_dir(), record["id"] + ".final")))
        self.assertEqual(argv[-1], "-")                                  # the prompt comes on stdin
        self.assertIn("mcp_servers.probe.enabled=false", argv)           # the configured MCP server closed
        self.assertEqual(os.path.realpath(call["cwd"]), wt)
        self.assertNotIn("draft PR #", self.assertPrompt(call, 12))
        env = call["env"]
        self.assertEqual(env.get("HARNESS_DRIVER"), "codex")
        self.assertNotIn("HARNESS_ROLE", env)                            # the main session, no role
        for name, value in SECRETS.items():
            self.assertNotIn(name, env)
            self.assertNotIn(value, json.dumps(call))
        path = [os.path.realpath(p) for p in env.get("PATH", "").split(os.pathsep) if p]
        for folder in ("bin", "shim"):                                   # the harness tools and gh on PATH
            self.assertIn(os.path.realpath(self.plugin / folder), path)
        self.assertNotEqual(call["sid"], os.getsid(0))                   # detached: a session of its own
        self.assertNotIn(13, self.started_tickets())
        self.assertEqual(self.claude_calls(), [])

    def test_record_and_start_comment(self):
        labels = ("task", "status:ready", "size:L", "risk:high")        # routed to xhigh; the orchestrator is high
        self.scenario(issues=[issue(labels=labels)], ready=[ready_row(12, labels=labels)])
        p = self.dispatch("--only", "12")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        [record] = self.run_records()
        record = Keys(record)
        self.assertEqual((record["ticket"], record["driver"], record["venue"], record["model"], record["effort"],
                          record["branch"], os.path.realpath(str(record["worktree"])), record["repo"],
                          record["ended_at"]),
                         (12, "codex", "codex", SOL, "high", BRANCH, self.worktree_path(), os.path.realpath(self.repo),
                          None))
        self.assertTrue(record["id"].startswith(f"{self.key}-12-"), record["id"])
        self.assertEqual(record["log"], os.path.join(self.runs_dir(), record["id"] + ".log"))
        self.assertIsInstance(record["pid"], int)
        [call] = self.exec_calls()
        self.assertEqual(call["argv"][call["argv"].index("-m") + 1], record["model"])
        self.assertIn('model_reasoning_effort="high"', call["argv"])

        bodies = [a[a.index("--body") + 1] for a in self.gh_calls() if a[:3] == ["issue", "comment", "12"]]
        firsts = [b.splitlines()[0] for b in bodies if b.startswith("Started on ")]
        self.assertEqual(len(firsts), 1, bodies)
        started = firsts[0]
        self.assertTrue(started.startswith(f"Started on {BRANCH} ("), started)
        self.assertTrue(started.endswith(", codex)"), started)

        self.assertTrue(wait_for(lambda: pid_gone(record["pid"])))
        events = []
        for line in read_text(record["log"]).splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        self.assertIn("fake-thread-12", [e.get("thread_id") for e in events if isinstance(e, dict)])   # its stdout

        [row] = self.ok_json("runs", "--json")
        self.assertEqual(row.get("driver"), "codex")
        [line] = [ln for ln in self.ok("runs").stdout.splitlines() if "#12" in ln]
        self.assertIn("codex", line)

    # ----------------------------------------------------------- refusals
    def test_check_not_ready_launches_nothing(self):
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        self.set_ready(NOT_READY)
        p = self.dispatch("--only", "12")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("canary", p.stderr)                                # the item that is not ready
        self.assertTrue(self.check_calls(), "harness-codex check was never asked")
        args = self.check_calls()[0]
        self.assertEqual(args[0], "check")
        self.assertIn("--json", args)
        self.assertEqual(os.path.realpath(args[args.index("--repo") + 1]), os.path.realpath(self.repo))
        self.assertNothingStarted()

        self.set_ready(READY)                                            # ready: the same dispatch launches
        p = self.dispatch("--only", "12")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.exec_calls()), 1)

    def test_codex_hold_stops_and_subscription_hold_does_not(self):
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        self.write_budget("codex", 2, "Codex usage limit (#9)")
        for flags in ((), ("--only", "12"), ("--after", "11")):
            with self.subTest(flags=flags):
                p = self.dispatch(*flags)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn("budget", p.stderr)
                self.assertIn("codex", p.stderr.lower())
        self.assertNothingStarted()

        self.write_budget("subscription", 2, "usage limit")             # the codex budget available again
        p = self.dispatch("--after", "11")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        [call] = self.exec_calls()
        self.assertPrompt(call, 12)
        [record] = self.run_records()
        self.assertEqual((record["ticket"], record["ended_at"]), (12, None))
        self.assertIsNotNone(exhausted(self.read_json(self.budgets_path())["subscription"]))
        self.assertEqual(self.claude_calls(), [])

    def test_api_and_venue_rejected(self):
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        for flags, named in ((("--api",), "--api"), (("--venue", "headless"), "--venue"),
                             (("--venue", "bg"), "--venue")):
            with self.subTest(flags=flags):
                p = self.dispatch("--only", "12", *flags)
                self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertIn(named, p.stderr)
        self.assertNothingStarted()

        p = self.dispatch("--only", "12")                               # without them the same dispatch launches
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.exec_calls()), 1)

    def test_ops_ticket_skipped(self):
        self.scenario(issues=[issue(12, labels=OPS_LABELS, title="Fill in the blank regions"),
                              issue(13, title="Second ticket")],
                      ready=[ready_row(12, "Fill in the blank regions", labels=OPS_LABELS),
                             ready_row(13, "Second ticket")])
        p = self.dispatch()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        skips = [ln for ln in p.stdout.splitlines() if ln.startswith("skip #12:")]
        self.assertEqual(len(skips), 1, p.stdout)
        self.assertIn("ops", skips[0].lower())
        [call] = self.exec_calls()
        self.assertPrompt(call, 13)
        self.assertEqual([r["ticket"] for r in self.run_records()], [13])
        self.assertNotIn(12, self.started_tickets())
        self.assertEqual(self.claude_calls(), [])

    # ----------------------------------------------------------- the sweep, the stop and the redispatch
    def test_sweep_outcomes_table(self):
        titles = {21: "Lands", 22: "Hits the limit", 23: "Fails", 24: "Crashes after its turn", 25: "Hangs"}
        self.scenario(issues=[issue(n, title=t) for n, t in titles.items()],
                      ready=[ready_row(n, t) for n, t in titles.items()])

        # stop: a launch that never posts "Started on" is stopped with its whole process group, its record in error
        self.set_modes({25: "no-start"})
        p = self.dispatch("--only", "25", env=self.codex_env(HARNESS_START_WAIT="2"))
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        calls = self.exec_calls()
        self.assertEqual(len(calls), 1, p.stdout + p.stderr)
        hung = calls[0]
        [record] = self.run_records()
        self.assertEqual(record["ticket"], 25)
        self.assertTrue(record["ended_at"], record)
        self.assertEqual(record["outcome"], "error")
        for pid in (hung["pid"], hung["child"]):
            self.assertTrue(wait_for(lambda: pid_gone(pid), 10), f"pid {pid} still running")

        # ok, usage-limit, error, and a completed turn that exits 1: launched together, closed by one sweep
        cases = {21: ("ok", "ok"), 22: ("usage-limit", "usage-limit"), 23: ("error", "error"),
                 24: ("crash", "error")}
        self.set_modes({n: c[0] for n, c in cases.items()})
        p = self.dispatch("--only", ",".join(str(n) for n in cases))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        records = {r["ticket"]: r for r in self.run_records() if r["ticket"] in cases}
        self.assertEqual(sorted(records), sorted(cases))
        for n, r in records.items():
            self.assertIsNone(r["ended_at"], r)
            self.assertTrue(wait_for(lambda: pid_gone(r["pid"])), f"#{n} still running")
        # after the runs: #21 landed and closed, the rest still in progress with no pull request
        self.scenario(issues=[issue(21, labels=IN_PROGRESS, state="CLOSED", title=titles[21])]
                      + [issue(n, labels=IN_PROGRESS, title=titles[n]) for n in (22, 23, 24)])
        rows = {r["ticket"]: r for r in self.ok_json("runs", "--sweep", "--json")}
        self.assertEqual({n: rows[n]["outcome"] for n in cases}, {n: c[1] for n, c in cases.items()})
        for n in cases:
            self.assertTrue(rows[n]["ended_at"], rows[n])
        budgets = self.read_json(self.budgets_path())
        self.assertIsNotNone(exhausted(budgets.get("codex")), budgets)
        self.assertIsNone(exhausted(budgets.get("subscription")), budgets)
        self.assertIsNone(exhausted(budgets.get("api")), budgets)

        # three usage-limit runs are the budget's fault: they never cap the ticket's redispatch
        for k in (1, 2):
            self.write_run(22, id=f"{self.key}-22-2026112{k}100000-00000000000{k}", venue="codex", driver="codex",
                           branch=records[22]["branch"], worktree=records[22]["worktree"], pid=self.dead_pid(),
                           started_at=iso_ago(hours=4 + k), ended_at=iso_ago(hours=3 + k), outcome="usage-limit")
        self.ok("budget", "reset", "codex", env=self.codex_env())
        p = self.ok("dispatch", "--dry-run", env=self.codex_env())
        self.assertTrue([ln for ln in p.stdout.splitlines() if ln.startswith("would start #22 ")], p.stdout)
        self.assertFalse([ln for ln in p.stdout.splitlines() if ln.startswith("skip #22")], p.stdout)

    def test_redispatch_carries_draft_paragraph(self):
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        p = self.dispatch("--only", "12")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        [first] = self.run_records()
        self.assertTrue(wait_for(lambda: pid_gone(first["pid"])))
        # the turn ended with the ticket still in progress and only draft PR #41 open: an early end
        self.scenario(issues=[issue(labels=IN_PROGRESS)], prs=draft(41))
        [row] = self.ok_json("runs", "--sweep", "--json")
        self.assertEqual((row["outcome"], row.get("draft_pr")), ("early", 41))

        p = self.dispatch("--only", "12")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        calls = self.exec_calls()
        self.assertEqual(len(calls), 2)
        self.assertNotIn("draft PR #", self.assertPrompt(calls[0], 12))
        again = self.assertPrompt(calls[1], 12)
        self.assertIn("draft PR #41 is open", again)
        self.assertLess(again.index("Arguments: 12"), again.index("draft PR #41"))
        self.assertEqual(os.path.realpath(calls[1]["cwd"]), self.worktree_path())

    def test_dry_run_header(self):
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        p = self.ok("dispatch", "--dry-run", env=self.codex_env())
        lines = p.stdout.splitlines()
        self.assertIn("driver codex", lines[0])
        self.assertTrue([ln for ln in lines if ln.startswith("would start #12 ")], p.stdout)
        self.assertNothingStarted()
        claude = self.ok("dispatch", "--dry-run")                        # Claude's header is unchanged
        self.assertNotIn("driver", claude.stdout.splitlines()[0])


if __name__ == "__main__":
    unittest.main()
