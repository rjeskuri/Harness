"""Tests for the other starts while the queue is on (ticket #944): the one after a landing, `harness-manager start`, and
the start after `add` or an approved plan are passes of the queue, and an answered ticket gets new tries.

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_queue_starts.py

The fixtures are in manager_support.py (QueueTest): this Mac has two places, `launched` names what was started, in
order, and `placed` writes the owner's order with the queue on. `held_lock` is a tick of the watchdog that does nothing,
`slow_tick` a real one whose sessions start once `open_gate` lets them. A pass in a process of its own is waited for
with `pass_is_over`.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
import sys
import time
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from manager_support import (  # noqa: E402
    DARK, NOW, OWNER, STRANGER, QueueTest, ago, ahead, comment, parking, plan, proposed, question, ready, session_id,
    setUpModule, task, tearDownModule, typed)
from work_support import AUTODISPATCH, TOOL, wait_for, write  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

CHAT = "e0000001"       # the manager chat's short id
LOCK = "watchdog.lock"
HANDED_ON = {"queue": True, "launched": []}


class ManagerQueueStarts(QueueTest):
    def setUp(self):
        super().setUp()
        # An MCP server that a session starts with when HARNESS_DISPATCH_MCP names it.
        write(os.path.join(self.home, ".claude.json"), json.dumps({"mcpServers": {"notes": {"command": "notes"}}}))

    # ----------------------------------------------------------- what is there
    def servers(self, start):
        """The MCP servers that a started session has."""
        return list(json.loads(start["mcp_config"])["mcpServers"])

    def one_place_is_taken(self):
        """alpha #40 runs; `live_github` of alpha has to have it in progress."""
        self.sessions(self.session_of(self.run_of("alpha", 40, ago(hours=1))))

    def types(self, words):
        """The owner types these words in the manager chat, in which the tool runs from now on."""
        self.tool_env.update(CLAUDECODE="1", CLAUDE_CODE_ENTRYPOINT="cli", CLAUDE_CODE_SESSION_ID=session_id(CHAT))
        self.transcript(CHAT, typed(f"In alpha please {words}.", ago(minutes=1), "u-1"))

    def add(self, words):
        return self.ok("add", "--project", "alpha", "--code", "--words", words)

    def tries(self, number, *hours):
        """Failed runs of alpha's ticket: each began an hour before it ended, so many hours ago."""
        for ended in hours:
            self.ended_run("alpha", number, ended, outcome="error")

    def crash(self, number, now):
        """The run of alpha's ticket that is under way has failed at `now`."""
        [record] = [each for each in self.run_records() if each["ticket"] == number and not each["ended_at"]]
        write(os.path.join(self.runs_dir(), record["id"] + ".json"),
              json.dumps({**record, "ended_at": now, "outcome": "error"}))

    def saved_starts(self):
        folder = self.dispatch_path("handoffs")
        return os.listdir(folder) if os.path.isdir(folder) else []

    def harness_files(self):
        """Every file that the harness keeps on this machine."""
        root = os.path.join(self.home, ".claude", "harness")
        return {os.path.relpath(os.path.join(folder, name), root)
                for folder, _, names in os.walk(root) for name in names}

    # ----------------------------------------------------------- a pass in another process
    @contextlib.contextmanager
    def held_lock(self):
        write(self.dispatch_path(LOCK), "")
        with open(self.dispatch_path(LOCK), "a", encoding="utf-8") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            yield

    def gate(self):
        return os.path.join(self.tmp, "gate")

    def open_gate(self):
        write(self.gate(), "")

    def slow_tick(self, **options):
        """A tick in a process of its own that has just begun its first start; `options` are Popen's."""
        tick = subprocess.Popen(
            [sys.executable, TOOL, "watchdog"], cwd=self.elsewhere, stdin=subprocess.DEVNULL,
            env={**self.at(NOW), "FAKECLAUDE_GATE": self.gate(), "PYTHONUNBUFFERED": "1"},
            **{"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, **options})
        self.addCleanup(tick.wait)
        self.addCleanup(tick.kill)
        self.assertTrue(wait_for(lambda: os.path.exists(self.gate() + ".reached"), timeout=30), "the tick starts nothing")
        return tick

    def pass_is_over(self, *names):
        """These sessions were started, in this order, and the process that started them is through with it."""
        def over():
            try:
                return (self.launched() == list(names) and not any("dispatch_pid" in run for run in self.run_records())
                        and self.is_free(LOCK))
            except ValueError:      # a line that is being written
                return False
        wait_for(over, timeout=30)
        self.assertEqual(self.launched(), list(names))

    # ----------------------------------------------------------- after a landing
    def test_after_a_landing_the_queue_decides(self):
        """alpha #21 has landed in a session of alpha, whose settings are in the environment. alpha #22 is the ticket
        that `dispatch --after 21` starts without the queue."""
        for name, value in (("HARNESS_DRIVER", "codex"), ("ANTIGRAVITY_AGENT", "1"), ("HARNESS_DISPATCH_MCP", "notes")):
            with self.subTest(name):
                self.setUp()
                self.commit_settings("alpha", {"HARNESS_CODE_EFFORT": "low"})
                self.commit_settings("beta", {"HARNESS_CODE_EFFORT": "medium"})
                self.live_github("alpha", ready(22))
                self.live_github("beta", ready(9))
                self.placed("beta#9", "alpha#22")
                self.tool_env.update({name: value, "HARNESS_CODE_EFFORT": "low", "FAKECLAUDE_GATE": self.gate()})
                p = self.harness_work("dispatch", "--after", "21", "--defer-after", "--json", cwd=self.projects["alpha"])
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(json.loads(p.stdout), HANDED_ON)
                self.assertEqual(self.launched(), [], "dispatch waited for the pass")
                self.open_gate()
                self.pass_is_over("beta#9", "alpha#22")
                start = self.starts()[0]
                self.assertEqual(start["argv"][start["argv"].index("--effort") + 1], "medium")
                self.assertEqual(self.servers(start), [])
                self.assertEqual(self.saved_starts(), [])

        with self.subTest("no place is free, in text"):
            self.setUp()
            self.live_github("alpha", ready(22), task(40, "in-progress"))
            self.machine_settings(HARNESS_MACHINE_MAX="1")
            self.one_place_is_taken()
            self.placed("alpha#22")
            p = self.harness_work("dispatch", "--after", "21", "--defer-after", cwd=self.projects["alpha"])
            self.assertEqual((p.returncode, len(p.stdout.splitlines())), (0, 1), p.stdout + p.stderr)
            self.assertTrue(wait_for(lambda: os.path.exists(self.dispatch_path(LOCK)), timeout=30), "no pass has run")
            self.pass_is_over()
            self.assertEqual(self.saved_starts(), [])

    def test_off_changes_nothing(self):
        def no_file():
            pass

        def switched_off():
            self.placed("beta#9", "alpha#22", on=False)

        for queue in (no_file, switched_off):
            with self.subTest(queue.__name__):
                self.setUp()
                self.live_github("alpha", ready(22))
                self.live_github("beta", ready(9))
                queue()
                self.tool_env["HARNESS_DISPATCH_MCP"] = "notes"
                p = self.harness_work("dispatch", "--after", "21", "--json", cwd=self.projects["alpha"])
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                data = json.loads(p.stdout)
                self.assertEqual([run["ticket"] for run in data["launched"]], [22])
                self.assertNotIn("queue", data)
                self.assertEqual(self.launched(), ["alpha#22"])
                self.assertEqual(self.servers(self.starts()[0]), ["notes"])

        with self.subTest("the watchdog counts every try"):
            self.setUp()
            self.commit_settings("alpha", {AUTODISPATCH: "1"})
            self.live_github("alpha", ready(22), ready(23, comments=[parking(23, "it is stuck", 60, at=ago(hours=2))]))
            self.tries(23, 3, 5, 7)
            self.placed("alpha#23", on=False)
            self.tick()
            self.assertEqual(self.launched(), ["alpha#22"])

    # ----------------------------------------------------------- after a new task or a plan
    def test_a_new_task_waits_for_its_line(self):
        """The manager chat names Codex, which this Mac does not have."""
        for name, free, launched in (("one free place", 1, ["beta#9"]), ("two free places", 2, ["beta#9", DARK]),
                                     ("a tick is running", 0, [])):
            with self.subTest(name):
                self.setUp()
                self.live_github("alpha", task(40, "in-progress"))
                self.live_github("beta", ready(9))
                if free == 1:
                    self.one_place_is_taken()
                self.placed("beta#9")
                self.types(DARK)
                self.tool_env["HARNESS_DRIVER"] = "codex"
                with contextlib.nullcontext() if free else self.held_lock():
                    out = self.add(DARK)
                self.assertEqual(self.launched(), launched)
                [stored] = self.tasks()
                self.assertEqual((stored["words"], stored["state"]), (DARK, "started" if free == 2 else "waiting"))
                if free == 2:
                    self.assertIn(stored["bg_id"], out)
                else:
                    self.assertRegex(out, r"\bNext\b")

        with self.subTest("code approves a small plan"):
            self.setUp()
            self.live_github("beta", ready(9))
            self.placed("beta#9")
            self.planning()
            self.apply(plan(1))
            self.pass_is_over("beta#9", "alpha#51")

    # ----------------------------------------------------------- after an answer
    def test_an_answer_gives_new_tries(self):
        """Each ticket has three failed tries. The last one of #21 asked the question, so it ended after it."""
        answer = comment(OWNER, ago(hours=1), "ISO dates, please.")
        asked_twice = [question(21, "Which base?", ago(hours=20)), comment(OWNER, ago(hours=19), "main"),
                       question(21, "Which date format?", ago(hours=3, minutes=30)), answer]
        self.live_github(
            "alpha", task(21, "needs-input", comments=asked_twice),
            ready(22, comments=[question(22, "Which date format?", ago(hours=10)),
                                comment(OWNER, ago(hours=9), "ISO dates, please.")]),
            ready(23, comments=[parking(23, "it is stuck", 60, at=ago(hours=2))]),
            ready(24, comments=[question(24, "Which date format?", ago(hours=2), login=STRANGER), answer]))
        for number in (21, 22, 23, 24):
            self.tries(number, 3, 5, 7)
        self.machine_settings(HARNESS_MACHINE_MAX="9")
        self.placed("alpha#22", "alpha#24", "alpha#21", "alpha#23")
        self.tick()
        self.assertEqual(self.launched(), ["alpha#21", "alpha#23"])
        self.assertEqual(self.statuses("alpha"), {21: "in-progress", 22: "ready", 23: "in-progress", 24: "ready"})

        # Three tries after the answer are the limit again.
        for minutes, count in ((5, 2), (10, 3), (15, 3)):
            self.crash(21, ahead(minutes=minutes - 1))
            self.tick(now=ahead(minutes=minutes))
            self.assertEqual(self.launched().count("alpha#21"), count, f"{minutes} minutes later")

    # ----------------------------------------------------------- start
    def test_a_typed_start_is_not_lost(self):
        with self.subTest("a tick is running"):
            self.live_github("beta", ready(9))
            self.store("a", "waiting", ago(minutes=20))
            self.placed("beta#9", "task:a")
            with self.held_lock():
                self.assertRegex(self.ok("start"), r"(?i)\b(tick|watchdog|pass|runs|running)\b")
                self.assertEqual(self.launched(), [])
            self.ok("start")
            self.assertEqual(self.launched(), ["beta#9", DARK])

        with self.subTest("a ticket becomes ready while the tick starts its first one"):
            self.setUp()
            self.live_github("alpha", proposed(21))
            self.live_github("beta", ready(9))
            self.placed("beta#9", "alpha#21")
            tick = self.slow_tick()
            self.assertEqual(self.run_board("promote", "21").returncode, 0)
            self.ok("start")
            self.assertEqual(self.launched(), [], "start waited for the tick")
            self.open_gate()
            self.assertEqual(tick.wait(timeout=60), 0)
            self.assertEqual(self.launched(), ["beta#9", "alpha#21"])

        found = []
        for name, lock in (("the queue is off", contextlib.nullcontext), ("and a tick is running", self.held_lock)):
            with self.subTest(name):
                self.setUp()
                self.live_github("beta", ready(9))
                self.store("a", "waiting", ago(minutes=20))
                self.placed("beta#9", "task:a", on=False)
                with lock():
                    self.ok("start")
                self.assertEqual(self.launched(), [DARK])
                found.append(self.harness_files())
        self.assertNotIn(os.path.join("dispatch", LOCK), found[0])
        self.assertEqual(found[1] - found[0], {os.path.join("dispatch", LOCK)}, "start has left a mark")

    def test_a_start_in_the_last_moment_of_a_tick_is_not_lost(self):
        """The tick has started what it found and cannot print its last line, since nobody reads its output. Then a
        ticket becomes ready and `start` is called."""
        self.live_github("alpha", proposed(21))
        self.live_github("beta", ready(9))
        self.placed("beta#9", "alpha#21")
        reader, writer = os.pipe()
        os.set_blocking(writer, False)
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(writer, b"\n" * 512)
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(writer, b"\n")
        os.set_blocking(writer, True)
        with open(reader, "rb") as output:
            tick = self.slow_tick(stdout=writer)
            os.close(writer)
            self.open_gate()
            wait_for(lambda: self.launched() == ["beta#9"]
                     and not any("dispatch_pid" in run for run in self.run_records()), timeout=30)
            time.sleep(1)       # from its last start to its last line
            self.assertIsNone(tick.poll(), "the tick has printed its last line")
            self.assertEqual(self.run_board("promote", "21").returncode, 0)
            self.ok("start")
            output.read()
        self.assertEqual(tick.wait(timeout=60), 0)
        self.assertEqual(self.launched(), ["beta#9", "alpha#21"])


if __name__ == "__main__":
    unittest.main()
