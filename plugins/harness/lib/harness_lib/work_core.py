"""Core constants, repository, process, git, board, and ticket helpers for harness-work (#787)."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import contextvars
import datetime as dt
import fcntl
import glob
import json
import math
import os
from pathlib import Path
import plistlib
import pty
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import time
from urllib.parse import quote

from harness_lib.paths import adopt_old_state, canonical_path, path_key, repo_key, same_entry
from harness_lib.repo import NotARepository, RepoError, git_index_transaction, repo_facts
from harness_lib import repo as _repo
from harness_lib.routing import (CODEX_CODER, CODEX_REVIEWER, GEMINI_LADDER, codex_code_route,
                                 codex_planner_route, codex_review_route, gemini_code_route, gemini_review_route)
from harness_lib.routing import DEFAULT_EFFORT, EFFORTS, REVIEW_FABLE_EFFORT, cached_code_route, code_route
from harness_lib.routing import load_routing, next_attempt_route, review_route
from harness_lib.settings import DEFAULT_SOURCE_EXEMPT, DEFAULT_TEST_PATTERNS, patterns, setting, settings_env
from harness_lib.settings import TEST_CONFIG, committed_env, glob_match, other_project, project_setting, setting_from
from harness_lib.registry import load_registry
from harness_lib import cli as _cli
from harness_lib import text as _text
from harness_lib.cli import Parser, Problem, issue_number, run_main
from harness_lib import autoland, backups, codex, codex_config, cost, dismissals, drivers, redproof, reviews
from harness_lib import claude_role, codex_toolfree, gemini_role, independence, providers, roles, snapshot
from harness_lib import loop_runner, timeline, waves
from harness_lib.driver_materials import render_role, render_skill
from harness_lib import gh as ghlib
from harness_lib import ghlimit
from harness_lib.issues import Issues, Rest
from harness_lib.notify import notify as send_notification


_WORK_HOST: contextvars.ContextVar = contextvars.ContextVar("_WORK_HOST", default=None)
_WORK_STATE: contextvars.ContextVar = contextvars.ContextVar("_WORK_STATE", default=None)


def _fresh_state():
    return {"reported": set(), "rest": {}, "issues": {}, "without_pr": {}, "landing": {}, "pressure_warned": [],
            "unread": set()}


def repo_caches():
    state = _WORK_STATE.get() or _fresh_state()
    return (state["reported"], state["rest"], state["issues"],
            state["without_pr"], state["landing"], state["pressure_warned"])


def unread_mains():
    """The main checkouts a read from GitHub failed in during this command (#855)."""
    return (_WORK_STATE.get() or _fresh_state())["unread"]


def bind_host(fn, host_fn):
    """Wrap `fn` so calls through the thin `bin/harness-work` shim resolve live host bindings."""
    def wrapped(*args, **kwargs):
        token = _WORK_HOST.set(host_fn())
        state_token = _WORK_STATE.set(_fresh_state()) if _WORK_STATE.get() is None else None
        try:
            return fn(*args, **kwargs)
        finally:
            if state_token is not None:
                _WORK_STATE.reset(state_token)
            _WORK_HOST.reset(token)
    wrapped.__name__ = getattr(fn, "__name__", "wrapped")
    return wrapped


def _host_fn(name, fallback):
    host = _WORK_HOST.get()
    if host is not None and name in host:
        return host[name]
    return fallback


def here_dir():
    return _host_fn("here", lambda: HERE)()


def script_path():
    return _host_fn("script_path", lambda: os.path.join(HERE, "harness-work"))()


def clock():
    return _host_fn("time", time)


def worktree_entries(*args, **kwargs):
    return _host_fn("worktree_entries", _repo.worktree_entries)(*args, **kwargs)


def emit(*args, **kwargs):
    return _cli.emit(*args, **kwargs)


def table(*args, **kwargs):
    return _cli.table(*args, **kwargs)


def ago_text(*args, **kwargs):
    return _text.age_text(*args, **kwargs)


def first_line(*args, **kwargs):
    return _text.first_line(*args, **kwargs)


def harness_home(*args, **kwargs):
    return _text.harness_home(*args, **kwargs)


def last_line(*args, **kwargs):
    return _text.last_line(*args, **kwargs)


def one_line(*args, **kwargs):
    return _text.one_line(*args, **kwargs)


def parse_iso(*args, **kwargs):
    return _text.parse_iso(*args, **kwargs)


def parse_iso_seconds(*args, **kwargs):
    return _text.parse_iso_seconds(*args, **kwargs)


def read_json(*args, **kwargs):
    return _text.read_json(*args, **kwargs)


def _write_json(*args, **kwargs):
    return _text.write_json(*args, **kwargs)

HERE = os.path.normpath(os.path.join(os.path.dirname(os.path.realpath(__file__)), os.pardir, os.pardir, "bin"))
STAGES = ("tests", "breaker", "code", "review", "fix", "ci")
TIERS = ("sonnet", "opus", "fable")
DEFAULT_TIER = "opus"
VENUES = ("headless", "bg")
BUDGETS = ("api", "cloud", "subscription", "codex", "gemini")
OPEN_HOLDS = ("gemini",)      # budgets a provider limit with no known reset holds until `budget reset` (#651)
DISPATCH_MAX = 10             # dispatch --max: live runs of this repository
ALL_PROJECTS_MAX = 8          # dispatch --all-projects --max: live runs across every project (#164)
MACHINE_MAX = 2               # local ticket workers, across every checkout (#703)
PRESSURE_OID = "kern.memorystatus_vm_pressure_level"    # macOS's memory pressure level (#704)
PRESSURE_LEVELS = {1: "normal", 2: "warning", 4: "critical"}
PRESSURE_SECONDS = 2          # the planning pressure probe's bound; a slower answer is unknown
LOCKED_PRESSURE_SECONDS = 1   # the bound of the probe at reservation, under the dispatch lock (#704)
HANDOFF_SECONDS = 600         # how long the detached waiter polls for post-land capacity
HANDOFF_KEEP = 7 * 86400      # seconds after its polling window that a saved dispatch is still tried (#855)
AUTODISPATCH = "HARNESS_AUTODISPATCH"   # "1" in a project's committed settings opts it into --all-projects
LAUNCHD_LABEL = "com.ryaneskuri.harness-dispatch"
WATCHDOG_LAUNCHD_LABEL = "com.ryaneskuri.harness-watchdog"
WATCHDOG_INTERVAL = 300       # seconds between watchdog self-healing ticks (5 minutes)
DEFAULT_KEY_CMD = "security find-generic-password -s harness-anthropic -w"
EXCLUDE_LINE = ".claude/worktrees/"
SLUG_MAX = 30
LOG_TAIL = 60                 # lines of a run's log read by the sweep
TAIL_BYTES = 256 * 1024       # of a run's log, and of a bg session's transcript (the usage-limit check)
USAGE_LIMIT_ERROR = "usage_limit_reached"   # a transcript entry's apiError when the subscription refused (#164)
USAGE_LIMIT_HOURS = 5.0       # a refusal that names no reset time: its timestamp plus this
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")   # a bg_id that can name a file
RECENT = dt.timedelta(hours=24)
REDISPATCH_WINDOW = dt.timedelta(days=7)   # an ended run older than this is not picked up again
REDISPATCH_MAX = 3            # counted tries of a ticket within the window after which dispatch skips it
UNCOUNTED = ("billing", "auth", "usage-limit")   # outcomes not counted toward REDISPATCH_MAX: the budget's fault
WATCHDOG = "watchdog"         # `started_by` of a run the watchdog reserved: counted whatever its outcome (#836)
EXHAUST_HOURS = 24.0
CALLS_HOURS = 24.0            # budget calls: the default window
CALLS_TOP = 15                # budget calls: rows of the text COMMAND table
GH_REFUSAL = re.compile(rb'"type"\s*:\s*"RATE_LIMIT"')   # budget status: a refusal gh cached for 24 h (cli/cli#12812)
RATE_LIMIT_QUERY ="query=query{rateLimit{limit used remaining resetAt}}"   # budget calls: GitHub's own count
REASON_MAX = 200
DIRTY_SHOWN = 10
GIT_TIMEOUT = 120
TOOL_TIMEOUT = 300            # a harness-board call
SETUP_TIMEOUT = 1500          # uv sync, npm ci
START_WAIT = 60.0             # seconds dispatch waits after a launch for the session's "Started on" comment (#367)
GEMINI_START_WAIT = 180.0     # Gemini agy needs longer before its first board comment (auth + probe + start)
GEMINI_STREAM_GRACE = 45.0    # recent .agy.log streaming activity that proves agy is alive at deadline
LAUNCH_TIMEOUT = 120         # claude --bg returns once the session is handed to the supervisor
EASEL_OFF = {"enabledPlugins": {"cc-plugin-easel@builtin": False}}     # a bg session's --settings (#603)
DISPATCH_MCP_FLAGS = ("claude-in-chrome", "easel")     # kept by HARNESS_DISPATCH_MCP name through a flag, not a config
AGENTS_TIMEOUT = 30
STOP_TIMEOUT = 30             # claude stop <id> of a finished ticket's session
STOP_GRACE = 10               # seconds harness-work stop waits for a signalled run's process group to be gone (#842)
GH_TIMEOUT = 60
BILLING_WORDS = r"credit balance|insufficient.*credit|billing_error|payment required|\b402\b"
BILLING_RE = re.compile(BILLING_WORDS, re.I)
CLOUD_BILLING_RE = re.compile(BILLING_WORDS + r"|credits? (?:are |is )?(?:used up|exhausted)|out of credits", re.I)
CLOUD_DONE = "<!-- harness-cloud: done -->"
CLOUD_BLOCKED = "<!-- harness-cloud: blocked -->"
CLOUD_SILENCE = dt.timedelta(hours=24)    # a cloud run with no marker this long after its start ends `unknown`
CLOUD_TIMEOUT = 300           # claude --cloud returns once the session is created
CLOUD_WINSIZE = (50, 400)     # the pseudo-terminal's rows and columns: wide, so the session URL is never wrapped
CLOUD_URL_RE = re.compile(r"https://claude\.ai/code/([A-Za-z0-9_-]+)[^\s\x00-\x20\x7f]*")
# CSI and OSC sequences and two-byte escapes; then the control characters a terminal leaves besides \n and \t
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[@-Z\\-_]")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
AUTH_RE = re.compile(r"invalid.*api.key|authentication_error|\b401\b", re.I)
# A log line that is an API error from claude itself: without a JSON result (a crash before one), only these lines
# are searched for billing and auth wording.
API_ERROR_RE = re.compile(r"API Error|\"type\"\s*:\s*\"error\"|authentication_error|invalid[ _-]?(?:x-)?api[ _-]?key|"
                          r"insufficient credits|credit balance|billing_error", re.I)
# claude -p --output-format json on an API failure (seen with 2.1.296): is_error true, terminal_reason "api_error",
# api_error_status (401 ...) and claude's own message as the whole `result`. Only then is `result` read, anchored.
AUTH_STATUSES = (401, 403)
BILLING_STATUSES = (402,)
BILLING_RESULT_RE = re.compile(r"^\s*(?:Credit balance is too low|Your credit balance|insufficient credits|billing)",
                               re.I)
AUTH_RESULT_RE = re.compile(r"^\s*(?:Invalid API key|Not logged in|authentication)", re.I)
# A credential that can never work, seen on 2026-10-13 under statuses that are no auth status (400 "This API key is
# not scoped to a workspace ... anthropic-workspace-id header", 401 "Your apiKeyHelper script is failing"): a 4xx
# naming the API key, the apiKeyHelper failing, or the workspace header. "key" or "workspace" alone decide nothing.
CREDENTIAL_RESULT_RE = re.compile(r"^\s*API Error: 4(?!29)\d\d .*\bAPI key\b|apiKeyHelper script is failing|"
                                  r"anthropic-workspace-id", re.I)
BG_ID_RE = re.compile(r"backgrounded\s+(?:·|-)\s+(\S+)")
# `claude agents --json` states of a session still running; any other non-empty state means it ended. Seen on
# 2026-10-13: `blocked` for a background session; interactive sessions carry no `state` (a `status` instead).
LIVE_STATES = ("running", "working", "blocked", "idle", "busy", "waiting", "starting")
ENDED_STATES = {"done": "ok", "failed": "error", "stopped": "stopped"}   # outcome; another ended state is kept as is
# A ticket whose turn is over: its issue CLOSED, or OPEN with one of these. The bg supervisor marks a finished session
# `blocked` when its summary of the final reply suggests a next step for the user (#123), so the ticket decides. In
# review with an open ready pull request of the run's branch is not over: the run is before its land (#422).
FINISHED_STATUSES = ("status:in-review", "status:needs-input", "status:blocked")   # blocked: parked (#387)
# A manual-land ticket is landed only by the owner's /harness:land (#451): in review, no run is before its land, and
# its `--bg` session is over once its turn is (an ended state, or one of these), not while it still works.
MANUAL_LAND = "manual-land"
TURN_OVER_STATES = ("blocked", "idle")
PID_SLACK = 120               # seconds: a process younger than its run record by more is a recycled pid
# The dispatching session's own identity, which a detached run must not inherit.
SESSION_ENV = ("CLAUDECODE", "CLAUDE_PROJECT_DIR", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_CHILD_SESSION",
               "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_MESSAGING_SOCKET",
               "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_EXECPATH", "CLAUDE_PID", "CLAUDE_EFFORT",
               "CLAUDE_JOB_DIR", "CODEX_THREAD_ID")
# Credentials a launched session must not inherit: headless bills through apiKeyHelper, bg through the login.
CREDENTIAL_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
# A project's own commands: a session launched for another repository than the dispatching session's takes them from
# that repository's settings, never from the dispatching session's environment (#299).
PROJECT_ENV = ("CLAUDE_VERIFY_CMD", "HARNESS_TEST_CMD")
# The Codex driver's dispatched session (#567): its effort whatever the ticket's route, and the sh wrapper that leads
# its process group (the run's pid), waits for codex and appends codex's exit code to the log as one JSON line.
CODEX_EFFORT = "high"
CODEX_EXIT = "harness.exit"
CODEX_WRAPPER = '"$@"; printf \'\\n{"type": "' + CODEX_EXIT + '", "exit": %d}\\n\' "$?"'



BOARD_WARNING = "harness-board: warning:"
BOARD_WRITES = ("status", "needs-input", "park", "comment", "close", "promote", "retype", "epic-check")
WORK_GH_TEXTS = {
    "not_found": "{exe} not found",
    "cannot_run": "cannot run {exe}: {why}",
    "timed_out": "{exe} {call} timed out after {timeout} s",
    "failed": "gh {call} failed: {why}",
    "not_json": "gh {call} printed something other than JSON",
}
HANDOFF_TTL = 7200
WRITER_ROLES = ("test-author", "coder", "test-breaker")

def warn(text):
    print(f"harness-work: {one_line(text)}", file=sys.stderr, flush=True)


def now():
    """The tool's clock: HARNESS_NOW (a UTC stamp `%Y-%m-%dT%H:%M:%SZ`) when set and not empty, else the real clock
    (#356). An unreadable HARNESS_NOW is Problem; main checks it before any command runs."""
    pinned = os.environ.get("HARNESS_NOW", "")
    if not pinned:
        return dt.datetime.now(dt.timezone.utc)
    try:
        return dt.datetime.strptime(pinned, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        raise Problem(f"HARNESS_NOW must be a UTC stamp YYYY-MM-DDTHH:MM:SSZ, not {pinned!r}") from None


def iso(when):
    return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def age_text(seconds):
    seconds = max(0, int(seconds))
    if seconds >= 86400:
        return f"{seconds // 86400}d"
    if seconds >= 3600:
        return f"{seconds // 3600}h"
    return f"{seconds // 60}m"


def write_json(path, data):
    """The lib's atomic JSON writer; a file-system failure is Problem("cannot write <path>: <reason>")."""
    try:
        _write_json(path, data, prefix=".harness-work-")
    except OSError as err:
        raise Problem(f"cannot write {path}: {err.strerror or err}") from None


def wants_json(args):
    """Whether --json was given: a subcommand without the flag has no attribute for it."""
    return bool(getattr(args, "json", False))


def run(cmd, cwd=None, input=None, env=None, timeout=GIT_TIMEOUT):
    """Run a command and capture its output; a missing program or a timeout becomes a Problem."""
    import harness_lib.cli as _cli
    if _cli._INPROC_SUBPROCESS is not None:
        fast = _cli._INPROC_SUBPROCESS([str(c) for c in cmd], cwd, input, env)
        if fast is not None:
            return fast
    io = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
    try:
        return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8",
                              errors="surrogateescape", timeout=timeout, **io)
    except FileNotFoundError:
        raise Problem(f"{cmd[0]} not found") from None
    except OSError as err:
        raise Problem(f"cannot run {cmd[0]}: {err.strerror or err}") from None
    except subprocess.TimeoutExpired:
        raise Problem(f"{' '.join(cmd[:3])} timed out after {timeout} s") from None


def git(path, *args, input=None, timeout=GIT_TIMEOUT):
    return run(["git", "-C", path] + list(args), input=input, timeout=timeout,
               env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))


