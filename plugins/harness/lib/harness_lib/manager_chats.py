"""Which chats harness-manager started (#917), and which session this process runs in: the stored tasks as their files
have them, and the session's own ids; and the owner's order with the switch of the queue (#919). manager_state.py says
what the tasks are now and writes the order, manager_tasks.py writes the tasks; the fields of both are in
docs/design.md (State).

harness-board loads this module for every command, so it takes nothing from work_core.py, which would more than double
what the board loads. It reads and never writes. Standard library only; works with the python3 from Xcode's command
line tools (3.9) or newer.
"""

from __future__ import annotations

import os

from harness_lib.cli import warn
from harness_lib.text import harness_home, parse_iso, read_json

TASK_STATES = ("waiting", "starting", "started", "ended")


def path_of(name):
    return harness_home("manager", name)


def _whole_task(task):
    return (isinstance(task, dict) and task.get("state") in TASK_STATES and task.get("kind") in ("code", "task")
            and all(isinstance(task.get(key), str) for key in ("project", "path", "words"))
            and isinstance(task.get("bg_id") or "", str) and isinstance(task.get("plan") or {}, dict)
            and parse_iso(task.get("at")) is not None)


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


def whole_queue(data):
    """The queue that `data`, the content of queue.json, holds: {"version", "on", "lines"}, each line once. Damaged
    content is no order, and a queue that is off."""
    whole = (isinstance(data, dict) and isinstance(data.get("on"), bool) and isinstance(data.get("lines"), list)
             and all(isinstance(line, str) for line in data["lines"]))
    return {"version": 1, "on": whole and data["on"], "lines": list(dict.fromkeys(data["lines"])) if whole else []}


def stored_queue(tell=False):
    """The owner's order (#919), a ticket as `alpha#21` and a stored task as `task:<id>`, and whether the queue is on. A
    damaged file counts as missing; with `tell` a warning names it."""
    path = path_of("queue.json")
    data = read_json(path)
    queue = whole_queue(data)
    if tell and os.path.lexists(path) and not (isinstance(data, dict) and data.get("on") is queue["on"]
                                               and isinstance(data.get("lines"), list)):
        warn("harness-manager", f"{path} is damaged, so your order is lost and the queue is off; the next `move` or "
                                "`queue` writes it anew")
    return queue


def own_session_ids():
    """The short ids (a bg run record's bg_id) of the session this process runs in (#491): the first 8 characters of
    CLAUDE_CODE_SESSION_ID and the basename of CLAUDE_JOB_DIR (~/.claude/jobs/<short id>), either one alone."""
    ids = set()
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
    if session:
        ids.add(session[:8])
    job = os.environ.get("CLAUDE_JOB_DIR", "").strip().rstrip("/")
    if job:
        ids.add(os.path.basename(job))
    return ids
