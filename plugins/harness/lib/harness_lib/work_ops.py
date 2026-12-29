"""Worktree, origin branch, backup, and LaunchAgent operations for harness-work (#787)."""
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

from harness_lib.active_plugin import stable_plugin
from harness_lib.work_core import *
from harness_lib.work_budgets import *
from harness_lib.work_runs import *

TICKET_BRANCH_RE = re.compile(r"t/([0-9]+)-[^/]+")      # t/N-<slug>, the form start creates

def cmd_worktrees(repo, args):
    if args.stale < 0:
        raise Problem("--stale must be 0 or more days")
    base = os.path.realpath(repo.worktrees_dir) + os.sep
    rows, gh_failed = [], None
    current = now()
    for entry in worktree_entries(repo.main, git_ok):
        path = os.path.realpath(entry.path)
        if not path.startswith(base) or entry.bare:
            continue
        when = None
        if os.path.isdir(path):
            log = git(path, "log", "-1", "--format=%ct")
            if log.returncode == 0 and log.stdout.strip().isdigit():
                when = dt.datetime.fromtimestamp(int(log.stdout.strip()), dt.timezone.utc)
            status = git(path, "status", "--porcelain")
            dirty = status.returncode == 0 and bool(status.stdout.strip())
        else:
            dirty = False
        pr = None
        branch = entry.branch
        if branch and gh_failed is None:
            try:
                found = issues(repo).pulls(branch, "all", 1)
                if isinstance(found, list) and found and isinstance(found[0], dict):
                    pr = {"number": found[0].get("number"), "state": str(found[0].get("state") or "").upper(),
                          "draft": bool(found[0].get("isDraft"))}
            except Problem as err:
                gh_failed = err
                warn(f"PR states unknown: {err}")
        age_days = (current - when).total_seconds() / 86400 if when else None
        stale = age_days is not None and age_days > args.stale and not (pr and pr["state"] == "OPEN")
        rows.append({"path": path, "branch": branch, "last_commit": iso(when) if when else None,
                     "age_days": round(age_days, 2) if age_days is not None else None, "pr": pr,
                     "dirty": dirty, "missing": not os.path.isdir(path), "stale": stale})
    if args.json:
        emit(wants_json(args), rows, "")
        return
    if not rows:
        print("No ticket worktrees.")
        return
    lines = [("BRANCH", "AGE", "PR", "FLAGS", "PATH")]
    for r in rows:
        age = age_text(r["age_days"] * 86400) if r["age_days"] is not None else "?"
        pr = "-" if not r["pr"] else f"#{r['pr']['number']} {r['pr']['state'].lower()}" + \
            (" draft" if r["pr"]["draft"] else "")
        flags = ",".join(f for f in ("stale", "dirty", "missing") if r[f]) or "-"
        lines.append((r["branch"] or "(detached)", age, pr, flags, os.path.relpath(r["path"], repo.main)))
    print(table(lines))


def branch_ticket(branch):
    """N of a ticket branch t/N-<slug>, else None."""
    found = TICKET_BRANCH_RE.fullmatch(branch or "")
    return int(found.group(1)) if found and int(found.group(1)) > 0 else None


def origin_refs(repo, *patterns):
    """{ref: sha} of origin's refs matching `patterns`, read from origin now (`git ls-remote`), never from the local
    refs/remotes/origin/*, which lack what a cloud session or a CI fix pushed since the last fetch. Problem when
    origin cannot be read."""
    refs = {}
    for line in git_ok(repo.main, "ls-remote", "origin", *patterns).splitlines():
        sha, _, ref = line.partition("\t")
        if ref.strip():
            refs[ref.strip()] = sha.strip()
    return refs


def live_run_branches(repo):
    """{branch: run id} of this repository's live runs, by run_live (every venue)."""
    agents = Agents()
    return {r["branch"]: r.get("id") for r in load_runs()
            if of_repo(r, repo) and isinstance(r.get("branch"), str) and r["branch"] and run_live(r, agents)}