def git_ok(path, *args, input=None, timeout=GIT_TIMEOUT):
    done = git(path, *args, input=input, timeout=timeout)
    if done.returncode != 0:
        raise Problem(f"git {' '.join(args[:2])} failed: {last_line(done.stderr) or f'exit {done.returncode}'}")
    return done.stdout


def sibling(name):
    """A sibling bin tool: on PATH, else next to this script."""
    found = shutil.which(name)
    if found:
        return found
    base = here_dir()
    here = os.path.join(base, name)
    if os.path.isfile(here) and os.access(here, os.X_OK):
        return here
    raise Problem(f"{name} not found on PATH or in {base}")


def claude_exe():
    return os.environ.get("HARNESS_CLAUDE", "claude")


def child_env(repo=None):
    """The environment for a launched session: ours, without the dispatching session's identity and without
    credentials that would bill instead of the apiKeyHelper (headless) or the subscription login (bg). When `repo`
    is another project's than the session's (other_project), PROJECT_ENV comes from `repo`'s settings alone, a name
    they do not set left out. In a fallback Codex session (#574) its HARNESS_DRIVER and the mark are the launch's,
    not the owner's, and stay out: a Codex launch sets its own."""
    env = {k: v for k, v in os.environ.items() if k not in SESSION_ENV and k not in CREDENTIAL_ENV}
    if drivers.fallback_session():
        env.pop("HARNESS_DRIVER", None)
        env.pop(drivers.FALLBACK_MARK, None)
    if repo is not None and other_project(repo.main):
        file_env = settings_env(repo.main)
        for name in PROJECT_ENV:
            env.pop(name, None)
            value = setting_from(name, file_env)
            if value:
                env[name] = value
    return env


