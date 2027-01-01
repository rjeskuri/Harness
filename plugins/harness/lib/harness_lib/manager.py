"""The list behind `harness-manager list` (#923, #914): what needs the owner, what runs, what is next and what is done,
over all registered projects; and the full text behind one of its numbers, `harness-manager show` (#926).

Two gh calls for each project (CALLS), all projects side by side, each within BUDGET seconds. Board sorts one
project's answers; manager_runs.py knows the runs and the chats on this Mac, manager_golden.py the findings, the bug
patterns and the golden pages (#966). listing() puts the projects together and numbers the items (manager_state.py),
which is what `--json` prints; render() makes the text of it. show() lists again and reads the text of the one item.
GitHub is only read. What read_github() read is saved for the pane (#915,
manager_pane.py); the footer's subscriptions are manager_usage.py's. Contract: docs/contracts/bin-tools.md,
harness-manager.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import datetime as dt
import itertools
import os
import re
import shlex
import threading
import time
import unicodedata

from harness_lib import manager_golden, manager_state, manager_usage
from harness_lib.autoland import git_call
from harness_lib.bugs import UNWRITABLE, counted
from harness_lib.cli import Problem, warn
from harness_lib.drivers import DATA_OPT_INS, PROVIDER_NAMES, active_cli, data_refusal
from harness_lib.gh import GhBatch, gh_binary, gh_exe
from harness_lib.issues import Issues, Rest
from harness_lib.manager_chats import stored_queue
from harness_lib.manager_runs import Machine, chat_plans, last_answer, ticket_record
from harness_lib.merge_rule import main_env
from harness_lib.owner_comments import (MARKER, NEEDS_INPUT, author_login, fetch, is_question, last_asked,
                                        question_text, replies_since)
from harness_lib.paths import canonical_path
from harness_lib.pr_core import PARKED, TICKET_BRANCH
from harness_lib.registry import load_registry
from harness_lib.repo import main_checkout
from harness_lib.reviews import shortened
from harness_lib.text import as_list, first_line, one_line, parse_iso
from harness_lib.work_core import ANSI_RE, MANUAL_LAND, RECENT, REDISPATCH_MAX, iso, now
from harness_lib.work_dispatch import _watchdog_repo as registered_repo
from harness_lib.work_runs import Agents, counted_tries, epoch_time, is_bg, is_codex, is_gemini

BUDGET = 10         # seconds for one project's git and gh calls
SHOWN = 10          # rows of Next and of Done in the text; the JSON has all
WIDTH = 160         # a longer reason, question or title is cut in the text
TOOLS = ("claude", "codex", "gemini")                               # the order of Running
ACTIVE = ("status:ready", "status:blocked", "status:needs-input")   # what is counted of a project on hold
STARTED = {"status:in-progress", "status:in-review"}                # forgotten when no section shows the ticket
EVENING = 18        # the hour on this Mac's clock from which the list has proposals
OFFERED = {"status:proposed", "size:S", "risk:low"}
UNSTICK = re.compile(r"Unstick #(\d+)\b")       # the title of the follow-up that `harness-board park` files
UNDATED = dt.datetime.max.replace(tzinfo=dt.timezone.utc)   # an item of unknown age comes last
# Without the label events, which say since when a label is there: with them a project of 300 open issues needs about
# 10 seconds, without them 6.
QUERY = """query($owner: String!, $name: String!, $endCursor: String) {
  viewer { login }
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, first: 100, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url createdAt body
        labels(first: 30) { nodes { name } }
        blockedBy(first: 50) { nodes { number state } }
        subIssuesSummary { total completed }
        comments(last: 20) { nodes { author { login } createdAt body } }
      }
    }
  }
}"""
CALLS = [["api", "graphql", "--paginate", "--slurp", "-f", f"query={QUERY}", "-F", "owner={owner}",
          "-F", "name={repo}"],     # gh fills in {owner} and {repo}
         ["pr", "list", "--state", "open", "--limit", "100", "--json",
          "number,title,url,isDraft,labels,headRefName,author"]]
LIST_MARK = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
# A sentence ends with its closing quotes and Markdown: not inside dates.py, after e.g. or before a small letter.
SENTENCE = re.compile(r"""\S.*?(?:(?<!e\.g)(?<!i\.e)[.!?][)"'*_`]*(?=\s+[^a-z\s])|$)""")
QUESTION = re.compile(r"""\?[)"'*_`]*$""")          # a line that ends as a question
RESULTS = "**Results**"     # how the comment with the results of an ops ticket starts (the work skill)
PRIVATE = object()          # instead of a Board: the project's data may not go to the tool that asks


def clean(text):
    """`text` on one line, without escape sequences and control characters."""
    return one_line(UNWRITABLE.sub("", one_line(ANSI_RE.sub("", str(text or "")))))


def clean_lines(text):
    """The lines of `text`, blank ones too, without escape sequences and control characters."""
    return [UNWRITABLE.sub("", ANSI_RE.sub("", line.expandtabs(4))).rstrip() for line in text.splitlines()]


def sentences(text):
    """The sentences of a question; a blank line and a list item each start a new one."""
    blocks = [[]]
    for line in text.splitlines():
        if not line.strip() or LIST_MARK.match(line):
            blocks.append([])
        blocks[-1].append(LIST_MARK.sub("", line))
    return [sentence for block in blocks for sentence in SENTENCE.findall(clean(" ".join(block)))]


def label_names(thing):
    return {label["name"] for label in as_list(thing["labels"])}


