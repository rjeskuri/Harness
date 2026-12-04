"""harness-work dispatch's automatic fallback to Codex on a Claude usage limit (#574).

HARNESS_DRIVER_FALLBACK=codex (read as HARNESS_DRIVER is: the environment, the project's committed settings, the
machine's) lets a dispatch under the Claude driver plan its tickets under Codex while the subscription budget is
exhausted by a verified usage-limit refusal: a run record's `usage_limit` (the sweep's note_usage_limit, #164) whose
`until` is the live hold's own. Each run it launches is a Codex orchestrator whose record carries
"driver_from": "fallback"; the subscription hold stays as it is, the codex budget still holds the fallback, and a
ticket with a live (or unknown-liveness) Claude run is skipped. Without the setting the hold holds as today; a hold set
by hand, an auth or billing failure, a crash or an older refusal never falls back; after the reset new launches are
Claude again while running Codex runs go on; --all-projects still holds.

The fixture is work_support.CodexDispatchFixture (the fake `harness-codex check` and FAKE_CODEX, the fake claude). A
dispatch that may launch is a process of its own; the rest after a test's first run run in this process.

Run: python3 -m unittest discover -s plugins/harness/tests -p "test_work_dispatch_fallback.py" -v
"""

from __future__ import annotations

import unittest

from work_support import *  # noqa: F401,F403

SESSION = "1a2b3c4d-1111-4aaa-8bbb-000000000001"   # the bg session that hit the limit; its bg_id is the first 8
LIMITED = SESSION[:8]
FLAGS = ((), ("--only", "12"), ("--after", "11"))  # plain dispatch, --only and --after: each plans #12 alone
LIMITED_REASON = f"usage limit: {SESSION_LIMIT_TEXT} (#40, session {LIMITED})"


def utc(**delta):
    """The budgets' and run records' stamp `delta` from now (UTC, whole seconds)."""
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


def transcript_stamp(when):
    """A transcript entry's timestamp (`...T10:11:06.486Z`)."""
    return when.strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond // 1000:03d}Z"


def auth_error(when):
    """The last main-thread assistant entry of a session refused for its credentials: an API error, not a usage
    limit."""
    entry = usage_limit_refusal(transcript_stamp(when), resets_at=None, text="Invalid API key · Please run /login")
    entry.update(apiError="authentication_failed", apiErrorStatus=401, error="authentication_failed")
    return entry