class Repo:
    """The project: its toplevel, its main working tree and its state key."""

    def __init__(self, path):
        try:
            self.root, self.common_dir, self.main, self.key = repo_facts(path, git, last_line)
        except RepoError as exc:
            raise Problem(str(exc)) from None
        self.name = os.path.basename(self.main)
        self.worktrees_dir = os.path.join(self.main, ".claude", "worktrees")
        state = _WORK_STATE.get() or _fresh_state()
        self._reported = state["reported"]
        self._rest = state["rest"]
        self._issues = state["issues"]
        self._without_pr = state["without_pr"]
        self._landing = state["landing"]
        self._pressure_warned = state["pressure_warned"]

    def ticket_path(self, number):
        return harness_home("repos", self.key, "tickets", f"{number}.json")

    def cost_path(self, number):
        return harness_home("repos", self.key, "cost", f"{number}.json")


def open_repo(path):
    return Repo(path or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())


def board(repo, *args):
    """harness-board in the project; its stdout, or a Problem with its error line. On success its
    `harness-board: warning:` stderr lines go to our stderr, in order, except one already in REPORTED; its other
    stderr stays hidden."""
    env = dict(os.environ, CLAUDE_PROJECT_DIR=repo.main)
    done = run([sibling("harness-board")] + [str(a) for a in args], cwd=repo.main, env=env, timeout=TOOL_TIMEOUT)
    if str(args[0]) in BOARD_WRITES and len(args) > 1 and str(args[1]).isdigit():
        issues(repo).drop(int(args[1]))         # the board changed it: a later read here asks GitHub again
    if done.returncode != 0:
        why = last_line(done.stderr) or last_line(done.stdout) or f"exit {done.returncode}"
        if why.startswith("harness-board: "):
            why = why[len("harness-board: "):]
        raise Problem(f"harness-board {' '.join(str(a) for a in args[:2])}: {why}")
    for line in (done.stderr or "").splitlines():
        if line.startswith(BOARD_WARNING) and line[len(BOARD_WARNING):].strip() not in repo._reported:
            print(line, file=sys.stderr, flush=True)
    return done.stdout