class Board:
    """One project's open issues and pull requests, sorted: `needs` (its Needs you items, each as (what it is sorted
    by, item)), `next` (the numbers of the tickets that can start), `waiting` (for each ticket that waits, the tickets
    it waits for) and `active` (how many tickets are approved, parked or wait for an answer). `main` is its main
    checkout, `pages` and `prs` what GitHub answered, `plans` what planned() was given. A ticket has at most one item:
    what it asks, else its pull request, else its close, else its plan."""

    def __init__(self, project, main, pages, prs):
        self.name, self.path, self.main, self.needs = project.name, project.path, main, []
        self.pages, self.prs, self.plans = pages, prs, {}
        self.login = pages[0]["data"]["viewer"]["login"].casefold()
        self.issues = {i["number"]: i for page in pages for i in page["data"]["repository"]["issues"]["nodes"]}
        self.labels = {n: label_names(self.issues[n]) for n in sorted(self.issues)}
        blockers = {n: self.blockers(n) for n, names in self.labels.items()
                    if "status:ready" in names and "epic" not in names}
        self.blocked = {n: numbers for n, numbers in blockers.items() if numbers}
        self.next, self.waiting = set(blockers) - set(self.blocked), list(self.blocked.values())
        self.active = sum("epic" not in names and not names.isdisjoint(ACTIVE) for names in self.labels.values())
        for n, names in self.labels.items():
            comments = as_list(self.issues[n]["comments"])
            if "status:needs-input" in names:
                self.question(n, comments)
            elif "status:blocked" in names:
                self.parked(n, comments)
        for pr in prs:
            self.pull(pr)
        for n, names in self.labels.items():
            self.finished(n, names, self.issues[n]["subIssuesSummary"])

    def blockers(self, n):
        """The open tickets that block ticket `n`."""
        return [b["number"] for b in as_list(self.issues[n]["blockedBy"]) if b["state"] == "OPEN"]

    def asked(self):
        """The tickets that have an item."""
        return {item["ticket"] for _, item in self.needs}

    def state(self, n):
        """`closed` for a ticket that is not among the open ones, else its status."""
        if n not in self.labels:
            return "closed"
        return next((name[len("status:"):] for name in sorted(self.labels[n]) if name.startswith("status:")), "open")

    def command(self, words):
        return f"harness-board {words} --repo {shlex.quote(self.path)}"

    def with_freed(self, tickets):
        """`tickets` and the approved tickets that have no open blocker left once those close, and then each of them in
        turn."""
        closed, before = set(tickets), 0
        while len(closed) > before:
            before = len(closed)
            closed |= {n for n, numbers in self.blocked.items() if closed.issuperset(numbers)}
        return closed

    def frees(self, ticket):
        """How many approved tickets `ticket` frees when it closes."""
        return len(self.with_freed({ticket})) - 1

    def proposals(self):
        """The small proposals that can start once they are approved. The follow-up of a parked ticket is none when that
        ticket is closed by now."""
        for n, names in self.labels.items():
            stuck = UNSTICK.match(self.issues[n]["title"])
            if (names.issuperset(OFFERED) and "epic" not in names and not self.blockers(n)
                    and not (stuck and self.state(int(stuck.group(1))) == "closed")):
                yield {"id": f"proposal:{self.name}#{n}", "kind": "proposal", "project": self.name, "ticket": n,
                       "title": clean(self.issues[n]["title"]), "command": self.command(f"promote {n}")}

    def add(self, kind, ticket, thing, what, suggestion, command, yes, *, since=None, pr=None, follow_ups=()):
        """Add an item about `thing`, an issue or a pull request, unless its ticket has one. `since`: when it was asked
        or parked, a part of its id; without it the item is as old as its ticket."""
        if ticket and ticket in self.asked():
            return
        frees = self.frees(ticket)
        when = parse_iso(since or self.issues.get(ticket, {}).get("createdAt")) or UNDATED
        self.needs.append(((-frees, when), {
            "id": f"{kind}:{self.name}#{pr or ticket}" + (f":{since}" if since else ""), "kind": kind,
            "project": self.name, "ticket": ticket, "pr": pr, "title": clean(thing["title"]),
            "url": clean(thing["url"]), "what": what, "suggestion": suggestion, "command": command,
            "follow_ups": list(follow_ups), "yes": yes, "frees": frees}))

    def question(self, n, comments):
        """A needs-input ticket: an item until the owner has replied to its newest question, then it is next. Without
        a question no comment can be the reply, so it stays an item."""
        asked = next((c for c in reversed(comments) if is_question(c, self.login)), None)
        if asked and replies_since(comments, self.login, parse_iso(asked["createdAt"])):
            self.next.add(n)
            return
        said = sentences(question_text(asked["body"])) if asked else []
        advice = next((s for s in said if re.search(r"\brecommend", s, re.I)), None)
        self.add("question", n, self.issues[n], said[0] if said else "no question in its last 20 comments", advice,
                 None, f"answers #{n} that way, then it can go on" if advice else None,
                 since=(asked or self.issues[n])["createdAt"])

    def parked(self, n, comments):
        """A parked ticket: an item, unless a follow-up is under way and none waits for approval."""
        mine = next((c for c in reversed(comments) if author_login(c) == self.login
                     and c["body"].lstrip().startswith(PARKED)), None)
        lines = mine["body"].strip().splitlines()[1:] if mine else []
        # The last such line, since the evidence above it may hold one; a bracket there says how to run the follow-up.
        named = next((line for line in reversed(lines) if line.startswith("Follow-up:")), "").split("(")[0]
        found = [m for m in map(int, re.findall(r"#(\d+)", named)) if m in self.issues and m != n]
        proposed = [m for m in found if "status:proposed" in self.labels[m]]
        under_way = [m for m in found if any(name.startswith("status:") for name in self.labels[m])]
        if under_way and not proposed:
            self.waiting.append(under_way)
            return
        names = ", ".join(f"#{m}" for m in proposed)
        self.add("parked", n, self.issues[n],
                 clean(first_line("\n".join(lines))) or "no parking comment of yours in its last 20 comments",
                 f"yes: approve {names}" if proposed else "yes: try again",
                 " && ".join(self.command(f"promote {m}") for m in proposed) or self.command(f"status {n} ready"),
                 f"approves {names}, then #{n} can start again" if proposed else f"lets #{n} start again",
                 since=(mine or self.issues[n])["createdAt"], follow_ups=proposed)

    def finished(self, n, names, tasks):
        """An epic whose tasks are all closed, or an ops ticket in review."""
        if "epic" in names and tasks["total"] and tasks["completed"] == tasks["total"]:
            what, command = "all its tasks are closed", self.command(f"epic-check {n}")
        elif "ops" in names and "status:in-review" in names:
            what, command = "an ops ticket in review", self.command(f"close {n}")
        else:
            return
        self.add("close", n, self.issues[n], what, "yes: close it", command, f"closes #{n}")

    def planned(self, plans):
        """The plans (#942) of chats that the manager started, as chat_plans gives them: each that is still proposed.
        The pane calls this again for the same board."""
        self.plans.update(plans)
        for n, (_, tickets, questions) in sorted(plans.items()):
            if "status:proposed" in self.labels.get(n, ()):
                self.add("plan", n, self.issues[n], f"a plan with {counted(tickets, 'ticket')}"
                         + (f" and {counted(questions, 'open question')}" if questions else ""), "yes: approve it",
                         self.command(f"promote {n}"), f"approves #{n} and its tickets")

    def pull(self, pr):
        """A ready pull request of the owner's that only he lands, by its own label or its ticket's."""
        branch = TICKET_BRANCH.match(pr["headRefName"])
        ticket = int(branch.group(1)) if branch else None
        names = label_names(pr) | self.labels.get(ticket, set())
        if author_login(pr) == self.login and MANUAL_LAND in names and not pr["isDraft"]:
            self.add("pr", ticket, pr, "only you land it", f"yes: land it in a Claude chat opened in {self.path}",
                     f"/harness:land {pr['number']}",
                     f"lands #{pr['number']}" + (f" and closes #{ticket}" if ticket else ""), pr=pr["number"])


