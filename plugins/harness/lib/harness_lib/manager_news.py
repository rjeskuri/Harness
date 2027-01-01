"""What a tick of `harness-work watchdog` tells the owner (#941): while the queue is on, one notification of what is new
under Needs you and Done since the last tick, and of the runs that it ended for their silence.

tell() lists again, over the last saved reading of GitHub however old that is, so it reads nothing there. told.json
keeps what was there at the last tick, {"items": [<item id>], "runs": [<id of a run that hung>], "read": [<name of a
project with a reading of GitHub>]}: an item that is gone and comes back is new again. A run that ended after the last
reading of its project waits for a newer one (unsure_runs). Without the file, which `queue on` and `queue off` remove
(manager_order.py), a tick remembers what is there and sends nothing. This module is loaded only while the queue is on.
Contract: docs/contracts/bin-tools.md, watchdog.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import math
import os

from harness_lib import manager, manager_golden
from harness_lib.manager_chats import stored_queue
from harness_lib.manager_state import folder_of, update
from harness_lib.notify import notify
from harness_lib.paths import canonical_path
from harness_lib.registry import load_registry
from harness_lib.reviews import shortened
from harness_lib.text import parse_iso
from harness_lib.work_core import REASON_MAX, iso, now
from harness_lib.work_runs import latest_runs, load_runs

GROUP = "harness-manager"                   # a newer notification takes the place of the one before
NAMED = 3                                   # so many items are named, the others counted
TITLE_MAX = 60
# harness-board and harness-pr have sent a notification of these, and the digest tells the last three (#966).
ANNOUNCED = ("question", "parked", "pr", *manager_golden.KINDS)
FROM_GITHUB = ("close", "plan")             # not known before the first reading of their project
KEYS = ("items", "runs", "read")


def last_reading():
    """What was last read of each project, for manager.listing(); one that never was has no board."""
    tool, rows = manager.asking_tool(), []
    for project in load_registry():
        found = manager.saved_github([project], tool, math.inf)
        rows += found["rows"] if found else [(project, None, "not read yet", None)]
    return {"at": iso(now()), "rows": rows}


def name_of(item):
    """What the owner knows an item by: its ticket as `alpha#21`, else its title."""
    if item["ticket"]:
        return f"{item['project']}#{item['ticket']}"
    return shortened(item["title"], TITLE_MAX) or f"a {item['kind']}"


def hung_runs(freed, rows):
    """{ticket, as the list names it: its row of `freed`, with `again`, whether a newer run has come since} of the runs
    that were ended for their silence. `rows` are those of the reading, since a project's name can be another one than
    its folder's."""
    names = {board.main if isinstance(board, manager.Board) else canonical_path(folder_of(project)): project.name
             for project, board, *_ in rows}
    records, found = load_runs() if freed else [], {}
    runs = {record["id"]: record for record in records}
    for row in freed:
        record = runs.get(row.get("run"))       # a chat has none
        if record and record["outcome"] == "error":
            main, n = canonical_path(record["repo"]), record["ticket"]
            last = latest_runs([each for each in records if each.get("repo") == record["repo"]])[n]
            found[f"{names.get(main, os.path.basename(main))}#{n}"] = {**row, "again": last["id"] != record["id"]}
    return found


def unsure_runs(done, rows):
    """The ids of the runs under `done` that had not ended yet when their project was last read, by the `rows` of the
    reading: one can have asked a question, or its ticket can be parked, which only a newer reading shows."""
    read_at = {project.name: parse_iso(at) for project, _, _, at in rows}
    return {item["id"] for item in done if item["kind"] == "run"        # a chat and a task have no ticket
            and not (read_at.get(item["project"]) and parse_iso(item["ended_at"]) < read_at[item["project"]])}


def message(hung, needs, done):
    """The text for these names, `hung` being whole sentences: the first NAMED of all, then how many more there are."""
    parts, room = [], NAMED
    for heading, names in (("", hung), ("needs you: ", needs), ("done: ", done)):
        if names[:room]:
            parts.append(heading + ", ".join(names[:room]))
        room = max(0, room - len(names))
    more = len(hung) + len(needs) + len(done) - NAMED
    return "; ".join(parts + ([f"{more} more"] if more > 0 else []))


def tell(freed):
    """Send the one notification of a tick, if there is news. `freed` is what manager_slots.free_places gave. What is
    there is saved first, so that no news is sent twice."""
    github, news = last_reading(), []
    data, hung = manager.listing(github=github), hung_runs(freed, github["rows"])
    sure = data["sessions_read"]        # else nobody knows which chats and runs wait or have ended: a later tick tells

    def remember(told):
        first = not all(isinstance(told.get(key), list) for key in KEYS)
        if not stored_queue()["on"] or (first and not sure):
            return None
        items, runs, read = (set() if first else set(map(str, told[key])) for key in KEYS)
        # Neither told nor remembered yet; what is remembered already stays so, and the first tick remembers all.
        later = set() if first else unsure_runs(data["done"], github["rows"]) - items

        def new(section):
            return [name_of(item) for item in data[section]
                    if sure and item["id"] not in items | later
                    and item["kind"] not in ANNOUNCED and name_of(item) not in hung
                    and (item["kind"] not in FROM_GITHUB or item["project"] in read)]
        if not first:
            ended = [shortened(f"{name} {row['why']} and was ended"
                               + (f". It asked: {row['asked']}" if row["asked"] else ""), REASON_MAX)
                     for name, row in hung.items() if row["run"] not in runs]
            news.extend((ended, new("needs_you"), new("done")))
        there = {item["id"] for item in data["needs_you"] + data["done"]} - later if sure else items
        # A hung run can come under Done later, once Claude lists its session as stopped: that is no second news.
        there |= {f"done:{name}" for name, row in hung.items() if not row["again"]}
        if sure:
            read = {project.name for project, board, *_ in github["rows"] if isinstance(board, manager.Board)}
        return {"items": sorted(there), "runs": sorted(row["run"] for row in hung.values()), "read": sorted(read)}

    update("told.json", remember)
    text = message(*news) if news else ""
    if text:
        notify(text, GROUP, "Harness: news")