def board_json(repo, *args):
    """What a harness-board read prints as JSON; a failed one marks the project unread, as NotedRest does."""
    try:
        out = board(repo, *args)
    except Problem:
        unread_mains().add(repo.main)
        raise
    try:
        return json.loads(out)
    except ValueError:
        raise Problem(f"harness-board {' '.join(str(a) for a in args[:2])} printed no JSON") from None


def gh_json(repo, args):
    """gh's JSON output (None when it printed nothing), run in the main checkout; Problem with gh's last stderr line."""
    return ghlib.gh_json(args, repo.main, pick=last_line, empty_ok=True, errors="surrogateescape", timeout=GH_TIMEOUT,
                         describe=lambda a: " ".join(a[:2]), texts=WORK_GH_TEXTS)


class NotedRest(Rest):
    """A Rest that adds its checkout to unread_mains when a read fails, so that a caller which goes on without the
    answer can still say so at the end (the watchdog's summary, #855)."""

    def json(self, args, stands_for, missing_ok=False):
        try:
            return super().json(args, stands_for, missing_ok)
        except Problem:
            unread_mains().add(self.cwd)
            raise


def issues(repo):
    """The repository's issues and branch pull requests through REST (harness_lib.issues), a failure worded as the
    gh command it replaces, as gh_json words it (`gh issue view failed: ...`)."""
    if repo.main not in repo._rest:
        repo._rest[repo.main] = Issues(NotedRest(repo.main, pick=last_line, describe=lambda a: " ".join(a[:2]),
                                                texts=WORK_GH_TEXTS, errors="surrogateescape", timeout=GH_TIMEOUT))
    return repo._rest[repo.main]