def judge_branch(repo, branch, tip, refs, live):
    """Origin's ticket branch `branch` at `tip`: {branch, ticket, tip, issue {state, state_reason} or None, pr (the
    newest, {number, state}) or None, stale, reason}. Stale only when its issue is CLOSED, none of its PRs is OPEN, no
    live run names it (`live`, live_run_branches) and `tip` is the head of one of its PRs (refs/pull/N/head in
    `refs`, read from origin) or, with no PR, its issue was closed as completed: the commits stay reachable or have
    landed. A failed or unreadable gh answer keeps it and is one of its reasons, never read as an answer. `reason`
    says why it is stale, or every reason it is kept."""
    n = branch_ticket(branch)
    kept, issue, prs = [], None, None
    if branch in live:
        kept.append(f"a live run names it ({live[branch]})")
    try:
        found = ticket_issue(repo, n)
        if not isinstance(found, dict) or not found.get("state"):
            raise Problem(f"gh issue view {n} printed no issue state")
        issue = {"state": str(found["state"]).upper(), "state_reason": str(found.get("stateReason") or "").upper()
                 or None}
    except Problem as err:
        kept.append(f"cannot read issue #{n}: {err}")
    try:
        prs = branch_prs(repo, branch, strict=True)
    except Problem as err:
        kept.append(f"cannot list its PRs: {err}")
    if issue is not None and issue["state"] != "CLOSED":
        kept.append(f"issue #{n} is {issue['state'].lower()}")
    held = None
    if prs:
        opened = [pr for pr in prs if str(pr.get("state", "")).upper() == "OPEN"]
        held = next((pr for pr in prs if refs.get(f"refs/pull/{pr.get('number')}/head") == tip), None)
        if opened:
            kept.append(f"PR #{opened[0].get('number')} is open")
        elif held is None:
            numbers = ", ".join(f"#{pr.get('number')}" for pr in prs)
            kept.append(f"its tip {tip[:7]} is the head of none of its PRs ({numbers}), so its later commits would "
                        f"be lost")
    elif prs == [] and issue is not None and issue["state"] == "CLOSED" and issue["state_reason"] != "COMPLETED":
        how = (issue["state_reason"] or "no reason").lower().replace("_", " ")
        kept.append(f"no PR holds its commits and #{n} was closed as {how}, not as completed")
    if kept:
        reason = "; ".join(kept)
    elif held is not None:
        reason = f"#{n} closed, PR #{held.get('number')} holds its tip"
    else:
        reason = f"#{n} closed as completed, no PR"
    newest = prs[0] if prs else None
    return {"branch": branch, "ticket": n, "tip": tip, "issue": issue,
            "pr": {"number": newest.get("number"), "state": str(newest.get("state") or "").upper()} if newest else None,
            "stale": not kept, "reason": reason}


def delete_origin_branch(repo, branch):
    """Delete origin's `branch` through the GitHub API, in the main checkout (whose repository `{owner}/{repo}`
    names, as for the tool's other gh calls); never through git push, so the pre-push hook and branch_guard go on
    refusing a raw delete. Problem with gh's error."""
    gh_json(repo, ["api", f"repos/{{owner}}/{{repo}}/git/refs/heads/{quote(branch)}", "-X", "DELETE"])


