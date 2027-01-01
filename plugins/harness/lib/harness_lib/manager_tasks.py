"""New tasks in the owner's own typed words (#917): `harness-manager add` stores one and `harness-manager start` starts
what waits, each as a background Claude chat in the main checkout of its project.

add() takes only words that stand in the newest message the owner typed in the chat that calls (owner_words.py), and
each stretch of them once for a project. start_waiting() gives the free places of this machine to the oldest tasks.
Claude is asked for its sessions before the dispatch lock is taken, a task is `starting` under the lock, and its chat is
started after it, so no other command waits for Claude. manager_state.py reads the files, work_dispatch.py counts the
chats that work among the workers. Contract: docs/contracts/bin-tools.md, harness-manager.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import time

from harness_lib.cli import Problem
from harness_lib.manager_chats import stored_tasks
from harness_lib.manager_state import folder_of, holds, save_task, settled, tasks
from harness_lib.owner_words import typed_messages, typed_part
from harness_lib.registry import find_project, load_registry
from harness_lib.repo import main_checkout
from harness_lib.reviews import shortened
from harness_lib.routing import code_route, load_routing
from harness_lib.settings import settings_env
from harness_lib.text import last_line, one_line, parse_iso
from harness_lib.work_core import (BG_ID_RE, LAUNCH_TIMEOUT, LOCKED_PRESSURE_SECONDS, child_env, dispatch_lock, iso,
                                   now)
from harness_lib.work_dispatch import (CALLER_ENV, _watchdog_repo as listed_repo, active_runs, capacity_hold,
                                       chat_state, inactive_runs, machine_capacity, memory_pressure, pressure_hold)
from harness_lib.work_runs import Agents, load_runs, session_transcript, start_bg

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
MARKS = ("HARNESS_ACTIVE_CLI", "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "HARNESS_SESSION_PROJECT")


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
    """`harness-manager add`: store a task and start what can start. What it prints."""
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
    started, why = start_waiting()
    mine = next(each for each in tasks() if each["id"] == task["id"])
    return "\n".join(line(each, why) for each in [*(each for each in started if each["id"] != mine["id"]), mine])


def start():
    """`harness-manager start`: start the stored tasks that can start. What it prints."""
    started, why = start_waiting()
    left = [task for task in tasks(tell=True) if task["state"] == "waiting" or task["id"] in why]
    return "\n".join(line(task, why) for task in [*started, *left]) or "no task waits"


def line(task, why):
    """What became of a task; `why` has the reasons of those without a chat, by id."""
    if task["state"] == "started":
        return f'{task["project"]}: chat {task["bg_id"]} is started for "{task["words"]}"'
    reason = why.get(task["id"]) or "another call has just tried to start it"
    return f'{task["project"]}: "{task["words"]}" is stored, no chat is started: {reason}'


# --------------------------------------------------------------- starting
def leave_caller():
    """Take out of this process's environment what the calling session has from its own project, and its marks."""
    project = (os.environ.get("HARNESS_SESSION_PROJECT", "").strip() or os.environ.get("CLAUDE_PROJECT_DIR", "").strip()
               or os.getcwd())
    own = {**settings_env(project), **settings_env(main_checkout(project) or project)}
    for name in (*CALLER_ENV, *MARKS, *own):
        os.environ.pop(name, None)


def start_waiting():
    """Start the waiting tasks, the oldest first, while places are free: (those started, {id: why one has no chat}). Each
    is tried once. Whatever stops it is the reason of all that still wait."""
    started, why = [], {}
    try:
        leave_caller()
        folders = {main_checkout(project.path): folder_of(project) for project in load_registry()}
        agents = Agents()           # before the runs are read, and Claude is asked after both
        inactive = inactive_runs(load_runs(strict=True), agents)
        ended = {task["id"] for task in agents.tasks
                 if task["state"] == "started" and chat_state(task, agents) == "ended"}
        while True:
            task = admit(folders, inactive, ended, why)
            if task is None:
                break
            reason = launch_chat(task)
            if reason:
                why[task["id"]] = reason
            else:
                started.append(task)
    except (Problem, OSError) as err:
        for task in tasks():
            if task["state"] == "waiting":
                why.setdefault(task["id"], str(err))
    return started, why


def admit(folders, inactive, ended, why):
    """Give a free place to the oldest task that waits: it is `starting` from here on. None when none can start; `why`
    then has the reason of each. `folders`: {main checkout: registered folder}; `ended`: the tasks whose chat has ended
    by Claude's list, which is written down for the time when Claude does not answer."""
    with dispatch_lock():
        on_hold, full = holds(), None
        for stored in stored_tasks():
            task = settled(stored)
            if task["state"] == "started" and task["id"] in ended:
                task = {**task, "state": "ended"}
            if task is not stored:
                save_task(task)
            if task["state"] != "waiting" or task["id"] in why:
                continue
            if task["path"] not in folders or folders[task["path"]] in on_hold:
                why[task["id"]] = ("its project is on hold" if task["path"] in folders else
                                   "its project is not registered, or its folder cannot be read")
                continue
            if full is None:
                active = active_runs(load_runs(strict=True), inactive)
                full = (capacity_hold({"machine": machine_capacity(active)})
                        or pressure_hold(memory_pressure(LOCKED_PRESSURE_SECONDS)))
            if full:
                why[task["id"]] = full
                continue
            task.update(state="starting", started_at=iso(now()))
            save_task(task)
            return task
    return None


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