def api_key_cmd():
    """HARNESS_API_KEY_CMD from the environment, else `env` in ~/.claude/settings.json, else the keychain."""
    data = read_json(os.path.join(os.path.expanduser("~"), ".claude", "settings.json"))
    file_env = data.get("env") if isinstance(data, dict) and isinstance(data.get("env"), dict) else {}
    return setting("HARNESS_API_KEY_CMD", file_env) or DEFAULT_KEY_CMD


def read_cache(repo, number):
    data = read_json(repo.ticket_path(number))
    return data if isinstance(data, dict) else None


def slugify(title):
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return slug[:SLUG_MAX].strip("-") or "work"


def refusal(record):
    """Why a ticket cannot be started, or None."""
    n = record.get("number")
    if record.get("type") == "epic":
        tasks = [f"#{t['number']}" for t in record.get("tasks") or []
                 if isinstance(t, dict) and t.get("state") != "CLOSED" and t.get("number")]
        return f"#{n} is an epic; start one of its tasks" + (f": {', '.join(tasks)}" if tasks else "")
    if record.get("status") == "closed":
        return f"#{n} is closed"
    if record.get("status") == "blocked":
        return f"#{n} is status:blocked; read its comments, then harness-board status {n} ready"
    if record.get("status") == "proposed":
        return f"#{n} is status:proposed; it waits for harness-board promote {n}"
    blockers = [f"#{b.get('number')}" for b in record.get("blocked_by") or []
                if isinstance(b, dict) and str(b.get("state", "")).upper() != "CLOSED"]
    if blockers:
        return f"#{n} is blocked by open {', '.join(blockers)}"
    return None