def cmd_branches(repo, args):
    trees = {e.branch for e in worktree_entries(repo.main, git_ok) if e.branch and os.path.isdir(e.path)}
    refs = origin_refs(repo, "refs/heads/t/*", "refs/pull/*/head")
    found = [(ref[len("refs/heads/"):], tip) for ref, tip in refs.items() if ref.startswith("refs/heads/")]
    branches = sorted(((branch_ticket(branch), branch, tip) for branch, tip in found
                       if branch_ticket(branch) is not None and branch not in trees))
    branches = [(branch, tip) for _, branch, tip in branches]
    live = live_run_branches(repo) if branches else {}
    rows = [judge_branch(repo, branch, tip, refs, live) for branch, tip in branches]
    if not args.prune:
        if wants_json(args):
            emit(True, rows, "")
        elif not rows:
            print("No ticket branches on origin without a worktree.")
        else:
            lines = [("BRANCH", "ISSUE", "PR", "VERDICT")]
            for r in rows:
                state = f"#{r['ticket']} {r['issue']['state'].lower()}" if r["issue"] else f"#{r['ticket']} ?"
                pr = f"#{r['pr']['number']} {r['pr']['state'].lower()}" if r["pr"] else "-"
                lines.append((r["branch"], state, pr, ("stale: " if r["stale"] else "keep: ") + r["reason"]))
            print(table(lines))
        return
    failed = 0
    for r in rows:
        r["deleted"] = False
        if not r["stale"]:
            line = f"kept origin/{r['branch']}: {r['reason']}"
        else:
            try:
                delete_origin_branch(repo, r["branch"])
                r["deleted"] = True
                line = f"deleted origin/{r['branch']}: {r['reason']}"
            except Problem as err:
                failed += 1
                r["error"] = str(err)
                line = f"not deleted origin/{r['branch']}: {err}"
        if not wants_json(args):
            print(one_line(line), flush=True)
    if wants_json(args):
        emit(True, rows, "")
    if failed:
        raise Problem(f"{failed} of {sum(1 for r in rows if r['stale'])} stale branches could not be deleted")


def prune_after_remove(repo, branch):
    """worktree remove's remote step, by judge_branch as `branches --prune`: origin's ticket branch deleted when stale
    (`deleted origin/<branch>: <why>` on stdout), else kept with its reasons (one warning); nothing for a branch that
    is no ticket branch or that origin does not have. A failed DELETE is Problem."""
    if branch_ticket(branch) is None:
        return
    try:
        refs = origin_refs(repo, f"refs/heads/{branch}", "refs/pull/*/head")
    except Problem as err:
        warn(f"kept origin/{branch}: cannot read origin: {err}")
        return
    tip = refs.get(f"refs/heads/{branch}")
    if tip is None:
        return
    row = judge_branch(repo, branch, tip, refs, live_run_branches(repo))
    if not row["stale"]:
        warn(f"kept origin/{branch}: {row['reason']}")
        return
    try:
        delete_origin_branch(repo, branch)
    except Problem as err:
        raise Problem(f"origin/{branch} not deleted: {err}") from None
    print(one_line(f"deleted origin/{branch}: {row['reason']}"), flush=True)


def backup_main(args):
    """The main checkout backup acts for: --repo (which must be in a repository), else CLAUDE_PROJECT_DIR, else the
    cwd's; None outside a repository."""
    try:
        return repo_facts(args.repo or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd(), git, last_line)[2]
    except NotARepository as exc:
        if args.repo:
            raise Problem(str(exc)) from None
        return None
    except RepoError as exc:
        raise Problem(str(exc)) from None


def size_text(count):
    """Bytes in decimal units, as Finder shows them: 512 B, 3.4 kB, 1.2 MB."""
    if count < 1000:
        return f"{count} B"
    for unit in ("kB", "MB", "GB", "TB"):
        count /= 1000
        if count < 999.95 or unit == "TB":
            return f"{count:.1f} {unit}"


def cmd_backup_list(main, args):
    found = backups.snapshots(main, everything=args.all or main is None)
    if args.json:
        emit(True, found, "")
        return
    if not found:
        print("No backups.")
        return
    current, rows = time.time(), [("ID", "AGE", "ITEMS", "SIZE", "COMMAND")]
    for manifest in found:
        then = parse_iso_seconds(manifest.get("at"))
        items = [i for i in manifest["items"] if isinstance(i, dict)]
        refs = [r for r in manifest.get("refs") or [] if isinstance(r, dict)]
        size = sum(i["bytes"] for i in items if isinstance(i.get("bytes"), int) and not isinstance(i["bytes"], bool))
        rows.append((manifest["id"], ago_text(then, current) if then is not None else "?", str(len(items) + len(refs)),
                     size_text(size), one_line(manifest.get("command") or "")))
    print(table(rows))


