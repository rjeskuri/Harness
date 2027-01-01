"""The places that hung workers hold (#922): while the queue is on, each tick of `harness-work watchdog` frees them
before it restarts or starts anything.

free_places() closes a run whose session stands at a usage limit that has reset, and ends a run, or a working chat of
the manager, that has written nothing for SILENT minutes. The record of a run is closed first and its worker is stopped
after that, since a run that ends `stopped` counts as the owner's own stop. In between, and for as long as the stop
fails, `freed` without `stopped_at` stands in the record, and the run keeps its place (work_runs.py, stop_open).

silence.json keeps what was counted so far, {"runs": {<run id, or task:<id>>: {"written_at", "silent", "at"}}}: the
newest write, the counted seconds since then, and the last tick. Only time between two ticks that are at most GAP apart
counts, so a Mac that slept ends nothing. This module is loaded only while the queue is on. Contract:
docs/contracts/bin-tools.md, watchdog.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import datetime as dt
import glob
import os

from harness_lib import roles
from harness_lib.cli import Problem
from harness_lib.fleet import ACTIVE_STATES, WAITING_STATES
from harness_lib.manager_chats import own_session_ids
from harness_lib.manager_runs import last_answer
from harness_lib.manager_state import field, save_task, tasks, update
from harness_lib.reviews import shortened
from harness_lib.text import first_line, harness_home, one_line, parse_iso, session_folder
from harness_lib.work_core import REASON_MAX, dispatch_lock, iso, now, warn
from harness_lib.work_dispatch import _alert_once as alert_once, chat_state, stop_refusal
from harness_lib.work_roles import stop_ticket_roles
from harness_lib.work_runs import (end_run, gemini_agy_log_path, is_bg, is_gemini, record_repo, refusal_reset, reserved,
                                   run_live, save_run, session_refusal, session_transcript, stop_bg, stop_open)

SILENT = 120        # minutes without a write after which a worker hangs
GAP = 600           # seconds: a longer time between two ticks counts as nothing
REASON = f"wrote nothing for {SILENT} minutes"


def free_places(records, agents):
    """Free the places of hung workers among the run `records` and the manager's tasks, and first finish the stops that
    an earlier tick left open: [{"line", "why", "stopped"}]. `records` and `agents` are the tick's and are kept up to
    date. What could not be stopped has one warning and is tried again by the next tick."""
    at, repos = now().replace(microsecond=0), {}
    rows = [stop_run(record, repos, agents) for record in records if stop_open(record)]
    known, counts, runs, chats = field("silence.json", "runs"), {}, [], []
    known = known if isinstance(known, dict) else {}

    def silent(key, paths, since):
        """Whether the worker `key`, which writes to `paths` and started at `since`, hangs; its count is kept."""
        counts[key] = counted(known.get(key), newest(paths, since or at), at)
        return counts[key]["silent"] >= SILENT * 60

    for record in records:
        if (record.get("ended_at") or not isinstance(record.get("ticket"), int) or reserved(record)
                or stop_refusal(record) or not run_live(record, agents)):       # stop_refusal: also a cloud run
            continue
        try:
            paths = written_by(record, record_repo(record, repos).key)
        except Problem as err:
            warn(f"watchdog: cannot tell whether run {record['id']} of #{record['ticket']} hangs: {err}")
            continue
        hangs = silent(record["id"], paths, parse_iso(record.get("started_at")))
        if not is_bg(record):
            runs += [(record, "error", REASON)] if hangs else []
            continue
        reset, state = limit(record["bg_id"]), session_state(record["bg_id"], agents)
        if state is None:       # Claude does not answer: the session may have ended by itself
            continue
        if reset and reset <= at and state not in ACTIVE_STATES:
            runs.append((record, "usage-limit", f"its usage limit reset at {iso(reset)}, and it did not go on"))
        elif hangs and not (reset and reset > at):
            runs.append((record, "error", REASON))

    for task in agents.tasks:
        short = task["bg_id"]
        if short and short not in own_session_ids() and chat_state(task, agents) == "working":
            hangs = silent(f"task:{task['id']}", session_files(short), parse_iso(task.get("started_at") or task["at"]))
            reset = limit(short)
            if hangs and session_state(short, agents) and not (reset and reset > at):
                chats.append(task)

    try:
        update("silence.json", lambda _: {"runs": counts})
    except Problem as err:
        warn(f"watchdog: the silence of the workers is not counted: {err}")
    for record, outcome, why in runs:
        before = dict(record)
        record.update(ended_at=iso(at), outcome=outcome, error=why, freed={"at": iso(at), "stopped_at": None})
        try:
            save_run(record)
        except Problem as err:      # nothing is stopped whose record does not say why
            record.clear()
            record.update(before)
            warn(f"watchdog: cannot close run {record['id']} of #{record['ticket']}: {err}")
            continue
        rows.append(stop_run(record, repos, agents))
    return rows + [stop_chat(task, agents) for task in chats]


# --------------------------------------------------------------- what a worker writes
def session_files(short):
    """The transcript of a background session and those of its subagents, in the folder beside it with its id."""
    path = session_transcript(short)
    if path is None:
        return []
    return [path, *glob.glob(os.path.join(glob.escape(os.path.splitext(path)[0]), "**", "*.jsonl"), recursive=True)]


def written_by(record, key):
    """The files that a run writes to while it works. `key` is its repository's."""
    n = record["ticket"]
    paths = [harness_home("repos", key, "finish", f"{n}.json"),
             *(role.get("log") for role in roles.roles_of(key, n, strict=False))]
    if is_bg(record):       # its log has only what the launch printed
        return paths + session_files(record["bg_id"])
    paths.append(record.get("log"))
    if is_gemini(record):
        paths.append(gemini_agy_log_path(record))
    elif record.get("venue") == "headless" and record.get("worktree"):      # its record has no session id
        folder = os.path.join(os.path.expanduser("~"), ".claude", "projects",
                              session_folder(os.path.realpath(record["worktree"])))
        paths += glob.glob(os.path.join(glob.escape(folder), "**", "*.jsonl"), recursive=True)
    return paths


