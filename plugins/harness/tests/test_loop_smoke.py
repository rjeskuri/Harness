"""Tests for #423: scripts/loop_smoke.py `check` and `reset`, the deterministic half of the loop smoke run.

    python3 -m unittest discover -s plugins/harness/tests -p test_loop_smoke.py

The sandbox is a temporary clone whose origin is a local bare repository named `harness-sandbox.git`, built once for
the module and copied per test; the bare repository's main is one commit ahead of the clone, so a `git pull --ff-only`
is seen to fast-forward, offline. `gh` is the scripted fake (fakegh.py) named by HARNESS_GH (and on PATH as `gh`), so
FAKEGH_LOG holds every gh call. The clone has a pre-push hook that records to $PUSH_LOG and refuses, and the bare
repository's refs are compared before and after, so a push shows either way. The script runs from a directory that is
not a git repository. Each test's first run is a process of its own; its further rows go through
gitrepo_support.run_in_process.

#427, `run`: the real harness-board creates the ticket (its `gh issue create` reaches fakegh), and `claude` is the
fake below, named by HARNESS_CLAUDE, which records its argv, cwd, PATH, standard input, the `--settings` it got and
its pid (and, told to hang, a child's pid) to $FAKECLAUDE_LOG. HOME is a temporary folder per row.

#667, mixed providers: `run --driver H [--builder B] [--review-driver R]` asks the plugin's `harness-work driver
--stage` (here FAKE_WORK, which resolves the selections from its environment as #652's preview does, and answers
`provider-status`) before reset, and a pass needs the stages' recorded providers: the fake session and the fake Codex
dispatch write the attempts /harness:work records (#653) to the sandbox's ticket cache, each stage on the provider
their environment selects after the session's SessionStart hook (FAKECLAUDE_MODE "session" runs the real
session_brief.py and sources its CLAUDE_ENV_FILE, as a Bash call would). One sandbox lease serializes run and reset.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True

from gitrepo_support import GIT, copy_repo, make_template, run_in_process  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
SCRIPT = os.path.join(REPO, "scripts", "loop_smoke.py")
FAKEGH = os.path.join(HERE, "fakegh.py")
COMMENT = "Closed by loop smoke reset"
IDENTITY = dict(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
PRE_PUSH = '#!/bin/sh\necho "pre-push $*" >> "$PUSH_LOG"\nexit 1\n'
BOARD = os.path.join(REPO, "plugins", "harness", "bin", "harness-board")
DEFAULT_BIN = os.path.join(REPO, "plugins", "harness", "bin")
HOOK = os.path.join(REPO, "plugins", "harness", "hooks", "session_brief.py")
# The providers FAKE_WORK finds ready, as "<provider>:<purpose>" (#651): Claude and Codex for both, Gemini behind its
# gate, which a row opens by adding "gemini:review".
READY = ["claude:writer", "claude:review", "codex:writer", "codex:review"]
# The attempts a /harness:work session records (#653), shared by both fakes. "selected": each stage on the provider
# the environment selects (every stage but review on the builder, HARNESS_BUILD_DRIVER else the host; review on
# HARNESS_REVIEW_DRIVER else the builder); "host": every stage on the host, the selections never acted on; "none":
# nothing recorded. Written to the sandbox's ticket cache, ~/.claude/harness/repos/<key of the clone>/tickets/N.json.
EVIDENCE = r'''
import hashlib, json, os
from datetime import datetime, timezone
from pathlib import Path

SELECTION = ("HARNESS_DRIVER", "HARNESS_BUILD_DRIVER", "HARNESS_REVIEW_DRIVER", "HARNESS_SESSION_PROJECT")
FIRST_REVIEWER = {"claude": "codex", "codex": "claude", "gemini": "claude"}
ROUTES = {"claude": ("opus", None), "codex": ("gpt-6.2-sol", "high"), "gemini": ("gemini-3-pro", None)}


def write_evidence(ticket, env, how):
    if how == "none":
        return
    host = (env.get("HARNESS_DRIVER") or "").strip() or "claude"
    builder = (env.get("HARNESS_BUILD_DRIVER") or "").strip() or host
    review = (env.get("HARNESS_REVIEW_DRIVER") or "").strip()
    reviewer = builder if not review else FIRST_REVIEWER[builder] if review == "auto" else review
    if how == "host":
        builder = reviewer = host
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    attempts = []
    for stage, provider in (("tests", builder), ("code", builder), ("review", reviewer)):
        tier, effort = ROUTES[provider]
        entry = {"stage": stage, "tier": tier, "effort": effort, "result": "pass", "at": at}
        if provider == "codex":
            entry["driver"] = "codex"
        entry.update(provider=provider, observed_model=None)
        attempts.append(entry)
    key = hashlib.sha1(os.path.realpath(os.getcwd()).encode("utf-8")).hexdigest()[:12]
    path = Path(os.environ["HOME"], ".claude", "harness", "repos", key, "tickets", f"{ticket}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        cache = json.loads(path.read_text())
    except (OSError, ValueError):
        cache = {"number": ticket}
    cache["attempts"] = attempts
    path.write_text(json.dumps(cache))
'''
RESULT_MARK = "fakeclaude-result-7c1e"
NOT_READY = ("not ready, and not in progress with an ended run to redispatch, nor in review with one that "
             "ended before the land")
SMOKE_WITH_FAKE_CLOCK = """
import os, runpy, sys, time
from pathlib import Path
from types import SimpleNamespace

elapsed = 0

def sleep(seconds):
    global elapsed
    elapsed += seconds
    assert elapsed <= 120, "readiness retry exceeded two simulated minutes"

sys.argv = sys.argv[1:]
main = runpy.run_path(sys.argv[0])["main"]
main.__globals__["time"] = SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep,
                                          mktime=time.mktime, strptime=time.strptime)
try:
    sys.exit(main())
finally:
    Path(os.environ["HOME"], "smoke.elapsed").write_text(str(elapsed))
"""
FAKE_CLAUDE = r'''
import json, os, select, subprocess, sys, time
from pathlib import Path
argv = sys.argv[1:]
try:
    ready, _, _ = select.select([0], [], [], 0.3)
    stdin = ("eof" if os.read(0, 1) == b"" else "data") if ready else "open"
except (OSError, ValueError):
    stdin = "closed"
settings = None
if "--settings" in argv and argv.index("--settings") + 1 < len(argv):
    value = argv[argv.index("--settings") + 1]
    if os.path.isfile(value):
        with open(value, encoding="utf-8") as fh:
            value = fh.read()
    settings = value
record = {"argv": argv, "cwd": os.getcwd(), "path": os.environ.get("PATH", ""), "stdin": stdin,
          "settings": settings, "pid": os.getpid()}
# The session's environment: the process's, with the --settings env overlaid as Claude Code does.
session = dict(os.environ)
try:
    session.update(json.loads(settings or "{}").get("env") or {})
except (ValueError, AttributeError):
    pass
if os.environ.get("FAKECLAUDE_MODE") == "session":
    # SessionStart: the sandbox's session_brief hook, then its CLAUDE_ENV_FILE sourced, as every Bash call of the
    # session sources it: what /harness:work's harness-work calls see.
    env_file = Path(os.environ["HOME"]) / "session.env"
    env_file.write_text("")
    event = {"cwd": os.getcwd(), "hook_event_name": "SessionStart", "source": "startup"}
    subprocess.run([sys.executable, os.environ["FAKECLAUDE_HOOK"]], input=json.dumps(event), text=True,
                   env=dict(session, CLAUDE_PROJECT_DIR=os.getcwd(), CLAUDE_ENV_FILE=str(env_file)),
                   stdout=subprocess.DEVNULL, check=True)
    session = json.loads(subprocess.check_output(
        ["/bin/bash", "-c", '. "$1" && shift && exec "$@"', "bash", str(env_file), sys.executable, "-c",
         "import json, os; print(json.dumps(dict(os.environ)))"], env=session, text=True))
record["selection"] = {key: session.get(key) for key in SELECTION}
if os.environ.get("FAKECLAUDE_MODE") == "gpt-status":
    # Simulate Claude starting the plugin hook and sourcing its exports in a Bash tool call.
    plugin = Path(argv[argv.index("--plugin-dir") + 1])
    env_file = Path(os.environ["HOME"]) / "bash.env"
    env_file.touch()
    env = dict(os.environ)
    if settings:
        env.update(json.loads(settings).get("env", {}))
    event = {"cwd": os.getcwd(), "hook_event_name": "SessionStart", "source": "startup"}
    hook_env = dict(env, CLAUDE_PROJECT_DIR=os.getcwd(), CLAUDE_ENV_FILE=str(env_file))
    subprocess.run([sys.executable, str(plugin / "hooks" / "session_brief.py")],
                   input=json.dumps(event), text=True, env=hook_env, stdout=subprocess.DEVNULL, check=True)
    status = subprocess.check_output(
        ["/bin/bash", "-c", '. "$1" && shift && exec "$@"', "bash", str(env_file),
         sys.executable, str(plugin / "bin" / "harness-pr"), "gpt-status", "--json"], env=env, text=True)
    record["gpt_status"] = json.loads(status)
hang = os.environ.get("FAKECLAUDE_MODE") == "hang"
if hang:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    record["child"] = child.pid
with open(os.environ["FAKECLAUDE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\n")
if hang:
    time.sleep(30)
prompt = argv[argv.index("-p") + 1] if "-p" in argv and argv.index("-p") + 1 < len(argv) else ""
if prompt.startswith("/harness:work "):
    write_evidence(int(prompt.split()[-1]), session, os.environ.get("FAKECLAUDE_EVIDENCE") or "selected")
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "MARK"}), flush=True)
'''.replace("MARK", RESULT_MARK)
FAKE_CLAUDE = EVIDENCE + FAKE_CLAUDE

FAKE_WORK = EVIDENCE + r"""
import json, os, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path
argv = sys.argv[1:]
folder = Path(os.environ["HOME"])
mode = os.environ.get("FAKEWORK_MODE") or "ended"
calls = folder / "work.calls"
with calls.open("a") as log:
    print(json.dumps([argv, os.getcwd(), os.environ.get("HARNESS_DRIVER"), os.environ["PATH"]]), file=log)
