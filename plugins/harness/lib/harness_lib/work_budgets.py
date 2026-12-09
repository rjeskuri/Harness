"""Budget holds, rate-limit accounting, and `harness-work budget` commands (#787)."""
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

def budgets_path():
    return harness_home("budgets.json")


def load_budgets():
    data = read_json(budgets_path())
    data = data if isinstance(data, dict) else {}
    for name in BUDGETS:
        if not isinstance(data.get(name), dict):
            data[name] = {"exhausted_until": None, "reason": ""}
    return data


def exhausted_until(entry, at=None):
    """The time a budget is exhausted until, when that is still ahead; else None."""
    until = parse_iso(entry.get("exhausted_until")) if isinstance(entry, dict) else None
    return until if until is not None and until > (at or now()) else None


def budget_held(name, entry):
    """Is budget `name` exhausted now: a hold whose time is still ahead, or on an OPEN_HOLDS budget an open hold
    ({"exhausted": true, "exhausted_until": null}: the provider named no reset), which lasts until `budget reset`."""
    if exhausted_until(entry) is not None:
        return True
    return (name in OPEN_HOLDS and isinstance(entry, dict) and entry.get("exhausted") is True
            and entry.get("exhausted_until") is None)


@contextmanager
def budget_lock():
    # The JSON inode is replaced on every write. Serialize on a stable sibling.
    path = Path(budgets_path())
    with ExitStack() as stack:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock = stack.enter_context(path.with_suffix(".lock").open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError as err:
            raise Problem(f"cannot write {path}: {err.strerror or err}") from None
        yield


def set_budget(name, until, reason):
    with budget_lock():
        budgets = load_budgets()
        budgets[name] = {"exhausted_until": iso(until) if until else None, "reason": one_line(reason)}
        write_json(budgets_path(), budgets)
        return budgets


def exhaust(name, reason, hours):
    return set_budget(name, now() + dt.timedelta(hours=hours), reason)


def extend_budget(budgets, name, until, reason):
    """Under budget_lock, keep the longest live hold and its reason."""
    current = exhausted_until(budgets[name])
    if until <= now() or (current and current >= until):
        return False
    budgets[name] = {"exhausted_until": iso(until), "reason": reason}
    write_json(budgets_path(), budgets)
    return True


def codex_hold():
    until = exhausted_until(load_budgets()["codex"])
    if until:
        raise Problem(f"the codex budget is exhausted until {iso(until)}; "
                      "nothing started. Use `harness-work budget reset codex` after the limit resets")


def gemini_hold():
    hold = provider_hold("gemini")
    if hold["exhausted"]:
        raise Problem(f"{providers.hold_text(hold)}; nothing started")


def hold_open(name, reason):
    """Under budget_lock, an open hold on the OPEN_HOLDS budget `name` (its reset unknown, so it outlasts any timed
    hold), unless one is already open."""
    budgets = load_budgets()
    entry = budgets[name]
    if entry.get("exhausted") is True and entry.get("exhausted_until") is None:
        return False
    budgets[name] = {"exhausted_until": None, "exhausted": True, "reason": reason}
    write_json(budgets_path(), budgets)
    return True


def mark_role_budget(record):
    # Finalized role records are immutable except for this acknowledgement. A
    # repeated wait after an explicit budget reset must not replay the same refusal.
    with budget_lock():
        if not record.get("budget_marked"):
            ticket = record.get("ticket")
            context = f"#{ticket}" if ticket is not None else "project"
            if record.get("driver") == "gemini":
                # A Gemini limit holds Gemini alone, and names no reset: none is invented (#651).
                hold_open("gemini", f"Gemini usage limit ({context} {record['role']})")
            else:
                until = parse_iso(record.get("codex_reset"))
                if until is None:  # Includes role records finalized before this field existed.
                    at = parse_iso(record["ended_at"])
                    reset = codex.read_events(record["log"])["reset"] if os.path.isfile(record["log"]) else None
                    until = codex.usage_reset(reset, at)
                extend_budget(load_budgets(), "codex", until, f"Codex usage limit ({context} {record['role']})")
            return {"budget_marked": True}


def mark_codex_limit(record, reset):
    """The sweep's usage-limit close of a dispatched Codex run (#567): the codex budget exhausted until the reset its
    refusal names, else five hours after the run ended (codex.usage_reset); a later exhaustion is kept."""
    n = record.get("ticket")
    until = codex.usage_reset(reset, parse_iso(record["ended_at"]))
    with budget_lock():
        changed = extend_budget(load_budgets(), "codex", until, f"Codex usage limit (#{n} dispatch)")
    record["usage_limit"] = {"at": record.get("ended_at"), "until": iso(until)}
    if changed:
        warn(f"#{n}: its Codex run hit the usage limit; the codex budget is exhausted until {iso(until)}")


def budget_line(name, entry):
    until = exhausted_until(entry)
    if not budget_held(name, entry):
        return f"{name}: available"
    reason = one_line(entry.get("reason") or "")
    state = f"exhausted until {iso(until)}" if until else "exhausted, reset time unknown"
    return f"{name}: {state}" + (f" ({reason})" if reason else "")


def provider_hold(provider):
    """The hold of the budget behind `provider` (providers.BUDGETS), as provider-status reports it."""
    name = providers.BUDGETS[provider]
    entry = load_budgets()[name]
    held = budget_held(name, entry)
    until = exhausted_until(entry)
    return {"budget": name, "exhausted": held, "exhausted_until": iso(until) if until else None,
            "reason": one_line(entry.get("reason") or "") if held else ""}


def subscription_hold():
    """A Problem while the subscription budget is exhausted (#164): bg dispatch starts and launches nothing until the
    reset, a dry run included."""
    entry = load_budgets()["subscription"]
    until = exhausted_until(entry)
    if until is not None:
        reason = one_line(entry.get("reason") or "")
        raise Problem(f"the subscription budget is exhausted until {iso(until)}" + (f" ({reason})" if reason else "")
                      + "; nothing started. bg dispatch waits for that time, or `harness-work budget reset "
                        "subscription` once the limit has reset")


def usage_limit_hold(records):
    """The subscription budget's live until when a verified usage-limit refusal set it (#574): the `usage_limit.until`
    note_usage_limit kept on one of `records`, open or ended. None without a hold, or for a hold set by hand (`budget
    exhaust subscription`), by an older refusal or by anything else; the budget's reason never counts."""
    until = exhausted_until(load_budgets()["subscription"])
    if until is not None:
        for record in records:
            mark = record.get("usage_limit")
            if isinstance(mark, dict) and parse_iso(mark.get("until")) == until:
                return until
    return None


def driver_usage_limit_hold(driver, records):
    """Live hold label when a verified usage-limit refusal holds `driver`'s budget (#756), else None.
    Manual holds (`budget exhaust`) never trigger automatic spillover."""
    if driver == "claude":
        until = usage_limit_hold(records)
        return f"exhausted until {iso(until)}" if until is not None else None
    if driver == "codex":
        until = exhausted_until(load_budgets()["codex"])
        if until is not None:
            for record in records:
                if record.get("driver") != "codex":
                    continue
                mark = record.get("usage_limit")
                if isinstance(mark, dict) and parse_iso(mark.get("until")) == until:
                    return f"exhausted until {iso(until)}"
                if record.get("outcome") == "usage-limit":
                    ended = parse_iso(record.get("ended_at"))
                    if ended is not None and ended <= until:
                        return f"exhausted until {iso(until)}"
        return None
    if driver == "gemini":
        hold = provider_hold("gemini")
        if hold["exhausted"]:
            for record in records:
                if record.get("driver") == "gemini" and (
                    record.get("outcome") == "usage-limit" or isinstance(record.get("usage_limit"), dict)
                ):
                    return f"exhausted until {hold['exhausted_until']}" if hold["exhausted_until"] else "exhausted"
        return None
    return None


def ranked(groups, keys):
    """The rows of `groups` by calls descending, then by group key, each with only `keys`."""
    return [{k: row[k] for k in keys} for _, row in sorted(groups.items(), key=lambda kv: (-kv[1]["calls"], kv[0]))]


def rate_limit():
    """GitHub's own count of this hour's graphql points, from one `gh api -i graphql` reading rateLimit, not logged
    (a line stamped by the real clock would prune a log read under a pinned HARNESS_NOW, and one stamped by the
    pinned clock would count in the next report): {"used", "limit", "remaining", "reset" (an aware datetime),
    "rate_limit_used" (the body's data.rateLimit.used, None without it)}; None when the call fails or its answer
    lacks a header."""
    try:
        done = ghlib.gh_run(["api", "-i", "graphql", "-f", RATE_LIMIT_QUERY], None, timeout=GH_TIMEOUT, log=False)
    except Problem:
        return None
    if done.returncode != 0:
        return None
    head, _, body = done.stdout.replace("\r\n", "\n").partition("\n\n")
    headers = {}
    for raw in head.split("\n")[1:]:
        name, sep, value = raw.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    try:
        figures = {key: int(headers["x-ratelimit-" + key]) for key in ("used", "limit", "remaining", "reset")}
    except (KeyError, ValueError):
        return None
    try:
        figures["reset"] = dt.datetime.fromtimestamp(figures["reset"], dt.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    try:
        used = json.loads(body)["data"]["rateLimit"]["used"]
    except (ValueError, KeyError, TypeError):
        used = None
    figures["rate_limit_used"] = used if isinstance(used, int) and not isinstance(used, bool) else None
    return figures


def cmd_budget_calls(args):
    """The gh call log of the last --hours hours (ghlimit.read_calls, up to now): totals, by tool, command, ticket
    and hour, and the busiest minute; then one gh call for GitHub's own count of the graphql hour (rate_limit),
    beside the logged graphql calls of that hour (github, null when the call fails). The log is read before the
    call and the call is not logged, so the report's own call counts in none of its figures."""
    try:
        hours = float(args.hours)
    except ValueError:
        hours = float("nan")
    until = now().replace(microsecond=0)
    try:
        if not 0 < hours < float("inf"):
            raise OverflowError
        since = until - dt.timedelta(hours=hours)
    except OverflowError:
        raise Problem(f"--hours must be a number more than 0, not {args.hours!r}") from None
    read_from = min(since, until - dt.timedelta(hours=1))   # GitHub's graphql window ends within the hour
    read = ghlimit.read_calls(read_from)
    lines = [line for line in read if parse_iso(line["at"]) >= since]
    github = rate_limit()
    if github is not None:
        window_start = github["reset"] - dt.timedelta(hours=1)
        if window_start < read_from:   # a reset more than an hour ahead: the part of its window not read yet
            read += [line for line in ghlimit.read_calls(window_start) if parse_iso(line["at"]) < read_from]
        in_window = [line for line in read if line.get("kind") == "graphql" and parse_iso(line["at"]) >= window_start]
        logged = len(in_window)
        logged_points = sum(ghlimit.call_points(line) for line in in_window)
        github = {"used": github["used"], "limit": github["limit"], "remaining": github["remaining"],
                  "reset": iso(github["reset"]), "window_start": iso(window_start),
                  "rate_limit_used": github["rate_limit_used"], "logged_graphql": logged,
                  "gap": github["used"] - logged, "logged_points": logged_points,
                  "gap_points": github["used"] - logged_points}
    totals = {"graphql": 0, "rest": 0, "points": 0, "refused": 0, "failed": 0}
    waited_ms = 0
    tools, commands, tickets, by_hour, minutes = {}, {}, {}, {}, {}
    for line in lines:
        at = parse_iso(line["at"]).astimezone(dt.timezone.utc)
        kind = line.get("kind")
        refused = line.get("refused") is True
        if kind in ("graphql", "rest"):
            totals[kind] += 1
        points = ghlimit.call_points(line)
        totals["points"] += points
        totals["refused"] += refused
        totals["failed"] += line.get("exit") != 0 and not refused
        waited = line.get("waited_ms")
        if isinstance(waited, (int, float)) and not isinstance(waited, bool) and abs(waited) < float("inf"):
            waited_ms += waited
        tool = str(line.get("tool") or "")
        count(tools, tool, {"tool": tool}, kind, points)["refused"] += refused
        cmd = str(line.get("cmd") or "")
        count(commands, (cmd, str(kind)), {"cmd": cmd, "kind": kind}, kind, points)
        ticket = line.get("ticket")
        if isinstance(ticket, int) and not isinstance(ticket, bool):
            repo = str(line.get("repo") or "")
            count(tickets, (repo, ticket), {"repo": repo, "ticket": ticket}, kind)
        hour = at.strftime("%Y-%m-%dT%H:00:00Z")
        count(by_hour, hour, {"hour": hour}, kind)
        minute = at.strftime("%Y-%m-%dT%H:%M:00Z")
        minutes[minute] = minutes.get(minute, 0) + 1
    peak = min(minutes.items(), key=lambda kv: (-kv[1], kv[0])) if minutes else None
    data = {"since": iso(since), "until": iso(until), "hours": hours, "total": len(lines),
            "graphql": totals["graphql"], "rest": totals["rest"], "points": totals["points"],
            "refused": totals["refused"],
            "failed": totals["failed"], "waited_seconds": waited_ms / 1000,
            "peak_minute": {"minute": peak[0], "calls": peak[1]} if peak else None,
            "by_tool": ranked(tools, ("tool", "calls", "graphql", "rest", "refused", "points")),
            "by_command": ranked(commands, ("cmd", "kind", "calls", "points")),
            "by_ticket": ranked(tickets, ("repo", "ticket", "calls", "graphql")),
            "by_hour": [{k: row[k] for k in ("hour", "calls", "graphql", "rest")}
                        for _, row in sorted(by_hour.items())]}
    data["github"] = github
    if wants_json(args):
        emit(True, data, "")
        return
    window = str(int(hours)) if hours.is_integer() else repr(hours)   # 24, 0.5, 1234567: never 1.23457e+06
    github_line = ""
    if github is not None:
        body = github["rate_limit_used"] if github["rate_limit_used"] is not None else "n/a"
        github_line = (f"\nGitHub graphql since {github['window_start'][11:16]}Z (resets {github['reset'][11:16]}Z): "
                       f"{github['used']} of {github['limit']} counted (rateLimit.used {body}), "
                       f"{github['logged_graphql']} logged, gap {github['gap']}; "
                       f"points: {github['used']} counted, {github['logged_points']} logged, "
                       f"gap {github['gap_points']}")
    if not lines:
        print(f"No gh calls logged in the last {window} h.{github_line}")
        return
    parts = [f"gh calls in the last {window} h: {data['total']} (graphql {data['graphql']}, rest {data['rest']}), "
             f"{data['refused']} refused, {data['failed']} failed, {int(data['waited_seconds'])} s waiting; "
             f"peak {peak[1]} in one minute ({peak[0][:16]}Z){github_line}",
             table([("TOOL", "CALLS", "GRAPHQL", "REST", "REFUSED", "POINTS")]
                   + [(r["tool"], str(r["calls"]), str(r["graphql"]), str(r["rest"]), str(r["refused"]),
                       str(r["points"])) for r in data["by_tool"]]),
             table([("COMMAND", "KIND", "CALLS", "POINTS")]
                   + [(r["cmd"], str(r["kind"]), str(r["calls"]), str(r["points"]))
                      for r in data["by_command"][:CALLS_TOP]])]
    if data["by_ticket"]:
        parts.append(table([("TICKET", "CALLS", "GRAPHQL")]
                           + [(f"{r['repo']} #{r['ticket']}", str(r["calls"]), str(r["graphql"]))
                              for r in data["by_ticket"]]))
    print("\n\n".join(parts))


def gh_cache_refusals():
    """The files under gh's cache dir ($XDG_CACHE_HOME/gh, else ~/.cache/gh) whose reply is a cached RATE_LIMIT
    refusal, sorted; gh replays such an entry for up to 24 h after the quota has reset."""
    root = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache"), "gh")
    found = []
    for folder, _, names in os.walk(root):
        for name in names:
            path = os.path.join(folder, name)
            try:
                if os.path.isfile(path) and not os.path.islink(path):
                    with open(path, "rb") as fh:
                        if GH_REFUSAL.search(fh.read(1 << 20)):
                            found.append(path)
            except OSError:
                continue
    return sorted(found)


def cmd_budget_clear_gh_cache(args):
    cleared = []
    for path in gh_cache_refusals():
        try:
            os.remove(path)
            cleared.append(path)
        except OSError as err:
            warn(f"could not remove {path}: {err.strerror or err}")
    emit(wants_json(args), {"cleared": cleared}, "\n".join(f"cleared {path}" for path in cleared))


def cmd_budget(args):
    if args.action == "calls":
        cmd_budget_calls(args)
        return
    if args.action == "clear-gh-cache":
        cmd_budget_clear_gh_cache(args)
        return
    action = args.action or "status"
    if action == "exhaust":
        if not args.hours > 0:
            raise Problem("--hours must be more than 0")
        if not args.reason.strip():
            raise Problem("--reason is empty")
        budgets = exhaust(args.name, args.reason, args.hours)
        names = [args.name]
    elif action == "reset":
        budgets = set_budget(args.name, None, "")
        names = [args.name]
    else:
        budgets = load_budgets()
        names = list(BUDGETS) + sorted(k for k in budgets if k not in BUDGETS and isinstance(budgets[k], dict))
    data = {name: {"exhausted_until": budgets[name].get("exhausted_until"),
                   "reason": budgets[name].get("reason") or "",
                   "exhausted": budget_held(name, budgets[name])} for name in names}
    lines = [budget_line(name, budgets[name]) for name in names]
    if action == "status":
        cached = gh_cache_refusals()
        if cached:
            data["gh_cache"] = cached
            lines += [f"gh cache: cached rate-limit refusal {path} (gh replays it for up to 24 h; "
                      "`harness-work budget clear-gh-cache` removes it)" for path in cached]
    emit(wants_json(args), data, "\n".join(lines))
