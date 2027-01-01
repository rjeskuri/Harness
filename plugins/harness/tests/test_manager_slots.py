"""Tests for the places that hung workers hold (ticket #922): while the queue is on, a tick of the watchdog closes a run
that is stuck on a usage limit whose reset has passed, and ends a run or a chat that wrote nothing for 120 minutes.

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_slots.py

The fixtures are in manager_support.py (QueueTest): this Mac has two places, `placed` turns the queue on, and a tick is
at NOW unless a test says. A file is as old as `written` makes it. `silence` writes silence.json so that what it names
has been silent for 119 minutes at NOW. `acts` has what the ticks did, in order: `stop b0000021` for a `claude stop`,
and what was started as `launched` names it.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from manager_support import (  # noqa: E402
    NOW, PLANNER, QueueTest, ago, ahead, answered, chat, epoch, moment, ready, session_id, setUpModule, task,
    tearDownModule, watched_claude)
from test_work_watchdog import FAKE_NOTIFY  # noqa: E402
from work_support import (  # noqa: E402
    BINS, SH, TOOL, executable, limited_transcript, prompted, read_text, usage_limit_refusal, write)

__all__ = ["setUpModule", "tearDownModule"]

OLD = ago(hours=3)              # when a hung worker wrote last
TWO_HOURS = r"(?i)\b120\b|\btwo hours\b|\b2 ?h"     # in the reason of a silent worker
ASKS = "Which date format should the importer write?"

# In front of WATCHED_CLAUDE. Each `stop` adds a line to <FAKECLAUDE_LOG>.stops: the session, and the run records as
# they were on disk then. With FAKECLAUDE_STOP_KILLS the watchdog dies there instead, and the session is not stopped.
STOPPED_CLAUDE = """#!{python} -IS
import glob, json, os, signal, sys
argv = sys.argv[1:]
if argv[:1] == ["stop"]:
    if os.environ.get("FAKECLAUDE_STOP_KILLS"):
        os.kill(os.getppid(), signal.SIGKILL)
        sys.exit(1)
    records = {{}}
    for path in glob.glob(os.path.join(os.environ["HOME"], ".claude", "harness", "runs", "*.json")):
        with open(path, encoding="utf-8") as fh:
            records[os.path.basename(path)[:-len(".json")]] = json.load(fh)
    with open(os.environ["FAKECLAUDE_LOG"] + ".stops", "a", encoding="utf-8") as fh:
        fh.write(json.dumps([argv[-1], records]) + "\\n")
