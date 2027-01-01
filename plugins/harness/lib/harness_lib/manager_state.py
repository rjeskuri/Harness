"""What harness-manager keeps in ~/.claude/harness/manager/ (#924): the number of each item, the projects on hold, and the
last readings of GitHub and of the subscriptions (#915), and the owner's stored tasks (#917). Every write replaces the
file in one step and is made under the lock file numbers.lock; the tasks are manager_tasks.py's to write.

numbers.json, {"items": [{"number", "project", "item", "given_at", "gone_at"}]}: `project` is the folder's real path
and `item` the id without the project's name, so a renamed project keeps its numbers. `gone_at` is null while the item
is there, then the time of the first call that did not find it; the entry stays for KEEP after that, so that no other
item gets the number. highest.json, {"highest"}: the highest number ever given. It is written before numbers.json, so
that it tells which numbers may be taken when that file is damaged. holds.json, {"projects": [<real path>]}.
github.json is written by manager.py (read_github) and usage.json by manager_usage.py. Both can be read again, so a
damaged one counts as missing. tasks/<id>.json is one task; its fields are in docs/design.md (State).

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
from contextlib import contextmanager

from harness_lib.cli import Problem, warn
from harness_lib.text import harness_home, parse_iso, read_json
from harness_lib.work_core import iso, now, write_json

KEEP = dt.timedelta(hours=24)
CHATS = ("chat:", "done:chat:")     # how the item of a background chat starts
TASK_STATES = ("waiting", "starting", "started", "ended")
CONFIRM = dt.timedelta(minutes=5)       # a start that nothing has confirmed by then is over
UNCONFIRMED = "not confirmed, please type it again"


def path_of(name):
    return harness_home("manager", name)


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
    `kept` (a project on hold, or one that was not read), or `keep_chats` and it is a chat (Claude did not answer), or
    it is one of `unlisted`, the pairs that are there but not in the list."""
    with _lock():
        entries, highest = _load(at)
        there = {*items, *unlisted}
        for entry in entries:
            unseen = entry["project"] in kept or (keep_chats and entry["item"].startswith(CHATS))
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


def _whole_task(task):
    return (isinstance(task, dict) and task.get("state") in TASK_STATES and task.get("kind") in ("code", "task")
            and all(isinstance(task.get(key), str) for key in ("project", "path", "words"))
            and isinstance(task.get("bg_id") or "", str) and parse_iso(task.get("at")) is not None)


def stored_tasks(tell=False):
    """The tasks (#917) as their files have them, the oldest first, each with its `id`. A damaged file counts as no
    task; with `tell` a warning names it."""
    folder, found = path_of("tasks"), []
    try:
        names = [name for name in os.listdir(folder) if name.endswith(".json") and not name.startswith(".")]
    except OSError:
        return []
    for name in names:
        task = read_json(os.path.join(folder, name))
        if _whole_task(task):
            found.append({"bg_id": None, **task, "id": name[:-len(".json")]})
        elif tell:
            warn("harness-manager", f"{os.path.join(folder, name)} is damaged and counts as no task; remove it")
    return sorted(found, key=lambda task: (parse_iso(task["at"]), task["id"]))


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