def cmd_backup_restore(main, args):
    def progress(kind, value):
        if args.json:
            return
        if kind == "saved":
            count = len(value["items"])
            print(f"backup {value['id']} holds the {count} path{'' if count == 1 else 's'} this restore replaces",
                  flush=True)
        elif kind == "ref":
            print(value, flush=True)
        else:
            print(f"restored {value}", flush=True)

    result = backups.restore(main, args.id, only=args.path, to=args.to, force=args.force, cwd=os.getcwd(),
                             command=" ".join(["harness-work"] + [shlex.quote(a) for a in sys.argv[1:]]),
                             progress=progress)
    if args.json:
        emit(True, result, "")


def cmd_backup(args):
    main = backup_main(args)
    try:
        (cmd_backup_list if args.action == "list" else cmd_backup_restore)(main, args)
    except backups.BackupError as err:
        raise Problem(str(err)) from None


def cmd_worktree_remove(repo, args):
    branch = args.branch[len("refs/heads/"):] if args.branch.startswith("refs/heads/") else args.branch
    if branch in ("main", "master"):
        raise Problem(f"refusing to remove {branch}")
    git(repo.main, "worktree", "prune")
    entry = next((e for e in worktree_entries(repo.main, git_ok) if e.branch == branch), None)
    has_branch = ref_exists(repo, f"refs/heads/{branch}")
    if entry is None and not has_branch:
        raise Problem(f"no worktree and no local branch {branch}")
    done = []
    if entry is not None:
        path = os.path.realpath(entry.path)
        if path == repo.main:
            raise Problem(f"{branch} is checked out in the main checkout {repo.main}; switch it to main first")
        status = git_ok(path, "status", "--porcelain")
        changed = [line[3:] for line in status.splitlines() if line.strip()]
        if changed and not args.discard:
            more = f" and {len(changed) - DIRTY_SHOWN} more" if len(changed) > DIRTY_SHOWN else ""
            raise Problem(f"{path} has uncommitted changes: {', '.join(changed[:DIRTY_SHOWN])}{more}; "
                          "commit and push them, or pass --discard to throw them away")
        git_ok(repo.main, "worktree", "remove", *(["--force"] if args.discard else []), path)
        done.append(f"removed worktree {path}")
    if has_branch:
        git_ok(repo.main, "branch", "-D", branch)
        done.append(f"deleted branch {branch}")
    print("\n".join(done), flush=True)
    prune_after_remove(repo, branch)


def plist_path():
    return os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents", f"{LAUNCHD_LABEL}.plist")


