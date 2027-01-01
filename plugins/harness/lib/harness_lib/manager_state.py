"""What harness-manager keeps in ~/.claude/harness/manager/ (#924): the number of each item, the projects on hold, and the
last readings of GitHub and of the subscriptions (#915), and the owner's stored tasks (#917). Every write replaces the
file in one step and is made under the lock file numbers.lock; the tasks are manager_tasks.py's to write.

numbers.json, {"items": [{"number", "project", "item", "given_at", "gone_at"}]}: `project` is the folder's real path
and `item` the id without the project's name, so a renamed project keeps its numbers. `gone_at` is null while the item
is there, then the time of the first call that did not find it; the entry stays for KEEP after that, so that no other
item gets the number. highest.json, {"highest"}: the highest number ever given. It is written before numbers.json, so
that it tells which numbers may be taken when that file is damaged. holds.json, {"projects": [<real path>]}.
github.json is written by manager.py (read_github) and usage.json by manager_usage.py. Both can be read again, so a
damaged one counts as missing. tasks/<id>.json is one task; its fields are in docs/design.md (State). starts.json has
the tickets that wait for a start (#942), [{"ticket": "alpha#51", "at"}]. queue.json has the owner's order and the
switch of the queue (#919), {"version": 1, "on", "lines": ["alpha#21", "task:<id>"]}; manager_chats.py reads it.
last-pass.json has what the last pass of the queue did (#921, save_pass), silence.json how long each worker has written
nothing (#922, manager_slots.py), told.json what was there at the last tick (#941, manager_news.py).

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import fcntl
import hashlib
import itertools
import os
import re
from contextlib import contextmanager

from harness_lib.cli import Problem, warn
from harness_lib.manager_chats import path_of, stored_queue, stored_tasks, whole_queue
from harness_lib.text import as_list, parse_iso, read_json
from harness_lib.work_core import iso, now, write_json

KEEP = dt.timedelta(hours=24)
CHATS = ("chat:", "done:chat:")     # how the item of a background chat starts
CONFIRM = dt.timedelta(minutes=5)       # a start that nothing has confirmed by then is over
REASONS = dt.timedelta(minutes=15)      # an older pass does not say why a line waits now
UNCONFIRMED = "not confirmed, please type it again"
TICKET = re.compile(r"(.+)#([1-9]\d*)")     # a ticket in starts.json and queue.json: its project's name, its number


def folder_of(project):
    """What the state knows a registered project by: its folder's real path."""
    return os.path.realpath(os.path.expanduser(project.path))


@contextmanager
def _lock():
    """One writer at a time; a call waits for the one before it."""
    path = path_of("numbers.lock")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        lock = open(path, "a", encoding="utf-8")
    except OSError as err:
        raise Problem(f"cannot open {path}: {err.strerror or err}") from None
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def field(name, key):
    """The value under `key` in the state file `name`; None when the file is missing or damaged."""
    data = read_json(path_of(name))
    return data.get(key) if isinstance(data, dict) else None


def update(name, change):
    """Write what `change` makes of the content of the state file `name` ({} when that is missing or damaged) and return
    it, with no other writer in between; when it makes None, the file stays as it is."""
    with _lock():
        data = read_json(path_of(name))
        data = change(data if isinstance(data, dict) else {})
        if data is not None:
            write_json(path_of(name), data)
        return data


def _is_number(value):
    return type(value) is int and value > 0


def _whole(entries):
    """Whether these are entries as number() writes them, with no number and no item twice."""
    try:
        return (isinstance(entries, list)
                and all(_is_number(e["number"]) and (e["gone_at"] is None or parse_iso(e["gone_at"])) for e in entries)
                and len(entries) == len({e["number"] for e in entries})
                == len({(e["project"], e["item"]) for e in entries}))
    except (KeyError, TypeError):
        return False


