"""Multi-ticket dispatch, overlap wave scheduling, handoffs, and waves commands (#787)."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager, suppress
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
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import time
from urllib.parse import quote

from harness_lib import manager_state
from harness_lib.fleet import WAITING_STATES
from harness_lib.manager_chats import stored_queue
from harness_lib.work_core import *
from harness_lib.work_budgets import *
from harness_lib.work_runs import *
from harness_lib.work_stages import *
from harness_lib.work_roles import *

# What the calling session can have from its own project; a process that serves another project drops it.
CALLER_ENV = (*PROJECT_ENV, "HARNESS_DRIVER", "HARNESS_DRIVER_FALLBACK", "HARNESS_DISPATCH_MAX", "HARNESS_CODEX_DATA",
              "HARNESS_WORKTREE_SETUP")


def waiting_handoffs():
    # The stored expiry applies to automatic polling. The request survives it.
    return (request for _, request in pending_handoffs() if time.time() < request["expires"])


def successor_runs(repo, request, records):
    return [r for r in records if r.get("ticket") == request["ticket"] and r["id"] not in request["known"]
            and of_repo(r, repo)]


def served_successor(request, runs):
    if request.get("served"):
        return request["served"]
    for record in runs:
        pid = record.get("pid")
        if record.get("bg_id") or record.get("cloud_id") or (type(pid) is int and pid > 0):
            return record["id"]
    return None


def remember_served(repo, request, run):
    path = handoff_path(repo, request["parent"])
    try:
        with dispatch_lock():
            if read_handoff(path) == request:
                write_json(path, dict(request, served=run))
    except Problem as err:
        warn(f"dispatch after #{request['parent']}: {err}")


def save_handoff(repo, parent, ticket, records, protect, env_limit, choice):
    path = handoff_path(repo, parent)
    known = [r["id"] for r in records if r.get("ticket") == ticket and of_repo(r, repo)]
    with dispatch_lock():
        if read_handoff(path) is None:
            driver = choice["driver"] if choice["from"] == "environment" else None
            write_json(path, {"repo": repo.main, "parent": parent, "ticket": ticket, "parents": protect, "known": known,
                              "env_limit": env_limit, "driver": driver, "expires": time.time() + HANDOFF_SECONDS})


def wake_handoffs():
    if stored_queue()["on"] or not next(waiting_handoffs(), None):
        return
    folder = Path(harness_home("dispatch"))
    try:
        with dispatch_lock(), (folder / "handoffs.lock").open("a") as lease:
            if not next(waiting_handoffs(), None):
                return
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            env = child_env()
            # The machine waiter can serve a different repository from the one that woke it.
            for name in CALLER_ENV:
                env.pop(name, None)
            argv = [sys.executable, script_path(), "dispatch", "--handoff-worker", str(lease.fileno())]
            with (folder / "handoffs.log").open("ab") as log:
                subprocess.Popen(argv, cwd=folder, env=env, start_new_session=True, pass_fds=(lease.fileno(),),
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    except (OSError, Problem) as err:
        warn(f"cannot wake held dispatches: {err}")


def start_apart(main):
    """Run `harness-manager start` in a process of its own. It takes the settings of the calling session's project out
    of its environment, so it has to know which one that is: `main`, unless the session says so itself. It keeps the
    session's id, so that its sweep does not end the session. OSError when it cannot start."""
    subprocess.Popen([sys.executable, os.path.join(HERE, "harness-manager"), "start"], cwd=main, start_new_session=True,
                     env={"HARNESS_SESSION_PROJECT": main, **os.environ}, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def leave_to_queue(repo, args):
    """`dispatch --after N` while the queue is on (#944): the pass decides what starts next."""
    said = "the queue is on, so its order decides what starts next"
    if not args.dry_run:
        try:
            start_apart(repo.main)
        except OSError as err:
            warn(f"dispatch after #{args.after}: cannot start the pass of the queue, the watchdog makes one: {err}")
    emit(args.json, {"queue": True, "launched": []},
         f"after #{args.after}: {said}" + (" (dry run, nothing started)" if args.dry_run else ""))


def recheck_handoffs(pending, limit,*, all_projects=False, deadline=None):
    """Try these saved starts again. None while the queue is on (#940): the watchdog starts the tickets then, in the
    owner's order."""
    if not pending or stored_queue()["on"]:
        return
    try:
        records = load_runs(strict=True)
        active = active_runs(records, inactive_runs(records, Agents()))
    except (OSError, Problem) as err:
        warn(f"cannot recheck held dispatches: {err}")
        return
    for request in pending:
        if deadline is not None and clock().monotonic() >= deadline:
            return
        if deadline is not None and time.time() >= request["expires"]:
            continue
        try:
            repo = open_repo(request["repo"])
            parent = request["parent"]
            retry = argparse.Namespace(after=parent, sweep_ticket=parent, max=limit, all_projects=all_projects,
                                       only=None, api=False, venue=None, dry_run=False, json=True, driver_from=None,
                                       defer_after=False, handoff_deadline=deadline)
            full = (capacity_hold(dispatch_capacity(repo, retry, active, request["env_limit"]))
                    or pressure_hold(memory_pressure()))
            if not full or served_successor(request, successor_runs(repo, request, records)):
                cmd_dispatch(repo, retry, recheck=True)
        except (OSError, Problem) as err:
            warn(f"dispatch after #{request['parent']}: {err}")


def retry_handoffs(args):
    """One waiter per machine. New requests cannot extend this process's polling window."""
    deadline = clock().monotonic() + HANDOFF_SECONDS
    delay = 2
    while clock().monotonic() < deadline:
        with dispatch_lock():
            pending = list(waiting_handoffs())
            if not pending:
                os.close(args.handoff_worker)  # release the lease before another producer can enqueue
                return
        recheck_handoffs(pending, args.max, deadline=deadline)
        left = deadline - clock().monotonic()
        if left <= 0:
            return
        clock().sleep(min(delay, left))
        delay = min(10, delay * 2)


def folder_gone(path):
    """Whether no folder is at `path`. One that cannot be looked at (no permission) is not gone."""
    try:
        return not stat.S_ISDIR(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False


def set_aside_handoff(path, request, why):
    """Move a dead request to handoffs-dead and say so once. Not when it was replaced or served since it was read;
    an earlier file of that name there is kept."""
    try:
        with dispatch_lock():
            if read_handoff(path) != request:
                return
            folder = Path(harness_home("dispatch", "handoffs-dead"))
            folder.mkdir(parents=True, exist_ok=True)
            target, copy = folder / path.name, 1
            while os.path.lexists(target):
                copy += 1
                target = folder / f"{path.stem}.{copy}{path.suffix}"
            path.rename(target)
    except (OSError, Problem) as err:
        warn(f"dispatch after #{request['parent']}: {why}, but it cannot be set aside: {err}")
        return
    warn(f"dispatch after #{request['parent']}: {why}; set aside in {target}")


def recover_handoffs(args, repo=None):
    """A regular dispatch can try old requests once without restarting their polling window. A dead one (its folder is
    gone, or its window ended more than HANDOFF_KEEP ago) is set aside instead (#855)."""
    expired = []
    for path, request in list(pending_handoffs()):
        if repo is not None and request["repo"] != repo.main:
            continue
        age = time.time() - request["expires"]
        if folder_gone(request["repo"]):
            set_aside_handoff(path, request, f"its folder {request['repo']} is gone")
        elif age > HANDOFF_KEEP:
            set_aside_handoff(path, request, f"it expired more than {HANDOFF_KEEP // 86400} days ago")
        elif age >= 0:
            expired.append(request)
    recheck_handoffs(expired, args.max, all_projects=args.all_projects)


def spillover_candidate_blocker(repo, candidate, dry_run):
    """None when `candidate` is unheld and ready for spillover dispatch (#756), else a concise blocker reason."""
    hold = provider_hold(candidate)
    if hold["exhausted"]:
        return providers.hold_text(hold)
    if candidate == "claude":
        if not dry_run and shutil.which(claude_exe()) is None:
            return f"claude not found ({claude_exe()})"
        return None
    refusal = drivers.data_refusal(repo.main, candidate)
    if refusal:
        return refusal
    if dry_run:
        return None
    if candidate == "codex":
        try:
            unready = codex_unready(repo, codex.codex_env(child_env(repo)))
        except Problem as err:
            return str(err)
        return ", ".join(unready) if unready else None
    if candidate == "gemini":
        try:
            gemini_preflight(repo)
        except Problem as err:
            return str(err)
        return None
    return f"unsupported driver {candidate}"


def cmd_dispatch(repo, args, *, recheck=False, save_run_fn=None):
    if args.max < 1:
        raise Problem("--max must be at least 1")
    if args.after is not None and stored_queue()["on"]:
        if not recheck:
            leave_to_queue(repo, args)
        return
    args.handoff =read_handoff(handoff_path(repo, args.after)) if args.after is not None else None
    if recheck and (args.handoff is None or args.handoff.get("served")):
        return
    ordinary = args.after is None and args.only is None and args.venue is None
    explicit_venue = args.api or args.venue is not None
    driver = args.handoff.get("driver") if args.handoff is not None else None
    choice = ({"driver": driver, "problem": None} if driver else drivers.resolve_driver(repo.main, owner=True))
    if choice["problem"]:
        raise Problem(choice["problem"])
    if choice["driver"] == "codex":  # one Codex session per ticket, in its own venue (#567)
        if args.api or args.venue:
            raise Problem(f"dispatch: {'--api' if args.api else '--venue'} is for Claude sessions and cannot go with "
                          f"the Codex driver (HARNESS_DRIVER=codex); nothing started")
        args.venue = "codex"
    elif choice["driver"] == "gemini":  # one Gemini session per ticket, in its own venue (#755)
        if args.api or args.venue:
            raise Problem(f"dispatch: {'--api' if args.api else '--venue'} is for Claude sessions and cannot go with "
                          f"the Gemini driver (HARNESS_DRIVER=gemini); nothing started")
        args.venue = "gemini"
    routing = routing_of(repo)       # once per dispatch, whatever the run does next
    agents = Agents()
    records = load_runs(strict=True)
    served = served_successor(args.handoff, successor_runs(repo, args.handoff, records)) if args.handoff else None
    to_sweep = records if args.sweep_ticket is None else ticket_records(records, repo, args.sweep_ticket)
    protect = [r["id"] for r in ticket_records(records, repo, args.after)] if args.defer_after else []
    if not served:
        sweep(to_sweep, agents, wants_json(args), dry_run=args.dry_run, protect=protect)
    primary = choice["driver"]
    if not served and not explicit_venue:  # after the sweep, which can be what holds it (#574, #756)
        primary_limit = driver_usage_limit_hold(primary, records)
        if primary_limit:
            order_info = drivers.resolve_driver_order(repo.main)
            if order_info["problem"]:
                suffix = "no fallback to Codex" if order_info.get("legacy") else "no spillover"
                warn(f"{order_info['problem']}; {suffix}")
            elif order_info.get("legacy"):
                if primary == "claude" and "codex" in order_info["order"]:
                    warn(f"the subscription budget is {primary_limit} by a usage limit; "
                         f"HARNESS_DRIVER_FALLBACK=codex: this dispatch launches under Codex")
                    args.venue, args.driver_from = "codex", "fallback"
            elif order_info["order"]:
                candidates = [d for d in order_info["order"] if d != primary]
                if candidates:
                    blockers = [f"{primary}: {primary_limit}"]
                    chosen = None
                    for cand in candidates:
                        why = spillover_candidate_blocker(repo, cand, args.dry_run)
                        if why is None:
                            chosen = cand
                            break
                        blockers.append(f"{cand}: {why}")
                    if chosen is not None:
                        warn(f"the {providers.BUDGETS[primary]} budget is {primary_limit} by a usage limit; "
                             f"HARNESS_DRIVER_ORDER={','.join(order_info['order'])}: "
                             f"this dispatch launches under {providers.NAMES[chosen]}")
                        args.venue = "bg" if chosen == "claude" else chosen
                        args.driver_from = "fallback"
                    else:
                        raise Problem(
                            f"all providers in HARNESS_DRIVER_ORDER ({','.join(order_info['order'])}) are unavailable: "
                            + "; ".join(blockers) + "; nothing started"
                        )
    if not served:
        dispatch_budget(args.venue)
    env_limit = (None if args.all_projects or other_project(repo.main) else
                 positive_limit(os.environ.get("HARNESS_DISPATCH_MAX")))
    if args.handoff is not None and args.handoff["env_limit"] is not None:
        saved_limit = args.handoff["env_limit"]
        env_limit = min(env_limit or saved_limit, saved_limit)
    data, failed_any = dispatch_repo(repo, args, routing, records, inactive_runs(records, agents), env_limit,
                                     save_run_fn=save_run_fn)
    if recheck:
        for failure in data["failed"]:
            warn(f"dispatch after #{args.after}: #{failure['number']}: {failure['error']}")
        return
    if not args.dry_run:
        if args.defer_after and args.handoff is None and data["capacity_held"]:
            held = data["capacity_held"][0]
            save_handoff(repo, args.after, held, records, protect, env_limit, choice)
            if not args.json:
                print(f"Queued a capacity recheck for #{held}.", flush=True)
            wake_handoffs()
        elif ordinary:
            recover_handoffs(args, repo)
            wake_handoffs()
        elif args.handoff is not None and data["capacity_held"]:
            wake_handoffs()
    if args.json:
        emit(True, data, "")
    if failed_any:
        sys.exit(1)


def dispatch_budget(venue):
    if venue == "codex":            # the Codex driver's own budget; Claude's api and subscription holds never apply
        codex_hold()
        return
    if venue == "gemini":           # the Gemini driver's own budget (#755)
        gemini_hold()
        return
    api_until = exhausted_until(load_budgets()["api"])    # after the sweep, which can be what exhausts it
    if venue == "headless" and api_until:
        raise Problem(f"the api budget is exhausted until {iso(api_until)}; nothing started. Dispatch "
                      f"without --api or --venue headless to run on the subscription, or `harness-work budget reset "
                      f"api` once the api key works again")
    if venue != "headless":
        subscription_hold()         # after the sweep too, which can be what exhausts it


def chat_state(task, agents):
    """`working`, `waiting` or `ended`: the chat of one of the manager's tasks (#917). One that Claude does not list
    has ended, and so has one whose plan is created (#942), also while it still works. When Claude does not answer,
    one that is not known to have ended works."""
    if task.get("plan"):
        return "ended"
    if not task["bg_id"]:
        return "working" if task["state"] == "starting" else "ended"
    listing = agents.get()
    if listing is None:
        return "ended" if task["state"] == "ended" else "working"
    state = listing.get(task["bg_id"], {"state": "done"}).get("state")
    return "waiting" if state in WAITING_STATES else "ended" if state_ended(state) else "working"


def inactive_runs(records, agents):
    """The runs, and the manager's tasks (#917), that take no place, each as it was before Claude was asked."""
    return {**{r["id"]: r for r in records if not closed(r) and not run_live(r, agents)},
            **{t["id"]: t for t in agents.tasks if chat_state(t, agents) != "working"}}


def active_runs(records, inactive):
    """The runs, and the manager's tasks (#917), that take a place. A run that was created or updated since the
    liveness probe is conservatively active, and so is a task whose chat was started since."""
    def started_since(task):
        before = inactive.get(task["id"])
        return before is None or any(before.get(key) != task.get(key) for key in ("bg_id", "started_at"))
    return {**{r["id"]: r for r in records if not closed(r) and inactive.get(r["id"]) != r},
            **{t["id"]: t for t in manager_state.tasks()
               if (t["bg_id"] or t["state"] == "starting") and not t.get("plan") and started_since(t)}}


def positive_limit(value):
    try:
        return max(0, int(value)) or None
    except (TypeError, ValueError):
        return None


def machine_capacity(active, preview=0):
    """The local workers among the `active` runs and chats (active_runs) of this machine, and their limit."""
    limit = positive_limit(setting_from("HARNESS_MACHINE_MAX",
                                        settings_env(os.path.expanduser("~"), ("settings.json",)))) or MACHINE_MAX
    return {"live": sum(not is_cloud(r) for r in active.values()) + preview, "max": limit}


def dispatch_capacity(repo, args, active, env_limit, preview=0):
    machine = machine_capacity(active, preview)
    project_limit = positive_limit(setting_from("HARNESS_DISPATCH_MAX", settings_env(repo.main)))
    if env_limit is not None:
        project_limit = min(project_limit or env_limit, env_limit)
    project = sum(of_repo(r, repo) for r in active.values() if not is_cloud(r))
    return {"machine": machine, "project": {"live": project, "max": project_limit},
            "invocation": {"live": machine["live"] if args.all_projects else project, "max": args.max,
                           "scope": "machine" if args.all_projects else "project"}}


def memory_pressure(seconds=PRESSURE_SECONDS, *, warned=None):
    """macOS's memory pressure level now (#704): normal, warning, critical or unknown, or off when the machine's
    ~/.claude/settings.json sets HARNESS_MEM_GUARD=off. A passive read of HARNESS_SYSCTL (default /usr/sbin/sysctl)
    -n kern.memorystatus_vm_pressure_level bounded by `seconds`, fresh on every call: planning reads it outside the
    dispatch lock, reserve_run once more under it with a smaller bound. An unknown level warns once per process;
    only the numeric caps then apply."""
    guard = setting_from("HARNESS_MEM_GUARD", settings_env(os.path.expanduser("~"), ("settings.json",)))
    if (guard or "").lower() == "off":
        return "off"
    exe = os.environ.get("HARNESS_SYSCTL") or "/usr/sbin/sysctl"
    try:
        import harness_lib.cli as _cli
        done = (_cli._INPROC_SUBPROCESS([exe, "-n", PRESSURE_OID], None, None, os.environ)
                if _cli._INPROC_SUBPROCESS is not None else None)
        if done is None:
            done = subprocess.run([exe, "-n", PRESSURE_OID], capture_output=True, text=True, errors="replace",
                                  stdin=subprocess.DEVNULL, timeout=seconds)
        level = PRESSURE_LEVELS.get(int(done.stdout.strip())) if done.returncode == 0 else None
        problem = (f"unexpected value {done.stdout.strip()!r}" if done.returncode == 0 else
                   one_line(done.stderr) or f"exit {done.returncode}")
    except subprocess.TimeoutExpired:
        level, problem = None, f"no answer in {seconds}s"
    except ValueError:
        level, problem = None, f"unexpected value {done.stdout.strip()!r}"
    except OSError as err:
        level, problem = None, str(err)
    if level:
        return level
    if warned is None or not warned:
        if warned is not None:
            warned.append(problem)
        warn(f"memory pressure unknown ({exe} {PRESSURE_OID}: {problem}); only the numeric caps apply")
    return "unknown"


def pressure_hold(level):
    """Only critical holds (owner, 2026-12-08: warning, routine on this Mac at ~17% free, held most dispatches)."""
    if level != "critical":
        return ""
    return f"macOS memory pressure {level}: no new local worker until it drops below critical"


def capacity_hold(capacity, added=0, dry_run=False):
    reasons = []
    for scope, counts in capacity.items():
        used, limit = counts["live"] + added, counts["max"]
        if limit is None or used < limit:
            continue
        if scope != "invocation":
            reasons.append(f"{scope} capacity full ({used}/{limit} local workers)")
        elif not reasons and dry_run:
            return f"over --max {limit}"
        else:
            reasons.append(f"{counts['scope']} capacity ({used}/{limit} local workers, --max {limit} reached)")
    return ". ".join(reasons)


def reserve_run(repo, n, venue, args, env_limit, observed, inactive, driver_from, reading, *, started_by=None,
                save_run_fn=None):
    """Recheck durable records against the swept plan, then admit one ticket under the machine lock.
    Liveness was probed before taking the lock. A new unended record holds its slot without another driver query;
    an unended record of either driver keeps the ticket, and so does a live role run of it (role_block, #568), which
    takes no slot. A Codex record of the fallback (#574) keeps `driver_from`; its recheck is the codex budget's.
    Just before saving, the memory pressure level is read again under the lock (#704), into `reading["pressure"]`;
    critical holds the ticket as a full capacity does; warning admits. The record keeps `started_by` when given."""
    with dispatch_lock():
        request = read_handoff(handoff_path(repo, args.after)) if args.after is not None else None
        if request is not None and n != request["ticket"]:
            return None, f"post-land dispatch is saved for #{request['ticket']}", None
        if args.handoff_deadline is not None and (request is None or time.time() >= request["expires"]
                                                 or clock().monotonic() >= args.handoff_deadline):
            return None, f"automatic recheck window ended; retry with harness-work dispatch --after {args.after}", None
        records = load_runs(strict=True)
        live = active_runs(records, inactive)
        if request is not None:
            served = served_successor(request, successor_runs(repo, request, records))
            if served:
                return None, f"post-land successor already launched (run {served})", None
            if request["env_limit"] is not None:
                env_limit = min(env_limit or request["env_limit"], request["env_limit"])
        for record in records:
            rid = record["id"]
            if record.get("ticket") == n and of_repo(record, repo):
                if rid in live:
                    return None, f"live run {rid}", None
                if request is None and rid not in observed:
                    return None, f"run {rid} recorded since planning", None
        if n in held_tickets([r for r in records if of_repo(r, repo)]):     # stopped since planning (#842)
            return None, stopped_why(n), None
        why = role_block(repo, n)       # a role started since planning still blocks
        if why:
            return None, why, None
        capacity = dispatch_capacity(repo, args, live, env_limit)
        why = capacity_hold(capacity)
        if why:
            return None, why, capacity
        dispatch_budget(venue)
        level = reading["pressure"] = memory_pressure(LOCKED_PRESSURE_SECONDS, warned=repo._pressure_warned)
        why = pressure_hold(level)
        if why:
            return None, why, capacity
        started = now()
        rid = run_id(repo, n, started)
        record = {"id": rid, "ticket": n, "repo": repo.main, "worktree": None, "branch": None,
                  "venue": venue, "log": os.path.join(runs_dir(), f"{rid}.log"), "started_at": iso(started),
                  "ended_at": None, "exit": None, "outcome": None, "dispatch_pid": os.getpid()}
        if venue in ("codex", "gemini"):
            record["driver"] = venue
        if driver_from:
            record["driver_from"] = driver_from
        if started_by:
            record["started_by"] = started_by
        (save_run_fn or save_run)(record)
        return record, None, None


def dispatch_repo(repo, args, routing, records, inactive, env_limit=None, preview=0, *, watchdog=False,
                  save_run_fn=None):
    """Plan, start and launch in one repository. `preview` counts earlier projects' dry-run admissions. For the
    `watchdog` (#836) each reserved run is marked `started_by` and kept when its start fails, so counted_tries sees
    it, and a ready ticket at REDISPATCH_MAX is skipped too and listed in the result's `at_limit`.
    A ticket the owner stopped (owner_held, #842) is skipped. His own --only releases it first (a dry run plans as if
    it did and saves nothing); the watchdog's `only` does not."""
    venue = args.venue or "bg"
    effort = CODEX_EFFORT if venue == "codex" else (None if venue == "gemini" else routing["code_effort"])
    mine = [r for r in records if of_repo(r, repo)]
    if args.only and not watchdog:
        for n, record in held_tickets(mine).items():
            if n in args.only:
                release_stop(record, dry_run=args.dry_run)
    owner_stopped = held_tickets(mine)
    active = active_runs(records, inactive)
    capacity = dispatch_capacity(repo, args, active, env_limit, preview)
    live = {}
    for r in mine:
        if r["id"] in active and isinstance(r.get("ticket"), int):
            live.setdefault(r["ticket"], r)
    binding = min(reversed(capacity.values()), key=lambda c: (c["max"] - c["live"]) if c["max"] else math.inf)
    slots = binding["max"] - binding["live"]
    capacity_held = []
    pressure = memory_pressure(warned=repo._pressure_warned)    # planning, outside the lock; reserve_run reads it again under the lock (#704)

    def done(data, text):
        if not args.json:
            print(text)
        return data, False

    request = args.handoff
    runs = successor_runs(repo, request, mine) if request else []
    served = served_successor(request, runs) if request else None
    successor_stopped = bool(request) and request["ticket"] in owner_stopped
    ready = [] if served or successor_stopped else board_json(repo, "ready", "--json")
    if request and not isinstance(ready, list):
        raise Problem("harness-board ready printed no list of ready tickets")
    ready = [r for r in ready if isinstance(r, dict)] if isinstance(ready, list) else []
    named, after = args.only, None
    handoff_skips = []
    if request:
        n = request["ticket"]
        after = {"ticket": request["parent"], "unblocked": [], "next": None, "successor": n}
        ready = [r for r in ready if r.get("number") == n]
        if served:
            if not args.dry_run and not request.get("served"):
                remember_served(repo, request, served)
            handoff_skips.append({"number": n, "why": f"post-land successor already launched (run {served})"})
        elif successor_stopped:
            handoff_skips.append({"number": n, "why": stopped_why(n)})
        elif not ready:
            if n in live:
                handoff_skips.append({"number": n, "why": f"live run {live[n]['id']}"})
            else:
                # An interrupted dispatcher may have moved the ticket to in-progress before it launched anything.
                issue = None
                if runs:
                    repo._issues.pop((repo.main, n), None)
                    issues(repo).drop(n)
                    issue = ask_without_pr(repo, n, (read_cache(repo, n) or {}).get("branch"))
                if issue is not None:
                    ready.append({"number": n, "title": issue.get("title"), "draft_pr": issue.get("draft_pr"),
                                  "again": "an interrupted dispatch"})
                else:
                    handoff_skips.append({"number": n, "why": f"saved successor is not ready; retry with "
                                                                f"harness-work dispatch --after {args.after}"})
    elif args.after is not None:    # --only's path, with the tickets N unblocked, else the next ready one
        named, after, passed = after_tickets(args.after, ready, live, owner_stopped)
        handoff_skips += [{"number": n, "why": stopped_why(n)} for n in passed]
    only = set(named) if named is not None else None
    again, capped, _ = redispatch_candidates(repo, mine, live, only=only) if args.handoff is None else ([], [], {})
    candidates, seen = [], set()
    for row in again + ready:
        n = row.get("number")
        if isinstance(n, int) and n not in seen and (only is None or n in only):
            seen.add(n)
            candidates.append(row)
    plan, skipped = [], handoff_skips + capped
    for n in named or []:           # a named ticket that is no candidate: say why, launch nothing for it
        if n in seen or any(s["number"] == n for s in skipped):
            continue
        seen.add(n)
        if n not in live and answered_needs_input(repo, n):     # the owner's answer resumes it, as cloud does (#367)
            candidates.append({"number": n, "title": "", "again": "an answer to its question"})
            continue
        skipped.append({"number": n, "why": f"live run {live[n]['id']}" if n in live else
                        "not ready, and not in progress with an ended run to redispatch, nor in review with one that "
                        "ended before the land"})
    kept_local = []                 # ops / needs-local tickets skipped on this host or venue
    stopped = []                    # ready tickets the owner stopped (#842)
    held = []                       # tickets a live role run keeps from a new orchestrator (#568), no slot taken
    skip_local = skip_local_enabled(args)
    at_limit = []
    eligible = []
    for row in candidates:
        if row["number"] in live:
            skipped.append({"number": row["number"], "why": f"live run {live[row['number']]['id']}"})
        elif row["number"] in owner_stopped:
            stopped.append({"number": row["number"], "why": stopped_why(row["number"])})
            skipped.append(stopped[-1])
        elif skip_local and is_ops(repo, row):
            kept_local.append({"number": row["number"], "why": "an ops ticket (skipped by HARNESS_SKIP_LOCAL / --skip-local)"})
            skipped.append(kept_local[-1])
        elif skip_local and is_needs_local(repo, row):
            kept_local.append({"number": row["number"], "why": "a needs-local ticket (skipped by HARNESS_SKIP_LOCAL / --skip-local)"})
            skipped.append(kept_local[-1])
        elif venue == "headless" and is_ops(repo, row):
            kept_local.append({"number": row["number"], "why": f"an ops ticket needs this Mac's connectors and "
                                                               f"credentials, never headless; dispatch it bg or run "
                                                               f"/harness:work {row['number']} here"})
            skipped.append(kept_local[-1])
        elif venue in ("codex", "gemini") and is_ops(repo, row):
            kept_local.append({"number": row["number"], "why": f"an ops ticket; ops tickets need Claude's connectors, "
                                                               f"so run /harness:work {row['number']} in Claude"})
            skipped.append(kept_local[-1])
        else:
            why = role_block(repo, row["number"])
            if why:
                held.append({"number": row["number"], "why": why})
                skipped.append(held[-1])
                continue
            tries = tries_to_limit(repo, mine, row["number"]) if watchdog else 0
            if tries >= REDISPATCH_MAX:
                at_limit.append(row["number"])
                skipped.append({"number": row["number"], "why": f"{tries} tries in {REDISPATCH_WINDOW.days} days"})
                continue
            eligible.append(row)
    wave0, overlap_skips = waves.overlap_deferrals(
        eligible,
        text_fn=lambda r: str((read_cache(repo, r["number"]) or {}).get("body") or ""),
    )
    skipped.extend(overlap_skips)
    for row in wave0:
        added = len(plan) if args.dry_run else 0
        reason = ". ".join(filter(None, (pressure_hold(pressure), capacity_hold(capacity, added, args.dry_run))))
        if reason:
            capacity_held.append(row["number"])
            skipped.append({"number": row["number"], "why": reason})
        else:
            plan.append(row)

    def describe(row):
        detail = f"tier {row['tier']}" if row.get("tier") else f"again after {row.get('again')}"
        if row.get("draft_pr"):
            detail += f", draft PR #{row['draft_pr']}"
        if row.get("ready_pr"):
            detail += f", PR #{row['ready_pr']} in review"
        return f"#{row['number']} {row.get('title') or ''} ({detail})"

    wave_tier = routing["wave_tier"]
    extra = {"wave": None} if wave_tier else {}     # without HARNESS_WAVE_REVIEW the output is as before #180
    extra.update(capacity=capacity, capacity_held=capacity_held, pressure=pressure)
    if watchdog:
        extra["at_limit"] = at_limit
    if after is not None:
        extra["after"] = after
    driver_from = args.driver_from
    if venue in ("codex", "gemini"):
        extra["driver"] = venue
    if driver_from:
        extra["driver_from"] = driver_from
    if args.dry_run:
        if venue in ("codex", "gemini"):
            shown = f"driver {venue}{' (fallback)' if driver_from else ''}, "
        elif driver_from:
            shown = "driver claude (fallback), "
        else:
            shown = ""
        shown += f"venue {venue}, "
        shown += f"effort {effort}, " if effort else ""
        lines = [f"Dry run: {shown}{binding['live']} live, {max(0, slots)} of {binding['max']} slots free."]
        if binding is not capacity["invocation"]:
            scope = "machine" if binding is capacity["machine"] else "project"
            lines.append(f"{scope} capacity: {binding['live']}/{binding['max']} local workers")
        lines += [after_text(after)] if after is not None else []
        lines += [f"would start {describe(row)} and launch {venue}" for row in plan]
        group = [row["number"] for row in plan if open_wave(repo, row["number"]) is None] if wave_tier else []
        if group:
            lines.append(f"would group {tickets_text(group)} into a wave")
            extra["wave"] = {"id": None, "tickets": sorted(group)}
        lines += [f"skip #{s['number']}: {s['why']}" for s in skipped]
        if not candidates:
            lines.append("No post-land successor to plan." if request else
                         "None of the named tickets can be planned." if args.only else "No ready tickets.")
        return done(dict({"venue": venue, "effort": effort, "dry_run": True, "live": [r["id"] for r in live.values()],
                          "plan": plan, "skipped": skipped}, **extra), "\n".join(lines))
    if not args.json:
        if after is not None:
            print(after_text(after), flush=True)
        for s in skipped:
            print(f"skip #{s['number']}: {s['why']}", flush=True)
    if not candidates:
        return done(dict({"venue": venue, "effort": effort, "launched": [], "failed": [], "skipped": skipped},
                         **extra),
                    "No post-land successor to launch." if request else
                    "None of the named tickets can be launched." if args.only else "No ready tickets.")
    if capacity_held and not plan:
        invocation = capacity["invocation"]
        summary = (f"{invocation['live']} live runs; --max {args.max} reached, nothing launched."
                   if invocation['live'] >= args.max else
                   f"Memory pressure {pressure}; nothing launched." if pressure_hold(pressure) else
                   "Capacity hold; nothing launched.")
        return done(dict({"venue": venue, "effort": effort, "launched": [], "failed": [], "skipped": skipped},
                         **extra),
                    summary)
    if not plan:
        return done(dict({"venue": venue, "effort": effort, "launched": [], "failed": [], "skipped": skipped},
                         **extra),
                    "Nothing to launch: " + "; ".join([f"#{s['number']} has a {s['why']}" for s in skipped
                                                       if s not in capped and s["why"].startswith("live run")]
                                                      + [f"#{s['number']} is {s['why']}" for s in kept_local]
                                                      + [f"#{s['number']} was stopped by the owner" for s in stopped]
                                                      + [f"#{s['number']} waits for {s['why']}" for s in held]) + ".")
    gemini_tuple = None
    if venue == "codex":            # before any reservation or start: this Mac ready for a full-access Codex session
        unready = codex_unready(repo, codex.codex_env(child_env(repo)))
        if unready:
            raise Problem(f"Codex not ready: {', '.join(unready)}; nothing started")
    elif venue == "gemini":         # before any reservation or start: host verified for a Gemini writer session (#755)
        gemini_tuple = gemini_preflight(repo)
    elif shutil.which(claude_exe()) is None:
        raise Problem(f"claude not found ({claude_exe()}); nothing started")
    mcp = None if venue in ("codex", "gemini") else dispatch_mcp(repo)     # once per command: one warning for a missing server
    # launch every planned session first, then wait for all of them together (#367): the wait stays near
    # HARNESS_START_WAIT instead of that long for each launch in turn
    outcomes, pending = [], []
    observed = {r["id"]: r for r in records}
    for index, row in enumerate(plan):
        n = row["number"]
        try:
            record, reason, current = reserve_run(repo, n, venue, args, env_limit, observed, inactive, driver_from,
                                                  reading=extra, started_by=WATCHDOG if watchdog else None,
                                                  save_run_fn=save_run_fn)
        except Problem as err:
            if not pending:
                raise
            outcomes.append((n, None, one_line(err)))
            break                       # confirm earlier launches even when admission now fails
        if reason:
            numbers = [n]
            if current is not None:
                extra["capacity"] = current
                numbers = [r["number"] for r in plan[index:]]
                capacity_held.extend(numbers)
            for number in numbers:
                skipped.append({"number": number, "why": reason})
                if not args.json:
                    print(f"skip #{number}: {reason}", flush=True)
            if current is not None:
                break
            continue
        try:
            ticket = start_ticket(repo, n, venue, row.get("draft_pr"))
        except Problem as err:
            if watchdog:        # kept, so it counts; the next pass still finds the ticket's pull request and worktree by it
                known = latest_runs(mine).get(n) or read_cache(repo, n) or {}
                record.update(branch=known.get("branch"), worktree=known.get("worktree"))
            if request is not None or watchdog:
                end_failed(record, str(err))  # keep evidence of an interrupted start that may have changed the board
            else:
                os.unlink(os.path.join(runs_dir(), f"{record['id']}.json"))
            outcomes.append((n, None, one_line(err)))
            continue
        try:
            if not ticket["title"]:
                ticket["title"] = row.get("title") or ""
            route = code_route(ticket["type"], ticket["size"], ticket["risk"], routing)
            try:            # start keeps an in-review ticket without a "Started on" comment: nothing to wait for (#422)
                before = None if ticket["previous_status"] == "in-review" else started_comments(repo, n)
            except Problem:
                before = None
            if venue == "codex":
                launch(repo, ticket, record, effort)
            elif venue == "gemini":
                launch(repo, ticket, record, gemini_tuple=gemini_tuple)
            else:
                launch(repo, ticket, record, route["effort"], route["tier"], mcp)
        except Problem as err:
            if not record.get("ended_at"):
                end_failed(record, str(err))
            outcomes.append((n, None, one_line(err)))
            continue
        outcomes.append((n, record, None))
        pending.append((record, before))
        if request is not None:
            remember_served(repo, request, record["id"])
    not_started = confirm_started(repo, pending)
    launched, failures = [], []
    named = f"{repo.name} " if args.all_projects else ""     # --all-projects: the stderr line names the project
    for n, record, why in outcomes:
        why = why or not_started.get(n)
        if why:
            failures.append({"number": n, "error": why})
            if not args.json:
                print(f"{named}#{n} not launched: {why}", file=sys.stderr, flush=True)
            continue
        launched.append(record)
        if not args.json:
            where = (f"pid {record['pid']}, log {record['log']}" if venue in ("headless", "codex", "gemini")
                     else f"id {record['bg_id']}")
            print(f"#{n} {venue} on {record['branch'] or 'the main checkout (ops)'} ({where})", flush=True)
    if wave_tier and launched:
        extra["wave"] = group_wave(repo, launched, wave_tier, routing["wave_effort"], args.json)
    return (dict({"venue": venue, "effort": effort, "launched": launched, "failed": failures, "skipped": skipped},
                 **extra), bool(failures))


def autodispatch_repo(project):
    """(the Repo, None) for a registered project that opted in and has no open incident; (None, why) for one that is
    skipped. Opted in: HARNESS_AUTODISPATCH is 1 (a string or a number) in the .claude/settings.json committed at
    origin/main (settings.committed_env), never the working tree, settings.local.json or this environment. A Problem
    when the project cannot be read: its folder gone, not a repository, gh failing."""
    if not os.path.isdir(project.path):
        raise Problem(f"{project.path} is not a folder (moved or removed? harness-projects lists the registry)")
    repo = Repo(project.path)
    if setting_from(AUTODISPATCH, committed_env(repo.main)) != "1":
        return None, f"not opted in ({AUTODISPATCH} is not 1 in .claude/settings.json at origin/main)"
    choice = drivers.resolve_driver(repo.main, owner=True)
    if choice["problem"]:
        raise Problem(choice["problem"])
    if choice["driver"] in ("codex", "gemini"):
        return None, f"driver {choice['driver']}"
    incidents = [f"#{i.get('number')}" for i in issues(repo).list(["incident"], "open")]
    if incidents:
        return None, f"incident {', '.join(incidents)} open"
    return repo, None


def cmd_dispatch_all(args, *, save_run_fn=None):
    """Sweep once, then dispatch opted-in projects in registry order, with a machine-scoped --max. While the queue is on
    (#940) the watchdog is the one starter, and this does nothing."""
    if args.max < 1:
        raise Problem("--max must be at least 1")
    as_json = wants_json(args)
    if stored_queue()["on"]:
        why = "the queue is on, so harness-work watchdog starts the tickets, in your order; nothing started"
        emit(as_json, {"all_projects": True, "venue": "bg", "max": args.max, "dry_run": args.dry_run, "live": None,
                       "projects": [], "why": why}, f"All projects: {why}.")
        return
    agents = Agents()
    records = load_runs(strict=True)
    sweep(records, agents, as_json, dry_run=args.dry_run)
    subscription_hold()
    projects = load_registry()
    inactive = inactive_runs(records, agents)
    live = sum(not is_cloud(r) for r in active_runs(records, inactive).values())
    taken, results, failed_any = 0, [], False
    if not as_json:
        print(f"All projects: {live} live, --max {args.max}" + (", dry run." if args.dry_run else "."), flush=True)
    for project in projects:
        entry = {"name": project.name, "path": project.path, "status": "dispatched", "why": None, "result": None}
        results.append(entry)
        try:
            repo, why = autodispatch_repo(project)
            if repo is None:
                entry.update(status="skipped", why=why)
                if not as_json:
                    line = f"skip {project.name}: {why}" if why == "driver codex" else f"{project.name}: skipped, {why}"
                    print(line, flush=True)
                continue
            routing = routing_of(repo)
            if not as_json:
                print(f"{project.name} ({repo.main}):", flush=True)
            snapshot = records if args.dry_run else load_runs(strict=True)
            data, failed = dispatch_repo(repo, args, routing, snapshot, inactive, preview=taken,
                                         save_run_fn=save_run_fn)
        except Problem as err:
            entry.update(status="failed", why=one_line(err))
            print(f"harness-work: {project.name}: {one_line(err)}", file=sys.stderr, flush=True)
            failed_any = True
            continue
        entry["result"] = data
        if args.dry_run:
            taken += len(data["plan"])
        failed_any = failed_any or failed
    if not args.dry_run:
        recover_handoffs(args)
        wake_handoffs()
    if as_json:
        emit(True, {"all_projects": True, "venue": "bg", "max": args.max, "dry_run": args.dry_run, "live": live,
                    "projects": results}, "")
    elif not projects:
        print("No registered projects (harness-projects add registers one).")
    if failed_any:
        sys.exit(1)


def _watchdog_alerts_path():
    return harness_home("dispatch", "watchdog-alerts.json")


def _alert_once(key, title, message, *, repo=None, ticket=None, comment_body=None, dry_run=False):
    """Send a macOS notification (and optional GitHub issue comment) at most once per `key`."""
    path = _watchdog_alerts_path()
    alerts = read_json(path)
    if not isinstance(alerts, dict):
        alerts = {}
    if key in alerts:
        return False
    if dry_run:
        return True
    send_notification(message, key, title)
    if repo is not None and ticket is not None and comment_body:
        try:
            board(repo, "comment", ticket, "--body", comment_body)
        except Problem as err:
            warn(f"#{ticket}: watchdog could not post alert comment: {err}")
    cutoff = now() - dt.timedelta(days=30)
    pruned = {k: v for k, v in alerts.items() if (parse_iso(v) or now()) >= cutoff}
    pruned[key] = iso(now())
    try:
        write_json(path, pruned)
    except (OSError, Problem) as err:
        warn(f"watchdog: could not save alert state: {err}")
    return True


def _resolve_watchdog_venue(repo, primary, records, dry_run):
    """(venue, driver_from) for `primary`, applying HARNESS_DRIVER_ORDER spillover if primary is usage-limited."""
    driver_from = None
    venue = "bg" if primary == "claude" else primary
    primary_limit = driver_usage_limit_hold(primary, records)
    if primary_limit:
        order_info = drivers.resolve_driver_order(repo.main)
        if not order_info["problem"] and order_info["order"]:
            for cand in [d for d in order_info["order"] if d != primary]:
                if spillover_candidate_blocker(repo, cand, dry_run) is None:
                    return ("bg" if cand == "claude" else cand), "fallback"
    return venue, driver_from


def _watchdog_repo(path):
    """The Repo of a registered folder, or None when there is no project to read there (#855): the folder is gone, is
    in no git repository, or its repository has no `origin`. A Problem when git fails for any other reason."""
    if folder_gone(path):
        return None
    try:
        repo = Repo(path)
    except Problem:
        # git says "not a git repository" of a damaged .git too, but there something is left to repair, so it counts.
        found = run(["git", "-C", path, "rev-parse", "--show-toplevel"], env=dict(os.environ, LC_ALL="C"))
        if "not a git repository (or any" in found.stderr and not os.path.lexists(os.path.join(path, ".git")):
            return None
        raise
    origin = git(repo.main, "config", "--get", "remote.origin.url")
    if origin.returncode == 1:          # the key is not set; any other failure is git's own
        return None
    if origin.returncode != 0:
        raise Problem(f"git config failed: {last_line(origin.stderr) or f'exit {origin.returncode}'}")
    return repo


def _watchdog_ticket_issue(repo, n):
    repo._issues.pop((repo.main, n), None)
    issues(repo).drop(n)
    return ticket_issue(repo, n)


def _watchdog_exhausted(repo, latest, count, dry_run):
    """Alert the owner, once per latest run, that a ticket is at REDISPATCH_MAX. Returns the report's row."""
    n, outcome = latest["ticket"], latest.get("outcome") or "ended"
    alerted = _alert_once(
        f"{repo.key}:{n}:{latest['id']}:exhausted", "Harness: retries exhausted",
        f"{repo.name} #{n} stopped after {count} tries (last: {outcome} at {latest.get('ended_at')})",
        repo=repo, ticket=n, dry_run=dry_run,
        comment_body=(f"Watchdog stopped retrying #{n} after {count} tries within {REDISPATCH_WINDOW.days} days "
                      f"(latest run `{latest['id']}`: `{outcome}`"
                      + (f" — {latest.get('error')}" if latest.get("error") else "")
                      + f"). Run `/harness:work {n}` interactively to inspect and resume."),
    )
    return {"repo": repo.name, "ticket": n, "runs": count, "last_run": latest["id"], "alerted": alerted}


def alert_at_limit(repo, numbers, exhausted):
    """Alert the owner of the tickets `numbers`, which a start left out at REDISPATCH_MAX, except those that the report
    `exhausted` has already."""
    for n in numbers:
        if not any(e["repo"] == repo.name and e["ticket"] == n for e in exhausted):
            ours = [r for r in load_runs(strict=True) if of_repo(r, repo)]
            exhausted.append(_watchdog_exhausted(repo, latest_runs(ours)[n], tries_to_limit(repo, ours, n), False))


def watchdog_dispatch(repo, driver, args, inactive, only=None, save_run_fn=None, check=None):
    """Start a project's ready tickets, or the tickets `only`, as the watchdog does: on `driver`, or on the one that
    _resolve_watchdog_venue takes instead. (The venue, dispatch_repo's result, whether a start failed.) `check` gets the
    venue before anything is reserved, and raises a Problem when nothing may start there (#921)."""
    records = load_runs(strict=True)
    venue, driver_from = _resolve_watchdog_venue(repo, driver, records, dry_run=False)
    dispatch_budget(venue)
    if check:
        check(venue)
    start = argparse.Namespace(only=only, after=None, venue=venue, api=False, max=args.max, all_projects=False,
                               dry_run=False, json=True, skip_local=False, defer_after=False, handoff=None,
                               handoff_deadline=None, driver_from=driver_from, sweep_ticket=None)
    data, failed = dispatch_repo(repo, start, routing_of(repo), records, inactive, watchdog=True,
                                 save_run_fn=save_run_fn)
    return venue, data, failed


def mark_path():
    return Path(harness_home("dispatch", "watchdog.again"))


@contextmanager
def watchdog_lease(mark=False):
    """Hold the lock of the one pass at a time: True, or False while another process has it. With `mark` (#944) that
    one is then asked to make one more pass. The lock is tried again after the mark is there, and its holder looks for
    the mark after it has let go, so one of the two makes that pass."""
    os.makedirs(harness_home("dispatch"), exist_ok=True)
    with open(harness_home("dispatch", "watchdog.lock"), "a", encoding="utf-8") as lease:
        def taken():
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True
        mine = taken()
        if not mine and mark:
            mark_path().touch()
            mine = taken()
        yield mine


def clear_mark():
    """For the holder of the lock, before its pass reads anything."""
    with suppress(FileNotFoundError):
        mark_path().unlink()


def pass_asked():
    """Whether somebody asked for one more pass, by a mark, and the queue is still on."""
    return mark_path().exists() and stored_queue()["on"]


def cmd_watchdog(args, *, save_run_fn=None):
    """Self-healing periodic watchdog across all drivers (Claude, Codex, Gemini):
    1. Sweep dead/orphaned/early runs and recover pending handoffs.
    2. Roll back clean stranded status:in-progress tickets to status:ready.
    3. Restart recoverable failed/early/orphaned tickets on their driver, up to REDISPATCH_MAX tries
       (counted_tries: each start tried here counts, one that fails or ends on a budget too, #836).
    4. Alert once (macOS notification + board comment) when retries are exhausted or recovery is blocked.
    5. Dispatch ready tickets under the same limit in HARNESS_AUTODISPATCH=1 repos on their resolved driver.
    A ticket the owner stopped (owner_held, #842) gets none of 2 to 5, only a skip line, until he releases it.
    While the queue is on (#940), one pass over the owner's order (manager_queue.py) takes the place of 5 and of the
    pending handoffs, and a project on hold gets none of 2 to 5; a damaged holds.json ends the tick after the sweep.
    Step 3 leaves ready tickets to the pass then, and counts tries as tries_to_limit does. When a start asked for one
    more pass during the tick, `harness-manager start` makes it after the lock is let go (#944).
    Between 1 and 2 the places of hung runs and chats are freed then (manager_slots.py, #922), and after the pass one
    notification tells what is new (manager_news.py, #941).
    The last line carries the time and calls the queues healthy only when every project could be read (#855)."""
    if args.max < 1:
        raise Problem("--max must be at least 1")
    as_json = wants_json(args)
    with watchdog_lease() as mine:
        if not mine:
            at = iso(now())
            report = {"skipped": "locked", "at": at, "dry_run": args.dry_run, "rolled_back": [], "restarted": [],
                      "exhausted": [], "blocked": [], "unread": [], "projects": 0}
            emit(as_json, report, f"Watchdog {at}: already running (locked).")
            return

        if not args.dry_run and not args.repo:
            clear_mark()                        # this tick's own pass is still to come
        queue_on, held = stored_queue()["on"], set()
        if queue_on:        # imported here, since these modules import this one
            from harness_lib import manager_news, manager_queue, manager_slots, manager_tasks
            manager_tasks.leave_caller(of_any_project=True)     # before the settings of any project are read
        agents = Agents()
        records = load_runs(strict=True)
        sweep(records, agents, as_json, dry_run=args.dry_run)
        freed = []
        if queue_on:
            held = manager_queue.held_folders()
            if not args.dry_run and not args.repo:      # the places are the machine's, so --repo frees none
                freed = manager_slots.free_places(records, agents)
        # Once, before the tick starts anything: Claude's answer does not list a run that started after it.
        inactive = inactive_runs(records, agents)
        if not args.dry_run:
            handoff_args = argparse.Namespace(max=args.max, all_projects=(args.repo is None))
            recover_handoffs(handoff_args, open_repo(args.repo) if args.repo else None)
            wake_handoffs()

        if args.repo:
            single = open_repo(args.repo)
            targets = [argparse.Namespace(name=single.name, path=single.main)]
        else:
            targets = load_registry()

        rolled_back, restarted, exhausted, blocked = [], [], [], []
        tried = []                      # (name, its Repo or None when git could not open it)
        for project in targets:
            try:
                repo = _watchdog_repo(project.path)
            except Problem as err:
                warn(f"watchdog: {project.name}: {err}")
                tried.append((project.name, None))
                continue
            if repo is None:
                continue
            tried.append((project.name, repo))
            if manager_state.folder_of(project) in held or repo.main in held:
                continue
            try:
                if issues(repo).list(["incident"], "open"):
                    continue
            except Problem as err:
                warn(f"watchdog: {repo.name}: cannot check open incidents: {err}")
                continue

            snapshot = records if args.dry_run else load_runs(strict=True)
            mine = [r for r in snapshot if of_repo(r, repo)]
            live = live_runs(mine, agents)

            told = set()                  # stopped tickets (#842) whose skip line is printed

            for n, latest in sorted(latest_runs(mine).items()):
                if n in live or not in_window(latest):
                    continue
                if role_block(repo, n):
                    continue
                try:
                    iss = _watchdog_ticket_issue(repo, n)
                except Problem as err:
                    warn(f"watchdog: {repo.name} #{n}: cannot read issue: {err}")
                    continue
                if not isinstance(iss, dict) or str(iss.get("state", "")).upper() != "OPEN":
                    continue
                labels = {lb.get("name") for lb in iss.get("labels") or [] if isinstance(lb, dict)}
                if labels & {"status:blocked", "status:needs-input"}:
                    continue
                in_progress = "status:in-progress" in labels
                is_ready = "status:ready" in labels
                in_review_landing = False
                if "status:in-review" in labels:
                    try:
                        in_review_landing = before_landing(repo, n, latest.get("branch")) is not None
                    except Problem as err:
                        warn(f"watchdog: {repo.name} #{n}: cannot read its pull requests: {err}")
                if not (in_progress or is_ready or in_review_landing):
                    continue
                if owner_held(latest):
                    told.add(n)
                    if not as_json:
                        print(f"skip #{n}: {stopped_why(n)}", flush=True)
                    continue

                outcome = latest.get("outcome") or "ended"
                if outcome == "ok" and not in_review_landing:
                    continue

                if in_progress and outcome != "ok":
                    if rollback_clean_start(repo, latest, dry_run=args.dry_run):
                        rolled_back.append({"repo": repo.name, "ticket": n, "run": latest["id"]})

                try:
                    count = tries_to_limit(repo, mine, n)
                except Problem as err:
                    warn(f"watchdog: {repo.name} #{n}: cannot read its comments: {err}")
                    continue
                if count >= REDISPATCH_MAX:
                    exhausted.append(_watchdog_exhausted(repo, latest, count, args.dry_run))
                    continue
                if queue_on and is_ready:       # no crash under way: the pass starts it when its line comes (#944)
                    continue

                driver = latest.get("driver")
                if driver not in ("claude", "codex", "gemini"):
                    choice = drivers.resolve_driver(repo.main, owner=True)
                    driver = choice["driver"] if not choice["problem"] else "claude"

                if args.dry_run:
                    restarted.append({"repo": repo.name, "ticket": n, "driver": driver, "dry_run": True})
                    continue

                try:
                    venue, data, failed_any = watchdog_dispatch(repo, driver, args, inactive, [n], save_run_fn)
                    if data.get("launched"):
                        restarted.append({"repo": repo.name, "ticket": n, "driver": venue if venue in ("codex", "gemini") else "claude",
                                          "run": data["launched"][0]["id"]})
                    elif failed_any and data.get("failed"):
                        why = data["failed"][0]["error"]
                        blocked.append({"repo": repo.name, "ticket": n, "why": why})
                except Problem as err:
                    why = one_line(err)
                    alert_key = f"{repo.key}:{n}:{latest['id']}:blocked"
                    _alert_once(alert_key, "Harness: watchdog blocked", f"{repo.name} #{n}: {why}")
                    blocked.append({"repo": repo.name, "ticket": n, "why": why})

            # Opted-in autodispatch repos (any driver: claude, codex, or gemini) continue ready tickets too.
            if not queue_on and setting_from(AUTODISPATCH, committed_env(repo.main)) == "1" and not args.dry_run:
                choice = drivers.resolve_driver(repo.main, owner=True)
                if not choice["problem"]:
                    try:
                        venue, data, _ = watchdog_dispatch(repo, choice["driver"], args, inactive,
                                                           save_run_fn=save_run_fn)
                        for n, why in ((s["number"], s["why"]) for s in data["skipped"]):
                            if why == stopped_why(n) and n not in told and not as_json:
                                print(f"skip #{n}: {why}", flush=True)
                        # Those the loop above did not stop: a last run that ended `ok`.
                        alert_at_limit(repo, data["at_limit"], exhausted)
                        for launched_rec in data.get("launched") or []:
                            restarted.append({"repo": repo.name, "ticket": launched_rec["ticket"],
                                              "driver": venue if venue in ("codex", "gemini") else "claude",
                                              "run": launched_rec["id"]})
                    except Problem as err:
                        warn(f"watchdog: {repo.name}: {err}")

        queue = None
        if queue_on and (args.dry_run or args.repo):
            why = "a dry run has no pass" if args.dry_run else "--repo is for one project, a pass is for all"
            queue = {"started": [], "not_started": [], "why": why}
        elif queue_on:
            queue = manager_queue.run_pass(args, agents, inactive, exhausted, save_run_fn, reuse=True)
            if not as_json:
                for row in queue["not_started"]:
                    print(f"queue: {row['line']} is not started: {row['why']}", flush=True)
            try:
                manager_news.tell(freed)
            except Exception as err:        # the work of the tick is done, whatever becomes of its news
                warn(f"watchdog: the news of this tick is not sent: {one_line(err)}")

        at = iso(now())
        unread = [name for name, repo in tried if repo is None or repo.main in unread_mains()]
        report = {
            "at": at,
            "dry_run": args.dry_run,
            "rolled_back": rolled_back,
            "restarted": restarted,
            "exhausted": exhausted,
            "blocked": blocked,
            "unread": unread,
            "projects": len(tried),
        }
        if queue:
            report.update(queue=queue, freed=freed)
        parts = []
        for stopped, what in ((True, "freed the place of"), (False, "could not stop")):
            lines = [row["line"] for row in freed if row["stopped"] is stopped]
            if lines:
                parts.append(f"{what} {', '.join(lines)}")
        if rolled_back:
            parts.append(f"rolled back {len(rolled_back)}")
        if restarted:
            parts.append(f"{'would restart' if args.dry_run else 'restarted'} {len(restarted)}")
        if queue and queue["started"]:
            parts.append(f"the queue started {', '.join(queue['started'])}")
        elif queue and queue["why"]:
            parts.append(f"the queue started nothing ({queue['why']})")
        if exhausted:
            parts.append(f"exhausted {len(exhausted)}")
        if blocked:
            parts.append(f"blocked {len(blocked)}")
        if unread:
            parts.append(f"could not read {len(unread)} of {len(tried)} projects")
        summary = f"Watchdog {at}: " + (", ".join(parts) if parts else "all queues healthy.")
        emit(as_json, report, summary)

    if pass_asked() and not args.dry_run:       # by a `start` that found the lock taken (#944)
        sys.stdout.flush()
        try:        # a process of its own reads GitHub and Claude's sessions anew
            subprocess.run([sys.executable, os.path.join(HERE, "harness-manager"), "start"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL if as_json else None)
        except OSError as err:
            warn(f"watchdog: cannot make one more pass, the next tick does: {err}")


def tickets_text(numbers):
    return ", ".join(f"#{n}" for n in sorted(numbers))


def open_wave(repo, n):
    """Ticket n's newest wave (waves.wave_of) while its review has not finished, else None: a redispatched ticket
    stays in that wave, and one whose wave was reviewed joins a new one."""
    wave = waves.wave_of(repo.key, n)
    review = wave.get("review") if wave else None
    if wave is None or (isinstance(review, dict) and review.get("reviewed_at")):
        return None
    return wave


def group_wave(repo, launched, tier, effort, as_json):
    """Stamp each launched run record with its wave: a ticket already in an unreviewed wave keeps it, the rest form
    one new wave (waves.create_wave), announced on stdout. The new wave's id, or None when every ticket had one."""
    kept, fresh = {}, []
    for record in launched:
        wave = open_wave(repo, record["ticket"])
        if wave is None:
            fresh.append(record)
        else:
            kept[record["id"]] = wave["id"]
    new = waves.create_wave(repo.key, repo.main, [r["ticket"] for r in fresh], tier, effort) if fresh else None
    for record in launched:
        record["wave"] = kept.get(record["id"]) or new["id"]
        save_run(record)
    if new is None:
        return None
    if not as_json:
        print(f"wave {new['id']}: {tickets_text(new['tickets'])} (reviewed together once all are in review)",
              flush=True)
    return new["id"]


def issue_status(issue):
    """The board status of a `gh issue view --json state,labels` answer: closed for a CLOSED issue, else the name
    after `status:` of its first status label, else None."""
    if not isinstance(issue, dict):
        return None
    if str(issue.get("state", "")).upper() == "CLOSED":
        return "closed"
    for label in issue.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str) and name.startswith("status:"):
            return name[len("status:"):]
    return None


def wave_detail(wave, state, prog):
    if state == "working":
        total = len(prog["done"]) + len(prog["waiting"])
        waiting = ", ".join(f"#{w['number']} ({w['status'] or 'no status'})" for w in prog["waiting"])
        return f"{len(prog['done'])} of {total} in review; waiting for {waiting}"
    review = wave.get("review") if isinstance(wave.get("review"), dict) else {}
    if state == "reviewing":
        return f"reviewing (run {review.get('run')})"
    if state == "reviewed":
        return f"reviewed {review.get('reviewed_at')}"
    return "no tickets" if state == "empty" else state


def cmd_waves(repo, args):
    """This repository's waves with their state and what each waits for, from the ticket caches; --refresh asks gh
    once per waiting ticket."""
    every = waves.load_waves(repo.key)
    numbers = sorted({n for w in every for n in w.get("tickets") or [] if isinstance(n, int)})
    statuses = waves.ticket_statuses(repo.key, numbers)
    if args.refresh:
        for n in numbers:
            if statuses[n] in waves.DONE:
                continue
            try:
                found = issues(repo).view(n, "state,labels")
            except Problem as err:
                warn(f"#{n}: cannot refresh its status; the cache's stands: {err}")
                continue
            statuses[n] = issue_status(found)
    rows = []
    for wave in every:
        tickets = [n for n in wave.get("tickets") or [] if isinstance(n, int)]
        if not args.all and all(statuses.get(n) == "closed" for n in tickets):
            continue
        prog = waves.progress(wave, statuses)
        state = waves.wave_state(wave, statuses)
        rows.append(dict(wave, state=state, done=prog["done"], waiting=prog["waiting"],
                         detail=wave_detail(wave, state, prog)))
    if args.json:
        emit(True, rows, "")
    elif not rows:
        print("No waves." if args.all else "No open waves (--all lists every wave).")
    else:
        lines = [("ID", "TICKETS", "STATE", "DETAIL")]
        lines += [(r["id"], tickets_text(r.get("tickets") or []) or "-", r["state"], r["detail"]) for r in rows]
        print(table(lines))


def cmd_wave_drop(repo, args):
    wave = waves.load_wave(repo.key, args.id)
    if wave is None:
        raise Problem(f"no wave {args.id} in this repository; harness-work waves --all lists them")
    review = wave.get("review")
    if isinstance(review, dict) and review.get("launched_at"):
        raise Problem(f"wave {args.id}'s review was launched at {review['launched_at']}; nothing dropped")
    if args.number not in (wave.get("tickets") or []):
        raise Problem(f"#{args.number} is not in wave {args.id}")
    wave = waves.drop_ticket(repo.key, args.id, args.number)
    emit(wants_json(args), wave, f"dropped #{args.number} from wave {args.id}")


def release_stop(record, *, dry_run=False):
    """Let the ticket of this latest run start again (#842), under `dry_run` in memory only. Its tries still count."""
    stop = dict(record.get("owner_stop") or {}, released_at=iso(now()))
    if dry_run:
        record["owner_stop"] = stop
    else:
        save_stop(record, stop)


def stop_refusal(record):
    """Why `harness-work stop` cannot end this live run, else None."""
    which = f"run {record['id']} of #{record['ticket']}"
    if is_cloud(record):
        return f"{which} is in the cloud ({record.get('url')}), out of this command's reach; nothing was stopped"
    if not record.get("bg_id") and not record.get("pid"):
        return f"{which} has no session or process id on record yet; nothing was stopped, try again in a minute"
    if record.get("bg_id") in own_session_ids() or record.get("pid") == os.getsid(0):
        return f"{which} is the session this command runs in; nothing was stopped, run it from another session"
    return None


def cmd_stop(repo, args):
    """The owner stops ticket N, whatever its driver (#842): its live runs end, then its live roles, and nothing starts
    N until he releases it (--release, or his own dispatch --only N). The mark is saved before anything ends, so that
    no sweep or watchdog restarts N in between, and taken back when a run or a role does not end. The runs end first,
    since a live host could start a fresh role after its roles ended."""
    n, as_json, agents = args.number, wants_json(args), Agents()

    def on_record():
        return {r["id"]: r for r in load_runs(n, strict=True) if r.get("ticket") == n and of_repo(r, repo)}

    runs = on_record()
    live = {rid: r for rid, r in runs.items() if run_live(r, agents)}
    exited = [r for rid, r in runs.items() if rid not in live and not r.get("ended_at")]
    if args.release:
        sweep(exited, agents, as_json)          # a session ended with `claude stop` holds N once its record is closed
        held = held_tickets(runs.values()).get(n)
        if held is not None:
            release_stop(held)
        emit(as_json, {"ticket": n, "stopped": [], "roles": [], "held": False},
             f"#{n} is not held; nothing to release" if held is None else
             f"#{n} is released: the watchdog and dispatch may start it again")
        return
    if not runs:
        raise Problem(f"#{n} has no run on record in {repo.name}; nothing to stop")
    refused = next(filter(None, map(stop_refusal, live.values())), None)
    if refused:
        raise Problem(refused)
    sweep(exited, agents, as_json)
    latest = latest_runs(runs.values())[n]
    marked = list({**live, latest["id"]: latest}.values())
    before = [(record, record.get("owner_stop")) for record in marked]
    try:
        with dispatch_lock():                   # no run of N is reserved between the check and the mark
            if set(on_record()) - set(runs):
                raise Problem(f"a run of #{n} started meanwhile; nothing was stopped, run harness-work stop {n} again")
            for record in marked:
                if not owner_held(record):
                    save_stop(record, {"at": iso(now())})
        try:
            for record in live.values():
                end_run(record)
            role_ids = stop_ticket_roles(repo, n)
        except Problem as err:
            raise Problem(f"{err}; #{n} was not marked as stopped, run harness-work stop {n} again") from None
        for record in marked:
            if record["id"] in live or not record.get("ended_at"):
                save_stop(record, record.get("owner_stop"), ended_at=iso(now()), outcome="stopped")
    except BaseException:
        for record, stop in before:
            save_stop(record, stop)
        raise
    ended = [{"id": r["id"], "driver": "codex" if is_codex(r) else "gemini" if is_gemini(r) else "claude"}
             for r in live.values()]
    lines = [f"stopped run {r['id']} ({r['driver']})" for r in ended] + [f"stopped role {rid}" for rid in role_ids]
    if not ended:
        lines.append(f"#{n} has no live run; its latest is {latest['id']}")
    lines.append(f"#{n} is held: the watchdog and dispatch start nothing for it until harness-work stop {n} --release")
    emit(as_json, {"ticket": n, "stopped": ended, "roles": role_ids, "held": True}, "\n".join(lines))


def cmd_runs(args):
    agents = Agents()
    records = load_runs(args.sweep_ticket)
    if args.sweep_ticket is not None:
        records = ticket_records(records, open_repo(None), args.sweep_ticket)
    if args.sweep:
        sweep(records, agents, wants_json(args))
    cutoff = now() - RECENT
    capped = set()
    if args.sweep_ticket is None:
        try:                    # the tickets dispatch would skip for the cap, in the repository of the cwd
            repo = open_repo(None)
            mine = [r for r in records if of_repo(r, repo)]
            capped.update(redispatch_candidates(repo, mine, live_runs(mine, agents), capped_only=True)[2].values())
        except Problem:         # not in a repository: nothing to mark
            pass
    shown = []
    for record in records:
        ended = parse_iso(record.get("ended_at"))
        if args.all or not closed(record) or (ended is not None and ended >= cutoff):
            row = dict(record, state=run_state(record, agents))
            if record.get("id") in capped:
                row["capped"] = True
            shown.append(row)
    shown.sort(key=lambda r: str(r.get("started_at")))
    if args.json:
        emit(wants_json(args), shown, "")
    elif not shown:
        print("No runs." if args.all else "No runs alive or ended in the last 24 h (--all lists every run).")
    else:
        rows = [("RUN", "TICKET", "VENUE", "STATE", "STARTED")]
        for r in shown:
            rows.append((str(r.get("id")), f"{os.path.basename(str(r.get('repo') or ''))} #{r.get('ticket')}",
                         str(r.get("venue")), r["state"] + (" capped" if r.get("capped") else ""),
                         str(r.get("started_at"))))
        print(table(rows))
