"""Dispatched run records, liveness, sweeps, and provider launchers for harness-work (#787)."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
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

from harness_lib import manager_state
from harness_lib.manager_chats import own_session_ids, stored_queue
from harness_lib.owner_comments import last_asked
from harness_lib.work_core import *
from harness_lib.work_budgets import *

PR_ROWS = 100

def runs_dir():
    return harness_home("runs")


def load_runs(ticket=None, *, strict=False):
    folder = runs_dir()
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".json") and not n.startswith(".")
                       and not n.endswith(".mcp.json"))        # a launch's MCP config file (#603), not a record
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []
    records = []
    for name in names:
        if ticket is not None and f"-{ticket}-" not in name:
            continue
        data = read_json(os.path.join(folder, name))
        if isinstance(data, dict):
            data.setdefault("id", name[:-len(".json")])
            records.append(data)
        elif strict:
            raise Problem(f"cannot read dispatch record {name}")
    return records


def run_path(record):
    return os.path.join(runs_dir(), f"{record['id']}.json")


@contextmanager
def runs_lock():
    """One writer of run records at a time (a lock on their folder), so that no save undoes the owner's stop (#842)."""
    folder = runs_dir()
    try:
        os.makedirs(folder, exist_ok=True)
        lock = os.open(folder, os.O_RDONLY)
    except OSError as err:
        raise Problem(f"cannot open {folder}: {err.strerror or err}") from None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)


def save_run(record):
    """Write a run record. Only save_stop changes the owner's stop (#842): the one on disk replaces the one in
    `record`, which may have been read before the stop, and so does the outcome `stopped` the run ended with. So does
    the end that the watchdog gave a hung run (`freed`, #922): its session is `stopped` too, but not by the owner."""
    with runs_lock():
        saved = read_json(run_path(record))
        saved = saved if isinstance(saved, dict) else {}
        if saved.get("freed") and not record.get("freed"):
            record.update({key: saved.get(key) for key in ("ended_at", "outcome", "error", "freed")})
        stop = saved.get("owner_stop")
        record.pop("owner_stop", None)
        if stop:
            record["owner_stop"] = stop
            if saved.get("outcome") == "stopped":
                record.update(ended_at=saved.get("ended_at"), outcome="stopped")
        write_json(run_path(record), record)


def save_stop(record, stop, **fields):
    """Set the owner's stop of a run (`{"at", "released_at"}`, or None to take it away) and `fields` on the record as
    it is on disk now; `record` becomes that."""
    with runs_lock():
        saved = read_json(run_path(record))
        if not isinstance(saved, dict):
            raise Problem(f"cannot read dispatch record {record['id']}")
        saved.pop("owner_stop", None)
        if stop:
            saved["owner_stop"] = stop
        saved.update(fields)
        write_json(run_path(saved), saved)
    record.clear()
    record.update(saved)


def owner_held(record):
    """Whether the ticket whose latest run is `record` waits for the owner's release (#842): `harness-work stop`
    marked the run, or it ended `stopped` (`claude stop`), and he has not released it since."""
    stop = record.get("owner_stop") or {}
    return bool(stop.get("at") or record.get("outcome") == "stopped") and not stop.get("released_at")


def held_tickets(records):
    """{ticket: its latest run} of the held tickets (owner_held) among one repository's `records`."""
    return {n: record for n, record in latest_runs(records).items() if owner_held(record)}


def stopped_why(n):
    return f"stopped by the owner; harness-work stop {n} --release"


def in_window(record):
    """Whether a ticket's latest run ended within REDISPATCH_WINDOW, or the owner released it within it (#842)."""
    ended = parse_iso(record.get("ended_at"))
    released = parse_iso((record.get("owner_stop") or {}).get("released_at"))
    return ended is not None and max(ended, released or ended) >= now() - REDISPATCH_WINDOW


def run_id(repo, number, started):
    return f"{repo.key}-{number}-{started.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(6)}"


def reserved(record):
    """Protect an unconfirmed launch from a concurrent sweep. Allow recovery if its dispatcher died."""
    if not record.get("dispatch_pid"):
        return False
    started = parse_iso(record.get("started_at"))
    if started is not None and now() < started + dt.timedelta(seconds=LAUNCH_TIMEOUT + START_WAIT):
        return True
    return pid_alive(record["dispatch_pid"], started)


def elapsed_seconds(text):
    """Seconds from ps's etime ([[dd-]hh:]mm:ss), or None."""
    days, _, clock = text.strip().rpartition("-")
    try:
        parts = [int(p) for p in clock.split(":")]
        day_count = int(days) if days else 0
    except ValueError:
        return None
    if not 1 <= len(parts) <= 3:
        return None
    hours, minutes, seconds = [0] * (3 - len(parts)) + parts
    return day_count * 86400 + hours * 3600 + minutes * 60 + seconds


def pid_alive(pid, launched=None):
    """Whether `pid` is still the process dispatch launched at `launched`: running, not a zombie, and not a
    recycled pid (a process that started well after the launch). The command line cannot tell: claude
    rewrites its process title to `claude`."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except (OSError, OverflowError):
        return True                                      # cannot establish that the process exited
    ps = shutil.which("ps") or "/bin/ps"
    try:
        done = subprocess.run([ps, "-o", "stat=,etime=", "-p", str(pid)], capture_output=True, text=True,
                              errors="replace", stdin=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return True                                     # cannot tell better than kill did
    fields = done.stdout.split()
    if done.returncode != 0 or not fields:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            pass
        return True                                      # failed probe, or insufficient evidence
    if fields[0].startswith("Z"):
        return False
    elapsed = elapsed_seconds(fields[1]) if len(fields) > 1 else None
    if launched is None or elapsed is None:
        return True
    began = now() - dt.timedelta(seconds=elapsed)
    return began <= launched + dt.timedelta(seconds=PID_SLACK)


def claude_agents(include_done=False):
    """{id: entry} from `claude agents --json`, or None when it cannot be read."""
    import harness_lib.cli as _cli
    cmd = [claude_exe(), "agents", "--json"] + (["--all"] if include_done else [])
    run_env = child_env()
    try:
        fast = _cli._INPROC_SUBPROCESS([str(a) for a in cmd], None, None, run_env) if _cli._INPROC_SUBPROCESS else None
        done = fast if fast is not None else subprocess.run(
            cmd, capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
            timeout=AGENTS_TIMEOUT, env=run_env,
        )
        data = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), None)
    if not isinstance(data, list):
        return None
    return {str(a["id"]): a for a in data if isinstance(a, dict) and a.get("id") is not None}


class Agents:
    """`claude agents --json` read at most once per variant, and the manager's tasks (#917) as they were before that."""

    def __init__(self):
        self.cache, self.tasks = {}, manager_state.tasks()

    def get(self, include_done=False):
        if include_done not in self.cache:
            self.cache[include_done] = claude_agents(include_done)
        return self.cache[include_done]

    def drop(self, bg_id):
        """Forget a session that was stopped after Claude was asked."""
        for listing in self.cache.values():
            (listing or {}).pop(bg_id, None)


def is_bg(record):
    return record.get("venue") == "bg" or bool(record.get("bg_id"))


def state_ended(state):
    """Whether a `claude agents` state means the session ended: any non-empty state that is not a live one."""
    return bool(state) and state not in LIVE_STATES


def is_cloud(record):
    return record.get("venue") == "cloud"


def is_codex(record):
    return record.get("driver") == "codex"


def is_gemini(record):
    return record.get("driver") == "gemini" or record.get("venue") == "gemini"


def pid_unknown(record):
    """A local launch with a saved worktree and no PID may have lost its dispatcher before it could save the PID."""
    pid = record.get("pid")
    has_pid = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
    local_launch = (is_codex(record) or is_gemini(record)
                    or (record.get("venue") == "headless" and record.get("dispatch_pid")))
    return bool(local_launch and not has_pid and record.get("worktree"))


def stop_open(record):
    """Whether the watchdog has closed this hung run (#922) and its worker must still be stopped."""
    freed = record.get("freed")
    return bool(freed) and not freed.get("stopped_at")


def closed(record):
    """Whether a run is over by its record: it has ended, and no stop is still open."""
    return bool(record.get("ended_at")) and not stop_open(record)


def run_live(record, agents):
    """Whether a run record still holds its ticket, whatever its driver: reserved, in the cloud,
    a bg session `claude agents` lists live (or cannot list), a Codex run whose pid cannot be checked (pid_unknown),
    else its pid alive. A run that has ended does so too while its stop is open (stop_open) and its worker is there."""
    if closed(record):
        return False
    if reserved(record) or is_cloud(record) or pid_unknown(record):
        return True
    if is_bg(record):
        if record.get("bg_id") in own_session_ids():
            return True
        listing = agents.get()
        if listing is None:
            return True                                 # cannot tell: never start a second run beside it
        entry = listing.get(str(record.get("bg_id")))
        return bool(entry) and not state_ended(entry.get("state"))
    return pid_alive(record.get("pid"), parse_iso(record.get("started_at")))