def branch_refs(repo, prefix):
    """Short names under a ref prefix (refs/heads/t/, refs/remotes/origin/t/), newest commit first."""
    out = git(repo.main, "for-each-ref", "--sort=-committerdate", "--format=%(refname)", prefix.rstrip("/"))
    names = []
    for ref in out.stdout.splitlines() if out.returncode == 0 else []:
        if ref.startswith(prefix):
            names.append(ref[len(prefix) - len("t/"):])
    return names


def ref_exists(repo, ref):
    return git(repo.main, "rev-parse", "--verify", "--quiet", ref + "^{commit}").returncode == 0


def fetch_origin(repo):
    if git(repo.main, "remote", "get-url", "origin").returncode != 0:
        warn("no origin remote; branching from the local main")
        return
    done = git(repo.main, "fetch", "origin")
    if done.returncode != 0:
        warn(f"git fetch origin failed ({last_line(done.stderr) or f'exit {done.returncode}'}); "
             "working from the local refs")


def ensure_exclude(repo):
    """`.claude/worktrees/` in the shared .git/info/exclude, so the main checkout never lists the worktrees."""
    path = os.path.join(repo.common_dir, "info", "exclude")
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError:
        text = ""
    except OSError as err:
        raise Problem(f"cannot read file {path}: {err.strerror or err}") from None
    wanted = {EXCLUDE_LINE, EXCLUDE_LINE.rstrip("/"), "/" + EXCLUDE_LINE, "/" + EXCLUDE_LINE.rstrip("/")}
    if any(line.strip() in wanted for line in text.splitlines()):
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(("" if not text or text.endswith("\n") else "\n") + EXCLUDE_LINE + "\n")
    except OSError as err:
        raise Problem(f"cannot write {path}: {err.strerror or err}") from None


def make_worktree(repo, number, title):
    """(branch, worktree, created): an existing worktree on t/N-*, else a new one on the right branch."""
    pattern = re.compile(rf"^t/{number}-.")
    git(repo.main, "worktree", "prune")                    # entries whose folder is gone would block the add
    for entry in worktree_entries(repo.main, git_ok):
        if entry.branch and pattern.match(entry.branch) and os.path.isdir(entry.path):
            return entry.branch, os.path.realpath(entry.path), False
    remote = [b for b in branch_refs(repo, "refs/remotes/origin/t/") if pattern.match(b)]
    local = [b for b in branch_refs(repo, "refs/heads/t/") if pattern.match(b)]
    branch = (remote or local or [f"t/{number}-{slugify(title)}"])[0]
    path = os.path.join(repo.worktrees_dir, branch.replace("/", "-"))
    if os.path.exists(path) and (not os.path.isdir(path) or os.listdir(path)):
        raise Problem(f"{path} exists but is not a worktree on {branch}; move it away, then start again")
    if branch in local:
        cmd = ["worktree", "add", path, branch]
    elif branch in remote:
        cmd = ["worktree", "add", "--track", "-b", branch, path, f"origin/{branch}"]
    else:
        base = next((ref for ref in ("origin/main", "main") if ref_exists(repo, ref)), None)
        if base is None:
            raise Problem(f"neither origin/main nor main exists in {repo.main}; nothing to branch from")
        cmd = ["worktree", "add", "--no-track", "-b", branch, path, base]
    os.makedirs(repo.worktrees_dir, exist_ok=True)
    git_ok(repo.main, *cmd)
    return branch, os.path.realpath(path), True


def catch_up(branch, worktree):
    """Fast-forward a clean worktree on `branch` that is behind origin/<branch> (a cloud session pushed there); a
    diverged branch or a dirty worktree behind it gets one warning and is left alone."""
    upstream = f"origin/{branch}"
    counts = git(worktree, "rev-list", "--left-right", "--count", f"HEAD...refs/remotes/{upstream}")
    if counts.returncode != 0:                              # no such branch on origin: nothing to catch up with
        return
    ahead, behind = (int(x) for x in counts.stdout.split())
    if not behind:
        return
    if ahead:
        warn(f"{branch} has diverged from {upstream} ({ahead} ahead, {behind} behind); left alone, merge or rebase "
             f"it by hand")
        return
    status = git(worktree, "status", "--porcelain")
    if status.returncode != 0 or status.stdout.strip():
        warn(f"{branch} is {behind} behind {upstream} but {worktree} has uncommitted changes; left alone")
        return
    done = git(worktree, "merge", "--ff-only", "--quiet", upstream)
    if done.returncode != 0:
        warn(f"cannot fast-forward {branch} to {upstream}: {last_line(done.stderr) or f'exit {done.returncode}'}")


