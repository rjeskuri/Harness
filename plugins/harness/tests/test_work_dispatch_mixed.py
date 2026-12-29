"""harness-work dispatch with both drivers (#568): one live-run ceiling across Claude and Codex runs.

A live run of either driver keeps the other from launching its ticket; --max counts the live runs of both; a run whose
liveness cannot be read counts as live; a ticket's live role runs block a new orchestrator for it without taking slots;
a run of one driver that ended early is picked up by the other on the same branch, worktree and PR with the ticket's
attempts kept, and the redispatch cap counts the ended runs of both; two dispatches at once, one per driver, launch a
ready ticket once.

The fixture is work_support.CodexDispatchFixture: the fake `harness-codex check` and FAKE_CODEX under the Codex driver
(codex_env), the fake claude under Claude's (env). A dispatch that may launch is a process of its own; the dry runs and
attempts after a test's first run run in this process.

Run: python3 -m unittest discover -s plugins/harness/tests -p "test_work_dispatch_mixed.py" -v
"""

from __future__ import annotations

import unittest

from work_support import *  # noqa: F401,F403

DRIVERS = ("claude", "codex")
REDISPATCH_CAP = 3                  # the design's REDISPATCH_MAX: three ended runs of a ticket in 7 days
NOT_COUNTED = ("usage-limit",)      # the ticket: a usage-limit outcome of either driver never counts toward the cap
# A role run's supervisor, as harness_lib.roles launches it: a process group leader holding the `alive` lease beside
# its log. It writes one byte to the pipe fd once the lease is held.
LEASE_HOLDER = ("import fcntl, os, sys, time\n"
                "lease = open(sys.argv[1], 'a')\n"
                "fcntl.flock(lease, fcntl.LOCK_EX)\n"
                "os.write(int(sys.argv[2]), b'1')\n"
                "time.sleep(90)\n")