def newest(paths, since):
    """When one of `paths` was last written, and not before `since`."""
    times = [since]
    for path in filter(None, paths):
        try:
            times.append(dt.datetime.fromtimestamp(os.path.getmtime(path), dt.timezone.utc))
        except OSError:
            pass
    return max(times)


def counted(entry, written, at):
    """The entry of silence.json after the tick at `at`, for a worker that wrote last at `written`. One that is new, or
    that has written since `entry`, has 0 seconds."""
    written, silent = parse_iso(iso(written)), 0
    try:
        before, gap = parse_iso(entry["written_at"]), (at - parse_iso(entry["at"])).total_seconds()
        if written <= before:
            written, silent = before, int(entry["silent"]) + (int(gap) if 0 < gap <= GAP else 0)
    except (KeyError, TypeError, ValueError):       # no entry, or a damaged one
        pass
    return {"written_at": iso(written), "silent": silent, "at": iso(at)}


# --------------------------------------------------------------- what Claude says of a session
def limit(short):
    """When the usage limit resets that the session stands at, also in the past; None without one."""
    refusal = session_refusal(short)
    return refusal_reset(refusal) if refusal else None


def session_state(short, agents):
    """The state of a session, "" without one; None when Claude does not answer."""
    listing = agents.get()
    return None if listing is None else listing.get(short, {}).get("state") or ""


# --------------------------------------------------------------- stopping
def stop_run(record, repos, agents):
    """Stop the worker of a closed run and then the live roles of its ticket, which would keep the ticket from a new
    run. Only then is the stop no longer open. Its row of the report."""
    n, why = record["ticket"], None
    line = f"{os.path.basename(record['repo'])}#{n}"
    if record["outcome"] == "error":
        asked = ""
        if is_bg(record) and session_state(record["bg_id"], agents) in WAITING_STATES:
            asked = first_line(last_answer(record["bg_id"])[2])
        alert_once(f"{record['id']}:hung", "Harness: hung run ended",
                   shortened(f"{line} {record['error']}" + (f". It asked: {asked}" if asked else ""), REASON_MAX))
    try:
        if run_live(record, agents):
            why = stop_refusal(record)
            if why:
                raise Problem(why)
            end_run(record)
            agents.drop(record.get("bg_id"))
        stop_ticket_roles(record_repo(record, repos), n)
        record["freed"]["stopped_at"] = iso(now())
        save_run(record)
    except (Problem, OSError) as err:
        why = one_line(err)
        warn(f"watchdog: {line} is not stopped, the next tick tries again: {why}")
    return {"line": line, "why": record.get("error"), "stopped": why is None}


def stop_chat(task, agents):
    """Stop a chat of the manager and end its task with the reason; its row of the report. Until the stop has worked
    the task stays as it is, so the chat keeps its place."""
    short = task["bg_id"]
    why = stop_bg(task)
    if why is None:
        agents.drop(short)
        try:
            with dispatch_lock():       # no start reads or writes the task in between
                stored = next((each for each in tasks() if each["id"] == task["id"]), None)
                if stored and not stored.get("plan"):
                    save_task({**stored, "state": "ended", "ended_at": iso(now()), "result": f"stopped: it {REASON}"})
        except Problem as err:
            warn(f"watchdog: chat {short} is stopped, but its task cannot say why: {err}")
    else:
        warn(f"watchdog: chat {short} of {task['project']} is not stopped, the next tick tries again: {why}")
    return {"line": f"task:{task['id']}", "why": REASON, "stopped": why is None}
