"""Tests for the pane `harness-manager list --watch`, the footer of the list and its evening block (ticket #915).

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_watch.py

The fixtures of the list are in manager_support.py. Here are the pane (`Pane`, with pipes and files, and `terminal`, in
a terminal), and the subscriptions: one fake for `claude` and `agy`, whose answers and log are in `WatchTest.tools`, and
the session files of Codex in `WatchTest.codex`. The clock is HARNESS_NOW, which stands still in a pane.

Only a test that sets `reads_usage` starts a reading of the subscriptions. That reading outlives the `list` that started
it, so `settle` waits for it, and each test ends with a sweep of every process that has the test's HOME.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fakegh  # noqa: E402
from manager_support import (  # noqa: E402
    MANAGER, NOW, ZONE, ManagerTest, ago, ahead, asking, blocks, chat, control_characters, epoch, ids, issue, moment,
    numbers, parked, proposed, ready, sections, setUpModule, task, tearDownModule)
from work_support import BINS, executable, read_text, write  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

DEADLINE = 60                       # seconds until a test gives up waiting for something that takes one or two
NOON = "2026-12-31T17:00:00Z"       # in ZONE, as the next two
BEFORE_SIX = "2026-12-31T22:59:00Z"
SIX = "2026-12-31T23:00:00Z"
RESETS = "Jan 4, 2027 at 9am"
LONG = "of the quarterly report, " * 5
ESCAPES = r"\x1b\[[0-9;?]*[A-Za-z]"

# claude and agy. FAKE_TOOLS_DIR has <name>.json, the answer ({"stdout", "exit", "seconds"}), agents.json, what
# `claude agents` prints, <name>.calls, a line for each other call, and <name>.ended once such a call has ended.
FAKE_TOOL = """#!{python} -IS
import json, os, sys, time
name, folder = os.path.basename(sys.argv[0]), os.environ["FAKE_TOOLS_DIR"]
def read(file):
    with open(os.path.join(folder, file), encoding="utf-8") as fh:
        return fh.read()
def note(file, text):
    with open(os.path.join(folder, file), "a", encoding="utf-8") as fh:
        fh.write(text + "\\n")
if sys.argv[1:2] == ["agents"]:
    sys.stdout.write(read("agents.json"))
    sys.exit(0)
note(name + ".calls", json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}}))
answer = json.loads(read(name + ".json"))
time.sleep(answer["seconds"])
note(name + ".ended", "")
sys.stdout.write(answer["stdout"])
sys.exit(answer["exit"])
"""
# Makes the terminal on its standard input the one that Ctrl-C comes from, then becomes the program it is given.
IN_TERMINAL = ("import fcntl, os, sys, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
               "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])")


def fake_tool(name):
    """The path of the fake `claude` or `agy`, made once per module beside setUpModule's bins."""
    path = os.path.join(BINS["root"], "toolsbin", name)
    if not os.path.exists(path):
        executable(path, FAKE_TOOL.format(python=sys.executable))
    return path


def proposal(number, *labels, **fields):
    """A ticket that the evening block offers, unless `labels` or `fields` say otherwise."""
    return proposed(number, *(labels or ("size:S", "risk:low")), **fields)


def usage_answer(used=70, resets=RESETS):
    """What `claude -p /usage --output-format json` prints. The week of all models is not the first limit in it."""
    text = (f"Current session: 12% used · resets Dec 31, 2026 at 1pm\n"
            f"Current week (all models): {used}% used · resets {resets}\n"
            f"Current week (Sonnet only): 3% used · resets {resets}")
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text})


def quota_answer(*fractions, reset="2027-01-03T09:00:00Z"):
    """What `agy usage --json` prints: a bucket of the Gemini models for each of `fractions`, and the group of the other
    models, which has no reset (docs/research/gemini-driver.md)."""
    gemini = [{"id": f"gemini-{i}", "remaining_fraction": left, "reset_time": reset}
              for i, left in enumerate(fractions)]
    others = [{"id": "3p-weekly", "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"}]
    return json.dumps({"command": {"data": {"groups": [{"buckets": gemini}, {"buckets": others}]}}})