def read_project(project, gh):
    """The project's Board, or None for a folder that is left out: one that is gone or has no `origin`."""
    deadline = time.monotonic() + BUDGET
    repo = registered_repo(project.path)
    if repo is None:
        return None
    if gh is None:
        raise Problem(f"gh not found ({gh_exe()}); install it with `brew install gh`")
    batch = GhBatch(gh, CALLS, repo.main, deadline, budget_seconds=BUDGET)
    try:
        return Board(project, repo.main, *batch.results())
    finally:
        batch.close()


def committed_settings(main):
    """The `env` that the project commits at HEAD; {} only when it commits no settings, or has no commit yet. Problem
    when that cannot be read."""
    deadline = time.monotonic() + BUDGET
    if git_call(main, "rev-parse", "-q", "--verify", "HEAD", ok=(0, 1), deadline=deadline).returncode:
        # 1 for a branch without a commit and for a damaged one, whose name git then cannot tell.
        git_call(main, "symbolic-ref", "-q", "HEAD", deadline=deadline)
        return {}
    return main_env(main, deadline, ref="HEAD")


def is_private(folder, tool):
    """Whether what is in `folder` may not go to `tool`. The environment is that of the session's own project, so only
    the settings that this folder's project has committed count. It is private too when they cannot be read."""
    try:
        while not os.path.isdir(folder) and folder != os.path.dirname(folder):
            folder = os.path.dirname(folder)        # the worktree of an ended chat can be gone
        main = main_checkout(folder, raise_timeout=True)
        if main is None:        # no repository, or one that git cannot read
            return os.path.lexists(os.path.join(folder, ".git"))
        return data_refusal(main, tool, committed=committed_settings(main)) is not None
    except Exception:
        return True


def read_all(projects, tool):
    """[(project, its Board, None for a folder that is left out, PRIVATE, or the reason why it could not be read)], side
    by side. With `tool`, the outside tool that asks, a project is PRIVATE until is_private has said that it is not."""
    gh, late = gh_binary(), f"timed out after {BUDGET} s"
    found = dict.fromkeys(range(len(projects)), PRIVATE if tool else late)

    def read(i, project):
        if tool:
            if is_private(project.path, tool):
                return
            found[i] = late
        try:
            found[i] = read_project(project, gh)
        except Exception as err:        # one project never stops the others
            found[i] = clean(err if isinstance(err, Problem) else f"{type(err).__name__}: {err}")

    # Daemons with a limit of their own: a git call on a dead disk outlasts the budget, and nothing waits for it.
    threads = [threading.Thread(target=read, args=row, daemon=True) for row in enumerate(projects)]
    limit = time.monotonic() + BUDGET + 1
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0, limit - time.monotonic()))
    return [(project, found[i]) for i, project in enumerate(projects)]


def last_board(project, entry):
    """The Board of what github.json has of a project; None when that is nothing."""
    return Board(project, entry["main"], entry["pages"], entry["prs"]) if "pages" in entry else None


def read_github(projects, tool, keep=False):
    """What GitHub says now: {"at", "rows": [(project, board, why, when that was read)]}, `board` as in read_all and
    `why` the reason of a project that could not be read, which has no board. With `keep` it has its last one.

    It is saved for the pane in github.json, {"projects": {<folder>: {"at", "main", "pages", "prs", "tried_at",
    "why"}}}. What a project had there stays when it could not be read, or may not be shown to `tool`."""
    at, found = iso(now()), read_all(projects, tool)

    def merge(held):
        old, new = held.get("projects") or {}, {}
        for project, board in found:
            folder = manager_state.folder_of(project)
            entry = {} if board is None else old.get(folder, {})
            if isinstance(board, Board):
                entry = {"at": at, "main": board.main, "pages": board.pages, "prs": board.prs}
            if board is not PRIVATE:
                entry = {**entry, "tried_at": at, "why": board if isinstance(board, str) else None}
            new[folder] = entry
        return {"projects": new}
    saved, rows = manager_state.update("github.json", merge)["projects"], []
    for project, board in found:
        entry, why = saved[manager_state.folder_of(project)], board if isinstance(board, str) else None
        if why:
            board = last_board(project, entry) if keep else None
        rows.append((project, board, why, entry.get("at")))
    return {"at": at, "rows": rows}


