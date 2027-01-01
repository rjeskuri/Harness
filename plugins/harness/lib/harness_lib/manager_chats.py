"""Which chats harness-manager started (#917), and which session this process runs in: the stored tasks as their files
have them, and the session's own ids. manager_state.py says what the tasks are now and manager_tasks.py writes them;
the fields of a task are in docs/design.md (State).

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
