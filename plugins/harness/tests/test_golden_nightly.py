"""Tests for the nightly pass of the golden review over all registered projects (ticket #963):
`harness-golden review --all-projects [--max K] [--budget S]`, and the LaunchAgent that runs it.

    python3 -m unittest discover -s plugins/harness/tests -p test_golden_nightly.py

What a review of one project does is pinned in test_golden_review.py. The fixtures are in golden_support.py and
golden_review_support.py. Every run has a `fakebin` first on PATH, with recorders for terminal-notifier, osascript and
launchctl, and the scripted Claude, which knows a project by the word <name>_text on its page. So nothing here starts a
model, shows a notification, loads a LaunchAgent or touches the real ~/.claude. The main pass of a test is a real
process, a further one runs in this process.

Settled here, where the ticket does not say:
- The lines about the projects are on stdout. After `harness-golden: review of <registered name>: ` stands the word that
  `last_run` in the project's findings.json gets as its `outcome`; after `reviewed` and `failed` more may follow.
- `left for the next night` is such an outcome, with the `reason` null. It leaves `reviewed` as it was.
- A project left over goes before all others in the next pass, also before one whose review has failed and that was
  reviewed longer ago. Otherwise five projects that always fail would keep the rest from ever having a turn.
- Only a project that starts a model counts for --max, one whose review then fails too. When K have started one, a
  project that is not due is still told as such and not as left.
- `--timeout SECONDS` is the limit of each project's run of Claude here too. Claude gets no longer than what is left of
  the budget: a run that is still going then is ended.
- The subscription is used up when its budget is held, as for a single review. What was not started for that is left
  for the next night and has not failed, also when nothing was started at all. So it gives no notification, and exit 0.
- A folder that is gone or has no git is no failure: a line, no notification, exit 0, as `check --all-projects` skips
  it.
- The notification has a group of its own, or the digest's would replace it at 08:30.
- Told to stop (SIGTERM, as launchd does), a pass ends Claude too and goes on with no other project. Whatever ended a
  pass, even SIGKILL, the next one runs. It gives its lock back before it returns, as later ones run in this process.
- The budget is measured with time.monotonic() or time.time(), called through the module `time`, never by HARNESS_NOW.
- The LaunchAgent's PATH has the folders in which gh, git, Claude and terminal-notifier are found, and its log is under
  ~/.claude/harness, in a folder that the install makes.

Left open (not pinned): what the lines say beyond that, also about a folder that is gone or has no git; the words of the
notification beyond the number; the exit code of a night with a failure; more lines, on stdout or stderr, in a night
that ended early; what is told of a project that is not due once the time or the subscription is used up; what becomes
of the project whose run the budget ended, beyond that it is not `reviewed`; the order of projects that were never
reviewed, or at the same time; `--json`, `--due`, `--print`, `--answer`, `--sha` or `--repo` with `--all-projects`, and
`--max` or `--budget` without it; a limit that Claude itself reports while nothing holds the budget.
"""

from __future__ import annotations

import contextlib
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import golden_review_support as support  # noqa: E402
import launchd_support  # noqa: E402
from claude_support import invocations, provide  # noqa: E402
from gitrepo_support import run_in_process  # noqa: E402
from golden_review_support import (_FAKE, APP, NOTHING, OFF, ON_PAGE, SETTINGS, ReviewTest, finding,  # noqa: E402,F401
                                   settings, tearDownModule)
from golden_support import ENTRY, PAGE, PATH, TOOL, commit, environment, write  # noqa: E402
from work_support import LAUNCHCTL_RECORDER, executable, wait_for  # noqa: E402

LABEL = "com.ryaneskuri.harness-golden"
LEFT = "left for the next night"
LINE = re.compile(r"harness-golden: review of (.+?): (.+)")
HELLO = (f"{APP}:1", "print('hello')")      # a place in the program of the template
NOTIFIER = """#!{python} -IS
import json, os, sys
with open(os.environ["NOTIFY_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\\n")
"""
# What runs while Claude works on a project. WRITE writes a text to a file. ONCE runs a command to its end, the first
# time only, and keeps how it ended: until then Claude gives no answer, so the pass that asked it is still running.
WRITE = "import sys\nwith open(sys.argv[1], 'w') as fh:\n    fh.write(sys.argv[2])"
ONCE = """import json, os, subprocess, sys
if not os.path.exists(sys.argv[1]):
    open(sys.argv[1], "w").close()
    p = subprocess.run(sys.argv[2:], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    with open(sys.argv[1], "w") as fh:
        json.dump([p.returncode, p.stdout, p.stderr], fh)
"""