class FallbackDispatch(CodexDispatchFixture):
    # ----------------------------------------------------------- environments
    def claude_env(self, **extra):
        """The Claude driver (HARNESS_DRIVER unset), no fallback; the fake Codex reachable, so a wrong Codex launch
        shows in exec_calls."""
        return self.env(**dict({"HARNESS_CODEX": self.codex, "CODEX_HOME": os.path.join(self.home, ".codex")},
                               **extra))

    def fallback_env(self, **extra):
        return self.claude_env(**dict({"HARNESS_DRIVER_FALLBACK": "codex"}, **extra))

    @staticmethod
    def agents(states):
        """`claude agents --json` listing {bg_id: state}."""
        return json.dumps([{"id": bg_id, "kind": "background", "state": state} for bg_id, state in states.items()])

    # ----------------------------------------------------------- run records and budgets
    def bg_run(self, ticket, bg_id, **fields):
        """A Claude bg dispatch record of `ticket`, live while `claude agents` lists `bg_id` in a live state."""
        return self.write_run(ticket, id=f"{self.key}-{ticket}-20261205090000-{bg_id}", venue="bg", bg_id=bg_id,
                              **fields)

    def codex_run(self, ticket, **fields):
        """A Codex orchestrator's record of `ticket` that the fallback launched."""
        return self.write_run(ticket, id=f"{self.key}-{ticket}-20261205100000-fallback", venue="codex",
                              driver="codex", driver_from="fallback", model=CODEX_SOL, effort="high", **fields)

    def sleeper(self):
        """A running process leading a process group of its own, as a Codex run's wrapper does."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"], start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def record(self, rid):
        return self.read_json(os.path.join(self.runs_dir(), rid + ".json"))

    def records_of(self, ticket):
        return [r for r in self.run_records() if r.get("ticket") == ticket]

    def budgets(self):
        path = self.budgets_path()
        return self.read_json(path) if os.path.exists(path) else {}

    def put_budget(self, name, until, reason):
        data = self.budgets()
        data[name] = {"exhausted_until": until, "reason": reason}
        write(self.budgets_path(), json.dumps(data))

    def hand_hold(self, reason, hours="3"):
        """The owner's `harness-work budget exhaust subscription`; returns the hold's until."""
        self.ok("budget", "exhaust", "subscription", "--reason", reason, "--hours", hours, env=self.claude_env())
        return self.budgets()["subscription"]["exhausted_until"]

    def verified_hold(self, hours=3):
        """The subscription hold as the sweep leaves it after a usage-limit refusal: the budget exhausted until U, and
        the limited session's record (#40's, ended since) keeping the refusal as usage_limit {"at", "until": U}.
        Returns U."""
        until = utc(hours=hours)
        at = transcript_stamp(dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10))
        self.put_budget("subscription", until, LIMITED_REASON)
        self.bg_run(40, LIMITED, ended_at=utc(minutes=-5), outcome="stopped", usage_limit={"at": at, "until": until})
        return until

    def session_run(self, ticket, last, session=SESSION):
        """A live bg run of `ticket` whose session transcript ends on the assistant entry `last`, found through its
        job file. Returns its bg_id."""
        bg_id = session[:8]
        lines = limited_transcript(session, last)
        record = self.bg_run(ticket, bg_id, started_at=transcript_start(lines))
        path = write(os.path.join(self.home, ".claude", "projects", "-limited", session + ".jsonl"),
                     "".join(json.dumps(e) + "\n" for e in lines))
        write(os.path.join(self.home, ".claude", "jobs", bg_id, "state.json"),
              json.dumps({"sessionId": session, "cwd": record["worktree"], "linkScanPath": path}))
        return bg_id

    def limited_session(self, ticket=40):
        """`ticket`'s live bg session, its transcript ending on a usage-limit refusal ten minutes ago that resets in
        three hours: a dispatch's own sweep marks the subscription budget from it. Returns (its bg_id, the reset's
        stamp, derived here from the refusal's resetsAt)."""
        at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10)
        resets = int((at + dt.timedelta(hours=3)).timestamp())
        bg_id = self.session_run(ticket, usage_limit_refusal(transcript_stamp(at), resets_at=resets))
        return bg_id, epoch_iso(resets)

    def fresh(self):
        """No run records, sessions or budgets: a row of its own in the same project."""
        for path in (self.runs_dir(), os.path.join(self.home, ".claude", "jobs"),
                     os.path.join(self.home, ".claude", "projects")):
            shutil.rmtree(path, True)
        if os.path.exists(self.budgets_path()):
            os.unlink(self.budgets_path())

    # ----------------------------------------------------------- what happened
    def bg_calls(self):
        return [c for c in self.claude_calls() if "--bg" in c["argv"]]

    def assertHeld(self, p, until=None):
        """The subscription hold as today: exit 1 naming the subscription budget (and its until), nothing started for
        #12 under either driver."""
        out = p.stdout + p.stderr
        self.assertEqual(p.returncode, 1, out)
        self.assertIn("subscription", p.stderr)
        if until:
            self.assertIn(until, out)
        self.assertEqual(self.exec_calls(), [], out)
        self.assertEqual(self.bg_calls(), [], out)
        self.assertEqual(self.records_of(12), [], out)
        self.assertEqual(self.started_tickets(), set(), out)

    def assertFallback(self, record, n):
        """`record` is the open record of a Codex orchestrator of #n that the fallback launched."""
        self.assertEqual((record.get("ticket"), record.get("driver"), record.get("venue"), record.get("driver_from"),
                          record.get("ended_at")), (n, "codex", "codex", "fallback", None), record)

    def limited_board(self):
        self.scenario(issues=[issue(12), issue(40, labels=IN_PROGRESS, title="Limited")], ready=[ready_row(12)])

    # ----------------------------------------------------------- DoD 1: unset, the hold holds as today
    def test_unset_holds_as_today(self):
        self.limited_board()
        bg_id, until = self.limited_session()
        agents = self.agents({bg_id: "blocked"})
        unset = (("unset", {}), ("blank", {"HARNESS_DRIVER_FALLBACK": ""}),
                 ("HARNESS_DRIVER=claude, unset", {"HARNESS_DRIVER": "claude"}))
        for name, extra in unset:
            for flags in FLAGS + (("--dry-run",),):
                with self.subTest(setting=name, flags=flags):
                    p = self.work("dispatch", *flags, env=self.claude_env(FAKECLAUDE_AGENTS=agents, **extra))
                    self.assertHeld(p, until)
        # the hold is the sweep's, from the refusal: the budget and the limited session's record name its reset
        self.assertEqual(self.budgets()["subscription"]["exhausted_until"], until)
        [limited] = self.records_of(40)
        self.assertEqual((limited.get("usage_limit") or {}).get("until"), until)
        self.assertIsNone(limited["ended_at"])

        # the control: the same state with the setting plans #12 under Codex
        data = self.ok_json("dispatch", "--dry-run", "--json", env=self.fallback_env(FAKECLAUDE_AGENTS=agents))
        self.assertEqual(data["venue"], "codex", data)
        self.assertEqual([row["number"] for row in data["plan"]], [12], data)
        self.assertEqual(self.exec_calls(), [])
        self.assertEqual(self.records_of(12), [])

    # ----------------------------------------------------------- DoD 2: a usage-limit hold falls back to Codex
    def test_usage_limit_hold_falls_back_to_codex(self):
        # plain, --only and --after under the fallback, then the manual switch: each in a fresh project whose #40 bg
        # session is blocked on a usage-limit refusal that the dispatch's own sweep finds
        rows = [("fallback", flags) for flags in FLAGS] + [("HARNESS_DRIVER=codex", ("--only", "12"))]
        for i, (driver, flags) in enumerate(rows):
            with self.subTest(driver=driver, flags=flags):
                if i:
                    self.setUp()
                self.limited_board()
                bg_id, until = self.limited_session()
                states = {"FAKECLAUDE_AGENTS": self.agents({bg_id: "blocked"})}
                env = self.fallback_env(**states) if driver == "fallback" else self.codex_env(**states)
                if i == 0:              # the codex budget still holds the fallback: nothing starts while it is out
                    self.put_budget("codex", utc(hours=2), "Codex usage limit (#9 dispatch)")
                    p = self.dispatch(*flags, env=env)
                    self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                    self.assertEqual((self.exec_calls(), self.bg_calls(), self.records_of(12), self.started_tickets()),
                                     ([], [], [], set()), p.stdout + p.stderr)
                    self.ok("budget", "reset", "codex", env=env)
                p = self.dispatch(*flags, env=env)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                [call] = self.exec_calls()
                self.assertPrompt(call, 12)
                self.assertEqual(call["env"].get("HARNESS_DRIVER"), "codex")
                [record] = self.records_of(12)
                if driver == "fallback":
                    self.assertFallback(record, 12)
                else:                   # the manual switch is as before: no fallback mark
                    self.assertEqual((record.get("driver"), record.get("venue")), ("codex", "codex"), record)
                    self.assertNotEqual(record.get("driver_from"), "fallback", record)
                self.assertEqual(self.bg_calls(), [])
                # the Claude hold stays as it is, and so does the limited session's run
                self.assertEqual(self.budgets()["subscription"]["exhausted_until"], until)
                [limited] = self.records_of(40)
                self.assertEqual((limited["ended_at"], (limited.get("usage_limit") or {}).get("until")),
                                 (None, until))

        # the setting from the machine's settings reads as the environment's
        write(os.path.join(self.home, ".claude", "settings.json"),
              json.dumps({"env": {"HARNESS_DRIVER_FALLBACK": "codex"}}))
        machine = self.claude_env(**states)
        data = self.ok_json("dispatch", "--dry-run", "--json", env=machine)
        self.assertEqual(data["venue"], "codex", data)
        # --all-projects holds as today, the fallback set or not
        for env in (machine, self.fallback_env(**states)):
            p = self.work("dispatch", "--all-projects", env=env)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("subscription", p.stderr)
            self.assertEqual(len(self.exec_calls()), 1)
            self.assertEqual(self.bg_calls(), [])

    # ----------------------------------------------------------- DoD 3: a hold by hand, auth, billing, crash
    def test_hand_set_hold_does_not_fall_back(self):
        self.limited_board()
        now = dt.datetime.now(dt.timezone.utc)
        at = transcript_stamp(now - dt.timedelta(hours=6))
        ended = {"ended_at": utc(minutes=-5), "exit": 1}
        bg = {"venue": "bg", "bg_id": LIMITED}
        rows = (
            # (case, the hold's reason, #40's run record or None)
            ("by hand", "by hand", None),
            ("by hand, its reason naming a usage limit", LIMITED_REASON, None),
            ("an auth failure", "auth", dict(ended, outcome="auth", **bg)),
            ("a billing failure", "billing", dict(ended, outcome="billing")),
            ("a crash", "crash", dict(ended, outcome="error", **bg)),
            ("a headless crash", "crash", dict(ended, outcome="error")),
            ("an older refusal, its reset past", "by hand",
             dict(ended, outcome="stopped", usage_limit={"at": at, "until": utc(hours=-2)}, **bg)),
            ("a refusal reset by hand, then a hold by hand", "by hand",
             dict(ended, outcome="stopped", usage_limit={"at": at, "until": utc(hours=5)}, **bg)),
        )
        for case, reason, run in rows:
            with self.subTest(case=case):
                self.fresh()
                if run:
                    self.write_run(40, **run)
                until = self.hand_hold(reason)
                p = self.work("dispatch", "--only", "12", env=self.fallback_env())
                self.assertHeld(p, until)

        with self.subTest(case="a live session ended on an auth error"):
            self.fresh()
            agents = self.agents({self.session_run(40, auth_error(now - dt.timedelta(minutes=10))): "blocked"})
            env = self.fallback_env(FAKECLAUDE_AGENTS=agents)
            data = self.ok_json("dispatch", "--dry-run", "--json", env=env)
            self.assertEqual(data["venue"], "bg", data)     # no hold: Claude's plan, no switch of provider
            self.assertIsNone(exhausted(self.budgets().get("subscription")))
            until = self.hand_hold("auth")
            self.assertHeld(self.work("dispatch", "--only", "12", env=env), until)

        # the control: in the same project, a hold the sweep set from a refusal falls back
        self.fresh()
        self.verified_hold()
        p = self.dispatch("--only", "12", env=self.fallback_env())
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        [record] = self.records_of(12)
        self.assertFallback(record, 12)
        [call] = self.exec_calls()
        self.assertPrompt(call, 12)

    # ----------------------------------------------------------- DoD 2: never beside a live Claude run
    def test_live_claude_run_not_replaced(self):
        def board(*ready):
            self.scenario(issues=[issue(12), issue(13, title="Third"), issue(40, labels=IN_PROGRESS, title="Limited"),
                                  issue(41, labels=IN_PROGRESS, title="Working")],
                          ready=[ready_row(40, "Limited"), ready_row(41, "Working")]
                          + [ready_row(n, TITLE if n == 12 else "Third") for n in ready])

        board(12)
        limited, _ = self.limited_session(40)              # blocked on the refusal: still a live Claude run
        self.bg_run(41, "work41")                          # another Claude session, working
        claude_runs = {40: limited, 41: "work41"}
        rows = (
            ("listed live", self.agents({limited: "blocked", "work41": "working"}), (), 12),
            ("liveness unknown", "not json", ("--only", "13,40,41"), 13),
        )
        for i, (case, listing, flags, n) in enumerate(rows):
            with self.subTest(case=case):
                if i:
                    board(13)
                p = self.dispatch("--json", *flags, env=self.fallback_env(FAKECLAUDE_AGENTS=listing))
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                data = json.loads(p.stdout)
                self.assertEqual([r["ticket"] for r in data["launched"]], [n], data)
                self.assertLessEqual({40, 41}, {s["number"] for s in data["skipped"]}, data["skipped"])
                calls = self.exec_calls()
                self.assertEqual(len(calls), i + 1)
                self.assertPrompt(calls[-1], n)
                [record] = self.records_of(n)
                self.assertFallback(record, n)
                self.assertEqual(self.bg_calls(), [])
                for t, bg_id in claude_runs.items():       # each Claude run its ticket's only one, still open
                    [run] = self.records_of(t)
                    self.assertEqual((run.get("bg_id"), run["ended_at"]), (bg_id, None), run)

    # ----------------------------------------------------------- DoD 4: after the reset, Claude again
    def test_back_to_claude_after_reset(self):
        numbers = (12, 13, 14, 15)
        self.scenario(issues=[issue(n, title=f"Ticket {n}") for n in numbers],
                      ready=[ready_row(n, f"Ticket {n}") for n in numbers])
        self.verified_hold()
        p = self.dispatch("--only", "12", env=self.fallback_env())
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        [first] = self.records_of(12)
        self.assertFallback(first, 12)
        self.assertEqual(self.bg_calls(), [])
        running = self.codex_run(14, pid=self.sleeper().pid)   # a fallback Codex run still working

        def passed():
            # the hold's time is over: the budget's until and the refusal that set it both in the past
            until = utc(minutes=-1)
            self.put_budget("subscription", until, LIMITED_REASON)
            self.write_run(42, id=f"{self.key}-42-20261205080000-past42", venue="bg", bg_id="past42",
                           ended_at=utc(minutes=-30), outcome="stopped",
                           usage_limit={"at": transcript_stamp(dt.datetime.now(dt.timezone.utc)
                                                               - dt.timedelta(hours=5)), "until": until})

        resets = (("budget reset subscription", lambda: self.ok("budget", "reset", "subscription",
                                                                env=self.fallback_env()), 13),
                  ("the reset time passed", passed, 15))
        for case, reset, n in resets:
            with self.subTest(case=case):
                reset()
                self.assertIsNone(exhausted(self.budgets().get("subscription")))
                codex_calls = len(self.exec_calls())
                p = self.work("dispatch", "--json", "--only", f"{n},14", env=self.fallback_env())
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                data = json.loads(p.stdout)
                self.assertEqual([r["ticket"] for r in data["launched"]], [n], data)
                [record] = self.records_of(n)
                self.assertEqual(record.get("venue"), "bg", record)
                self.assertNotEqual(record.get("driver"), "codex", record)
                self.assertIsNone(record.get("driver_from"), record)
                self.assertTrue([c for c in self.bg_calls() if f"/harness:work {n}" in c["argv"][-1]],
                                self.bg_calls())
                self.assertEqual(len(self.exec_calls()), codex_calls)       # no Codex launch
                # the running fallback run goes on under Codex: skipped, its record open and unchanged
                self.assertIn(14, {s["number"] for s in data["skipped"]}, data["skipped"])
                still = self.record(running["id"])
                self.assertEqual((still["ended_at"], still["driver"], still.get("driver_from")),
                                 (None, "codex", "fallback"), still)
                self.assertEqual(self.records_of(14), [still])

    # ----------------------------------------------------------- DoD 2 and 4: a fallback session's own dispatch
    def test_fallback_session_follow_on_dispatch(self):
        """The dispatch a fallback Codex session runs itself (its land's or park's `harness-work dispatch --after N
        --repo <main>`, cwd the main checkout) in the whole environment that session's `codex exec` got (Codex's
        shell inherits all of it): under the fallback while the verified hold is on, a Claude bg launch after the
        reset. The owner's own HARNESS_DRIVER=codex stays the manual switch."""
        numbers = (12, 13, 14, 15)
        main = os.path.realpath(self.repo)

        def board(*ready):
            self.scenario(issues=[issue(n, title=f"Ticket {n}") for n in numbers],
                          ready=[ready_row(n, f"Ticket {n}") for n in ready])

        def follow_on(after, n):
            """`after`'s session's follow-on dispatch, `n` the one ready ticket; returns (n's record, the new codex
            execs, the new bg calls)."""
            board(n)
            session = dict(self.exec_calls()[-1]["env"])   # the latest fallback session's environment, as is
            execs, bgs = len(self.exec_calls()), len(self.bg_calls())
            p = self.work("dispatch", "--json", "--after", str(after), "--repo", main, env=session, cwd=main)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            data = json.loads(p.stdout)
            self.assertEqual([r["ticket"] for r in data["launched"]], [n], data)
            [record] = self.records_of(n)
            return record, self.exec_calls()[execs:], self.bg_calls()[bgs:]

        board(*numbers)
        until = self.verified_hold()
        p = self.dispatch("--only", "12", env=self.fallback_env())
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        [record] = self.records_of(12)
        self.assertFallback(record, 12)

        with self.subTest(case="the hold still on: the session's follow-on is the fallback's"):
            record, execs, bgs = follow_on(12, 13)
            self.assertFallback(record, 13)
            [call] = execs
            self.assertPrompt(call, 13)
            self.assertEqual(bgs, [])
            self.assertEqual(self.budgets()["subscription"]["exhausted_until"], until)

        with self.subTest(case="after the reset: the session's follow-on is Claude's"):
            self.ok("budget", "reset", "subscription", env=self.fallback_env())
            self.assertIsNone(exhausted(self.budgets().get("subscription")))
            record, execs, bgs = follow_on(13, 14)
            self.assertEqual((record.get("venue"), record.get("driver_from")), ("bg", None), record)
            self.assertNotEqual(record.get("driver"), "codex", record)
            self.assertEqual(execs, [], [c["argv"] for c in execs])          # no Codex launch
            self.assertTrue([c for c in bgs if "/harness:work 14" in c["argv"][-1]], bgs)

        with self.subTest(case="the owner's HARNESS_DRIVER=codex after the reset: the manual switch"):
            board(15)
            execs = len(self.exec_calls())
            p = self.dispatch("--only", "15", env=self.codex_env(HARNESS_DRIVER_FALLBACK="codex"))
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            [call] = self.exec_calls()[execs:]
            self.assertPrompt(call, 15)
            [record] = self.records_of(15)
            self.assertEqual((record.get("driver"), record.get("venue")), ("codex", "codex"), record)
            self.assertNotEqual(record.get("driver_from"), "fallback", record)


if __name__ == "__main__":
    unittest.main()
