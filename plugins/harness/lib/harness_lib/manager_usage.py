"""What is left of the Claude, Gemini and Codex subscriptions, for the footer of harness-manager's list (#915).

start() reads them at most once an hour, in a process of its own (`harness-manager read-usage`), which nothing waits
for; read() is that process, and left() gives what it found. No model is called, and no credential of the environment
is used: Claude and agy each have a command for it, and Codex writes its limits into its session files.

usage.json (manager_state.py), {"started_at", "tools": {<tool>: {"left", "resets", "reset_at", "at"}}}: `started_at` is
when the last reading was started, written before it starts. So two lists start one, and one that fails or is killed is
followed by the next an hour later. `left` is in percent, `at` the time of the reading, `resets` the reset as the tool
gives it and `reset_at` as a UTC stamp, both null for a limit that has not begun to run.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import subprocess
import sys

from harness_lib import manager_state
from harness_lib.manager_runs import lines_back
from harness_lib.providers import availability
from harness_lib.text import as_list, parse_iso
from harness_lib.work_core import HERE, child_env, claude_exe, iso, now, run
from harness_lib.work_runs import epoch_time

EVERY = dt.timedelta(hours=1)
CLAUDE_SECONDS = 60     # /usage needs several
CODEX_FILES = 10        # newest session files with limits to compare, so empty sessions never hide a reading
WEEK = re.compile(r"Current week \(all models\): ([\d.]+)% used(?:.*?\bresets ([^\n(]+))?")
RESET = re.compile(r"(?:(\w{3} \d+)(?:, (\d{4}))?(?: at|,) )?(\d+)(:\d\d)?([ap]m)")


def start():
    """Start a reading, unless one was started in the last hour."""
    if os.environ.get("HARNESS_MANAGER_USAGE") == "off":
        return
    at = now()

    def claim(held):
        last = parse_iso(held.get("started_at"))
        return None if last and dt.timedelta(0) <= at - last < EVERY else {**held, "started_at": iso(at)}
    if manager_state.update("usage.json", claim):
        try:
            subprocess.Popen([sys.executable, os.path.join(HERE, "harness-manager"), "read-usage"], env=child_env(),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError:     # the next one is an hour later
            pass


def read():
    """Read each subscription. A tool that gives no reading keeps its last one, which left() drops after its reset."""
    folder = manager_state.path_of("")
    os.makedirs(folder, exist_ok=True)
    os.chdir(folder)        # in no project
    for tool, reading in (("codex", codex), ("gemini", gemini), ("claude", claude)):
        try:
            percent, resets, reset_at, at = reading()
        except Exception:   # it is not there, not logged in or says something else; the others are still read
            continue
        row = {"left": max(0, min(100, round(percent))), "resets": resets, "reset_at": reset_at and iso(reset_at),
               "at": iso(at)}
        manager_state.update("usage.json", lambda held: {**held, "tools": {**(held.get("tools") or {}), tool: row}})


def claude():
    """The week of all models, from the text of /usage."""
    done = run([claude_exe(), "-p", "/usage", "--output-format", "json", "--no-session-persistence"], env=child_env(),
               timeout=CLAUDE_SECONDS)
    used, resets = WEEK.search(json.loads(done.stdout)["result"]).groups()
    return 100 - float(used), resets and resets.strip(), resets and reset_time(resets), now()


def reset_time(text):
    """`Jan 4, 2027 at 9am` on this Mac's clock. Without a year, or as a time alone, it is the next one."""
    here = now().astimezone()
    day, year, hour, minutes, half = RESET.match(text).groups()
    when = dt.datetime.strptime(f"{day or format(here, '%b %d')} {year or here.year} {hour}{minutes or ':00'}{half}",
                                "%b %d %Y %I:%M%p")
    if not year and when < here.replace(tzinfo=None):
        when = when.replace(year=when.year + 1) if day else when + dt.timedelta(days=1)
    return when.astimezone()


def gemini():
    """The limit of agy that has the least left. One that has not begun to run has a reset in 1970."""
    buckets = [bucket for group in as_list(availability("gemini")[2]) for bucket in as_list(group.get("buckets"))]
    least = min((bucket for bucket in buckets
                 if isinstance(bucket, dict) and isinstance(bucket.get("remaining_fraction"), (int, float))
                 and not isinstance(bucket.get("remaining_fraction"), bool)),
                key=lambda b: b["remaining_fraction"])
    reset = parse_iso(least.get("reset_time"))
    if reset is None:
        raise ValueError("missing or unreadable Gemini reset_time")
    reset = reset if reset.timestamp() > 0 else None
    return 100 * least["remaining_fraction"], reset and iso(reset), reset, now()


def codex():
    """The newest limits in the session files."""
    home = os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")
    files = glob.glob(os.path.join(glob.escape(home), "sessions", "**", "*.jsonl"), recursive=True)

    def mtime(path):
        try:
            return os.path.getmtime(path)
        except OSError:
            return -1

    found = []
    for path in sorted(files, key=mtime, reverse=True):
        try:
            reading = last_limit(path)
        except OSError:
            continue
        if reading:
            found.append(reading)
            if len(found) >= CODEX_FILES:
                break
    at, limit = max(found, key=lambda item: item[0])
    reset = epoch_time(limit["resets_at"])
    return 100 - limit["used_percent"], iso(reset), reset, at


def last_limit(path):
    """(when, the primary limit) of the last line of a session file that has the limits; None without one."""
    with open(path, "rb") as fh:
        for line in lines_back(fh):
            if b'"rate_limits"' not in line:
                continue
            try:
                entry = json.loads(line)
                at, limit = parse_iso(entry["timestamp"]), entry["payload"]["rate_limits"]["primary"]
            except (ValueError, KeyError, TypeError):       # a line that is being written, or one without limits
                continue
            if at and limit:
                return at, limit
    return None


def left(at):
    """{tool: {"left", "resets", "at"}} of each tool whose limit has not been reset since its reading."""
    tools = manager_state.field("usage.json", "tools") or {}
    rows = [(tool, tools[tool]) for tool in ("claude", "gemini", "codex") if tool in tools]
    return {tool: {key: row[key] for key in ("left", "resets", "at")} for tool, row in rows
            if not row["reset_at"] or parse_iso(row["reset_at"]) > at}