def run_setup(repo, worktree):
    """HARNESS_WORKTREE_SETUP or the detected setup, in a new worktree; a failure is a warning."""
    cmd = setting("HARNESS_WORKTREE_SETUP", settings_env(repo.main))
    if not cmd:
        if os.path.isfile(os.path.join(worktree, "uv.lock")):
            cmd = "uv sync"
        elif os.path.isfile(os.path.join(worktree, "package-lock.json")):
            cmd = "npm ci"
    if not cmd:
        return
    try:
        done = subprocess.run(cmd, shell=True, cwd=worktree, capture_output=True, text=True, errors="replace",
                              stdin=subprocess.DEVNULL, timeout=SETUP_TIMEOUT)
    except subprocess.TimeoutExpired:
        warn(f"worktree setup `{cmd}` timed out after {SETUP_TIMEOUT} s in {worktree}")
        return
    except OSError as err:
        warn(f"worktree setup `{cmd}` could not run: {err.strerror or err}")
        return
    if done.returncode != 0:
        why = last_line(done.stderr) or last_line(done.stdout) or f"exit {done.returncode}"
        warn(f"worktree setup `{cmd}` failed in {worktree}: {why}")


def copy_includes(repo, worktree):
    """Copy the main checkout's gitignored files that match .worktreeinclude, when the worktree lacks them."""
    include = os.path.join(repo.main, ".worktreeinclude")
    if not os.path.isfile(include):
        return []
    listed = git(repo.main, "ls-files", "-z", "--others", "--ignored", f"--exclude-from={include}")
    if listed.returncode != 0:
        warn(f"cannot list the files .worktreeinclude names: {last_line(listed.stderr)}")
        return []
    inside = os.path.relpath(repo.worktrees_dir, repo.main).replace(os.sep, "/") + "/"
    paths = [p for p in listed.stdout.split("\0") if p and not p.startswith(inside)]
    if not paths:
        return []
    ignored = git(repo.main, "check-ignore", "-z", "--stdin", input="\0".join(paths) + "\0")
    if ignored.returncode not in (0, 1):                  # 1: none of them is ignored
        warn(f"git check-ignore failed: {last_line(ignored.stderr)}")
        return []
    copied = []
    for rel in sorted({p for p in ignored.stdout.split("\0") if p}):
        src, dst = os.path.join(repo.main, rel), os.path.join(worktree, rel)
        if os.path.lexists(dst) or not (os.path.isfile(src) or os.path.islink(src)):
            continue
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst, follow_symlinks=False)
            copied.append(rel)
        except OSError as err:
            warn(f"cannot copy {rel} into the worktree: {err.strerror or err}")
    return copied


def hostname():
    name = socket.gethostname() or "localhost"
    return name[:-len(".local")] if name.endswith(".local") else name


def issue_labels(repo, number):
    issue = issues(repo).view(number, "labels")
    labels = issue.get("labels") if isinstance(issue, dict) else None
    return [lb.get("name") for lb in labels or [] if isinstance(lb, dict)]


def start_ticket(repo, number, venue, draft_pr=None, announce=False):
    """Everything `start` does except printing; the ticket record, the branch and the worktree.

    A needs-input ticket's answers are read before `show` refreshes the ticket cache. The status goes to
    in-progress except from in-review (a revision pass) and from needs-input without an answer (waiting).
    `draft_pr`: dispatch's redispatch of a run that left only that open draft PR; a start comment names it.
    `announce`: a session's own start (`harness-work start`) comments "Started on" on a ticket already in-progress too
    (dispatch moved it there before the launch), so dispatch can see the session came up."""
    answers = []
    if "status:needs-input" in issue_labels(repo, number):
        found = board_json(repo, "answers", number, "--json")
        answers = found if isinstance(found, list) else []
    record = board_json(repo, "show", number, "--json")
    if not isinstance(record, dict):
        raise Problem(f"harness-board show {number} printed no ticket")
    why = refusal(record)
    if why:
        raise Problem(why)
    if record.get("type") == "ops":
        return start_ops(repo, number, venue, record, answers, announce)
    fetch_origin(repo)
    ensure_exclude(repo)
    branch, worktree, created = make_worktree(repo, number, record.get("title"))
    catch_up(branch, worktree)
    if created:
        run_setup(repo, worktree)
    copy_includes(repo, worktree)
    cache = read_cache(repo, number) or dict(record)
    if cache.get("branch") != branch or not cache.get("started_at"):
        cache["started_at"] = iso(now())
    cache.update(branch=branch, worktree=worktree)
    write_json(repo.ticket_path(number), cache)
    previous = record.get("status")
    waiting = previous == "needs-input" and not answers
    if previous not in ("in-progress", "in-review") and not waiting:
        board(repo, "status", number, "in-progress", "--comment", f"Started on {branch} ({hostname()}, {venue})")
    elif announce and previous == "in-progress":
        board(repo, "comment", number, "--body", f"Started on {branch} ({hostname()}, {venue})")
    if draft_pr:
        board(repo, "comment", number, "--body", f"Started again on {branch} ({hostname()}, {venue}): draft PR "
                                                 f"#{draft_pr} is open and the worktree may hold uncommitted work "
                                                 f"from the previous run")
    tier = record.get("tier") if record.get("tier") in TIERS else DEFAULT_TIER
    return {"number": number, "branch": branch, "worktree": worktree, "tier": tier,
            "title": record.get("title") or "", "previous_status": previous, "answers": answers,
            "waiting": waiting, "draft_pr": draft_pr,
            "type": record.get("type"), "size": record.get("size"), "risk": record.get("risk")}