def setUpModule():
    support.setUpModule()
    _FAKE["bin"] = os.path.join(_FAKE["root"], "fakebin")
    for name in ("terminal-notifier", "osascript"):
        executable(os.path.join(_FAKE["bin"], name), NOTIFIER.format(python=sys.executable))
    executable(os.path.join(_FAKE["bin"], "launchctl"), LAUNCHCTL_RECORDER.format(python=sys.executable))
    executable(os.path.join(_FAKE["bin"], "claude"), "#!/bin/sh\nexit 0\n")      # for scripts/install.sh


def day(number):
    """The time of a night in January, for HARNESS_NOW."""
    return f"2027-01-{number:02}T05:30:00Z"


def lines(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


class Night(ReviewTest):
    """Several registered projects, {registered name: folder} in `folders`, in the registry's order."""

    def setUp(self):
        super().setUp()
        self.folders = {}
        self.notify_log, self.launch_log = (os.path.join(self.tmp, f"{name}.log") for name in ("notify", "launchctl"))

    def fakes(self):
        return {**super().fakes(), "PATH": os.pathsep.join([_FAKE["bin"], PATH]), "NOTIFY_LOG": self.notify_log,
                "HARNESS_LAUNCHCTL": os.path.join(_FAKE["bin"], "launchctl"), "LAUNCHCTL_LOG": self.launch_log}

    def env(self, **extra):
        return environment(self.home, **{**self.fakes(), **extra})

    # ------------------------------------------------------------ the projects
    def project(self, name, reviewed=None, changed=True):
        """Register a project, in a folder that is not called `name`, with <name>_text on its page. It was `reviewed`
        at that time, None: never, and has changed since or not."""
        self.folders[name] = self.copy(f"{name}-folder")
        commit(self.folders[name], "Name the project", {ENTRY: f"{PAGE}\nThis is {name}_text.\n"})
        if reviewed:
            write(self.tmp, "nothing.json", json.dumps(NOTHING))
            self.started = True      # only a pass is a real process
            self.ok("review", "--answer", os.path.join(self.tmp, "nothing.json"), "--repo", self.folders[name],
                    HARNESS_NOW=reviewed)
            if changed:
                self.change(name)
        self.register()
        return self.folders[name]

    def change(self, *names):
        for name in names:
            commit(self.folders[name], "Change the project", {"src/more.py": f"when = {time.monotonic_ns()}\n"})

    def register(self):
        write(self.home, ".claude/harness/projects.json", json.dumps(
            {"version": 1, "projects": [{"path": path, "name": name} for name, path in self.folders.items()]}))

    def stored(self, name):
        """What the project's findings.json holds."""
        path = os.path.join(self.folders[name], ".git", "harness-golden", "findings.json")
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    # ------------------------------------------------------------ Claude and the pass
    def scripted(self, *names, mode="hang", **how):
        """From now on Claude finds <project>_title in each registered project, but for these `names` it has this
        `mode`. Its calls and the notifications so far are forgotten."""
        replies = {f"{name}_text": json.dumps({"findings": [finding(f"{name}_title", ON_PAGE, HELLO)], "known": []})
                   for name in self.folders}
        provide(_FAKE["root"], replies, mode={f"{name}_text": mode for name in names}, **how)
        self.addCleanup(self.stop_leftovers)
        if os.path.exists(self.notify_log):
            os.unlink(self.notify_log)

    def during(self, script, *args):
        """A Python script that runs while Claude works, for `scripted`."""
        return {"args": [sys.executable, "-c", script, *args], "env": self.env()}

    def asked(self):
        """The projects that Claude was asked about, in this order."""
        prompts = [call["stdin"] for call in invocations(_FAKE["root"]) if call.get("query") is True]
        return [name for prompt in prompts for name in self.folders if f"{name}_text" in prompt]

    def night(self, when, *args, real=False, **extra):
        """A pass at this time, started outside of any project."""
        self.started = not real
        return self.run_tool("review", "--all-projects", *args, cwd=self.tmp, HARNESS_NOW=when, **extra)

    # ------------------------------------------------------------ what it told
    def told(self, p):
        """{project: how its one line goes on}"""
        rows = [match.groups() for match in map(LINE.fullmatch, p.stdout.splitlines()) if match]
        self.assertEqual(sorted(name for name, _ in rows), sorted(self.folders),
                         f"not one line for each project:\n{p.stdout}{p.stderr}")
        return dict(rows)

    def assertTold(self, p, **expected):
        """Each registered project has one line, with this outcome."""
        told = {name: re.sub(r"^(reviewed|failed)\b.*", r"\1", said) for name, said in self.told(p).items()}
        self.assertEqual(told, expected)

    def assertRan(self, when, **expected):
        """What the projects' last run was, at this time; the reasons of those that failed."""
        runs = {name: self.stored(name).get("last_run", {}) for name in expected}
        self.assertEqual({name: (run.get("at"), run.get("outcome")) for name, run in runs.items()},
                         {name: (when, outcome) for name, outcome in expected.items()})
        reasons = {name: run.get("reason", "missing") for name, run in runs.items()}
        self.assertEqual({name: reason for name, reason in reasons.items() if expected[name] != "failed"},
                         {name: None for name in expected if expected[name] != "failed"})
        return {name: reason for name, reason in reasons.items() if expected[name] == "failed"}

    def assertNotified(self, count):
        """There was one notification, about this number of projects."""
        notes = lines(self.notify_log)
        self.assertEqual([note[0] for note in notes], ["terminal-notifier"], notes)
        note, = notes
        self.assertRegex(note[note.index("-message") + 1], rf"\b{count}\b")
        self.assertNotIn(note[note.index("-group") + 1], ("harness-digest", "harness-bugs"))

    def assertQuiet(self, p):
        """Nothing failed in this pass."""
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(lines(self.notify_log), [])

    def assertNothingRuns(self):
        """Claude would end itself only long after this."""
        self.assertTrue(wait_for(lambda: not self.leftovers(), timeout=15), f"still running: {self.leftovers()}")

    # ------------------------------------------------------------ which projects, and in which order
    def test_reviews_only_changed_projects(self):
        self.project("alpha", reviewed=day(1), changed=False)
        self.project("bravo", reviewed=day(2))
        commit(self.project("charlie"), "Take the page away", {ENTRY: None})
        self.scripted()
        p = self.night(day(3), real=True)
        self.assertQuiet(p)
        expected = dict(alpha="unchanged", bravo="reviewed", charlie="no page")
        self.assertTold(p, **expected)
        self.assertEqual((len(p.stdout.splitlines()), p.stderr), (3, ""))
        self.assertEqual(self.asked(), ["bravo"])
        self.assertRan(day(3), **expected)
        self.assertEqual([found["title"] for found in self.stored("bravo")["findings"]], ["bravo_title"])
        self.assertEqual(self.stored("bravo")["reviewed"]["at"], day(3))

    def test_the_longest_waiting_comes_first(self):
        for name, at in (("alpha", 3), ("bravo", 1), ("charlie", 2)):
            self.project(name, reviewed=day(at), changed=False)
        self.scripted()
        # A night without a change is no review, so it does not change who waits longest.
        self.assertTold(self.night(day(4)), alpha="unchanged", bravo="unchanged", charlie="unchanged")
        self.change("alpha", "bravo", "charlie")
        p = self.night(day(5), "--max", "2", real=True)
        self.assertQuiet(p)
        self.assertEqual(self.asked(), ["bravo", "charlie"])
        expected = dict(alpha=LEFT, bravo="reviewed", charlie="reviewed")
        self.assertTold(p, **expected)
        self.assertRan(day(5), **expected)
        self.assertEqual(self.stored("alpha")["reviewed"]["at"], day(3))

        self.change("bravo")
        self.scripted()
        p = self.night(day(6), "--max", "1")
        self.assertQuiet(p)
        self.assertEqual(self.asked(), ["alpha"])
        self.assertTold(p, alpha="reviewed", bravo=LEFT, charlie="unchanged")

    def test_what_starts_no_model_uses_no_turn(self):
        self.folders["gone"] = os.path.join(self.tmp, "gone-folder")
        self.folders["plain"] = os.path.join(self.tmp, "plain-folder")
        os.makedirs(self.folders["plain"])
        self.project("alpha", reviewed=day(1), changed=False)
        commit(self.project("bravo", reviewed=day(2)), "Turn the review off", {SETTINGS: settings(**OFF)})
        self.project("charlie", reviewed=day(3))
        self.scripted()
        p = self.night(day(4), "--max", "1", real=True)
        self.assertQuiet(p)
        told = self.told(p)
        self.assertEqual((len(p.stdout.splitlines()), p.stderr), (len(self.folders), ""))
        self.assertEqual((told["alpha"], told["bravo"], told["charlie"][:8]), ("unchanged", "off", "reviewed"))
        self.assertEqual(self.asked(), ["charlie"])
        self.assertEqual((os.path.exists(self.folders["gone"]), os.listdir(self.folders["plain"])), (False, []))

    # ------------------------------------------------------------ failures
    def test_a_failure_does_not_stop_the_night(self):
        """alpha's review never answers, bravo's answers at once. Their common limit is many times what a whole pass
        with one review takes on this machine now."""
        self.project("alpha", reviewed=day(1), changed=False)
        self.project("bravo")
        self.answers(NOTHING)
        start = time.monotonic()
        self.assertTold(self.night(day(2), real=True), alpha="unchanged", bravo="reviewed")
        limit = max(8, round(6 * (time.monotonic() - start)))
        self.change("alpha", "bravo")
        self.scripted("alpha", hang=limit + 60)
        p = self.night(day(3), "--timeout", str(limit), real=True, timeout=limit + 150)
        self.assertEqual(self.asked(), ["alpha", "bravo"])
        expected = dict(alpha="failed", bravo="reviewed")
        self.assertTold(p, **expected)
        self.assertRegex(self.told(p)["alpha"], "(?i)time")
        self.assertRegex(self.assertRan(day(3), **expected)["alpha"], "(?i)time")
        self.assertEqual(self.stored("alpha")["reviewed"]["at"], day(1))
        self.assertEqual([found["title"] for found in self.stored("bravo")["findings"]], ["bravo_title"])
        self.assertNotified(1)
        self.assertNothingRuns()

    def test_failures_do_not_keep_others_from_their_turn(self):
        """Without --max five projects start a model. Those five fail, and were reviewed longer ago than the sixth."""
        names = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"]
        for number, name in enumerate(names, 1):
            self.project(name, reviewed=day(number))
        self.scripted(*names[:5], mode="native-error")
        p = self.night(day(7), real=True, timeout=150)
        self.assertEqual(self.asked(), names[:5])
        expected = {**dict.fromkeys(names, "failed"), "foxtrot": LEFT}
        self.assertTold(p, **expected)
        self.assertRan(day(7), **expected)
        self.assertNotified(5)

        self.scripted()
        p = self.night(day(8), "--max", "1")
        self.assertQuiet(p)
        self.assertEqual(self.asked(), ["foxtrot"])
        self.assertTold(p, **{**dict.fromkeys(names, LEFT), "foxtrot": "reviewed"})

    def test_an_unreadable_project_does_not_stop_the_night(self):
        findings = os.path.join(self.project("alpha", reviewed=day(1)), ".git", "harness-golden", "findings.json")
        with open(findings, "rb") as fh:
            damaged = fh.read()[:-20]
        with open(findings, "wb") as fh:
            fh.write(damaged)
        commit(self.project("bravo", reviewed=day(2)), "Break the settings", {SETTINGS: '{"env": '})
        self.project("charlie", reviewed=day(3))
        self.scripted()
        p = self.night(day(4), real=True)
        self.assertTold(p, alpha="failed", bravo="failed", charlie="reviewed")
        self.assertEqual(self.asked(), ["charlie"])
        self.assertNotified(2)
        with open(findings, "rb") as fh:
            self.assertEqual(fh.read(), damaged)

    # ------------------------------------------------------------ the limits of a night
    @contextlib.contextmanager
    def jump(self, seconds):
        """For a pass in this process these seconds have passed once Claude works on the first project."""
        working = os.path.join(self.tmp, "working")
        if os.path.exists(working):
            os.unlink(working)
        self.scripted(during=self.during(WRITE, working, ""))

        def ahead(clock):
            return lambda: clock() + (seconds if os.path.exists(working) else 0)

        with mock.patch.multiple(time, monotonic=ahead(time.monotonic), time=ahead(time.time)):
            yield

    def test_the_budget_ends_the_night(self):
        self.project("alpha", reviewed=day(1))
        self.project("bravo", reviewed=day(2))
        with self.jump(3600):      # what a night has without --budget
            p = self.night(day(3))
        self.assertQuiet(p)
        self.assertEqual(self.asked(), ["alpha"])
        self.assertTold(p, alpha="reviewed", bravo=LEFT)
        self.assertRan(day(3), alpha="reviewed", bravo=LEFT)
        self.change("alpha")
        with self.jump(2500):
            p = self.night(day(4))
        self.assertEqual(self.asked(), ["bravo", "alpha"])
        self.assertTold(p, alpha="reviewed", bravo="reviewed")

        # A run that goes on is ended with the night. On a slow machine the time may be up before it starts.
        self.change("alpha", "bravo")
        self.scripted("alpha", "bravo", hang=45)
        p = self.night(day(5), "--budget", "3", real=True, timeout=120)
        self.assertLessEqual(len(self.asked()), 1)
        said = sorted(self.told(p).values(), key=lambda outcome: outcome != LEFT)
        self.assertEqual(said[0], LEFT)
        self.assertRegex(said[1], rf"^{LEFT}$|^failed\b.*(?i:time|budget|limit)")
        self.assertNothingRuns()

    def test_a_used_up_subscription_ends_the_night(self):
        names = ["alpha", "bravo", "charlie"]
        for number, name in enumerate(names, 1):
            self.project(name, reviewed=day(number))
        hold = json.dumps({"subscription": {"exhausted_until": day(6), "reason": "weekly limit"}})
        self.scripted(during=self.during(WRITE, os.path.join(self.home, ".claude", "harness", "budgets.json"), hold))
        p = self.night(day(4), real=True)
        self.assertQuiet(p)
        self.assertEqual(self.asked(), ["alpha"])
        expected = dict(alpha="reviewed", bravo=LEFT, charlie=LEFT)
        self.assertTold(p, **expected)
        self.assertRan(day(4), **expected)

        self.change("alpha")
        self.scripted()
        p = self.night(day(5))      # used up from the start
        self.assertQuiet(p)
        self.assertEqual(self.asked(), [])
        self.assertTold(p, **dict.fromkeys(names, LEFT))
        self.assertRan(day(5), **dict.fromkeys(names, LEFT))

    # ------------------------------------------------------------ one pass at a time
    def test_two_nights_at_once(self):
        self.project("alpha", reviewed=day(1))
        self.project("bravo", reviewed=day(2))
        second = os.path.join(self.tmp, "second.json")
        self.scripted(during=self.during(ONCE, second, sys.executable, TOOL, "review", "--all-projects"))
        p = self.night(day(3), real=True)
        self.assertEqual(self.asked(), ["alpha", "bravo"])
        ended = lines(second)
        self.assertTrue(ended, "the second pass did not end while the first one ran")
        code, out, err = ended[0]
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len((out + err).strip().splitlines()), 1, out + err)
        self.assertNotRegex(out + err, LINE)
        self.assertQuiet(p)
        self.assertTold(p, alpha="reviewed", bravo="reviewed")
        self.assertTold(self.night(day(4)), alpha="unchanged", bravo="unchanged")

    def test_a_stopped_night_does_not_block_the_next(self):
        self.project("alpha", reviewed=day(1))
        self.project("bravo", reviewed=day(2))
        ready = os.path.join(_FAKE["root"], "native.ready")
        for number, how in ((3, signal.SIGTERM), (5, signal.SIGKILL)):
            with self.subTest(how.name):
                self.scripted("alpha", "bravo", hang=90)
                with open(os.path.join(self.tmp, "night.log"), "w+", encoding="utf-8") as log:
                    proc = subprocess.Popen([sys.executable, TOOL, "review", "--all-projects"], cwd=self.tmp,
                                            env=self.env(HARNESS_NOW=day(number)), stdin=subprocess.DEVNULL,
                                            stdout=log, stderr=log)
                    try:
                        wait_for(lambda: os.path.exists(ready) or proc.poll() is not None, timeout=60)
                        log.seek(0)
                        self.assertTrue(os.path.exists(ready), f"Claude never worked: {log.read()}")
                        proc.send_signal(how)
                        proc.wait(timeout=60)
                    finally:
                        proc.kill()
                        proc.wait()
                if how == signal.SIGTERM:
                    self.assertNothingRuns()
                self.stop_leftovers()
                self.assertEqual(len(self.asked()), 1)
                # That the next one comes to both projects is all to see here, so it needs no Claude.
                self.told(self.night(day(number + 1), HARNESS_CLAUDE=os.path.join(self.tmp, "missing")))

    # ------------------------------------------------------------ the LaunchAgent
    def plist(self):
        return os.path.join(self.home, "Library", "LaunchAgents", f"{LABEL}.plist")

    def job(self):
        with open(self.plist(), "rb") as fh:
            return plistlib.load(fh)

    def test_install_and_uninstall_launchd(self):
        self.scripted()
        domain, state = f"gui/{os.getuid()}", os.path.join(self.home, ".claude", "harness")
        install, uninstall = ("review", "--install-launchd"), ("review", "--uninstall-launchd")
        self.ok(*install, cwd=self.tmp)
        job = self.job()
        self.assertEqual(job["Label"], LABEL)
        self.assertEqual(job["StartCalendarInterval"], {"Hour": 5, "Minute": 30})
        self.assertFalse(job.get("RunAtLoad"))
        # Nothing is published here yet, so the program is the tool itself.
        self.assertEqual(job["ProgramArguments"][1:], [os.path.realpath(TOOL), "review", "--all-projects"])
        self.assertTrue(os.access(job["ProgramArguments"][0], os.X_OK), job["ProgramArguments"][0])
        folders = job["EnvironmentVariables"]["PATH"].split(":")
        self.assertEqual({"/opt/homebrew/bin", os.path.join(self.home, ".local", "bin"), "/usr/bin", "/bin"}
                         - set(folders), set())
        for log in (job["StandardOutPath"], job["StandardErrorPath"]):
            self.assertEqual(os.path.commonpath([log, state]), state)
            self.assertTrue(os.path.isdir(os.path.dirname(log)), log)
        self.assertEqual(lines(self.launch_log), [["launchctl", "bootout", f"{domain}/{LABEL}"],
                                                  ["launchctl", "bootstrap", domain, self.plist()]])
        p = self.run_tool(*install, cwd=self.tmp, LAUNCHCTL_FAIL="bootstrap,load")
        self.assertEqual((p.returncode, len(p.stderr.strip().splitlines())), (1, 1), p.stdout + p.stderr)

        linked = [launchd_support.linked(self.home, "harness-golden"), "review", "--all-projects"]
        for how, script in launchd_support.starts(self.home, "harness-golden"):
            with self.subTest(started_from=how):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(self.plist())
                p = run_in_process(script, install, cwd=self.tmp, env=self.env())
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(self.job()["ProgramArguments"][1:], linked)

        os.unlink(self.launch_log)
        self.ok(*uninstall, cwd=self.tmp)
        self.assertEqual(lines(self.launch_log), [["launchctl", "bootout", f"{domain}/{LABEL}"]])
        self.assertFalse(os.path.exists(self.plist()))
        self.ok(*uninstall, cwd=self.tmp, LAUNCHCTL_FAIL="bootout")      # nothing is there any more
        self.assertEqual(invocations(_FAKE["root"]), [])

    def test_the_installer_repairs_the_agent(self):
        def install():
            p = subprocess.run(["sh", os.path.join(launchd_support.REPO, "scripts", "install.sh")], cwd=self.tmp,
                               env=self.env(CLAUDE_BIN=os.path.join(_FAKE["bin"], "claude")), capture_output=True,
                               text=True, stdin=subprocess.DEVNULL, timeout=120)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            return p.stdout

        install()
        folder = os.path.dirname(self.plist())
        self.assertEqual(os.listdir(folder), ["com.ryaneskuri.harness-digest.plist"])      # that one it does add

        old = os.path.join(launchd_support.harness_root(self.home), "releases", "20260101T000000Z-gone-00000000")
        job = {"Label": LABEL, "ProgramArguments": [sys.executable, os.path.join(old, "bin", "harness-golden"),
                                                    "review", "--all-projects", "--max", "3"],
               "StartCalendarInterval": {"Hour": 4, "Minute": 17}, "EnvironmentVariables": {"PATH": "/usr/bin:/bin"}}
        with open(self.plist(), "wb") as fh:
            plistlib.dump(job, fh)
        os.unlink(self.launch_log)
        self.assertRegex(install(), rf"(?m)^LaunchAgent {re.escape(LABEL)}: ")
        linked = launchd_support.linked(self.home, "harness-golden")
        self.assertTrue(shutil.which(linked), linked)
        self.assertEqual(self.job(), dict(job, ProgramArguments=[
            sys.executable, linked, *job["ProgramArguments"][2:]]))
        domain = f"gui/{os.getuid()}"
        self.assertEqual(lines(self.launch_log), [["launchctl", "bootout", f"{domain}/{LABEL}"],
                                                  ["launchctl", "bootstrap", domain, self.plist()]])


if __name__ == "__main__":
    unittest.main()
