"""New tasks in the owner's own typed words (#917): `harness-manager add` stores one and `harness-manager start` starts
what waits, each as a background Claude chat in the main checkout of its project, and with it the tickets that wait for
a start (#942), which manager_plans.py approved. While the queue is on, both make a pass of it instead
(manager_queue.py, #944).

add() takes only words that stand in the newest message the owner typed in the chat that calls (owner_words.py), and
each stretch of them once for a project. start_waiting() gives the free places of this machine to the oldest tasks and
tickets. Claude is asked for its sessions before the dispatch lock is taken, a task is `starting` under the lock, and
its chat is started after it, so no other command waits for Claude. A ticket is started by `harness-work dispatch`,
which looks for a place again. manager_state.py reads the files, work_dispatch.py counts the chats that work among the
workers. Contract: docs/contracts/bin-tools.md, harness-manager.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time

from harness_lib.cli import Problem
from harness_lib.issues import Issues, Rest
from harness_lib.manager_chats import stored_queue, stored_tasks
from harness_lib.manager_state import folder_of, holds, save_task, set_start, settled, starts, tasks
from harness_lib.owner_words import typed_messages, typed_part
from harness_lib.registry import find_project, load_registry
from harness_lib.repo import main_checkout
from harness_lib.reviews import shortened
from harness_lib.routing import code_route, load_routing
from harness_lib.settings import settings_env
from harness_lib.text import last_line, one_line, parse_iso
from harness_lib.work_core import (BG_ID_RE, HERE, LAUNCH_TIMEOUT, LOCKED_PRESSURE_SECONDS, child_env, dispatch_lock,
                                   iso, now)
from harness_lib.work_dispatch import (CALLER_ENV, _watchdog_repo as listed_repo, active_runs, capacity_hold,
                                       chat_state, inactive_runs, machine_capacity, memory_pressure, pressure_hold)
from harness_lib.work_runs import (Agents, held_tickets, load_runs, of_repo, run_live, session_transcript, start_bg,
                                   stopped_why, sweep)

PROMPTS = {
    "code": "/harness:plan --no-interview ",
    "task": "The owner typed the task below to his manager chat, which started you to do it. Do all of it that can be "
            "undone, without asking. Stop only for the three kinds of action that he wants to be asked about first: "
            "deleting backups or history, money or messages to other people, and credentials and secrets. End with the "
            "result and no suggestion of a next step, or with one question.\n\nThe task: ",
}
NEGATIONS = {"not", "cannot", "dont", "never", "no", "without"}     # and every word that ends in n't
WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)*")
# What may stand between the words and the next space or cut paste (owner_words.CUT): no letter and no digit.
EDGE = r"[^\w\s\0]*"
UNDATED = dt.datetime.max.replace(tzinfo=dt.timezone.utc)   # a message of unknown age can be the newest
NAME = 80                           # characters of a chat's name
# The marks of the calling session, which would make the chat count as that tool's or that project's.
MARKS = ("HARNESS_ACTIVE_CLI", "CODEX_THREAD_ID", "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID",
         "HARNESS_SESSION_PROJECT")
# The settings of a project (docs/contracts/settings.md) that CALLER_ENV does not have.
PROJECT_SETTINGS = tuple(f"HARNESS_{name}" for name in (
    "TEST_MAP", "TEST_PATTERNS", "SOURCE_EXEMPT", "GOLDEN_DOCS", "ALLOW_MAIN", "TEST_TIMEOUT", "TEST_JOBS",
    "SMOKE_TIMEOUT", "GPT", "GPT_OMIT_PRIVATE", "GPT_ATTACH_ROOTS", "PLAN_COUNCIL", "SENSITIVE_PATHS", "READONLY_ALLOW",
    "BACKUP", "BACKUP_CAP_MB", "CODE_TIER", "CODE_EFFORT", "REVIEW_TIER", "WAVE_REVIEW", "DRIVER_ORDER", "BUILD_DRIVER",
    "REVIEW_DRIVER", "GEMINI_DATA", "AUTODISPATCH", "DISPATCH_MCP"))


# --------------------------------------------------------------- the owner's words
def typed_here():
    """What the owner typed in the chat that calls, which must be one that he has open in a terminal: [(the message's
    id, its typed part with single spaces)], the newest last."""
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
    if not session or os.environ.get("CLAUDE_JOB_DIR") or os.environ.get("CLAUDE_CODE_ENTRYPOINT") != "cli":
        raise Problem("add works only in the manager chat itself (harness-manager open), not in a background session, a "
                      "headless run or outside a session")
    path = session_transcript(session)
    try:
        found = list(typed_messages(path)) if path else []
    except OSError as err:
        raise Problem(f"cannot read the transcript of this chat: {err.strerror or err}") from None
    if not found:
        raise Problem("the transcript of this chat has no message that the owner typed")
    found.sort(key=lambda message: parse_iso(message["at"]) or UNDATED)
    return [(message["id"] or message["at"], one_line(typed_part(message["text"]))) for message in found]


def places(words, typed):
    """[(start, end)] of each place where `words` stand in the text `typed` as whole words. A word goes on to the next
    space, so `don't`, `old.csv` and `re-add` are one word each."""
    found = re.finditer(rf"(?:^|(?<=[\s\0]))(?={EDGE}({re.escape(words)}){EDGE}(?:[\s\0]|$))", typed)
    return [match.span(1) for match in found]


def negated(typed, start):
    """Whether the word before `start` turns the words there into their opposite, also across punctuation."""
    before = WORD.findall(typed[:start].replace("\u2019", "'").casefold())[-1:]
    return bool(before) and (before[0] in NEGATIONS or before[0].endswith("n't"))


def check(words, messages):
    """Problem unless `words` are an instruction in the newest message: in it, and nowhere in it after a negation."""
    if not words:
        raise Problem("--words is empty; nothing is stored")
    *older, typed = [text for _, text in messages]
    found = places(words, typed)
    if not found and any(places(words, text) for text in older):
        raise Problem("these words are in an older message of this chat, not in the newest; ask the owner to type them "
                      "again")
    if not found:
        raise Problem("these words are not in the newest message that the owner typed, word for word; nothing is stored")
    if any(negated(typed, start) for start, _ in found):
        raise Problem("a word such as `not` or `no` stands directly before these words in the newest message; nothing "
                      "is stored")


def taken(words, message, path):
    """The stored task that has a part of `words` from the same message for the same project already, else None."""
    key, typed = message
    mine = places(words, typed)
    return next((task for task in tasks() if task.get("message") == key and task["path"] == path
                 and any(a < d and c < b for a, b in mine for c, d in places(task["words"], typed))), None)


# --------------------------------------------------------------- the commands
def add(name, kind, words):
    """`harness-manager add`: store a task and start what can start, in the owner's order while the queue is on (#944).
    What it prints."""
    words, messages = one_line(words), typed_here()
    project = find_project(load_registry(), name)
    if folder_of(project) in holds():
        raise Problem(f"{project.name} is on hold; nothing is stored")
    repo = listed_repo(project.path)
    if repo is None:
        raise Problem(f"{project.name} has no folder, git repository or origin, so the list leaves it out; nothing is "
                      "stored")
    check(words, messages)
    with dispatch_lock():
        held = taken(words, messages[-1], repo.main)
        if held is None:
            task = {"id": str(time.time_ns()), "project": project.name, "path": repo.main, "kind": kind, "words": words,
                    "message": messages[-1][0], "at": iso(now()), "state": "waiting", "bg_id": None, "plan": None,
                    "result": None}
            save_task(task)
    if held:
        return f'{project.name}: nothing started, the task "{held["words"]}" has these words of the message already'
    queue_on = stored_queue()["on"]
    if queue_on:        # imported here, since this module imports that one
        from harness_lib import manager_queue
        report = manager_queue.start_pass()
    else:
        started, why = start_waiting()
    mine = next(each for each in tasks() if each["id"] == task["id"])
    if queue_on:
        why = {row["line"]: row["why"] for row in report["not_started"]}.get(f"task:{mine['id']}") or report["why"]
        if mine["state"] == "waiting":
            return f'{mine["project"]}: "{mine["words"]}" waits under Next' + (f": {why}" if why else "")
        return line(mine, {mine["id"]: why})
    return "\n".join(line(each, why) for each in [*(each for each in started if each["id"] != mine["id"]), mine])


def start():
    """`harness-manager start`: start the stored tasks and the tickets (#942) that can start, or while the queue is on
    make a pass of it (#944). What it prints."""
    if stored_queue()["on"]:
        from harness_lib import manager_queue
        report = manager_queue.start_pass()
        stored = {f"task:{task['id']}": task for task in tasks()}
        why = {row["line"].removeprefix("task:"): row["why"] for row in report["not_started"]}
        names = [*report["started"], *(row["line"] for row in report["not_started"])]
        said = [line(stored.get(name) or {"id": name, "ticket": name}, why) for name in names]
        said += [f"nothing more is started: {report['why']}"] if report["why"] else []
        return "\n".join(said) or "nothing waits for a start"
    tickets = starts(tell=True)
    started, why = start_waiting()
    left = [task for task in tasks(tell=True) if task["state"] == "waiting" or task["id"] in why]
    left += [ticket for ticket in tickets if ticket["id"] in why]
    return "\n".join(line(each, why) for each in [*started, *left]) or "nothing waits for a start"


def line(task, why):
    """What became of a task or a ticket; `why` has the reasons of those that are not started, by id."""
    if "ticket" in task:
        return f'{task["id"]} is ' + (f'not started: {why[task["id"]]}' if task["id"] in why else "started")
    if task["state"] == "started":
        return f'{task["project"]}: chat {task["bg_id"]} is started for "{task["words"]}"'
    reason = why.get(task["id"]) or "another call has just tried to start it"
    return f'{task["project"]}: "{task["words"]}" is stored, no chat is started: {reason}'


# --------------------------------------------------------------- starting
def leave_caller(of_any_project=False):
    """Take out of this process's environment what the calling session has from its own project, and its marks. For a
    pass of the queue also every other setting `of_any_project`, wherever the session has it from (#944)."""
    project = (os.environ.get("HARNESS_SESSION_PROJECT", "").strip() or os.environ.get("CLAUDE_PROJECT_DIR", "").strip()
               or os.getcwd())
    own = {**settings_env(project), **settings_env(main_checkout(project) or project)}
    for name in (*CALLER_ENV, *MARKS, *own, *(PROJECT_SETTINGS if of_any_project else ())):
        os.environ.pop(name, None)


def start_waiting():
    """Start the waiting tasks and tickets, the oldest first, while places are free: (those started, {id: why one is
    not}). Each is tried once. Whatever stops it is the reason of all that still wait."""
    started, why = [], {}
    try:
        leave_caller()
        projects = load_registry()
        mains = {main_checkout(project.path): project for project in projects}

        def project_of(each):
            """The registered project of a task, or of a ticket, which has only its name."""
            if "ticket" in each:
                return find_project(projects, each["project"])
            if each["path"] not in mains:
                raise Problem("its project is not registered, or its folder cannot be read")
            return mains[each["path"]]
        agents = Agents()           # before the runs are read, and Claude is asked after both
        inactive = inactive_runs(load_runs(strict=True), agents)
        ended = ended_chats(agents)
        while True:
            task = admit(project_of, inactive, ended, why)
            if task is None:
                break
            reason = launch_ticket(task, project_of(task)) if "ticket" in task else launch_chat(task)
            if reason:
                why[task["id"]] = reason
            else:
                started.append(task)
    except (Problem, OSError) as err:
        for task in [*tasks(), *starts()]:
            if task.get("state", "waiting") == "waiting":
                why.setdefault(task["id"], str(err))
    return started, why


def ended_chats(agents):
    """The ids of the started tasks whose chat has ended by Claude's list."""
    return {task["id"] for task in agents.tasks if task["state"] == "started" and chat_state(task, agents) == "ended"}


def start_task(task_id, project, agents, inactive):
    """Start one waiting task of the registered `project`, for the pass of the queue (#940): None, or why it is not
    started."""
    why = {}
    task = admit(lambda _: project, inactive, ended_chats(agents), why, only=task_id)
    return launch_chat(task) if task else why.get(task_id, "it does not wait any more")


def admit(project_of, inactive, ended, why, only=None):
    """The oldest task or ticket, or the task `only`, that waits and may have a free place. The task is `starting` from here on; the dispatch
    of a ticket takes the place itself. None when none can start; `why` then has the reason of each. `ended`: the tasks
    whose chat has ended by Claude's list, which is written down for the time when Claude does not answer."""
    with dispatch_lock():
        on_hold, full = holds(), None
        for stored in sorted([*stored_tasks(), *starts()], key=lambda each: parse_iso(each["at"])):
            task = stored if "ticket" in stored else settled(stored)
            if task.get("state") == "started" and task["id"] in ended:
                task = {**task, "state": "ended"}
            if task is not stored:
                save_task(task)
            if task.get("state", "waiting") != "waiting" or task["id"] in why or only not in (None, task["id"]):
                continue
            try:
                reason = "its project is on hold" if folder_of(project_of(task)) in on_hold else None
            except Problem as err:
                reason = str(err)
            if reason:
                why[task["id"]] = reason
                continue
            if full is None:
                active = active_runs(load_runs(strict=True), inactive)
                full = (capacity_hold({"machine": machine_capacity(active)})
                        or pressure_hold(memory_pressure(LOCKED_PRESSURE_SECONDS)))
            if full:
                why[task["id"]] = full
                continue
            if "ticket" not in task:
                task.update(state="starting", started_at=iso(now()))
                save_task(task)
            return task
    return None


def launch_ticket(entry, project):
    """Start a ticket of `project` that waits (#942), with `harness-work dispatch --only N` there: None, or why it is
    not started. It leaves starts.json once it is started, or is no approved ticket any more."""
    n = entry["ticket"]
    try:
        repo = listed_repo(project.path)
        if repo is None:
            return "its project has no folder, git repository or origin"
        issue = Issues(Rest(repo.main)).view(n, "labels,state")
        if issue is None:
            return "GitHub does not show it"
        status = [label["name"] for label in issue["labels"] if label["name"].startswith("status:")]
        if issue["state"] != "OPEN" or status != ["status:ready"]:
            set_start(entry["id"])
            return (f"it is {' and '.join(status) or 'without a status'}" if issue["state"] == "OPEN" else
                    "it is closed") + ", so it does not wait any longer"
        # `--only` would take back the owner's stop. A run that he ended with `claude stop` has it once it is swept.
        runs = [record for record in load_runs(n, strict=True) if record.get("ticket") == n and of_repo(record, repo)]
        agents = Agents()
        sweep([record for record in runs if not run_live(record, agents)], agents, True)
        if n in held_tickets(runs):
            return stopped_why(n)
        done = subprocess.run([sys.executable, os.path.join(HERE, "harness-work"), "dispatch", "--only", str(n),
                               "--json"], cwd=repo.main, env=child_env(), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace")
    except (Problem, OSError) as err:
        return str(err)
    try:
        found = json.loads(done.stdout)
    except ValueError:      # it stopped before it had a result
        found = {"launched": [], "skipped": [], "failed": []}
    if any(record["ticket"] == n for record in found["launched"]):
        set_start(entry["id"])
        return None
    return next((row.get("why") or row.get("error") for row in [*found["failed"], *found["skipped"]]
                 if row["number"] == n), last_line(done.stderr) or f"harness-work dispatch: exit {done.returncode}")


def launch_chat(task):
    """Start the chat of a task that is `starting`; why it has none, or None. When Claude refuses, the task waits again.
    When nobody knows whether a chat was started, the task stays `starting`, so that it is not started twice."""
    try:
        route = code_route("task", None, None, load_routing(task["path"]))
        done = start_bg(shortened(f"{task['project']}: {task['words']}", NAME), PROMPTS[task["kind"]] + task["words"],
                        task["path"], child_env(), route["tier"], route["effort"])
    except subprocess.SubprocessError:
        return f"Claude has not confirmed one in {LAUNCH_TIMEOUT} s, so it is not tried again"
    except OSError as err:
        reason = str(err)
    else:
        found = BG_ID_RE.search(done.stdout + "\n" + done.stderr)
        if found:
            task.update(state="started", bg_id=found[1])
            save_task(task)
            return None
        reason = last_line(done.stderr) or last_line(done.stdout) or f"exit {done.returncode}"
        if done.returncode == 0:
            return f"Claude has not confirmed one, so it is not tried again: {reason}"
    if settled(task) is task:           # else its time is over, and it does not start again by itself
        del task["started_at"]
        save_task({**task, "state": "waiting"})
    return f"Claude cannot start: {reason}"
