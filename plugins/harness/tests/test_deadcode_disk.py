"""Tests for the disk step of `harness-deadcode daily` (ticket #620): the regenerable files the nightly job removes
for the repository --repo names, before the dead-code steps, and `--disk-only`.

    python3 -m unittest discover -s plugins/harness/tests -p test_deadcode_disk.py

The world, per test: a main checkout with its own bare `origin` (both copied from a template made once per module),
its ticket worktrees under .claude/worktrees/, a HOME whose ~/.claude/jobs/<id>/ folders are background sessions,
and a folder standing in for /private/tmp (HARNESS_DISK_TMP). A `fakebin` written once per module holds `gh`
(fakegh.py: each ticket's state answered both for `gh issue view N` and for REST GET issues/N) and `lsof` (a folder
in FAKELSOF_BUSY is held open by a process, one in FAKELSOF_FAIL makes lsof fail). harness-work is the real one
beside harness-deadcode. Each test's first run is a real process, its further runs in process
(gitrepo_support.run_in_process). Ages are set with os.utime on every file and folder of a fixture; what goes and
what stays is written out from the fixture, never asked of the tool. The launchd side (one LaunchAgent per
repository, the legacy plist's migration) is in test_deadcode_daily.py.

Rulings these tests rest on (the ticket leaves them open):
- Seams: HARNESS_DISK_TMP is the folder scanned for old venvs (default /private/tmp), HARNESS_LSOF the lsof to run
  (default `lsof`), and ~/.claude/jobs comes from HOME. lsof is asked with `+D <folder>` (per venv, or once for a
  folder above them, reading the NAME column, `-F n` or `-t`): exit 0 with output means in use, exit 1 with no
  output unused, anything else (a failure, a timeout, no lsof) is a doubt, which keeps it.
- A job is ended when its state.json `state` is done, stopped or failed. It is the repository's when its `cwd` is
  the main checkout or a path under <main>/.claude/worktrees/, whether that worktree still exists or not (a
  ticket's worktree is usually gone by the time its session is a day old); a sibling folder whose name starts with
  the main checkout's is another repository. It is old enough when nothing in it changed for 24 hours (the tests
  age every file of the job folder, state.json and timeline.jsonl included, and set updatedAt to match). Only the
  top-level entries of its tmp/ are pinned: a folder holding pyvenv.cfg (whatever its name), node_modules,
  __pycache__ and .pytest_cache go, unless the name holds `backup`; files and other folders stay, and so do the job
  folder, state.json and timeline.jsonl. A venv's symlinks are removed as links: what they point at stays.
- A /tmp venv is a top-level folder of HARNESS_DISK_TMP holding pyvenv.cfg, whatever its name, removed when older
  than 3 days (its mtime and its pyvenv.cfg's) and lsof says no process holds it; one deeper down is not one.
- A worktree's ticket is N of its branch t/N-<slug>; a branch without one is left alone. The ticket's state is read
  per issue (`gh issue view N --json state`, or GET repos/{owner}/{repo}/issues/N); only a closed one removes, and a
  failed read keeps the worktree. A closed ticket's worktree goes through `harness-work worktree remove <branch>`
  (which deletes the local branch as well), unless it is dirty (`git status --porcelain`) or holds commits on no
  remote-tracking ref (`git rev-list HEAD --not --remotes`): then it is kept and named in the output, and the run
  still exits 0.
- The output (stdout and stderr together, as launchd.log holds them) names each removed item, and with --dry-run
  each removable one, by its path (absolute, or with ~ for HOME; a worktree by its path or its branch), on a line
  that also holds its size; and a summary line naming the repository with the two figures, the statvfs free-space
  change and the summed du sizes, each a number with a unit (B, kB, KiB, MB, MiB, M, GB, ...). Under launchd that
  output is ~/.claude/harness/deadcode/launchd.log (the plist's StandardOutPath, pinned in test_deadcode_daily.py);
  whether a run by hand also appends the line there is not pinned. Only the du figure's value is checked, loosely:
  within -15%/+30% of the bytes the removed items' files hold, read in base 1000 or 1024.
- The disk step runs first in every `daily`: also when daily.json says a ticket was filed today, and when the
  dead-code step then fails (no HARNESS_DEADCODE_EPIC). A full `daily --dry-run` removes nothing either.
  `--disk-only` runs only the disk step: on a repository without plugins/harness/, and on a Harness checkout with a
  candidate and an epic it files nothing.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

import fakegh
from gitrepo_support import GIT, copy_repo, run_in_process

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(TESTS_DIR)
TOOL = os.path.join(PLUGIN, "bin", "harness-deadcode")
FAKEGH = os.path.join(TESTS_DIR, "fakegh.py")
MIB = 1 << 20
HOUR = 3600
DAY = 24 * HOUR
OLD_JOB, FRESH_JOB = 30, 20                    # hours: either side of the 1 day an ended job must sit still
OLD_VENV, NEW_VENV = 3.5, 2.5                  # days: either side of the 3 days a /tmp venv must be old
CFG = "home = /usr/local/bin\ninclude-system-site-packages = false\nversion = 3.14.0\n"

P = "plugins/harness/"
ALPHA = '''#!/usr/bin/env python3
"""harness-alpha: the one bin tool, which reaches live_one."""
import sys

from harness_lib import core


def main():
    print(core.live_one())
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
HARNESS_FILES = {
    P + "hooks/hooks.json": '{"hooks": {}}\n',
    P + "lib/harness_lib/__init__.py": "",
    P + "lib/harness_lib/core.py": '"""Core helpers."""\n\n\ndef live_one():\n    return 1\n\n\n'
                                   'def dead_disk_one():\n    v0 = 0\n    return 2\n',
    P + "bin/harness-alpha": ALPHA,
    "docs/design.md": "# Harness design\n",
}

GH = '''#!{py}
import os, sys
os.execv({py!r}, [{py!r}, {fakegh!r}] + sys.argv[1:])
'''

LSOF = '''#!{py}
import os, sys
def listed(name):
    return [os.path.realpath(p) for p in os.environ.get(name, "").split(os.pathsep) if p]
busy, fail = listed("FAKELSOF_BUSY"), listed("FAKELSOF_FAIL")
args = sys.argv[1:]
asked = [args[i + 1] for i, a in enumerate(args[:-1]) if a in ("+D", "+d")]
asked += [a for a in args if os.path.isabs(a)]
asked = list(dict.fromkeys(os.path.realpath(a) for a in asked))
def within(path, folder):
    return path == folder or path.startswith(folder + os.sep)
if any(within(f, a) or within(a, f) for f in fail for a in asked):
    sys.stderr.write("lsof: WARNING: can't stat() apfs file system: Resource temporarily unavailable\\n")
    sys.exit(2)
held = [b for b in busy if any(within(b, a) for a in asked)]     # +D looks inside the folder, all the way down
if not held:
    sys.exit(1)
if "-t" in args:
    print("\\n".join(str(4000 + i) for i in range(len(held))))
elif any(a.startswith("-F") for a in args):
    for i, b in enumerate(held):
        print("p%d\\nn%s/bin/python3" % (4000 + i, b))
else:
    print("COMMAND   PID   USER   FD   TYPE DEVICE SIZE/OFF NODE NAME")
    for i, b in enumerate(held):
        print("python3 %d owner txt REG 1,18 52544 %d %s/bin/python3" % (4000 + i, 9000 + i, b))
'''

W = {}


def write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def payload(path, size=MIB):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"\x5a" * size)


def executable(path, text):
    write(path, text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def git(cwd, *args):
    p = subprocess.run([GIT, "-C", cwd, *args], capture_output=True, text=True, env=W["git_env"],
                       stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} in {cwd}: {p.stderr.strip()}")
    return p.stdout.strip()


def age(path, when):
    """The times of `path` and of everything under it set to `when` (a link's own, not its target's)."""
    for dirpath, dirnames, names in os.walk(path, topdown=False):
        for name in names + dirnames:
            os.utime(os.path.join(dirpath, name), (when, when), follow_symlinks=False)
    os.utime(path, (when, when))


def held(path):
    """The bytes the regular files under `path` hold, links not followed."""
    total = 0
    for dirpath, _, names in os.walk(path):
        for name in names:
            st = os.lstat(os.path.join(dirpath, name))
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def iso(when):
    return dt.datetime.fromtimestamp(when, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


UNITS = {"B": 0, "bytes": 0, "kB": 1, "KB": 1, "KiB": 1, "K": 1, "MB": 2, "MiB": 2, "M": 2, "GB": 3, "GiB": 3, "G": 3}
FIGURE = re.compile(r"(?<![\w.,])[-+]?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s?"
                    r"(bytes|KiB|MiB|GiB|kB|KB|MB|GB|B|K|M|G)(?!\w)")


def figures(line):
    """[(number, power)] of each size in `line`, its paths left out."""
    text = " ".join(t for t in line.split() if "/" not in t)
    return [(float(m.group(1).replace(",", "")), UNITS[m.group(2)]) for m in FIGURE.finditer(text)]


def near(figure, expected):
    value, power = figure
    return any(0.85 * expected <= value * base ** power <= 1.3 * expected for base in (1000, 1024))


def setUpModule():
    root = os.path.realpath(tempfile.mkdtemp(prefix="harness-deadcode-disk-"))
    W.update(root=root, fakebin=os.path.join(root, "fakebin"), template=os.path.join(root, "template"))
    py = sys.executable
    executable(os.path.join(W["fakebin"], "gh"), GH.format(py=py, fakegh=FAKEGH))
    executable(os.path.join(W["fakebin"], "lsof"), LSOF.format(py=py))
    W["git_env"] = dict({k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                        GIT_CONFIG_NOSYSTEM="1", HOME=root)
    origin, main = os.path.join(W["template"], "origin.git"), os.path.join(W["template"], "main")
    git(root, "init", "-q", "--bare", "-b", "main", origin)
    for key, value in (("gc.auto", "0"), ("maintenance.auto", "false"), ("receive.autogc", "false")):
        git(origin, "config", key, value)
    git(root, "init", "-q", "-b", "main", main)
    for key, value in (("gc.auto", "0"), ("maintenance.auto", "false"), ("user.name", "Fixture"),
                       ("user.email", "fixture@example.com")):
        git(main, "config", key, value)
    write(os.path.join(main, "README.md"), "hello\n")
    git(main, "add", "README.md")
    git(main, "commit", "-q", "-m", "Initial commit")
    git(main, "remote", "add", "origin", origin)
    git(main, "push", "-q", "origin", "main")
    with open(os.path.join(main, ".git", "info", "exclude"), "a", encoding="utf-8") as fh:
        fh.write(".claude/worktrees/\n")


def tearDownModule():
    shutil.rmtree(W.get("root", ""), ignore_errors=True)


class DiskCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.assertTrue(os.path.isfile(TOOL), f"{TOOL} does not exist")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.home = os.path.join(self.tmp, "home")
        self.jobs = os.path.join(self.home, ".claude", "jobs")
        self.disk_tmp = os.path.join(self.tmp, "private-tmp")
        for folder in (self.home, self.disk_tmp):
            os.makedirs(folder)
        self.outside = write(os.path.join(self.tmp, "outside", "python3.14"), "#!/bin/sh\n")   # a venv's link target
        self.scenario = os.path.join(self.tmp, "scenario.json")
        self.ghlog = os.path.join(self.tmp, "gh.log")
        self.busy, self.failing = [], []
        self.now = time.time()
        self.real_done = False
        self.n = 0
        self.gh({})

    # ---------------------------------------------------------------- the world
    def world(self, harness=False):
        """A main checkout with its own bare origin (main pushed); with `harness`, a Harness checkout holding one
        dead-code candidate (dead_disk_one)."""
        self.n += 1
        base = os.path.join(self.tmp, f"world{self.n}")
        main, origin = os.path.join(base, "main"), os.path.join(base, "origin.git")
        copy_repo(os.path.join(W["template"], "origin.git"), origin)
        copy_repo(os.path.join(W["template"], "main"), main)
        git(main, "remote", "set-url", "origin", origin)
        for rel, text in (HARNESS_FILES.items() if harness else ()):
            write(os.path.join(main, rel), text)
        return main

    def fill(self, path, kind):
        """A tmp/ entry of `kind`: venv (pyvenv.cfg, a link to the interpreter outside, 1 MiB of packages),
        venv-nocfg (the same without pyvenv.cfg), node_modules, pycache, pytest (1 MiB each), plain (a folder of
        source) or file."""
        if kind == "file":
            write(path, "notes\n")
            return
        if kind in ("venv", "venv-nocfg"):
            if kind == "venv":
                write(os.path.join(path, "pyvenv.cfg"), CFG)
            write(os.path.join(path, "bin", "activate"), "# activate\n")
            os.symlink(self.outside, os.path.join(path, "bin", "python"))
            payload(os.path.join(path, "lib", "python3.14", "site-packages", "pkg", "data.bin"))
        elif kind == "node_modules":
            write(os.path.join(path, "left-pad", "index.js"), "module.exports = 1;\n")
            payload(os.path.join(path, "left-pad", "dist.bin"))
        elif kind == "pycache":
            payload(os.path.join(path, "core.cpython-314.pyc"))
        elif kind == "pytest":
            write(os.path.join(path, "CACHEDIR.TAG"), "Signature: 8a477f597d28d172789f06886806bc55\n")
            payload(os.path.join(path, "v", "cache", "nodeids"))
        elif kind == "plain":
            write(os.path.join(path, "pkg", "mod.py"), "x = 1\n")
        else:
            raise ValueError(kind)

    def job(self, state, cwd, hours, entries=None):
        """~/.claude/jobs/<8 hex>/ of a background session in `state`, started in `cwd`, last changed `hours` ago, its
        tmp/ holding `entries` ({name: kind}, default a venv `py-env`); the job folder."""
        self.n += 1
        folder = os.path.join(self.jobs, f"{0xa0000000 + self.n:08x}")
        when = self.now - hours * HOUR
        write(os.path.join(folder, "state.json"), json.dumps({
            "state": state, "detail": "ended", "template": "bg", "intent": "/harness:work 7", "cwd": cwd,
            "sessionId": f"{0xa0000000 + self.n:08x}-0000-4000-8000-000000000000",
            "createdAt": iso(when - HOUR), "updatedAt": iso(when)}))
        write(os.path.join(folder, "timeline.jsonl"), json.dumps({"at": iso(when), "event": "end"}) + "\n")
        os.makedirs(os.path.join(folder, "tmp"))
        for name, kind in (entries or {"py-env": "venv"}).items():
            self.fill(os.path.join(folder, "tmp", name), kind)
        age(folder, when)
        return folder

    def tmp_entry(self, rel, kind, days):
        """An entry of the folder standing in for /private/tmp, `days` old; its path."""
        path = os.path.join(self.disk_tmp, rel)
        self.fill(path, kind)
        top = os.path.join(self.disk_tmp, rel.split("/")[0])
        age(top, self.now - days * DAY)
        return path

    def worktree(self, main, branch, commit=False, pushed=False, dirty=False):
        """A ticket worktree in <main>/.claude/worktrees/ on a new `branch` from origin/main: with `commit` one commit
        of its own, which `pushed` puts on a remote-tracking ref; `dirty` an uncommitted change. Its path."""
        path = os.path.join(main, ".claude", "worktrees", branch.replace("/", "-"))
        git(main, "worktree", "add", "-q", "-b", branch, path, "origin/main")
        if commit:
            write(os.path.join(path, "work.txt"), f"work on {branch}\n")
            git(path, "add", "work.txt")
            git(path, "commit", "-q", "-m", f"Work on {branch}")
            if pushed:
                git(path, "update-ref", f"refs/remotes/origin/{branch}", "HEAD")
        if dirty:
            write(os.path.join(path, "README.md"), "changed, never committed\n")
        return path

    def branches(self, main):
        return set(git(main, "branch", "--list", "--format=%(refname:short)").split())

    def gh(self, states, failing=()):
        """The fake gh: each ticket N of `states` in that state (OPEN or CLOSED), reading each of `failing` fails."""
        calls = [{"match": ["issue", "view", str(n)],
                  "stdout_json": {"number": n, "title": f"Ticket {n}", "state": state, "labels": [],
                                  "url": f"https://github.com/o/r/issues/{n}"}} for n, state in states.items()]
        calls += [{"match": ["issue", "view", str(n)], "exit": 1, "stderr": "HTTP 502: Bad gateway\n"} for n in failing]
        rest = fakegh.as_rest([dict(c) for c in calls])
        data = {"calls": calls + [{"match": ["repo", "view"], "stdout_json": {"nameWithOwner": "o/r"}}] + rest,
                "default": {"stdout": "[]"}}
        write(self.scenario, json.dumps(data))
        for path in (self.scenario + ".state.json",):
            if os.path.exists(path):
                os.remove(path)

    # ---------------------------------------------------------------- running it
    def env(self, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("HARNESS_", "FAKEGH_", "FAKELSOF_", "GIT_", "CLAUDE_"))}
        dirs = [W["fakebin"], os.path.dirname(GIT), os.path.dirname(sys.executable), "/usr/bin", "/bin"]
        env.update(HOME=self.home, PATH=os.pathsep.join(dict.fromkeys(dirs)), HARNESS_GH=os.path.join(W["fakebin"], "gh"),
                   HARNESS_LSOF=os.path.join(W["fakebin"], "lsof"), HARNESS_DISK_TMP=self.disk_tmp,
                   FAKEGH_SCENARIO=self.scenario, FAKEGH_LOG=self.ghlog, FAKELSOF_BUSY=os.pathsep.join(self.busy),
                   FAKELSOF_FAIL=os.pathsep.join(self.failing), GIT_CONFIG_NOSYSTEM="1")
        env.update(extra)
        return env

    def daily(self, repo, *args, code=0, **extra):
        """`harness-deadcode daily --repo <repo> <args>`; its result, `out` its stdout and stderr together."""
        argv = ("daily", "--repo", repo, *args)
        env = self.env(**extra)
        if not self.real_done:
            self.real_done = True
            p = subprocess.run([sys.executable, TOOL, *argv], capture_output=True, text=True, env=env, cwd=self.tmp,
                               stdin=subprocess.DEVNULL, timeout=170)
        else:
            p = run_in_process(TOOL, args=argv, env=env, cwd=self.tmp)
        p.out = f"{p.stdout}\n{p.stderr}"
        if code is not None:
            self.assertEqual(p.returncode, code, f"{argv}: exit {p.returncode}\nstdout: {p.stdout[-3000:]}\n"
                                                 f"stderr: {p.stderr[-3000:]}")
        return p

    # ---------------------------------------------------------------- reading the outcome
    def forms(self, path):
        out = [path]
        if path.startswith(self.home + os.sep):
            out.append("~" + path[len(self.home):])
        return out

    def names(self, text, *spellings):
        return any(s in text for path in spellings for s in self.forms(path))

    def assertListed(self, out, path, *also):
        """A line of `out` names `path` (or one of `also`, a worktree's branch) and holds a size."""
        for line in out.splitlines():
            if self.names(line, path, *also) and figures(line):
                return
        self.fail(f"no line names {path} with its size:\n{out}")

    def assertSummary(self, out, repo, expected):
        """A line names `repo` with two sizes, one of them about `expected` bytes (the du sum)."""
        for line in out.splitlines():
            found = figures(line)
            if self.names(line, repo) and len(found) >= 2 and any(near(f, expected) for f in found):
                return
        self.fail(f"no summary line naming {repo} with two sizes, one about {expected} bytes:\n{out}")

    def assertGone(self, *paths):
        for path in paths:
            self.assertFalse(os.path.lexists(path), f"{path} is still there")

    def assertKept(self, *paths):
        for path in paths:
            self.assertTrue(os.path.lexists(path), f"{path} was removed")

    def writes(self):
        entries = []
        if os.path.exists(self.ghlog):
            with open(self.ghlog, encoding="utf-8") as fh:
                entries = [json.loads(line)["argv"] for line in fh if line.strip()]
        return [a for a in entries if a[:2] in (["issue", "create"], ["issue", "edit"], ["pr", "create"])
                or (a[:1] == ["api"] and any(m in a for m in ("POST", "PATCH", "PUT")))]


# ====================================================================== ended jobs' scratch
class EndedJobs(DiskCase):
    def test_ended_jobs_regenerable_folders_go_and_everything_else_stays(self):
        main = self.world()
        everything = {"py-env": "venv", "node_modules": "node_modules", "__pycache__": "pycache",
                      ".pytest_cache": "pytest", "venv-backup": "venv", "venv-nocfg": "venv-nocfg", "work": "plain",
                      "notes.md": "file", "red.txt": "file"}
        done = self.job("done", main, OLD_JOB, everything)
        stopped = self.job("stopped", os.path.join(main, ".claude", "worktrees", "t-5-gone"), OLD_JOB)
        failed = self.job("failed", main, OLD_JOB, {".venv": "venv"})
        working = self.job("working", main, OLD_JOB, {"py-env": "venv", "node_modules": "node_modules"})
        other = self.job("done", main + "-other", OLD_JOB, {"py-env": "venv", "__pycache__": "pycache"})
        fresh = self.job("done", main, FRESH_JOB, {"py-env": "venv", "node_modules": "node_modules"})
        removed = [os.path.join(done, "tmp", n) for n in ("py-env", "node_modules", "__pycache__", ".pytest_cache")] \
            + [os.path.join(stopped, "tmp", "py-env"), os.path.join(failed, "tmp", ".venv")]
        kept = [os.path.join(done, "tmp", n) for n in ("venv-backup", "venv-nocfg", "work", "notes.md", "red.txt")] \
            + [os.path.join(working, "tmp", "py-env"), os.path.join(working, "tmp", "node_modules"),
               os.path.join(other, "tmp", "py-env"), os.path.join(other, "tmp", "__pycache__"),
               os.path.join(fresh, "tmp", "py-env"), os.path.join(fresh, "tmp", "node_modules"), self.outside]
        records = {}
        for folder in (done, stopped, failed):
            for name in ("state.json", "timeline.jsonl"):
                with open(os.path.join(folder, name), encoding="utf-8") as fh:
                    records[os.path.join(folder, name)] = fh.read()
        expected = sum(held(p) for p in removed)

        p = self.daily(main, "--disk-only")                     # a repository without plugins/harness/
        self.assertGone(*removed)
        self.assertKept(*kept)
        for path, text in records.items():                      # claude agents keeps its history
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), text, path)
        for path in removed:
            self.assertListed(p.out, path)
        self.assertSummary(p.out, main, expected)
        self.assertEqual(self.writes(), [])


