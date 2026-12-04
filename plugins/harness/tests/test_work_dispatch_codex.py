"""harness-work dispatch under the Codex driver (#567): one detached `codex exec` orchestrator per ticket, its run
record, its refusals and the sweep that closes it; since #601 without the managed one-shot shell policy.

The fixture (work_support.CodexDispatchFixture) copies harness-work into a plugin folder of its own beside a fake
`harness-codex check` (the readiness its check.json gives) and runs work_support.FAKE_CODEX as HARNESS_CODEX, so
nothing reaches the real Codex CLI, the network or ~/.codex. A dispatch that may launch is always a process of its own:
the orchestrator it leaves behind must not be a child of this one.

Run: python3 -m unittest discover -s plugins/harness/tests -p "test_work_dispatch_codex.py" -v
"""

from __future__ import annotations

import unittest

from work_support import *  # noqa: F401,F403

SOL = CODEX_SOL                     # the orchestrator's model, at high effort, whatever the ticket's labels
SECRETS = {"OPENAI_API_KEY": "sk-openai-fake-1", "CODEX_API_KEY": "codex-fake-2", "ANTHROPIC_API_KEY": "sk-ant-fake-3",
           "GH_TOKEN": "ghp-fake-4", "GITHUB_TOKEN": "ghs-fake-5", "CLAUDE_CODE_OAUTH_TOKEN": "oauth-fake-6"}
READY = CODEX_READY
OPS_LABELS = ("ops", "status:ready", "size:S", "risk:low", "needs-local")
BYPASS = "--dangerously-bypass-approvals-and-sandbox"


def not_ready(name):
    """harness-codex check's reply with only the item `name` (trust, hooks or canary) failing."""
    details = {"trust": "saved main-clone trust required", "hooks": "install the adapter", "canary": "never run"}
    return {"ready": False, "items": [{"name": n, "ok": n != name, "detail": d if n == name else "ok"}
                                      for n, d in details.items()]}