# what each call saw: its selections, how many gh calls the run had made, and the clone's branch (reset switches main)
try:
    with open(os.environ["FAKEGH_LOG"], encoding="utf-8") as gh_log:
        gh_calls = sum(1 for line in gh_log if line.strip())
except (KeyError, OSError):
    gh_calls = 0
branch = subprocess.run(["git", "symbolic-ref", "--short", "-q", "HEAD"], capture_output=True, text=True).stdout
with (folder / "work.seen").open("a") as log:
    print(json.dumps({"argv": argv, "selection": {key: os.environ.get(key) for key in SELECTION},
                      "gh_calls": gh_calls, "branch": branch.strip()}), file=log)

# The plugin's provider state: FAKEWORK_READY the ready "<provider>:<purpose>" pairs, FAKEWORK_HOLD the providers
# held by a usage limit, FAKEWORK_RESOLVE "older" a plugin that never reads HARNESS_BUILD_DRIVER/HARNESS_REVIEW_DRIVER.
READY = set(json.loads(os.environ.get("FAKEWORK_READY") or "[]"))
HELD = {p for p in (os.environ.get("FAKEWORK_HOLD") or "").split(",") if p}
PRIORITY = {"claude": ("codex", "gemini"), "codex": ("claude", "gemini"), "gemini": ("claude", "codex")}


def setting(name):
    return (os.environ.get(name) or "").strip()


def status(provider, purpose):
    if provider in HELD:
        return False, f"the {provider} budget is exhausted until 15:00 (usage limit)"
    if f"{provider}:{purpose}" not in READY:
        return False, f"{provider} {purpose} capability is unverified"
    return True, f"{provider} is ready for {purpose}"


if argv[0] == "driver":
    host = setting("HARNESS_DRIVER") or "claude"
    if "--stage" not in argv:
        print(json.dumps({"driver": host, "from": "environment" if setting("HARNESS_DRIVER") else "default",
                          "value": setting("HARNESS_DRIVER") or None, "problem": None}))
        sys.exit(0)
    older = os.environ.get("FAKEWORK_RESOLVE") == "older"
    builder = host if older else setting("HARNESS_BUILD_DRIVER") or host
    review = "" if older else setting("HARNESS_REVIEW_DRIVER")
    reviewer, skipped, problem = (None if review else builder), [], None
    for provider in (PRIORITY[builder] if review == "auto" else (review,)) if review else ():
        if provider == builder:
            skipped.append({"provider": provider, "reason": "the builder's family"})
            continue
        ready, why = status(provider, "review")
        if ready:
            reviewer = provider
            break
        skipped.append({"provider": provider, "reason": why})
    if review and reviewer is None:
        problem = "no independent reviewer: " + "; ".join(f"{s['provider']}: {s['reason']}" for s in skipped)
    print(json.dumps({"stage": argv[argv.index("--stage") + 1], "ticket": None, "host": host, "builder": builder,
                      "reviewer": reviewer, "independent_required": bool(review), "satisfied": problem is None,
                      "skipped": skipped, "problem": problem,
                      "source": {"host": "environment", "builder": "environment", "reviewer": "environment"}}))
    sys.exit(1 if problem else 0)
if argv[0] == "provider-status":
    provider, purpose = argv[1], argv[argv.index("--purpose") + 1]
    ready, why = status(provider, purpose)
    print(json.dumps({"provider": provider, "purpose": purpose, "ready": ready, "reason": why, "consent": True,
                      "availability": True,
                      "capability": "verified" if f"{provider}:{purpose}" in READY else "unverified",
                      "hold": {"budget": provider, "exhausted": provider in HELD, "exhausted_until": None,
                               "reason": "usage limit" if provider in HELD else None}}))
    sys.exit(0)
if argv[0] not in ("dispatch", "runs"):
    sys.exit(2)
ticket = int(argv[argv.index("--sweep-ticket") + 1])
run_id = f"smoke-{ticket}-test"
record = {"ticket": ticket, "driver": "codex", "repo": os.getcwd(), "id": run_id,
          "started_at": datetime.now(timezone.utc).isoformat(),
          "pid": int(os.environ["FAKEWORK_PID"]), "ended_at": None}
if argv[0] == "dispatch":
    replies = json.loads(os.environ["FAKEWORK_DISPATCH_SKIPS"])
    skipped = []
    if replies:
        dispatch_count = sum(json.loads(line)[0][0] == "dispatch" for line in calls.read_text().splitlines())
        skipped = replies[min(dispatch_count, len(replies)) - 1]
    launched = [] if skipped or mode == "skipped" else [record]
    if mode == "stale-pid":
        record["started_at"] = "2000-01-01T00:00:00+00:00"
    if launched:
        runs = folder / ".claude" / "harness" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / (run_id + ".json")).write_text(json.dumps(record))
        # the dispatched Codex session's stages, recorded on the providers its environment selects
        write_evidence(ticket, os.environ, os.environ.get("FAKEWORK_EVIDENCE") or "selected")
    if mode == "dispatch-hang":
        time.sleep(30)
    print(json.dumps({"venue": "codex", "driver": "codex", "launched": launched,
                      "failed": [], "skipped": skipped}))
elif argv[0] == "runs":
    if mode == "poll-hang":
        time.sleep(30)
    ended = dict(record, ended_at="2026-01-01T00:00:00Z")
    rows = [dict(ended, repo="/elsewhere"), dict(ended, id="different-run")]
    if mode == "ended" and (folder / "first-sweep").exists():
        record = ended
    (folder / "first-sweep").touch()
    print(json.dumps(rows + [record]))
else:
    sys.exit(2)
