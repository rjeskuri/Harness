"""Tests for harness-digest, driven by the fake gh (fakegh.py).

    python3 -m unittest discover -s plugins/harness/tests -v

The repositories are built once for the module: alpha has an `origin` on github.com (never contacted) and
ticket worktrees under .claude/worktrees/ (one stale, one old but with an open PR, one fresh) plus an old
worktree elsewhere; beta has no remote; gamma and delta have an origin and nothing waiting. Those with an origin have a
good golden page, because the digest says when it is missing (#964). Every test has its own temporary HOME with the
registry, budgets.json and run records. A `fakebin` first on PATH holds gh (a wrapper around fakegh.py) and recorders for terminal-notifier, osascript, claude and launchctl, and the tests of the
grouping (#872) and the check after it (#958) set HARNESS_CLAUDE to the scripted claude of claude_support.py, so
nothing here reads the real ~/.claude, shows a notification, starts a model, loads a LaunchAgent or needs the network.
The fake executables are written once: macOS checks a new executable on its first run, which costs time.

Left open of #958 (not pinned): whether a project is checked right after its own grouping or after all of them, where
a planned pattern stands among the three, the order of a pattern's marks, what the JSON has in place of a private
pattern's title and change, and how much of the limit a check uses up that was ended at its time limit.

Settled here for #964, where the ticket does not say: the documents are read at the main branch, as by `harness-golden
check --all-projects`; the newest finding is the one with the highest number; the block is there when GitHub cannot be
read, and it sends no notification; `--json` has no text of a private finding either; a findings file that cannot be
read costs its own block. Left open: the words and the order of the block's lines, its key in the JSON, whether planned
findings count among the five, and whether dead links and gone paths are one count or two.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import importlib.util
import io
import itertools
import json
import os
import plistlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from importlib.machinery import SourceFileLoader
from unittest import mock

import claude_support
import golden_support
import launchd_support
from gitrepo_support import run_in_process
from work_support import wait_for

sys.dont_write_bytecode = True      # importing the bin script must not leave a __pycache__ in bin/

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(os.path.dirname(HERE), "bin", "harness-digest")
FAKEGH = os.path.join(HERE, "fakegh.py")
GIT = shutil.which("git")
UTC = dt.timezone.utc
DAY = 86400
LABEL = "com.ryaneskuri.harness-digest"

RECORDER = """import json, os, sys
name, args = os.path.basename(sys.argv[1]), sys.argv[2:]
log = os.environ.get("LAUNCHCTL_LOG" if name == "launchctl" else "NOTIFY_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps([name] + args) + "\\n")
if name == "launchctl" and args and args[0] in os.environ.get("LAUNCHCTL_FAIL", "").split(","):
    sys.stderr.write(args[0] + " failed: 5: Input/output error\\n")
    sys.exit(5)
"""

# A gh that fails a project's own-pull-requests call (one per reading of the project) as often as the number in
# $BLIND/<project> says, then answers through fakegh; $BLIND/asked gets the project's name for each reading.
FLAKY_GH = """#!/bin/sh
for last; do :; done
name=${{last##*/}}
case " $* " in *" @me "*)
    echo "$name" >> "$BLIND/asked"
    left=$(cat "$BLIND/$name" 2>/dev/null || echo 0)
    if [ "$left" -gt 0 ]; then
        echo $((left - 1)) > "$BLIND/$name"
        echo "error connecting to api.github.com" >&2
        exit 1
    fi;;
esac
exec "{py}" "{fakegh}" "$@"
"""
PAGE = "# Golden\n\nAll of this is true now.\n"     # an entry page with nothing to say about it
ALWAYS = 99                 # more failures than any digest has tries

# What happens while the scripted claude works on a grouping (#872). WATCH notes what the digest had written and sent
# when Claude got the lines, and when Claude was done with them. HANG hangs the first time only; it ends by itself after
# 20 seconds, so a test that finds it gone sooner knows that it was stopped.
WATCH = """import json, os, sys, time
digest, sent, out = sys.argv[1:]
def note(*row):
    with open(out, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\\n")
def read(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()
note("start", read(digest), read(sent))
time.sleep(0.3)
note("end")
"""
HANG = """import os, sys, time
if not os.path.exists(sys.argv[1]):
    open(sys.argv[1], "w").close()
    time.sleep(20)
"""


def write(path, text, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def executable(path, text):
    write(path, text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def load_tool():
    loader = SourceFileLoader("harness_digest", TOOL)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("harness_digest", loader))
    loader.exec_module(module)
    return module


def z(seconds_ago):
    """An ISO-8601 UTC time `seconds_ago` before now, as GitHub prints it."""
    return dt.datetime.fromtimestamp(time.time() - seconds_ago, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def key(path):
    return hashlib.sha1(os.path.realpath(path).encode("utf-8")).hexdigest()[:12]


def base_env(home):
    """A clean environment: the fake HOME, fakebin first on PATH, no harness or git variables from outside."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HARNESS_", "FAKEGH_", "GIT_", "CLAUDE_", "LAUNCHCTL_", "NOTIFY_"))}
    env.update(HOME=home, PATH=os.pathsep.join([W["fakebin"], "/usr/bin", "/bin"]),
               HARNESS_GH=os.path.join(W["fakebin"], "gh"), GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@localhost",
               GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@localhost")
    if GIT and os.path.dirname(GIT) not in ("/usr/bin", "/bin"):
        env["PATH"] = os.pathsep.join([W["fakebin"], os.path.dirname(GIT), "/usr/bin", "/bin"])
    return env


W = {}


def git(repo, *args, when=None):
    env = base_env(W["githome"])
    if when is not None:
        stamp = dt.datetime.fromtimestamp(when, UTC).strftime("%Y-%m-%dT%H:%M:%S+0000")
        env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
    return subprocess.run([GIT, "-C", repo, "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false"]
                          + list(args), env=env, capture_output=True, text=True, check=True)


def commit(repo, name, message, when=None):
    write(os.path.join(repo, name), message + "\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, when=when)


def worktree(repo, path, branch, when):
    git(repo, "worktree", "add", "-q", "-b", branch, path)
    commit(path, f"{branch.replace('/', '-')}.txt", f"Work on {branch}", when=when)


def setUpModule():
    if not GIT:
        raise unittest.SkipTest("git is not installed")
    root = os.path.realpath(tempfile.mkdtemp(prefix="harness-digest-"))
    W.update(root=root, fakebin=os.path.join(root, "fakebin"), slowbin=os.path.join(root, "slowbin"),
             latebin=os.path.join(root, "latebin"), flakybin=os.path.join(root, "flakybin"),
             githome=os.path.join(root, "githome"))
    try:
        os.makedirs(W["githome"])
        W["native"] = os.path.join(root, "native")
        os.makedirs(W["native"])
        W["claude"] = claude_support.install(W["native"])
        claude_support.provide(W["native"], [])
        subprocess.run([W["claude"], "--version"], capture_output=True, check=True)      # its slow first run, see above
        py = sys.executable
        recorder = write(os.path.join(root, "recorder.py"), RECORDER)
        executable(os.path.join(W["fakebin"], "gh"), f'#!/bin/sh\nexec "{py}" "{FAKEGH}" "$@"\n')
        for name in ("terminal-notifier", "osascript", "claude", "launchctl"):
            executable(os.path.join(W["fakebin"], name), f'#!/bin/sh\nexec "{py}" "{recorder}" "$0" "$@"\n')
        executable(os.path.join(W["slowbin"], "gh"), "#!/bin/sh\nexec sleep 30\n")
        executable(os.path.join(W["latebin"], "gh"), '#!/bin/sh\ncase " $* " in *" graphql "*) exec sleep 30;; esac\n'
                                                     f'sleep 1\nexec "{py}" "{FAKEGH}" "$@"\n')
        executable(os.path.join(W["flakybin"], "gh"), FLAKY_GH.format(py=py, fakegh=FAKEGH))

        now = time.time()
        W["alpha"] = alpha = os.path.join(root, "alpha")
        os.makedirs(alpha)
        git(alpha, "init", "-q")
        write(os.path.join(alpha, ".git", "info", "exclude"), ".claude/worktrees/\n")
        write(os.path.join(alpha, golden_support.ENTRY), PAGE)
        commit(alpha, "README.md", "Initial commit")
        git(alpha, "remote", "add", "origin", "https://github.com/o/alpha.git")
        trees = os.path.join(alpha, ".claude", "worktrees")
        worktree(alpha, os.path.join(trees, "t-3-old"), "t/3-old", now - 10 * DAY)       # stale
        worktree(alpha, os.path.join(trees, "t-4-pr"), "t/4-pr", now - 10 * DAY)         # old, but has an open PR
        worktree(alpha, os.path.join(trees, "t-5-fresh"), "t/5-fresh", now - 3600)       # recent
        worktree(alpha, os.path.join(root, "alpha-side"), "side", now - 30 * DAY)        # not a ticket worktree

        W["beta"] = beta = os.path.join(root, "beta")                                    # no remote
        os.makedirs(beta)
        git(beta, "init", "-q")
        commit(beta, "README.md", "Initial commit")

        for name in ("gamma", "delta"):                                                  # origin, nothing waiting
            W[name] = path = os.path.join(root, name)
            os.makedirs(path)
            git(path, "init", "-q")
            write(os.path.join(path, golden_support.ENTRY), PAGE)
            commit(path, "README.md", "Initial commit")
            git(path, "remote", "add", "origin", f"git@github.com:o/{name}.git")
        W["gone"] = os.path.join(root, "gone")                                           # registered, no such folder
    except BaseException:
        shutil.rmtree(root, True)
        raise


def tearDownModule():
    shutil.rmtree(W.get("root", ""), True)


def alpha_scenario():
    url = "https://github.com/o/alpha"
    return {"calls": [
        {"contains": ["pr", "list", "@me", "o/alpha"], "stdout_json": [
            {"number": 7, "title": "Add the parser", "isDraft": False, "createdAt": z(2 * DAY + 60),
             "url": f"{url}/pull/7", "headRefName": "t/4-pr"},
            {"number": 8, "title": "Half done", "isDraft": True, "createdAt": z(DAY),
             "url": f"{url}/pull/8", "headRefName": "t/9-half"}]},
        {"contains": ["issue", "list", "status:needs-input", "o/alpha"], "stdout_json": [
            {"number": 12, "title": "Pick a name", "url": f"{url}/issues/12", "comments": [
                {"author": {"login": "ryan"}, "createdAt": z(3 * DAY),
                 "body": "**Needs your input**\n\nAn older question?"},
                {"author": {"login": "ryan"}, "createdAt": z(DAY),
                 "body": "**Needs your input**\n\nWhich name should the export use?\n\n```\nevidence\n```\n\n"
                         "Reply in a comment; /harness:work 12 picks it up."},
                {"author": {"login": "someone"}, "createdAt": z(3600), "body": "Still thinking."}]},
            {"number": 13, "title": "Asked elsewhere", "url": f"{url}/issues/13", "comments": []}]},
        {"contains": ["issue", "list", "status:in-progress", "o/alpha"], "stdout_json": [
            {"number": 5, "title": "Old work", "createdAt": z(5 * DAY + 60), "url": f"{url}/issues/5"},
            {"number": 4, "title": "Has a PR", "createdAt": z(6 * DAY), "url": f"{url}/issues/4"},
            {"number": 6, "title": "New work", "createdAt": z(DAY), "url": f"{url}/issues/6"}]},
        {"contains": ["pr", "list", "headRefName", "o/alpha"], "stdout_json": [
            {"headRefName": "t/4-pr"}, {"headRefName": "t/50-other"}, {"headRefName": "t/9-half"}]},
    ], "default": {"stdout": "[]"}}


ALPHA_LINES = [
    "## alpha",
    "",
    "### PRs awaiting review",
    "- #7 Add the parser (opened 2d ago) <https://github.com/o/alpha/pull/7>",
    "",
    "### Needs input",
    "- #12 Pick a name: Which name should the export use? <https://github.com/o/alpha/issues/12>",
    "- #13 Asked elsewhere <https://github.com/o/alpha/issues/13>",
    "",
    "### In progress over 3 days without a PR",
    "- #5 Old work (opened 5d ago) <https://github.com/o/alpha/issues/5>",
    "",
    "### Stale worktrees",
    "- t/3-old at .claude/worktrees/t-3-old (last commit 10d ago, no open PR)",
    "",
]


# Parked tickets (#851): number -> (days since status:blocked was added, days since the ticket was opened). The two
# orders differ, so sorting by number, by gh's order or by the ticket's own age is not "longest parked first".
ALPHA_PARKED = {27: (8, 25), 26: (2, 45), 25: (6, 30), 24: (12, 13), 23: (1, 60), 22: (9, 20), 21: (3, 50)}
GAMMA_PARKED = {35: (2, 3), 34: (5, 90), 33: (None, 10), 32: (15, 16), 31: (20, 21)}    # #33: no blocked event


def labeled(name, seconds_ago):
    return {"createdAt": z(seconds_ago), "label": {"name": name}}


def parked_issue(slug, number, parked_days, opened_days):
    """A status:blocked issue as the parked query's --jq prints it. Its labeled events come oldest first, as GitHub
    lists them, with another label added after status:blocked. parked_days None: no status:blocked event is there."""
    events = [labeled("task", opened_days * DAY + 30), labeled("size:S", 3600)]
    if parked_days is not None:
        events.insert(1, labeled("status:blocked", parked_days * DAY + 60))
    return {"number": number, "title": f"Stuck {number}", "url": f"https://github.com/o/{slug}/issues/{number}",
            "createdAt": z(opened_days * DAY + 60), "timelineItems": {"nodes": events}}


def blocked_call(slug, issues=(), **answer):
    """The answer to the parked query for o/<slug>: the list `issues`, or `answer` (stdout, stderr, exit)."""
    return dict({"contains": ["api", "graphql", "owner=o", f"name={slug}"]},
                **(answer or {"stdout_json": list(issues)}))


# The query as ruled on #851; only its spacing is free.
PARKED_QUERY = """
query($owner:String!,$name:String!){repository(owner:$owner,name:$name){
  issues(first:100,states:OPEN,labels:["status:blocked"]){nodes{number title url createdAt
    timelineItems(last:20,itemTypes:[LABELED_EVENT]){nodes{... on LabeledEvent{createdAt label{name}}}}}}}}
"""

# Ways for the parked call alone to give no list: (name, its answer, what the reason says).
NO_PARKED_LIST = [
    ("fails", {"stderr": "HTTP 502: Bad Gateway\nmore detail", "exit": 1}, "HTTP 502: Bad Gateway"),
    ("prints no JSON", {"stdout": "<html>oops</html>"}, "JSON"),
    ("prints null", {"stdout": "null\n"}, "JSON"),
    ("prints nothing", {"stdout": ""}, "JSON"),
    ("prints an object", {"stdout_json": {"message": "Something went wrong"}}, "JSON"),
]


def section(text, project):
    """The lines under `## <project>`."""
    return text.split(f"## {project}\n", 1)[1].split("\n## ", 1)[0].splitlines()


def block(text, project, title):
    """The lines of one `### <title>` block of a project; none without the block."""
    lines = section(text, project)
    if f"### {title}" not in lines:
        return []
    start = lines.index(f"### {title}") + 1
    return lines[start:lines.index("", start)] if "" in lines[start:] else lines[start:]


# Bug patterns (#870): the texts of a project's bugs.md. `@5@` stands for the day five days ago, see `dated`.
BUG_IDS = itertools.count(0x1a2b3c01)
STEP, INPUT, DATES = ("A scheduled step stops and nobody is told", "Missing input counts as a pass",
                      "A date is compared as text")
REPORT, FAIL, COMPARE = ("Every scheduled job reports its own failure.", "A check that cannot read its input fails.",
                         "Dates are compared as dates.")
PATTERN_LINE = re.compile(r"- (\d+) times: (.*) \(pattern (\d+)((?:, [^(),]+)*)\)(?:\. Change: (.*))?")
COMMAND_LINE = re.compile(r"\s+- .*`/harness:plan fix bug pattern (\d+)`.*")  # indented: below its pattern
TYPED = "- Typed by hand, so it has no id and no date yet."
BROKEN = "- A bug with marks nobody knows. [1a2b3c00 @5@ sometimes]"
NOTHING_TO_SAY = {"top": [], "more": 0, "overdue": None}


def dated(text, today):
    return re.sub(r"@(\d+)@", lambda m: (today - dt.timedelta(days=int(m[1]))).isoformat(), text)


def utc_day():
    return dt.datetime.now(UTC).date()


def other_day_zone():
    """A TZ in which the local date is not the UTC day: twelve hours behind before noon UTC, ahead after it."""
    return "AAA+12" if dt.datetime.now(UTC).hour < 12 else "AAA-12"


def bugs(count, ago=8, marks=""):
    """`count` bug lines noted `ago` days ago."""
    return [f"- A job fails unseen. [{next(BUG_IDS):08x} @{ago}@ #101{marks} at bin/nightly:12]" for _ in range(count)]


def pattern(number, title, change, lines, *keys):
    return "\n".join([f"## {number}. {title}", "", f"Change: {change}", *keys, "", *lines, ""])


def plan(number):
    """The line under a pattern that is a proposal."""
    return f"  - plan one fix with `/harness:plan fix bug pattern {number}`"


def said(line):
    """What a line of the block says, without what is left open: the order of a pattern's marks, and the words around
    the command. Any other line is itself."""
    shown, command = PATTERN_LINE.fullmatch(line), COMMAND_LINE.fullmatch(line)
    if shown:
        count, title, number, marks, change = shown.groups()
        return number, count, title, sorted(marks.split(", ")[1:]), change
    return ("command", command[1]) if command else line


def bugs_md(*patterns, grouped=2, failed=None, still_open=()):
    """A bugs.md last grouped `grouped` days ago (None: never), its last run failed for the reason `failed`."""
    head = [] if grouped is None else [f"Grouped: @{grouped}@T08:31:04Z, open 5b1e77a0"]
    head += [] if failed is None else [f"Failed: @0@T00:00:00Z {failed}"]
    return "\n".join(["# Bugs", "", "One line per bug.", "", *head, "", *patterns, "## Not grouped", "", *still_open, ""])


# A bugs.md that was never grouped, with three lines of one kind from two tickets, enough for a new pattern (#872).
TO_GROUP_IDS = ("4d5e6f01", "4d5e6f02", "4d5e6f03")
TO_GROUP_LINES = [f"- A missing report counts as a pass, case {n}. [{id_} @1@ #{101 + n % 2} at bin/gate:{n + 1}]"
                  for n, id_ in enumerate(TO_GROUP_IDS)]
TO_GROUP = bugs_md(grouped=None, still_open=TO_GROUP_LINES)
SHORT = 2                   # seconds a grouping gets in the test of a hanging one, counted from when it hangs

# The check after it (#958). Every repository's README.md holds the text README, and only the prompt of a check has a
# project's files. CHECKED is Claude's answer to one.
README = "Initial commit"
CHECKED_CHANGE = "One reader opens every input and fails loudly."
CHECKED = {"verdict": "real", "change": CHECKED_CHANGE, "places": [{"at": "README.md:1", "why": "It reads nothing."}],
           "tickets": []}
FIVE = 5                    # seconds for one project's check in the test of a hanging one; one takes about 0.5
# What the log says of a project's grouping or check, after its name.
NOT_DUE, NO_CLAUDE = r"(?i)\bnot.due\b", r"\bfailed: .*Claude Code executable not found"
NOTHING, CHECKED_ONE = r"\bnothing to check\b", r"\bchecked 1\b"
OVER_LIMIT = r"(?i)\bchecked 0\b.*(\blimit\b|\bsix\b|\b6\b)"


def to_check(*titles):
    """A bugs.md with these patterns, none of them checked yet, whose next grouping is not due."""
    return bugs_md(*(pattern(n, title, REPORT, bugs(4, 2)) for n, title in enumerate(titles, 1)), grouped=1)


# Golden documents and findings (#964), in the shape of findings.json that docs/design.md (State) gives.
FIX_FINDING = re.compile(r"`/harness:plan fix finding (\d+)`")
MISSING = r"(?i)\bmissing\b|\bno docs/golden\.md\b"


def a_finding(number, title=None, private=False, state="open"):
    """A finding with three places of its own."""
    return {"number": number, "kind": "contradiction", "title": title or f"Part {number} is told twice",
            "change": f"Tell part {number} once.", "private": private, "sha": "a" * 40, "state": state,
            "why": None if state == "open" else "It was put right.",
            "proof": [{"at": f"src/part{number}.py:{line}", "quote": f"part {number} here"} for line in (11, 22, 33)]}


def last_run(outcome, reason=None):
    return {"at": "2027-01-01T05:30:00Z", "outcome": outcome, "reason": reason}


def findings_told(lines, findings):
    """[(number, its text)] of those of the `findings` whose title is in the block, in its order; the text goes from
    the line with the title up to the next title."""
    told = []
    for line in lines:
        number = next((found["number"] for found in findings if found["title"] in line), None)
        if number is not None:
            told.append((number, line))
        elif told:
            told[-1] = told[-1][0], f"{told[-1][1]}\n{line}"
    return told


class Digest(unittest.TestCase):

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="test-", dir=W["root"]))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.state = os.path.join(self.home, ".claude", "harness")
        self.scenario = os.path.join(self.tmp, "scenario.json")
        self.ghlog, self.notifylog = os.path.join(self.tmp, "gh.log"), os.path.join(self.tmp, "notify.log")
        self.launchlog = os.path.join(self.tmp, "launchctl.log")
        self.started = False                                             # whether bug_digest has run the tool

    # ------------------------------------------------------------ helpers
    def registry(self, *names):
        write(os.path.join(self.state, "projects.json"), json.dumps(
            {"version": 1, "projects": [{"path": W[n], "name": n, "billable": False, "client": "", "notes": ""}
                                        for n in names]}))

    def world(self):
        """alpha and beta registered, alpha's scenario, an exhausted budget and a set of run records."""
        self.registry("alpha", "beta")
        self.gh(alpha_scenario())
        self.until = z(-DAY)
        write(os.path.join(self.state, "budgets.json"), json.dumps({
            "api": {"exhausted_until": self.until, "reason": "credit balance too low"},
            "cloud": {"exhausted_until": None, "reason": ""},
            "old": {"exhausted_until": z(3600), "reason": "expired already"}}))
        k = key(W["alpha"])
        runs = {
            f"{k}-12-1.json": {"ticket": 12, "repo": W["alpha"], "venue": "headless", "outcome": "billing", "exit": 1,
                               "started_at": z(3 * 3600), "ended_at": z(2 * 3600), "log": "/logs/12.log"},
            f"{k}-9-1.json": {"ticket": 9, "venue": "bg", "outcome": "error", "exit": 2,          # no repo: by key
                              "started_at": z(6 * 3600), "ended_at": z(5 * 3600), "log": "/logs/9.log"},
            "0123456789ab-3-1.json": {"ticket": 3, "repo": "/somewhere/else/proj", "venue": "headless",
                                      "outcome": "auth", "exit": 1, "ended_at": z(30 * 60)},
            f"{k}-11-1.json": {"ticket": 11, "repo": W["alpha"], "venue": "headless", "outcome": "ok", "exit": 0,
                               "ended_at": z(3600)},
            f"{k}-8-1.json": {"ticket": 8, "repo": W["alpha"], "venue": "headless", "outcome": "error", "exit": 1,
                              "ended_at": z(3 * DAY)},
            f"{k}-14-1.json": {"ticket": 14, "repo": W["alpha"], "venue": "headless", "pid": os.getpid(),
                               "started_at": z(600), "ended_at": None, "exit": None, "outcome": None},
        }
        for name, record in runs.items():
            write(os.path.join(self.state, "runs", name), json.dumps(dict(record, id=name[:-5])))

    def gh(self, scenario):
        write(self.scenario, json.dumps(scenario))

    def env(self, **extra):
        env = base_env(self.home)
        env.update(FAKEGH_SCENARIO=self.scenario, FAKEGH_LOG=self.ghlog, NOTIFY_LOG=self.notifylog,
                   LAUNCHCTL_LOG=self.launchlog, HARNESS_LAUNCHCTL=os.path.join(W["fakebin"], "launchctl"),
                   HARNESS_DIGEST_WAITS="0,0,0")           # the digest's waits before it reads again (#854)
        env.update(extra)
        return env

    def run_tool(self, *args, **extra):
        return subprocess.run([sys.executable, TOOL] + list(args), cwd=self.tmp, env=self.env(**extra),
                              capture_output=True, text=True, timeout=60)

    def run_here(self, *args, **extra):
        """run_tool in this process: a table's further rows."""
        return run_in_process(TOOL, args, cwd=self.tmp, env=self.env(**extra))

    def lines(self, path):
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def assertOneLineError(self, p, *needles):
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        for needle in needles:
            self.assertIn(needle, p.stderr)

    def assertParkedQuery(self, argv, owner, name):
        """argv is `gh api graphql` with the ruled query and --jq, asking for owner/name."""
        self.assertEqual(argv[:2], ["api", "graphql"], argv)
        fields = dict(value.split("=", 1) for flag, value in zip(argv, argv[1:])
                      if flag in ("-f", "-F", "--raw-field", "--field"))
        self.assertEqual((fields.get("owner"), fields.get("name")), (owner, name), argv)
        self.assertEqual("".join(fields.get("query", "").split()), "".join(PARKED_QUERY.split()))
        self.assertIn("--jq", argv)
        self.assertEqual(argv[argv.index("--jq") + 1], ".data.repository.issues.nodes")

    def assertFourListsAndTheParkedQuery(self, name):
        calls = [c["argv"] for c in self.lines(self.ghlog)]
        self.assertEqual(len(calls), 5, calls)
        lists = [c for c in calls if c[0] != "api"]
        self.assertEqual(len(lists), 4, calls)
        self.assertTrue(all(c[-2:] == ["-R", f"o/{name}"] for c in lists), calls)
        (parked,) = [c for c in calls if c[0] == "api"]
        self.assertParkedQuery(parked, "o", name)
        return calls

    # ------------------------------------------------------------ the digest
    def test_markdown_file_and_notification(self):
        self.world()
        p = self.run_tool()
        self.assertEqual(p.returncode, 0, p.stderr)
        today = dt.date.today().isoformat()
        with open(os.path.join(self.state, "digest", f"{today}.md"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), p.stdout)                       # printed what it wrote
        self.assertEqual(p.stdout.splitlines(), [f"# Harness digest, {today}", ""] + ALPHA_LINES + [
            "## Budgets",
            f"- api exhausted until {self.until} (credit balance too low)",
            "",
            "## Runs",
            "- proj #3 headless: auth (exit 1), ended 30m ago",
            "- alpha #12 headless: billing (exit 1), ended 2h ago; log /logs/12.log",
            "- alpha #9 bg: error (exit 2), ended 5h ago; log /logs/9.log"])
        self.assertNotIn("beta", p.stdout)                               # no origin: not read, not shown
        self.assertEqual(self.lines(self.notifylog), [[
            "terminal-notifier", "-title", "Harness", "-message", "Harness digest: 1 PRs to review, 2 need input, 2 stale",
            "-group", "harness-digest", "-activate", "com.microsoft.VSCode", "-sound", "Glass"]])
        calls = self.assertFourListsAndTheParkedQuery("alpha")           # alpha only
        self.assertIn(["pr", "list", "--author", "@me", "--state", "open", "--json",
                       "number,title,isDraft,createdAt,url,headRefName", "--limit", "100", "-R", "o/alpha"], calls)

    def test_failed_runs_since_the_previous_digest(self):
        self.world()
        write(os.path.join(self.state, "digest", "2026-01-01.md"), "old\n", mtime=time.time() - 3 * 3600)
        write(os.path.join(self.state, "digest", "notes.md"), "not a digest\n", mtime=time.time() - 60)
        p = self.run_tool()
        self.assertEqual(p.returncode, 0, p.stderr)
        runs = p.stdout.split("## Runs\n", 1)[1].splitlines()
        self.assertEqual(runs, ["- proj #3 headless: auth (exit 1), ended 30m ago",
                                "- alpha #12 headless: billing (exit 1), ended 2h ago; log /logs/12.log"])

    def test_a_same_day_rerun_keeps_the_window_back_to_the_previous_days_digest(self):
        # Yesterday's digest was written 6h ago; today's already exists (written a minute ago) and the tool is then
        # run twice more. Today's file is the one each run rewrites, so it never moves the window: every run lists
        # #3 (30m), #12 (2h) and #9 (5h), which ended after yesterday's digest but before today's first run. #19
        # (7h) ended before yesterday's digest, so that digest bounds the window: without it the default window
        # (a day) would list #19 too; #8 (3d) and #11 (ok) are never listed.
        self.world()
        k = key(W["alpha"])
        write(os.path.join(self.state, "runs", f"{k}-19-1.json"), json.dumps(
            {"id": f"{k}-19-1", "ticket": 19, "repo": W["alpha"], "venue": "headless", "outcome": "error", "exit": 1,
             "ended_at": z(7 * 3600)}))
        now = time.time()
        today = dt.date.today()
        folder = os.path.join(self.state, "digest")
        write(os.path.join(folder, f"{today - dt.timedelta(days=1)}.md"), "yesterday\n", mtime=now - 6 * 3600)
        write(os.path.join(folder, f"{today - dt.timedelta(days=4)}.md"), "older\n", mtime=now - 4 * DAY)
        write(os.path.join(folder, f"{today}.md"), "today, first run\n", mtime=now - 60)
        expected = ["proj #3", "alpha #12", "alpha #9"]
        for attempt in ("first rerun", "second rerun"):
            with self.subTest(attempt):
                p = self.run_tool()
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("## Runs\n", p.stdout)
                runs = p.stdout.split("## Runs\n", 1)[1].splitlines()
                tickets = [m.group(1) for line in runs for m in [re.match(r"- (\w+ #\d+) ", line)] if m]
                self.assertEqual(tickets, expected, runs)
        data = json.loads(self.run_tool("--json").stdout)
        self.assertEqual([(r["project"], r["ticket"]) for r in data["runs"]], [("proj", 3), ("alpha", 12), ("alpha", 9)])

        # Without yesterday's digest (only today's and the 4-day-old one), the window reaches back to that older
        # digest, so #19 (7h) and #8 (3d) join the list: yesterday's digest was what excluded them, and today's
        # still does not count.
        os.unlink(os.path.join(folder, f"{today - dt.timedelta(days=1)}.md"))
        data = json.loads(self.run_tool("--json").stdout)
        self.assertEqual([(r["project"], r["ticket"]) for r in data["runs"]],
                         [("proj", 3), ("alpha", 12), ("alpha", 9), ("alpha", 19), ("alpha", 8)])

    def test_runs_that_ended_early_are_listed_with_the_failed_ones(self):
        # `early` (harness-work runs --sweep: an ok run that left its ticket in progress with no PR) is listed with
        # billing, auth and error, newest first, within the same window. #15 is #11 (ok, not listed) but for its
        # outcome; #16 ended early before the window; #17 belongs to another repository, as #3 does.
        self.world()
        k = key(W["alpha"])
        early = {
            f"{k}-15-1.json": {"ticket": 15, "repo": W["alpha"], "venue": "headless", "outcome": "early", "exit": None,
                               "started_at": z(3 * 3600), "ended_at": z(90 * 60), "log": "/logs/15.log"},
            f"{k}-16-1.json": {"ticket": 16, "repo": W["alpha"], "venue": "headless", "outcome": "early", "exit": None,
                               "ended_at": z(3 * DAY), "log": "/logs/16.log"},
            "0123456789ab-17-1.json": {"ticket": 17, "repo": "/somewhere/else/proj", "venue": "headless",
                                       "outcome": "early", "exit": None, "ended_at": z(10 * 60)},
            f"{k}-18-1.json": {"ticket": 18, "repo": W["alpha"], "venue": "bg", "outcome": "early", "exit": None,
                               "ended_at": z(4 * 3600)},
        }
        for name, record in early.items():
            write(os.path.join(self.state, "runs", name), json.dumps(dict(record, id=name[:-5])))
        p = self.run_tool()
        self.assertEqual(p.returncode, 0, p.stderr)
        runs = p.stdout.split("## Runs\n", 1)[1].splitlines()
        tickets = [m.group(1) for line in runs for m in [re.match(r"- (\w+ #\d+) ", line)] if m]
        self.assertEqual(tickets, ["proj #17", "proj #3", "alpha #15", "alpha #12", "alpha #18", "alpha #9"], runs)
        by = dict(zip(tickets, runs))
        for name in ("proj #17", "alpha #15", "alpha #18"):
            with self.subTest(run=name):
                self.assertIn("early", by[name])
                self.assertNotRegex(by[name], r"\b(?:billing|auth|error)\b")
        self.assertIn("/logs/15.log", by["alpha #15"])
        self.assertIn("1h ago", by["alpha #15"])
        self.assertIn(" bg", by["alpha #18"])
        self.assertEqual(by["alpha #12"], "- alpha #12 headless: billing (exit 1), ended 2h ago; log /logs/12.log")

        data = json.loads(self.run_tool("--json").stdout)
        self.assertEqual([(r["project"], r["ticket"], r["outcome"]) for r in data["runs"]],
                         [("proj", 17, "early"), ("proj", 3, "auth"), ("alpha", 15, "early"), ("alpha", 12, "billing"),
                          ("alpha", 18, "early"), ("alpha", 9, "error")])

    def test_json(self):
        self.world()
        p = self.run_tool("--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(data["counts"], {"prs": 1, "needs_input": 2, "stale": 2, "parked": 0})
        self.assertTrue(data["notified"])
        self.assertTrue(os.path.isfile(data["file"]))
        self.assertEqual(data["date"], dt.date.today().isoformat())
        self.assertEqual(data["skipped"], [{"name": "beta", "path": W["beta"], "why": "no origin remote"}])
        (alpha,) = data["projects"]
        self.assertEqual((alpha["name"], alpha["repo"], alpha["error"]), ("alpha", "o/alpha", None))
        self.assertEqual([(x["number"], x["age"], x["branch"]) for x in alpha["prs"]], [(7, "2d ago", "t/4-pr")])
        self.assertEqual([(x["number"], x["question"]) for x in alpha["needs_input"]],
                         [(12, "Which name should the export use?"), (13, None)])
        self.assertEqual([x["number"] for x in alpha["in_progress"]], [5])
        (stale,) = alpha["stale_worktrees"]
        self.assertEqual((stale["branch"], stale["relative"], stale["last_commit"]["age"]),
                         ("t/3-old", os.path.join(".claude", "worktrees", "t-3-old"), "10d ago"))
        self.assertEqual(data["budgets"], [{"name": "api", "until": self.until, "reason": "credit balance too low"}])
        self.assertEqual([(r["project"], r["ticket"], r["outcome"], r["age"]) for r in data["runs"]],
                         [("proj", 3, "auth", "30m ago"), ("alpha", 12, "billing", "2h ago"),
                          ("alpha", 9, "error", "5h ago")])

    def test_nothing_waiting_is_silent(self):
        self.registry("beta", "gamma")
        self.gh({"calls": [], "default": {"stdout": "[]"}})
        p = self.run_tool()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, f"# Harness digest, {dt.date.today().isoformat()}\n\nNothing waiting on you.\n")
        self.assertEqual(self.lines(self.notifylog), [])                 # no notification at all
        self.assertFourListsAndTheParkedQuery("gamma")

    def test_no_projects_registered(self):
        p = self.run_tool()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("No projects registered", p.stdout)
        self.assertIn("Nothing waiting on you.", p.stdout)

    def test_a_project_that_cannot_be_read_gets_one_line(self):
        self.registry("alpha", "gamma")
        self.gh({"calls": [{"contains": ["o/alpha"], "stderr": "HTTP 502: Bad Gateway\nmore detail", "exit": 1}],
                 "default": {"stdout": "[]"}})
        p = self.run_tool()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.splitlines()[2:], ["## alpha", "- could not read it: gh pr list failed: HTTP 502: Bad Gateway"])
        self.assertEqual(self.lines(self.notifylog), [])
        p = self.run_tool(HARNESS_GH=os.path.join(self.tmp, "no-such-gh"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("## alpha\n- could not read it: gh not found", p.stdout)
        self.assertIn("## gamma\n- could not read it: gh not found", p.stdout)

    def test_gh_gets_six_seconds_a_project(self):
        tool = load_tool()
        tool.GH_BUDGET = 1
        started = time.monotonic()
        with mock.patch.dict(os.environ, {"HOME": self.home}):       # #187: the gh log goes to the test's HOME
            out = tool.project_digest({"name": "gamma", "path": W["gamma"]}, os.path.join(W["slowbin"], "gh"),
                                      time.time())
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(out["error"], "gh pr list timed out after 1 s")

    def test_bad_invocations_are_one_line(self):
        self.assertOneLineError(self.run_tool("--bogus"), "unrecognized arguments")
        self.assertOneLineError(self.run_tool("--install-launchd", "--uninstall-launchd"), "not allowed with")
        write(os.path.join(self.state, "projects.json"), "{not json")
        self.assertOneLineError(self.run_tool(), "not valid JSON")

    # ------------------------------------------------------------ parked tickets (#851)
    def test_parked_tickets_are_listed(self):
        self.registry("alpha", "gamma")
        self.gh({"calls": [blocked_call(slug, [parked_issue(slug, n, *days) for n, days in issues.items()])
                           for slug, issues in (("alpha", ALPHA_PARKED), ("gamma", GAMMA_PARKED))],
                 "default": {"stdout": "[]"}})
        p = self.run_tool()
        self.assertEqual(p.returncode, 0, p.stderr)

        def assertTicket(line, slug, number, days):
            url = re.escape(f"<https://github.com/o/{slug}/issues/{number}>")
            self.assertRegex(line, rf"^- #{number} Stuck {number}\b.*\b{days}d ago\b.*{url}$")

        alpha = block(p.stdout, "alpha", "Parked")
        self.assertEqual(len(alpha), 6, alpha)
        for line, (number, days) in zip(alpha, [(24, 12), (22, 9), (27, 8), (25, 6), (21, 3)]):
            assertTicket(line, "alpha", number, days)
        self.assertRegex(alpha[5], r"^(- )?and 2 more\b")
        gamma = block(p.stdout, "gamma", "Parked")                       # exactly five: nothing more to say
        self.assertEqual(len(gamma), 5, gamma)
        for line, (number, days) in zip(gamma, [(31, 20), (32, 15), (33, 10), (34, 5), (35, 2)]):
            assertTicket(line, "gamma", number, days)

        data = json.loads(self.run_tool("--json").stdout)
        by = {x["name"]: x["parked"] for x in data["projects"]}
        self.assertEqual([x["number"] for x in by["alpha"]], [24, 22, 27, 25, 21, 26, 23])
        self.assertEqual([x["number"] for x in by["gamma"]], [31, 32, 33, 34, 35])
        self.assertEqual((by["alpha"][-1]["title"], by["alpha"][-1]["url"], by["alpha"][-1]["age"]),
                         ("Stuck 23", "https://github.com/o/alpha/issues/23", "1d ago"))
        self.assertEqual(data["counts"]["parked"], 12)
        self.assertEqual([x.get("parked_error", "no key") for x in data["projects"]], [None, None])

    def test_a_ticket_blocked_again_is_aged_by_its_newest_block(self):
        again = parked_issue("gamma", 41, 4, 30)                          # blocked, released, blocked again
        again["timelineItems"]["nodes"][1:1] = [labeled("status:blocked", 20 * DAY + 60),
                                                labeled("status:ready", 15 * DAY)]
        others = [parked_issue("gamma", 42, 2, 30), parked_issue("gamma", 43, 10, 30)]
        self.registry("gamma")
        self.gh({"calls": [blocked_call("gamma", [again] + others)], "default": {"stdout": "[]"}})
        p = self.run_tool("--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        (project,) = json.loads(p.stdout)["projects"]
        self.assertEqual([(x["number"], x["age"]) for x in project.get("parked", [])],
                         [(43, "10d ago"), (41, "4d ago"), (42, "2d ago")])

    def test_the_parked_query_asks_the_projects_own_repository(self):
        # o/<name> on github.com is pinned above. Off github.com the slug is HOST/OWNER/REPO, and gh api takes the
        # host apart; without a slug gh fills {owner} and {repo} itself, which it does for -F fields only.
        tool = load_tool()
        self.gh({"calls": [], "default": {"stdout": "[]"}})
        for slug, owner, name in (("ghe.example.com/acme/widget", "acme", "widget"), (None, "{owner}", "{repo}")):
            with self.subTest(slug=slug):
                if os.path.exists(self.ghlog):
                    os.unlink(self.ghlog)
                tool.repo_slug = lambda url: slug
                with mock.patch.dict(os.environ, self.env(), clear=True):
                    out = tool.project_digest({"name": "gamma", "path": W["gamma"]},
                                              os.path.join(W["fakebin"], "gh"), time.time())
                self.assertIsNone(out["error"], out)
                asked = [c["argv"] for c in self.lines(self.ghlog) if c["argv"][0] == "api"]
                self.assertEqual(len(asked), 1, self.lines(self.ghlog))
                (argv,) = asked
                self.assertParkedQuery(argv, owner, name)
                if slug:
                    self.assertIn("--hostname", argv)
                    self.assertEqual(argv[argv.index("--hostname") + 1], "ghe.example.com")
                else:
                    for field in ("owner={owner}", "name={repo}"):
                        self.assertIn(argv[argv.index(field) - 1], ("-F", "--field"), argv)

    def assertOnlyParkedLost(self, data, alpha, reason):
        """alpha as it is without its parked tickets: the block says why, everything else and the counts stay."""
        self.assertIsNone(alpha["error"], alpha)
        self.assertEqual(alpha.get("parked"), [], alpha)
        why = alpha.get("parked_error") or ""
        self.assertIn(reason, why, alpha)
        self.assertEqual([x["number"] for x in alpha["prs"]], [7])
        self.assertEqual([x["number"] for x in alpha["needs_input"]], [12, 13])
        self.assertEqual([x["number"] for x in alpha["in_progress"]], [5])
        self.assertEqual([x["branch"] for x in alpha["stale_worktrees"]], ["t/3-old"])
        self.assertEqual(data["counts"], {"prs": 1, "needs_input": 2, "stale": 2, "parked": 0})
        expected = ALPHA_LINES[1:-1]
        at = expected.index("### In progress over 3 days without a PR")
        expected[at:at] = ["### Parked", f"- could not read the parked tickets: {why}", ""]
        with open(data["file"], encoding="utf-8") as fh:
            self.assertEqual(section(fh.read(), "alpha"), expected)
        self.assertTrue(data["notified"])
        self.assertEqual([x[x.index("-message") + 1] for x in self.lines(self.notifylog)],
                         ["Harness digest: 1 PRs to review, 2 need input, 2 stale"])

    def test_a_parked_call_without_a_list_costs_only_the_parked_block(self):
        self.registry("alpha")
        for row, (case, answer, reason) in enumerate(NO_PARKED_LIST):
            with self.subTest(case):
                if os.path.exists(self.notifylog):
                    os.unlink(self.notifylog)
                scenario = alpha_scenario()
                scenario["calls"].append(blocked_call("alpha", **answer))
                self.gh(scenario)
                p = (self.run_here if row else self.run_tool)("--json")
                self.assertEqual(p.returncode, 0, p.stderr)
                data = json.loads(p.stdout)
                (alpha,) = data["projects"]
                self.assertOnlyParkedLost(data, alpha, reason)

        # Nothing else waiting: the block still says so, and it is no reason to notify.
        if os.path.exists(self.notifylog):
            os.unlink(self.notifylog)
        self.registry("gamma")
        self.gh({"calls": [blocked_call("gamma", **NO_PARKED_LIST[0][1])], "default": {"stdout": "[]"}})
        p = self.run_here()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("## gamma\n", p.stdout)
        self.assertRegex("\n".join(section(p.stdout, "gamma")),
                         r"^\n### Parked\n- could not read the parked tickets: .*HTTP 502: Bad Gateway$")
        self.assertEqual(self.lines(self.notifylog), [])

    def test_a_late_parked_call_costs_only_the_parked_block(self):
        # The four lists answer after 1 s, the parked query never. One 3 s budget covers them all: a parked query
        # given its own time after the lists would hold the project for 4 s or more.
        self.registry("alpha")
        self.gh(alpha_scenario())
        tool = load_tool()
        tool.GH_BUDGET = 3
        read, took = tool.project_digest, []

        def timed(*args):
            started = time.monotonic()
            out = read(*args)
            took.append(time.monotonic() - started)
            return out

        tool.project_digest = timed
        late = os.path.join(W["latebin"], "gh")
        subprocess.run([late, "warm-up"], env=self.env(), capture_output=True)    # macOS's check of a new executable
        with mock.patch.dict(os.environ, self.env(HARNESS_GH=late), clear=True):
            data, _ = tool.digest(time.time())
        (alpha,) = data["projects"]
        self.assertOnlyParkedLost(data, alpha, "timed out")
        self.assertLess(took[0], 4)

    def test_a_failed_list_still_costs_the_whole_project(self):
        self.registry("alpha", "gamma")             # gamma is read, so the digest is not blind (#854)
        parked = blocked_call("alpha", [parked_issue("alpha", 5, 2, 30)])
        rows = (("pr list", "@me", "gh pr list"),
                ("issue list", "status:needs-input", "gh issue list --label status:needs-input"),
                ("issue list", "status:in-progress", "gh issue list --label status:in-progress"),
                ("pr list", "headRefName", "gh pr list"))
        for row, (command, token, call) in enumerate(rows):
            with self.subTest(failing=token):
                failing = {"contains": command.split() + [token, "o/alpha"], "stderr": "HTTP 502: Bad Gateway",
                           "exit": 1}
                scenario = alpha_scenario()
                scenario["calls"] = [failing, parked] + scenario["calls"]
                self.gh(scenario)
                p = (self.run_here if row else self.run_tool)()
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(p.stdout.splitlines()[2:],
                                 ["## alpha", f"- could not read it: {call} failed: HTTP 502: Bad Gateway"])
                self.assertEqual(self.lines(self.notifylog), [])

    def test_parked_tickets_alone_do_not_notify(self):
        gamma = blocked_call("gamma", [parked_issue("gamma", n, n, 30) for n in (1, 2, 3, 4)])
        self.registry("gamma")
        self.gh({"calls": [gamma], "default": {"stdout": "[]"}})
        p = self.run_tool("--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(data["counts"], {"prs": 0, "needs_input": 0, "stale": 0, "parked": 4})
        self.assertFalse(data["notified"])
        self.assertEqual(self.lines(self.notifylog), [])
        with open(data["file"], encoding="utf-8") as fh:
            self.assertEqual(len(block(fh.read(), "gamma", "Parked")), 4)     # listed all the same

        # With a pull request waiting (and alpha's other blocks), the one notification also names all 7 parked.
        self.registry("alpha", "gamma")
        scenario = alpha_scenario()
        scenario["calls"] += [gamma, blocked_call("alpha", [parked_issue("alpha", n, n, 30) for n in (5, 6, 7)])]
        self.gh(scenario)
        p = self.run_tool()
        self.assertEqual(p.returncode, 0, p.stderr)
        (sent,) = self.lines(self.notifylog)
        message = sent[sent.index("-message") + 1]
        self.assertIn("1 PRs to review", message)
        self.assertRegex(message, r"\b7 parked\b")
        self.assertEqual([x[4:] for x in section(p.stdout, "alpha") if x.startswith("### ")],
                         ["PRs awaiting review", "Needs input", "Parked", "In progress over 3 days without a PR",
                          "Stale worktrees"])

    # ------------------------------------------------------------ projects that could not be read (#854)
    def blind(self, *registered, **failures):
        """Register the projects, with alpha's scenario; each project in `failures` cannot be read that many times.
        The environment that puts the failing gh in place."""
        self.registry(*registered)
        self.gh(alpha_scenario())
        folder = os.path.join(self.tmp, "blind")
        shutil.rmtree(folder, True)
        os.makedirs(folder)
        for name, times in failures.items():
            write(os.path.join(folder, name), str(times))
        if os.path.exists(self.notifylog):
            os.unlink(self.notifylog)
        return {"HARNESS_GH": os.path.join(W["flakybin"], "gh"), "BLIND": folder}

    def readings(self):
        """How often each project was read."""
        with open(os.path.join(self.tmp, "blind", "asked"), encoding="utf-8") as fh:
            return dict(Counter(fh.read().split()))

    def messages(self):
        return [x[x.index("-message") + 1] for x in self.lines(self.notifylog)]

    def digest_here(self, blind, waits=None):
        """(the digest's structure, the seconds it slept) in this process, no wait taking any time. waits None:
        HARNESS_DIGEST_WAITS is not set."""
        env = self.env(**blind)
        env.pop("HARNESS_DIGEST_WAITS")
        if waits is not None:
            env["HARNESS_DIGEST_WAITS"] = waits
        real, slept = time.sleep, []

        def sleep(seconds):
            if seconds < 1:                 # subprocess polls a child with short sleeps
                real(seconds)
            else:
                slept.append(seconds)

        with mock.patch.dict(os.environ, env, clear=True), mock.patch("time.sleep", sleep):
            data, _ = load_tool().digest(time.time())
        return data, slept

    def test_a_blind_digest_tries_again(self):
        blind = self.blind("alpha", "beta", "gamma", "delta", alpha=1, gamma=1, delta=1)
        p = self.run_tool(**blind)
        self.assertEqual(p.returncode, 0, p.stderr)
        today = dt.date.today().isoformat()
        self.assertEqual(p.stdout.splitlines(), [f"# Harness digest, {today}", ""] + ALPHA_LINES[:-1])
        with open(os.path.join(self.state, "digest", f"{today}.md"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), p.stdout)
        self.assertEqual(self.messages(), ["Harness digest: 1 PRs to review, 2 need input, 2 stale"])
        self.assertEqual(self.readings(), {"alpha": 2, "gamma": 2, "delta": 2})      # all read: no third try

    def test_a_digest_that_stays_blind_says_so(self):
        # beta (no origin) and gone (no folder) are skipped, not unread: they are in neither number.
        blind = self.blind("alpha", "beta", "gamma", "gone", "delta", alpha=ALWAYS, gamma=ALWAYS, delta=ALWAYS)
        p = self.run_tool("--json", **blind)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.readings(), {"alpha": 4, "gamma": 4, "delta": 4})      # the first and three more
        self.assertEqual(len(self.messages()), 1, self.messages())
        self.assertRegex(self.messages()[0], r"\bcould not read 3 of 3 projects\b")
        data = json.loads(p.stdout)
        self.assertTrue(data["notified"])
        self.assertEqual([(x["name"], "error connecting" in (x["error"] or "")) for x in data["projects"]],
                         [("alpha", True), ("gamma", True), ("delta", True)])
        with open(data["file"], encoding="utf-8") as fh:
            self.assertEqual(fh.read().count("- could not read it: "), 3)

    def test_a_retry_reads_only_the_unread_projects(self):
        # alpha is read at once, 2 of 3 are not (skipped projects do not count: 2 of 5 would be no reason to wait).
        # The tries go on until every project is read, also once fewer than half are left.
        usual = "Harness digest: 1 PRs to review, 2 need input, 2 stale"
        rows = (({"gamma": 1, "delta": 2}, {"alpha": 1, "gamma": 2, "delta": 3}, None),
                ({"gamma": 1, "delta": ALWAYS}, {"alpha": 1, "gamma": 2, "delta": 4}, "could not read 1 of 3 projects"),
                ({"gamma": ALWAYS, "delta": ALWAYS}, {"alpha": 1, "gamma": 4, "delta": 4},
                 "could not read 2 of 3 projects"))
        for row, (failures, readings, unread) in enumerate(rows):
            with self.subTest(failures=failures):
                blind = self.blind("alpha", "beta", "gamma", "gone", "delta", **failures)
                p = (self.run_here if row else self.run_tool)(**blind)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(self.readings(), readings)
                self.assertEqual(section(p.stdout, "alpha")[:len(ALPHA_LINES) - 2], ALPHA_LINES[1:-1])
                self.assertEqual(len(self.messages()), 1, self.messages())       # the counts and the loss in one
                (message,) = self.messages()
                if unread is None:
                    self.assertEqual(message, usual)
                else:
                    self.assertIn(usual, message)
                    self.assertRegex(message, rf"\b{unread}\b")

    def test_a_digest_that_reads_half_the_projects_or_more_does_not_wait(self):
        rows = ((("alpha", "gamma", "delta"), {"alpha": 1, "gamma": 1, "delta": 1}),       # 1 of 3 unread
                (("alpha", "beta", "gamma"), {"alpha": 1, "gamma": 1}))                    # 1 of 2: exactly half
        for registered, readings in rows:
            with self.subTest(registered=registered):
                data, slept = self.digest_here(self.blind(*registered, gamma=ALWAYS))
                self.assertEqual(slept, [])
                self.assertEqual(self.readings(), readings)
                self.assertEqual([x["name"] for x in data["projects"] if x["error"]], ["gamma"])
                self.assertEqual(self.messages(), ["Harness digest: 1 PRs to review, 2 need input, 2 stale"])

    def test_a_blind_digest_waits_1_5_and_15_minutes_unless_told_otherwise(self):
        rows = ((None, ALWAYS, [60, 300, 900]), (None, 1, [60]), ("7,11", ALWAYS, [7, 11]))
        for waits, failures, expected in rows:
            with self.subTest(waits=waits, failures=failures):
                _, slept = self.digest_here(self.blind("gamma", gamma=failures), waits)
                self.assertEqual(slept, expected)
                self.assertEqual(self.readings(), {"gamma": 1 + len(expected)})

    # ------------------------------------------------------------ bug patterns (#870)
    def bug_files(self, files, today):
        """Each project of `files` has that text as its bugs.md, or no file for None."""
        for name, text in files.items():
            folder = os.path.join(W[name], ".git", "harness-bugs")
            self.addCleanup(shutil.rmtree, folder, True)
            shutil.rmtree(folder, True)
            if text is not None:
                write(os.path.join(folder, "bugs.md"), dated(text, today))

    def bug_digest(self, files, real=False, **extra):
        """(the digest's JSON, the Markdown it wrote, the UTC day it ran on) with the projects of `files` registered,
        each with that text as its bugs.md, or without the file for None. When midnight UTC passes during the run, the
        file's days no longer count back from the digest's, so it is run again. `real`: always its own process."""
        self.registry(*files)
        if not os.path.exists(self.scenario):
            self.gh({"calls": [], "default": {"stdout": "[]"}})
        today = None
        while today != utc_day():
            today = utc_day()
            self.bug_files(files, today)
            if os.path.exists(self.notifylog):
                os.unlink(self.notifylog)
            p = (self.run_here if self.started and not real else self.run_tool)("--json", **extra)
            self.started = True
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        with open(data["file"], encoding="utf-8") as fh:
            return data, fh.read(), today

    def bugs_of(self, data, name="gamma"):
        project = next(x for x in data["projects"] if x["name"] == name)
        self.assertIn("bugs", project)
        return project["bugs"]

    def bug_block(self, text, name="gamma"):
        self.assertRegex(text, rf"(?m)^## {name}$")
        lines = block(text, name, "Bug patterns")
        self.assertTrue(lines, f"no bug patterns:\n{text}")
        return lines

    def assertBugs(self, text, today, expected, name="gamma"):
        self.assertEqual([said(line) for line in self.bug_block(text, name)],
                         [said(dated(line, today)) for line in expected])

    def assertTop(self, found, *expected):
        """`found` has the expected patterns, in order; the keys the ticket names count, others may stand beside."""
        keys = ("number", "title", "change", "count", "private", "needs_check", "since_fixed")
        self.assertEqual([tuple(entry.get(key, "no key") for key in keys) for entry in found["top"]], list(expected))

    def test_the_largest_patterns_are_shown(self):
        data, text, today = self.bug_digest({"gamma": bugs_md(
            pattern(1, STEP, REPORT, bugs(7) + bugs(2, marks=" private"), "Checked: @3@ real 9"),
            pattern(2, INPUT, FAIL, bugs(12)),
            pattern(3, DATES, COMPARE, bugs(7), "Checked: @3@ real 7"),
            pattern(4, "A flag is read twice", "Flags are read once.", bugs(3), "Checked: @3@ real 3"),
            pattern(5, "Only a topic", "None.", bugs(8), "Checked: @3@ topic 8"))})
        self.assertBugs(text, today, [
            f"- 12 times: {INPUT} (pattern 2, not checked yet). Change: {FAIL}",
            f"- 9 times: {STEP} (pattern 1, 2 private, 0 other places). Change: {REPORT}",
            plan(1),
            f"- 7 times: {DATES} (pattern 3, 0 other places). Change: {COMPARE}",
            plan(3),
            "- 1 more pattern"])
        self.assertNotIn("Only a topic", text)
        found = self.bugs_of(data)
        self.assertTop(found, (2, INPUT, FAIL, 12, 0, True, None), (1, STEP, REPORT, 9, 2, False, None),
                       (3, DATES, COMPARE, 7, 0, False, None))
        self.assertEqual((found["more"], found["overdue"]), (1, None))

    def test_a_grown_pattern_is_not_checked_yet_and_the_change_is_whole(self):
        title, change = "T" * 200, " ".join(["Every caller goes through one reader."] * 15)
        data, text, today = self.bug_digest({"gamma": bugs_md(
            pattern(1, STEP, REPORT, bugs(5), "Checked: @3@ real 4"),
            pattern(2, INPUT, FAIL, bugs(6), "Checked: @3@ real 4"),                     # half as many again
            pattern(3, title, change, bugs(4), "Checked: @3@ real 4"),
            pattern(4, DATES, COMPARE, bugs(3)), pattern(5, "A flag is read twice", "Flags are read once.", bugs(3)))})
        self.assertBugs(text, today, [
            f"- 6 times: {INPUT} (pattern 2, not checked yet). Change: {FAIL}",
            f"- 5 times: {STEP} (pattern 1, 0 other places). Change: {REPORT}",
            plan(1),
            f"- 4 times: {'T' * 159}… (pattern 3, 0 other places). Change: {change}",    # the digest's 160 characters
            plan(3),
            "- 2 more patterns"])
        found = self.bugs_of(data)
        self.assertEqual([(x["number"], x["needs_check"]) for x in found["top"]], [(2, True), (1, False), (3, False)])
        self.assertEqual(found["more"], 2)

    def test_a_fixed_pattern_returns_with_new_lines(self):
        other = pattern(2, INPUT, FAIL, bugs(3), "Checked: @3@ real 3")
        other_lines = [f"- 3 times: {INPUT} (pattern 2, 0 other places). Change: {FAIL}", plan(2)]
        first, older, later = bugs(5, 20), bugs(1, 15) + bugs(1, 10), bugs(1, 9) + bugs(1, 1)
        for case, lines in (("as it was fixed", first), ("older lines joined", first + older)):
            with self.subTest(case):                                     # a line of the day of the fix is older too
                data, text, today = self.bug_digest({"gamma": bugs_md(
                    pattern(1, STEP, REPORT, lines, "Checked: @12@ real 7", "Fixed: @10@ 5"), other)})
                self.assertBugs(text, today, other_lines)
                found = self.bugs_of(data)
                self.assertTop(found, (2, INPUT, FAIL, 3, 0, False, None))
                self.assertEqual(found["more"], 0)

        data, text, today = self.bug_digest({"gamma": bugs_md(
            pattern(1, STEP, REPORT, first + older + later, "Checked: @12@ real 7", "Fixed: @10@ 5"), other)})
        self.assertBugs(text, today, [
            f"- 9 times: {STEP} (pattern 1, 0 other places, 2 more since it was fixed on @10@). Change: {REPORT}", plan(1),
            *other_lines])
        self.assertTop(self.bugs_of(data), (1, STEP, REPORT, 9, 0, False, 2), (2, INPUT, FAIL, 3, 0, False, None))

    def test_a_real_pattern_is_a_proposal(self):
        """Checked, it has its own command; a topic is not shown, and one that waits for its check has no command."""
        topic = "Only a topic"
        data, text, today = self.bug_digest({"gamma": bugs_md(
            pattern(1, STEP, REPORT, bugs(4), "Checked: @3@ real 4", "Also at: bin/watch:77 | It sends nothing.",
                    "Also at: bin/scan:5 | It ends unseen.", "Covered by: #901"),
            pattern(2, topic, "None.", bugs(9), "Checked: @3@ topic 9"),
            pattern(3, INPUT, FAIL, bugs(5)),
            pattern(4, DATES, COMPARE, bugs(3), "Checked: @3@ real 3", "Also at: bin/report:19 | It sorts text."))})
        self.assertBugs(text, today, [
            f"- 5 times: {INPUT} (pattern 3, not checked yet). Change: {FAIL}",
            f"- 4 times: {STEP} (pattern 1, 2 other places). Change: {REPORT}", plan(1),
            f"- 3 times: {DATES} (pattern 4, 1 other place). Change: {COMPARE}", plan(4)])
        self.assertNotIn(topic, text)
        keys = ("number", "places", "planned")
        self.assertEqual([tuple(entry.get(key, "no key") for key in keys) for entry in self.bugs_of(data)["top"]],
                         [(3, 0, None), (1, 2, None), (4, 1, None)])

    def test_a_planned_pattern_yields_its_place(self):
        """It says its ticket and proposes nothing; where among the three it stands is left open."""
        planned = pattern(1, STEP, REPORT, bugs(12), "Checked: @3@ real 12", "Also at: bin/watch:77 | It is silent.",
                          "Planned: @2@ #44 12")
        others = [pattern(2, INPUT, FAIL, bugs(9), "Checked: @3@ real 9"), pattern(3, DATES, COMPARE, bugs(7))]
        planned_line = f"- 12 times: {STEP} (pattern 1, planned in #44)"
        other_lines = [f"- 9 times: {INPUT} (pattern 2, 0 other places). Change: {FAIL}", plan(2),
                       f"- 7 times: {DATES} (pattern 3, not checked yet). Change: {COMPARE}"]
        data, text, _ = self.bug_digest({"gamma": bugs_md(planned, *others)})
        lines = [said(line) for line in self.bug_block(text)]
        self.assertIn(said(planned_line), lines)
        self.assertEqual([line for line in lines if line != said(planned_line)], [said(line) for line in other_lines])
        self.assertEqual({entry["number"]: entry.get("planned", "no key") for entry in self.bugs_of(data)["top"]},
                         {1: 44, 2: None, 3: None})

        flag = pattern(4, "A flag is read twice", "Flags are read once.", bugs(3))
        data, text, today = self.bug_digest({"gamma": bugs_md(planned, *others, flag)})
        self.assertBugs(text, today, [
            *other_lines, "- 3 times: A flag is read twice (pattern 4, not checked yet). Change: Flags are read once.",
            "- 1 more pattern"])
        found = self.bugs_of(data)
        self.assertEqual(([x["number"] for x in found["top"]], found["more"]), ([2, 3, 4], 1))

    def test_a_private_pattern_shows_only_its_number_and_its_count(self):
        """All its lines are private, so its title and its change would tell what they hide; also where nobody reads
        it, in the JSON. With one line that is not private it is shown as any other."""
        title, change, why = "The client's export drops rows", "The export counts its rows.", "It drops the last one."
        checked = ("Checked: @3@ real 3", f"Also at: bin/export:7 | {why}")
        rows = (("not checked", ()), ("checked", checked), ("planned", (*checked, "Planned: @2@ #44 3")),
                ("grown", ("Checked: @3@ real 2", checked[1])))
        for case, keys in rows:
            with self.subTest(case):
                data, text, _ = self.bug_digest({"gamma": bugs_md(
                    pattern(3, title, change, bugs(3, marks=" private"), *keys))})
                self.assertRegex("\n".join(self.bug_block(text)),
                                 r"\A- 3 times: .*\bprivate\b.* \(pattern 3, 3 private\)\Z")      # this line alone
                for shown in (text, json.dumps(data, ensure_ascii=False)):
                    for hidden in (title, change, why, "bin/export", "A job fails unseen", "/harness:plan"):
                        self.assertNotIn(hidden, shown)
                self.assertEqual([(entry["number"], entry["count"], entry["private"])
                                  for entry in self.bugs_of(data)["top"]], [(3, 3, 3)])

        _, text, today = self.bug_digest({"gamma": bugs_md(
            pattern(3, title, change, bugs(3, marks=" private") + bugs(1), *checked))})
        self.assertBugs(text, today, [f"- 4 times: {title} (pattern 3, 3 private, 1 other place). Change: {change}",
                                      plan(3)])

    def test_an_overdue_grouping_is_loud(self):
        # The days are UTC days: the zone's own date is another one. The lines of a fixed pattern count as lines, and
        # the pattern itself is not listed, so the overdue line stands alone.
        fixed = pattern(1, STEP, REPORT, bugs(3, 9), "Checked: @8@ real 3", "Fixed: @7@ 3")
        rows = ((5, None, "no run since"), (5, "timed out after 900 s", "timed out after 900 s"),
                (4, None, None), (4, "timed out after 900 s", None))
        for grouped, failed, reason in rows:
            with self.subTest(grouped=grouped, failed=failed):
                data, text, today = self.bug_digest({"gamma": bugs_md(fixed, grouped=grouped, failed=failed)}, real=True,
                                                    TZ=other_day_zone())
                overdue = self.bugs_of(data)["overdue"]
                if reason:
                    self.assertEqual(overdue, {"since": dated("@5@", today), "reason": reason})
                    self.assertBugs(text, today, [f"- not grouped since @5@: {reason}"])
                    self.assertTrue(data["notified"])
                    (message,) = self.messages()
                    self.assertRegex(message, r"^Harness digest: .*, bugs not grouped in 1 projects$")
                else:
                    self.assertIsNone(overdue)
                    self.assertNotIn("Bug patterns", text)
                    self.assertFalse(data["notified"])
                    self.assertEqual(self.messages(), [])

    def test_a_file_never_grouped_is_overdue_by_its_oldest_line(self):
        rows = ((5, None, "no run since"), (5, "claude not found", "claude not found"), (4, "claude not found", None))
        for oldest, failed, reason in rows:
            with self.subTest(oldest=oldest, failed=failed):
                still_open = [TYPED, *bugs(1, 1), *bugs(1, oldest), *bugs(1, 2)]
                never = bugs_md(grouped=None, failed=failed, still_open=still_open)
                data, text, today = self.bug_digest({"gamma": never}, real=True, TZ=other_day_zone())
                overdue = self.bugs_of(data)["overdue"]
                if reason:
                    self.assertEqual(overdue, {"since": None, "reason": reason})
                    self.assertBugs(text, today, [f"- never grouped: {reason}"])
                    (message,) = self.messages()
                    self.assertRegex(message, r", bugs not grouped in 1 projects$")
                else:
                    self.assertIsNone(overdue)
                    self.assertNotIn("Bug patterns", text)
                    self.assertEqual(self.messages(), [])

    def test_the_notification_counts_the_overdue_projects(self):
        late, fresh = bugs_md(grouped=9, still_open=bugs(1)), bugs_md(still_open=bugs(1))
        data, _, _ = self.bug_digest({"gamma": late, "delta": late})
        self.assertTrue(data["notified"])
        (message,) = self.messages()
        self.assertRegex(message, r", bugs not grouped in 2 projects$")

        # With the counts it is one message. beta has no origin, so the digest leaves it out; delta is not late.
        self.gh(alpha_scenario())
        data, _, _ = self.bug_digest({"alpha": late, "beta": late, "delta": fresh})
        self.assertEqual(self.messages(), ["Harness digest: 1 PRs to review, 2 need input, 2 stale, "
                                           "bugs not grouped in 1 projects"])
        self.assertEqual([x["name"] for x in data["projects"]], ["alpha", "delta"])

    def test_patterns_alone_do_not_notify(self):
        data, text, today = self.bug_digest({"gamma": bugs_md(pattern(1, STEP, REPORT, bugs(4)))})
        self.assertBugs(text, today, [f"- 4 times: {STEP} (pattern 1, not checked yet). Change: {REPORT}"])
        self.assertFalse(data["notified"])
        self.assertEqual(self.messages(), [])

    def test_a_broken_bugs_file_costs_one_line(self):
        self.gh(alpha_scenario())
        broken = bugs_md(pattern(1, STEP, REPORT, bugs(4)), grouped=9, still_open=[BROKEN])
        data, text, _ = self.bug_digest({"alpha": broken})
        found = self.bugs_of(data, "alpha")
        self.assertEqual(list(found), ["error"])
        self.assertIn(f"line {broken.splitlines().index(BROKEN) + 1} ", found["error"])       # the line to mend
        lines = self.bug_block(text, "alpha")
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(found["error"], lines[0])
        usual = "\n".join(ALPHA_LINES)
        for title in re.findall("^### (.*)$", usual, re.M):              # the rest of the project is all there
            self.assertEqual(block(text, "alpha", title), block(usual, "alpha", title))
        self.assertEqual(self.messages(), ["Harness digest: 1 PRs to review, 2 need input, 2 stale"])

    def test_a_project_with_nothing_to_say_looks_as_before(self):
        rows = (("no file", None, None),
                ("no lines", bugs_md(grouped=9, failed="timed out after 900 s"), NOTHING_TO_SAY),
                ("never grouped, no lines", bugs_md(grouped=None), NOTHING_TO_SAY),
                ("open lines only", bugs_md(still_open=[TYPED, *bugs(6)]), NOTHING_TO_SAY),
                ("a topic that grew, a fixed one", bugs_md(
                    pattern(1, STEP, REPORT, bugs(8), "Checked: @3@ topic 3"),
                    pattern(2, INPUT, FAIL, bugs(4), "Fixed: @3@ 4")), NOTHING_TO_SAY))
        for case, text, expected in rows:
            with self.subTest(case):
                data, shown, _ = self.bug_digest({"gamma": text})
                self.assertEqual(shown, f"# Harness digest, {data['date']}\n\nNothing waiting on you.\n")
                self.assertEqual(self.messages(), [])
                self.assertEqual(self.bugs_of(data), expected)

    def test_the_block_is_shown_when_github_cannot_be_read(self):
        # One project of two is lost to GitHub, then both to a missing gh, after the tries of a blind digest.
        no_gh = {"HARNESS_GH": os.path.join(self.tmp, "no-such-gh")}
        rows = (({}, "HTTP 502: Bad Gateway", "Harness digest: "),
                (no_gh, "gh not found", "could not read 2 of 2 projects"))
        self.gh({"calls": [{"contains": ["o/alpha"], "stderr": "HTTP 502: Bad Gateway", "exit": 1}],
                 "default": {"stdout": "[]"}})
        late = bugs_md(pattern(3, STEP, REPORT, bugs(4), "Checked: @8@ real 4"), grouped=9,
                       failed="timed out after 900 s")
        for extra, reason, said in rows:
            with self.subTest(reason):
                data, text, today = self.bug_digest({"alpha": late, "gamma": None}, **extra)
                self.assertIn(reason, data["projects"][0]["error"])
                self.assertIn(f"- could not read it: {data['projects'][0]['error']}", section(text, "alpha"))
                self.assertBugs(text, today, [f"- 4 times: {STEP} (pattern 3, 0 other places). Change: {REPORT}", plan(3),
                                              "- not grouped since @9@: timed out after 900 s"], "alpha")
                self.assertEqual(self.bugs_of(data, "alpha")["overdue"],
                                 {"since": dated("@9@", today), "reason": "timed out after 900 s"})
                (message,) = self.messages()
                self.assertIn(said, message)
                self.assertRegex(message, r", bugs not grouped in 1 projects$")

    def test_the_digest_only_reads_the_bugs_file(self):
        # Everything that harness-bugs would write or ask a model about: a line without an id, new lines, a pattern
        # without a check, a late grouping.
        text = bugs_md(pattern(1, STEP, REPORT, bugs(4)), grouped=9, still_open=[TYPED, *bugs(6)])
        _, shown, today = self.bug_digest({"gamma": text, "delta": None})
        self.assertEqual(len(self.bug_block(shown)), 2, shown)      # the pattern, the late grouping
        folder = os.path.join(W["gamma"], ".git", "harness-bugs")
        with open(os.path.join(folder, "bugs.md"), "rb") as fh:
            self.assertEqual(fh.read(), dated(text, today).encode("utf-8"))
        self.assertEqual(os.listdir(folder), ["bugs.md"])
        self.assertFalse(os.path.exists(os.path.join(W["delta"], ".git", "harness-bugs")))
        self.assertEqual([x[0] for x in self.lines(self.notifylog)], ["terminal-notifier"])      # and no claude

    # ------------------------------------------------------------ golden documents and findings (#964)
    def golden_project(self, name, page=PAGE, gone=(), later=0, **stored):
        """Make the project `name` for this test, with an origin: one commit with this page (None: without one) and the
        files `gone`, one that deletes those, and `later` commits to its code. `stored` is its findings.json."""
        W[name] = path = os.path.join(self.tmp, name)
        self.addCleanup(W.pop, name)
        os.makedirs(path)
        git(path, "init", "-q")
        git(path, "remote", "add", "origin", f"https://github.com/o/{name}.git")
        if page is not None:
            write(os.path.join(path, golden_support.ENTRY), page)
        for file in gone:
            write(os.path.join(path, file), "x = 1\n")
        commit(path, "README.md", "Start")
        if gone:
            for file in gone:
                os.unlink(os.path.join(path, file))
            commit(path, "README.md", "Delete them")
        for number in range(later):
            commit(path, "app.py", f"Step {number}")
        if stored:
            write(self.findings_file(name), json.dumps({"findings": [], **stored}))
        return path

    def findings_file(self, name):
        return os.path.join(W[name], ".git", "harness-golden", "findings.json")

    def golden_digest(self, *names, **extra):
        """(the digest's JSON, the Markdown it wrote) with these projects registered. It starts no model and leaves the
        findings as they are."""
        def stored():
            texts = dict.fromkeys(names)            # None for a project without the file
            for name in names:
                if os.path.exists(self.findings_file(name)):
                    with open(self.findings_file(name), encoding="utf-8") as fh:
                        texts[name] = fh.read()
            return texts
        self.registry(*names)
        self.gh({"calls": [], "default": {"stdout": "[]"}})
        claude_support.provide(W["native"], [])
        before = stored()
        p = (self.run_here if self.started else self.run_tool)("--json", HARNESS_CLAUDE=W["claude"], **extra)
        self.started = True
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(claude_support.invocations(W["native"]), [])
        self.assertNotIn("claude", [line[0] for line in self.lines(self.notifylog)])
        self.assertEqual(stored(), before)
        data = json.loads(p.stdout)
        with open(data["file"], encoding="utf-8") as fh:
            return data, fh.read()

    def golden_block(self, text, name):
        self.assertRegex(text, rf"(?m)^## {name}$")
        lines = block(text, name, "Golden documents")
        self.assertTrue(lines, f"nothing about the golden documents of {name}:\n{text}")
        return lines

    def commands(self, lines):
        """The numbers of the findings that these lines propose to fix, in their order."""
        return [int(number) for number in FIX_FINDING.findall("\n".join(lines))]

    def test_shows_golden_documents_and_findings(self):
        findings = [a_finding(1), a_finding(2), a_finding(3, state="closed"), a_finding(4, state="dropped")]
        self.golden_project("bare", page=None)
        self.golden_project("told", findings=findings)
        self.golden_project("good", findings=[a_finding(1, state="closed")], last_run=last_run("reviewed"))
        _, text = self.golden_digest("bare", "told", "good")

        self.assertRegex("\n".join(self.golden_block(text, "bare")), MISSING)
        lines = self.golden_block(text, "told")
        self.assertNotRegex("\n".join(lines), MISSING)
        told = findings_told(lines, findings)
        self.assertEqual([number for number, _ in told], [2, 1])
        for number, shown in told:
            with self.subTest(finding=number):
                self.assertEqual(self.commands([shown]), [number])
                self.assertEqual(re.findall(r"src/part\d\.py:\d+", shown),
                                 [f"src/part{number}.py:11", f"src/part{number}.py:22"])
        self.assertNotIn("harness-golden list", text)
        self.assertNotIn("## good", text)
        self.assertNotIn("Nothing waiting on you.", text)
        self.assertEqual(self.messages(), [])
        self.assertFalse(os.path.exists(os.path.dirname(self.findings_file("bare"))))

    def test_the_state_of_the_documents_is_told(self):
        """Each of the first four projects has one thing to say, the last two have nothing."""
        with open(golden_support.TEMPLATE, encoding="utf-8") as fh:
            _, placeholder = golden_support.placeholders(fh.read())[0]
        gone = ("lib/one.py", "lib/two.py")
        self.golden_project("stale", later=11)
        self.golden_project("template", page=f"{PAGE}\n## Goal\n{placeholder}\n")
        self.golden_project("links", page=PAGE + "".join(f"\nSee [it](no-{n}.md).\n" for n in "abc"))
        self.golden_project("paths", page=f"{PAGE}\nIt is in `{gone[0]}` and `{gone[1]}`.\n", gone=gone)
        self.golden_project("almost", later=9)
        branch = self.golden_project("branch")      # what counts is the main branch, not the one that is checked out
        git(branch, "switch", "-q", "-c", "t/1-side")
        os.unlink(os.path.join(branch, golden_support.ENTRY))
        commit(branch, "README.md", "Without the page")
        says = {"stale": r"(?i)\b11\b.*\bcommits?\b", "template": r"(?i)\bnot filled in\b|\bunfilled\b",
                "links": r"(?i)\b3\b.*\blinks?\b", "paths": r"(?i)\b2\b.*\bpaths?\b", "missing": MISSING}
        names = ("stale", "template", "links", "paths", "almost", "branch")
        for case, extra in (("GitHub answers", {}), ("no gh", {"HARNESS_GH": os.path.join(self.tmp, "no-such-gh")})):
            _, text = self.golden_digest(*names, **extra)
            for name in names[:4]:
                with self.subTest(case, project=name):
                    shown = "\n".join(self.golden_block(text, name))
                    self.assertEqual([state for state, words in says.items() if re.search(words, shown)], [name], shown)
                    for target in ("no-a.md", *gone):      # the links and the paths are a count
                        self.assertNotIn(target, shown)
            with self.subTest(case, project="nothing to say"):
                self.assertEqual(text.count("### Golden documents"), 4, text)

    def test_a_failed_review_is_in_the_digest(self):
        reason, quiet = "timed out after 900 s", ("unchanged", "off", "reviewed")
        self.golden_project("failed", last_run=last_run("failed", reason))
        self.golden_project("left", last_run=last_run("left for the next night"))
        for outcome in quiet:
            self.golden_project(outcome, last_run=last_run(outcome))
        _, text = self.golden_digest("failed", "left", *quiet)
        shown = "\n".join(self.golden_block(text, "failed"))
        self.assertIn(reason, shown)
        self.assertRegex(shown, r"(?i)\bfail")
        self.assertIn("left for the next night", "\n".join(self.golden_block(text, "left")))
        for outcome in quiet:
            with self.subTest(outcome):
                self.assertNotIn(f"## {outcome}", text)

    def test_a_private_finding_keeps_its_text(self):
        hidden = a_finding(8, "The login accepts an old key", private=True)
        self.golden_project("told", findings=[a_finding(1), hidden])
        data, text = self.golden_digest("told")
        lines = self.golden_block(text, "told")
        (line,) = [line for line in lines if re.search(r"\bprivate\b", line)]
        self.assertRegex(line, r"\b8\b")
        self.assertEqual(self.commands(lines), [1])
        for shown in (text, json.dumps(data, ensure_ascii=False)):
            for secret in (hidden["title"], hidden["change"], "src/part8.py", "part 8 here"):
                self.assertNotIn(secret, shown)

    def test_more_than_five_findings_are_counted(self):
        seven = [a_finding(number) for number in range(1, 8)]
        self.golden_project("seven", findings=seven)
        self.golden_project("five", findings=seven[:5])
        _, text = self.golden_digest("seven", "five")
        for name, numbers in (("seven", [7, 6, 5, 4, 3]), ("five", [5, 4, 3, 2, 1])):
            with self.subTest(name):
                lines = self.golden_block(text, name)
                self.assertEqual([number for number, _ in findings_told(lines, seven)], numbers)
                self.assertEqual(self.commands(lines), numbers)
                more = [line for line in lines if "harness-golden list" in line]
                self.assertEqual(len(more), int(name == "seven"), lines)
                if more:
                    self.assertRegex(more[0], r"\b2 more\b")

    def test_a_planned_finding_is_not_proposed(self):
        """It names its ticket. Whether that is closed is not asked here, so gh gets the digest's usual calls."""
        findings = [a_finding(1), a_finding(2)]
        path = self.golden_project("told", findings=findings)
        p = run_in_process(golden_support.TOOL, ["planned", "1", "--ticket", "44"], cwd=path, env=self.env())
        self.assertEqual(p.returncode, 0, p.stderr)
        _, text = self.golden_digest("told")
        lines = self.golden_block(text, "told")
        told = dict(findings_told(lines, findings))
        self.assertEqual({number: "planned in #44" in shown for number, shown in told.items()}, {2: False, 1: True})
        self.assertEqual(self.commands(lines), [2])
        self.assertFourListsAndTheParkedQuery("told")

    def test_a_broken_findings_file_costs_its_block(self):
        self.registry("alpha")
        self.gh(alpha_scenario())
        self.addCleanup(shutil.rmtree, os.path.dirname(self.findings_file("alpha")), True)
        write(self.findings_file("alpha"), '{"findings": [')
        p = self.run_tool()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.golden_block(p.stdout, "alpha")
        usual = "\n".join(ALPHA_LINES)
        for title in re.findall("^### (.*)$", usual, re.M):              # the rest of the project is all there
            self.assertEqual(block(p.stdout, "alpha", title), block(usual, "alpha", title))
        self.assertEqual(self.messages(), ["Harness digest: 1 PRs to review, 2 need input, 2 stale"])

    # ------------------------------------------------------------ the grouping after the digest (#872)
    def grouping(self, *registered, scenario=None, during=None, refused=(), **files):
        """Register the projects, those in `files` with that text as their bugs.md, and script Claude's answers: the
        three TO_GROUP lines are one new pattern, and a check finds CHECKED, but a pattern with one of the `refused`
        titles gets no usable answer. `during`: a Python script, and its arguments, that runs while Claude works. The
        environment for the digest; harness-bugs' clock stands at noon of today, UTC."""
        today = utc_day()
        self.registry(*registered)
        self.gh(scenario or {"calls": [], "default": {"stdout": "[]"}})
        self.bug_files(files, today)
        answer = {"lines": [{"id": id_, "pattern": "a"} for id_ in TO_GROUP_IDS],
                  "new": [{"key": "a", "title": INPUT, "change": FAIL}]}
        replies = {**dict.fromkeys(refused, "I cannot say."), README: json.dumps(CHECKED), "": json.dumps(answer)}
        claude_support.provide(W["native"], replies, during=during and {
            "args": [sys.executable, "-c", *during], "env": base_env(self.home)})
        self.addCleanup(self.stop_leftovers)
        self.noon = f"{today}T12:00:00Z"
        return {"HARNESS_CLAUDE": W["claude"], "USER": claude_support.CALLER_USER, "HARNESS_NOW": self.noon}

    def prompts(self):
        """What Claude was asked since `grouping`, in order; the check of a start asks nothing."""
        return [call["stdin"] for call in claude_support.invocations(W["native"]) if call.get("query") is True]

    def checked_titles(self, titles):
        """For each prompt, in order, which of the titles it has, once all of them are those of a check."""
        prompts = self.prompts()
        self.assertEqual([prompt for prompt in prompts if README not in prompt], [])
        return [[title for title in titles if title in prompt] for prompt in prompts]

    def scheduled_here(self, env, **budgets):
        """(stdout, stderr) of the scheduled digest in this process, with these values for the tool's constants. It
        returns, so its exit code is 0."""
        tool = load_tool()
        for name, seconds in budgets.items():
            setattr(tool, name, seconds)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env(**env), clear=True), \
                mock.patch.object(sys, "argv", [TOOL, "--scheduled"]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            tool.main()
        return out.getvalue(), err.getvalue()

    def leftovers(self):
        """The processes a grouping or a check left running, {pid: command}. harness-bugs has a project's path in its
        command, Claude and what it starts have another path in this module's folder."""
        p = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, check=True,
                           timeout=20)
        rows = (line.split(None, 1) for line in p.stdout.splitlines() if W["root"] in line)
        return {int(pid): command for pid, command in rows}

    def stop_leftovers(self):
        for pid in self.leftovers():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    def bugs_file(self, name):
        with open(os.path.join(W[name], ".git", "harness-bugs", "bugs.md"), encoding="utf-8") as fh:
            return fh.read()

    def digest_file(self):
        return os.path.join(self.state, "digest", f"{dt.date.today().isoformat()}.md")

    def digest_text(self):
        with open(self.digest_file(), encoding="utf-8") as fh:
            return fh.read()

    def by_hand(self, env):
        """The text of the digest that a run by hand writes; its file and its notification are taken away again."""
        p = self.run_here(**env)
        self.assertEqual(p.returncode, 0, p.stderr)
        text = self.digest_text()
        for path in (self.digest_file(), self.notifylog):
            if os.path.exists(path):
                os.unlink(path)
        return text

    def assertGrouped(self, name):
        text = self.bugs_file(name)
        self.assertIn(f"\nGrouped: {self.noon}", text)
        self.assertIn(f"\n## 1. {INPUT}\n", text)
        in_pattern = text.split(f"\n## 1. {INPUT}\n", 1)[1].split("\n## ", 1)[0]
        self.assertEqual([id_ for id_ in TO_GROUP_IDS if id_ not in in_pattern], [], text)

    def assertLogged(self, out, err, **expected):
        """The job's log (its stdout and stderr) has the digest and exactly two lines about each project in `expected`,
        given as two regexes: first the result of its grouping, later that of its check (#958). No other project has
        such a line."""
        text = self.digest_text()
        self.assertTrue(out.startswith(text), f"the digest is not printed first:\n{out}")
        log = out[len(text):].splitlines() + err.splitlines()
        for name, regexes in expected.items():
            about = [line for line in log if re.search(rf"\b{name}\b", line)]
            self.assertEqual(len(about), 2, f"lines about {name} in {log}")
            for line, kind, regex in zip(about, ("lines", "patterns"), regexes):
                _, found, result = line.partition(f"bug {kind} of {name}: ")
                self.assertTrue(found, f"not about the bug {kind}: {line}")
                self.assertRegex(result, regex)
        self.assertEqual(len([line for line in log if re.search(r"\bbug (lines|patterns) of ", line)]),
                         2 * len(expected), log)

    def test_the_scheduled_digest_groups_the_bugs(self):
        # beta has no remote, so the digest does not show it, but it is registered and has a bugs.md.
        seen = os.path.join(self.tmp, "seen")
        env = self.grouping("alpha", "gamma", "gone", "beta", scenario=alpha_scenario(), alpha=TO_GROUP, beta=TO_GROUP,
                            gamma=None, during=[WATCH, self.digest_file(), self.notifylog, seen])
        text = self.by_hand(env)
        p = self.run_tool("--scheduled", **env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.digest_text(), text)
        for name in ("alpha", "beta"):
            with self.subTest(name):
                self.assertGrouped(name)
        self.assertLogged(p.stdout, p.stderr, alpha=(r"\bgrouped\b", CHECKED_ONE), beta=(r"\bgrouped\b", CHECKED_ONE))
        self.assertFalse(os.path.exists(os.path.join(W["gamma"], ".git", "harness-bugs")))
        self.assertEqual(self.messages(), ["Harness digest: 1 PRs to review, 2 need input, 2 stale"])

        # Claude got one thing after the other, a project's lines before its new pattern, with the digest written and
        # its notification sent.
        rows = self.lines(seen)
        self.assertEqual([row[0] for row in rows], ["start", "end"] * 4)
        for _, written, sent in rows[::2]:
            self.assertEqual(written, text)
            self.assertIn("Harness digest: 1 PRs to review", sent or "nothing sent")

    def test_a_digest_by_hand_starts_no_model(self):
        env = self.grouping("alpha", "beta", scenario=alpha_scenario(), alpha=to_check(STEP), beta=TO_GROUP)
        before =[self.bugs_file(name) for name in ("alpha", "beta")]
        for run, args in ((self.run_tool, []), (self.run_here, ["--json"])):
            with self.subTest(args=args):
                p = run(*args, **env)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(claude_support.invocations(W["native"]), [])
                self.assertEqual([self.bugs_file(name) for name in ("alpha", "beta")], before)
        self.assertEqual(self.messages(), ["Harness digest: 1 PRs to review, 2 need input, 2 stale"] * 2)

    def test_a_failed_grouping_is_told_once(self):
        env = self.grouping("alpha", "gamma", "gone", "beta", scenario=alpha_scenario(), alpha=TO_GROUP, beta=TO_GROUP)
        env["HARNESS_CLAUDE"] = os.path.join(self.tmp, "no-such-claude")
        text = self.by_hand(env)
        p = self.run_tool("--scheduled", **env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.digest_text(), text)
        self.assertEqual(self.messages(), ["Harness digest: 1 PRs to review, 2 need input, 2 stale",
                                           "Harness bugs: grouping failed in 2 of 2 projects"])
        self.assertLogged(p.stdout, p.stderr, alpha=(NO_CLAUDE, NOTHING), beta=(NO_CLAUDE, NOTHING))

    def test_a_hanging_grouping_does_not_stop_the_next(self):
        hung = os.path.join(self.tmp, "hung")
        env = self.grouping("alpha", "beta", alpha=TO_GROUP, beta=TO_GROUP, during=[HANG, hung])
        self.assertEqual(getattr(load_tool(), "GROUP_BUDGET", "no limit"), 1200)
        communicate = subprocess.Popen.communicate

        def from_the_hang(proc, input=None, timeout=None):
            """On a slow machine a healthy start takes longer than SHORT, so only the hang is held to it: the time of
            the first project runs from when Claude hangs, and the project after it has a minute."""
            if timeout == SHORT and os.path.exists(hung):
                timeout = 60
            elif timeout == SHORT:
                wait_for(lambda: os.path.exists(hung) or proc.poll() is not None, timeout=60)
            return communicate(proc, input, timeout)

        with mock.patch.object(subprocess.Popen, "communicate", from_the_hang):
            out, err = self.scheduled_here(env, GROUP_BUDGET=SHORT)
        self.assertTrue(os.path.exists(hung), "Claude never got the first project's lines")
        # Claude runs in a session of its own under harness-bugs: killing only harness-bugs' group leaves it running.
        self.assertTrue(wait_for(lambda: not self.leftovers(), timeout=3), f"still running: {self.leftovers()}")
        self.assertNotIn(INPUT, self.bugs_file("alpha"))
        self.assertGrouped("beta")
        self.assertEqual(self.messages(), ["Harness digest: 0 PRs to review, 0 need input, 2 stale",
                                           "Harness bugs: grouping failed in 1 of 2 projects"])
        self.assertLogged(out, err, alpha=(r"(?i)time|limit", NOTHING), beta=(r"\bgrouped\b", CHECKED_ONE))

    def test_a_project_that_is_not_due_is_quiet(self):
        env = self.grouping("gamma", gamma=bugs_md(grouped=1, still_open=TO_GROUP_LINES))
        before = self.bugs_file("gamma")
        p = self.run_tool("--scheduled", **env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(claude_support.invocations(W["native"]), [])
        self.assertEqual(self.bugs_file("gamma"), before)
        self.assertEqual(self.lines(self.notifylog), [])
        self.assertLogged(p.stdout, p.stderr, gamma=(NOT_DUE, NOTHING))

    # ------------------------------------------------------------ the check after the grouping (#958)
    def test_the_scheduled_digest_checks_new_patterns(self):
        # alpha's pattern comes from the grouping of this run. gamma's was checked before, delta has no bugs.md.
        known = pattern(1, DATES, COMPARE, bugs(5), "Checked: @3@ real 4")
        env = self.grouping("alpha", "delta", "gone", "gamma", alpha=TO_GROUP, delta=None,
                            gamma=bugs_md(known, grouped=1))
        before = self.bugs_file("gamma")
        p = self.run_tool("--scheduled", **env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertLogged(p.stdout, p.stderr, alpha=(r"\bgrouped\b", CHECKED_ONE), gamma=(NOT_DUE, NOTHING))
        prompts = self.prompts()
        self.assertEqual([README in prompt for prompt in prompts], [False, True])     # the grouping, then one check
        self.assertIn(INPUT, prompts[1])
        self.assertEqual(self.bugs_file("gamma"), before)
        self.assertEqual(self.messages(), ["Harness digest: 0 PRs to review, 0 need input, 2 stale"])

        # The next morning's digest proposes it.
        text = self.by_hand(env)
        self.assertBugs(text, utc_day(), [f"- 3 times: {INPUT} (pattern 1, 1 other place). Change: {CHECKED_CHANGE}",
                                          plan(1)], "alpha")

    def test_a_failed_check_is_told_once(self):
        """One notification for the run, whatever failed in it."""
        both = bugs_md(pattern(1, STEP, REPORT, bugs(4, 2)), grouped=None, still_open=TO_GROUP_LINES)
        rows = (("the check", to_check(STEP), NOT_DUE, "check failed in 2 of 2 projects"),
                ("the grouping too", both, NO_CLAUDE,
                 "grouping failed in 1 of 2 projects, check failed in 2 of 2 projects"))
        for row, (case, gamma, grouped, told) in enumerate(rows):
            with self.subTest(case):
                env = self.grouping("gamma", "gone", "delta", "beta", gamma=gamma, delta=to_check(INPUT), beta=None)
                env["HARNESS_CLAUDE"] = os.path.join(self.tmp, "no-such-claude")
                text = self.by_hand(env)
                p = (self.run_here if row else self.run_tool)("--scheduled", **env)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(self.digest_text(), text)
                self.assertEqual(self.messages(), [f"Harness bugs: {told}"])
                self.assertLogged(p.stdout, p.stderr, gamma=(grouped, NO_CLAUDE), delta=(NOT_DUE, NO_CLAUDE))

    def test_a_hanging_check_does_not_stop_the_next(self):
        hung = os.path.join(self.tmp, "hung")
        env = self.grouping("gamma", "delta", gamma=to_check(STEP), delta=to_check(INPUT), during=[HANG, hung])
        before = self.bugs_file("gamma")
        self.assertEqual(getattr(load_tool(), "CHECK_BUDGET", "no limit"), 2100)
        out, err = self.scheduled_here(env, CHECK_BUDGET=FIVE)
        self.assertTrue(os.path.exists(hung), "Claude never got the first project's pattern")
        # As for a grouping: HANG ends by itself only after 20 seconds, so what is gone now was stopped.
        self.assertTrue(wait_for(lambda: not self.leftovers(), timeout=3), f"still running: {self.leftovers()}")
        self.assertEqual(self.checked_titles([STEP, INPUT]), [[STEP], [INPUT]])
        self.assertEqual(self.bugs_file("gamma"), before)
        self.assertIn(CHECKED_CHANGE, self.bugs_file("delta"))
        self.assertEqual(self.messages(), ["Harness bugs: check failed in 1 of 2 projects"])
        self.assertLogged(out, err, gamma=(NOT_DUE, r"(?i)\bfailed: .*(time|limit)"), delta=(NOT_DUE, CHECKED_ONE))

    def test_six_patterns_in_one_run(self):
        names = ("alpha", "gamma", "delta", "beta")
        titles = {name: [f"Kind {n} of {name}" for n in (1, 2)] for name in names}
        every = [title for name in names for title in titles[name]]
        env = self.grouping(*names, **{name: to_check(*titles[name]) for name in names})
        two = (NOT_DUE, r"\bchecked 2\b")
        p = self.run_tool("--scheduled", **env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.checked_titles(every), [[title] for title in every[:6]])
        self.assertLogged(p.stdout, p.stderr, alpha=two, gamma=two, delta=two, beta=(NOT_DUE, OVER_LIMIT))

        # The other two have their turn in the next run, whose stdout is the JSON alone.
        p = self.run_here("--scheduled", "--json", **env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(json.loads(p.stdout)["file"], self.digest_file())
        self.assertEqual(self.checked_titles(every), [[title] for title in every])
        none = (NOT_DUE, NOTHING)
        self.assertLogged(self.digest_text(), p.stderr, alpha=none, gamma=none, delta=none, beta=two)
        self.assertEqual([x for x in self.messages() if x.startswith("Harness bugs")], [])

    def test_the_limit_counts_failed_patterns_and_what_is_left(self):
        """gamma has one pattern, so a sixth is left for beta, which has two. alpha's first answer is refused: that one
        was asked about too, and it does not keep the other from its check."""
        names = {"alpha": 2, "gamma": 1, "delta": 2, "beta": 2}
        titles = {name: [f"Kind {n} of {name}" for n in range(1, count + 1)] for name, count in names.items()}
        every = [title for name in names for title in titles[name]]
        env = self.grouping(*names, refused=every[:1], **{name: to_check(*titles[name]) for name in names})
        p = self.run_tool("--scheduled", **env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.checked_titles(every), [[title] for title in every[:6]])
        self.assertEqual(self.bugs_file("alpha").count(CHECKED_CHANGE), 1)
        self.assertLogged(p.stdout, p.stderr, alpha=(NOT_DUE, r"\bfailed: .*JSON"), gamma=(NOT_DUE, CHECKED_ONE),
                          delta=(NOT_DUE, r"\bchecked 2\b"), beta=(NOT_DUE, CHECKED_ONE))
        self.assertEqual(self.messages()[1:], ["Harness bugs: check failed in 1 of 4 projects"])

    # ------------------------------------------------------------ launchd
    def test_install_and_uninstall_launchd(self):
        plist = os.path.join(self.home, "Library", "LaunchAgents", f"{LABEL}.plist")
        uid, log = os.getuid(), os.path.join(self.state, "digest", "launchd.log")
        job_path = f"/opt/homebrew/bin:/usr/local/bin:{self.home}/.local/bin:/usr/bin:/bin"
        p = self.run_tool("--install-launchd")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("launchctl bootstrap", p.stdout)
        with open(plist, "rb") as fh:
            job = plistlib.load(fh)
        self.assertEqual(job, {
            "Label": LABEL,
            "ProgramArguments": [shutil.which("python3", path=job_path) or sys.executable, os.path.realpath(TOOL),
                                 "--scheduled"],
            "StartCalendarInterval": {"Hour": 8, "Minute": 30},
            "EnvironmentVariables": {"PATH": job_path},
            "StandardOutPath": log, "StandardErrorPath": log, "RunAtLoad": False})
        self.assertTrue(os.path.isdir(os.path.dirname(log)))
        self.assertEqual(self.lines(self.launchlog), [["launchctl", "bootout", f"gui/{uid}/{LABEL}"],
                                                      ["launchctl", "bootstrap", f"gui/{uid}", plist]])

        os.remove(self.launchlog)                                       # bootstrap fails: load -w instead
        p = self.run_tool("--install-launchd", LAUNCHCTL_FAIL="bootout,bootstrap")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("load -w", p.stdout)
        self.assertEqual(self.lines(self.launchlog)[1:], [["launchctl", "bootstrap", f"gui/{uid}", plist],
                                                          ["launchctl", "load", "-w", plist]])
        self.assertOneLineError(self.run_tool("--install-launchd", LAUNCHCTL_FAIL="bootstrap,load"),
                                "could not load it")

        os.remove(self.launchlog)
        p = self.run_tool("--uninstall-launchd")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.lines(self.launchlog), [["launchctl", "bootout", f"gui/{uid}/{LABEL}"]])
        self.assertFalse(os.path.exists(plist))
        self.assertIn(f"removed {plist}", p.stdout)
        p = self.run_tool("--uninstall-launchd", LAUNCHCTL_FAIL="bootout")    # again: nothing there, still exit 0
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("was not loaded", p.stdout)
        self.assertIn(f"no {plist} to remove", p.stdout)

        # #838: once a release is published the program is the link's, whichever file ran; the rest stays
        linked = dict(job, ProgramArguments=[job["ProgramArguments"][0],
                                             launchd_support.linked(self.home, "harness-digest"),
                                             "--scheduled"])
        for how, script in launchd_support.starts(self.home, "harness-digest"):
            with self.subTest(started_from=how):
                p = run_in_process(script, ["--install-launchd"], cwd=self.tmp, env=self.env())
                self.assertEqual(p.returncode, 0, p.stderr)
                with open(plist, "rb") as fh:
                    self.assertEqual(plistlib.load(fh), linked)
        with self.subTest("a link that leads nowhere"):
            shutil.rmtree(os.path.join(self.state, "releases"))
            p = self.run_here("--install-launchd")
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(plist, "rb") as fh:
                self.assertEqual(plistlib.load(fh), job)


if __name__ == "__main__":
    unittest.main()
