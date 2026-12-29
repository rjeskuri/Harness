"""CLI argument parser and main entrypoint for harness-work (#787)."""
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

from harness_lib.work_core import *
from harness_lib.work_budgets import *
from harness_lib.work_runs import *
from harness_lib.work_stages import *
from harness_lib.work_roles import *
from harness_lib.work_finish import *
from harness_lib.work_dispatch import *
from harness_lib.work_ops import *

def ticket_list(text):
    """An argparse `type=`: issue numbers separated by commas, in the order given, once each."""
    out = []
    for part in text.split(","):
        n = issue_number(part.strip())
        if n not in out:
            out.append(n)
    return out


def parser():
    repo_help = "the project (default: CLAUDE_PROJECT_DIR, else the cwd's repository)"
    with_repo = argparse.ArgumentParser(add_help=False)
    with_repo.add_argument("--repo", metavar="PATH", help=repo_help)
    with_json = argparse.ArgumentParser(add_help=False)
    with_json.add_argument("--json", action="store_true", help="print JSON")
    nested_json = argparse.ArgumentParser(add_help=False)     # never resets a --json given before the action
    nested_json.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print JSON")
    ap = Parser(prog="harness-work", description="Ticket worktrees, attempts, dispatch, runs and budgets.")
    sub = ap.add_subparsers(dest="cmd",
                            metavar="{start,attempt,stage,advance,cost,finish,driver,role,dispatch,stop,cloud,runs,"
                                    "waves,wave,budget,worktrees,branches,worktree,backup}")
    sub.required = True

    start = sub.add_parser("start", parents=[with_repo, with_json],
                           help="branch and worktree for a ticket, status in-progress, its context and answers")
    start.add_argument("number", type=issue_number, metavar="N")
    start.add_argument("--venue", default="interactive", choices=("interactive",) + VENUES + ("cloud",),
                       help="named in the start comment (dispatch passes its own)")

    role = sub.add_parser("role", help="launch, wait for or stop a supervised role, or verify Claude Code")
    actions = role.add_subparsers(dest="action", required=True)
    actions.add_parser("verify-claude", parents=[with_json],
                       help="verify the native Claude Code bundle checks without inference")
    rstart = actions.add_parser("start", parents=[with_repo, with_json])
    rstart.add_argument("role")
    rstart.add_argument("--ticket", type=issue_number)
    rstart.add_argument("--brief-file", required=True,
                        help='approved brief, byte-for-byte as supplied to discover with --bundle; with --bundle and '
                             '--ticket, must be JSON: {"ticket": N, "review": {"head": "<sha>", "base": "<sha>", '
                             '"mode": "full"|"fix"}}')
    rstart.add_argument("--head")
    rstart.add_argument("--stage", help="record the stage (review or fix for bundle reviews)")
    rstart.add_argument("--scratch", metavar="PATH")
    rstart.add_argument("--model", help="requested model; bundle waits report observed_model separately")
    rstart.add_argument("--effort", choices=EFFORTS)
    rstart.add_argument("--bundle", metavar="PATH", help="use a validated discovery bundle for reviewer or researcher")
    rstart.add_argument("--run-timeout", type=float, metavar="SECONDS",
                        help="optional bundle turn deadline in seconds (default: uncapped; 0 also uncapped)")
    select_provider = rstart.add_mutually_exclusive_group()
    select_provider.add_argument("--driver", dest="provider", choices=("codex", "claude", "gemini"),
                                 default=argparse.SUPPRESS,
                                 help="driver for supervised roles. claude runs a bundle reviewer or researcher on a "
                                      "Claude Code that passed the check of role verify-claude, which a start runs "
                                      "once itself for an unverified version or executable. "
                                      "Claude requires a first-party subscription login and a zero-inference tool and "
                                      "connector check in the receiving process. HARNESS_CLAUDE overrides native "
                                      "executable selection. "
                                      "gemini runs agy (HARNESS_AGY, else PATH) in plan mode on the model of the "
                                      "execution tuple verified by harness-gemini verify-review or verify-planning, "
                                      "with Gemini consent, hold and sign-in; the run's model is agy's log label. "
                                      "Without --bundle, gemini runs planner in plan mode (after verify-planning) or "
                                      "starts a test-author, coder or test-breaker on a writer tuple verified by "
                                      "harness-gemini verify-writer --repo <checkout>, in that tuple's mode, and role "
                                      "wait commits its changes from outside")
    select_provider.add_argument("--provider", choices=("codex", "gemini"), default=None,
                                 help="default: gemini when the active driver is gemini, else codex; gemini is "
                                      "--driver gemini and verifies consent, budget, sign-in and host observations")
    for name in ("wait", "stop"):
        action = actions.add_parser(name, parents=[with_repo, with_json])
        action.add_argument("id")
        if name == "wait":
            action.add_argument("--timeout", type=float, default=540, help="how long to poll before returning exit 8")
            action.add_argument("--no-timeout", action="store_true",
                                help="poll without a deadline until the role finishes")

    attempt = sub.add_parser("attempt", parents=[with_repo, with_json],
                             help="record a stage's result; prints done, retry, escalate <tier> [<effort>] or "
                                  "park (escalate opus high, then escalate opus xhigh, then park; fix retries, "
                                  "then park; a breaker failure is done)")
    attempt.add_argument("number", type=issue_number, metavar="N")
    attempt.add_argument("stage", choices=STAGES)
    attempt.add_argument("result", choices=("pass", "fail"))

    stage = sub.add_parser("stage", parents=[with_repo, with_json],
                           help="record a stage's result as attempt does, then print the work loop's next step")
    stage.add_argument("number", type=issue_number, metavar="N")
    stage.add_argument("stage", choices=STAGES)
    stage.add_argument("result", choices=("pass", "fail"))
    stage.add_argument("--breaker-required", action="store_true",
                       help="the high-risk change affects a hook decision or a data-destructive operation")
    for recorder in (attempt, stage):     # #653: the stage's provider routes; --run records a role run's identity
        recorder.add_argument("--tier", choices=TIERS + (CODEX_CODER, CODEX_REVIEWER),
                              help="the tier this attempt ran at (default: the route of the stage's provider, the "
                                   "builder's, or for review the reviewer's, as `driver --stage` previews them)")
        recorder.add_argument("--effort", choices=EFFORTS,
                              help="the effort this attempt ran at (default: the route's effort for Codex or the "
                                   "routed Claude tier)")
        recorder.add_argument("--run", metavar="ID",
                              help="a completed role run of this ticket and stage (harness-work role): its record's "
                                   "driver, model and effort are this attempt's provider, tier and effort, its "
                                   "observed_model the entry's; not with --tier or --effort")

    cost_ = sub.add_parser("cost", parents=[with_repo],
                           help="a ticket's tokens and model time per stage and model, with its rounds; "
                                "saves cost/<N>.json")
    cost_.add_argument("number", type=issue_number, metavar="N")
    cost_.add_argument("--pr", type=issue_number, metavar="P", help="the pull request, kept in the record")
    output = cost_.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="print the record")
    output.add_argument("--markdown", action="store_true", help="print the Cost block of the Resolution")
    cost_.add_argument("--landed-by", metavar="loop|hand",
                       help="who landed the PR, kept in the record (default: the saved record's)")

    finish = sub.add_parser("finish", parents=[with_repo, with_json],
                            help="a started ticket's CI wait, head review coverage, ready and land, resumable")
    finish.add_argument("number", type=issue_number, metavar="N")
    finish.add_argument("--pr", type=issue_number, metavar="P", required=True, help="the ticket's pull request")

    adv = sub.add_parser("advance", parents=[with_repo, with_json],
                         help="validate completed stage evidence and launch or reconcile the next routed role")
    adv.add_argument("number", type=issue_number, metavar="N")
    adv.add_argument("--dry-run", action="store_true",
                     help="validate evidence, write the bounded brief, and record the handoff without launching")
    adv.add_argument("--breaker-required", action="store_true",
                     help="route tests -> breaker instead of tests -> code on a risk:high ticket")

    driver = sub.add_parser("driver", parents=[with_repo, with_json], help="show the selected ticket driver and its source")
    driver.add_argument("--stage", choices=("code", "review"),
                        help="preview the requested host, builder and reviewer for this stage (HARNESS_DRIVER, "
                             "HARNESS_BUILD_DRIVER, HARNESS_REVIEW_DRIVER): selection policy, not proof of the "
                             "provider or model that ran")
    driver.add_argument("--ticket", type=issue_number, help="the ticket the preview is for, echoed in its output")
    pstatus = sub.add_parser("provider-status", parents=[with_repo, with_json],
                             help="a provider's consent, account availability, capability and budget hold for one "
                                  "purpose, each reported separately; probes local metadata only, never a prompt")
    pstatus.add_argument("provider", choices=providers.PROVIDERS)
    pstatus.add_argument("--purpose", required=True, choices=providers.PURPOSES)

    dispatch = sub.add_parser("dispatch", parents=[with_repo, with_json],
                              help="start and launch a session per ready ticket")
    dispatch.add_argument("--max", type=int, default=None,
                          help=f"live runs at most (default {DISPATCH_MAX}; with --all-projects {ALL_PROJECTS_MAX}, "
                               f"counted across every project)")
    dispatch.add_argument("--venue", choices=VENUES,
                          help="default: bg (the subscription; held while the subscription budget is exhausted, or "
                               "with HARNESS_DRIVER_FALLBACK=codex launched under Codex while a usage limit holds it); "
                               "headless bills the API key and is refused while the api budget is exhausted")
    dispatch.set_defaults(driver_from=None)     # "fallback" once cmd_dispatch falls back to Codex (#574)
    dispatch.add_argument("--api", action="store_true",
                          help="alias for --venue headless: runs headless, billed to the API key")
    dispatch.add_argument("--dry-run", action="store_true", help="print the plan; start and launch nothing")
    dispatch.add_argument("--skip-local", action="store_true",
                          help="skip needs-local and ops tickets (for a remote/second machine; or set HARNESS_SKIP_LOCAL=1)")
    dispatch.add_argument("--defer-after", action="store_true", help=argparse.SUPPRESS)
    dispatch.add_argument("--handoff-worker", type=int, help=argparse.SUPPRESS)
    dispatch.set_defaults(handoff=None, handoff_deadline=None)
    dispatch.add_argument("--all-projects", action="store_true",
                          help=f"every registered project whose .claude/settings.json at origin/main sets "
                               f"{AUTODISPATCH} to 1 and that has no open incident issue, in bg; not with --api, "
                               f"--venue headless, --only, --after or --repo")
    job = dispatch.add_mutually_exclusive_group()
    job.add_argument("--install-launchd", action="store_true",
                     help=f"run dispatch --all-projects --max {ALL_PROJECTS_MAX} hourly (a LaunchAgent); "
                          f"dispatches nothing now")
    job.add_argument("--uninstall-launchd", action="store_true", help="remove that LaunchAgent")
    dispatch.add_argument("--sweep-ticket", type=issue_number, metavar="N",
                          help="sweep only this checkout's ticket N before dispatch; requires --only N")
    pick = dispatch.add_mutually_exclusive_group()
    pick.add_argument("--only", type=ticket_list, metavar="N[,N...]",
                      help="consider only these tickets (each ready, or in progress with an ended run); "
                           "any other is skipped with the reason")
    pick.add_argument("--after", type=issue_number, metavar="N",
                      help="consider the ready tickets ticket N blocked, else the first ready ticket without a "
                           "live run")

    wd = sub.add_parser("watchdog", parents=[with_repo, with_json],
                        help="sweep, roll back clean stranded runs, restart broken dispatches, and alert on exhaustion")
    wd.add_argument("--max", type=int, default=ALL_PROJECTS_MAX,
                    help=f"live runs at most (default {ALL_PROJECTS_MAX})")
    wd.add_argument("--dry-run", action="store_true", help="inspect and report without rolling back, restarting, or alerting")
    wd_job = wd.add_mutually_exclusive_group()
    wd_job.add_argument("--install-launchd", action="store_true",
                        help=f"run watchdog --max {ALL_PROJECTS_MAX} every {WATCHDOG_INTERVAL // 60} min (a LaunchAgent)")
    wd_job.add_argument("--uninstall-launchd", action="store_true", help="remove the watchdog LaunchAgent")

    stop = sub.add_parser("stop", parents=[with_repo, with_json],
                          help="end a ticket's live run and roles in any driver and hold the ticket: the watchdog and "
                               "dispatch start nothing for it until --release or your own dispatch --only N")
    stop.add_argument("number", type=issue_number, metavar="N")
    stop.add_argument("--release", action="store_true", help="let a held ticket start again; stops nothing")

    cloud = sub.add_parser("cloud", parents=[with_repo, with_json],
                           help="start a ticket, push its branch and launch a Claude cloud session on it")
    cloud.add_argument("number", type=issue_number, metavar="N")

    runs = sub.add_parser("runs", parents=[with_json], help="dispatched runs, alive or ended in the last 24 h")
    runs.add_argument("--sweep", action="store_true", help="close ended runs and classify their outcome")
    runs.add_argument("--sweep-ticket", type=issue_number, metavar="N",
                      help="limit listing and any sweep to ticket N in this checkout; omit cap annotations")
    runs.add_argument("--all", action="store_true", help="every run on record")

    waves_ = sub.add_parser("waves", parents=[with_repo, with_json],
                            help="this repository's waves (the tickets one dispatch launched) and where each stands")
    waves_.add_argument("--all", action="store_true", help="every wave, those whose tickets are all closed too")
    waves_.add_argument("--refresh", action="store_true",
                        help="ask gh for each waiting ticket's status instead of trusting its cache")

    wave = sub.add_parser("wave", help="one wave")
    wave_sub = wave.add_subparsers(dest="action", metavar="{drop}")
    wave_sub.required = True
    drop = wave_sub.add_parser("drop", parents=[with_repo, with_json],
                               help="take a ticket out of a wave whose review was not launched")
    drop.add_argument("id", metavar="ID")
    drop.add_argument("number", type=issue_number, metavar="N")

    budget = sub.add_parser("budget", parents=[with_json],
                            help="the api, cloud, subscription, codex and gemini budgets")
    budget_sub = budget.add_subparsers(dest="action", metavar="{status,exhaust,reset,calls,clear-gh-cache}")
    budget_sub.add_parser("status", parents=[nested_json], help="each budget's state (the default)")
    ex = budget_sub.add_parser("exhaust", parents=[nested_json], help="mark a budget exhausted")
    ex.add_argument("name", choices=BUDGETS)
    ex.add_argument("--reason", required=True, metavar="TEXT")
    ex.add_argument("--hours", type=float, default=EXHAUST_HOURS, help="default 24")
    reset = budget_sub.add_parser("reset", parents=[nested_json], help="mark a budget available")
    reset.add_argument("name", choices=BUDGETS)
    calls = budget_sub.add_parser("calls", parents=[nested_json],
                                  help="the gh call log: totals by tool, command, ticket and hour, the busiest minute")
    calls.add_argument("--hours", default=str(CALLS_HOURS), metavar="H",
                       help="the window, default 24 (checked by the command: a bad value is one line, exit 1)")

    budget_sub.add_parser("clear-gh-cache", parents=[nested_json],
                          help="remove gh's cached RATE_LIMIT refusals (status names them)")

    wts = sub.add_parser("worktrees", parents=[with_repo, with_json],
                         help="the ticket worktrees with age, PR state and the stale flag")
    wts.add_argument("--stale", type=float, default=7, metavar="DAYS", help="default 7")

    brs = sub.add_parser("branches", parents=[with_repo, with_json],
                         help="origin's t/* branches without a worktree, with issue, newest PR and the stale flag")
    brs.add_argument("--prune", action="store_true",
                     help="delete each stale branch through the GitHub API; print deleted or kept with the reason")

    wt = sub.add_parser("worktree", help="one ticket worktree")
    wt_sub = wt.add_subparsers(dest="action", metavar="{remove}")
    wt_sub.required = True
    rm = wt_sub.add_parser("remove", parents=[with_repo],
                           help="remove a worktree and delete its branch, and origin's when it is stale")
    rm.add_argument("branch")
    rm.add_argument("--discard", action="store_true", help="remove it even with uncommitted changes")

    backup = sub.add_parser("backup", help="the snapshots taken before destructive commands, and their restore")
    backup_sub = backup.add_subparsers(dest="action", metavar="{list,restore}")
    backup_sub.required = True
    blist = backup_sub.add_parser("list", parents=[with_repo, with_json],
                                  help="this repository's snapshots, newest first")
    blist.add_argument("--all", action="store_true", help="every snapshot in ~/.claude/harness/backups/ too")
    brestore = backup_sub.add_parser("restore", parents=[with_repo, with_json],
                                     help="put a snapshot's items back; refused over an existing path without --force")
    brestore.add_argument("id", metavar="ID")
    brestore.add_argument("--path", metavar="P", help="only the items at or under P")
    brestore.add_argument("--to", metavar="DIR", help="under DIR instead of at the original paths")
    brestore.add_argument("--force", action="store_true",
                          help="snapshot the existing paths it replaces first, then replace them")
    return ap