class CodexDispatch(CodexDispatchFixture):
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

    def test_launches_without_managed_policy_or_one_shot_shell(self):
        # #601: no /etc/codex/requirements.toml (configRequirements/read answers none) and codex-cli's stock
        # interactive shell (exec_command without timeout_ms, and write_stdin). With trust, the guard hook and the
        # canary in place the orchestrator launches, its per-run hardening kept.
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        self.set_probes(managed=False, shell="interactive")
        p = self.dispatch("--only", "12")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        [call] = self.exec_calls()
        self.assertPrompt(call, 12)
        argv = call["argv"]
        self.assertIn(BYPASS, argv)
        disabled = {v for k, v in zip(argv, argv[1:]) if k == "--disable"}
        for feature in ("unified_exec", "unified_exec_tty", "apps", "plugins", "multi_agent", "multi_agent_v2"):
            self.assertIn(feature, disabled)
        self.assertNotIn("hooks", disabled)                              # the guard hooks stay on
        settings = {v for k, v in zip(argv, argv[1:]) if k == "-c"}
        for setting in ('web_search="disabled"', "agents.enabled=false", "mcp_servers.probe.enabled=false"):
            self.assertIn(setting, settings)
        [record] = self.run_records()
        self.assertEqual((record["ticket"], record.get("driver"), record["ended_at"]), (12, "codex", None))

    # ----------------------------------------------------------- refusals
    def test_check_not_ready_launches_nothing(self):
        # Each item harness-codex check reports failing (trust, hooks, canary) refuses before anything starts,
        # naming the item.
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        for name in ("trust", "hooks", "canary"):
            with self.subTest(item=name):
                self.set_ready(not_ready(name))
                p = self.dispatch("--only", "12")
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn(name, p.stderr)                            # the item that is not ready
                self.assertNothingStarted()
        self.assertTrue(self.check_calls(), "harness-codex check was never asked")
        args = self.check_calls()[0]
        self.assertEqual(args[0], "check")
        self.assertIn("--json", args)
        self.assertEqual(os.path.realpath(args[args.index("--repo") + 1]), os.path.realpath(self.repo))

        self.set_ready(READY)                                            # ready: the same dispatch launches
        p = self.dispatch("--only", "12")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.exec_calls()), 1)

    def test_worktree_trust_and_hook_refuse_without_managed_policy(self):
        # #601: with no managed policy and the stock interactive shell, missing saved trust or a missing guard hook
        # in the ticket's worktree still refuses the orchestrator, naming the item: no codex exec, no live run.
        self.scenario(issues=[issue(), issue(13, title="Second")], ready=[ready_row(12), ready_row(13, "Second")])
        for n, missing, named in ((12, "trusted", "trust"), (13, "hook", "hook")):
            with self.subTest(missing=missing):
                self.set_probes(**dict({"managed": False, "shell": "interactive", "trusted": True, "hook": True},
                                       **{missing: False}))
                p = self.dispatch("--only", str(n))
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn(named, p.stderr.lower())
                self.assertEqual(self.exec_calls(), [])
                self.assertFalse([r for r in self.run_records() if not r.get("ended_at")], self.run_records())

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

    # ----------------------------------------------------------- a worktree plugin (#600)
    def worktree_plugins(self):
        """The fixture's plugin committed in a repository of its own, its guard folders real files; self.tool and
        self.plugin become those of a linked worktree. Returns (the main checkout's plugin, a sibling worktree's)."""
        harness = Path(self.mk("harness"))
        main = harness / "plugins" / "harness"
        skip = shutil.ignore_patterns("__pycache__")
        for folder in ("agents", "bin", "codex", "hooks", "lib", "shim", "skills"):
            shutil.copytree(PLUGIN_DIR / folder, main / folder, ignore=skip)
        shutil.copy2(self.plugin / "bin" / "harness-codex", main / "bin" / "harness-codex")     # the fake check
        write(str(harness / ".gitignore"), "__pycache__/\n")
        self.git(str(harness), "init", "-q", "-b", "main")
        self.git(str(harness), "add", "-A")
        self.git(str(harness), "commit", "-q", "-m", "plugin")
        trees = []
        for name in ("ticket", "sibling"):
            tree = Path(self.tmp) / f"harness-{name}"
            self.git(str(harness), "worktree", "add", "-q", "-b", name, str(tree))
            trees.append(tree / "plugins" / "harness")
        self.plugin, sibling = trees
        self.tool = str(self.plugin / "bin" / "harness-work")
        return main, sibling

    def register_adapter(self, plugin):
        """`plugin`'s adapter as the user hook, in hooks.json and in what the fake Codex lists."""
        self.config["entry"] = shlex.join(["python3", str(plugin / "hooks" / "codex_pretool.py")])
        self.set_modes({})
        hook = {"type": "command", "command": self.config["entry"], "timeout": 40}
        write(os.path.join(self.home, ".codex", "hooks.json"),
              json.dumps({"hooks": {"PreToolUse": [{"hooks": [hook]}]}}))

    def test_worktree_plugin_dispatches_on_the_main_adapter(self):
        # #600: the launch's own hook check accepts main's registered adapter for a worktree plugin whose guard
        # matches it, and still refuses another path or a changed guard (the readiness reply here says ready).
        numbers = (12, 13, 14)
        self.scenario(issues=[issue(n, title=f"Ticket {n}") for n in numbers],
                      ready=[ready_row(n, f"Ticket {n}") for n in numbers])
        main, sibling = self.worktree_plugins()
        self.register_adapter(main)
        p = self.dispatch("--only", "12")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        [call] = self.exec_calls()
        self.assertPrompt(call, 12)

        guard = self.plugin / "lib" / "harness_lib" / "shellwalk.py"
        original = guard.read_bytes()
        for n, case in ((13, "changed guard"), (14, "sibling adapter")):
            with self.subTest(case=case):
                guard.write_bytes(original + b"\n" if case == "changed guard" else original)
                self.register_adapter(sibling if case == "sibling adapter" else main)
                p = self.dispatch("--only", str(n))
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn("hook", p.stderr.lower())
                self.assertEqual(len(self.exec_calls()), 1, p.stdout + p.stderr)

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
