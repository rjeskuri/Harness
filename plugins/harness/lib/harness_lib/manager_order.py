"""The owner's order over all projects (#919), behind `harness-manager move`, `drop` and `queue`: which ticket or stored
task comes first. The labels on GitHub decide what may run, this decides only the order.

queue.json has the lines that he placed; manager_state.py writes it, under its lock. What has no line comes after them,
in the order that Next has without them (manager.py). `move` and `drop` list first, so that an item can be a number of
the list as it is now. While the queue is on, the watchdog starts what is next in this order (manager_queue.py, #940).
Contract: docs/contracts/bin-tools.md, harness-manager.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import contextlib
import os

from harness_lib import manager
from harness_lib.cli import Problem
from harness_lib.manager_chats import path_of, stored_queue, stored_tasks
from harness_lib.manager_state import TICKET, change_queue, forget, remove_task
from harness_lib.work_core import dispatch_lock

FIRST = 5       # the lines of the new order that move() prints


def name_of(item, data, approved):
    """What the order calls `item`, a number of the list or a ticket's name in any case: a stored task of Next, an
    approved ticket, or one that has a line. Problem for anything else."""
    name = item
    if item.isdecimal():
        row = manager.row_of(data, int(item))
        if not row["ticket"]:
            if row in data["next"]:
                return manager.order_name(row)
            raise Problem(f"item {item} ({row['kind']}) is no ticket and no task that waits, so it has no place in the "
                          "order")
        name = manager.order_name(row)
    known = approved + [line for line in stored_queue()["lines"] if TICKET.fullmatch(line) and line not in approved]
    found = ([each for each in known if each == name]
             or [each for each in known if each.casefold() == name.casefold()])
    if not found:
        raise manager.not_found(data, f"{name} is no approved ticket of a project in the list, and it has no place")
    if len(found) > 1:
        raise Problem(f"{name} fits the tickets of {len(found)} projects; give one of these projects another name")
    return found[0]


def move(item, where, other):
    """`harness-manager move`: put an item `first`, `last`, or `before` or `after` the `other` one, as Next shows them.
    The lines that must stand before it get a place too, and no more. What it prints: the first lines of the order."""
    if (where in ("before", "after")) != (other is not None):
        raise Problem(f"`{where}` needs a second item" if other is None else f"`{where}` takes no second item")
    data, _, approved = manager._listing()
    name = name_of(item, data, approved)
    other = other and name_of(other, data, approved)
    if name == other:
        raise Problem(f"{item} cannot stand {where} itself")

    def change(queue):
        placed = [line for line in queue["lines"] if line != name]
        order = placed + [line for line in map(manager.order_name, data["next"]) if line not in (name, *placed)]
        if other and other not in order:
            raise Problem(f"{other} cannot start yet and has no place, so nothing can stand {where} it; move it first")
        at = {"first": 0, "last": len(order)}.get(where)
        if at is None:
            at = order.index(other) + (where == "after")
        order.insert(at, name)
        return {**queue, "lines": order[:max(at, len(placed)) + 1]}
    rows = sorted(data["next"], key=manager.place_in(change_queue(change)["lines"]))
    lines = [manager.line_of(row) for row in rows[:FIRST]]
    if name not in map(manager.order_name, rows):
        lines.append(f"{name} has its place, and Next shows it there once it can start")
    return "\n".join(lines)


def drop(item):
    """`harness-manager drop`: forget the place of a ticket, or remove a stored task. What it prints."""
    data, _, approved = manager._listing()
    name = name_of(item, data, approved)
    if name.startswith("task:"):
        return drop_task(name)
    said = f"{name} has no place in the order" + (" any more" if name in stored_queue()["lines"] else "")
    forget([name])
    return said + (". It is still approved, so it comes after the items that have one" if name in approved else "")


def drop_task(name):
    with dispatch_lock():       # no `start` takes it in between
        task = next((task for task in stored_tasks() if f"task:{task['id']}" == name), None)
        if task is None or task["state"] != "waiting":
            raise Problem("the task is gone already" if task is None else
                          "the task does not wait any more, since another call has just started it")
        remove_task(task)
    forget([name])
    return f'{task["project"]}: the task "{task["words"]}" is removed'


def queue(state):
    """`harness-manager queue`: switch the queue `on` or `off`, or without `state` only say which it is."""
    def switch(queue):
        if not (queue["on"] and state == "on"):     # the next tick is the first one, which tells no news (#941)
            with contextlib.suppress(OSError):
                os.remove(path_of("told.json"))
        return {**queue, "on": state == "on"}
    now = change_queue(switch) if state else stored_queue(tell=True)
    return ("the queue is on: each tick of `harness-work watchdog` starts what is next, in your order, while a worker's "
            "place is free" if now["on"] else "the queue is off")