def saved_github(projects, tool, seconds):
    """What read_github saved, unless a project is not in it or was last read `seconds` ago or earlier: then None."""
    saved, rows, tried = manager_state.field("github.json", "projects"), [], [now()]
    try:
        for project in projects:
            if not os.path.isdir(project.path):
                rows.append((project, None, None, None))
                continue
            if tool and is_private(project.path, tool):
                rows.append((project, PRIVATE, None, None))
                continue
            if registered_repo(project.path) is None:
                rows.append((project, None, None, None))
                continue
            entry = saved[manager_state.folder_of(project)]
            tried.append(parse_iso(entry["tried_at"]))
            rows.append((project, last_board(project, entry), entry["why"], entry.get("at")))
        return {"at": iso(min(tried)), "rows": rows} if seconds_since(min(tried)) < seconds else None
    except (KeyError, TypeError, ValueError, Problem):       # not there, unreadable or damaged
        return None


def seconds_since(when):
    return (now() - when).total_seconds()


def asking_tool():
    """The outside tool that reads what this prints, None for the owner and for Claude."""
    tool = active_cli()
    return tool if tool in DATA_OPT_INS else None


def folders_on_hold():
    """The folders on hold. A damaged holds.json does not stop the list: every project is shown, with a warning."""
    try:
        return manager_state.holds()
    except Problem as err:
        warn("harness-manager", f"{err}; until then no project counts as on hold")
        return set()


def run_row(name, main, n, record, issues):
    """The row of a run of ticket `n` in the project `name`. Its title is the one the ticket's record has from the
    start of the work, else that of the open issue; `issues` are those that were read."""
    ticket = ticket_record(main, n)
    stages = as_list(ticket.get("attempts"))
    return {"id": f"ticket:{name}#{n}", "kind": "run", "project": name, "ticket": n,
            "title": clean(ticket.get("title") or issues.get(n, {}).get("title")),
            "tool": "codex" if is_codex(record) else "gemini" if is_gemini(record) else "claude",
            "stage": {key: clean(stages[-1].get(key)) for key in ("stage", "result", "at")} if stages else None,
            "started_at": record.get("started_at"), "resets_at": None}


def chat_row(name, session, resets):
    """The row of a background chat; `name` is None in a folder of no listed project."""
    started = session.get("startedAt")      # in milliseconds
    began = epoch_time(started / 1000) if isinstance(started, (int, float)) else None
    return {"id": f"chat:{clean(session['id'])}", "kind": "chat", "project": name, "ticket": None,
            "title": clean(session.get("name")), "tool": "claude", "stage": None,
            "started_at": iso(began) if began else None, "resets_at": resets}


def waiting_run(row, session, board):
    """The Needs you item of a run whose session waits; `board` is None for a project that could not be read."""
    n, reason = row["ticket"], clean(session.get("waitingFor"))
    issue = board.issues.get(n) if board else None
    return {"id": row["id"], "kind": "run", "project": row["project"], "ticket": n, "pr": None, "title": row["title"],
            "url": clean(issue["url"]) if issue else None,
            "what": "its session waits for you" + (f" ({reason})" if reason else "")
                    + (", but the ticket is closed" if board and not issue else ""),
            "suggestion": "yes: open it", "command": None, "follow_ups": [],
            "yes": "opens the session, which says what it waits for", "frees": board.frees(n) if board else 0}


def waiting_chat(row, session):
    """(what it is sorted by, the Needs you item) of a chat that waits. The time of its last answer is a part of its id:
    when it waits again after more work, that is a new item."""
    at, limited, text = last_answer(str(session["id"]))
    lines = list(filter(None, map(clean, clean_lines(text))))
    # A chat often asks at the end of a report: its last line that ends as a question, else its first line.
    asks = [line for line in lines if QUESTION.search(line) and not LIST_MARK.match(line)]
    what = (asks[-1:] or lines[:1] or ["it waits for you, but this Mac has no answer of it"])[0]
    if session.get("waitingFor") == "permission prompt":
        what = "it waits for a permission"
    elif limited:
        what = "it stopped at a usage limit, which has reset"
    item = {"id": row["id"] + (f":{at:%Y-%m-%dT%H:%M:%S.%fZ}" if at else ""), "kind": "chat",
            "project": row["project"], "ticket": None, "pr": None, "title": row["title"], "url": None, "what": what,
            "suggestion": "yes: open it", "command": None, "follow_ups": [],
            "yes": "opens the chat, where you answer it", "frees": 0}
    return (0, at or parse_iso(row["started_at"]) or UNDATED), item


def ended_chat(row, session, end):
    """The row of Done of a chat that ended at `end`: its result is the first line of its last answer, else its
    state."""
    lines = filter(None, map(clean, clean_lines(last_answer(str(session["id"]))[2])))
    return {**row, "id": f"done:{row['id']}", "ended_at": iso(end), "result": next(lines, clean(session["state"]))}


def task_row(name, task):
    """The row of a stored task (#917) in the project `name`: it waits for a place, or has ended (ended_task)."""
    return {"id": f"task:{clean(task['id'])}", "kind": "task", "project": name, "ticket": None,
            "title": clean(task["words"])}


def ended_task(name, task):
    """The row of Done of a task whose start was never confirmed, or whose plan is created (#942)."""
    row = task_row(name, task)
    return {**row, "id": f"done:{row['id']}", "tool": "claude", "stage": None, "started_at": task.get("started_at"),
            "resets_at": None, "ended_at": task["ended_at"], "result": clean(task["result"])}


def order_name(row):
    """What the owner's order (#919) calls a row of Next: `alpha#21`, or `task:<id>`."""
    return f"{row['project']}#{row['ticket']}" if row["ticket"] else row["id"]


def place_in(lines):
    """The sort key that puts the rows of Next in the owner's order: one without a line comes after all `lines`."""
    places = {line: place for place, line in enumerate(lines)}
    return lambda row: places.get(order_name(row), len(places))