def _load(at):
    """(the entries of numbers.json, the highest number ever given). When numbers.json is damaged or lost, nobody
    knows whose the numbers up to the highest were: each counts as gone at `at`."""
    path, mark = path_of("numbers.json"), path_of("highest.json")
    entries, highest = field("numbers.json", "items"), field("highest.json", "highest")
    if _whole(entries):
        return entries, max([highest if _is_number(highest) else 0, *(e["number"] for e in entries)])
    if not os.path.lexists(path) and not os.path.lexists(mark):
        return [], 0
    if not _is_number(highest):
        raise Problem(f"{path} and {mark} are both damaged or lost, so any number may be another item's; "
                      "remove both to count from 1 again")
    warn("harness-manager", f"{path} is damaged or lost; every item gets a new number, above {highest}")
    return [{"number": n, "project": "", "item": f"lost#{n}", "given_at": None, "gone_at": at}
            for n in range(1, highest + 1)], highest


def number(items, kept, at, keep_chats=False, unlisted=()):
    """The numbers of `items` ((project folder, item) pairs), in their order, at the UTC stamp `at`: an item keeps the
    one it has, a new item gets the lowest free one. An item that is not among them is gone, unless its folder is in
    `kept` (a project on hold, or one that was not read), or its folder and kind are, as (folder, "finding") when only
    the file of the findings was not read (#966), or `keep_chats` and it is a chat (Claude did not answer), or it is one
    of `unlisted`, the pairs that are there but not in the list."""
    with _lock():
        entries, highest = _load(at)
        there = {*items, *unlisted}
        for entry in entries:
            unseen = (entry["project"] in kept or (entry["project"], entry["item"].split(":")[0]) in kept
                      or (keep_chats and entry["item"].startswith(CHATS)))
            if (entry["project"], entry["item"]) in there:
                entry["gone_at"] = None
            elif entry["gone_at"] is None and not unseen:
                entry["gone_at"] = at
        entries = [e for e in entries if e["gone_at"] is None or parse_iso(at) - parse_iso(e["gone_at"]) < KEEP]
        numbers = {(e["project"], e["item"]): e["number"] for e in entries}
        taken = set(numbers.values())
        free = (n for n in itertools.count(1) if n not in taken)
        for item in items:
            if item not in numbers:
                numbers[item] = next(free)
                entries.append({"number": numbers[item], "project": item[0], "item": item[1], "given_at": at,
                                "gone_at": None})
        highest = max([highest, *numbers.values()])
        if highest and highest != field("highest.json", "highest"):
            write_json(path_of("highest.json"), {"highest": highest})
        write_json(path_of("numbers.json"), {"items": entries})
    return [numbers[item] for item in items]


def folder_behind(n):
    """The project folder of the item with the number `n`; None without one."""
    return next((entry["project"] for entry in field("numbers.json", "items") or [] if entry["number"] == n), None)


def holds():
    """The folders on hold; Problem when holds.json is damaged, since nobody knows then what is on hold."""
    path = path_of("holds.json")
    if not os.path.lexists(path):
        return set()
    folders = field("holds.json", "projects")
    if not isinstance(folders, list) or not all(isinstance(folder, str) for folder in folders):
        raise Problem(f"{path} is damaged; fix it, or remove it and put the projects on hold again")
    return set(folders)


def set_hold(project, on):
    """Put a registered project on hold, or release it. A damaged holds.json stays as it is, with a Problem."""
    with _lock():
        folders = holds() - {folder_of(project)} | ({folder_of(project)} if on else set())
        write_json(path_of("holds.json"), {"projects": sorted(folders)})


def settled(task):
    """The task, which has ended when it is `starting` and CONFIRM is over."""
    if task["state"] != "starting":
        return task
    until = (parse_iso(task.get("started_at")) or parse_iso(task["at"])) + CONFIRM
    return task if now() < until else {**task, "state": "ended", "result": UNCONFIRMED, "ended_at": iso(until)}


def tasks(tell=False):
    """The stored tasks as they are now: a start that nothing has confirmed has ended, whatever its file says."""
    return [settled(task) for task in stored_tasks(tell)]


def save_task(task):
    write_json(os.path.join(path_of("tasks"), f"{task['id']}.json"), {k: v for k, v in task.items() if k != "id"})


def remove_task(task):
    try:
        os.remove(os.path.join(path_of("tasks"), f"{task['id']}.json"))
    except OSError as err:
        raise Problem(f"cannot remove the task: {err.strerror or err}") from None


def change_queue(change):
    """Write what `change` makes of the queue (manager_chats.stored_queue) and return it, as update() does."""
    return update("queue.json", lambda data: change(whole_queue(data)))