"""

MOD = {}


def executable(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def base_env(home):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GIT_", "HARNESS_", "FAKEGH_", "CLAUDE_"))}
    paths = [MOD.get("fakebin", "")] + [os.path.dirname(GIT), "/usr/bin", "/bin"]
    env.update(IDENTITY, HOME=home, PATH=os.pathsep.join(p for p in paths if p), GIT_CONFIG_NOSYSTEM="1",
               GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file")
    return env


def git(env, *args, cwd=None):
    p = subprocess.run([GIT, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {p.stderr}")
    return p.stdout.strip()


def setUpModule():
    root = os.path.realpath(tempfile.mkdtemp(prefix="harness-loop-smoke-tpl-"))
    MOD["root"] = root
    MOD["fakebin"] = os.path.join(root, "fakebin")
    executable(os.path.join(MOD["fakebin"], "gh"), f'#!/bin/sh\nexec "{sys.executable}" "{FAKEGH}" "$@"\n')
    home = os.path.join(root, "home")
    os.makedirs(home)
    env = base_env(home)
    seed = os.path.join(root, "seed")
    make_template(seed, env)
    tpl = os.path.join(root, "tpl")
    bare = os.path.join(tpl, "remote", "harness-sandbox.git")
    clone = os.path.join(tpl, "harness-sandbox")
    git(env, "clone", "-q", "--bare", seed, bare)
    git(env, "clone", "-q", bare, clone)
    git(env, "-C", clone, "config", "gc.auto", "0")
    git(env, "-C", clone, "config", "maintenance.auto", "false")
    executable(os.path.join(clone, ".git", "hooks", "pre-push"), PRE_PUSH)
    # origin's main moves one commit past the clone, so a pull has something to fast-forward
    with open(os.path.join(seed, "NEXT.md"), "w", encoding="utf-8") as fh:
        fh.write("next\n")
    git(env, "-C", seed, "add", "NEXT.md")
    git(env, "-C", seed, "commit", "-q", "-m", "Next")
    git(env, "-C", seed, "push", "-q", bare, "main")
    MOD["tpl"] = tpl
    # #427: the fake claude, and a plugin folder whose bin/ has a harness-board that runs the real one
    MOD["claude"] = executable(os.path.join(root, "fakeclaude", "claude"), f"#!{sys.executable}\n" + FAKE_CLAUDE)
    MOD["plugin"] = os.path.join(root, "plugin")
    executable(os.path.join(MOD["plugin"], "bin", "harness-work"), f"#!{sys.executable}\n" + FAKE_WORK)
    executable(os.path.join(MOD["plugin"], "bin", "harness-board"),
               f'#!/bin/sh\nexec "{sys.executable}" "{BOARD}" "$@"\n')


def tearDownModule():
    shutil.rmtree(MOD.get("root", ""), True)


class SandboxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="harness-loop-smoke-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.cwd = os.path.join(self.tmp, "cwd")
        os.makedirs(self.home)
        os.makedirs(self.cwd)
        self.scenario_path = os.path.join(self.tmp, "scenario.json")
        self.log = os.path.join(self.tmp, "gh.log")
        self.push_log = os.path.join(self.tmp, "push.log")
        self.ran_a_process = False
        self.count = 0

    # ----------------------------------------------------------- fixtures
    def env(self):
        env = base_env(self.home)
        env.update(HARNESS_GH=os.path.join(MOD["fakebin"], "gh"), FAKEGH_SCENARIO=self.scenario_path,
                   FAKEGH_LOG=self.log, PUSH_LOG=self.push_log, GIT_CEILING_DIRECTORIES=self.tmp)
        return env

    def git(self, *args):
        return git(self.env(), *args)

    def sandbox(self, origin=None):
        """A fresh copy of the template: (clone, bare). origin None: the copied bare harness-sandbox.git."""
        self.count += 1
        base = os.path.join(self.tmp, f"s{self.count}")
        bare = os.path.join(base, "remote", "harness-sandbox.git")
        clone = os.path.join(base, "harness-sandbox")
        copy_repo(os.path.join(MOD["tpl"], "remote", "harness-sandbox.git"), bare)
        copy_repo(os.path.join(MOD["tpl"], "harness-sandbox"), clone)
        self.git("-C", clone, "remote", "set-url", "origin", origin or bare)
        return clone, bare

    def worktree(self, clone, path, branch, commit=False, dirty=False):
        self.git("-C", clone, "worktree", "add", "-q", "-b", branch, path)
        if commit:
            with open(os.path.join(path, "work.md"), "w", encoding="utf-8") as fh:
                fh.write(branch + "\n")
            self.git("-C", path, "add", "work.md")
            self.git("-C", path, "commit", "-q", "-m", "work on " + branch)
        if dirty:
            with open(os.path.join(path, "scratch.txt"), "w", encoding="utf-8") as fh:
                fh.write("untracked\n")

    def scenario(self, calls, default=None):
        data = {"calls": calls}
        if default is not None:
            data["default"] = default
        with open(self.scenario_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        for leftover in (self.scenario_path + ".state.json", self.log, self.push_log):
            if os.path.exists(leftover):
                os.unlink(leftover)

    def run_script(self, *args):
        if self.ran_a_process and os.path.exists(SCRIPT):
            return run_in_process(SCRIPT, args, cwd=self.cwd, env=self.env())
        self.ran_a_process = True
        return subprocess.run([sys.executable, SCRIPT, *args], cwd=self.cwd, env=self.env(),
                              capture_output=True, text=True, timeout=120)

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def branches(self, clone):
        return set(self.git("-C", clone, "for-each-ref", "--format=%(refname:short)", "refs/heads/").split())

    def refs(self, bare):
        return self.git("-C", bare, "for-each-ref", "--format=%(refname) %(objectname)")

    def pushes(self):
        if not os.path.exists(self.push_log):
            return ""
        with open(self.push_log, encoding="utf-8") as fh:
            return fh.read()


def numbers(argv):
    return {int(tok) for tok in argv if tok.isdigit()}


# ---------------------------------------------------------------------------------------------- check

class CheckRow:
    """ticket, the issue's state, the PR list, how the worktree side is set up, and the expected (issue, pr, worktree)."""

    def __init__(self, name, ticket, state, prs, setup, expect):
        self.name, self.ticket, self.state, self.prs, self.setup, self.expect = name, ticket, state, prs, setup, expect


CHECK_ROWS = [
    # all hold; decoys: an open PR and a worktree of t/77-*, a closed earlier PR of t/7-*
    CheckRow("all pass", 7, "CLOSED",
             [{"number": 70, "state": "OPEN", "headRefName": "t/77-other"},
              {"number": 8, "state": "MERGED", "headRefName": "t/7-loop-smoke"},
              {"number": 6, "state": "CLOSED", "headRefName": "t/7-earlier"}],
             "decoy77", (True, True, True)),
    CheckRow("issue open", 12, "OPEN",
             [{"number": 13, "state": "MERGED", "headRefName": "t/12-loop-smoke"}],
             None, (False, True, True)),
    # t/7-* only closed; merged ones are of t/77-* and x/7-*
    CheckRow("pr not merged", 7, "CLOSED",
             [{"number": 8, "state": "CLOSED", "headRefName": "t/7-loop-smoke"},
              {"number": 78, "state": "MERGED", "headRefName": "t/77-other"},
              {"number": 79, "state": "MERGED", "headRefName": "x/7-loop-smoke"}],
             None, (True, False, True)),
    CheckRow("worktree in .claude/worktrees", 12, "CLOSED",
             [{"number": 13, "state": "MERGED", "headRefName": "t/12-loop-smoke"}],
             "registered", (True, True, False)),
    CheckRow("worktree elsewhere", 7, "CLOSED",
             [{"number": 8, "state": "MERGED", "headRefName": "t/7-loop-smoke"}],
             "elsewhere", (True, True, False)),
    CheckRow("leftover folder only", 7, "CLOSED",
             [{"number": 8, "state": "MERGED", "headRefName": "t/7-loop-smoke"}],
             "folder", (True, True, False)),
]


class Check(SandboxTest):
    def prepare(self, row):
        clone, _ = self.sandbox()
        n = row.ticket
        wt = os.path.join(clone, ".claude", "worktrees")
        if row.setup == "decoy77":
            self.worktree(clone, os.path.join(wt, "t-77-other"), "t/77-other")
        elif row.setup == "registered":
            self.worktree(clone, os.path.join(wt, f"t-{n}-loop-smoke"), f"t/{n}-loop-smoke")
        elif row.setup == "elsewhere":
            self.worktree(clone, os.path.join(self.tmp, f"elsewhere-{self.count}"), f"t/{n}-loop-smoke")
        elif row.setup == "folder":
            os.makedirs(os.path.join(wt, f"t-{n}-loop-smoke"))
        self.scenario([
            {"match": ["issue", "view", str(n)], "stdout_json": {"state": row.state, "number": n}},
            {"match": ["pr", "list"], "stdout_json": row.prs},
        ], default={"stdout": "", "exit": 0})
        return clone

    def test_check_passes_only_when_issue_closed_pr_merged_and_worktree_gone(self):
        for row in CHECK_ROWS:
            with self.subTest(row.name):
                clone = self.prepare(row)
                n = row.ticket
                all_ok = all(row.expect)
                p = self.run_script("check", "--sandbox", clone, "--ticket", str(n))
                lines = [line for line in p.stdout.splitlines() if line.strip()]
                self.assertEqual(p.returncode, 0 if all_ok else 1, p.stdout + p.stderr)
                self.assertEqual(len(lines), 3, p.stdout)
                for line, ok in zip(lines, row.expect):
                    self.assertTrue(line.startswith("ok " if ok else "FAIL "), (row.expect, lines))
                if row.expect[0]:
                    self.assertIn(f"#{n}", lines[0])
                if row.expect[1]:
                    merged = [pr["number"] for pr in row.prs
                              if pr["state"] == "MERGED" and pr["headRefName"].startswith(f"t/{n}-")]
                    self.assertIn(f"#{merged[0]}", lines[1])

                p = self.run_script("check", "--sandbox", clone, "--ticket", str(n), "--json")
                self.assertEqual(p.returncode, 0 if all_ok else 1, p.stdout + p.stderr)
                data = json.loads(p.stdout)
                self.assertEqual(data["ticket"], n)
                self.assertIs(data["ok"], all_ok)
                self.assertEqual([c["name"] for c in data["checks"]], ["issue", "pr", "worktree"])
                self.assertEqual(tuple(c["ok"] for c in data["checks"]), row.expect)
                for c in data["checks"]:
                    self.assertIsInstance(c["ok"], bool)
                    self.assertIsInstance(c["detail"], str)
                    self.assertTrue(c["detail"])