os.execv({claude!r}, [{claude!r}] + argv)
"""
# ps, as the harness asks how long a process has run: longer than any run here, since HARNESS_NOW is not the real time.
OLD_PROCESSES = f"""#!{SH}
state=$(/bin/ps -o stat= -p "$4") || exit 1
echo "$state 10-00:00:00"
"""


def slots_bin():
    """The folder of this module's fakes, made once beside setUpModule's bins."""
    folder = os.path.join(BINS["root"], "slotsbin")
    if not os.path.isdir(folder):
        executable(os.path.join(folder, "claude"),
                   STOPPED_CLAUDE.format(python=sys.executable, claude=watched_claude()))
        executable(os.path.join(folder, "terminal-notifier"), FAKE_NOTIFY)
        executable(os.path.join(folder, "ps"), OLD_PROCESSES)
    return folder


def written(path, when, text=None):
    """The file, last written at the stamp `when`."""
    if text is not None:
        write(path, text)
    os.utime(path, (epoch(when),) * 2)
    return path


class ManagerSlots(QueueTest):
    def setUp(self):
        super().setUp()
        self.claude = os.path.join(slots_bin(), "claude")
        self.notify_log = os.path.join(self.tmp, "notify.log")
        self.tool_env.update(NOTIFY_LOG=self.notify_log,
                             PATH=os.pathsep.join([slots_bin(), self.env()["PATH"]]))

    # ----------------------------------------------------------- what is there
    def transcript_path(self, short):
        return os.path.join(self.home, ".claude", "projects", "-tmp-alpha", session_id(short) + ".jsonl")

    def wrote(self, short, when, text="Reading the importer."):
        """The session `short` said this at `when`, and has written nothing since."""
        self.transcript(short, *answered("m1", when, text))
        return written(self.transcript_path(short), when)

    def session_run(self, ticket, when=OLD, text="Reading the importer."):
        """A run of alpha's ticket in a background session that wrote last at `when`."""
        run = self.run_of("alpha", ticket, ago(hours=5))
        self.wrote(run["bg_id"], when, text)
        return run

    def limited_run(self, ticket, hit, resets, *later):
        """A run of alpha's ticket whose session hit a usage limit at `hit`, and then came the entries `later`."""
        run = self.run_of("alpha", ticket, ago(hours=5))
        refusal = usage_limit_refusal(moment(hit), resets_at=epoch(resets))
        self.write_transcript(run["bg_id"], [*limited_transcript(session_id(run["bg_id"]), refusal), *later])
        written(self.transcript_path(run["bg_id"]), later[-1]["timestamp"].replace(".000Z", "Z") if later else hit)
        return run

    def process_run(self, ticket, **fields):
        """A run of alpha's ticket that is a process, with an empty log: (its record, the process)."""
        process = self.worker()
        run = self.run_of("alpha", ticket, ago(hours=5), bg_id=None, pid=process.pid, **fields)
        written(run["log"], OLD, "")
        return run, process

    def silence(self, *keys, since=OLD, minutes=115, at=ago(minutes=4)):
        """silence.json: these runs and chats wrote last at `since`, and at the last tick, at `at`, had been silent for
        so many minutes."""
        write(os.path.join(self.state, "silence.json"), json.dumps({"runs": {
            key: {"written_at": since, "silent": minutes * 60, "at": at} for key in keys}}))

    # ----------------------------------------------------------- what happened
    def record(self, run):
        return self.read_json(os.path.join(self.runs_dir(), run["id"] + ".json"))

    def acts(self):
        names = iter(self.launched())
        return [f"stop {call['argv'][-1]}" if call["argv"][0] == "stop" else next(names)
                for call in self.claude_calls() if call["argv"][0] == "stop" or "--bg" in call["argv"]]

    def notifications(self):
        """The text of each notification."""
        if not os.path.exists(self.notify_log):
            return []
        return [" ".join(json.loads(line)) for line in read_text(self.notify_log).splitlines()]

    def assertRuns(self, *runs):
        """Nothing was stopped, and these runs have not ended."""
        self.assertEqual([act for act in self.acts() if act.startswith("stop ")], [])
        self.assertEqual([self.record(run)["ended_at"] for run in runs], [None] * len(runs))

    def assertEnded(self, run, outcome):
        """The run has ended so, and its record said it before its session was stopped."""
        record = self.record(run)
        self.assertEqual((record["outcome"], bool(record["ended_at"])), (outcome, True))
        if run["bg_id"]:
            stops = [json.loads(line) for line in read_text(self.claude_log + ".stops").splitlines()]
            found = [records[run["id"]] for short, records in stops if short == run["bg_id"]]
            self.assertEqual([(each["outcome"], bool(each["ended_at"])) for each in found], [(outcome, True)])
        if outcome == "error":
            self.assertRegex(record.get("error") or "", TWO_HOURS)

    # ----------------------------------------------------------- the tests that the ticket names
    def test_a_run_stuck_on_a_past_limit_starts_again(self):
        with self.subTest("the reset was an hour ago"):
            self.live_github("alpha", task(21, "in-progress"), task(22, "in-progress"))
            self.placed()
            stuck = self.limited_run(21, ago(hours=3), ago(hours=1))
            resumed = self.limited_run(22, ago(hours=3), ago(hours=1), prompted(
                "Continue.", moment(ago(minutes=1)), isMeta=True, usageLimitNote="release"))
            self.sessions(self.session_of(stuck, "blocked"), self.session_of(resumed))
            self.tick()
            self.assertEqual(self.acts(), ["stop b0000021", "alpha#21"])
            self.assertEnded(stuck, "usage-limit")
            self.assertIsNone(self.record(resumed)["ended_at"])

        with self.subTest("the reset is three hours ahead, after 130 minutes of silence"):
            self.setUp()
            self.live_github("alpha", task(21, "in-progress"))
            self.placed()
            run = self.limited_run(21, ago(minutes=130), ahead(hours=3))
            self.sessions(self.session_of(run, "blocked"))
            self.silence(run["id"], since=ago(minutes=130), minutes=126)
            self.tick()
            self.assertRuns(run)
            self.tick(now=ahead(hours=3, minutes=5))
            self.assertEqual(self.acts(), ["stop b0000021", "alpha#21"])
            self.assertEnded(run, "usage-limit")

    def test_a_silent_run_is_ended_once(self):
        for name, state, text in (("its session works", "working", "Reading the importer."),
                                  ("its session waits with a question", "blocked", f"{ASKS}\n\nISO or American?")):
            with self.subTest(name):
                self.setUp()
                self.live_github("alpha", task(21, "in-progress"))
                self.placed()
                run = self.session_run(21, text=text)
                self.sessions(self.session_of(run, state))
                role, process = self.live_role("alpha", 21, started=ago(hours=4))
                written(self.read_json(role)["log"], OLD)
                for project, other in (("alpha", "22.json"), ("beta", "21.json")):      # other tickets, at work
                    written(self.repo_path(project, "finish", other), ago(minutes=1), "{}")
                self.silence(run["id"])
                self.tick()
                self.assertRuns(run)
                self.assertEqual((process.poll(), self.notifications()), (None, []))

                self.tick(now=ahead(minutes=1))
                self.assertEqual(self.acts(), ["stop b0000021", "alpha#21"])
                self.assertEnded(run, "error")
                self.assertLess(process.wait(timeout=10), 0, "no signal ended the role")
                self.assertEqual(self.read_json(role)["outcome"], "stopped")
                [told] = self.notifications()
                self.assertRegex(told, r"\balpha ?#21\b")
                self.assertRegex(told, TWO_HOURS)
                self.assertEqual((ASKS in told, "American" in told), (state == "blocked", False), told)

                self.sessions(self.session_of(run, "stopped"))
                self.tick(now=ahead(minutes=6))
                self.assertEqual(self.acts(), ["stop b0000021", "alpha#21"])
                self.assertEqual(self.notifications(), [told])

        # The run that came after it hangs too, which is news.
        [again] = [record for record in self.run_records() if not record["ended_at"]]
        self.wrote(again["bg_id"], ahead(minutes=5))
        self.silence(again["id"], since=ahead(minutes=5), minutes=116, at=ahead(minutes=121))
        self.tick(now=ahead(minutes=125))
        self.assertEnded(again, "error")
        self.assertEqual(len(self.notifications()), 2, self.notifications())

        with self.subTest("it was the third try"):
            self.setUp()
            self.live_github("alpha", task(21, "in-progress"))
            self.placed()
            for hours in (6, 8):
                self.ended_run("alpha", 21, hours, outcome="error")
            run = self.session_run(21)
            self.sessions(self.session_of(run))
            self.silence(run["id"], minutes=116)
            self.tick()
            self.assertEqual(self.acts(), ["stop b0000021"])
            self.assertEnded(run, "error")

    def test_a_run_that_writes_stays(self):
        """Each run wrote last three hours ago, but for one file. Two hours after that one the run is ended."""
        def session():
            run = self.session_run(21)
            self.sessions(self.session_of(run))
            return run, None

        def its_transcript():
            return (*session(), self.transcript_path("b0000021"))

        def a_subagents_transcript():
            folder = self.transcript_path("b0000021")[:-len(".jsonl")]
            return (*session(), write(os.path.join(folder, "subagents", "agent-a1.jsonl"), "{}\n"))

        def the_finish_record():
            return (*session(), write(self.repo_path("alpha", "finish", "21.json"), '{"pr": 50, "windows": 3}'))

        def the_log_of_a_role():
            role, _ = self.live_role("alpha", 21)
            return (*session(), self.read_json(role)["log"])

        def a_codex_log():
            run, process = self.process_run(21, driver="codex", venue="codex")
            return run, process, run["log"]

        def geminis_own_log():
            own = os.path.join(self.runs_dir(), "gemini-21.agy.log")
            return (*self.process_run(21, driver="gemini", venue="gemini", agy_log=own), write(own, "I1231 stream\n"))

        def a_headless_transcript():
            run, process = self.process_run(21, venue="headless")
            folder = re.sub("[^A-Za-z0-9]", "-", run["worktree"])
            return run, process, write(os.path.join(self.home, ".claude", "projects", folder, "e1.jsonl"), "{}\n")

        for writes in (its_transcript, a_subagents_transcript, the_finish_record, the_log_of_a_role, a_codex_log,
                       geminis_own_log, a_headless_transcript):
            with self.subTest(writes.__name__):
                self.setUp()
                self.live_github("alpha", task(21, "in-progress"))
                self.placed()
                run, process, path = writes()
                written(path, ago(minutes=1))
                self.silence(run["id"])
                self.tick(now=ahead(minutes=1))
                self.assertRuns(run)
                self.silence(run["id"], since=ago(minutes=1), at=NOW)
                self.tick(now=ahead(minutes=5))
                self.assertEnded(run, "error")
                if process:
                    self.assertEqual(process.wait(timeout=10), -signal.SIGTERM)

        with self.subTest("a cloud run"):
            self.setUp()
            self.live_github("alpha", task(21, "in-progress"), task(22, "in-progress"))
            self.placed()
            cloud = self.run_of("alpha", 21, OLD, venue="cloud", bg_id=None, cloud_id="session_021Cloud",
                                url="https://claude.ai/code/session_021Cloud")
            run = self.session_run(22)
            self.sessions(self.session_of(run))
            self.silence(cloud["id"], run["id"], minutes=116)
            self.tick()
            self.assertEnded(run, "error")
            self.assertEqual(self.record(cloud), cloud)

    def test_a_silent_chat_frees_its_place(self):
        """Two chats of the manager work, so no place is free. A third one waits for the owner and takes none, and the
        owner started the fourth one himself."""
        self.live_github("beta", ready(9), ready(10))
        self.placed("beta#9", "beta#10")
        writing, waiting, his = "c0000072", "c0000073", "c0000074"
        for name, short in (("a", PLANNER), ("b", writing), ("c", waiting)):
            self.store(name, "started", ago(hours=5), bg_id=short)
        for short in (PLANNER, writing, waiting, his):
            self.wrote(short, ago(minutes=1) if short == writing else OLD)
        self.sessions(*(chat(short, "blocked" if short == waiting else "working", self.projects["alpha"],
                             started=ago(hours=5)) for short in (PLANNER, writing, waiting, his)))
        self.silence("task:a", "task:b", "task:c")
        self.tick()
        self.assertEqual(self.acts(), [])

        self.tick(now=ahead(minutes=1))
        self.assertEqual(self.acts(), [f"stop {PLANNER}", "beta#9"])
        ended, *others = self.tasks()
        self.assertEqual((ended["state"], [each["state"] for each in others]), ("ended", ["started", "started"]))
        self.assertRegex(ended["result"] or "", TWO_HOURS)

    def test_sleep_does_not_count(self):
        """The watchdog runs every ten minutes, and the run wrote last three hours before its first tick."""
        self.live_github("alpha", task(21, "in-progress"))
        self.placed()
        run = self.session_run(21)
        self.sessions(self.session_of(run))
        for minutes in range(0, 61, 10):
            self.tick(now=ahead(minutes=minutes))
        self.assertRuns(run)
        for minutes in range(0, 51, 10):
            self.tick(now=ahead(hours=9, minutes=minutes))
            self.assertRuns(run)
        self.tick(now=ahead(hours=10))
        self.assertEnded(run, "error")

    def test_a_failed_stop_keeps_the_place(self):
        with self.subTest("claude stop fails twice"):
            self.machine_settings(HARNESS_MACHINE_MAX="1")
            self.live_github("alpha", task(21, "in-progress"))
            self.live_github("beta", ready(9))
            self.placed("beta#9")
            run = self.session_run(21)
            self.sessions(self.session_of(run))
            self.silence(run["id"], minutes=116)
            self.tool_env["FAKECLAUDE_STOP_FAIL"] = "b0000021"
            for tries, minutes in ((1, 0), (2, 5)):
                p = self.tick(now=ahead(minutes=minutes))
                self.assertEqual(self.acts(), ["stop b0000021"] * tries)
                self.assertTrue([line for line in (p.stdout + p.stderr).splitlines()
                                 if re.search(r"#21\b", line) and "stop" in line], p.stdout + p.stderr)
                self.assertEqual(self.record(run)["outcome"], "error")
                # With a second place a start that the owner types begins no second worker of this ticket either.
                self.machine_settings(HARNESS_MACHINE_MAX="2")
                self.harness_work("dispatch", "--only", "21", now=ahead(minutes=minutes + 1),
                                  cwd=self.projects["alpha"])
                self.assertEqual(self.launched(), [])
                self.machine_settings(HARNESS_MACHINE_MAX="1")

            del self.tool_env["FAKECLAUDE_STOP_FAIL"]
            for minutes in (10, 15):
                self.tick(now=ahead(minutes=minutes))
                self.assertEqual(self.acts(), ["stop b0000021"] * 3 + ["alpha#21"])
            self.assertEqual(len(self.notifications()), 1, self.notifications())

        with self.subTest("the watchdog dies before the stop"):
            self.setUp()
            self.live_github("alpha", task(21, "in-progress"))
            self.placed()
            run = self.limited_run(21, ago(hours=3), ago(hours=1))
            self.sessions(self.session_of(run, "blocked"))
            dies = subprocess.run([sys.executable, TOOL, "watchdog"], cwd=self.elsewhere, stdin=subprocess.DEVNULL,
                                  env={**self.at(NOW), "FAKECLAUDE_STOP_KILLS": "1"}, capture_output=True, timeout=60)
            self.assertEqual(dies.returncode, -signal.SIGKILL, "the watchdog has stopped no session")
            self.assertEqual((self.record(run)["outcome"], self.acts()), ("usage-limit", []))
            self.tick(now=ahead(minutes=5))
            self.assertEqual(self.acts(), ["stop b0000021", "alpha#21"])

    def test_off_does_nothing(self):
        """Nor does a dry run. The same tick with the queue on ends both runs."""
        for name, queue, flags in (("there is no queue", None, ()), ("the queue is off", False, ()),
                                   ("a dry run", True, ("--dry-run",))):
            with self.subTest(name):
                self.setUp()
                self.live_github("alpha", task(21, "in-progress"), task(22, "in-progress"))
                stuck, silent = self.limited_run(21, ago(hours=3), ago(hours=1)), self.session_run(22)
                self.sessions(self.session_of(stuck, "blocked"), self.session_of(silent))
                self.silence(stuck["id"], silent["id"], minutes=116)
                if queue is not None:
                    self.placed(on=queue)

                def kept():
                    return self.runs_snapshot(), read_text(os.path.join(self.state, "silence.json"))
                before = kept()
                self.tick(*flags)
                self.assertEqual((self.acts(), self.notifications()), ([], []))
                self.assertEqual(kept(), before)

                self.placed()
                self.tick()
                self.assertEnded(stuck, "usage-limit")
                self.assertEnded(silent, "error")


if __name__ == "__main__":
    unittest.main()