def forget(lines):
    """Take these lines out of the owner's order; the queue as it is then."""
    if not lines:
        return stored_queue(tell=True)
    return change_queue(lambda queue: {**queue, "lines": [line for line in queue["lines"] if line not in lines]})


def take_line(task_id, tickets):
    """Put the tickets (`alpha#51`) of a task's plan where the task stands in the owner's order, if it has a line. A
    ticket that he has placed already stays where it is."""
    def change(queue):
        line, lines = f"task:{task_id}", queue["lines"]
        if line not in lines:
            return None
        at = lines.index(line)
        return {**queue, "lines": [*lines[:at], *(t for t in tickets if t not in lines), *lines[at + 1:]]}
    change_queue(change)


def starts(tell=False):
    """The tickets that wait for a start (#942): [{"id" (`alpha#51`), "project" (its name), "ticket" (51), "at"}]. An
    entry that is damaged counts as no ticket; with `tell` a warning names the file."""
    path, found = path_of("starts.json"), []
    data = read_json(path)
    for each in as_list(data):
        name = TICKET.fullmatch(str(each.get("ticket")))
        if name and parse_iso(each.get("at")):
            found.append({"id": name[0], "project": name[1], "ticket": int(name[2]), "at": each["at"]})
    if tell and os.path.lexists(path) and not (isinstance(data, list) and len(data) == len(found)):
        warn("harness-manager", f"{path} is damaged, so a ticket may not wait for a start any more; the approved ones "
                                "are under Next in the list")
    return found


def set_start(ticket, at=None):
    """Let a ticket (`alpha#51`) wait for a start since `at`; without `at` it waits no longer."""
    with _lock():
        kept = [{"ticket": each["id"], "at": each["at"]} for each in starts() if each["id"] != ticket]
        write_json(path_of("starts.json"), kept + ([{"ticket": ticket, "at": at}] if at else []))


def save_pass(report, unread):
    """Keep what manager_queue.run_pass reports: {"at", "started": [line], "held": [{"line", "why"}], "unread": {<name
    of a project that could not be read>: why}, "why"}, the last being what ended the pass before its last line."""
    update("last-pass.json", lambda _: {"at": iso(now()), "started": report["started"], "held": report["not_started"],
                                        "unread": unread, "why": report["why"]})


def pass_reasons(at):
    """Why the last pass left lines out: ({line: why, None for one that it started}, {project that it could not read:
    why}, why it came to none of the others or None). Nothing of a pass older than REASONS, or of a damaged file."""
    last = read_json(path_of("last-pass.json"))
    try:
        if at - parse_iso(last["at"]) <= REASONS:
            held = {row["line"]: row["why"] for row in last["held"]}
            return {**dict.fromkeys(last["started"]), **held}, dict(last["unread"]), last["why"]
    except (KeyError, TypeError, ValueError):
        pass
    return {}, {}, None


def _watch_lock_path(workspace: str) -> str:
    key = hashlib.sha1(workspace.encode("utf-8")).hexdigest()[:16]
    return path_of(f"watch-{key}.lock")


@contextmanager
def watch_lock(workspace: str):
    """Hold a shared flock for `list --watch` in cmux `workspace` until exit (auto-released on SIGKILL)."""
    workspace = (workspace or "").strip()
    if not workspace:
        yield
        return
    path = _watch_lock_path(workspace)
    fh = None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fh = open(path, "a", encoding="utf-8")
        with contextlib.suppress(OSError):
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        if fh is not None:
            with contextlib.suppress(OSError):
                fh.close()
            fh = None
    try:
        yield
    finally:
        if fh is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fh, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                fh.close()


def watch_running(workspace: str) -> bool:
    """True when a `list --watch` process currently holds the workspace lock."""
    workspace = (workspace or "").strip()
    if not workspace:
        return False
    path = _watch_lock_path(workspace)
    if not os.path.exists(path):
        return False
    try:
        with open(path, "a", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            except OSError as err:
                return err.errno in (errno.EAGAIN, errno.EWOULDBLOCK)
            with contextlib.suppress(OSError):
                fcntl.flock(fh, fcntl.LOCK_UN)
            return False
    except OSError:
        return False
