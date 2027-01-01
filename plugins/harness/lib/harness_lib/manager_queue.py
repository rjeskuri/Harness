"""The pass of the queue (#940): while `harness-manager queue` is on, each tick of `harness-work watchdog` starts the
lines of the owner's order, over all registered projects, until no worker's place is free. `harness-manager start`, and
with it every other start, makes the same pass at once (#944, start_pass).

run_pass() takes the lines as Next shows them (manager.py), from the top. A ticket starts as the watchdog starts one
(work_dispatch.py's watchdog_dispatch), a stored task as `harness-manager start` does (manager_tasks.py's start_task).
Both look for a free place again under the dispatch lock. A line that cannot start now keeps its place, and the next one
is tried. Checks holds a ticket that could not work now, or that names a file of a running one (#921). The report of a
pass is kept for the reasons under Next (manager_state.py's save_pass). This module is loaded only while the queue is
on. Contract: docs/contracts/bin-tools.md, watchdog.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import argparse
import itertools
import os
from collections import Counter

from harness_lib import drivers, manager
from harness_lib.cli import Problem
from harness_lib.manager_runs import ticket_record
from harness_lib.manager_state import field, folder_behind, folder_of, holds, save_pass
from harness_lib.manager_tasks import leave_caller, start_task
from harness_lib.registry import load_registry
from harness_lib.repo import main_checkout
from harness_lib.runners import not_online, runner_checks, runner_problem
from harness_lib.text import one_line, read_json
from harness_lib.waves import predict_touched_paths
from harness_lib.work_core import ALL_PROJECTS_MAX, issues, warn
from harness_lib.work_dispatch import (_watchdog_repo as listed_repo, active_runs, alert_at_limit, capacity_hold,
                                       clear_mark, dispatch_budget, inactive_runs, machine_capacity, memory_pressure,
                                       pass_asked, pressure_hold, watchdog_dispatch, watchdog_lease)
from harness_lib.work_runs import Agents, claude_config_file, load_runs, of_repo, sweep

FEW = 4     # a project with fewer open tickets cannot tell which files most of them name
REUSE = 300     # seconds: a tick uses a younger reading of GitHub again (#941)


def start_pass():
    """The pass of `harness-manager start` (#944), and one more each time that somebody asked for it meanwhile: the
    report of run_pass(), with what all of them started. While another process makes a pass, that one is asked for one
    more, and `why` says so."""
    report = {"started": [], "not_started": [], "why": None}
    try:
        leave_caller(of_any_project=True)
        first = True
        while first or pass_asked():
            with watchdog_lease(mark=True) as mine:
                if not mine:
                    return {**report, "why": "a pass of the watchdog is running, and it makes one more before it ends"}
                clear_mark()
                agents, records = Agents(), load_runs(strict=True)
                sweep(records, agents, True)
                found = run_pass(argparse.Namespace(max=ALL_PROJECTS_MAX), agents, inactive_runs(records, agents), [])
            report, first = {**found, "started": report["started"] + found["started"]}, False
    except (Problem, OSError) as err:
        report["why"] = one_line(err)
    return report


def held_folders():
    """The folders on hold and their main checkouts, since a project can be registered by another folder of its
    repository too. Problem when holds.json is damaged: nobody knows then what is on hold."""
    folders = holds()
    return folders | set(filter(None, map(main_checkout, folders)))


def untrusted(main):
    """Why Claude may not work in the main checkout `main`, or None: its own settings trust neither this folder nor one
    above it. Settings that cannot be read, or that know no folders at all, hold nothing."""
    config = read_json(claude_config_file())
    known = config.get("projects") if isinstance(config, dict) else None
    if not isinstance(known, dict):
        return None
    folder, above = None, main
    while folder != above:
        folder, above = above, os.path.dirname(above)
        if isinstance(known.get(folder), dict) and known[folder].get("hasTrustDialogAccepted") is True:
            return None
    return f"Claude does not trust its folder: open Claude once in {main} and accept the folder"


def named_files(ticket):
    """The files that an issue, or a ticket's record, names in its title and body."""
    return predict_touched_paths(f"{ticket.get('title') or ''}\n{ticket.get('body') or ''}")


class Checks:
    """Whether a ticket can work now (#921), for one pass: what is read of a project serves all its lines. `inactive` is
    the tick's."""

    def __init__(self, inactive):
        self.inactive, self.files, self.runners = inactive, {}, {}

    def ticket(self, project, repo, n, venue):
        """Problem when ticket `n` may not start at `venue` now. GitHub is asked last."""
        why = ((untrusted(repo.main) if venue == "bg" else None) or self.shared_file(project, repo, n)
               or self.no_runner(repo.main))
        if why:
            raise Problem(why)

    def files_of(self, project, main, n):
        """The files that ticket `n` names, by what the list has just read, else by the ticket's record. One that more
        than half of the project's open tickets name does not count."""
        if main not in self.files:
            entry = (field("github.json", "projects") or {}).get(folder_of(project), {})
            board = manager.last_board(project, entry)
            named = {number: named_files(issue) for number, issue in board.issues.items()} if board else {}
            tickets = [files for number, files in named.items() if "epic" not in board.labels[number]]
            counts = Counter(itertools.chain.from_iterable(tickets))
            self.files[main] = named, {path for path, count in counts.items()
                                       if len(tickets) >= FEW and 2 * count > len(tickets)}
        named, usual = self.files[main]
        return (named[n] if n in named else named_files(ticket_record(main, n))) - usual

    def shared_file(self, project, repo, n):
        """Why ticket `n` waits for another ticket of its project that has a worker, one from this pass too; or None."""
        mine = self.files_of(project, repo.main, n)
        active = active_runs(load_runs(strict=True), self.inactive).values() if mine else ()
        running = {run["ticket"] for run in active if isinstance(run.get("ticket"), int) and of_repo(run, repo)}
        for other in sorted(running - {n}):
            shared = mine & self.files_of(project, repo.main, other)
            if shared:
                return f"#{other} is running and names {', '.join(sorted(shared))} too"
        return None

    def no_runner(self, main):
        """Why the jobs of this project would only wait for a runner, or None. GitHub is asked once a project."""
        if main not in self.runners:
            info = runner_checks([main])[0].get(main)
            self.runners[main] = runner_problem(info) if info and not_online(info) else None
        return self.runners[main]


def recent_reading():
    """The saved reading of GitHub, which can be the pane's, when it is less than REUSE seconds old, else None. As in a
    new reading, a project that could not be read has no board."""
    found = manager.saved_github(load_registry(), manager.asking_tool(), REUSE)
    return found and {**found, "rows": [(project, None if why else board, why, at)
                                        for project, board, why, at in found["rows"]]}


def run_pass(args, agents, inactive, exhausted, save_run_fn=None, reuse=False):
    """One pass: {"started": [line], "not_started": [{"line", "why"}], "why"}, `why` being what ended the pass before
    the last line, else None. `args`, `agents`, `inactive` and `exhausted` are the tick's. `inactive` is from before its
    first start, so whatever the tick has started counts as a worker. GitHub is read only when a place is free, and with
    `reuse` only when there is no recent_reading()."""
    report = {"started": [], "not_started": [], "why": None}
    pressure_warned, opened, unread, checks = [], {}, {}, Checks(inactive)

    def full():
        machine = machine_capacity(active_runs(load_runs(strict=True), inactive))
        return capacity_hold({"machine": machine}) or pressure_hold(memory_pressure(warned=pressure_warned)) or None

    def open_project(folder):
        """(its Repo, None), or (None, why nothing of it may start)."""
        project = projects.get(folder)
        try:
            repo = listed_repo(project.path) if project else None
            if repo is None:
                return None, "its project is not registered, or has no folder, git repository or origin"
            if folder in held or repo.main in held:
                return None, "its project is on hold"
            incidents = [f"#{issue.get('number')}" for issue in issues(repo).list(["incident"], "open")]
            return (None, f"incident {', '.join(incidents)} open") if incidents else (repo, None)
        except Problem as err:
            return None, one_line(err)

    def start(row):
        """Start a line: None, or why it is not started."""
        folder = folder_behind(row["number"])       # two projects can have one name
        if folder not in opened:
            opened[folder] = open_project(folder)
        repo, why = opened[folder]
        if why:
            return why
        n = row["ticket"]
        if n is None:
            dispatch_budget("bg")       # its chat is a Claude session on the subscription
            return untrusted(repo.main) or start_task(row["id"][len("task:"):], projects[folder], agents, inactive)
        choice = drivers.resolve_driver(repo.main, owner=True)
        if choice["problem"]:
            raise Problem(choice["problem"])
        _, data, _ = watchdog_dispatch(repo, choice["driver"], args, inactive, [n], save_run_fn,
                                       check=lambda venue: checks.ticket(projects[folder], repo, n, venue))
        alert_at_limit(repo, data["at_limit"], exhausted)
        if data["launched"]:
            return None
        return next((row.get("error") or row["why"] for row in [*data["failed"], *data["skipped"]]
                     if row["number"] == n), "the dispatch gave no reason")

    def take_lines():
        """Start what can start, from the top of Next, until something ends the pass: what that is, or None."""
        for row in found["next"]:
            why = full()
            if why:
                return why
            line = manager.order_name(row)
            try:
                why = start(row)
            except (Problem, OSError) as err:
                why = one_line(err)
            if why:
                report["not_started"].append({"line": line, "why": why})
            else:
                report["started"].append(line)
        return None

    try:
        held = held_folders()
        report["why"] = full()
        if not report["why"]:
            projects = {folder_of(project): project for project in load_registry()}
            found = manager.listing(github=recent_reading() if reuse else None)
            unread = {row["project"]: row["why"] for row in found["unread"]}
            report["why"] = take_lines()
    except (Problem, OSError) as err:
        report["why"] = one_line(err)
        warn(f"watchdog: the pass of the queue has ended: {report['why']}")
    try:
        save_pass(report, unread)
    except (Problem, OSError) as err:
        warn(f"watchdog: the list cannot show the reasons of this pass: {one_line(err)}")
    return report