def closed_lines(lines, rows):
    """Those of `lines` whose ticket is closed, by the `rows` of a reading (read_github) that began after they were
    there. Nobody knows it of a project without a board."""
    boards, closed = {}, []
    for project, board, *_ in rows:
        boards.setdefault(project.name, []).append(board)
    for line in lines:
        name = manager_state.TICKET.fullmatch(line)
        found = boards.get(name[1]) if name else None
        if found and all(isinstance(board, Board) and board.state(int(name[2])) == "closed" for board in found):
            closed.append(line)
    return closed


def _listing(evening=False, github=None):
    """Build the list data, a `{number: target}` map for watchable workers (running or waiting runs and chats) and the
    names (`alpha#21`) of the approved tickets, also of those that wait for another ticket."""
    at, registry, agents, tool = now(), None if github else load_registry(), Agents(), asking_tool()
    evening = evening or at.astimezone().hour >= EVENING
    manager_usage.start()
    asking = threading.Thread(target=agents.get, args=(True,))      # Claude is asked beside GitHub
    asking.start()
    # The reading that the pane gives can be older than the line of a new ticket, so it closes none.
    lines, queue_on = [] if github else stored_queue()["lines"], stored_queue()["on"]
    github, held = github or read_github(registry, tool), folders_on_hold()
    boards = [(manager_state.folder_of(row[0]), *row) for row in github["rows"] if row[1] is not None or row[2]]
    mains = [board.main if isinstance(board, Board) else canonical_path(folder) for folder, _, board, _, _ in boards]
    files = manager_golden.read([None if board is PRIVATE or folder in held else (project, main)
                                 for (folder, project, board, _, _), main in zip(boards, mains)])
    asking.join()
    machine = Machine(agents)
    chats, stored = machine.chats(mains), manager_state.tasks(tell=True)

    projects, waiting, forgotten, on_hold, unread, left_out, approved = [], [], [], [], [], [], []
    # Each row as (what it is sorted by, its folder, itself).
    needs, running, tickets, offers, done = [], [], [], [], []
    watch_by_obj = {}   # id(row) -> ("attach", session_id) | ("tail", log_path)
    kept = set()        # the folders, or (folder, kind), whose items keep their numbers although they are not listed
    unlisted = set()    # the items that are there but not in the list: proposed tickets, and those that `more` counts
    more, unread_files = [], []
    startable = 0       # how many approved tickets can start or follow

    def run_watch_target(record):
        if is_bg(record) and record.get("bg_id"):
            return ("attach", clean(record["bg_id"]))
        return ("tail", record.get("log"))

    def add_chats(name, folder, found):
        """List the chats of a project, or those in no project."""
        for session, _ in found["works"]:
            row = chat_row(name, session, machine.resets.get(session["id"]))
            watch_by_obj[id(row)] = ("attach", clean(session["id"]))
            running.append(((0, True), folder, row))
        for session, _ in found["waits"]:
            order, item = waiting_chat(chat_row(name, session, None), session)
            watch_by_obj[id(item)] = ("attach", clean(session["id"]))
            needs.append((order, folder, item))
        for session, end in found["ended"]:
            done.append((-end.timestamp(), folder, ended_chat(chat_row(name, session, None), session, end)))

    def add_files(name, folder, board, why, found):
        """List what manager_golden.read found in a project, after all other items."""
        for kind, items in found.items():
            if isinstance(items, str):
                kept.add((folder, kind) if kind else folder)
                if not why or kind in ("finding", "pattern"):       # else git failed, as the project's own line says
                    unread_files.append({"project": name, "kind": kind, "why": clean(items)})
                continue
            # Without a board nobody knows whether the page has a ticket.
            if kind == "golden" and (not board or manager_golden.has_ticket(board.issues.values())):
                continue
            needs.extend(((1,), folder, {**item, "title": clean(item["title"]), "what": clean(item["what"])})
                         for item in items[:manager_golden.MOST])
            rest = items[manager_golden.MOST:]
            unlisted.update((folder, manager_golden.state_id(item)) for item in rest)
            if rest:
                more.append({"project": name, "kind": kind, "count": len(rest)})

    for (folder, project, board, why, read_at), main, found in zip(boards, mains, files):
        if board is PRIVATE:
            kept.add(folder)
            left_out.append({"project": project.name, "tool": tool})
            continue
        name, hold = project.name, folder in held
        projects.append({"name": name, "path": project.path, "on_hold": hold})
        if hold or why:
            kept.add(folder)
        live, issues, shown = machine.live(main), board.issues if board else {}, set()
        if board and not hold:
            # Another tool does not get what a chat of another project, which can be private, said of its plan.
            board.planned(chat_plans(main, {task["bg_id"] for task in stored
                                            if task["bg_id"] and (not tool or task["path"] == main)}))
            watch_by_obj.update((id(item), ("attach", clean(board.plans[item["ticket"]][0])))
                                for _, item in board.needs if item["kind"] == "plan")
            shown = board.asked()
            needs += [(order, folder, item) for order, item in board.needs]
            tickets += [((1, "priority:high" not in board.labels[n]), folder,
                         {"id": f"ticket:{name}#{n}", "kind": "ticket", "project": name, "ticket": n,
                          "title": clean(issues[n]["title"])}) for n in sorted(board.next - set(live))]
            approved += [f"{name}#{n}" for n in sorted(board.next.union(board.blocked))]
            waiting += [[f"{name}#{n}" for n in numbers] for numbers in board.waiting]
            startable += len(board.with_freed(board.next - set(live)) - set(live))
            unlisted |= {(folder, f"proposal#{n}") for n, names in board.labels.items() if "status:proposed" in names}
            offers += [(-(parse_iso(issues[item["ticket"]]["createdAt"]) or UNDATED).timestamp(), folder, item)
                       for item in board.proposals() if evening]

        mine = [task for task in stored if task["path"] == main]
        waits = [((0, parse_iso(task["at"])), folder, task_row(name, task)) for task in mine
                 if task["state"] == "waiting"]
        tickets += [] if hold else waits
        ends = [(task, parse_iso(task.get("ended_at"))) for task in mine if task["state"] == "ended"]
        done += [(-end.timestamp(), folder, ended_task(name, task)) for task, end in ends
                 if end and task.get("result") and end > at - RECENT]

        # A hold takes away what asks for the owner, not what runs or ran; its chats and its tasks are only counted.
        counts = {"chats": len(chats[main]["works"]), "waiting_chats": len(chats[main]["waits"]),
                  "waiting_runs": sum(map(machine.waits, live.values())), "tasks": len(waits)} if hold else {}
        counts = {key: count for key, count in counts.items() if count}
        for n, record in sorted(live.items()):
            if n in shown:
                continue
            session = machine.session(record)
            row = {**run_row(name, main, n, record, issues), "resets_at": machine.resets.get(session.get("id"))}
            if not machine.waits(record):
                watch_by_obj[id(row)] = run_watch_target(record)
                running.append(((TOOLS.index(row["tool"]), False), folder, row))
            elif not hold:
                item = waiting_run(row, session, board)
                watch_by_obj[id(item)] = run_watch_target(record)
                needs.append(((-item["frees"], parse_iso(row["started_at"]) or UNDATED), folder, item))
        if not hold:
            add_chats(name, folder, chats[main])
        add_files(name, folder, board, why, found)
        shown |= set(live)
        for n, (record, ended, how) in machine.ended(main, live).items():
            if n not in shown:
                shown.add(n)
                done.append((-parse_iso(ended).timestamp(), folder, {
                    **run_row(name, main, n, record, issues), "id": f"done:{name}#{n}", "ended_at": ended,
                    "result": clean(how) + (f", {board.state(n)}" if board else "")}))
        if board and not hold:
            asked = {n: last_asked(as_list(i["comments"]), board.login) for n, i in issues.items() if queue_on}
            tries = counted_tries(machine.records.get(main, []), asked)
            forgotten += [{"project": name, "ticket": n, "tries_used": tries.get(n, 0) >= REDISPATCH_MAX}
                          for n, names in board.labels.items() if n not in shown and "epic" not in names
                          and names & STARTED]
        if why:
            old = {"at": read_at} if board and not hold else {}     # its items are listed, as they were then
            unread.append({"project": name, "why": why, **old, **counts})
        elif hold:
            on_hold.append({"project": name, "tickets": board.active, **counts})
    others = chats[None]
    if tool:        # their folders can be private too
        others = {part: [chat for chat in found if not is_private(str(chat[0].get("cwd") or os.sep), tool)]
                  for part, found in others.items()}
    if others != chats[None]:
        kept.add("")
        left_out.append({"project": None, "tool": tool})
    add_chats(None, "", others)

    # Each sort keeps the order of the projects, and in a project that of the numbers, for equal items.
    parts = [sorted(part, key=lambda row: row[0]) for part in (needs, running, tickets, offers, done)]
    parts[3] = parts[3][:SHOWN]
    queue = manager_state.forget(closed_lines(lines, github["rows"]))
    place = place_in(queue["lines"])
    parts[2].sort(key=lambda row: place(row[2]))
    # The state knows an item by its folder and its id without the project's name.
    numbers = iter(manager_state.number([(folder, manager_golden.state_id(item) if item["kind"] in manager_golden.KINDS
                                          else item["id"].replace(f":{item['project']}#", "#", 1))
                                         for part in parts for _, folder, item in part], kept, iso(at),
                                        keep_chats=not machine.read, unlisted=unlisted))
    numbered_parts, watch_targets = [], {}
    for part in parts:
        rows = []
        for _, _, item in part:
            num = next(numbers)
            row = {"number": num, **item}
            if id(item) in watch_by_obj:
                watch_targets[num] = watch_by_obj[id(item)]
            rows.append(row)
        numbered_parts.append(rows)
    needs, running, tickets, offers, done = numbered_parts
    for item in needs:
        if item["kind"] in ("run", "chat"):
            item["command"] = f"harness-manager watch {item['number']}"
    lines_out, projects_out, rest_out = manager_state.pass_reasons(at)      # of the last pass of the queue (#921)
    for row in tickets:
        why = lines_out.get(order_name(row), projects_out.get(row["project"], rest_out))
        row["why"] = clean(why) or None
    hours = machine.ticket_hours()
    footer = {"hours": None if hours is None else round(startable * hours, 1), "workers": machine.workers(),
              "usage": manager_usage.left(at)}
    data = {"at": iso(at), "github_at": github["at"], "projects": projects, "needs_you": needs, "more": more,
            "running": running, "next": tickets, "queue_on": queue["on"], "proposals": offers, "done": done,
            "forgotten": forgotten,
            "waiting": {"count": len(waiting), "for": list(dict.fromkeys(name for names in waiting for name in names))},
            "on_hold": on_hold, "unread": unread, "unread_files": unread_files, "left_out": left_out,
            "sessions_read": machine.read, "footer": footer}
    return data, watch_targets, approved