# ====================================================================== old /tmp venvs
class TmpVenvs(DiskCase):
    def test_old_unused_tmp_venvs_go_newer_and_held_ones_stay(self):
        main = self.world()
        removed = [self.tmp_entry("venv314-a1b2c3", "venv", OLD_VENV), self.tmp_entry("uv-build-77", "venv", OLD_VENV)]
        busy = self.tmp_entry("venv314-busy", "venv", OLD_VENV)
        self.busy.append(busy)
        kept = [self.tmp_entry("venv314-new", "venv", NEW_VENV), busy,
                self.tmp_entry("old-plain", "venv-nocfg", OLD_VENV),            # no pyvenv.cfg: not a venv
                self.tmp_entry("outer/venv", "venv", OLD_VENV),                 # not top-level
                self.tmp_entry("old.log", "file", OLD_VENV), self.outside]
        expected = sum(held(p) for p in removed)

        p = self.daily(main, "--disk-only")
        self.assertGone(*removed)
        self.assertKept(*kept)
        for path in removed:
            self.assertListed(p.out, path)
        self.assertSummary(p.out, main, expected)

        with self.subTest("a doubt keeps it: lsof fails"):
            doubt = self.tmp_entry("venv314-doubt", "venv", OLD_VENV)
            self.failing.append(doubt)
            self.daily(main, "--disk-only")
            self.assertKept(doubt, *kept)