def launchctl(args):
    """(exit code, first line of output) of a launchctl call (HARNESS_LAUNCHCTL when set); never raises."""
    exe = os.environ.get("HARNESS_LAUNCHCTL") or "launchctl"
    try:
        done = subprocess.run([exe] + args, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as err:
        return 1, str(getattr(err, "strerror", None) or err)
    return done.returncode, first_line(done.stderr) or first_line(done.stdout) or f"exit {done.returncode}"


def launchd_script():
    """The harness-work a LaunchAgent runs, through the link that outlives the dated releases (#838)."""
    tool = "bin/harness-work"
    return str(stable_plugin(os.path.dirname(os.path.dirname(script_path())), tool) / tool)


def install_launchd():
    """Write the LaunchAgent that runs `dispatch --all-projects --max 8` at minute 0 of every hour and load it.
    StartCalendarInterval, not StartInterval: launchd runs a calendar job missed while the Mac slept once on wake."""
    path = plist_path()
    script = launchd_script()
    job_path = ":".join(["/opt/homebrew/bin", "/usr/local/bin", os.path.join(os.path.expanduser("~"), ".local", "bin"),
                         "/usr/bin", "/bin"])
    python = shutil.which("python3", path=job_path) or sys.executable    # the python3 the job's own PATH finds
    log = harness_home("dispatch", "launchd.log")
    job = {"Label": LAUNCHD_LABEL,
           "ProgramArguments": [python, script, "dispatch", "--all-projects", "--max", str(ALL_PROJECTS_MAX)],
           "StartCalendarInterval": {"Minute": 0}, "EnvironmentVariables": {"PATH": job_path},
           "StandardOutPath": log, "StandardErrorPath": log, "RunAtLoad": False}
    try:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            plistlib.dump(job, fh)
    except OSError as err:
        raise Problem(f"cannot write {path}: {err.strerror or err}") from None
    domain = f"gui/{os.getuid()}"
    launchctl(["bootout", f"{domain}/{LAUNCHD_LABEL}"])      # an older copy; failing means none was loaded
    code, why = launchctl(["bootstrap", domain, path])
    if code == 0:
        print(f"harness-work: wrote {path} and loaded it (launchctl bootstrap {domain}); it dispatches every "
              f"opted-in project hourly at minute 0, log {log}")
        return
    code2, why2 = launchctl(["load", "-w", path])
    if code2 == 0:
        print(f"harness-work: wrote {path}; launchctl bootstrap failed ({why}), loaded it with launchctl load -w "
              f"instead; it dispatches every opted-in project hourly at minute 0, log {log}")
        return
    raise Problem(f"wrote {path} but could not load it: launchctl bootstrap: {why}; launchctl load -w: {why2}")


def uninstall_launchd():
    path = plist_path()
    code, why = launchctl(["bootout", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"])
    unloaded = "unloaded it (launchctl bootout)" if code == 0 else f"it was not loaded ({why})"
    try:
        os.remove(path)
        removed = f"removed {path}"
    except FileNotFoundError:
        removed = f"no {path} to remove"
    except OSError as err:
        raise Problem(f"{unloaded}; cannot remove {path}: {err.strerror or err}") from None
    print(f"harness-work: {unloaded}; {removed}")


def watchdog_plist_path():
    return os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents", f"{WATCHDOG_LAUNCHD_LABEL}.plist")


def install_watchdog_launchd():
    """Write the LaunchAgent that runs `harness-work watchdog --max 8` every 5 minutes and load it."""
    path = watchdog_plist_path()
    script = launchd_script()
    job_path = ":".join(["/opt/homebrew/bin", "/usr/local/bin", os.path.join(os.path.expanduser("~"), ".local", "bin"),
                         "/usr/bin", "/bin"])
    python = shutil.which("python3", path=job_path) or sys.executable
    log = harness_home("dispatch", "watchdog.log")
    job = {"Label": WATCHDOG_LAUNCHD_LABEL,
           "ProgramArguments": [python, script, "watchdog", "--max", str(ALL_PROJECTS_MAX)],
           "StartInterval": WATCHDOG_INTERVAL, "EnvironmentVariables": {"PATH": job_path},
           "StandardOutPath": log, "StandardErrorPath": log, "RunAtLoad": True}
    try:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            plistlib.dump(job, fh)
    except OSError as err:
        raise Problem(f"cannot write {path}: {err.strerror or err}") from None
    domain = f"gui/{os.getuid()}"
    launchctl(["bootout", f"{domain}/{WATCHDOG_LAUNCHD_LABEL}"])
    code, why = launchctl(["bootstrap", domain, path])
    if code == 0:
        print(f"harness-work: wrote {path} and loaded it (launchctl bootstrap {domain}); watchdog runs every "
              f"{WATCHDOG_INTERVAL // 60} min, log {log}")
        return
    code2, why2 = launchctl(["load", "-w", path])
    if code2 == 0:
        print(f"harness-work: wrote {path}; launchctl bootstrap failed ({why}), loaded it with launchctl load -w "
              f"instead; watchdog runs every {WATCHDOG_INTERVAL // 60} min, log {log}")
        return
    raise Problem(f"wrote {path} but could not load it: launchctl bootstrap: {why}; launchctl load -w: {why2}")


def uninstall_watchdog_launchd():
    path = watchdog_plist_path()
    code, why = launchctl(["bootout", f"gui/{os.getuid()}/{WATCHDOG_LAUNCHD_LABEL}"])
    unloaded = "unloaded it (launchctl bootout)" if code == 0 else f"it was not loaded ({why})"
    try:
        os.remove(path)
        removed = f"removed {path}"
    except FileNotFoundError:
        removed = f"no {path} to remove"
    except OSError as err:
        raise Problem(f"{unloaded}; cannot remove {path}: {err.strerror or err}") from None
    print(f"harness-work: {unloaded}; {removed}")