def tail_lines(path):
    """The lines of the last TAIL_BYTES of a file ([] when it cannot be read); the first may be cut."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - TAIL_BYTES))
            data = fh.read()
    except (OSError, TypeError):
        return []
    return data.decode("utf-8", errors="replace").splitlines()


def log_tail(path):
    return tail_lines(path)[-LOG_TAIL:]


def session_transcript(bg_id):
    """The main transcript of bg session `bg_id` (docs/research/usage-limit.md): the `linkScanPath` of
    ~/.claude/jobs/<bg_id>/state.json when that file names one that exists, else the newest
    ~/.claude/projects/*/<bg_id>*.jsonl (a subagent's file sits deeper and never matches); None when there is none."""
    if not SAFE_ID_RE.match(bg_id):
        return None
    claude_dir = os.path.join(os.path.expanduser("~"), ".claude")
    job = read_json(os.path.join(claude_dir, "jobs", bg_id, "state.json"))
    link = job.get("linkScanPath") if isinstance(job, dict) else None
    if isinstance(link, str) and os.path.isfile(link):
        return link
    found = glob.glob(os.path.join(glob.escape(os.path.join(claude_dir, "projects")), "*",
                                   glob.escape(bg_id) + "*.jsonl"))
    found = [path for path in found if os.path.isfile(path)]
    return max(found, key=os.path.getmtime) if found else None


def usage_limit_refusal(lines):
    """The usage-limit refusal a transcript ends on: its last main-thread assistant entry when that is an API error
    with apiError usage_limit_reached and no later user entry released it (usageLimitNote "release"); else None.
    The fields decide, never the words: the text changes between versions and is quoted elsewhere."""
    released = False
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "user" and entry.get("usageLimitNote") == "release":
            released = True
        elif entry.get("type") == "assistant" and not entry.get("isSidechain"):
            limited = entry.get("isApiErrorMessage") is True and entry.get("apiError") == USAGE_LIMIT_ERROR
            return entry if limited and not released else None
    return None


def session_refusal(bg_id):
    """The usage-limit refusal that the transcript of bg session `bg_id` ends on, else None."""
    path = session_transcript(bg_id)
    return usage_limit_refusal(tail_lines(path)) if path else None


def epoch_time(value):
    """A datetime from Unix seconds (a number, never a bool), or None."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    try:
        return dt.datetime.fromtimestamp(value, dt.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def refusal_reset(entry):
    """When a refusal's limit resets: apiErrorParams.rate_limit_info.resetsAt, else quotaLimits.resetsAt (Unix
    seconds), else its timestamp plus USAGE_LIMIT_HOURS; None when it gives none of them. The reset text is not
    read."""
    params = entry.get("apiErrorParams") if isinstance(entry.get("apiErrorParams"), dict) else {}
    info = params.get("rate_limit_info") if isinstance(params.get("rate_limit_info"), dict) else {}
    quota = entry.get("quotaLimits") if isinstance(entry.get("quotaLimits"), dict) else {}
    for value in (info.get("resetsAt"), quota.get("resetsAt")):
        when = epoch_time(value)
        if when is not None:
            return when
    at = parse_iso(entry.get("timestamp"))
    return at + dt.timedelta(hours=USAGE_LIMIT_HOURS) if at is not None else None


def refusal_text(entry):
    message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
    parts = message.get("content") if isinstance(message.get("content"), list) else []
    texts = [p.get("text") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
    return one_line(" ".join(texts)) or USAGE_LIMIT_ERROR


def note_usage_limit(record):
    """Mark the subscription budget exhausted until the reset of the usage-limit refusal that the transcript of a bg
    record's session ends on, when that reset is still ahead and this refusal has not marked it before; an exhaustion
    already running later is kept. The record keeps the refusal as `usage_limit` {"at", "until"} (budgets.json's
    entry is overwritten by `budget reset`), so after a reset only a new refusal marks it again. True when the record
    changed."""
    entry = session_refusal(str(record.get("bg_id") or ""))
    if entry is None:
        return False
    until = refusal_reset(entry)
    seen = entry.get("timestamp") or str(until)
    marked = record.get("usage_limit") if isinstance(record.get("usage_limit"), dict) else {}
    if until is None or until <= now() or marked.get("at") == seen:
        return False
    reason = f"usage limit: {refusal_text(entry)} (#{record.get('ticket')}, session {record.get('bg_id')})"
    with budget_lock():
        changed = extend_budget(load_budgets(), "subscription", until, reason[:REASON_MAX])
    if changed:
        warn(f"#{record.get('ticket')}: session {record.get('bg_id')} hit the subscription usage limit; the "
             f"subscription budget is exhausted until {iso(until)}")
    record["usage_limit"] = {"at": seen, "until": iso(until)}
    return True


def last_result(lines):
    """The last JSON object printed in the log (claude -p --output-format json prints one), or None."""
    for line in reversed(lines):
        text = line.strip()
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if isinstance(data, dict):
                return data
    return None


def matched_line(lines, pattern):
    for line in reversed(lines):
        if pattern.search(line):
            text = one_line(line)
            if len(text) > REASON_MAX:                  # a long JSON line: the part around the match
                found = pattern.search(text)
                at = max(0, (found.start() if found else 0) - REASON_MAX // 2)
                text = text[at:at + REASON_MAX]
            return text
    return None


def classify(lines):
    """(outcome, reason) of a finished headless run from its log tail.

    With a JSON result: is_error not true is `ok` whatever its text says; an API failure (terminal_reason
    api_error or an api_error_status) is `auth` on 401 and 403, `billing` on 402, `error` on 429 and 5xx, else told
    by the result text (claude's own message there: its start, or a 4xx naming the API key, the apiKeyHelper failing
    or the workspace header for `auth`), else `error`; any other is_error is `error` and its result text (the
    model's own words) is never read. Without a JSON result, the API-error lines of the tail are searched for
    billing and auth wording. Only `billing` and `auth` come with a reason."""
    result = last_result(lines)
    if result is None:
        lines = [line for line in lines if API_ERROR_RE.search(line)]
        for outcome, pattern in (("billing", BILLING_RE), ("auth", AUTH_RE)):
            line = matched_line(lines, pattern)
            if line:
                return outcome, line
        return "error", None
    if result.get("is_error") is not True:
        return "ok", None
    status = result.get("api_error_status")
    if isinstance(status, str) and status.strip().isdigit():
        status = int(status)
    if isinstance(status, bool) or not isinstance(status, int):
        status = None
    if result.get("terminal_reason") != "api_error" and status is None:
        return "error", None
    text = one_line(result.get("result") if isinstance(result.get("result"), str) else "")
    reason = (f"API error {status}: {text}" if status is not None else f"API error: {text}")[:REASON_MAX]
    if status in AUTH_STATUSES:
        return "auth", reason
    if status in BILLING_STATUSES:
        return "billing", reason
    if status == 429 or (status is not None and 500 <= status <= 599):    # transient whatever the text says
        return "error", None
    if BILLING_RESULT_RE.match(text):
        return "billing", reason
    if AUTH_RESULT_RE.match(text) or CREDENTIAL_RESULT_RE.search(text):
        return "auth", reason
    return "error", None


def classify_codex(record):
    """(outcome, the refusal's reset text) of a finished Codex run (#567) from its log, setting its `exit` from the
    wrapper's last CODEX_EXIT line (None without one: the wrapper was killed). Codex's usage-limit refusal is
    `usage-limit`; a completed turn with exit 0 is `ok`; anything else, a completed turn that exits non-zero too, is
    `error`."""
    lines = tail_lines(record.get("log"))
    record["exit"] = None
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == CODEX_EXIT:
            code = event.get("exit")
            record["exit"] = code if isinstance(code, int) and not isinstance(code, bool) else None
            break
    try:
        events = codex.read_events(record.get("log"))
    except (OSError, TypeError):
        return "error", None
    if events["usage_limit"]:
        return "usage-limit", events["reset"]
    return ("ok" if events["completed"] and record["exit"] == 0 else "error"), None


def classify_gemini(record):
    """(outcome, reason) of a finished Gemini dispatch run (#755) from its log."""
    lines = tail_lines(record.get("log"))
    record["exit"] = None
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == CODEX_EXIT:
            code = event.get("exit")
            record["exit"] = code if isinstance(code, int) and not isinstance(code, bool) else None
            break
    text = "\n".join(lines)
    if providers._agy_error_status(text) == "RESOURCE_EXHAUSTED":
        return "usage-limit", "Gemini usage limit (RESOURCE_EXHAUSTED)"
    succeeded = False
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("status") == "SUCCESS":
            succeeded = True
            break
    return ("ok" if succeeded and record["exit"] == 0 else "error"), None


def mtime_iso(path):
    try:
        return iso(dt.datetime.fromtimestamp(os.path.getmtime(path), dt.timezone.utc))
    except (OSError, TypeError, ValueError):
        return iso(now())


def sweep(records, agents, as_json=False, dry_run=False, protect=()):
    """Close the records whose run has ended; a billing or auth failure marks the api budget. A listed bg session
    whose ticket is finished has ended whatever its state says: it is stopped and its record closed. Saves. Under
    `dry_run` (dispatch --dry-run, #335) such a session is not stopped and its record is closed in memory only, with
    a `would stop session <id> (#N <state>)` line, so the plan still counts its slot free. A session whose ticket is
    before its land (before_landing, #422) is not finished: `blocked` (its turn over, #123) is stopped as above and
    ends `early`, `done` ends `early`, any other live state keeps its record open. A manual-land ticket in review
    (#451) is never before its land: its session is finished once `blocked`, `idle` or ended (ticket_finished), and
    a working one keeps its record open. The session this sweep runs in (own_session_ids, #491: the land's
    `dispatch --after N` runs inside ticket N's session) is never stopped: its record stays open for a later sweep.
    Every unended bg record's transcript is read for a usage-limit refusal, which marks the subscription budget (note_usage_limit): a limited
    session stays `blocked`, a live state. A Codex run (#567) is closed as a headless one once its pid has exited,
    classify_codex judging its log; `usage-limit` marks the codex budget (mark_codex_limit). One whose pid cannot be
    checked (pid_unknown, #568) stays open."""
    repos, logins = {}, {}
    own = own_session_ids()
    protect = set(protect).union(*(h["parents"] for _, h in pending_handoffs()))
    for record in records:
        if record.get("ended_at") or reserved(record):
            continue
        if is_cloud(record):
            sweep_cloud(record, repos, logins)
            continue
        finished = False                    # None: the ticket could not be read, warned once
        stop = False
        if is_bg(record):
            if note_usage_limit(record):
                save_run(record)
            if record.get("bg_id") in own:
                continue                    # the session performing this sweep is still running (#491)
            listing = agents.get(include_done=True)
            if listing is None:
                continue
            entry = listing.get(str(record.get("bg_id")))
            state = entry.get("state") if entry else None
            if entry is not None and state != "stopped":
                finished = ticket_finished(record, repos, state)
            stop = bool(finished) or (finished is False and state == "blocked" and ticket_landing(record, repos))
            if stop and record["id"] in protect and not state_ended(state):
                continue                    # a held land's worker keeps its slot until it exits
            if entry is not None and not state_ended(state) and not stop:
                continue
            if stop and dry_run:
                n = record.get("ticket")
                print(f"would stop session {record.get('bg_id')} (#{n} "
                      f"{finished_as(ticket_issue(record_repo(record, repos), n))})",
                      file=sys.stderr if as_json else sys.stdout, flush=True)
            elif stop:
                stop_session(record, as_json)
            record["ended_at"] = iso(now())
            if stop and not state_ended(state):
                outcome = "ok"              # a live state of a finished turn (before the land: early, below)
            else:
                outcome = ENDED_STATES.get(state, str(state)) if entry is not None else "unknown"
            code = entry.get("exitCode", entry.get("exit")) if entry is not None else None
            if isinstance(code, int) and not isinstance(code, bool):
                record["exit"] = code               # only when the listing gives one; headless runs keep null
            reason = None
        else:                               # headless, or a Codex run (#567): never stopped, closed once it exited
            if pid_unknown(record) or pid_alive(record.get("pid"), parse_iso(record.get("started_at"))):
                continue
            record["ended_at"] = mtime_iso(record.get("log"))
            if is_codex(record):
                outcome, reason = classify_codex(record)
                if outcome == "usage-limit":
                    mark_codex_limit(record, reason)
            elif is_gemini(record):
                outcome, reason = classify_gemini(record)
                if outcome == "usage-limit":
                    with budget_lock():
                        hold_open("gemini", reason or "Gemini usage limit (RESOURCE_EXHAUSTED)")
                    record["usage_limit"] = {"at": record.get("ended_at"), "until": None}
            else:
                outcome, reason = classify(log_tail(record.get("log")))
        # a bg `done` (or `blocked` stopped before the land) is judged like a headless `ok`; failed, stopped and the
        # rest never become early, nor does a run whose ticket is finished or could not be read (warned already)
        early = ended_early(record, repos) if outcome == "ok" and finished is False else None
        if early is not None:
            outcome = "early"
            if early.get("draft_pr"):
                record["draft_pr"] = early["draft_pr"]
            if early.get("ready_pr"):
                record["ready_pr"] = early["ready_pr"]
        record["outcome"] = outcome
        if outcome in ("billing", "auth") and not is_bg(record):
            exhaust("api", f"{outcome}: {reason}", EXHAUST_HOURS)
        if not (dry_run and stop):
            save_run(record)


def gh_login(repo, logins):
    """The gh user's login, asked once per command (a failure too); Problem when gh cannot say."""
    if "login" not in logins:
        try:
            logins["login"] = ghlib.gh(["api", "user", "--jq", ".login"], repo.main, pick=last_line,
                                       timeout=GH_TIMEOUT, describe=lambda a: " ".join(a[:2]),
                                       texts=WORK_GH_TEXTS).strip() or Problem("gh api user printed no login")
        except Problem as err:
            logins["login"] = err
    if isinstance(logins["login"], Problem):
        raise logins["login"]
    return logins["login"]


def cloud_marker(issue, login, since):
    """(marker, time, the comment's other lines) of the newest comment by `login` at or after `since` whose first
    line is a cloud marker, or None."""
    found = None
    for item in issue.get("comments") or []:
        if not isinstance(item, dict):
            continue
        author = item.get("author") if isinstance(item.get("author"), dict) else {}
        when = parse_iso(item.get("createdAt"))
        first, _, rest = str(item.get("body") or "").strip().partition("\n")
        if author.get("login") != login or when is None or when < since or first.strip() not in (CLOUD_DONE,
                                                                                                 CLOUD_BLOCKED):
            continue
        if found is None or when >= found[1]:
            found = (first.strip(), when, rest.strip())
    return found


def branch_merged(repo, branch, since):
    """Whether a pull request of `branch` (in any state) merged at or after `since`; False when the run names no
    branch. Branch names are reused (a reverted ticket starts a new run on the same t/<n>-x), so one merged before
    the run started is an earlier run's, and one without a readable mergedAt does not count (#295)."""
    if not branch:
        return False
    prs = issues(repo).pulls(branch, "all", PR_ROWS)
    rows = prs if isinstance(prs, list) else []
    for pr in rows:
        if not isinstance(pr, dict) or str(pr.get("state", "")).upper() != "MERGED":
            continue
        when = parse_iso(pr.get("mergedAt"))
        if when is not None and when >= since:
            return True
    return False


def sweep_cloud(record, repos, logins):
    """Close a cloud run from its ticket: the newest marker comment by the gh user since the start (done: ok;
    blocked: blocked, the owner asked through harness-board needs-input), else a closed ticket or a pull request of
    its branch merged since the start (ok), else 24 h since the start (unknown). Its status label never ends it: a cloud session
    can still be working on a ticket left needs-input or ready (#295). A failing gh call is one warning and leaves
    the run open. Saves when it closes."""
    n = record.get("ticket")
    if not isinstance(n, int):
        return
    started = parse_iso(record.get("started_at")) or now()
    try:
        repo = record_repo(record, repos)
        issue = issues(repo).view(n, "number,title,state,labels,comments")
        if not isinstance(issue, dict):
            raise Problem(f"gh issue view {n} printed no issue")
        marker = cloud_marker(issue, gh_login(repo, logins), started)
    except Problem as err:
        warn(f"#{n}: cannot read how its cloud run is doing: {err}")
        return
    if marker is not None:
        kind, when, rest = marker
        if kind == CLOUD_BLOCKED:
            question = rest or (f"The cloud session on {record.get('branch')} stopped blocked without a question; "
                                f"see {record.get('url')}")
            try:
                board(repo, "needs-input", n, "--question", question)
            except Problem as err:
                warn(f"#{n}: its cloud run is blocked, but the question could not be asked: {err}")
                return
        outcome, ended = ("blocked" if kind == CLOUD_BLOCKED else "ok"), iso(when)
    elif str(issue.get("state", "")).upper() == "CLOSED":
        outcome, ended = "ok", iso(now())
    else:
        try:
            merged = branch_merged(repo, record.get("branch"), started)
        except Problem as err:
            warn(f"#{n}: cannot tell whether a pull request of its cloud run merged: {err}")
            return
        if merged:
            outcome, ended = "ok", iso(now())
        elif now() - started >= CLOUD_SILENCE:
            outcome, ended = "unknown", iso(now())
        else:
            return
    record.update(ended_at=ended, outcome=outcome)
    save_run(record)


def ended_early(record, repos):
    """The issue when an `ok` run (headless, bg `done`, or bg `blocked` before the land) ended its turn before the work
    did: as without_pr gives it (left in progress with no ready pull request), or as before_landing gives it (left in
    review before the land of its ready pull request, #422). None, with a warning, when the repository or gh cannot
    tell. `repos` caches Repo by path."""
    n = record.get("ticket")
    if not isinstance(n, int):
        return None
    try:
        repo = record_repo(record, repos)
        return without_pr(repo, n, record.get("branch")) or before_landing(repo, n, record.get("branch"))
    except Problem as err:
        warn(f"#{n}: cannot check whether its run ended early: {err}")
        return None


def record_repo(record, repos):
    """The Repo a run record names, cached in `repos` by path; a Problem when it names none or it cannot be opened.
    Never the cwd's repository: its issue n may be another ticket."""
    path = str(record.get("repo") or "")
    if not path:
        raise Problem("the run record names no repository")
    if path not in repos:
        repos[path] = Repo(path)
    return repos[path]


def issue_finished(issue):
    """Whether a ticket's turn is over: its issue CLOSED (whatever labels it kept), or OPEN with status:in-review,
    status:needs-input or status:blocked (parked, #387). In progress, ready or without a status, it is not."""
    if not isinstance(issue, dict):
        return False
    state = str(issue.get("state", "")).upper()
    labels = [lb.get("name") for lb in issue.get("labels") or [] if isinstance(lb, dict)]
    return state == "CLOSED" or (state == "OPEN" and any(lb in FINISHED_STATUSES for lb in labels))


def finished_as(issue):
    """Why issue_finished says a ticket's turn is over: `closed`, or its finished status label."""
    if str(issue.get("state", "")).upper() == "CLOSED":
        return "closed"
    labels = [lb.get("name") for lb in issue.get("labels") or [] if isinstance(lb, dict)]
    return next((lb for lb in labels if lb in FINISHED_STATUSES), "finished")


def ticket_finished(record, repos, state=None):
    """Whether the ticket of a run is finished (issue_finished), never while it is before its land (before_landing,
    #422), nor, in review with `manual-land` (#451), while its session's `state` is live and not TURN_OVER_STATES (a
    revise pass still working); None, with a warning, when the repository or gh cannot tell (the issue, or the pull
    requests of an in-review ticket's branch), so the session is neither stopped nor counted ended."""
    n = record.get("ticket")
    if not isinstance(n, int):
        return None
    try:
        repo = record_repo(record, repos)
        issue = ticket_issue(repo, n)
        if not issue_finished(issue) or before_landing(repo, n, record.get("branch")) is not None:
            return False
        labels = [lb.get("name") for lb in issue.get("labels") or [] if isinstance(lb, dict)]
        working = state in LIVE_STATES and state not in TURN_OVER_STATES
        return not (working and str(issue.get("state", "")).upper() == "OPEN" and "status:in-review" in labels
                    and MANUAL_LAND in labels)
    except Problem as err:
        warn(f"#{n}: cannot tell whether its ticket is finished: {err}")
        return None


def ticket_landing(record, repos):
    """Whether the ticket of a run is before its land (before_landing); False when the repository or gh cannot tell,
    which ticket_finished, asking the same first, has warned about."""
    try:
        return before_landing(record_repo(record, repos), record.get("ticket"), record.get("branch")) is not None
    except Problem:
        return False


def stop_bg(record):
    """`claude stop <id>` for the bg session of a record: None when it stopped, else why it did not."""
    try:
        done = run([claude_exe(), "stop", str(record.get("bg_id"))], env=child_env(), timeout=STOP_TIMEOUT)
        return None if done.returncode == 0 else (last_line(done.stderr) or last_line(done.stdout)
                                                  or f"exit {done.returncode}")
    except Problem as err:
        return str(err)


def stop_session(record, as_json):
    """Stop the bg session of a finished ticket (its conversation is kept): `stopped session <id>` on stdout (stderr
    under --json, which keeps stdout whole), or one warning when it fails. A Codex run (#567) has no session to stop:
    its process group gets SIGTERM (stop_launched)."""
    if is_codex(record) or is_gemini(record):
        what = stop_launched(record)
        if what.startswith("could not"):
            warn(f"#{record.get('ticket')}: {what}")
        else:
            print(what, file=sys.stderr if as_json else sys.stdout, flush=True)
        return
    bg_id = str(record.get("bg_id"))
    why = stop_bg(record)
    if why is not None:
        warn(f"#{record.get('ticket')}: cannot stop session {bg_id}: {why}")
        return
    print(f"stopped session {bg_id}", file=sys.stderr if as_json else sys.stdout, flush=True)


def run_state(record, agents):
    if stop_open(record):
        return f"ended {record.get('outcome')}, not stopped yet"
    if record.get("ended_at"):
        if record.get("outcome") == "early":           # wins over an exit code: the 0 of a done bg run says less
            if record.get("ready_pr"):
                return f"ended before landing (PR #{record['ready_pr']})"
            pr = record.get("draft_pr")
            return f"ended early (draft PR #{pr})" if pr else "ended early (no PR)"
        exit_code = record.get("exit")
        if exit_code is not None:
            return f"exited {exit_code}"
        return f"ended {record.get('outcome') or '?'}"
    if reserved(record):
        return "starting"
    if is_cloud(record):
        return f"in the cloud ({record.get('url')})"
    if is_bg(record):
        listing = agents.get()
        entry = listing.get(str(record.get("bg_id"))) if listing else None
        if entry and not state_ended(entry.get("state")):
            return entry.get("state") or "live"
        return "unknown" if listing is None else "ended (run --sweep)"
    if pid_unknown(record):
        return "unknown (no pid)"
    alive = pid_alive(record.get("pid"), parse_iso(record.get("started_at")))
    return f"alive (pid {record.get('pid')})" if alive else "exited (run --sweep)"


def of_repo(record, repo):
    """By the repo field in any spelling of the main tree (runs before the canonical key), else by the id."""
    field = record.get("repo")
    return (field == repo.main or (isinstance(field, str) and field != "" and canonical_path(field) == repo.main)
            or str(record.get("id", "")).startswith(repo.key + "-"))


def ticket_records(records, repo, ticket):
    """A ticket sweep only acts on records that identify this checkout explicitly."""
    return [r for r in records if r.get("ticket") == ticket and isinstance(r.get("repo"), str)
            and r["repo"] and canonical_path(r["repo"]) == repo.main]


def claude_config_file():
    """Claude Code's config file, which holds the user and local MCP servers: $CLAUDE_CONFIG_DIR/.claude.json when
    that is set, else ~/.claude.json."""
    folder = (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip()
    return os.path.join(folder or os.path.expanduser("~"), ".claude.json")


def mcp_servers(data):
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return servers if isinstance(servers, dict) else {}


def dispatch_mcp(repo):
    """The MCP part of a dispatched Claude session (#603): {servers, chrome, easel}. HARNESS_DISPATCH_MCP (read like
    the routing settings) names the servers kept, comma-separated; each definition is the first found in the Claude
    config file's projects[<main>].mcpServers, <main>/.mcp.json, then its top-level mcpServers. claude-in-chrome and
    easel are kept by name and looked up nowhere. A name found nowhere is one warning; the launch goes ahead."""
    names = []
    for name in (setting("HARNESS_DISPATCH_MCP", settings_env(repo.main, ("settings.json",))) or "").split(","):
        name = name.strip()
        if name and name not in names:
            names.append(name)
    config = read_json(claude_config_file())
    projects = config.get("projects") if isinstance(config, dict) else None
    local = projects.get(repo.main) if isinstance(projects, dict) else None
    sources = [mcp_servers(local), mcp_servers(read_json(os.path.join(repo.main, ".mcp.json"))), mcp_servers(config)]
    servers, missing = {}, []
    for name in names:
        if name in DISPATCH_MCP_FLAGS:
            continue
        found = next((source[name] for source in sources if name in source), None)
        if found is None:
            missing.append(name)
        else:
            servers[name] = found
    if missing:
        warn(f"HARNESS_DISPATCH_MCP: no MCP config defines {', '.join(missing)} ({claude_config_file()}, "
             f"<main>/.mcp.json); launching without")
    return {"servers": servers, "chrome": "claude-in-chrome" in names, "easel": "easel" in names}


def mcp_argv(mcp, bg, rid):
    """The flags that close a session's MCP servers to the kept ones (#603); a bg session also drops Chrome and the
    easel plugin unless kept. The kept servers go to runs/<rid>.mcp.json, never the command line, where `ps` would
    show their env and headers secrets: write_json's mkstemp file is 0600 from creation and the rename keeps that.
    The file stays for the session's life. One `--mcp-config=<path>` token: the flag is variadic and would take the
    prompt."""
    path = os.path.join(runs_dir(), f"{rid}.mcp.json")
    write_json(path, {"mcpServers": mcp["servers"]})
    argv = ["--strict-mcp-config"]
    if bg and not mcp["chrome"]:
        argv.append("--no-chrome")
    if bg and not mcp["easel"]:
        argv += ["--settings", json.dumps(EASEL_OFF)]
    return argv + ["--mcp-config=" + path]


def start_bg(name, prompt, cwd, env, model, effort=None, flags=()):
    """Hand a new session to Claude's supervisor: the finished `claude --bg`, whose output names the session
    (BG_ID_RE). OSError when it cannot run, SubprocessError when it gave no answer within LAUNCH_TIMEOUT."""
    import harness_lib.cli as _cli
    argv = [claude_exe(), "--bg", "-n", name, "--permission-mode", "auto", "--model", model]
    argv += (["--effort", effort] if effort else []) + [*flags, prompt]
    fast = _cli._INPROC_SUBPROCESS([str(a) for a in argv], cwd, None, env) if _cli._INPROC_SUBPROCESS else None
    return fast if fast is not None else subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
        timeout=LAUNCH_TIMEOUT, env=env)


def launch(repo, ticket, record, effort=None, model=None, mcp=None, *, gemini_tuple=None):
    """Launch a reserved ticket. Use the launch time for pid identity after potentially slow worktree setup. A Claude
    launch (bg, headless) gets `model` and `mcp` (dispatch_mcp); an ops ticket keeps the account's MCP servers."""
    n = ticket["number"]
    venue, log = record["venue"], record["log"]
    record.update(worktree=ticket["worktree"], branch=ticket["branch"], started_at=iso(now()))
    if effort:
        record["effort"] = effort
    if model:
        record["model"] = model
    save_run(record)
    note = ""
    cwd = ticket["worktree"] or repo.main      # an ops ticket has no worktree: its session runs in the main checkout
    if ticket.get("draft_pr"):
        note = (f"\n\nThe previous run ended early: draft PR #{ticket['draft_pr']} is open and the worktree may "
                f"hold uncommitted work from that run. Read `git status` and the PR's review comments before "
                f"deciding what to do.")
    prompt = f"/harness:work {n}" + note
    if venue == "codex":
        launch_codex(repo, ticket, record, note)
    elif venue == "gemini":
        launch_gemini(repo, ticket, record, note, gemini_tuple)
    elif venue == "headless":
        settings = json.dumps({"apiKeyHelper": api_key_cmd()})
        argv = [claude_exe(), "-p", prompt, "--permission-mode", "auto", "--output-format", "json",
                "--settings", settings, "--model", model]
        if effort:
            argv += ["--effort", effort]
        argv += mcp_argv(mcp, False, record["id"])
        try:
            with open(log, "ab") as out:
                proc = subprocess.Popen(argv, cwd=cwd, start_new_session=True, stdout=out,
                                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=child_env(repo))
        except OSError as err:
            return failed(record, f"cannot launch {argv[0]}: {err.strerror or err}")
        record["pid"] = proc.pid
    else:
        name = f"{repo.name} #{n} {ticket.get('title') or ''}".strip()
        # an ops ticket needs the account's connectors
        flags = [] if ticket["type"] == "ops" else mcp_argv(mcp, True, record["id"])
        try:
            done = start_bg(name, prompt, cwd, child_env(repo), model, effort, flags)
        except (OSError, subprocess.SubprocessError) as err:
            return failed(record, f"cannot launch {claude_exe()} --bg: {err}")
        try:
            with open(log, "a", encoding="utf-8") as out:
                out.write(done.stdout + done.stderr)
        except OSError:
            pass
        m = BG_ID_RE.search(done.stdout + "\n" + done.stderr)
        if done.returncode != 0 or not m:
            why = last_line(done.stderr) or last_line(done.stdout) or f"exit {done.returncode}"
            return failed(record, f"claude --bg gave no session id: {why}")
        record["bg_id"] = m.group(1)
    save_run(record)
    return record


def launch_codex(repo, ticket, record, note):
    """The Codex driver's session for a started ticket (#567): `codex exec` with full access, writer_flags' full-access
    trust and guard checks and its MCP servers closed, CODEX_CODER at CODEX_EFFORT, in the worktree, detached under the
    CODEX_WRAPPER sh (the record's pid, its process group's leader), the log taking its output and the wrapper's exit
    line, `-o <id>.final`. Its stdin is the rendered work skill, `Arguments: N` and the
    draft-PR `note`; its environment is a role's (codex.role_settings_env, credentials scrubbed) with
    HARNESS_DRIVER=codex, no role and the plugin's bin and shim first on PATH; a fallback launch (#574) adds
    HARNESS_DRIVER_FROM=fallback, so the session's own dispatches decide the driver from the owner's settings."""
    plugin = Path(here_dir()).parent
    cwd, model, effort = ticket["worktree"], CODEX_CODER, CODEX_EFFORT
    env = codex.role_settings_env(child_env(repo), Path.home(), cwd)
    env.update(HARNESS_DRIVER="codex", HARNESS_SESSION_PROJECT=repo.main,
               PATH=os.pathsep.join([here_dir(), str(plugin / "shim"), env.get("PATH", "")]))
    env.pop("HARNESS_ROLE", None)
    env.pop("HARNESS_TICKET", None)
    env.pop(drivers.FALLBACK_MARK, None)
    if record.get("driver_from") == "fallback":
        env[drivers.FALLBACK_MARK] = "fallback"
    try:
        prompt = render_skill(plugin, "work") + f"\n\nArguments: {ticket['number']}" + note + "\n"
        extra = writer_flags(repo, plugin, cwd, model, effort, env, "full")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as err:
        raise Problem(f"cannot prepare the Codex launch: {err}") from None
    record.update(model=model, effort=effort)
    argv = codex.exec_argv(model, effort, "full", cwd, os.path.join(runs_dir(), f"{record['id']}.final"), extra)
    try:
        with tempfile.TemporaryFile() as stdin, open(record["log"], "ab") as out:
            stdin.write(prompt.encode("utf-8"))
            stdin.seek(0)
            proc = subprocess.Popen(["/bin/sh", "-c", CODEX_WRAPPER, "sh", *argv], cwd=cwd, start_new_session=True,
                                    stdin=stdin, stdout=out, stderr=subprocess.STDOUT, env=env)
    except OSError as err:
        return failed(record, f"cannot launch {argv[0]}: {err.strerror or err}")
    record["pid"] = proc.pid


def gemini_preflight(repo):
    """Verify consent, availability, hold and host writer capability before starting a Gemini dispatch (#755).
    Returns the verified execution tuple, or raises Problem."""
    allowed, consent_detail = providers.consent(repo.main, "gemini", "writer")
    if not allowed:
        raise Problem(f"Gemini not ready: {consent_detail}; nothing started")
    gemini_hold()
    available, avail_detail, _ = providers.availability("gemini")
    if not available:
        raise Problem(f"Gemini not ready: {avail_detail}; nothing started")
    _, cap_detail, verified_tuple = providers.gemini_observation(Path(here_dir()) / "harness-gemini", repo.main, "writer", now())
    if verified_tuple is None:
        raise Problem(f"Gemini not ready: {cap_detail}; nothing started")
    return verified_tuple


def launch_gemini(repo, ticket, record, note, verified_tuple):
    """Launch a detached agy session on the verified writer tuple for a started ticket (#755)."""
    plugin = Path(here_dir()).parent
    cwd = ticket["worktree"]
    if not isinstance(verified_tuple, dict):
        raise Problem("cannot prepare the Gemini launch: missing verified writer tuple")
    model = verified_tuple["model"]
    mode = verified_tuple["mode"]
    exe = verified_tuple["executable"]
    env = codex.role_settings_env(child_env(repo), Path.home(), cwd)
    for secret_file in providers.CREDENTIAL_FILES:
        env.pop(secret_file, None)
    env.update(
        HARNESS_DRIVER="gemini",
        HARNESS_HEADLESS="1",
        HARNESS_SESSION_PROJECT=repo.main,
        PATH=os.pathsep.join([here_dir(), str(plugin / "shim"), env.get("PATH", "")]),
    )
    env.pop("HARNESS_ROLE", None)
    env.pop("HARNESS_TICKET", None)
    env.pop(drivers.FALLBACK_MARK, None)
    if record.get("driver_from") == "fallback":
        env[drivers.FALLBACK_MARK] = "fallback"
    try:
        prompt = render_skill(plugin, "work", provider="gemini") + f"\n\nArguments: {ticket['number']}" + note + "\n"
    except (OSError, ValueError) as err:
        raise Problem(f"cannot prepare the Gemini launch: {err}") from None
    record.update(model=model, mode=mode)
    agy_log = os.path.join(runs_dir(), f"{record['id']}.agy.log")
    record["agy_log"] = agy_log
    argv = [exe, "--print", prompt, "--output-format", "json", "--mode", mode, "--model", model, "--log-file", agy_log]
    try:
        with open(record["log"], "ab") as out:
            proc = subprocess.Popen(
                ["/bin/sh", "-c", CODEX_WRAPPER, "sh", *argv],
                cwd=cwd,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                env=env,
            )
    except OSError as err:
        return failed(record, f"cannot launch {argv[0]}: {err.strerror or err}")
    record["pid"] = proc.pid


def started_comments(repo, n):
    """How many "Started on" comments ticket n carries."""
    comments = issues(repo).comments(n, fresh=True)     # each look asks again: the wait is for a new one
    return sum(1 for c in comments or [] if isinstance(c, dict) and str(c.get("body") or "").startswith("Started on"))


def start_wait(records=None):
    raw = os.environ.get("HARNESS_START_WAIT")
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    if records:
        items = [item[0] if isinstance(item, tuple) else item for item in records]
        if any(isinstance(r, dict) and is_gemini(r) for r in items):
            return GEMINI_START_WAIT
    return START_WAIT


def gemini_agy_log_path(record):
    """Path to a dispatched Gemini session's .agy.log file, or None."""
    log_path = record.get("agy_log")
    if not log_path:
        raw_log = record.get("log")
        if isinstance(raw_log, str) and raw_log.endswith(".log"):
            log_path = raw_log[:-4] + ".agy.log"
        elif record.get("id"):
            log_path = os.path.join(runs_dir(), f"{record['id']}.agy.log")
    return log_path if isinstance(log_path, str) and log_path else None


def gemini_streaming_alive(record, *, recent_seconds=GEMINI_STREAM_GRACE):
    """True when a Gemini run's PID is alive and its .agy.log shows recent API streaming or conversation activity."""
    if not is_gemini(record):
        return False
    if not pid_alive(record.get("pid"), parse_iso(record.get("started_at"))):
        return False
    log_path = gemini_agy_log_path(record)
    if not log_path or not os.path.isfile(log_path):
        return False
    try:
        st = os.stat(log_path)
        if time.time() - st.st_mtime > recent_seconds:
            return False
        with open(log_path, "rb") as fh:
            if st.st_size > 65536:
                fh.seek(-65536, os.SEEK_END)
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return False
    return "streamGenerateContent" in tail or bool(GEMINI_CONV_CREATED_RE.search(tail))


def clean_start_for_rollback(repo, record):
    """True when ticket `record['ticket']` is still OPEN + status:in-progress with zero commits, zero edits, and no
    open PR on its branch — safe to roll back from status:in-progress -> status:ready after a failed/stalled start."""
    n = record.get("ticket")
    if not isinstance(n, int):
        return False
    try:
        repo._issues.pop((repo.main, n), None)
        issues(repo).drop(n)
        issue = ticket_issue(repo, n)
    except Problem:
        return False
    if not isinstance(issue, dict) or str(issue.get("state", "")).upper() != "OPEN":
        return False
    labels = [lb.get("name") for lb in issue.get("labels") or [] if isinstance(lb, dict)]
    if "status:in-progress" not in labels:
        return False
    branch = record.get("branch")
    try:
        if any(str(pr.get("state", "")).upper() == "OPEN" for pr in branch_prs(repo, branch)):
            return False
    except Problem:
        return False
    wt = record.get("worktree")
    if wt and os.path.isdir(wt):
        dirty = git(wt, "status", "--porcelain")
        if dirty.returncode != 0 or dirty.stdout.strip():
            return False
        base = next((ref for ref in ("origin/main", "main") if ref_exists(repo, ref)), None)
        if base:
            ahead = git(wt, "rev-list", "--count", f"{base}..HEAD")
            if ahead.returncode != 0 or ahead.stdout.strip() not in ("", "0"):
                return False
    return True


def rollback_clean_start(repo, record, *, dry_run=False):
    """Roll a clean stranded status:in-progress ticket back to status:ready. Returns True if rolled back (or would be)."""
    if not clean_start_for_rollback(repo, record):
        return False
    if dry_run:
        return True
    n = record["ticket"]
    try:
        board(repo, "status", n, "ready")
    except Problem as err:
        warn(f"#{n}: could not roll back status:in-progress to status:ready: {err}")
        return False
    repo._issues.pop((repo.main, n), None)
    issues(repo).drop(n)
    record["rolled_back_to_ready"] = True
    save_run(record)
    return True


def stop_launched(record):
    """Stop the session of a launch that never started (a bg session by `claude stop`, a headless run by a signal to
    its process group, started with start_new_session); a clause for the error line saying what happened."""
    if is_bg(record):
        bg_id = str(record.get("bg_id"))
        why = stop_bg(record)
        return f"stopped session {bg_id}" if why is None else f"could not stop session {bg_id}: {why}"
    pid = record.get("pid")
    if not pid_alive(pid, parse_iso(record.get("started_at"))):
        return "it had exited"
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return "it had exited"
    except OSError as err:
        return f"could not stop pid {pid}: {err.strerror or err}"
    return f"stopped pid {pid}"


def end_run(record):
    """End a live run for the owner (#842), or a hung one (#922): `claude stop`, or SIGTERM and a wait until its process
    group is gone, so that it starts nothing more. A Problem when it did not end."""
    what = stop_launched(record)
    if what.startswith("stopped pid"):
        pid, deadline = record["pid"], clock().monotonic() + STOP_GRACE
        while roles.group_live(pid):
            if clock().monotonic() >= deadline:
                what = f"could not stop pid {pid}: still running {STOP_GRACE} s after SIGTERM"
                break
            clock().sleep(0.05)
    if what.startswith("could not"):
        raise Problem(f"run {record['id']} of #{record['ticket']}: {what}")


def confirm_started(repo, pending):
    """Wait together, up to HARNESS_START_WAIT seconds (default 60; 180 for Gemini) in all, for each launched session's
    own `harness-work start` to comment "Started on" (more such comments than `before`, counted ahead of its launch).
    `pending` is a list of (record, before); `before` None: nothing to compare. Returns {ticket: why} for those that
    did not start (#367). An actively streaming Gemini process is left running instead of being SIGTERMed. A session
    that never starts is stopped, ended in error, rolled back to status:ready if its worktree is clean, and announced
    via macOS notification so failures never go quiet."""
    wait = start_wait(pending)
    waiting = [(record, before) for record, before in pending if before is not None]
    bad, deadline = {}, clock().monotonic() + wait
    while waiting:
        for item in list(waiting):
            record, before = item
            n = record["ticket"]
            saved = read_json(run_path(record))
            if isinstance(saved, dict) and owner_held(saved):       # harness-work stop during this wait (#842)
                waiting.remove(item)
                bad[n] = "stopped by the owner"
                continue
            gone = not is_bg(record) and not pid_alive(record.get("pid"), parse_iso(record.get("started_at")))
            try:
                seen = started_comments(repo, n) > before   # read after `gone`: a comment just before exit counts
            except Problem:
                seen = False                                # a failed read is "not yet"; the deadline decides
            if seen:
                waiting.remove(item)
            elif gone:
                waiting.remove(item)
                why = (f"the session exited before it posted \"Started on\" on #{n}; its run record is left "
                       f"for the sweep to classify")
                bad[n] = why
                rolled = rollback_clean_start(repo, record)
                note = f"{repo.name} #{n} exited before starting" + (" (rolled back to ready)" if rolled else "")
                send_notification("Harness: dispatch failed", note)
        left = deadline - clock().monotonic()
        if not waiting or left <= 0:
            break
        try:
            poll = max(0.005, float(os.environ.get("HARNESS_POLL_SECONDS") or 0.25))
        except ValueError:
            poll = 0.25
        clock().sleep(min(poll, left))
        if clock().monotonic() > deadline:             # a round may still start exactly at the deadline
            break
    for record, _ in waiting:
        n = record["ticket"]
        if gemini_streaming_alive(record):
            warn(f"#{n}: agy pid {record.get('pid')} is actively streaming (no \"Started on\" comment yet after "
                 f"{wait:g} s); leaving running")
            continue
        why = (f"the session did not start within {wait:g} s (no \"Started on\" comment on #{n}); "
               f"{stop_launched(record)}")
        end_failed(record, why)
        rolled = rollback_clean_start(repo, record)
        bad[n] = one_line(why)
        note = f"{repo.name} #{n}: {one_line(why)}" + (" (rolled back to ready)" if rolled else "")
        send_notification("Harness: dispatch failed", note)
    for record, _ in pending:
        if record.pop("dispatch_pid", None) is not None:
            save_run(record)
    return bad


def end_failed(record, why):
    record.pop("dispatch_pid", None)
    record.update(ended_at=iso(now()), outcome="error", error=one_line(why))
    save_run(record)


def failed(record, why):
    """A launch that never ran: recorded as ended in error, so the next dispatch picks the ticket up again."""
    end_failed(record, why)
    raise Problem(why)


def on_pty(argv, cwd, env, timeout):
    """(exit code, output) of `argv` with its stdout and stderr on a pseudo-terminal and stdin on /dev/null: the
    output without ANSI escapes, carriage returns and other control characters; the exit code None when it ran past
    `timeout` seconds and was killed. Problem when it cannot start."""
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", CLOUD_WINSIZE[0], CLOUD_WINSIZE[1], 0, 0))
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=slave, stderr=slave,
                                start_new_session=True)
    except OSError as err:
        os.close(master)
        raise Problem(f"cannot launch {argv[0]}: {err.strerror or err}") from None
    finally:
        os.close(slave)
    chunks, deadline, timed_out = [], time.monotonic() + timeout, False
    try:
        while True:
            left = deadline - clock().monotonic()
            if left <= 0:
                timed_out = True
                break
            if not select.select([master], [], [], min(left, 1.0))[0]:
                if proc.poll() is not None:             # exited, while something it started holds the terminal
                    break
                continue
            try:
                data = os.read(master, 65536)
            except OSError:                             # EIO: every writer has closed the terminal
                break
            if not data:
                break
            chunks.append(data)
    finally:
        os.close(master)
    if timed_out:
        proc.kill()
    try:
        code = proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = proc.wait()
    text = ANSI_RE.sub("", b"".join(chunks).decode("utf-8", errors="replace")).replace("\r", "")
    return (None if timed_out else code), CONTROL_RE.sub("", text)


def cloud_prompt(slug, ticket, verify, context):
    """The whole instruction a cloud session gets: it loads no harness plugin, so nothing else tells it how to work."""
    n, branch = ticket["number"], ticket["branch"]
    api = f"repos/{slug}/issues/{n}/comments"
    check = f"`{verify}`" if verify else "that the project's CLAUDE.md names"
    return f"""Work ticket #{n} of the GitHub repository {slug} on the branch {branch}, as a plain worker. The harness \
plugin, its hooks, skills and tools (harness-board, harness-pr, harness-red) are not loaded here and nothing enforces \
tests first, so this prompt is the whole process. Review, the pull request, CI and landing happen later on the \
owner's Mac.

1. First check that `git remote get-url origin` works and that `git push --dry-run origin {branch}` succeeds. If \
either fails, stop and say so: a session cloned from a seed bundle (no Claude GitHub integration) can never push.
2. Stay on {branch}: never commit to, push or merge main, and open no pull request.
3. Tests first: write the tests the ticket names, run them and see them fail, then change the source until they pass. \
Never delete, skip or loosen a test.
4. Run the verify command {check} until it passes, commit with a message that names #{n}, and push {branch} to origin.
5. `gh issue` and `gh pr` do not work here (GraphQL is blocked); use `gh api` REST. Read the ticket's comments with \
`gh api {api}`; comment with `gh api {api} -F body=@<file>`.
6. Done and pushed: comment with `{CLOUD_DONE}` as the first line, then what changed, the tail of the verify output \
and one `Ruling: <choice>, because <reason>` line per choice you made that the ticket left open.
7. Blocked by a question about product behavior, something hard to undo, or security, credentials or personal data: \
push what you have, then comment with `{CLOUD_BLOCKED}` as the first line and the question on the lines after it, \
and stop. Do not guess.

The ticket:

{context.strip()}
"""


def launch_cloud(repo, ticket, prompt):
    """`claude --cloud <prompt> --on-branch <branch>` for a started, pushed ticket, on a pseudo-terminal; the run
    record (venue cloud, cloud_id, url). A failure, or output without a session URL, ends the record in error; billing
    wording there marks the cloud budget exhausted."""
    n = ticket["number"]
    started = now()
    rid = run_id(repo, n, started)
    log = os.path.join(runs_dir(), f"{rid}.log")
    os.makedirs(runs_dir(), exist_ok=True)
    record = {"id": rid, "ticket": n, "repo": repo.main, "worktree": ticket["worktree"], "branch": ticket["branch"],
              "venue": "cloud", "log": log, "started_at": iso(started), "ended_at": None, "exit": None,
              "outcome": None}
    argv = [claude_exe(), "--cloud", prompt, "--on-branch", ticket["branch"]]
    try:
        code, text = on_pty(argv, ticket["worktree"], child_env(), CLOUD_TIMEOUT)
    except Problem as err:
        failed(record, str(err))
    try:
        with open(log, "a", encoding="utf-8") as out:
            out.write(text)
    except OSError:
        pass
    found = CLOUD_URL_RE.search(text)
    if code != 0 or found is None:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        last = lines[-1] if lines else ""
        if code is None:
            why = f"claude --cloud timed out after {CLOUD_TIMEOUT} s" + (f": {last}" if last else "")
        elif code != 0:
            why = f"claude --cloud failed: {last or f'exit {code}'}"
        else:
            why = f"claude --cloud started no session: {last or 'no output'}"
        billing = matched_line(lines, CLOUD_BILLING_RE)
        if billing:
            exhaust("cloud", f"billing: {billing}", EXHAUST_HOURS)
            why += f"; the cloud budget is marked exhausted for {EXHAUST_HOURS:g} h"
        failed(record, why)
    record.update(cloud_id=found.group(1), url=found.group(0))
    save_run(record)
    return record


def ticket_issue(repo, n):
    """Ticket n's issue (number, title, state, stateReason, labels); a failing gh call raises Problem. One command reads
    each issue once: the sweep's finished and early checks, dispatch's redispatch and the branch judge share it, a
    failure included."""
    key = (repo.main, n)
    if key not in repo._issues:
        try:
            repo._issues[key] = issues(repo).view(n, "number,title,state,stateReason,labels")
        except Problem as err:
            repo._issues[key] = err
    found = repo._issues[key]
    if isinstance(found, Problem):
        raise found
    return found


def without_pr(repo, n, branch):
    """The issue of ticket n when it is OPEN and status:in-progress and `branch` has no ready pull request in any
    state (none, or only drafts), else None; its `draft_pr` is the newest open draft's number, or None. A failing
    gh call raises Problem. One command asks gh once per ticket and branch: dispatch's sweep
    and its redispatch share the answer, a failure included."""
    key = (repo.main, n, branch)
    if key not in repo._without_pr:
        try:
            repo._without_pr[key] = ask_without_pr(repo, n, branch)
        except Problem as err:
            repo._without_pr[key] = err
    found = repo._without_pr[key]
    if isinstance(found, Problem):
        raise found
    return found


def branch_prs(repo, branch, strict=False):
    """The pull requests of `branch` in any state, newest first (a failing gh call raises Problem; with `strict` so
    does an answer that is not a list, which otherwise reads as none)."""
    prs = issues(repo).pulls(branch, "all", PR_ROWS) if branch else []
    if strict and not isinstance(prs, list):
        raise Problem(f"gh pr list --head {branch} printed no list of pull requests")
    return [pr for pr in prs if isinstance(pr, dict)] if isinstance(prs, list) else []


def resume_state(repo, branch, worktree):
    """(resume, pr) of a started ticket: `pr` is the newest open pull request of the branch (a draft counts), else
    None; `resume` is true when there is such a PR or the branch carries commits beyond origin/main (main without an
    origin), false on a fresh start."""
    opened = [pr.get("number") for pr in branch_prs(repo, branch) if str(pr.get("state", "")).upper() == "OPEN"]
    pr = opened[0] if opened else None
    base = next((ref for ref in ("origin/main", "main") if ref_exists(repo, ref)), None)
    ahead = git(worktree, "rev-list", "--count", f"{base}..HEAD") if base else None
    commits = ahead is not None and ahead.returncode == 0 and ahead.stdout.strip() not in ("", "0")
    return pr is not None or commits, pr


def ask_without_pr(repo, n, branch):
    issue = ticket_issue(repo, n)
    if not isinstance(issue, dict) or str(issue.get("state", "")).upper() != "OPEN":
        return None
    labels = [lb.get("name") for lb in issue.get("labels") or [] if isinstance(lb, dict)]
    if "status:in-progress" not in labels:
        return None
    rows = branch_prs(repo, branch)
    if any(pr.get("isDraft") is not True for pr in rows):    # a ready one, merged or closed too: a normal end
        return None
    drafts = [pr.get("number") for pr in rows if str(pr.get("state", "")).upper() == "OPEN"]   # newest first
    return dict(issue, draft_pr=drafts[0] if drafts else None)


def before_landing(repo, n, branch):
    """The issue of ticket n when it is OPEN and status:in-review without manual-land and `branch` has an open pull
    request that is not a draft, else None; its `ready_pr` is the newest such PR's number. `harness-pr ready` sets
    in-review before /harness:work lands (#383), so a run that ended there ended before its land (#422); a
    manual-land ticket's run ends there, since only the owner lands it (#451). A failing gh call, or a PR
    answer that is not a list, raises Problem. One command asks gh once per ticket and branch, as without_pr does."""
    key = (repo.main, n, branch)
    if key not in repo._landing:
        try:
            repo._landing[key] = ask_before_landing(repo, n, branch)
        except Problem as err:
            repo._landing[key] = err
    found = repo._landing[key]
    if isinstance(found, Problem):
        raise found
    return found


def ask_before_landing(repo, n, branch):
    issue = ticket_issue(repo, n)
    if not isinstance(issue, dict) or str(issue.get("state", "")).upper() != "OPEN":
        return None
    labels = [lb.get("name") for lb in issue.get("labels") or [] if isinstance(lb, dict)]
    if "status:in-review" not in labels or MANUAL_LAND in labels:      # manual-land: the owner lands it (#451)
        return None
    ready = [pr.get("number") for pr in branch_prs(repo, branch, strict=True)    # newest first
             if str(pr.get("state", "")).upper() == "OPEN" and pr.get("isDraft") is not True]
    return dict(issue, ready_pr=ready[0]) if ready else None


def latest_runs(records):
    """{ticket: its latest started record} among one repository's `records`."""
    latest = {}
    for record in records:
        n = record.get("ticket")
        if isinstance(n, int) and (n not in latest
                                   or str(record.get("started_at")) > str(latest[n].get("started_at"))):
            latest[n] = record
    return latest


def counted_tries(records, since=None):
    """{ticket: its tries that count toward REDISPATCH_MAX} among one repository's `records`: the runs that ended
    within the window. One that ended UNCOUNTED (billing, auth and usage-limit: the budget's failure, not the
    ticket's) does not count, unless the watchdog started it: each of its starts counts, whatever became of it (#836).
    `since` ({ticket: a datetime or None}): only the tries of that ticket that began after that time count."""
    cutoff, tries, since = now() - REDISPATCH_WINDOW, {}, since or {}
    for record in records:
        n, ended = record.get("ticket"), parse_iso(record.get("ended_at"))
        if not isinstance(n, int) or ended is None or ended < cutoff:
            continue
        if since.get(n) and (parse_iso(record.get("started_at")) or now()) <= since[n]:
            continue
        if record.get("started_by") == WATCHDOG or record.get("outcome") not in UNCOUNTED:
            tries[n] = tries.get(n, 0) + 1
    return tries


def tries_to_limit(repo, records, n):
    """Ticket n's tries among `records` (counted_tries) that count to REDISPATCH_MAX. While the queue is on, only those
    that began after the ticket's newest question or parking (#944). Its comments are read only when it is at the limit;
    Problem when they cannot be."""
    tries = counted_tries(records).get(n, 0)
    if tries < REDISPATCH_MAX or not stored_queue()["on"]:
        return tries
    return counted_tries(records, {n: last_asked(issues(repo).comments(n), gh_login(repo, {}))}).get(n, 0)


def redispatch_candidates(repo, records, live, *, capped_only=False, only=None):
    """Tickets whose last run ended (within the window) before the work did: in progress without a ready pull request
    (without_pr), or in review before the land of its ready one (before_landing, #422). Dispatched again, by either
    driver, unless REDISPATCH_MAX tries of the ticket, of both drivers, count within the window (tries_to_limit).
    (candidates, skipped, the id of the record each skipped ticket's cap rests on: its latest started). `capped_only`
    skips the gh check for tickets under the cap, whose answer the caller would discard. `only` (a set of ticket
    numbers) considers just those tickets. One the owner stopped (owner_held, #842) is skipped before the cap counts."""
    ended_runs = counted_tries(records)
    out, skipped, capped_ids = [], [], {}
    for n, record in sorted(latest_runs(records).items()):
        if only is not None and n not in only:
            continue
        if n in live or not in_window(record):
            continue
        if capped_only and ended_runs.get(n, 0) < REDISPATCH_MAX:
            continue
        try:
            issue = (without_pr(repo, n, record.get("branch"))
                     or before_landing(repo, n, record.get("branch")))
            tries = tries_to_limit(repo, records, n) if issue and not owner_held(record) else 0
        except Problem as err:
            warn(f"#{n}: cannot check whether its ended run needs another: {err}")
            continue
        if issue is None:
            continue
        if owner_held(record):
            skipped.append({"number": n, "why": stopped_why(n)})
            continue
        again = record.get("outcome") or "ended"
        if tries >= REDISPATCH_MAX:
            days = REDISPATCH_WINDOW.days
            how = (f"in {days} days with PR #{issue['ready_pr']} still not landed" if issue.get("ready_pr") else
                   f"without a ready pull request in {days} days")
            skipped.append({"number": n, "why": f"{tries} runs ended {how} (last: {again} at "
                                                f"{record.get('ended_at')}); run it in this session with "
                                                f"/harness:work {n}, or wait for the window",
                            "runs": tries,"window_days": days, "advice": f"/harness:work {n}"})
            capped_ids[n] = record.get("id")
            continue
        out.append({"number": n, "title": issue.get("title") or "", "tier": None, "again": again,
                    "draft_pr": issue.get("draft_pr"), "ready_pr": issue.get("ready_pr")})
    return out, skipped, capped_ids


def live_runs(records, agents):
    """{ticket: its first live record} among `records`."""
    live = {}
    for record in records:
        if isinstance(record.get("ticket"), int) and run_live(record, agents):
            live.setdefault(record["ticket"], record)
    return live


def role_block(repo, n, *, worktree=None):
    """Unsettled writers and live or uncertain roles block the next admission."""
    try:
        records = roles.roles_of(repo.key, n, worktree=worktree)
        for record in records:
            if worktree is not None and record["role"] not in WRITER_ROLES:
                continue
            if "writer_owner" in record and not parse_iso(record.get("released_at")):
                return f"unsettled writer {record['id']}"
            if not parse_iso(record.get("ended_at")) and roles.role_live(record):
                return f"live or uncertain role run {record['id']}"
    except (Problem, OSError, KeyError, TypeError, ValueError) as err:
        return f"role runs that cannot be read ({one_line(str(err))})"
    return None


GEMINI_CONV_CREATED_RE = re.compile(r"\bCreated conversation ([0-9a-fA-F-]+)\b")
GEMINI_CONV_START_RE = re.compile(r'\bconversationID="([0-9a-fA-F-]+)"')


def gemini_conversation_id(record):
    """The Antigravity conversation UUID recorded by a dispatched Gemini session's agy log, else None."""
    log_path = record.get("agy_log")
    if not log_path:
        raw_log = record.get("log")
        if isinstance(raw_log, str) and raw_log.endswith(".log"):
            log_path = raw_log[:-4] + ".agy.log"
        elif record.get("id"):
            log_path = os.path.join(runs_dir(), f"{record['id']}.agy.log")
    if isinstance(log_path, str) and os.path.isfile(log_path):
        try:
            with open(log_path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    match = GEMINI_CONV_CREATED_RE.search(line) or GEMINI_CONV_START_RE.search(line)
                    if match:
                        return match.group(1)
        except OSError:
            pass
    raw_log = record.get("log")
    if isinstance(raw_log, str) and os.path.isfile(raw_log):
        try:
            for line in tail_lines(raw_log):
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("conversation_id"), str) and obj["conversation_id"].strip():
                    return obj["conversation_id"].strip()
        except OSError:
            pass
    return None


def admit_writer(repo, n, worktree):
    why = role_block(repo, n, worktree=worktree)
    if why:
        raise Problem(why)
    agents = Agents()
    thread = os.environ.get("CODEX_THREAD_ID")
    conv = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    for record in load_runs(n, strict=True):
        if not of_repo(record, repo):
            continue
        if record.get("ticket") != n:
            raise Problem(f"cannot identify dispatch record {record['id']} for ticket #{n}")
        if not run_live(record, agents):
            continue
        if is_bg(record):
            listing = agents.get()
            entry = listing.get(str(record.get("bg_id"))) if listing is not None else None
            own = (not thread and entry and entry.get("state") in LIVE_STATES
                   and record.get("bg_id") in own_session_ids())
        elif is_codex(record) and thread and not pid_unknown(record):
            own = codex.read_events(record["log"])["thread_id"] == thread
        elif is_gemini(record) and not pid_unknown(record):
            if conv:
                own = not thread and gemini_conversation_id(record) == conv
            else:
                own = not thread and record.get("pid") == os.getsid(0)
        else:
            own = not thread and not is_cloud(record) and record.get("pid") == os.getsid(0)
        if not own or os.path.realpath(record.get("worktree") or "") != worktree:
            raise Problem(f"active or uncertain dispatch {record['id']} owns ticket #{n}")
