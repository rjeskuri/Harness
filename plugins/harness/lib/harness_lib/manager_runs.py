"""What this Mac knows of the work, for harness-manager (#914, #926): the run records, the tickets' records, Claude's
background sessions and what their transcripts end on. It only reads them; closing a run's record and marking a budget
are a sweep's (work_runs.py).

A session is known by its short id, the `bg_id` of a run's record. One that the owner opened by hand has none, so it
is never among them. Contract: docs/contracts/bin-tools.md, harness-manager.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import glob
import json
import os
import statistics

from harness_lib.fleet import ACTIVE_STATES, WAITING_STATES
from harness_lib.paths import canonical_path, path_key
from harness_lib.text import as_list, harness_home, parse_iso, read_json
from harness_lib.work_core import ENDED_STATES, RECENT, USAGE_LIMIT_ERROR, iso, now
from harness_lib.work_dispatch import active_runs, inactive_runs, machine_capacity
from harness_lib.work_runs import (is_bg, latest_runs, load_runs, mtime_iso, refusal_reset, run_live,
                                   session_transcript, tail_lines, usage_limit_refusal)

BLOCK = 64 * 1024       # bytes of a transcript read at once
NEWEST, FEWEST = 20, 3  # runs that say how long a ticket takes: the newest so many, and never fewer than three


def ticket_record(main, n):
    """The record of ticket `n` of the main checkout `main`; {} without one."""
    record = read_json(harness_home("repos", path_key(main), "tickets", f"{n}.json"))
    return record if isinstance(record, dict) else {}


def chat_plans(main, chats):
    """{epic: (the chat, how many tickets, how many open questions)} of the plans (#942) that one of `chats`, by their
    short ids, created for the main checkout `main`, from what `harness-board plan apply` keeps of each. One that is
    not whole on GitHub yet is left out."""
    found, folder = {}, harness_home("repos", path_key(main), "plans")
    for path in glob.glob(os.path.join(glob.escape(folder), "*.json")) if chats else []:
        plan = read_json(path)
        if isinstance(plan, dict) and plan.get("whole") and plan.get("session") in chats:
            found[plan["epic_number"]] = (plan["session"], len(plan["task_numbers"]), plan["open_questions"])
    return found


def limit_reset(short):
    """When the usage limit that the session's transcript ends on resets; None without one, or once it has reset."""
    path = session_transcript(short)
    refusal = usage_limit_refusal(tail_lines(path)) if path else None
    until = refusal_reset(refusal) if refusal else None
    return iso(until) if until and until > now() else None


def lines_back(fh):
    """The lines of a binary file, the last one first, read a block at a time from its end."""
    at, cut = fh.seek(0, os.SEEK_END), []       # cut: the parts of a line whose start is not read yet, the last first
    while at > 0:
        size = min(BLOCK, at)
        at -= size
        fh.seek(at)
        *lines, end = fh.read(size).split(b"\n")
        cut.append(end)
        if lines:
            yield b"".join(reversed(cut))
            yield from reversed(lines[1:])
            cut = lines[:1]
    yield b"".join(reversed(cut))


def entries_back(short):
    """The entries of a session's transcript, the last one first, read as far as the caller asks: a transcript can be
    large. None come from one that is not there or cannot be read."""
    path = session_transcript(short)
    if path is None:
        return
    try:
        with open(path, "rb") as fh:
            for line in lines_back(fh):
                try:
                    entry = json.loads(line)
                except ValueError:      # an empty line, or one that is being written
                    continue
                if isinstance(entry, dict):
                    yield entry
    except OSError:
        return


def last_time(short):
    """When a session ended: the time of the last entry of its transcript that has one, else None."""
    return next(filter(None, (parse_iso(entry.get("timestamp")) for entry in entries_back(short))), None)


def last_answer(short):
    """(when a session last answered, whether that was a usage-limit refusal, the text of its last whole answer).

    The time is that of its last main-thread assistant entry, a tool call too, so it is another one at a second
    permission prompt; None without such an entry. The text is every text of the last message that has one, whose
    entries share its id; a refusal is no answer. "" without one."""
    last, message, texts = {}, None, []
    for entry in entries_back(short):
        if entry.get("type") != "assistant" or entry.get("isSidechain"):
            continue
        last = last or entry
        if entry.get("apiError") == USAGE_LIMIT_ERROR:
            continue
        said = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        if texts and (said.get("id") is None or said["id"] != message):
            break
        found = [part["text"] for part in as_list(said.get("content"))
                 if part.get("type") == "text" and isinstance(part.get("text"), str) and part["text"].strip()]
        if found:
            message, texts = said.get("id"), found + texts
    return parse_iso(last.get("timestamp")), last.get("apiError") == USAGE_LIMIT_ERROR, "\n\n".join(texts)


class Machine:
    """The run records and the sessions, each read once: `runs`, all records; `records`, those of each main checkout;
    `sessions`, what `claude agents` lists, by short id; `read`, whether Claude answered; `resets`, for each session
    that waits, when the usage limit it stopped at resets, or None when it waits for the owner."""

    def __init__(self, agents):
        found = agents.get(include_done=True)
        agents.cache[False] = found         # run_live asks without the ended sessions; one answer serves both
        self.agents, self.read, self.sessions = agents, found is not None, found or {}
        self.resets = {short: limit_reset(short) for short, session in self.sessions.items()
                       if session.get("state") in WAITING_STATES}
        self.runs, self.records, mains = load_runs(), {}, {}
        for record in self.runs:
            repo = record.get("repo")
            if isinstance(repo, str) and repo:
                main = mains[repo] = mains.get(repo) or canonical_path(repo)
                self.records.setdefault(main, []).append(record)

    def workers(self):
        """The workers in use on this Mac and their limit, counted as a dispatch does."""
        found = machine_capacity(active_runs(self.runs, inactive_runs(self.runs, self.agents)))
        return {"used": found["live"], "max": found["max"]}

    def ticket_hours(self):
        """How long a ticket takes: the median of the newest runs that ended `ok`, in any project; None when they are
        too few to tell."""
        times = [(parse_iso(record.get("ended_at")), parse_iso(record.get("started_at"))) for record in self.runs
                 if record.get("outcome") == "ok"]
        newest = sorted((pair for pair in times if all(pair)), reverse=True)[:NEWEST]
        if len(newest) < FEWEST:
            return None
        return statistics.median((end - start).total_seconds() / 3600 for end, start in newest)

    def session(self, record):
        return self.sessions.get(str(record.get("bg_id")), {})

    def waits(self, record):
        """Whether the session of a run waits for the owner."""
        short = str(record.get("bg_id"))
        return short in self.resets and not self.resets[short]

    def is_live(self, record):
        """run_live, and what only the session tells: one in the state `needs-input` has not ended, and one that works
        again is live although its run was closed."""
        state = self.session(record).get("state")
        return bool(run_live(record, self.agents) or state in ACTIVE_STATES
                    or (state in WAITING_STATES and not record.get("ended_at")))

    def live(self, main):
        """{ticket: its latest live run} of a main checkout."""
        return latest_runs([record for record in self.records.get(main, []) if self.is_live(record)])

    def ended(self, main, live):
        """{ticket: (its last run, when that ended, how)} of a main checkout, for the tickets without a run in `live`
        whose last one ended in the last 24 hours."""
        found, since = {}, now() - RECENT
        for n, record in latest_runs(self.records.get(main, [])).items():
            if n in live:
                continue
            at, how = record.get("ended_at"), record.get("outcome")
            if not at:      # no sweep has closed it yet: it ended when its session or its log was last written
                path = session_transcript(str(record.get("bg_id"))) if is_bg(record) else record.get("log")
                at, how = mtime_iso(path), ENDED_STATES.get(self.session(record).get("state"))
            if (parse_iso(at) or since) > since:
                found[n] = (record, at, how or "unknown")
        return found

    def chats(self, mains):
        """{main checkout: {"works", "waits", "ended"}}, the background sessions in it, each part a list of (session,
        when it ended or None); under None those in any other folder. The session of a run is no chat, nor is the one
        of a task whose plan is created (#942). One that will work after a usage limit works; `ended` has those that
        ended in the last 24 hours."""
        others = {str(record.get("bg_id")) for main in mains for record in self.records.get(main, [])}
        others |= {task["bg_id"] for task in self.agents.tasks if task.get("plan")}
        found, since = {main: {"works": [], "waits": [], "ended": []} for main in [*mains, None]}, now() - RECENT
        for short, session in self.sessions.items():
            state, end = session.get("state"), None
            if session.get("kind") != "background" or short in others:
                continue
            if state in ACTIVE_STATES or self.resets.get(short):
                part = "works"
            elif short in self.resets:
                part = "waits"
            else:
                part, end = "ended", last_time(short) if state in ENDED_STATES else None
                if not end or end <= since:
                    continue
            folder = canonical_path(str(session.get("cwd") or os.sep)) + os.sep
            inside = [main for main in mains if folder.startswith(main + os.sep)]
            found[max(inside, key=len, default=None)][part].append((session, end))
        return found