def listing(evening=False, github=None):
    """What `harness-manager list --json` prints. The proposals are in it from EVENING on, or with `evening`. The pane
    gives the reading `github` that it has; else GitHub is read."""
    return _listing(evening=evening, github=github)[0]


def not_found(data, said):
    """The Problem `said` about an item that the list does not have, with what was not read or is left out."""
    unread = ", ".join(dict.fromkeys(row["project"] for row in data["unread"] + data["unread_files"]))
    return Problem(". ".join(filter(None, (said, unread and f"Not read: {unread}", left_out_line(data)))))


def row_of(data, number):
    """The row with this number; Problem without one."""
    row = next((row for key in ("needs_you", "running", "next", "proposals", "done") for row in data[key]
                if row["number"] == number), None)
    if row is None:
        raise not_found(data, f"no item of the list has the number {number}")
    return row


def watch_target(number):
    """Resolve the watchable worker target behind `number` via `listing()`, preserving privacy filtering.
    Returns `("attach", session_id)` or `("tail", log_path)`; raises `Problem` for any non-watchable or unknown item."""
    data, targets, _ = _listing()
    if number in targets:
        return targets[number]
    raise Problem(f"item {number} ({row_of(data, number)['kind']}) is not a running or waiting worker")


def age(stamp, at):
    """How long before `at` the stamp was: `12 min`, `3 h` or `4 days`."""
    minutes = max(0, int((at - (parse_iso(stamp) or at)).total_seconds())) // 60
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h" if minutes < 2880 else f"{minutes // 1440} days"


def clock(stamp, at):
    """The time of the stamp on this Mac's clock, with the date when that is not the day of `at`."""
    when = parse_iso(stamp).astimezone()
    return f"{when:%H:%M}" if when.date() == at.astimezone().date() else f"{when:%b} {when.day}, {when:%H:%M}"


def line_of(row, *facts):
    """The one line of a row: its number, where it is, its title and the facts about it."""
    n = row["ticket"] or row.get("pr")
    where = f"{row['project']} #{n}" if n else f"{row['project'] or 'no project'}, {row['kind']}"
    parts = (f"{row['number']:>2}", where, shortened(row["title"], WIDTH), ", ".join(filter(None, facts)))
    return "  ".join(filter(None, parts))


def running_line(row, at):
    stage = row["stage"]
    if stage:
        verb = {"pass": "passed", "fail": "failed"}.get(stage["result"], stage["result"])
        stage = f"{stage['stage']} {verb} {age(stage['at'], at)} ago"
    return line_of(row, row["started_at"] and f"started {age(row['started_at'], at)} ago", stage,
                   row["resets_at"] and f"usage limit until {clock(row['resets_at'], at)}")


def display_width(text):
    """Columns of a terminal that `text` takes."""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def collapsed(heading, more, columns=None):
    """One-line summary of a section with no room for items, keeping `N more` visible within `columns`."""
    label, tail = heading or "Notes", f"{more} more" if more else "nothing"
    line = f"{label}: {tail}"
    if columns is None or display_width(line) <= columns:
        return line
    suffix = f": {tail}"
    room = columns - display_width(suffix)
    return cut(label, room) + suffix if room >= 2 else cut(tail, columns)


def section(heading, blocks, most=None, room=None, columns=None):
    """The lines of a section: its heading and its first items, each a block of lines, at most `most` of them and in at
    most `room` lines; then how many more there are. The notes below the list have no heading."""
    shown = blocks[:most]
    while True:
        more = len(blocks) - len(shown)
        lines = [heading] * bool(heading) + [line for block in shown for line in block]
        lines += [f"    {more} more"] if more else []
        if not shown or room is None or len(lines) <= room:
            break
        shown.pop()
    return lines if shown else [collapsed(heading, more, columns)]


def note_reserve(rows):
    """Lines reserved for notes: every `Not read` warning (plus an overflow line when more follow), at least two."""
    unread = sum(1 for row in rows if row[0].startswith("Not read"))
    need = unread + (1 if len(rows) > unread else 0)
    return min(len(rows), max(2, need))


def fitted(parts, room, columns=None):
    """The sections (as section() takes them) in at most `room` lines. The first item is always there. Each section that
    is not empty has a line, the notes reserve room for every `Not read` line (at least two), and what is left goes to
    the first sections."""
    needs = parts[0][1]
    first = [needs[0][:max(1, room - 2)], *needs[1:]] if needs else []
    parts = [("Needs you", first, None), *(part for part in parts[1:] if part[1])]
    lines, least = [], len(first[0]) + 2 if first else 1
    for i, (heading, blocks, most) in enumerate(parts):
        later = sum(1 if name else note_reserve(rows) for name, rows, _ in parts[i + 1:])
        left = room - len(lines)
        if left > 0:
            lines += section(heading, blocks, most, max(left - later, min(left, least)), columns=columns)
        least = 1
    return lines


def cut(line, columns):
    """The line, or its start and `…`, in at most `columns` columns of a terminal, where some characters take two."""
    ends = list(itertools.accumulate(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in line))
    if columns is None or not ends or ends[-1] <= columns:
        return line
    return line[:sum(end < columns for end in ends)] + "…"


def footer_lines(data, columns):
    """The work that is left, the workers and the age of the GitHub data; then what is left of the subscriptions. No
    part is broken over two lines."""
    at, hours, workers = parse_iso(data["at"]), data["footer"]["hours"], data["footer"]["workers"]
    work = ["Hours of work: cannot tell yet, fewer than three runs ended ok" if hours is None
            else f"{hours:g} hour{'' if hours == 1 else 's'} of work for one worker",
            f"{workers['used']} of {workers['max']} workers", f"GitHub read {age(data['github_at'], at)} ago"]
    usage = [f"{tool.capitalize()} {row['left']}% ({age(row['at'], at)} ago)"
             for tool, row in data["footer"]["usage"].items()]
    lines = []
    for parts in (work, [f"Left: {usage[0]}", *usage[1:]] if usage else []):
        lines += parts[:1]
        for part in parts[1:]:
            if columns is None or len(lines[-1]) + 3 + len(part) <= columns:
                lines[-1] += f" · {part}"
            else:
                lines.append(part)
    return lines


def left_out_line(data):
    """The one line that names what a listing left out for the tool that asked; "" when that is nothing."""
    if not data["left_out"]:
        return ""
    tool = data["left_out"][0]["tool"]
    names = ", ".join(row["project"] or "chats in no project" for row in data["left_out"])
    return (f"Left out: {names}. {PROVIDER_NAMES[tool]} may not have the data without {DATA_OPT_INS[tool]}=allow in "
            "the project's committed settings")


def render(data, room=None, columns=None, notes=()):
    """The text of a listing, with `notes` of the caller below it; the pane's has at most `room` lines of `columns`."""
    at = parse_iso(data["at"])
    needs = []
    for item in data["needs_you"]:
        if item["kind"] == "question":
            advice = f"Suggested: {item['suggestion']}" if item["suggestion"] else "No suggestion."
            advice += f" Answer in a comment: {item['url']}"
        else:
            advice = f"Suggested: {item['suggestion'].replace('yes: ', 'yes, ', 1)} ({item['command']})"
        outcome = f"A yes {item['yes']}." if item["yes"] else f"Your answer lets #{item['ticket']} go on."
        # A yes to a finding, a pattern or a page starts nothing yet, so the command is all there is to say.
        last = [] if item["kind"] in manager_golden.KINDS else [f"    {outcome} Frees {item['frees']}."]
        n = item["pr"] or item["ticket"]
        where = f"{item['project']} #{n}" if n else item["project"] or "no project"
        needs.append([f"{item['number']:>2}  {item['kind']}  {where}  {item['title']}: "
                      f"{shortened(item['what'], WIDTH)}", f"    {advice}", *last])
    running = []
    for tool in TOOLS:
        rows = [[running_line(row, at)] for row in data["running"] if row["tool"] == tool]
        if rows:
            rows[0].insert(0, f"  {tool.capitalize()}")
        running += rows
    following = [[line_of(row, shortened(row["why"] or "", WIDTH))] for row in data["next"]]
    parts = [("Needs you", needs, None), ("Running", running, None),
             (f"Next, queue {'on' if data['queue_on'] else 'off'}", following, SHOWN)]
    offers = []
    for row in data["proposals"]:
        line = line_of(row, row["command"])
        if columns and len(line) > columns:     # the title gives way to the command, which he has to type
            title = shortened(row["title"], WIDTH)
            line = line_of({**row, "title": shortened(title, max(20, len(title) + columns - len(line)))},
                           row["command"])
        offers.append([line])
    parts += [("Proposals, each with the command that approves it", offers, None)] if offers else []
    parts.append(("Done in the last 24 hours", [
        [line_of(row, shortened(row["result"], WIDTH), f"{age(row['ended_at'], at)} ago")] for row in data["done"]],
        SHOWN))
    waiting, rest = data["waiting"], []
    for row in data["more"]:
        word, command = manager_golden.COUNTED[row["kind"]]
        rest.append(f"Needs you too: {row['project']}, {counted(row['count'], word)} (`{command}` in the project)")
    if waiting["count"]:
        rest.append(f"Waiting: {counted(waiting['count'], 'ticket')}, for {', '.join(waiting['for'])}")
    if data["forgotten"]:
        names = [f"{row['project']}#{row['ticket']}"
                 + (f" (its tries are used up: /harness:work {row['ticket']})" if row["tries_used"] else "")
                 for row in data["forgotten"]]
        rest.append(f"Without a run: {counted(len(names), 'ticket')} in progress or in review, {', '.join(names)}")

    def also(row):
        """What else the line of a project on hold counts."""
        return "".join(f", {counted(row[key], word)}"
                       for key, word in (("chats", "chat"), ("waiting_chats", "waiting chat"),
                                         ("waiting_runs", "waiting run"), ("tasks", "stored task")) if key in row)
    rest += [f"On hold: {row['project']}, {counted(row['tickets'], 'ticket')}{also(row)}" for row in data["on_hold"]]
    held = {project["name"] for project in data["projects"] if project["on_hold"]}
    unread = [f"Not read: {row['project']}{' (on hold)' if row['project'] in held else ''}{also(row)}"
              + (f", so its items are {age(row['at'], at)} old" if "at" in row else "") + f": {row['why']}"
              for row in data["unread"]]
    unread += [f"Not read: {row['project']}, {manager_golden.FILES[row['kind']]}: {row['why']}"
               for row in data["unread_files"]]
    if not data["sessions_read"]:
        unread.append("Not read: Claude's sessions, so no chat is listed, and a run counts as running until its record "
                      "is closed")
    rest += [*unread, *filter(None, [left_out_line(data)]), *notes]
    foot, last = footer_lines(data, columns), ("", [[line] for line in rest], None)
    lines = [line for part in [*parts, last][:None if rest else -1]
             for line in [*section(*part, columns=columns), ""]] + foot
    if room is not None and len(lines) > room:
        last[1].sort(key=lambda note: not note[0].startswith("Not read"))       # those first where not all of them fit
        lines = (fitted([*parts, last], room - len(foot), columns=columns) + foot)[:room]
    return "\n".join(cut(line, columns) for line in lines)


def full_text(row, path, chat):
    """The whole text behind a row of the list, whose project is in the folder `path`. For a question, a parking and an
    `ops` ticket that is the owner's newest such comment, for any other ticket, or without that comment, its body. A
    pull request without a ticket has its own body, a stored task its words, a plan the last answer of its `chat`, or
    its body without one. The text of a finding, a pattern and a golden page comes from manager_golden.py."""
    if row["kind"] in manager_golden.KINDS:
        return manager_golden.text(row, path)
    if row["kind"] == "task":
        return row["title"]
    if row["kind"] == "chat":
        return last_answer(row["id"].split("chat:")[1].split(":")[0])[2]
    said = last_answer(chat)[2] if row["kind"] == "plan" else ""
    if said:
        return said
    n = row["ticket"] or row["pr"]
    issue = Issues(Rest(path)).view(n, "body,labels")
    if issue is None:
        raise Problem(f"GitHub gave no text for {row['project']} #{n}")
    start = {"question": NEEDS_INPUT, "parked": PARKED}.get(row["kind"], RESULTS)
    if start != RESULTS or "ops" in label_names(issue):
        login, comments = fetch(path, [n])
        for c in reversed(comments[n]):
            if is_question(c, login) if start == NEEDS_INPUT else (
                    author_login(c) == login.casefold() and c["body"].lstrip().startswith(start)):
                return c["body"].replace(MARKER, "")
    return issue["body"]


def show(number):
    """What `harness-manager show` prints: (the text behind the number, the line about what was left out or "")."""
    data, targets, _ = _listing()
    row = row_of(data, number)
    # Two projects can have one name, so the folder is the one that the number belongs to.
    _, chat = targets.get(number, (None, None))
    text = "\n".join(clean_lines(full_text(row, manager_state.folder_behind(number), chat))).strip("\n")
    return f"{line_of(row).strip()}\n\n{text or 'It has no text.'}", left_out_line(data)