def ops_dir(repo, number):
    """Where an ops run saves the before-values of ticket `number`, outside every repository."""
    return harness_home("ops", repo.key, str(number))


def start_ops(repo, number, venue, record, answers, announce):
    """start_ticket for an ops ticket (a record update, no code): no branch and no worktree; the before-values
    folder is created and named; the status moves as start_ticket's does."""
    before_dir = ops_dir(repo, number)
    try:
        os.makedirs(before_dir, exist_ok=True)
    except OSError as err:
        raise Problem(f"cannot create {before_dir}: {err.strerror or err}") from None
    cache = read_cache(repo, number) or dict(record)
    if not cache.get("started_at"):
        cache["started_at"] = iso(now())
    cache.update(branch=None, worktree=None, before_dir=before_dir)
    write_json(repo.ticket_path(number), cache)
    previous = record.get("status")
    waiting = previous == "needs-input" and not answers
    where = f"Started on the main checkout, ops: no branch ({hostname()}, {venue})"
    if previous not in ("in-progress", "in-review") and not waiting:
        board(repo, "status", number, "in-progress", "--comment", where)
    elif announce and previous == "in-progress":
        board(repo, "comment", number, "--body", where)
    tier = record.get("tier") if record.get("tier") in TIERS else DEFAULT_TIER
    return {"number": number, "branch": None, "worktree": None, "tier": tier, "title": record.get("title") or "",
            "previous_status": previous, "answers": answers, "waiting": waiting, "draft_pr": None,
            "type": "ops", "size": record.get("size"), "risk": record.get("risk"), "before_dir": before_dir}


@contextmanager
def dispatch_lock():
    path = harness_home("dispatch.lock")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        lock = open(path, "a")
    except OSError as err:
        raise Problem(f"cannot open dispatch lock {path}: {err}") from None
    with lock:
        deadline = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Problem(f"timed out waiting for dispatch lock {path}") from None
                time.sleep(0.05)
            except OSError as err:
                raise Problem(f"cannot lock {path}: {err}") from None
        yield


def handoff_path(repo, parent):
    return Path(harness_home("dispatch", "handoffs", f"{repo.key}-{parent}.json"))


def read_handoff(path):
    try:
        with path.open(encoding="utf-8") as source:
            request = json.load(source)
        if not isinstance(request, dict):
            raise ValueError("expected a request object")
        return request
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as err:
        raise Problem(f"cannot read post-land dispatch {path}: {err}") from None


def pending_handoffs():
    """(path, request) of each saved post-land dispatch that no run has served."""
    for path in sorted(Path(harness_home("dispatch", "handoffs")).glob("*.json")):
        request = read_json(path)
        if isinstance(request, dict) and isinstance(request.get("expires"), (int, float)) and not request.get("served"):
            yield path, request


def count(groups, key, item, kind, points=0):
    """Add one call of `kind` and `points` to the row of `groups` under `key`, made from `item` on its first call."""
    row = groups.setdefault(key, dict(item, calls=0, graphql=0, rest=0, refused=0, points=0))
    row["calls"] += 1
    row["points"] += points
    if kind in ("graphql", "rest"):
        row[kind] += 1
    return row


def writer_flags(repo, plugin, cwd, model, effort, env, sandbox="workspace-write"):
    """The checks of a writable launch in `cwd`, read with its exact flags: the scrubbed shell environment, saved
    main-clone trust, the guard hook enabled and trusted (`plugin`'s own adapter, or the main checkout's when the
    guards match, #600). A writer role (workspace-write, #594) also needs the effective sandbox. The orchestrator
    (full, #567) has none, and its interactive write_stdin shell, which the hooks do not see, is a gap the owner
    accepted (#601): it runs harness tools and edits no code.
    Returns the flags that close each configured MCP server."""
    target = Path(cwd)
    flags = codex.role_flags(model, effort, sandbox, cwd)
    config, hooks = codex_config.read_config(codex.codex_exe(), target, env, flags=flags)
    codex.check_shell_environment(config, env)
    if sandbox != "full":
        codex.check_writer_sandbox(config)
    home = Path(env.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    hook_file = home / "hooks.json"
    commands = [shlex.join(["python3", str((plugin / "hooks/codex_pretool.py").resolve())])]
    main_command, differs = codex_config.main_adapter(plugin.resolve())
    if main_command and not differs:
        commands.append(main_command)
    if not codex_config.trusts_clone(config, repo.main, target, hook_file):
        raise Problem("saved owner trust for the main clone and target worktree is required")
    if not any(codex_config.registered(hooks, target, hook_file, command) for command in commands):
        raise Problem("installed user guard hook must be enabled and trusted in the target worktree")
    return codex_config.mcp_flags(config)
