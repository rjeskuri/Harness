"""What becomes of the plan of a task (#942): `harness-board plan apply` in a chat that the manager started ends the
task, and code approves a small plan, since the owner typed the task himself.

end_task() decides once for a task, under the dispatch lock, and writes the decision into the task's `plan`: {"id" (the
plan's), "project", "epic", "approved", "why" (why not), "first" (the ticket that starts, `alpha#51`)}. harness-board
then approves the tickets on GitHub, and approve() writes that down, gives them the task's line in the owner's order
(#919), lets the first one wait for a start and runs `harness-manager start`. A plan that is neither approved nor has a
`why` was cut off in between: the same plan, applied again, goes on there. Whatever is not certain is a `why`, and the
plan waits for the owner; place_plan() gives its tickets the line when he approves it with `harness-board promote`.

harness-board loads this module only in such a chat, or when a task has a line, since it brings work_core.py with it.
Contract: docs/contracts/bin-tools.md, harness-manager.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys

from harness_lib.bugs import counted
from harness_lib.cli import Problem
from harness_lib.manager_chats import own_session_ids, stored_tasks
from harness_lib.manager_runs import chat_plans
from harness_lib.manager_state import folder_of, holds, save_task, set_start, take_line
from harness_lib.registry import find_project, load_registry
from harness_lib.repo import main_checkout
from harness_lib.work_core import HERE, dispatch_lock, iso, now

SMALL = 3       # the most tickets of a plan that code approves


def task_of(chat):
    task = next((task for task in stored_tasks() if task["bg_id"] == chat), None)
    if task is None:
        raise Problem(f"the stored task of this chat ({chat}) is gone or damaged")
    return task


def registered(main):
    """(the projects registered for the main checkout `main`, its name: that of the first, else its folder's)."""
    projects = [project for project in load_registry() if main_checkout(project.path) == main]
    return projects, projects[0].name if projects else os.path.basename(main)


def refusal(task, main, spec, projects):
    """Why code does not approve this plan for the main checkout `main`, else None. `projects`: what is registered
    there."""
    if own_session_ids() != {task["bg_id"]}:
        return "it comes from another session than the chat of the task"
    if task["kind"] != "code":
        return "the task is no change of code"
    if task["path"] != main:
        return f"the task is for {task['project']}"
    if len(spec["tasks"]) > SMALL:
        return f"it has {len(spec['tasks'])} tickets, and code approves at most {SMALL}"
    if spec["open_questions"]:
        return f"it has {counted(len(spec['open_questions']), 'open question')}"
    if not projects:
        return "its project is not registered"
    try:
        if not holds().isdisjoint(map(folder_of, projects)):
            return "its project is on hold"
        find_project(load_registry(), projects[0].name)     # starts.json has only the name
    except Problem as err:
        return str(err)
    return None


def end_task(chat, main, spec, epic, doubt):
    """End the task of `chat` with its plan `spec` (harness-board's validate_plan), whole on GitHub under `epic`. The
    decision, as the task's `plan` has it: code approves when it has no `why`. `doubt`: what speaks against that on
    GitHub, else None. Only the first plan of a task counts, and its decision stays."""
    projects, name = registered(main)
    plan = {"id": spec["plan_id"], "project": name, "epic": epic, "approved": False, "why": None, "first": None}
    with dispatch_lock():
        task = task_of(chat)
        held = task.get("plan")
        if held and (held["id"], held["epic"]) != (plan["id"], epic):
            first = f"{held['project']}#{held['epic']}"
            return {**plan, "why": f"code approves only the first plan of a task, which was {first}"}
        if held and (held["approved"] or held["why"]):
            return held
        plan["why"] = doubt or refusal(task, main, spec, projects)
        save_task({**task, "state": "ended", "ended_at": iso(now()), "plan": plan,
                   "result": f"plan {plan['project']}#{epic}, not approved by code: "
                             + (plan["why"] or "it was cut off while it approved the tickets")})
    return plan


def approve(chat, tickets, ticket):
    """Write down that the `tickets` of the task's plan are approved, and start what can start, in a process of its own.
    `ticket`: the first that can start, else None. The decision, as the task's `plan` has it."""
    with dispatch_lock():
        task = task_of(chat)
        plan = task["plan"]
        if plan["approved"]:        # by another call in the meantime
            return plan
        plan = {**plan, "approved": True, "why": None, "first": f"{plan['project']}#{ticket}" if ticket else None}
        take_line(task["id"], [f"{plan['project']}#{n}" for n in tickets])
        if ticket:
            set_start(plan["first"], iso(now()))
        save_task({**task, "plan": plan, "result": f"plan {plan['project']}#{plan['epic']}, approved by code"
                                                   + (f", starts with {plan['first']}" if ticket else "")})
    # `start` takes the settings of this chat's project out of the environment, so it has to know which one that is.
    # When the process cannot start, the ticket waits for the next `start`.
    with contextlib.suppress(OSError):
        subprocess.Popen([sys.executable, os.path.join(HERE, "harness-manager"), "start"], start_new_session=True,
                         env={"HARNESS_SESSION_PROJECT": task["path"], **os.environ}, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return plan


def place_plan(main, epic, tickets, placed):
    """The owner has approved the plan `epic` of the main checkout `main`: its `tickets` take the task's line when one
    of the chats `placed` ({chat: the id of its task}) made it."""
    made = chat_plans(main, placed).get(epic)
    if made:
        take_line(placed[made[0]], [f"{registered(main)[1]}#{n}" for n in tickets])


def note(plan):
    """The decision in words, for the chat that made the plan."""
    name = f"{plan['project']}#{plan['epic']}"
    if not plan["approved"]:
        return f"{name} stays proposed, since {plan['why']}; it waits for the owner, who approves or closes it"
    first = "no ticket of it can start"
    if plan["first"]:
        first = (f"{plan['first']} waits for a start: `harness-manager start` runs by itself now, and when no worker's "
                 "place is free, the next `harness-manager start` starts it later")
    return f"{name} and its tickets are approved by code, since the owner typed the task; {first}"
