"""What this Mac knows of the work, for harness-manager (#914): the run records, the tickets' records and Claude's
background sessions. It only reads them; closing a run's record and marking a budget are a sweep's (work_runs.py).

A session is known by its short id, the `bg_id` of a run's record. One that the owner opened by hand has none, so it
is never among them. Contract: docs/contracts/bin-tools.md, harness-manager.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import os

from harness_lib.fleet import ACTIVE_STATES, WAITING_STATES
from harness_lib.paths import canonical_path, path_key
from harness_lib.text import harness_home, parse_iso, read_json
from harness_lib.work_core import ENDED_STATES, RECENT, iso, now
from harness_lib.work_runs import (is_bg, latest_runs, load_runs, mtime_iso, refusal_reset, run_live,
                                   session_transcript, tail_lines, usage_limit_refusal)


def ticket_record(main, n):
    """The record of ticket `n` of the main checkout `main`; {} without one."""
    record = read_json(harness_home("repos", path_key(main), "tickets", f"{n}.json"))
    return record if isinstance(record, dict) else {}


def limit_reset(short):
    """When the usage limit that the session's transcript ends on resets; None without one, or once it has reset."""
    path = session_transcript(short)
    refusal = usage_limit_refusal(tail_lines(path)) if path else None
    until = refusal_reset(refusal) if refusal else None
    return iso(until) if until and until > now() else None


class Machine:
    """The run records and the sessions, each read once: `records`, those of each main checkout; `sessions`, what
    `claude agents` lists, by short id; `read`, whether Claude answered; `resets`, for each session that waits, when
    the usage limit it stopped at resets, or None when it waits for the owner."""

    def __init__(self, agents):
        found = agents.get(include_done=True)
        agents.cache[False] = found         # run_live asks without the ended sessions; one answer serves both
        self.agents, self.read, self.sessions = agents, found is not None, found or {}
        self.resets = {short: limit_reset(short) for short, session in self.sessions.items()
                       if session.get("state") in WAITING_STATES}
        self.records, mains = {}, {}
        for record in load_runs():
            repo = record.get("repo")
            if isinstance(repo, str) and repo:
                main = mains[repo] = mains.get(repo) or canonical_path(repo)
                self.records.setdefault(main, []).append(record)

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
        """{main checkout: the background sessions that work in it, or will after a usage limit}; under None those in
        any other folder. The session of a run is no chat."""
        runs = {str(record.get("bg_id")) for main in mains for record in self.records.get(main, [])}
        found = {}
        for short, session in self.sessions.items():
            works = session.get("state") in ACTIVE_STATES or self.resets.get(short)
            if works and session.get("kind") == "background" and short not in runs:
                folder = canonical_path(str(session.get("cwd") or os.sep)) + os.sep
                inside = [main for main in mains if folder.startswith(main + os.sep)]
                found.setdefault(max(inside, key=len, default=None), []).append(session)
        return found
