"""The pass of the queue (#940): while `harness-manager queue` is on, each tick of `harness-work watchdog` starts the
lines of the owner's order, over all registered projects, until no worker's place is free. `harness-manager start`, and
with it every other start, makes the same pass at once (#944, start_pass).

run_pass() takes the lines as Next shows them (manager.py), from the top. A ticket starts as the watchdog starts one
(work_dispatch.py's watchdog_dispatch), a stored task as `harness-manager start` does (manager_tasks.py's start_task).
Both look for a free place again under the dispatch lock. A line that cannot start now keeps its place, and the next one
is tried. This module is loaded only while the queue is on. Contract: docs/contracts/bin-tools.md, watchdog.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import argparse

from harness_lib import drivers, manager
from harness_lib.cli import Problem
from harness_lib.manager_state import folder_behind, folder_of, holds
from harness_lib.manager_tasks import leave_caller, start_task
from harness_lib.registry import load_registry
from harness_lib.repo import main_checkout
from harness_lib.text import one_line
from harness_lib.work_core import ALL_PROJECTS_MAX, issues, warn
from harness_lib.work_dispatch import (_watchdog_repo as listed_repo, active_runs, alert_at_limit, capacity_hold,
                                       clear_mark, dispatch_budget, inactive_runs, machine_capacity, memory_pressure,
                                       pass_asked, pressure_hold, watchdog_dispatch, watchdog_lease)
from harness_lib.work_runs import Agents, load_runs, sweep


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


def run_pass(args, agents, inactive, exhausted, save_run_fn=None):
    """One pass: {"started": [line], "not_started": [{"line", "why"}], "why"}, `why` being what ended the pass before
    the last line, else None. `args`, `agents`, `inactive` and `exhausted` are the tick's. `inactive` is from before its
    first start, so whatever the tick has started counts as a worker. GitHub is read only when a place is free."""
    report = {"started": [], "not_started": [], "why": None}
    pressure_warned, opened = [], {}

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
            return start_task(row["id"][len("task:"):], projects[folder], agents, inactive)
        choice = drivers.resolve_driver(repo.main, owner=True)
        if choice["problem"]:
            raise Problem(choice["problem"])
        _, data, _ = watchdog_dispatch(repo, choice["driver"], args, inactive, [n], save_run_fn)
        alert_at_limit(repo, data["at_limit"], exhausted)
        if data["launched"]:
            return None
        return next((row.get("error") or row["why"] for row in [*data["failed"], *data["skipped"]]
                     if row["number"] == n), "the dispatch gave no reason")

    try:
        held = held_folders()
        report["why"] = full()
        if report["why"]:
            return report
        projects = {folder_of(project): project for project in load_registry()}
        for row in manager.listing()["next"]:
            report["why"] = full()
            if report["why"]:
                break
            line = manager.order_name(row)
            try:
                why = start(row)
            except (Problem, OSError) as err:
                why = one_line(err)
            if why:
                report["not_started"].append({"line": line, "why": why})
            else:
                report["started"].append(line)
    except (Problem, OSError) as err:
        report["why"] = one_line(err)
        warn(f"watchdog: the pass of the queue has ended: {report['why']}")
    return report