# ====================================================================== closed tickets' worktrees
class Worktrees(DiskCase):
    def test_closed_tickets_clean_worktrees_go_through_harness_work(self):
        main = self.world()
        pushed = self.worktree(main, "t/11-closed-pushed", commit=True, pushed=True)
        merged = self.worktree(main, "t/15-closed-merged")
        dirty = self.worktree(main, "t/12-closed-dirty", dirty=True)
        unpushed = self.worktree(main, "t/13-closed-unpushed", commit=True)
        open_ = self.worktree(main, "t/14-still-open")
        unknown = self.worktree(main, "t/16-unreadable")
        scratch = self.worktree(main, "scratch")
        self.gh({11: "CLOSED", 15: "CLOSED", 12: "CLOSED", 13: "CLOSED", 14: "OPEN"}, failing=[16])

        p = self.daily(main, "--disk-only")
        self.assertGone(pushed, merged)
        self.assertKept(dirty, unpushed, open_, unknown, scratch)
        branches = self.branches(main)
        self.assertFalse({"t/11-closed-pushed", "t/15-closed-merged"} & branches, branches)   # harness-work's remove
        self.assertLessEqual({"t/12-closed-dirty", "t/13-closed-unpushed", "t/14-still-open", "t/16-unreadable",
                              "scratch"}, branches)
        with open(os.path.join(dirty, "README.md"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "changed, never committed\n")                     # never --discard
        listed = git(main, "worktree", "list", "--porcelain")
        self.assertNotIn(pushed, listed)
        self.assertIn(unpushed, listed)
        for path, branch in ((pushed, "t/11-closed-pushed"), (merged, "t/15-closed-merged")):
            self.assertListed(p.out, path, branch)
        for path, branch in ((dirty, "t/12-closed-dirty"), (unpushed, "t/13-closed-unpushed")):
            self.assertTrue(self.names(p.out, path, branch), f"{branch} kept without a word:\n{p.out}")


# ====================================================================== --dry-run and --disk-only
class Modes(DiskCase):
    def test_dry_run_removes_nothing_and_lists_everything(self):
        main = self.world()
        job = os.path.join(self.job("stopped", main, OLD_JOB), "tmp", "py-env")
        venv = self.tmp_entry("venv314-dry", "venv", OLD_VENV)
        tree = self.worktree(main, "t/21-closed-dry")
        self.gh({21: "CLOSED"})

        p = self.daily(main, "--disk-only", "--dry-run")
        self.assertKept(job, venv, tree)
        self.assertIn("t/21-closed-dry", self.branches(main))
        self.assertListed(p.out, job)
        self.assertListed(p.out, venv)
        self.assertListed(p.out, tree, "t/21-closed-dry")

        self.daily(main, "--disk-only")                          # what the dry run listed, the run removes
        self.assertGone(job, venv, tree)

    def test_the_disk_step_runs_first_in_every_daily_and_alone_with_disk_only(self):
        main = self.world(harness=True)
        first = os.path.join(self.job("done", main, OLD_JOB), "tmp", "py-env")

        self.daily(main, "--dry-run")                            # a full daily's dry run removes nothing either
        self.assertKept(first)
        self.assertEqual(self.writes(), [])

        p = self.daily(main, code=None)                          # the dead-code step fails: no HARNESS_DEADCODE_EPIC
        self.assertNotEqual(p.returncode, 0, p.out)
        self.assertGone(first)                                   # ... after the disk step ran

        key = hashlib.sha1(os.path.realpath(main).encode("utf-8")).hexdigest()[:12]
        record = write(os.path.join(self.home, ".claude", "harness", "deadcode", key, "daily.json"),
                       json.dumps({"date": time.strftime("%Y-%m-%d"), "number": 90,
                                   "url": "https://github.com/o/r/issues/90"}))
        second = os.path.join(self.job("stopped", main, OLD_JOB), "tmp", "py-env")
        self.daily(main, HARNESS_DEADCODE_EPIC="439")            # a ticket filed today: no dead-code step
        self.assertGone(second)
        self.assertEqual(self.writes(), [])

        os.remove(record)
        third = os.path.join(self.job("failed", main, OLD_JOB), "tmp", "py-env")
        self.daily(main, "--disk-only", HARNESS_DEADCODE_EPIC="439")   # a candidate and an epic: still no ticket
        self.assertGone(third)
        self.assertEqual(self.writes(), [])


if __name__ == "__main__":
    unittest.main()