class MixedDispatch(CodexDispatchFixture):
    # ----------------------------------------------------------- running a dispatch under either driver
    def driver_env(self, driver, **extra):
        return self.codex_env(**extra) if driver == "codex" else self.env(**extra)

    def plan(self, driver, *flags, **extra):
        """A dry run under `driver`: (the planned ticket numbers in order, {skipped number: its entry}, live ids)."""
        data = self.ok_json("dispatch", "--dry-run", "--json", *flags, env=self.driver_env(driver, **extra))
        return [row["number"] for row in data["plan"]], {s["number"]: s for s in data["skipped"]}, data["live"]

    def real(self, driver, *flags, **extra):
        """A real dispatch under `driver` (a process of its own): its --json result."""
        p = self.work("dispatch", "--json", *flags, env=self.driver_env(driver, **extra))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def bg_calls(self):
        return [c for c in self.claude_calls() if "--bg" in c["argv"]]

    def launched_tickets(self):
        """The ticket of every session launched by either driver (claude --bg, codex exec), sorted."""
        found = [re.search(r"/harness:work (\d+)", c["argv"][-1]) for c in self.bg_calls()]
        found += [re.search(r"(?m)^Arguments: (\d+)\s*$", c["stdin"]) for c in self.exec_calls()]
        return sorted(int(m.group(1)) for m in found)

    # ----------------------------------------------------------- run and role records
    def reset_runs(self):
        shutil.rmtree(self.runs_dir(), True)
        shutil.rmtree(self.roles_dir(), True)

    def record(self, rid):
        return self.read_json(os.path.join(self.runs_dir(), rid + ".json"))

    def sleeper(self):
        """A running process leading a process group of its own, as a Codex run's sh wrapper does."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"], start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def codex_run(self, ticket, tag, **fields):
        """A Codex dispatch record of `ticket` (driver and venue codex), unended unless `fields` end it."""
        return self.write_run(ticket, id=f"{self.key}-{ticket}-20261204100000-{tag}", venue="codex", driver="codex",
                              model=CODEX_SOL, effort="high", **fields)

    def bg_run(self, ticket, bg_id, **fields):
        """A Claude bg dispatch record of `ticket`, live while `claude agents` lists `bg_id` in a live state."""
        return self.write_run(ticket, id=f"{self.key}-{ticket}-20261204090000-{bg_id}", venue="bg", bg_id=bg_id,
                              **fields)

    @staticmethod
    def agents(states):
        """`claude agents --json` listing {bg_id: state}."""
        return json.dumps([{"id": bg_id, "kind": "background", "state": state} for bg_id, state in states.items()])

    def roles_dir(self):
        return os.path.join(self.home, ".claude", "harness", "repos", self.key, "roles")

    def lease_holder(self, lease):
        read_end, write_end = os.pipe()
        proc = subprocess.Popen([sys.executable, "-c", LEASE_HOLDER, lease, str(write_end)], pass_fds=(write_end,),
                                start_new_session=True, stdin=subprocess.DEVNULL)
        os.close(write_end)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.assertEqual(os.read(read_end, 1), b"1")
        os.close(read_end)
        return proc.pid

    def role_run(self, ticket, state):
        """A Codex coder role run of `ticket` in this repository, in #562's record shape: `live` (no ended_at, its pid a
        running process group leader that holds the `alive` lease beside its log), `ended` (ended_at and outcome ok,
        its pid gone, the lease free) or `dead` (no ended_at, but its pid gone and the lease free)."""
        rid = f"20261204120000-{ticket}-coder-{os.urandom(8).hex()}"
        folder = os.path.join(self.runs_dir(), rid)
        log = write(os.path.join(folder, "events.jsonl"), "")
        lease = os.path.join(folder, "alive")
        if state == "live":
            pid = self.lease_holder(lease)
        else:
            write(lease, "")
            pid = self.dead_pid()
        ended = state == "ended"
        record = {"id": rid, "ticket": ticket, "role": "coder", "stage": "code", "driver": "codex",
                  "model": CODEX_SOL, "effort": "high", "sandbox": "full", "head": None,
                  "cwd": self.worktree_path(f"t/{ticket}-x"), "log": log, "output": os.path.join(folder, "output.txt"),
                  "brief_sha256": "0" * 64, "started_at": iso_ago(seconds=20),
                  "ended_at": iso_ago(seconds=5) if ended else None, "exit": 0 if ended else None,
                  "outcome": "ok" if ended else None, "error": None, "pid": pid}
        write(os.path.join(self.roles_dir(), rid + ".json"), json.dumps(record))
        return record

    # ----------------------------------------------------------- one driver's live run blocks the other
    def test_live_run_of_one_driver_blocks_the_other(self):
        self.scenario(issues=[issue(12), issue(13, title="Second")], ready=[ready_row(12), ready_row(13, "Second")])
        claude12 = self.bg_run(12, "live12")
        wrapper = self.sleeper()
        codex13 = self.codex_run(13, "live13", pid=wrapper.pid)
        working = self.agents({"live12": "working"})
        for driver in ("codex", "claude"):              # each blocked by the other driver's run and by its own
            with self.subTest(driver=driver):
                data = self.real(driver, FAKECLAUDE_AGENTS=working)
                self.assertEqual(data["launched"], [])
                self.assertLessEqual({12, 13}, {s["number"] for s in data["skipped"]}, data["skipped"])
                self.assertEqual(self.launched_tickets(), [])
        self.assertEqual(sorted(r["id"] for r in self.run_records()), sorted([claude12["id"], codex13["id"]]))
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".claude", "worktrees")))

        # the Codex run of #13 ends: Claude launches #13, and still never #12 beside its live Claude session
        wrapper.kill()
        wrapper.wait()
        data = self.real("claude", FAKECLAUDE_AGENTS=working)
        self.assertEqual([r["ticket"] for r in data["launched"]], [13])
        self.assertEqual(self.launched_tickets(), [13])

        # the Claude session of #12 is done while the one just launched for #13 works: Codex launches #12 alone
        data = self.real("codex", FAKECLAUDE_AGENTS=self.agents({"live12": "done", "abc123": "working"}))
        self.assertEqual([r["ticket"] for r in data["launched"]], [12])
        self.assertIn(13, {s["number"] for s in data["skipped"]})
        self.assertEqual(self.launched_tickets(), [12, 13])
        [call] = self.exec_calls()
        self.assertPrompt(call, 12)

    # ----------------------------------------------------------- --max counts both drivers
    def test_max_counts_both_drivers(self):
        ready = [12, 13, 14, 15]
        self.scenario(issues=[issue(n, title=f"Ticket {n}") for n in ready]
                      + [issue(n, labels=IN_PROGRESS, title=f"Ticket {n}") for n in (40, 41)],
                      ready=[ready_row(n, f"Ticket {n}") for n in ready])
        claude40 = self.bg_run(40, "b40")
        codex41 = self.codex_run(41, "c41", pid=self.sleeper().pid)
        live = {claude40["id"], codex41["id"]}
        working = {"b40": "working"}
        for driver in DRIVERS:
            for most in (1, 2, 3, 5):
                with self.subTest(driver=driver, max=most):
                    planned, skipped, live_ids = self.plan(driver, "--max", str(most),
                                                           FAKECLAUDE_AGENTS=self.agents(working))
                    free = max(0, most - len(live))
                    self.assertEqual(set(live_ids), live)
                    self.assertEqual(planned, ready[:free])
                    self.assertEqual(sorted(skipped), ready[free:])

        # real dispatches top up to the cap: Claude's --max 3 beside the two live runs launches one ...
        data = self.real("claude", "--max", "3", FAKECLAUDE_AGENTS=self.agents(working))
        self.assertEqual([r["ticket"] for r in data["launched"]], [12])
        # ... and Codex's --max 4 beside those two and the Claude session just launched (abc123) one more
        working["abc123"] = "working"
        data = self.real("codex", "--max", "4", FAKECLAUDE_AGENTS=self.agents(working))
        self.assertEqual([r["ticket"] for r in data["launched"]], [13])
        self.assertEqual(self.launched_tickets(), [12, 13])

    # ----------------------------------------------------------- unknown liveness blocks
    def test_unknown_liveness_blocks(self):
        self.scenario(issues=[issue(12, labels=IN_PROGRESS), issue(13, title="Second"),
                              issue(40, labels=IN_PROGRESS, title="Elsewhere")],
                      ready=[ready_row(13, "Second")])
        # A Codex run whose pid was never saved: its dispatcher died between the launch and the save (its
        # dispatch_pid is gone and the launch long past), so nothing can tell whether its orchestrator still runs.
        unknown = dict(dispatch_pid=self.dead_pid(), started_at=iso_ago(hours=1))
        for driver in DRIVERS:
            with self.subTest(driver=driver, run="codex without a pid"):
                self.reset_runs()
                before = self.launched_tickets()
                run = self.codex_run(12, "nopid", branch=BRANCH, worktree=self.worktree_path(), **unknown)
                data = self.real(driver, "--only", "12")
                self.assertEqual(data["launched"], [])
                self.assertIn(12, {s["number"] for s in data["skipped"]}, data["skipped"])
                self.assertIsNone(self.record(run["id"])["ended_at"])          # the sweep left it open
                self.assertEqual(self.launched_tickets(), before)
        with self.subTest(driver="codex", run="claude bg, claude agents unreadable"):
            self.reset_runs()
            before = self.launched_tickets()
            run = self.bg_run(12, "x12", branch=BRANCH, worktree=self.worktree_path())
            data = self.real("codex", "--only", "12", FAKECLAUDE_AGENTS="not json")
            self.assertEqual(data["launched"], [])
            self.assertIn(12, {s["number"] for s in data["skipped"]}, data["skipped"])
            self.assertIsNone(self.record(run["id"])["ended_at"])
            self.assertEqual(self.launched_tickets(), before)

        # an unknown run holds its slot too: beside #40's, --max 1 leaves the ready #13 over the cap
        self.reset_runs()
        run = self.codex_run(40, "nopid40", **unknown)
        for driver in DRIVERS:
            for most, expected in ((1, []), (2, [13])):
                with self.subTest(driver=driver, max=most, run="codex without a pid, another ticket"):
                    planned, _, _ = self.plan(driver, "--max", str(most))
                    self.assertEqual(planned, expected)
        self.assertIsNone(self.record(run["id"])["ended_at"])

        # a Codex run whose pid is known to be gone is not live: the sweep closes it and #12 is picked up again
        self.reset_runs()
        gone = self.codex_run(12, "gone", pid=self.dead_pid(), started_at=iso_ago(hours=1))
        for driver in DRIVERS:
            with self.subTest(driver=driver, run="codex, pid gone"):
                planned, _, _ = self.plan(driver)
                self.assertIn(12, planned)
        self.assertTrue(self.record(gone["id"])["ended_at"])

    # ----------------------------------------------------------- a live role run blocks the orchestrator
    def test_live_role_run_blocks_orchestrator(self):
        ready = dict(issues=[issue(12)], ready=[ready_row(12)])
        self.scenario(**ready)
        self.role_run(12, "live")
        for driver in DRIVERS:                          # a ready #12 whose coder role still runs: neither launches it
            with self.subTest(driver=driver, ticket="ready", role="live"):
                data = self.real(driver, "--only", "12")
                self.assertEqual(data["launched"], [])
                self.assertIn(12, {s["number"] for s in data["skipped"]}, data["skipped"])
                self.assertEqual(self.launched_tickets(), [])
                self.assertEqual(self.run_records(), [])

        # the dry runs: a live role run blocks a ready #12 and the redispatch of an in-progress #12 whose orchestrator
        # ended early; an ended role run, or one whose process is gone, does not
        boards = {"ready": ready, "ended early": dict(issues=[issue(12, labels=IN_PROGRESS)])}
        for board, scenario in boards.items():
            for state, blocks in (("live", True), ("ended", False), ("dead", False)):
                self.reset_runs()
                self.scenario(**scenario)
                if board == "ended early":
                    self.codex_run(12, "early", pid=self.dead_pid(), branch=BRANCH, worktree=self.worktree_path(),
                                   started_at=iso_ago(hours=2), ended_at=iso_ago(hours=1), outcome="early")
                self.role_run(12, state)
                for driver in DRIVERS:
                    with self.subTest(driver=driver, ticket=board, role=state):
                        planned, _, _ = self.plan(driver)
                        self.assertEqual(12 in planned, not blocks, planned)

        # a role run takes no slot of its own: beside #40's live coder, --max 1 still plans the ready #12
        self.reset_runs()
        self.machine_settings(HARNESS_MACHINE_MAX="1")
        self.commit_settings({"HARNESS_DISPATCH_MAX": "1"})
        self.scenario(issues=[issue(12), issue(40, labels=IN_PROGRESS, title="Elsewhere")], ready=[ready_row(12)])
        self.role_run(40, "live")
        for driver in DRIVERS:
            with self.subTest(driver=driver, role="live, another ticket"):
                planned, _, _ = self.plan(driver, "--max", "1")
                self.assertEqual(planned, [12])

    def test_codex_dispatch_counts_local_workers_against_both_caps(self):
        for scope in ("machine", "repo"):
            with self.subTest(scope=scope):
                self.setUp()
                checkout = self.repo
                if scope == "machine":
                    self.machine_settings(HARNESS_MACHINE_MAX="1")
                    checkout = self.mk("other-project")
                    self.git(checkout, "init", "-q", "-b", "main")
                else:
                    self.commit_settings({"HARNESS_DISPATCH_MAX": "1"})
                self.scenario(issues=[issue(12), issue(40, labels=IN_PROGRESS)], ready=[ready_row(12)])
                worker = self.write_run(40, repo=checkout, id=f"{sha12(checkout)}-40-20261204100000",
                                        pid=os.getpid())
                flags = ("--only", "12", "--sweep-ticket", "12", "--max", "9")
                data = self.real("codex", *flags)
                self.assertEqual(data["failed"], [])
                self.assertEqual([r["ticket"] for r in data["launched"]], [], data)
                self.assertEqual(self.exec_calls(), [])
                self.assertEqual(self.started_tickets(), set())
                self.assertEqual(self.run_records(), [worker])
                write(os.path.join(self.runs_dir(), worker["id"] + ".json"),
                      json.dumps(dict(worker, ended_at=iso_ago(), outcome="ok")))
                data = self.real("codex", *flags)
                self.assertEqual([r["ticket"] for r in data["launched"]], [12], data)
                self.assertEqual(self.launched_tickets(), [12])

    # ----------------------------------------------------------- the handoff between drivers
    def test_handoff_keeps_branch_and_attempts(self):
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        [codex_run] = self.real("codex", "--only", "12")["launched"]
        self.assertTrue(wait_for(lambda: pid_gone(codex_run["pid"])))
        self.ok_json("attempt", "12", "tests", "pass", "--json", env=self.codex_env())
        self.assertEqual(self.ok_json("attempt", "12", "code", "fail", "--json", env=self.codex_env())["failures"], 1)
        attempts = self.read_json(self.cache_path())["attempts"]
        self.assertEqual(len(attempts), 2)

        # Codex's turn ended with #12 still in progress and only draft PR #41 open: Claude picks it up there
        self.scenario(issues=[issue(labels=IN_PROGRESS)], prs=draft(41))
        [claude_run] = self.real("claude")["launched"]
        self.assertEqual((claude_run["ticket"], claude_run["venue"], claude_run["branch"]), (12, "bg", BRANCH))
        self.assertEqual(os.path.realpath(claude_run["worktree"]), self.worktree_path())
        [bg] = self.bg_calls()
        self.assertEqual(os.path.realpath(bg["cwd"]), self.worktree_path())
        self.assertIn("/harness:work 12", bg["argv"][-1])
        self.assertIn("draft PR #41", bg["argv"][-1])
        ended = self.record(codex_run["id"])
        self.assertEqual((ended["outcome"], ended.get("draft_pr")), ("early", 41))
        cache = self.read_json(self.cache_path())
        self.assertEqual(cache["attempts"], attempts)
        self.assertEqual((cache["branch"], os.path.realpath(cache["worktree"])), (BRANCH, self.worktree_path()))
        # the stage's failures carry across the handoff: Claude's next code failure is its second in a row
        self.assertEqual(self.ok_json("attempt", "12", "code", "fail", "--json")["failures"], 2)

        # and back: the Claude session ends early too, and Codex picks #12 up on the same branch, worktree and PR
        attempts = self.read_json(self.cache_path())["attempts"]
        [again] = self.real("codex", FAKECLAUDE_AGENTS=self.agents({claude_run["bg_id"]: "done"}))["launched"]
        self.assertEqual((again["ticket"], again["driver"], again["branch"]), (12, "codex", BRANCH))
        self.assertEqual(os.path.realpath(again["worktree"]), self.worktree_path())
        _, call = self.exec_calls()
        self.assertEqual(os.path.realpath(call["cwd"]), self.worktree_path())
        self.assertIn("draft PR #41", self.assertPrompt(call, 12))
        ended = self.record(claude_run["id"])
        self.assertEqual((ended["outcome"], ended.get("draft_pr")), ("early", 41))
        self.assertEqual(self.read_json(self.cache_path())["attempts"], attempts)
        self.assertEqual(self.ok_json("attempt", "12", "code", "fail", "--json", env=self.codex_env())["failures"], 3)

    # ----------------------------------------------------------- the redispatch cap counts both drivers
    def write_ended(self, k, kind, outcome, count):
        """The k-th of `count` ended runs of #12 (oldest first), of kind codex, bg (Claude) or headless (Claude)."""
        hours = 2 * (count - k)
        fields = dict(id=f"{self.key}-12-2026120{k}080000-{kind}{k}", branch="t/12-x", outcome=outcome,
                      started_at=iso_ago(hours=hours + 1), ended_at=iso_ago(hours=hours))
        if kind == "codex":
            fields.update(venue="codex", driver="codex", pid=self.dead_pid())
        elif kind == "bg":
            fields.update(venue="bg", bg_id=f"b{k}")
        else:
            fields.update(venue="headless", pid=self.dead_pid())
        return self.write_run(12, **fields)

    def test_redispatch_cap_counts_both_drivers(self):
        rows = [(("codex", "error"), ("bg", "error")),
                (("codex", "error"), ("bg", "early"), ("codex", "error")),
                (("bg", "stopped"), ("headless", "error"), ("codex", "early")),     # a last run `stopped` holds (#842)
                (("codex", "error"), ("bg", "error"), ("codex", "usage-limit"), ("bg", "usage-limit"))]
        for index, row in enumerate(rows):
            self.reset_runs()
            self.scenario(issues=[issue(labels=IN_PROGRESS)])
            for k, (kind, outcome) in enumerate(row):
                self.write_ended(k, kind, outcome, len(row))
            counted = sum(1 for _, outcome in row if outcome not in NOT_COUNTED)
            capped = counted >= REDISPATCH_CAP
            for driver in DRIVERS:
                with self.subTest(row=index, driver=driver, counted=counted):
                    planned, skipped, _ = self.plan(driver)
                    self.assertEqual(12 in planned, not capped, (planned, skipped))
                    if capped:
                        self.assertEqual(skipped[12].get("runs"), counted, skipped)
            if index == 1:                              # for real too: a capped ticket starts nothing
                data = self.real("codex")
                self.assertEqual(data["launched"], [])
                self.assertEqual(self.launched_tickets(), [])

    # ----------------------------------------------------------- two dispatches at once, one per driver
    def popen(self, wrapper, env):
        proc = subprocess.Popen([sys.executable, wrapper, "dispatch", "--only", "12"], cwd=self.repo, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.communicate)
        self.addCleanup(proc.kill)
        return proc

    def race(self, first_driver, second_driver):
        gate = os.path.join(self.tmp, "admission")
        setup = executable(os.path.join(self.tmp, "setup"), f"""#!{sys.executable}
import os, time
open({gate + ".setup"!r}, "a").close()
while not os.path.exists({gate + ".finish"!r}):
    time.sleep(0.02)
""")
        wrapper = write(os.path.join(self.tmp, "observe.py"), OBSERVE_ADMISSION.format(tool=self.tool))
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        first = self.popen(wrapper, self.driver_env(first_driver, RACE_ROLE="first", RACE_GATE=gate,
                                                    HARNESS_WORKTREE_SETUP=setup))
        self.addCleanup(write, gate, "")
        self.addCleanup(write, gate + ".finish", "")
        self.assertTrue(wait_for(lambda: os.path.exists(gate + ".first")))
        second = self.popen(wrapper, self.driver_env(second_driver, RACE_ROLE="second", RACE_GATE=gate))
        self.assertTrue(wait_for(lambda: any(os.path.exists(gate + s) for s in (".blocked", ".second"))))
        write(gate, "")
        self.assertTrue(wait_for(lambda: os.path.exists(gate + ".setup")))
        out, err = second.communicate(timeout=30)
        self.assertEqual(second.returncode, 0, out + err)
        write(gate + ".finish", "")
        launched, err = first.communicate(timeout=60)
        self.assertEqual(first.returncode, 0, launched + err)
        self.assertEqual(self.launched_tickets(), [12])
        self.assertIn("skip #12", out)
        [record] = self.run_records()
        self.assertEqual(record.get("driver") == "codex", first_driver == "codex", record)

    def test_concurrent_mixed_dispatch_launches_once(self):
        for first, second in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(first=first, second=second):
                if first == "codex":
                    self.setUp()                        # a fresh project for the other order
                self.race(first, second)


if __name__ == "__main__":
    unittest.main()