def limits(used, resets, at="2026-12-31T08:00:00Z"):
    """The line of a Codex session file, written at `at`, that has the limits: they reset at the stamp `resets`."""
    return json.dumps({"timestamp": moment(at), "type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "primary": {"used_percent": used, "window_minutes": 10080, "resets_at": epoch(resets)}}}})


def environments():
    """(pid, its environment as one text) of the processes of this user."""
    if os.path.isdir("/proc/self"):
        for pid in filter(str.isdigit, os.listdir("/proc")):
            with contextlib.suppress(OSError), open(f"/proc/{pid}/environ", encoding="utf-8", errors="replace") as fh:
                yield int(pid), fh.read()
        return
    p = subprocess.run(["/bin/ps", "-axww", "-E", "-o", "pid=,command="], capture_output=True, text=True,
                       errors="replace", check=True, timeout=20)
    for line in p.stdout.splitlines():
        pid, _, rest = line.strip().partition(" ")
        yield int(pid), rest


@contextlib.contextmanager
def interruptible():
    """What starts in here gets SIGINT, also when the tests run as a background job, which ignores it."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


@contextlib.contextmanager
def local_time():
    """This process has the time zone ZONE."""
    try:
        with mock.patch.dict(os.environ, TZ=ZONE):
            time.tzset()
            yield
    finally:
        time.tzset()


class Pane:
    """`harness-manager list --watch` in a process of its own: its keys come from a pipe, and it prints into files. It
    is killed when the test ends first."""

    def __init__(self, test, *args, now, waits):
        self.test, folder = test, tempfile.mkdtemp(prefix="pane-", dir=test.tmp)
        self.out, self.err = os.path.join(folder, "out"), os.path.join(folder, "err")
        env = dict(test.at(now), HARNESS_MANAGER_WAITS=waits)
        with open(self.out, "w", encoding="utf-8") as out, open(self.err, "w", encoding="utf-8") as err, \
                interruptible():
            self.process = subprocess.Popen([sys.executable, MANAGER, "list", "--watch", *args], cwd=test.elsewhere,
                                            env=env, stdin=subprocess.PIPE, stdout=out, stderr=err)
        test.addCleanup(self.kill)

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        with contextlib.suppress(OSError):
            self.process.stdin.close()

    def text(self):
        return read_text(self.out)

    def draws(self):
        """What it has drawn, one text for each draw, from `Needs you` on; without the last one, which may not be
        whole, as long as the pane runs."""
        ended, text = self.process.poll() is not None, self.text()
        starts = [match.start() for match in re.finditer(r"^Needs you", text, re.M)]
        found = [text[start:end] for start, end in zip(starts, [*starts[1:], None])]
        return found if ended else found[:-1]

    def until(self, ready, what):
        """Wait for `ready()` to give something, and return that."""
        def look():
            found = ready()
            if not found and self.process.poll() is not None:
                self.test.fail(f"the pane ended with {self.process.returncode}, without {what}: "
                               f"{read_text(self.err)}{self.text()[-2000:]}")
            return found
        return self.test.until(look, lambda: f"{what}; the last draw:\n{''.join(self.draws()[-1:])}")

    def shows(self, *parts, without=()):
        """The first draw from now on with all of `parts` and none of `without`."""
        def last():
            draw = "".join(self.draws()[-1:])
            return draw if draw and all(p in draw for p in parts) and not any(p in draw for p in without) else None
        return self.until(last, f"a draw with {parts} and without {without}")

    def more(self, count=3):
        """The next `count` draws."""
        before = len(self.draws())
        self.until(lambda: len(self.draws()) >= before + count, f"{count} more draws")
        return self.draws()[before:before + count]

    def type(self, keys):
        self.process.stdin.write(keys.encode())
        self.process.stdin.flush()

    def ended(self):
        """The exit status of a pane that is to end now."""
        self.test.until(lambda: self.process.poll() is not None, lambda: "the pane does not end")
        self.test.assertNotIn("Traceback", read_text(self.err))
        return self.process.returncode


class WatchTest(ManagerTest):
    """The list with its pane and the subscriptions. Claude has 30 left, Gemini 64, and Codex has no session."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self.sweep)
        self.reads_usage = False        # whether `list` may start a reading of the subscriptions
        self.tools, self.codex = self.mk("tools"), os.path.join(self.tmp, "codex")
        self.claude, self.agy = fake_tool("claude"), fake_tool("agy")
        self.answers("claude", usage_answer())
        self.answers("agy", quota_answer(0.64))
        self.sessions()

    # ----------------------------------------------------------- what the tools answer
    def replace(self, name, text):
        """Write a file of `tools` in one step: a pane may read it at any time."""
        path = os.path.join(self.tools, name)
        write(path + ".new", text)
        os.replace(path + ".new", path)

    def answers(self, name, stdout, status=0, seconds=0):
        """What `claude` (its /usage) or `agy` answers from now on, and how long it needs for that."""
        self.replace(f"{name}.json", json.dumps({"stdout": stdout, "exit": status, "seconds": seconds}))

    def sessions(self, *rows):
        """What `claude agents` lists from now on, also for a pane that runs."""
        self.replace("agents.json", json.dumps(rows))

    def calls(self, name):
        """The calls of `claude`, those of `claude agents` left out, or of `agy`."""
        path = os.path.join(self.tools, f"{name}.calls")
        return [json.loads(line) for line in read_text(path).splitlines()] if os.path.exists(path) else []

    def codex_session(self, name, hours, *lines):
        """A session file of Codex, last written `hours` before NOW."""
        path = write(os.path.join(self.codex, "sessions", "2026", "12", "31", f"rollout-{name}.jsonl"),
                     "\n".join(lines))
        os.utime(path, (epoch(ago(hours=hours)),) * 2)

    # ----------------------------------------------------------- the tool
    def at(self, now, github=None):
        env = super().at(now, github)
        env.update(HARNESS_AGY=self.agy, CODEX_HOME=self.codex, FAKE_TOOLS_DIR=self.tools)
        if self.reads_usage:
            del env["HARNESS_MANAGER_USAGE"]
        return env

    def manager(self, *args, now=NOW):
        if self.reads_usage:            # a process of its own, as what it starts outlives it
            self.manager_ran = False
        with local_time():
            return super().manager(*args, now=now)

    def pane(self, *args, now=NOW, waits="0.05,60"):
        return Pane(self, *args, now=now, waits=waits)

    def until(self, ready, what):
        """Wait for `ready()` to give something, and return that; `what()` says what did not come."""
        limit = time.monotonic() + DEADLINE
        while True:
            found = ready()
            if found:
                return found
            if time.monotonic() > limit:
                self.fail(f"not within {DEADLINE} s: {what()}")
            time.sleep(0.02)

    def leftovers(self):
        """The processes that this test started, whoever started them for it."""
        return [pid for pid, env in environments() if f"HOME={self.home}" in env and pid != os.getpid()]

    def settle(self):
        """Wait until the reading that a `list` started has ended."""
        self.until(lambda: not self.leftovers(), lambda: f"the reading ends: {self.leftovers()}")

    def sweep(self):
        """Kill what is left."""
        limit, left = time.monotonic() + 10, self.leftovers()
        while left and time.monotonic() < limit:
            for pid in left:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            time.sleep(0.02)
            left = self.leftovers()

    def readings(self):
        """How often GitHub was read, for alpha and for beta: a reading is two gh calls, so one that goes on, or has
        one call more, is no whole number."""
        return [len(fakegh.log_entries(self.gh_log_of(name))) / 2 for name in self.projects]

    def ran(self, name, ticket, hours, minutes, outcome="ok"):
        """A run of so many `minutes` that ended `hours` before NOW."""
        self.run_of(name, ticket, ago(hours=hours, minutes=minutes), ended_at=ago(hours=hours), outcome=outcome)

    def three_runs(self):
        """What the hours are counted from: a run takes 90 minutes. They ended too long ago for Done."""
        for ticket, minutes in ((31, 60), (32, 90), (33, 120)):
            self.ran("alpha", ticket, ticket, minutes)

    # ----------------------------------------------------------- what must hold
    def assertTool(self, text, tool, left, age=r"\d+ ?(min|h|days)"):
        """One line of the text names the tool, with what is left of it and the age of the reading."""
        there = [line for line in text.splitlines() if tool.capitalize() in line
                 and re.search(rf"(?<![\d.:]){left}(?![\d.:])", line) and re.search(rf"\b({age})\b", line)]
        self.assertEqual(len(there), 1, f"{tool} with {left} left, its age {age}, in:\n{text}")

    def assertLeft(self, text, **left):
        """The text has what is left of each of the tools `left`, and does not name the others."""
        for tool in ("claude", "gemini", "codex"):
            if tool in left:
                self.assertTool(text, tool, left[tool])
            else:
                self.assertNotIn(tool.capitalize(), text)

    def left(self, now=NOW):
        """{tool: what is left of it} in the footer at `now`."""
        return {tool: row["left"] for tool, row in self.listing(now=now)["footer"]["usage"].items()}


class ManagerPane(WatchTest):
    def test_watch_reads_github_rarely(self):
        self.github("alpha", [asking(7, title="Read the dates")])
        self.github("beta", [ready(22, title="Name the columns")])
        pane = self.pane()
        pane.shows("Read the dates", "Name the columns")
        self.github("beta", [ready(22, title="Name the columns"), ready(23, title="Sort the sheets")])
        self.assertNotIn("Sort the sheets", "".join(pane.more(3)))
        self.assertEqual(self.readings(), [1, 1])

        pane.type("r")          # no Enter
        pane.shows("Read the dates", "Sort the sheets")
        pane.more(3)
        self.assertEqual(self.readings(), [2, 2])
        self.assertEqual(control_characters(pane.text()), ["\n"])

    def test_watch_shows_a_new_run_without_github(self):
        title = "Split the importer"
        self.github("alpha", [task(21, "in-progress", title=title), asking(7, title="Read the dates")])
        pane = self.pane()
        self.assertNotIn(title, pane.shows("Read the dates"))

        def under(heading):
            """Wait for a draw with the ticket under this heading."""
            pane.until(lambda: [draw for draw in pane.draws()[-1:]
                                if title in "\n".join(sections(draw).get(heading, []))], f"{title} under {heading}")
        run = self.run_of("alpha", 21, ago(minutes=5))
        self.sessions(self.session_of(run), chat("c0000001", "working", self.projects["beta"], "Look at the logs"))
        under("Running")
        pane.shows("Look at the logs")
        self.run_of("alpha", 21, ago(minutes=5), ended_at=NOW, outcome="ok")
        self.sessions()
        under("Done")
        self.assertEqual(self.readings(), [1, 1])

    def test_a_small_pane_shows_the_top(self):
        """Every title is longer than the pane is wide."""
        self.three_runs()
        self.codex_session("a", 1, limits(2.0, ahead(days=2)))
        self.reads_usage = True
        self.ok("list")
        self.settle()
        for lines, columns, asked, approved in ((20, 80, 15, 3), (24, 80, 2, 14), (10, 60, 15, 3)):
            with self.subTest(lines=lines, columns=columns, needs_you=asked, next=approved):
                self.github("alpha", [
                    *(asking(n, title=f"Question {n} {LONG}") for n in range(101, 101 + asked)),
                    *(ready(n, title=f"Step {n} {LONG}") for n in range(201, 201 + approved))])
                self.tool_env = {}
                first = self.listing()["needs_you"][0]
                self.tool_env = {"LINES": str(lines), "COLUMNS": str(columns)}
                pane = self.pane()
                for draw in pane.more(3):
                    drawn = draw.rstrip().splitlines()
                    self.assertLessEqual(len(drawn), lines, draw)
                    self.assertLessEqual(max(map(len, drawn)), columns, draw)
                    self.assertIn("Question 101", blocks(draw)[first["number"]][0])
                    self.assertRegex(draw, r"\b0 of 16 workers\b")
                    if columns == 80:
                        self.assertRegex(draw, rf"(?<![\d.]){1.5 * approved:g}(\.0)? hours of work for one worker")
                        self.assertLeft(draw, claude=30, gemini=64, codex=98)

                    # The part that does not fit says how many more it has.
                    shown = {word: len(set(re.findall(rf"\b{word} (\d+)", draw))) for word in ("Question", "Step")}
                    more = [int(count) for count in re.findall(r"\b(\d+) more\b", draw)]
                    if asked == 2:
                        self.assertEqual(shown["Question"], 2, draw)
                        self.assertIn(approved - shown["Step"], more, draw)
                    else:
                        self.assertIn(asked - shown["Question"], more, draw)
                pane.kill()

    def test_an_unread_project_keeps_its_items(self):
        mine = [parked(12, 44, title="Split the importer"), ready(22, title="Name the columns")]
        self.github("alpha", [asking(7, title="Read the dates")])
        self.github("beta", mine)
        before = numbers(self.listing())

        def notices(draw):
            """The lines about beta itself, not those of its items."""
            return [line for line in draw.splitlines() if re.search(r"\bbeta\b(?! #)", line) and "--repo" not in line]

        # Twelve minutes later beta cannot be read, and alpha has a new ticket.
        self.github("alpha", [asking(7, title="Read the dates"), ready(21, title="Sort the sheets")])
        self.github("beta", mine, fails="issues")
        pane = self.pane(now=ahead(minutes=12))
        draw = pane.shows("Read the dates", "Sort the sheets", "Split the importer", "Name the columns")
        self.assertEqual(len(notices(draw)), 1, draw)
        self.assertRegex(notices(draw)[0], r"\b12 ?min\b")
        for title, item in (("Split the importer", "parked:beta#12"), ("Name the columns", "ticket:beta#22")):
            line = next(line for line in draw.splitlines() if title in line)
            self.assertEqual([line.split()[0]], [str(n) for key, n in before.items() if key.startswith(item)])

        # It can be read again, and then once more it cannot.
        self.github("beta", [ready(23, title="Count the cells")])
        pane.type("r")
        draw = pane.shows("Read the dates", "Count the cells", without=["Split the importer"])
        self.assertEqual(notices(draw), [])
        self.github("beta", fails="prs")
        pane.type("r")
        draw = pane.until(lambda: next((d for d in pane.draws()[-1:] if notices(d)), None), "a line about beta")
        self.assertIn("Count the cells", draw)
        self.assertEqual(len(notices(draw)), 1, draw)

    def test_the_pane_starts_from_the_saved_reading(self):
        """Every plain `list` reads GitHub and saves what it read; only the pane uses that, up to its age."""
        saved, issues = os.path.join(self.state, "github.json"), [asking(7, title="Read the dates")]
        self.github("alpha", issues)
        self.assertEqual(self.listing()["github_at"], NOW)
        self.assertTrue(os.path.isfile(saved), os.listdir(self.state))
        issues += [ready(21, title="Sort the sheets"), proposal(51, title="Count the cells")]
        self.github("alpha", issues)
        data = self.listing(now=ahead(minutes=1))
        self.assertEqual((ids(data["next"]), data["github_at"]), (["ticket:alpha#21"], ahead(minutes=1)))
        self.assertEqual(self.readings(), [2, 2])

        self.github("alpha", [*issues, ready(22, title="Name the columns")])
        pane = self.pane("--evening", now=ahead(minutes=5), waits="0.05,300")
        draw = pane.shows("Read the dates", "Sort the sheets", "Count the cells")
        self.assertRegex(draw, r"GitHub.*\b4 ?min\b|\b4 ?min\b.*GitHub")       # how old it is, on one line
        self.assertNotIn("Name the columns", "".join(pane.more(3)))
        self.assertEqual(self.readings(), [2, 2])
        pane.kill()

        with self.subTest("an old reading"):
            pane = self.pane(now=ahead(minutes=7), waits="0.05,300")
            pane.shows("Read the dates", "Name the columns")
            self.assertEqual(self.readings(), [3, 3])
            pane.kill()
        with self.subTest("a damaged file"):
            self.damage("github.json", lambda content: content[:len(content) // 2])
            self.pane(now=ahead(minutes=7), waits="0.05,300").shows("Read the dates", "Name the columns")
            self.assertEqual(self.readings(), [4, 4])

    def test_q_and_ctrl_c_end_the_pane(self):
        self.github("alpha", [asking(7, title="Read the dates")])
        for name, end in (("q", lambda pane: pane.type("q")),
                          ("Ctrl-C", lambda pane: pane.process.send_signal(signal.SIGINT))):
            with self.subTest(name):
                pane = self.pane()
                pane.shows("Read the dates")
                end(pane)
                self.assertEqual(pane.ended(), 0)

    def terminal(self, key):
        """(exit status, what it printed) of a pane in a terminal of 20 lines and 80 columns, where `key` is typed
        once it has drawn the list and reads single keys. The terminal must be as it was before."""
        master, slave = pty.openpty()
        for end in (master, slave):
            self.addCleanup(os.close, end)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 20, 80, 0, 0))

        def modes():        # through the end that stays open when the pane is gone
            return termios.tcgetattr(master)[3] & (termios.ECHO | termios.ICANON | termios.ISIG)
        before, printed = modes(), []
        env = dict(self.at(NOW), HARNESS_MANAGER_WAITS="0.05,60", TERM="xterm-256color")
        with interruptible():
            p = subprocess.Popen([sys.executable, "-c", IN_TERMINAL, MANAGER, "list", "--watch"], cwd=self.elsewhere,
                                 env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)

        def kill():
            if p.poll() is None:
                p.kill()
            p.wait()
        self.addCleanup(kill)

        def text():
            """What it printed until now. It has to be read all the time, or the pane cannot go on."""
            with contextlib.suppress(OSError):      # how Linux says that the pane is gone
                while select.select([master], [], [], 0)[0]:
                    part = os.read(master, 65536)
                    if not part:                    # how macOS says it
                        break
                    printed.append(part)
            return b"".join(printed).decode("utf-8", "replace")

        def drawn():
            ended = p.poll() is not None
            return "Read the dates" in text() and not modes() & termios.ICANON or ended
        self.until(drawn, lambda: f"the pane draws the list and reads single keys:\n{text()}")
        self.assertIsNone(p.poll(), f"the pane ended:\n{text()}")
        os.write(master, key)
        self.until(lambda: (p.poll() is not None, text())[0], lambda: "the pane does not end")
        self.assertEqual(modes(), before, "the terminal is not as it was")
        return p.returncode, text()

    def test_the_pane_in_a_terminal(self):
        self.github("alpha", [asking(n, title=f"Read the dates {LONG}") for n in range(101, 116)])
        for name, key in (("q", b"q"), ("Ctrl-C", b"\x03")):
            with self.subTest(name):
                status, text = self.terminal(key)
                self.assertEqual(status, 0, text)
                self.assertNotIn("Traceback", text)
                # Its size is that of the terminal, and a cursor or a screen that was put away is there again.
                self.assertLessEqual(max(map(len, re.split(rf"{ESCAPES}|[\r\n]+", text))), 80)
                self.assertRegex(text, r"\b\d+ more\b")
                for away, back in (("\x1b[?25l", "\x1b[?25h"), ("\x1b[?1049h", "\x1b[?1049l")):
                    self.assertLessEqual(text.rfind(away), text.rfind(back))

    def test_the_end_of_input_does_not_end_the_pane(self):
        """It goes on, and at the same pace: input that has ended can always be read."""
        self.github("alpha", [asking(7, title="Read the dates")])
        pane, wait = self.pane(waits="0.5,60"), 0.5
        pane.shows("Read the dates")
        before, start = len(pane.draws()), time.monotonic()
        pane.process.stdin.close()
        pane.until(lambda: len(pane.draws()) >= before + 4, "four more draws")
        count = len(pane.draws()) - before
        self.assertLessEqual(count, (time.monotonic() - start) / wait + 1.5, "it does not wait between two draws")
        self.assertEqual(self.readings(), [1, 1])

    def test_watch_refuses_json(self):
        p = self.manager("list", "--watch", "--json")
        self.assertOneLineError(p, "--json")
        self.assertEqual((p.stdout, self.readings()), ("", [0, 0]))

    def test_the_pane_leaves_a_private_project_out(self):
        """In a Codex session, also when the owner's own list has saved it. Every text of beta has the word Payroll."""
        self.github("alpha", [asking(7, title="Read the dates")])
        self.github("beta", [asking(5, "Which Payroll file comes first?", title="Payroll dates"),
                             ready(9, title="Payroll names"), proposal(61, title="Payroll sums")])
        self.commit_settings("beta", {"HARNESS_SENSITIVE_PATHS": "data/**"})
        self.assertEqual(self.ok("list", "--evening").count("Payroll sums"), 1)

        self.tool_env = {"HARNESS_ACTIVE_CLI": "codex"}
        pane = self.pane("--evening")
        pane.shows("Read the dates", "Left out: beta")
        before = self.readings()[0]
        pane.type("r")
        pane.until(lambda: self.readings()[0] == before + 1, "one more reading of alpha")
        pane.more(3)
        self.assertNotIn("Payroll", pane.text())
        self.assertEqual(self.readings()[1], 1, "GitHub was asked about beta")

    def test_the_pane_drops_a_cached_private_project_whose_checkout_is_gone(self):
        """A deleted sensitive checkout must not be restored from github.json for Codex or Gemini."""
        self.github("alpha", [asking(7, title="Read the dates")])
        self.github("beta", [asking(5, "Which Payroll file comes first?", title="Payroll dates"),
                             ready(9, title="Payroll names")])
        self.commit_settings("beta", {"HARNESS_SENSITIVE_PATHS": "data/**"})
        self.assertIn("Payroll dates", self.ok("list"))
        shutil.rmtree(self.projects["beta"])

        self.tool_env = {"HARNESS_ACTIVE_CLI": "codex"}
        pane = self.pane(now=ahead(minutes=2), waits="0.05,300")
        pane.shows("Read the dates")
        pane.more(2)
        self.assertNotIn("Payroll", pane.text())

    def test_a_narrow_pane_keeps_the_omitted_count_on_collapsed_sections(self):
        """A collapsed section with a long heading still ends with `N more` in a 48-column pane."""
        self.github("alpha", [
            *(asking(n, title=f"Question {n}") for n in range(101, 108)),
            *(proposal(50 + n, title=f"Proposal {n}") for n in range(1, 6)),
        ])
        self.tool_env = {"LINES": "14", "COLUMNS": "48"}
        pane = self.pane("--evening")
        draw = pane.shows("Question 101")
        drawn = draw.rstrip().splitlines()
        self.assertLessEqual(len(drawn), 14, draw)
        self.assertLessEqual(max(map(len, drawn)), 48, draw)
        self.assertNotIn("Proposal 1", draw)
        proposal_lines = [line for line in drawn if "Proposals" in line]
        self.assertEqual(len(proposal_lines), 1, draw)
        self.assertRegex(proposal_lines[0], r"5 more$")


class ThreeProjectsPane(WatchTest):
    PROJECTS = {"alpha": None, "beta": None, "gamma": None}

    def test_every_unread_project_keeps_its_warning_line_in_a_small_pane(self):
        """Three unread projects with cached questions all show their Not read line and age in 24x80."""
        self.github("alpha", [asking(1, title="Alpha Q1"), asking(2, title="Alpha Q2"), asking(3, title="Alpha Q3")])
        self.github("beta", [asking(4, title="Beta Q1"), asking(5, title="Beta Q2"), asking(6, title="Beta Q3")])
        self.github("gamma", [asking(7, title="Gamma Q1"), asking(8, title="Gamma Q2")])
        self.listing()
        for name in ("alpha", "beta", "gamma"):
            self.github(name, fails="issues")
        self.tool_env = {"LINES": "24", "COLUMNS": "80"}
        pane = self.pane(now=ahead(minutes=12))
        draw = pane.shows("Alpha Q1", "Beta Q1")
        drawn = draw.rstrip().splitlines()
        self.assertLessEqual(len(drawn), 24, draw)
        self.assertLessEqual(max(map(len, drawn)), 80, draw)
        for name in ("alpha", "beta", "gamma"):
            matching = [line for line in drawn if line.startswith(f"Not read: {name}")]
            self.assertEqual(len(matching), 1, f"missing Not read line for {name} in:\n{draw}")
            self.assertRegex(matching[0], r"\b12 ?min\b")


class ManagerFooter(WatchTest):
    def test_footer_hours(self):
        self.github("alpha", [ready(21), ready(23, blocked_by=[21])])
        self.github("beta", [ready(22)])
        self.ran("alpha", 31, 31, 60)
        self.ran("beta", 32, 32, 120)
        self.assertIsNone(self.listing()["footer"]["hours"])
        text = self.ok("list")
        self.assertIn("cannot tell", text.lower())
        self.assertNotIn("hours of work for one worker", text)

        self.ran("alpha", 33, 33, 90)
        self.assertEqual(self.listing()["footer"]["hours"], 4.5)
        text = self.ok("list")
        self.assertRegex(text, r"(?<![\d.])4\.5 hours of work for one worker\b")
        self.assertNotIn("cannot tell", text.lower())

    def test_hours_count_what_can_start(self):
        """A ticket takes 1.5 hours."""
        self.three_runs()
        rows = [
            ("nothing is approved", [proposed(21)], [], 0),
            ("a chain", [ready(21), ready(22, blocked_by=[21]), ready(23, blocked_by=[22])], [], 3),
            ("one that waits for two", [ready(21), ready(22), ready(23, blocked_by=[21, 22])], [], 3),
            ("one that also waits for a proposed ticket", [ready(21), ready(23, blocked_by=[21, 40]), proposed(40)],
             [], 1),
            ("one that also waits for the owner", [ready(21), ready(23, blocked_by=[21, 7]), asking(7)], [], 1),
            ("a blocker with the number of another project's ticket", [ready(21)],
             [proposed(21), ready(23, blocked_by=[21])], 1),
            ("both projects", [ready(21)], [ready(21), ready(22, blocked_by=[21])], 3),
        ]
        for name, alpha, beta, tickets in rows:
            with self.subTest(name):
                self.github("alpha", alpha)
                self.github("beta", beta)
                self.assertEqual(self.listing()["footer"]["hours"], 1.5 * tickets)
        with self.subTest("a project on hold"):         # nothing of it is suggested
            self.ok("hold", "beta")
            self.assertEqual(self.listing()["footer"]["hours"], 1.5)

    def test_hours_use_the_newest_twenty_runs(self):
        """Those that ended `ok`, in any project: ten of an hour, nine of two hours and one of twenty."""
        self.github("alpha", [ready(21)])
        for hours in range(1, 6):
            self.ran("alpha", 100 + hours, hours, 5, "error")
        for i in range(20):
            self.ran(("alpha", "beta")[i // 2 % 2], 200 + i, 6 + i, (60, 120)[i % 2] if i != 7 else 1200)
        for hours in range(40, 45):
            self.ran("alpha", 300 + hours, hours, 120)
        self.assertEqual(self.listing()["footer"]["hours"], 1.5)

    def test_footer_workers(self):
        """The count is that of a dispatch: every live run on this machine, in no matter which repository, but no chat
        and no run in the cloud."""
        self.machine_settings(HARNESS_MACHINE_MAX="2")
        works = self.run_of("alpha", 21, ago(hours=1))
        self.ended_run("alpha", 22, 2)
        self.run_of("alpha", 23, ago(hours=1), venue="cloud", bg_id=None)
        logs = chat("c0000001", "working", self.projects["alpha"])
        self.sessions(self.session_of(works), logs)
        self.assertEqual(self.listing()["footer"]["workers"], {"used": 1, "max": 2})
        self.assertRegex(self.ok("list"), r"(?<!\d)1 of 2 workers\b")

        self.machine_settings(HARNESS_MACHINE_MAX="3")
        waits, elsewhere = self.run_of("alpha", 24, ago(hours=1)), self.run_of("beta", 21, ago(hours=1))
        self.sessions(self.session_of(works), self.session_of(waits, "blocked"), self.session_of(elsewhere), logs)
        self.register("alpha")
        self.assertEqual(self.listing()["footer"]["workers"], {"used": 3, "max": 3})

    def test_subscriptions_are_read_in_the_background(self):
        self.answers("claude", usage_answer(), seconds=5)
        self.reads_usage, self.tool_env = True, {"ANTHROPIC_API_KEY": "dummy-key"}
        self.assertNotIn("claude", self.left())
        self.assertFalse(os.path.exists(os.path.join(self.tools, "claude.ended")), "`list` waited for the reading")
        self.listing()          # while the reading goes on
        self.settle()
        usage = self.listing()["footer"]["usage"]
        self.assertEqual(usage.get("claude"), {"left": 30, "resets": RESETS, "at": NOW})
        for name, argv in (("claude", ["-p", "/usage"]), ("agy", ["usage", "--json"])):
            self.assertEqual([call["argv"][:2] for call in self.calls(name)], [argv])
        call = self.calls("claude")[0]
        self.assertIn("json", call["argv"])
        self.assertEqual(call["cwd"], self.state)
        self.assertNotIn("dummy-key", [*call["env"].values(), *self.calls("agy")[0]["env"].values()])

        # At most once an hour, and the footer says how old the reading is.
        self.answers("claude", usage_answer(used=80))
        text = self.ok("list", now=ahead(minutes=59))
        self.assertTool(text, "claude", 30, "59 ?min")
        self.assertTool(text, "gemini", 64, "59 ?min")
        self.settle()
        self.assertEqual([len(self.calls(name)) for name in ("claude", "agy")], [1, 1])
        self.listing(now=ahead(minutes=61))
        self.settle()
        self.assertEqual([len(self.calls(name)) for name in ("claude", "agy")], [2, 2])
        self.assertEqual(self.left(now=ahead(minutes=62)), {"claude": 20, "gemini": 64})

    def test_two_lists_at_once_start_one_reading(self):
        self.answers("claude", usage_answer(), seconds=1.5)
        self.reads_usage = True
        for p in [self.start("list", "--json"), self.start("list", "--json")]:
            _, err = p.communicate(timeout=DEADLINE)
            self.assertEqual(p.returncode, 0, err)
        self.settle()
        self.assertEqual([len(self.calls(name)) for name in ("claude", "agy")], [1, 1])
        self.assertEqual(self.left(), {"claude": 30, "gemini": 64})

    def test_a_reading_that_was_killed_does_not_stop_the_next(self):
        self.answers("claude", usage_answer(), seconds=DEADLINE)
        self.reads_usage = True
        self.listing()
        self.until(lambda: self.calls("claude") or not self.leftovers(), lambda: "the reading asks Claude")
        self.sweep()
        self.answers("claude", usage_answer())
        self.listing(now=ahead(minutes=61))
        self.settle()
        self.assertEqual(self.left(now=ahead(minutes=62)), {"claude": 30, "gemini": 64})

    def test_an_old_codex_reading_is_left_out(self):
        self.reads_usage = True

        def codex(resets):
            """The row of Codex in the footer, and the text; the reading is an hour old, and the limits reset at
            `resets`. The newest session has none, and what is above and below the reading does not count."""
            shutil.rmtree(self.state, ignore_errors=True)
            old, new = limits(60.0, resets, "2026-12-31T07:00:00Z"), limits(2.0, resets)
            self.codex_session("a", 9, limits(70.0, resets, "2026-12-31T00:00:00Z"))
            self.codex_session("b", 1, '{"type": "session_meta", "payload": {}}', old, new, new[:-5])
            self.codex_session("c", 0, new.replace(json.dumps(json.loads(new)["payload"]["rate_limits"]), "null"))
            self.listing()
            self.settle()
            return self.listing()["footer"]["usage"].get("codex"), self.ok("list")

        row, text = codex(ahead(days=2))
        self.assertEqual((row or {}).get("left"), 98)
        self.assertRegex(str(row["at"]), r"^2026-12-31T08:00:00")
        self.assertTool(text, "codex", 98, "1 ?h|60 ?min")
        row, text = codex(ago(minutes=1))
        self.assertIsNone(row)
        self.assertNotIn("Codex", text)

    def test_a_reading_that_says_nothing_is_left_out(self):
        self.reads_usage = True
        soon = ahead(days=2)
        nothing = json.dumps({"type": "result", "is_error": False, "result": "You are not logged in"})
        no_buckets = json.dumps({"command": {"data": {"groups": [{"buckets": [{"id": "gemini-weekly"}]}]}}})
        rows = [            # name, Claude's answer, that of agy, the line of the Codex session, what is left
            ("Claude fails, agy is not there", ("", 1), None, limits(2.0, soon), {"codex": 98}),
            ("other answers", (nothing,), (no_buckets,), '{"payload": {"rate_limits": {"primary": null}}}', {}),
            ("no JSON, no session", ("Error: no account\n",), ("Error: no account\n",), None, {}),
            ("all three", (usage_answer(),), (quota_answer(0.64, 0.29),), limits(2.0, soon),
             {"claude": 30, "gemini": 29, "codex": 98}),
        ]
        for name, claude, agy, codex, left in rows:
            with self.subTest(name):
                for folder in (self.state, self.codex):
                    shutil.rmtree(folder, ignore_errors=True)
                self.answers("claude", *claude)
                self.answers("agy", *(agy or ("",)))
                self.agy = fake_tool("agy") if agy else os.path.join(self.tmp, "nothing", "agy")
                if codex:
                    self.codex_session("a", 1, codex)
                self.listing()
                self.settle()
                self.assertEqual(self.left(), left)
                self.assertLeft(self.ok("list"), **left)

        with self.subTest("a damaged file"):
            self.reads_usage = False
            for change in (lambda content: b"[]", lambda content: b"{"):
                self.damage("usage.json", change)
                self.assertEqual(self.left(), {})

    def test_a_reading_is_left_out_after_its_reset(self):
        """Until then an old reading is shown, with its age."""
        self.answers("agy", quota_answer(0.64, reset="2027-01-03T09:00:00Z"))
        self.codex_session("a", 1, limits(2.0, "2027-01-02T09:00:00Z"))
        self.reads_usage = True
        self.listing()
        self.settle()
        self.reads_usage = False
        for now, tools in ((ahead(hours=3), ["claude", "codex", "gemini"]),
                           ("2027-01-02T08:00:00Z", ["claude", "codex", "gemini"]),
                           ("2027-01-02T10:00:00Z", ["claude", "gemini"]), ("2027-01-03T10:00:00Z", ["claude"]),
                           ("2027-01-05T10:00:00Z", [])):
            with self.subTest(now=now):
                self.assertEqual(sorted(self.left(now=now)), tools)

    def test_codex_scans_past_newer_sessions_without_limits(self):
        """More than ten newer session files without rate_limits do not hide an older valid reading."""
        self.reads_usage = True
        self.codex_session("valid", 15, limits(2.0, ahead(days=2)))
        for i in range(12):
            self.codex_session(f"empty-{i:02d}", 1 + i, '{"type": "session_meta", "payload": {}}')
        self.listing()
        self.settle()
        self.assertEqual(self.left().get("codex"), 98)

    def test_gemini_with_unreadable_reset_time_is_left_out(self):
        """An unreadable reset_time omits Gemini rather than treating it as non-expiring; 1970 stays valid."""
        self.reads_usage = True
        self.answers("agy", quota_answer(0.64, reset="not-a-timestamp"))
        self.listing()
        self.settle()
        self.assertNotIn("gemini", self.left())

        shutil.rmtree(self.state, ignore_errors=True)
        self.answers("agy", quota_answer(0.5, reset="1970-01-01T00:00:00Z"))
        self.listing()
        self.settle()
        row = self.listing()["footer"]["usage"].get("gemini")
        self.assertEqual((row or {}).get("left"), 50)
        self.assertIsNone((row or {}).get("resets"))


class ManagerEvening(WatchTest):
    def offered(self, *args, now):
        """{ticket: number} of the proposals of a list."""
        rows = self.listing(*args, now=now)["proposals"]
        self.assertEqual({row["kind"] for row in rows} - {"proposal"}, set())
        return {(row["project"], row["ticket"]): row["number"] for row in rows}

    def test_evening_block(self):
        good = ("size:S", "risk:low")
        self.github("alpha", [
            proposal(51, title="Count the cells", body="## Request\nCount each cell.\n"),
            proposal(52, "size:M", "risk:low"), proposal(53, "size:S", "risk:high"), proposal(54, blocked_by=[51]),
            proposal(55, title="Unstick #12: tests time out"), proposal(56, title="Unstick #13: it is too large"),
            proposal(57, title="Sort the sheets", blocked_by=[(12, "CLOSED")]), parked(13, 56), ready(58, *good),
            issue(59, "epic", "status:proposed", *good, sub_issues=(2, 1))])
        self.github("beta", [parked(12, 99), proposal(61, title="Name the rows")])
        self.ok("hold", "beta")
        expected = [("alpha", 51), ("alpha", 56), ("alpha", 57)]

        for now in (NOW, NOON, "2026-12-31T18:00:00Z", BEFORE_SIX):         # the third is six o'clock, but in UTC
            with self.subTest(now=now):
                self.assertEqual(self.offered(now=now), {})
        self.assertNotIn("Count the cells", self.ok("list", now=BEFORE_SIX))
        found = self.offered(now=SIX)
        self.assertEqual(sorted(found), expected)
        self.assertEqual(self.offered(now=NOON), {})
        self.assertEqual(self.offered("--evening", now=NOON), found)
        self.assertEqual(self.offered("--evening", now=SIX), found)

        rows = {row["ticket"]: row for row in self.listing(now=SIX)["proposals"]}
        self.assertHas(rows[51], title="Count the cells",
                       command=f"harness-board promote 51 --repo {self.projects['alpha']}")
        for text in (self.ok("list", now=SIX), self.ok("list", "--evening", now=NOON)):
            for row in rows.values():
                lines = [line for line in text.splitlines() if row["title"] in line]
                self.assertEqual(len(lines), 1, text)
                self.assertEqual(lines[0].split()[0], str(row["number"]))
                self.assertIn(row["command"], lines[0])
        self.assertIn("Count each cell.", self.ok("show", str(found["alpha", 51]), now=SIX))

        self.ok("release", "beta")
        self.assertEqual(sorted(self.offered(now=SIX)), [*expected, ("beta", 61)])

    def test_the_newest_ten_are_proposed(self):
        """Over all projects together; their numbers say nothing about their age."""
        boards, days = {"alpha": [], "beta": []}, (14, 3, 9, 6, 12, 5, 8, 13, 4, 11, 7, 10)
        for i, day in enumerate(days):
            boards[("alpha", "beta")[i % 2]].append(
                proposal(51 + i, title=f"Import step {day}", created=f"2026-12-{day:02d}T08:00:00Z"))
        for name, issues in boards.items():
            self.github(name, issues)
        newest = [f"Import step {day}" for day in range(14, 4, -1)]
        self.assertEqual([row["title"] for row in self.listing("--evening")["proposals"]], newest)
        shown = re.findall(r"Import step \d+", self.ok("list", "--evening"))
        self.assertEqual(shown, newest)

    def test_a_proposal_keeps_its_number(self):
        """As long as its ticket is proposed, also when no list of more than a day has shown it."""
        mine, day = proposal(51), "2027-01-02"
        self.github("alpha", [mine])
        number = self.offered(now=SIX)["alpha", 51]
        self.listing(now="2027-01-01T09:00:00Z")
        self.github("alpha", [mine, asking(8), ready(21)])
        self.assertNotIn(number, numbers(self.listing(now=f"{day}T12:00:00Z")).values())
        self.assertEqual(self.offered("--evening", now=f"{day}T12:05:00Z"), {("alpha", 51): number})

        # Its ticket is closed: a day later its number is free, as that of any other item.
        self.github("alpha", [asking(8), ready(21)])
        self.listing(now=f"{day}T13:00:00Z")
        self.github("alpha", [asking(8), ready(21), ready(22)])
        self.assertEqual(numbers(self.listing(now="2027-01-03T15:00:00Z"))["ticket:alpha#22"], number)


if __name__ == "__main__":
    unittest.main()