def main(*, save_run_fn=None, **_bindings):
    ap = parser()
    args = ap.parse_args()
    if args.cmd == "dispatch":
        given = [flag for flag, on in (("--all-projects", args.all_projects), ("--max", args.max is not None),
                                       ("--venue", args.venue), ("--api", args.api), ("--dry-run", args.dry_run),
                                       ("--only", args.only is not None), ("--after", args.after is not None),
                                       ("--repo", args.repo), ("--sweep-ticket", args.sweep_ticket is not None)) if on]
        if (args.install_launchd or args.uninstall_launchd) and given:
            ap.error(f"dispatch: --install-launchd and --uninstall-launchd take no {given[0]}")
        if args.sweep_ticket is not None and args.only != [args.sweep_ticket]:
            ap.error("dispatch: --sweep-ticket N requires matching --only N")
        if args.defer_after and args.after is None:
            ap.error("dispatch: --defer-after requires --after N")
        if args.api:
            if args.venue == "bg":
                ap.error("dispatch: --api is --venue headless and cannot go with --venue bg")
            args.venue = "headless"
        if args.all_projects:
            if args.venue == "headless":
                ap.error("dispatch: --all-projects launches bg sessions on the subscription and cannot go with "
                         + ("--api" if args.api else "--venue headless"))
            other = next((flag for flag in ("--only", "--after", "--repo") if flag in given), None)
            if other:
                ap.error(f"dispatch: --all-projects cannot go with {other}")
        if args.max is None:
            args.max = ALL_PROJECTS_MAX if args.all_projects else DISPATCH_MAX
    try:
        now()  # an unreadable HARNESS_NOW stops here, before any command has written anything
        if args.cmd in ("role", "dispatch", "stop", "finish", "advance", "watchdog") and roles.bound_role():
            raise Problem(f"only the main session may run harness-work {args.cmd}")
        if args.cmd == "runs":
            cmd_runs(args)
        elif args.cmd == "budget":
            cmd_budget(args)
        elif args.cmd == "backup":
            cmd_backup(args)
        elif args.cmd == "watchdog" and args.install_launchd:
            install_watchdog_launchd()
        elif args.cmd == "watchdog" and args.uninstall_launchd:
            uninstall_watchdog_launchd()
        elif args.cmd == "watchdog":
            cmd_watchdog(args, save_run_fn=save_run_fn)
        elif args.cmd == "dispatch" and args.install_launchd:
            install_launchd()
        elif args.cmd == "dispatch" and args.uninstall_launchd:
            uninstall_launchd()
        elif args.cmd == "dispatch" and args.all_projects:
            cmd_dispatch_all(args, save_run_fn=save_run_fn)
        elif args.cmd == "dispatch" and args.handoff_worker is not None:
            retry_handoffs(args)
        elif args.cmd == "finish":
            cmd_finish(args)
        elif args.cmd == "role" and args.action == "verify-claude":
            verified = claude_role.verify(DEFAULT_TIER, claude_role.executable())
            emit(args.json, verified, f"Verified Claude Code {verified['version']} at {verified['executable']} "
                                      f"(saved {verified['record']})")
        else:
            command = {"start": cmd_start, "attempt": cmd_attempt, "stage": cmd_stage, "advance": cmd_advance,
                       "cost": cmd_cost, "dispatch": cmd_dispatch, "stop": cmd_stop,
                       "role": cmd_role, "driver": cmd_driver, "provider-status": cmd_provider_status, "cloud": cmd_cloud, "waves": cmd_waves, "wave": cmd_wave_drop, "worktrees": cmd_worktrees,
                       "branches": cmd_branches, "worktree": cmd_worktree_remove}[args.cmd]
            if args.cmd == "dispatch":
                cmd_dispatch(open_repo(args.repo), args, save_run_fn=save_run_fn)
            else:
                command(open_repo(args.repo), args)
    except Problem as err:
        sys.exit(f"harness-work: {one_line(err)}")
