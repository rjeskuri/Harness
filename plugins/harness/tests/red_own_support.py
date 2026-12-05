"""Fixtures shared by test_red_own.py and test_harness_red.py (`harness-red files` and `run`): real git under a
temporary folder with a temporary HOME, a recording test command, and probe test modules that report when their
process ran (ticket #504). Not collected.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin")
TOOL = os.path.join(BIN, "harness-red")
GIT = shutil.which("git")
BRANCH, SLUG, TICKET = "t/253-own", "t-253-own", 253
T = "plugins/harness/tests/"

PASSING_TEST = ("import unittest\n\n\nclass ModelsTest(unittest.TestCase):\n"
                "    def test_ok(self):\n        self.assertEqual(2 + 3, 5)\n")
FAILING_TEST = PASSING_TEST.replace("2 + 3, 5", "2 + 3, 6")

# The test command these tests install: it appends one JSON line per invocation (argv, cwd, bytecode env) to
# $RECORD_ARGV, prints $RUNNER_LINES numbered lines, sleeps $RUNNER_SLEEP seconds and exits $RUNNER_EXIT.
RECORDER = """\
import json, os, sys, time
with open(os.environ["RECORD_ARGV"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(),
                         "bytecode": os.environ.get("PYTHONDONTWRITEBYTECODE")}) + "\\n")
for i in range(1, int(os.environ.get("RUNNER_LINES", "0")) + 1):
    print("out %03d end" % i)
sys.stdout.flush()
time.sleep(float(os.environ.get("RUNNER_SLEEP", "0")))
sys.exit(int(os.environ.get("RUNNER_EXIT", "0")))
"""


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


class Repos:
    """The fixture, mixed into each TestCase: fresh repositories, the tool as a subprocess, a recording command."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="harness-red-own-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        fakebin = os.path.join(self.tmp, "fakebin")
        python3 = write(os.path.join(fakebin, "python3"), f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        os.chmod(python3, 0o755)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("HARNESS_", "GIT_")) and k not in ("CLAUDE_PROJECT_DIR", "PYTHONPATH")}
        env.update(HOME=self.home, PATH=os.pathsep.join([fakebin, os.path.dirname(GIT), "/usr/bin", "/bin"]),
                   GIT_CEILING_DIRECTORIES=self.tmp, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@localhost",
                   GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@localhost")
        self.env = env
        self.cases = 0
        self.recorder = write(os.path.join(self.tmp, "recorder.py"), RECORDER)
        self.argv_log = os.path.join(self.tmp, "argv.jsonl")

    # ------------------------------------------------------------ repositories
    def git(self, cwd, *args):
        return subprocess.run([GIT, "-C", cwd, "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false", *args],
                              env=self.env, capture_output=True, text=True, check=True).stdout.strip()

    def new_repo(self, files, main_extra=None, branch=BRANCH):
        """A fresh origin, clone and worktree on `branch`; main holds `files` (each with its own text) and
        `main_extra` (path -> text). Returns (main checkout, worktree)."""
        self.cases += 1
        root = os.path.join(self.tmp, f"case{self.cases}")
        origin, repo = os.path.join(root, "origin.git"), os.path.join(root, "repo")
        os.makedirs(root)
        self.git(root, "init", "--bare", "-q", origin)
        self.git(root, "clone", "-q", origin, repo)
        self.git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
        for rel in files:
            write(os.path.join(repo, rel), f"# {rel}\n")
        for rel, text in (main_extra or {}).items():
            write(os.path.join(repo, rel), text)
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "main")
        self.git(repo, "push", "-q", "-u", "origin", "main")
        with open(os.path.join(repo, ".git", "info", "exclude"), "a", encoding="utf-8") as fh:
            fh.write(".claude/settings.local.json\n")
        wt = os.path.join(root, "wt")
        self.git(repo, "worktree", "add", "-q", wt, "-b", branch, "origin/main")
        return repo, wt

    def change(self, wt, changes, commit=False):
        """Apply path -> action ('edit', 'new', 'delete' (left unstaged), 'rm' (git rm)), then commit if asked."""
        for rel, action in changes.items():
            path = os.path.join(wt, rel)
            if action == "edit":
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write("# changed on the branch\n")
            elif action == "new":
                write(path, f"# new {rel}\n")
            elif action == "delete":
                os.remove(path)
            elif action == "rm":
                self.git(wt, "rm", "-q", rel)
            else:
                raise AssertionError(action)
        if commit:
            self.git(wt, "add", "-A")
            self.git(wt, "commit", "-q", "-m", "branch changes")

    def state(self, repo):
        key = hashlib.sha1(os.path.realpath(repo).encode("utf-8")).hexdigest()[:12]
        return os.path.join(self.home, ".claude", "harness", "repos", key)

    # ------------------------------------------------------------ the tool
    def red(self, wt, *args, cwd=None, **extra):
        return subprocess.run([sys.executable, TOOL, *args], cwd=cwd or wt, env=dict(self.env, **extra),
                              capture_output=True, text=True, timeout=120)

    def own(self, wt, *args, **extra):
        """`harness-red files` (text): the listed paths; fails unless it exits 0."""
        p = self.red(wt, "files", *args, **extra)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        return p.stdout.splitlines()

    def own_json(self, wt, *args, **extra):
        p = self.red(wt, "files", "--json", *args, **extra)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def recording(self, **extra):
        """Environment for a HARNESS_TEST_CMD that records its argv into self.argv_log."""
        return dict({"HARNESS_TEST_CMD": f"python3 {shlex.quote(self.recorder)} {{files}}",
                     "RECORD_ARGV": self.argv_log}, **extra)

    def invocations(self):
        if not os.path.exists(self.argv_log):
            return []
        with open(self.argv_log, encoding="utf-8") as fh:
            calls = [json.loads(line) for line in fh if line.strip()]
        os.remove(self.argv_log)
        return calls

    def assertOneLineError(self, p, *needles):
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        for needle in needles:
            self.assertIn(needle, p.stderr)