# ---------------------------------------------------------------------------------------------- reset

ISSUES = [
    {"number": 5, "title": "Loop smoke 2026-11-23"},
    {"number": 6, "title": "Loop smoke: second run"},
    {"number": 9, "title": "Fix the Loop smoke docs"},      # the search finds it; the title does not start so
]
OPEN_PRS = [
    {"number": 15, "state": "OPEN", "headRefName": "t/5-loop-smoke"},
    {"number": 16, "state": "OPEN", "headRefName": "t/6-loop-smoke"},
    {"number": 19, "state": "OPEN", "headRefName": "t/9-docs"},
    {"number": 55, "state": "OPEN", "headRefName": "t/55-other"},  # t/55-* is not t/5-*
]
READS = (("issue", "list"), ("issue", "view"), ("pr", "list"), ("pr", "view"), ("issue", "status"), ("pr", "status"))


class Reset(SandboxTest):
    def prepare(self, fail_pr=None):
        clone, bare = self.sandbox()
        wt = os.path.join(clone, ".claude", "worktrees")
        self.git("-C", clone, "switch", "-q", "-c", "side")
        # #5: a worktree with an unmerged commit and an untracked file; #6: a local branch only
        self.worktree(clone, os.path.join(wt, "t-5-loop-smoke"), "t/5-loop-smoke", commit=True, dirty=True)
        self.git("-C", clone, "branch", "t/6-loop-smoke", "main")
        self.worktree(clone, os.path.join(wt, "t-9-docs"), "t/9-docs")
        self.worktree(clone, os.path.join(wt, "t-55-other"), "t/55-other")
        calls = [
            {"match": ["issue", "list"], "stdout_json": ISSUES},
            {"match": ["pr", "list"], "stdout_json": OPEN_PRS},
        ]
        if fail_pr is not None:
            calls.insert(0, {"contains": ["pr", "close", str(fail_pr)], "stderr": "HTTP 502\n", "exit": 1})
        self.scenario(calls, default={"stdout": "", "exit": 0})
        return clone, bare, wt

    def mutating(self):
        return [c for c in self.calls() if tuple(c["argv"][:2]) not in READS]

    def closed(self, kind):
        return [c["argv"] for c in self.calls() if c["argv"][:2] == [kind, "close"]]

    def test_reset_closes_only_loop_smoke_issues_and_their_prs_and_worktrees(self):
        clone, bare, wt = self.prepare()
        remote_main = self.git("-C", bare, "rev-parse", "main")
        bare_refs = self.refs(bare)

        p = self.run_script("reset", "--sandbox", clone)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(p.stdout.strip(), "one line per action")

        # gh: only #5 and #6 and their PRs #15 and #16 are touched
        touched = set()
        for c in self.mutating():
            touched |= numbers(c["argv"])
        self.assertEqual(touched, {5, 6, 15, 16}, self.mutating())
        issue_closes = self.closed("issue")
        self.assertEqual(set().union(*map(numbers, issue_closes)) if issue_closes else set(), {5, 6})
        pr_closes = self.closed("pr")
        self.assertEqual(set().union(*map(numbers, pr_closes)) if pr_closes else set(), {15, 16})
        for argv in pr_closes:
            self.assertIn("--delete-branch", argv)
        for n in (5, 6):
            said = [c for c in self.calls() if c["argv"][:2] in (["issue", "close"], ["issue", "comment"])
                    and n in numbers(c["argv"]) and (COMMENT in " ".join(c["argv"]) or COMMENT in c["stdin"])]
            self.assertTrue(said, f"no `{COMMENT}` comment on #{n}")

        # git: #5's worktree and both branches gone; the decoys stay
        self.assertFalse(os.path.exists(os.path.join(wt, "t-5-loop-smoke")))
        self.assertTrue(os.path.isdir(os.path.join(wt, "t-9-docs")))
        self.assertTrue(os.path.isdir(os.path.join(wt, "t-55-other")))
        heads = self.branches(clone)
        self.assertNotIn("t/5-loop-smoke", heads)
        self.assertNotIn("t/6-loop-smoke", heads)
        self.assertTrue({"t/9-docs", "t/55-other", "side", "main"} <= heads, heads)
        porcelain = self.git("-C", clone, "worktree", "list", "--porcelain")
        self.assertNotIn("refs/heads/t/5-", porcelain)

        # on main, fast-forwarded to origin's main, and nothing pushed
        self.assertEqual(self.git("-C", clone, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(self.git("-C", clone, "rev-parse", "HEAD"), remote_main)
        self.assertEqual(self.pushes(), "")
        self.assertEqual(self.refs(bare), bare_refs)

        # a failed action exits 1 and the rest still run
        clone, bare, wt = self.prepare(fail_pr=15)
        remote_main = self.git("-C", bare, "rev-parse", "main")
        p = self.run_script("reset", "--sandbox", clone)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn([16], [sorted(numbers(a)) for a in self.closed("pr")])
        self.assertIn(6, set().union(*map(numbers, self.closed("issue"))) if self.closed("issue") else set())
        self.assertNotIn("t/6-loop-smoke", self.branches(clone))
        self.assertEqual(self.git("-C", clone, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(self.git("-C", clone, "rev-parse", "HEAD"), remote_main)
        self.assertEqual(self.pushes(), "")


# ---------------------------------------------------------------------------------------------- guard

class Guard(SandboxTest):
    ALL_PASS = [
        {"match": ["issue", "view", "7"], "stdout_json": {"state": "CLOSED"}},
        {"match": ["pr", "list"], "stdout_json": [{"number": 8, "state": "MERGED", "headRefName": "t/7-loop-smoke"}]},
        {"match": ["issue", "list"], "stdout_json": [{"number": 5, "title": "Loop smoke 2026-11-23"}]},
    ]

    def test_a_clone_whose_origin_is_not_the_sandbox_is_refused_untouched(self):
        harness_bare = os.path.join(self.tmp, "remote", "Harness.git")
        copy_repo(os.path.join(MOD["tpl"], "remote", "harness-sandbox.git"), harness_bare)
        refused = [
            harness_bare,
            "git@github.com:rjeskuri/Harness.git",
            "https://github.com/rjeskuri/harness-sandbox-old.git",
            None,  # a folder that is not a git clone
        ]
        for origin in refused:
            with self.subTest(origin=origin or "not a clone"):
                if origin is None:
                    clone = os.path.join(self.tmp, "plain")
                    os.makedirs(clone, exist_ok=True)
                else:
                    clone, _ = self.sandbox(origin)
                    self.git("-C", clone, "switch", "-q", "-c", "side")
                    wt = os.path.join(clone, ".claude", "worktrees", "t-5-loop-smoke")
                    self.worktree(clone, wt, "t/5-loop-smoke")
                    before = (self.git("-C", clone, "rev-parse", "HEAD"), self.branches(clone),
                              self.git("-C", clone, "worktree", "list", "--porcelain"))
                for args in (("check", "--sandbox", clone, "--ticket", "7"), ("reset", "--sandbox", clone)):
                    self.scenario(self.ALL_PASS, default={"stdout": "", "exit": 0})
                    p = self.run_script(*args)
                    self.assertEqual(p.returncode, 2, (args, p.stdout, p.stderr))
                    self.assertEqual(len((p.stdout + p.stderr).strip().splitlines()), 1, p.stdout + p.stderr)
                    self.assertEqual(self.calls(), [], args)
                    self.assertEqual(self.pushes(), "")
                    if origin is not None:
                        self.assertEqual(self.git("-C", clone, "symbolic-ref", "--short", "HEAD"), "side")
                        after = (self.git("-C", clone, "rev-parse", "HEAD"), self.branches(clone),
                                 self.git("-C", clone, "worktree", "list", "--porcelain"))
                        self.assertEqual(after, before)
                        self.assertTrue(os.path.isdir(wt))

        # the same clone with a harness-sandbox origin, in any URL form, gets past the guard and calls gh
        for origin in ("git@github.com:rjeskuri/harness-sandbox.git", "https://github.com/rjeskuri/harness-sandbox",
                       None):
            with self.subTest(accepted=origin or "local harness-sandbox.git"):
                clone, _ = self.sandbox(origin)
                self.scenario(self.ALL_PASS, default={"stdout": "", "exit": 0})
                p = self.run_script("check", "--sandbox", clone, "--ticket", "7")
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertTrue(self.calls())
        clone, _ = self.sandbox()
        self.scenario([{"match": ["issue", "list"], "stdout_json": []}], default={"stdout": "", "exit": 0})
        p = self.run_script("reset", "--sandbox", clone)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(self.calls())


# ---------------------------------------------------------------------------------------------- run (#427)

def after(argv, flag):
    """The token after `flag` in argv, else None."""
    return argv[argv.index(flag) + 1] if flag in argv and argv.index(flag) + 1 < len(argv) else None


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    p = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
    state = p.stdout.strip()
    return bool(state) and not state.startswith("Z")


class Run(SandboxTest):
    def setUp(self):
        super().setUp()
        self.claude_log = os.path.join(self.tmp, "claude.log")
        self.claude = MOD["claude"]
        self.mode = ""
        self.work_mode = "ended"
        self.work_pid = 0
        self.dispatch_skips = []
        self.ps_bin = None
        self.homes = 0
        self.plugin_says()
        self.evidence = "selected"
        self.caller = {}

    def plugin_says(self, ready=READY, hold="", resolve=""):
        """FAKE_WORK's provider state: the ready pairs, the providers under a usage-limit hold, "older" or not."""
        self.ready, self.hold, self.resolve = list(ready), hold, resolve

    def env(self):
        env = super().env()
        if self.ps_bin:
            env["PATH"] = os.pathsep.join([self.ps_bin, env["PATH"]])
        env.update(FAKEWORK_MODE=self.work_mode, FAKEWORK_PID=str(self.work_pid),
                   FAKEWORK_DISPATCH_SKIPS=json.dumps(self.dispatch_skips), FAKEWORK_READY=json.dumps(self.ready),
                   FAKEWORK_HOLD=self.hold, FAKEWORK_RESOLVE=self.resolve, FAKEWORK_EVIDENCE=self.evidence)
        env.update(HARNESS_CLAUDE=self.claude, FAKECLAUDE_LOG=self.claude_log, FAKECLAUDE_MODE=self.mode,
                   FAKECLAUDE_EVIDENCE=self.evidence, FAKECLAUDE_HOOK=HOOK)
        env.update(self.caller)          # the caller's own session environment, when a row gives one
        return env

    def on_side(self, clone):
        """The clone as an earlier run can leave it: on a side branch, with a Loop smoke worktree; its state."""
        self.git("-C", clone, "switch", "-q", "-c", "side")
        self.worktree(clone, os.path.join(clone, ".claude", "worktrees", "t-5-loop-smoke"), "t/5-loop-smoke")
        return self.clone_state(clone)

    def clone_state(self, clone):
        return (self.git("-C", clone, "symbolic-ref", "--short", "HEAD"), self.git("-C", clone, "rev-parse", "HEAD"),
                self.branches(clone), self.git("-C", clone, "worktree", "list", "--porcelain"),
                os.path.isdir(os.path.join(clone, ".claude", "worktrees", "t-5-loop-smoke")))

    def seen(self):
        """What each harness-work call of the plugin saw (FAKE_WORK's work.seen), in order."""
        path = os.path.join(self.home, "work.seen")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def fresh_home(self):
        self.homes += 1
        self.home = os.path.join(self.tmp, f"home{self.homes}")
        os.makedirs(self.home)

    def run_scenario(self, n, issue_state="CLOSED"):
        """gh for one run: reset finds an earlier open Loop smoke issue #5, `issue create` makes #n, and check sees
        #n as issue_state with a merged PR from t/n-loop-smoke."""
        self.scenario([
            {"match": ["issue", "create"], "stdout": f"https://github.com/rjeskuri/harness-sandbox/issues/{n}\n"},
            {"match": ["issue", "list"], "stdout_json": [{"number": 5, "title": "Loop smoke 2026-11-01"}]},
            {"match": ["issue", "view", str(n)], "stdout_json": {"state": issue_state, "number": n}},
            {"match": ["pr", "list"], "stdout_json": [{"number": n + 100, "state": "MERGED",
                                                       "headRefName": f"t/{n}-loop-smoke"}]},
        ], default={"stdout": "", "exit": 0})
        if os.path.exists(self.claude_log):
            os.unlink(self.claude_log)

    def run_real(self, *args):
        """The script as its own process, its standard input a pipe held open for the whole run (so a launched
        session that inherits it, rather than getting a closed one, is seen to)."""
        self.ran_a_process = True
        out_path, err_path = os.path.join(self.tmp, "run.out"), os.path.join(self.tmp, "run.err")
        with open(out_path, "w") as out, open(err_path, "w") as err:
            p = subprocess.Popen([sys.executable, SCRIPT, *args], cwd=self.cwd, env=self.env(),
                                 stdin=subprocess.PIPE, stdout=out, stderr=err)
            try:
                code = p.wait(timeout=120)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
                p.stdin.close()
        with open(out_path) as fh_out, open(err_path) as fh_err:
            return types.SimpleNamespace(returncode=code, stdout=fh_out.read(), stderr=fh_err.read())

    def launches(self):
        if not os.path.exists(self.claude_log):
            return []
        with open(self.claude_log, encoding="utf-8") as fh:
            found = [json.loads(line) for line in fh if line.strip()]
        for rec in found:
            for pid in (rec.get("pid"), rec.get("child")):
                if pid:
                    self.addCleanup(self.kill_quietly, pid)
        return found

    @staticmethod
    def kill_quietly(pid):
        try:
            os.kill(pid, 9)
        except OSError:
            pass

    def creates(self):
        return [c["argv"] for c in self.calls() if c["argv"][:2] == ["issue", "create"]]

    def lines(self, p):
        return [line for line in (p.stdout + p.stderr).splitlines() if line.strip()]

    def assert_one_ticket_and_launch(self, p, n, clone):
        """One `Loop smoke <UTC stamp>` task created (S, low, ready) and one claude -p "/harness:work n" launched
        from the sandbox; the launch record."""
        creates = self.creates()
        self.assertEqual(len(creates), 1, (self.calls(), p.stdout, p.stderr))
        title = after(creates[0], "--title")
        self.assertTrue(title and title.startswith("Loop smoke "), title)
        self.assertIn(str(datetime.now(timezone.utc).year), title)
        labels = {creates[0][i + 1] for i, tok in enumerate(creates[0][:-1]) if tok == "--label"}
        self.assertTrue({"task", "status:ready", "size:S", "risk:low"} <= labels, creates[0])
        launches = self.launches()
        self.assertEqual(len(launches), 1, (launches, p.stdout, p.stderr))
        argv = launches[0]["argv"]
        self.assertIn("-p", argv)
        self.assertIn(f"/harness:work {n}", argv)
        self.assertEqual(after(argv, "--permission-mode"), "auto", argv)
        self.assertEqual(after(argv, "--output-format"), "json", argv)
        self.assertEqual(os.path.realpath(launches[0]["cwd"]), os.path.realpath(clone))
        return launches[0]

    def test_run_creates_a_ticket_launches_work_and_reports_the_check(self):
        # (ticket number, the issue's state at check, run's expected exit code)
        for n, state, code in ((41, "CLOSED", 0), (7, "OPEN", 1), (263, "CLOSED", 0)):
            with self.subTest(ticket=n, state=state):
                self.fresh_home()
                clone, bare = self.sandbox()
                remote_main = self.git("-C", bare, "rev-parse", "main")
                bare_refs = self.refs(bare)
                self.run_scenario(n, state)
                first = not self.ran_a_process
                if first:
                    p = self.run_real("run", "--sandbox", clone)
                else:
                    p = self.run_script("run", "--sandbox", clone)
                self.assertEqual(p.returncode, code, p.stdout + p.stderr)

                launch = self.assert_one_ticket_and_launch(p, n, clone)
                self.assertNotIn("--plugin-dir", launch["argv"])
                self.assertEqual(os.path.realpath(launch["path"].split(os.pathsep)[0]), os.path.realpath(DEFAULT_BIN))
                if first:
                    self.assertIn(launch["stdin"], ("eof", "closed"), "the session's standard input is not closed")

                # reset ran first: the earlier Loop smoke issue is closed, never the new one, and main fast-forwarded
                closed = set()
                for argv in (c["argv"] for c in self.calls() if c["argv"][:2] == ["issue", "close"]):
                    closed |= numbers(argv)
                self.assertEqual(closed, {5}, self.calls())
                self.assertEqual(self.git("-C", clone, "rev-parse", "HEAD"), remote_main)
                # nothing pushed, and the sandbox is not registered
                self.assertEqual(self.pushes(), "")
                self.assertEqual(self.refs(bare), bare_refs)
                registry = os.path.join(self.home, ".claude", "harness", "projects.json")
                if os.path.exists(registry):
                    with open(registry, encoding="utf-8") as fh:
                        self.assertNotIn("harness-sandbox", fh.read())

                # the session's output is in ~/.claude/harness/smoke/<stamp>.log, and run names that file
                smoke = os.path.join(self.home, ".claude", "harness", "smoke")
                logs = sorted(os.listdir(smoke)) if os.path.isdir(smoke) else []
                self.assertEqual(len(logs), 1, logs)
                self.assertTrue(logs[0].endswith(".log"), logs)
                log = os.path.join(smoke, logs[0])
                with open(log, encoding="utf-8") as fh:
                    self.assertIn(RESULT_MARK, fh.read())
                self.assertIn(logs[0], p.stdout)

                # check's own three lines for ticket n, in order, in run's output
                self.ran_a_process = True
                expected = self.run_script("check", "--sandbox", clone, "--ticket", str(n))
                want = [line for line in expected.stdout.splitlines() if line.strip()]
                self.assertEqual(len(want), 3, expected.stdout)
                self.assertEqual([line.startswith("ok ") for line in want], [state == "CLOSED", True, True], want)
                got = [line.strip() for line in p.stdout.splitlines()]
                starts = [i for i in range(len(got) - 2) if got[i:i + 3] == want]
                self.assertTrue(starts, (want, p.stdout))

    def test_plugin_dir_and_its_bin_reach_the_launched_session(self):
        plugin = MOD["plugin"]
        for n in (58, 9):
            with self.subTest(ticket=n):
                self.fresh_home()
                clone, bare = self.sandbox()
                bare_refs = self.refs(bare)
                self.run_scenario(n)
                p = self.run_script("run", "--sandbox", clone, "--plugin", plugin)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                launch = self.assert_one_ticket_and_launch(p, n, clone)
                argv = launch["argv"]
                self.assertEqual(os.path.realpath(after(argv, "--plugin-dir") or ""), os.path.realpath(plugin), argv)
                self.assertIsNotNone(launch["settings"], argv)
                settings = json.loads(launch["settings"])
                self.assertIs(settings["enabledPlugins"]["harness@ryan"], False, settings)
                first = launch["path"].split(os.pathsep)[0]
                self.assertEqual(os.path.realpath(first), os.path.realpath(os.path.join(plugin, "bin")))
                self.assertEqual(self.pushes(), "")
                self.assertEqual(self.refs(bare), bare_refs)

    def test_headless_claude_honors_gpt_policy_after_session_start(self):
        self.mode = "gpt-status"
        plugin = os.path.dirname(DEFAULT_BIN)
        previous_project, _ = self.sandbox()
        for source in ("launch environment", "project settings", "machine settings", "default"):
            with self.subTest(source=source):
                self.fresh_home()
                clone, _ = self.sandbox()
                self.run_scenario(41)
                launch_env = dict(self.env(), HARNESS_SESSION_PROJECT=previous_project)
                if source == "launch environment":
                    launch_env["HARNESS_GPT"] = "off"
                elif source in ("project settings", "machine settings"):
                    root = clone if source == "project settings" else self.home
                    settings = Path(root) / ".claude" / "settings.json"
                    settings.parent.mkdir(exist_ok=True)
                    settings.write_text('{"env":{"HARNESS_GPT":"off"}}\n', encoding="utf-8")
                    if source == "project settings":
                        self.git("-C", clone, "pull", "--ff-only")
                        self.git("-C", clone, "add", ".claude/settings.json")
                        self.git("-C", clone, "commit", "-qm", "Turn off GPT review")
                with patch.object(self, "env", return_value=launch_env):
                    p = self.run_script("run", "--sandbox", clone, "--plugin", plugin)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                [launch] = self.launches()
                self.assertEqual(launch["gpt_status"]["mode"], "auto" if source == "default" else "off")

    def codex_run(self, clone, *args, fake_clock=False):
        argv = ("run", "--sandbox", clone, "--plugin", MOD["plugin"], "--driver", "codex", *args)
        if fake_clock:
            self.ran_a_process = True
            return subprocess.run([sys.executable, "-c", SMOKE_WITH_FAKE_CLOCK, SCRIPT, *argv], cwd=self.cwd,
                                  env=self.env(), capture_output=True, text=True, timeout=20)
        return self.run_script(*argv)

    def dispatch_targets(self):
        with open(os.path.join(self.home, "work.calls")) as log:
            return [after(argv, "--only") for argv, *_ in map(json.loads, log) if argv[0] == "dispatch"]

    def smoke_elapsed(self):
        with open(os.path.join(self.home, "smoke.elapsed")) as clock:
            return float(clock.read())

    def test_codex_run_dispatches_with_driver(self):
        clone, _ = self.sandbox()
        self.run_scenario(41)
        p = self.codex_run(clone)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with open(os.path.join(self.home, "work.calls")) as log:
            found = [json.loads(line) for line in log]
        first = [call[0][0] for call in found].index("dispatch")
        # #667: the selection checks (driver, and any provider-status) come first, then one dispatch and the sweeps
        selection, (dispatch, *sweeps) = found[:first], found[first:]
        self.assertIn("driver", [call[0][0] for call in selection])
        self.assertEqual(dispatch[0][0], "dispatch")
        self.assertEqual(after(dispatch[0], "--only"), "41")
        self.assertEqual(after(dispatch[0], "--sweep-ticket"), "41")
        self.assertGreaterEqual(len(sweeps), 2)
        for argv, cwd, driver, path in [dispatch, *sweeps]:
            self.assertEqual((os.path.realpath(cwd), driver), (os.path.realpath(clone), "codex"))
            self.assertEqual(path.split(os.pathsep)[0], os.path.join(MOD["plugin"], "bin"))
        for call in sweeps:
            self.assertEqual(call[0][0], "runs")
            self.assertIn("--sweep", call[0])
            self.assertEqual(after(call[0], "--sweep-ticket"), "41")
        self.assertEqual(self.launches(), [])

    def ready_scenario(self, state="OPEN", labels=("status:in-review",), pr_state="OPEN",
                       draft=False, also_merged=False):
        prs = [{"number": 42, "state": pr_state, "isDraft": draft, "headRefName": "t/41-smoke"},
               {"number": 43, "state": "MERGED", "headRefName": "t/410-decoy"}]
        if also_merged:
            prs.append({"number": 44, "state": "MERGED", "headRefName": "t/41-first"})
        self.scenario([
            {"match": ["issue", "create"], "stdout": "https://github.com/o/harness-sandbox/issues/41"},
            {"match": ["issue", "list"], "stdout_json": []},
            {"match": ["issue", "view", "41"], "stdout_json": {
                "state": state, "labels": [{"name": name} for name in labels]}},
            {"match": ["pr", "list"], "stdout_json": prs},
        ], default={"exit": 0})

    def test_manual_land_ticket_created_with_label(self):
        clone, _ = self.sandbox()
        self.ready_scenario()
        p = self.codex_run(clone, "--manual-land")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        [create] = self.creates()
        self.assertIn("manual-land", [create[i+1] for i, a in enumerate(create) if a == "--label"])

    def test_check_expect_ready_table(self):
        clone, _ = self.sandbox()
        for kwargs in ({}, {"state": "CLOSED"}, {"labels": ()}, {"labels": ("status:in-review", "status:blocked")},
                       {"pr_state": "CLOSED"}, {"draft": True}, {"also_merged": True}):
            with self.subTest(kwargs=kwargs):
                self.ready_scenario(**kwargs)
                p = self.run_script("check", "--sandbox", clone, "--ticket", "41", "--expect", "ready", "--json")
                self.assertEqual(p.returncode, int(bool(kwargs)), p.stderr)
                self.assertEqual(json.loads(p.stdout)["ok"], not kwargs)

    def test_claude_run_unchanged(self):
        clone, _ = self.sandbox()
        self.run_scenario(41)
        p = self.run_script("run", "--sandbox", clone, "--driver", "claude")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_one_ticket_and_launch(p, 41, clone)
        # #667: --manual-land under the Claude host is test_manual_land_is_ready_and_never_merged_for_each_host's

    def test_codex_timeout_stops_run(self):
        self.ps_bin = os.path.join(self.tmp, "inspect")
        # The local process identity check sees the new worker's start time even in a sandbox that blocks ps.
        executable(os.path.join(self.ps_bin, "ps"), "#!/bin/sh\nLC_ALL=C date '+%a %b %d %H:%M:%S %Y'\n")
        for mode in ("hang", "dispatch-hang", "poll-hang"):
            with self.subTest(mode=mode):
                clone, _ = self.sandbox()
                self.run_scenario(41)
                worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
                try:
                    self.work_mode, self.work_pid = mode, worker.pid
                    p = self.codex_run(clone, "--timeout", "0.015")
                    self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                    self.assertIn("timed out", p.stdout)
                    self.assertLess(worker.wait(timeout=3), 0)
                finally:
                    worker.kill()
                    worker.wait()

    def test_timeout_leaves_a_recycled_process_group_alone(self):
        clone, _ = self.sandbox()
        self.run_scenario(41)
        self.ps_bin = os.path.join(self.tmp, "inspect")
        executable(os.path.join(self.ps_bin, "ps"), "#!/bin/sh\nLC_ALL=C date '+%a %b %d %H:%M:%S %Y'\n")
        worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        try:
            self.work_mode, self.work_pid = "stale-pid", worker.pid
            p = self.codex_run(clone, "--timeout", "0.02")
            self.assertEqual(p.returncode, 1)
            self.assertIn("start time differs", p.stderr)
            self.assertIsNone(worker.poll())
        finally:
            worker.kill()
            worker.wait()

    def test_codex_dispatch_skipped_fails_without_checking_an_old_run(self):
        clone, _ = self.sandbox()
        self.run_scenario(41)
        self.work_mode = "skipped"
        p = self.codex_run(clone)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertFalse(any(c["argv"][:2] == ["issue", "view"] for c in self.calls()))

    def test_codex_dispatch_retries_not_ready_and_stops_at_launch(self):
        clone, _ = self.sandbox()
        self.run_scenario(46)
        self.dispatch_skips = [[{"number": 46, "why": NOT_READY}], []]
        p = self.codex_run(clone, fake_clock=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.dispatch_targets(), ["46", "46"])
        self.assertEqual(len(self.creates()), 1)
        self.assertTrue(any(c["argv"][:3] == ["issue", "view", "46"] for c in self.calls()))

    def test_codex_dispatch_readiness_retry_expires_with_target_reason(self):
        clone, _ = self.sandbox()
        self.run_scenario(48)
        self.dispatch_skips = [[{"number": 48, "why": NOT_READY}, {"number": 49, "why": "over --max 4"}]]
        p = self.codex_run(clone, fake_clock=True)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn(NOT_READY, p.stdout + p.stderr)
        targets = self.dispatch_targets()
        self.assertGreater(len(targets), 1)
        self.assertEqual(set(targets), {"48"})
        self.assertGreater(self.smoke_elapsed(), 0)
        self.assertFalse(any(c["argv"][:2] == ["issue", "view"] for c in self.calls()))

    def test_codex_dispatch_non_readiness_skip_fails_immediately_with_target_reason(self):
        clone, _ = self.sandbox()
        self.run_scenario(52)
        reason = "live run smoke-52-existing"
        self.dispatch_skips = [[{"number": 51, "why": NOT_READY}, {"number": 52, "why": reason}], []]
        p = self.codex_run(clone, fake_clock=True)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn(reason, p.stdout + p.stderr)
        self.assertEqual(self.dispatch_targets(), ["52"])
        self.assertEqual(self.smoke_elapsed(), 0)
        self.assertFalse(any(c["argv"][:2] == ["issue", "view"] for c in self.calls()))

    def test_a_session_past_the_timeout_is_killed_and_fails(self):
        # a session that outlives --timeout 0.02 (1.2 s); check itself would pass, so the one FAIL is the timeout
        self.fresh_home()
        clone, _ = self.sandbox()
        self.run_scenario(31)
        self.mode = "hang"
        started = time.monotonic()
        p = self.run_real("run", "--sandbox", clone, "--timeout", "0.02")
        elapsed = time.monotonic() - started
        launches = self.launches()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertLess(elapsed, 25, "run waited for the session instead of its timeout")
        fails = [line for line in self.lines(p) if line.startswith("FAIL")]
        self.assertEqual(len(fails), 1, p.stdout + p.stderr)
        self.assertIn("time", fails[0].lower())
        self.assertEqual(len(launches), 1, launches)
        pids = [launches[0]["pid"], launches[0]["child"]]
        deadline = time.monotonic() + 5
        while any(alive(pid) for pid in pids) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual([pid for pid in pids if alive(pid)], [], "the session or its child outlived the timeout")

        # a launch that fails (no such claude) exits 1 with one FAIL line naming the launch
        self.mode = ""
        self.fresh_home()
        clone, _ = self.sandbox()
        self.run_scenario(32)
        self.claude = os.path.join(self.tmp, "no-such-claude")
        p = self.run_script("run", "--sandbox", clone)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        fails = [line for line in self.lines(p) if line.startswith("FAIL")]
        self.assertEqual(len(fails), 1, p.stdout + p.stderr)
        self.assertTrue("launch" in fails[0].lower() or "no-such-claude" in fails[0], fails[0])
        self.assertEqual(self.launches(), [])

    # ---------------------------------------------------------------------------------------- #667, mixed providers
    def test_mixed_provider_selection_is_verified_before_reset(self):
        """run --driver H --builder B --review-driver R asks the plugin with those selections before reset, and the
        session or dispatch it launches acts on them, after the session's SessionStart hook too, though the caller's
        session belongs to another project and carries other selections; a session that ran every stage on the host
        fails the run. A route the plugin cannot run, or resolves otherwise, stops before reset: no gh call, the clone
        as it was, nothing launched or dispatched."""
        plugin = MOD["plugin"]
        other, _ = self.sandbox()                   # the project the caller's own session belongs to
        accepted = (
            # (row, run's flags, the plugin's provider state, the caller's environment, the selections acted on)
            ("a Claude host with a Codex builder and a Claude reviewer",
             ("--driver", "claude", "--builder", "codex", "--review-driver", "claude"), {},
             {"HARNESS_SESSION_PROJECT": other, "HARNESS_BUILD_DRIVER": "gemini", "HARNESS_REVIEW_DRIVER": "codex"},
             {"HARNESS_BUILD_DRIVER": "codex", "HARNESS_REVIEW_DRIVER": "claude"}),
            ("a Claude host with the gated Gemini reviewer", ("--driver", "claude", "--review-driver", "gemini"),
             {"ready": READY + ["gemini:review"]}, {"HARNESS_SESSION_PROJECT": other},
             {"HARNESS_REVIEW_DRIVER": "gemini"}),
            ("a Codex host with a Claude reviewer", ("--driver", "codex", "--review-driver", "claude"), {},
             {"HARNESS_SESSION_PROJECT": other}, {"HARNESS_DRIVER": "codex", "HARNESS_REVIEW_DRIVER": "claude"}),
        )
        for n, (row, flags, state, caller, selection) in enumerate(accepted, start=71):
            with self.subTest(row=row):
                self.fresh_home()
                clone, _ = self.sandbox()
                self.on_side(clone)
                self.run_scenario(n)
                self.plugin_says(**state)
                self.caller, self.mode = caller, "session" if flags[1] == "claude" else ""
                p = self.run_script("run", "--sandbox", clone, "--plugin", plugin, *flags)
                self.assertNotIn("Traceback", p.stderr)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(len(self.creates()), 1, self.calls())
                seen = self.seen()
                self.assertTrue(seen, "the plugin was never asked")
                self.assertEqual((seen[0]["gh_calls"], seen[0]["branch"]), (0, "side"), "asked after reset began")
                asked = [s["selection"] for s in seen if s["gh_calls"] == 0 and s["branch"] == "side"]
                self.assertTrue(any(all(s.get(k) == v for k, v in selection.items()) for s in asked),
                                (selection, asked))
                dispatches = [s["selection"] for s in seen if s["argv"][0] == "dispatch"]
                if flags[1] == "claude":                    # the Claude host's one session supervises the roles
                    [launch] = self.launches()
                    self.assertEqual(dispatches, [])
                    acted = launch["selection"]             # after SessionStart, as the session's Bash calls see it
                    self.assertIn(acted["HARNESS_DRIVER"], (None, "", "claude"), acted)
                else:                                       # the Codex host: the one dispatch of the ticket
                    self.assertEqual(self.launches(), [])
                    self.assertEqual(len(dispatches), 1, seen)
                    acted = dispatches[0]
                self.assertEqual({k: acted.get(k) for k in selection}, selection, acted)

        with self.subTest(row="a session that ran every stage on the Claude host"):
            self.fresh_home()
            clone, _ = self.sandbox()
            self.run_scenario(79)
            self.plugin_says()
            self.caller, self.mode, self.evidence = {}, "", "host"
            p = self.run_script("run", "--sandbox", clone, "--plugin", plugin, *accepted[0][1])
            self.evidence = "selected"
            self.assertNotIn("Traceback", p.stderr)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertEqual(len(self.launches()), 1)
            # the issue, PR and worktree checks all pass: only the recorded providers fail the run
            want = [line for line in self.run_script("check", "--sandbox", clone, "--ticket", "79").stdout.splitlines()
                    if line.strip()]
            self.assertEqual([line.startswith("ok ") for line in want], [True, True, True], want)
            got = [line.strip() for line in p.stdout.splitlines()]
            self.assertTrue([i for i in range(len(got) - 2) if got[i:i + 3] == want], (want, p.stdout))

        refused = (
            ("a Codex host with a Claude builder, which has no launch path",
             ("--driver", "codex", "--builder", "claude"), {}),
            ("an unverified Gemini builder", ("--driver", "claude", "--builder", "gemini"), {}),
            ("the Gemini reviewer behind its closed gate", ("--driver", "claude", "--review-driver", "gemini"), {}),
            ("a plugin that resolves the host's own builder and reviewer", accepted[0][1], {"resolve": "older"}),
            ("the Claude reviewer held by its usage limit", ("--driver", "codex", "--review-driver", "claude"),
             {"hold": "claude"}),
        )
        for row, flags, state in refused:
            with self.subTest(row=row):
                self.fresh_home()
                clone, bare = self.sandbox()
                before, refs = self.on_side(clone), self.refs(bare)
                self.run_scenario(81)
                self.plugin_says(**state)
                self.caller, self.mode = {}, ""
                p = self.run_script("run", "--sandbox", clone, "--plugin", plugin, *flags)
                self.assertNotIn("Traceback", p.stderr)
                self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(self.calls(), [], "a gh call: reset or the ticket ran")
                self.assertEqual(self.clone_state(clone), before)
                self.assertEqual(self.launches(), [])
                self.assertNotIn("dispatch", [s["argv"][0] for s in self.seen()])
                self.assertEqual((self.refs(bare), self.pushes()), (refs, ""))

    def test_manual_land_is_ready_and_never_merged_for_each_host(self):
        """run --manual-land, under the Claude host as under the Codex host, labels the ticket manual-land and passes
        only on an open issue in review with an open, ready PR from the ticket and none merged: a merged PR or a
        blocked ticket fails it. No run merges, pushes or changes origin."""
        plugin = MOD["plugin"]
        for host in ("claude", "codex"):
            for row, kwargs, code in (("an open issue in review with a ready PR", {}, 0),
                                      ("a PR from the ticket merged", {"also_merged": True}, 1),
                                      ("the ticket blocked", {"labels": ("status:in-review", "status:blocked")}, 1)):
                with self.subTest(host=host, row=row):
                    self.fresh_home()
                    clone, bare = self.sandbox()
                    refs = self.refs(bare)
                    self.ready_scenario(**kwargs)
                    if os.path.exists(self.claude_log):
                        os.unlink(self.claude_log)
                    p = self.run_script("run", "--sandbox", clone, "--plugin", plugin, "--driver", host,
                                        "--manual-land")
                    self.assertNotIn("Traceback", p.stderr)
                    self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                    [create] = self.creates()
                    self.assertIn("manual-land", [create[i + 1] for i, a in enumerate(create[:-1]) if a == "--label"])
                    merges = [c["argv"] for c in self.calls() if c["argv"][:2] == ["pr", "merge"]
                              or (c["argv"][:1] == ["api"] and any(a.rstrip("/").endswith("/merge")
                                                                   for a in c["argv"]))]
                    self.assertEqual(merges, [])
                    self.assertEqual((self.refs(bare), self.pushes()), (refs, ""))
                    if host == "claude":
                        [launch] = self.launches()
                        self.assertIn("/harness:work 41", launch["argv"])
                    else:
                        self.assertEqual(self.launches(), [])
                        self.assertEqual(self.dispatch_targets(), ["41"])

    def test_sandbox_lease_prevents_overlapping_reset(self):
        """While one run owns the sandbox (its session still running), a second run on the same clone or on another
        clone of the sandbox repository, and a reset, refuse: no gh call, no session, both clones as they were. When
        the first run's timeout has stopped its own session, the sandbox is free again."""
        plugin = MOD["plugin"]
        self.fresh_home()
        clone, bare = self.sandbox()
        self.run_scenario(61)
        self.mode = "hang"
        out, err = os.path.join(self.tmp, "first.out"), os.path.join(self.tmp, "first.err")
        with open(out, "w") as fh_out, open(err, "w") as fh_err:
            first = subprocess.Popen([sys.executable, SCRIPT, "run", "--sandbox", clone, "--plugin", plugin,
                                      "--timeout", "0.15"], cwd=self.cwd, env=self.env(), stdin=subprocess.DEVNULL,
                                     stdout=fh_out, stderr=fh_err)
        self.addCleanup(self.stop_quietly, first)
        self.ran_a_process = True

        def first_said():
            with open(out) as fh_out, open(err) as fh_err:
                return fh_out.read() + fh_err.read()

        deadline = time.monotonic() + 60
        while first.poll() is None and not self.launches() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(self.launches()), 1, first_said())

        second, _ = self.sandbox(origin=bare)       # another clone of the same sandbox repository
        second_before, first_before = self.on_side(second), self.clone_state(clone)
        self.mode = ""
        self.log = os.path.join(self.tmp, "gh-second.log")
        self.claude_log = os.path.join(self.tmp, "claude-second.log")
        for row, args in (("a run on the same clone", ("run", "--sandbox", clone, "--plugin", plugin)),
                          ("a run on another clone", ("run", "--sandbox", second, "--plugin", plugin)),
                          ("a reset of the same clone", ("reset", "--sandbox", clone))):
            with self.subTest(row=row):
                self.assertIsNone(first.poll(), "the first run ended before this row: " + first_said())
                p = self.run_script(*args)
                self.assertNotIn("Traceback", p.stderr)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertEqual(self.calls(), [], "a gh call while the sandbox is leased")
                self.assertEqual(self.launches(), [])
                self.assertEqual((self.clone_state(clone), self.clone_state(second)), (first_before, second_before))
                self.assertEqual(self.pushes(), "")

        self.assertEqual(first.wait(timeout=60), 1, first_said())       # its own timeout
        self.run_scenario(62)
        p = self.run_script("run", "--sandbox", second, "--plugin", plugin)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.git("-C", second, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(len(self.launches()), 1)

    @staticmethod
    def stop_quietly(proc):
        if proc.poll() is None:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    unittest.main()