# --------------------------------------------------------------- probe modules (#504)
# A test module that appends "start" and "end" lines (module, pid, wall clock, cwd, bytecode env) to $PROBE_LOG from
# inside its one test. Between them it waits until $PROBE_PEERS modules have started in that log (so with peers it
# passes only when that many ran side by side), then for the file $PROBE_GATE to exist, then holds $PROBE_HOLD seconds.
# Both waits give up after DEADLINE seconds.
PROBE = """\
import json
import os
import time
import unittest
{imports}

DEADLINE = 60


def log(event):
    line = {{"event": event, "module": __name__.rsplit(".", 1)[-1], "run": os.environ.get("PROBE_RUN", ""),
            "pid": os.getpid(), "at": time.time(), "cwd": os.getcwd(),
            "bytecode": os.environ.get("PYTHONDONTWRITEBYTECODE")}}
    with open(os.environ["PROBE_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\\n")


def started():
    with open(os.environ["PROBE_LOG"], encoding="utf-8") as fh:
        return sum(1 for ln in fh if '"event": "start"' in ln)


class ProbeTest(unittest.TestCase):
    def test_probe(self):
        log("start")
        deadline = time.monotonic() + DEADLINE
        peers = int(os.environ.get("PROBE_PEERS", "0"))
        while started() < peers and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertGreaterEqual(started(), peers, "the other modules never ran beside this one")
        gate = os.environ.get("PROBE_GATE")
        while gate and not os.path.exists(gate) and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(float(os.environ.get("PROBE_HOLD", "0")))
        log("end")
        {last}
"""


def probe(imports="", last="pass"):
    """The text of a probe module: `imports` at its top, `last` the statement its test ends on."""
    return PROBE.format(imports=imports, last=last)


def events(log, run=None):
    try:
        with open(log, encoding="utf-8") as fh:
            found = [json.loads(ln) for ln in fh if ln.endswith("\n")]
    except FileNotFoundError:
        return []
    return [e for e in found if run is None or e["run"] == run]


def starts(log, run=None):
    return [e for e in events(log, run) if e["event"] == "start"]


def max_alive(found):
    """The most modules between their "start" and "end" at one moment; each such span lies inside its process's life."""
    alive = most = 0
    for e in sorted(found, key=lambda e: (e["at"], e["event"] == "start")):
        alive += 1 if e["event"] == "start" else -1
        most = max(most, alive)
    return most


def wait_until(done, seconds):
    """Poll `done` for up to `seconds`; whether it became true."""
    end = time.monotonic() + seconds
    while not done():
        if time.monotonic() > end:
            return False
        time.sleep(0.05)
    return True


def is_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def kill_pid(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


class Probes(Repos):
    """Repos plus probe modules on the branch and the checks on what `run` says about each module."""

    def probe_repo(self, modules, main=None):
        """A worktree whose own files are exactly the new, uncommitted `modules` (path -> text)."""
        _, wt = self.new_repo(["README.md"], main)
        for rel, text in modules.items():
            write(os.path.join(wt, rel), text)
        return wt

    def probe_log(self):
        """A fresh probe log; a module still running at the end of the test is killed."""
        self.logs = getattr(self, "logs", 0) + 1
        log = os.path.join(self.tmp, f"probe{self.logs}.jsonl")
        self.addCleanup(self.reap, log)
        return log

    def reap(self, log):
        found = events(log)
        ended = {e["pid"] for e in found if e["event"] == "end"}
        for e in found:
            if e["pid"] not in ended:
                kill_pid(e["pid"])

    def assertSummary(self, p, pattern):
        """The first line matches `pattern` whole and the second is the elapsed seconds."""
        lines = p.stdout.splitlines()
        self.assertGreaterEqual(len(lines), 2, p.stdout + p.stderr)
        self.assertRegex(lines[0], rf"\A(?:{pattern})\Z")
        self.assertRegex(lines[1], r"\Aelapsed: \d+(\.\d+)?s\Z")

    def assertModule(self, p, path, status, others=()):
        """`run` lists `path` after the summary lines, on a line no other module of `others` shares, with `status`:
        "ok", "failed", "not ok" (a stopped module) or "not failed" (a module without tests). A traceback's
        `File "..."` line is not a result line. The line's wording and layout are the tool's choice."""
        head = "\n".join(p.stdout.splitlines()[:2])
        lines = [ln for ln in p.stdout.splitlines()[2:] if path in ln and 'File "' not in ln]
        self.assertTrue(lines, f"no result line for {path} after: {head}")
        rest = [ln.replace(path, " ") for ln in lines]
        ok = any(re.search(r"\bok\b", ln, re.I) for ln in rest)
        failed = any(re.search(r"fail", ln, re.I) for ln in rest)
        if status == "ok":
            self.assertEqual((ok, failed), (True, False), f"{path} is not reported ok: {lines}")
        elif status == "failed":
            self.assertEqual((ok, failed), (False, True), f"{path} is not reported failed: {lines}")
        elif status == "not ok":
            self.assertFalse(ok, f"{path} is reported ok: {lines}")
        else:
            self.assertEqual(status, "not failed")
            self.assertFalse(failed, f"{path} is reported failed: {lines}")
        for other in others:
            if other != path:
                self.assertFalse([ln for ln in lines if other in ln], f"{path} and {other} share a line: {lines}")
