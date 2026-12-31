"""The list behind `harness-manager list` (#923, #914): what needs the owner, what runs, what is next and what is done,
over all registered projects; and the full text behind one of its numbers, `harness-manager show` (#926).

Two gh calls for each project (CALLS), all projects side by side, each within BUDGET seconds. Board sorts one
project's answers; manager_runs.py knows the runs and the chats on this Mac. listing() puts the projects together and
numbers the items (manager_state.py), which is what `--json` prints; render() makes the text of it. show() lists again
and reads the text of the one item. GitHub is only read. Contract: docs/contracts/bin-tools.md, harness-manager.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shlex
import threading
import time

from harness_lib import manager_state
from harness_lib.autoland import git_call
from harness_lib.bugs import UNWRITABLE, counted
from harness_lib.cli import Problem, warn
from harness_lib.drivers import DATA_OPT_INS, PROVIDER_NAMES, active_cli, data_refusal
from harness_lib.gh import GhBatch, gh_binary, gh_exe
from harness_lib.issues import Issues, Rest
from harness_lib.manager_runs import Machine, last_answer, ticket_record
from harness_lib.merge_rule import main_env
from harness_lib.owner_comments import (MARKER, NEEDS_INPUT, author_login, fetch, is_question, question_text,
                                        replies_since)
from harness_lib.paths import canonical_path
from harness_lib.pr_core import PARKED, TICKET_BRANCH
from harness_lib.registry import load_registry
from harness_lib.repo import main_checkout
from harness_lib.reviews import shortened
from harness_lib.text import as_list, first_line, one_line, parse_iso
from harness_lib.work_core import ANSI_RE, MANUAL_LAND, REDISPATCH_MAX, iso, now
from harness_lib.work_dispatch import _watchdog_repo as registered_repo
from harness_lib.work_runs import Agents, counted_tries, epoch_time, is_codex, is_gemini

BUDGET = 10         # seconds for one project's git and gh calls
SHOWN = 10          # rows of Next and of Done in the text; the JSON has all
WIDTH = 160         # a longer reason, question or title is cut in the text
TOOLS = ("claude", "codex", "gemini")                               # the order of Running
ACTIVE = ("status:ready", "status:blocked", "status:needs-input")   # what is counted of a project on hold
STARTED = {"status:in-progress", "status:in-review"}                # forgotten when no section shows the ticket
UNDATED = dt.datetime.max.replace(tzinfo=dt.timezone.utc)   # an item of unknown age comes last
# Without the label events, which say since when a label is there: with them a project of 300 open issues needs about
# 10 seconds, without them 6.
QUERY = """query($owner: String!, $name: String!, $endCursor: String) {
  viewer { login }
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, first: 100, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url createdAt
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
    checkout. A ticket has at most one item: what it asks, else its pull request, else its close."""

    def __init__(self, project, main, pages, prs):
        self.name, self.path, self.main, self.needs = project.name, project.path, main, []
        self.login = pages[0]["data"]["viewer"]["login"].casefold()
        self.issues = {i["number"]: i for page in pages for i in page["data"]["repository"]["issues"]["nodes"]}
        self.labels = {n: label_names(self.issues[n]) for n in sorted(self.issues)}
        blockers = {n: [b["number"] for b in as_list(self.issues[n]["blockedBy"]) if b["state"] == "OPEN"]
                    for n, names in self.labels.items() if "status:ready" in names and "epic" not in names}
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

    def frees(self, ticket):
        """How many approved tickets have no open blocker left once `ticket` closes, and then each of them in turn."""
        closed, before = {ticket}, 0
        while len(closed) > before:
            before = len(closed)
            closed |= {n for n, numbers in self.blocked.items() if closed.issuperset(numbers)}
        return len(closed) - 1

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
            "suggestion": "yes: open it", "command": f"claude attach {clean(session['id'])}", "follow_ups": [],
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
            "suggestion": "yes: open it", "command": f"claude attach {clean(session['id'])}", "follow_ups": [],
            "yes": "opens the chat, where you answer it", "frees": 0}
    return (0, at or parse_iso(row["started_at"]) or UNDATED), item


def ended_chat(row, session, end):
    """The row of Done of a chat that ended at `end`: its result is the first line of its last answer, else its
    state."""
    lines = filter(None, map(clean, clean_lines(last_answer(str(session["id"]))[2])))
    return {**row, "id": f"done:{row['id']}", "ended_at": iso(end), "result": next(lines, clean(session["state"]))}


def listing():
    """What `harness-manager list --json` prints."""
    at, registry, agents, tool = now(), load_registry(), Agents(), active_cli()
    tool = tool if tool in DATA_OPT_INS else None       # the outside tool that reads what this prints
    asking = threading.Thread(target=agents.get, args=(True,))      # Claude is asked beside GitHub
    asking.start()
    found, held = read_all(registry, tool), folders_on_hold()
    asking.join()
    machine = Machine(agents)
    boards = [(project, manager_state.folder_of(project), board) for project, board in found if board is not None]
    mains = [board.main if isinstance(board, Board) else canonical_path(folder) for _, folder, board in boards]
    chats = machine.chats(mains)

    projects, waiting, forgotten, on_hold, unread, left_out = [], [], [], [], [], []
    needs, running, tickets, done = [], [], [], []      # each row as (what it is sorted by, its folder, itself)
    kept = set()        # the folders whose items keep their numbers although they are not listed

    def add_chats(name, folder, found):
        """List the chats of a project, or those in no project."""
        for session, _ in found["works"]:
            running.append(((0, True), folder, chat_row(name, session, machine.resets.get(session["id"]))))
        for session, _ in found["waits"]:
            order, item = waiting_chat(chat_row(name, session, None), session)
            needs.append((order, folder, item))
        for session, end in found["ended"]:
            done.append((-end.timestamp(), folder, ended_chat(chat_row(name, session, None), session, end)))

    for (project, folder, board), main in zip(boards, mains):
        if board is PRIVATE:
            kept.add(folder)
            left_out.append({"project": project.name, "tool": tool})
            continue
        name, hold, why = project.name, folder in held, board if isinstance(board, str) else None
        board = None if why else board
        projects.append({"name": name, "path": project.path, "on_hold": hold})
        if hold or why:
            kept.add(folder)
        live, issues, shown = machine.live(main), board.issues if board else {}, set()
        if board and not hold:
            shown = board.asked()
            needs += [(order, folder, item) for order, item in board.needs]
            tickets += [("priority:high" not in board.labels[n], folder,
                         {"id": f"ticket:{name}#{n}", "kind": "ticket", "project": name, "ticket": n,
                          "title": clean(issues[n]["title"])}) for n in sorted(board.next - set(live))]
            waiting += [[f"{name}#{n}" for n in numbers] for numbers in board.waiting]

        # A hold takes away what asks for the owner, not what runs or ran; its chats are only counted.
        counts = {"chats": len(chats[main]["works"]), "waiting_chats": len(chats[main]["waits"]),
                  "waiting_runs": sum(map(machine.waits, live.values()))} if hold else {}
        counts = {key: count for key, count in counts.items() if count}
        for n, record in sorted(live.items()):
            if n in shown:
                continue
            session = machine.session(record)
            row = {**run_row(name, main, n, record, issues), "resets_at": machine.resets.get(session.get("id"))}
            if not machine.waits(record):
                running.append(((TOOLS.index(row["tool"]), False), folder, row))
            elif not hold:
                item = waiting_run(row, session, board)
                needs.append(((-item["frees"], parse_iso(row["started_at"]) or UNDATED), folder, item))
        if not hold:
            add_chats(name, folder, chats[main])
        shown |= set(live)
        for n, (record, ended, how) in machine.ended(main, live).items():
            if n not in shown:
                shown.add(n)
                done.append((-parse_iso(ended).timestamp(), folder, {
                    **run_row(name, main, n, record, issues), "id": f"done:{name}#{n}", "ended_at": ended,
                    "result": clean(how) + (f", {board.state(n)}" if board else "")}))
        if board and not hold:
            tries = counted_tries(machine.records.get(main, []))
            forgotten += [{"project": name, "ticket": n, "tries_used": tries.get(n, 0) >= REDISPATCH_MAX}
                          for n, names in board.labels.items() if n not in shown and "epic" not in names
                          and names & STARTED]
        if why:
            unread.append({"project": name, "why": why, **counts})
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
    parts = [sorted(part, key=lambda row: row[0]) for part in (needs, running, tickets, done)]
    # The state knows an item by its folder and its id without the project's name.
    numbers = iter(manager_state.number([(folder, item["id"].replace(f":{item['project']}#", "#", 1))
                                         for part in parts for _, folder, item in part], kept, iso(at),
                                        keep_chats=not machine.read))
    needs, running, tickets, done = [[{"number": next(numbers), **item} for _, _, item in part] for part in parts]
    return {"at": iso(at), "projects": projects, "needs_you": needs, "running": running, "next": tickets,
            "done": done, "forgotten": forgotten,
            "waiting": {"count": len(waiting), "for": list(dict.fromkeys(name for names in waiting for name in names))},
            "on_hold": on_hold, "unread": unread, "left_out": left_out, "sessions_read": machine.read}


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
    where = f"{row['project']} #{n}" if n else f"{row['project'] or 'no project'}, chat"
    parts = (f"{row['number']:>2}", where, shortened(row["title"], WIDTH), ", ".join(filter(None, facts)))
    return "  ".join(filter(None, parts))


def running_line(row, at):
    stage = row["stage"]
    if stage:
        verb = {"pass": "passed", "fail": "failed"}.get(stage["result"], stage["result"])
        stage = f"{stage['stage']} {verb} {age(stage['at'], at)} ago"
    return line_of(row, row["started_at"] and f"started {age(row['started_at'], at)} ago", stage,
                   row["resets_at"] and f"usage limit until {clock(row['resets_at'], at)}")


def first_rows(lines):
    """The first SHOWN of `lines`, then how many more there are."""
    return lines[:SHOWN] + ([f"    {len(lines) - SHOWN} more"] if len(lines) > SHOWN else [])


def left_out_line(data):
    """The one line that names what a listing left out for the tool that asked; "" when that is nothing."""
    if not data["left_out"]:
        return ""
    tool = data["left_out"][0]["tool"]
    names = ", ".join(row["project"] or "chats in no project" for row in data["left_out"])
    return (f"Left out: {names}. {PROVIDER_NAMES[tool]} may not have the data without {DATA_OPT_INS[tool]}=allow in "
            "the project's committed settings")


def render(data):
    """The text of a listing."""
    at = parse_iso(data["at"])
    lines = ["Needs you" + ("" if data["needs_you"] else ": nothing")]
    for item in data["needs_you"]:
        if item["kind"] == "question":
            advice = f"Suggested: {item['suggestion']}" if item["suggestion"] else "No suggestion."
            advice += f" Answer in a comment: {item['url']}"
        else:
            advice = f"Suggested: {item['suggestion'].replace('yes: ', 'yes, ', 1)} ({item['command']})"
        outcome = f"A yes {item['yes']}." if item["yes"] else f"Your answer lets #{item['ticket']} go on."
        n = item["pr"] or item["ticket"]
        where = f"{item['project']} #{n}" if n else item["project"] or "no project"
        lines += [f"{item['number']:>2}  {item['kind']}  {where}  {item['title']}: {shortened(item['what'], WIDTH)}",
                  f"    {advice}", f"    {outcome} Frees {item['frees']}."]
    lines += ["", "Running" + ("" if data["running"] else ": nothing")]
    for tool in TOOLS:
        rows = [running_line(row, at) for row in data["running"] if row["tool"] == tool]
        lines += [f"  {tool.capitalize()}", *rows] if rows else []
    lines += ["", "Next" + ("" if data["next"] else ": nothing"), *first_rows([line_of(row) for row in data["next"]])]
    lines += ["", "Done in the last 24 hours" + ("" if data["done"] else ": nothing")]
    lines += first_rows([line_of(row, shortened(row["result"], WIDTH), f"{age(row['ended_at'], at)} ago")
                         for row in data["done"]])
    waiting, rest = data["waiting"], []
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
                                         ("waiting_runs", "waiting run")) if key in row)
    rest += [f"On hold: {row['project']}, {counted(row['tickets'], 'ticket')}{also(row)}" for row in data["on_hold"]]
    held = {project["name"] for project in data["projects"] if project["on_hold"]}
    rest += [f"Not read: {row['project']}{' (on hold)' if row['project'] in held else ''}{also(row)}: {row['why']}"
             for row in data["unread"]]
    if not data["sessions_read"]:
        rest.append("Not read: Claude's sessions, so no chat is listed, and a run counts as running until its record "
                    "is closed")
    rest += filter(None, [left_out_line(data)])
    return "\n".join(lines + ([""] + rest if rest else []))


def full_text(row, path):
    """The whole text behind a row of the list, whose project is in the folder `path`. For a question, a parking and an
    `ops` ticket that is the owner's newest such comment, for any other ticket, or without that comment, its body. A
    pull request without a ticket has its own body."""
    if row["kind"] == "chat":
        return last_answer(row["id"].split("chat:")[1].split(":")[0])[2]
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
    data = listing()
    note = left_out_line(data)
    row = next((row for key in ("needs_you", "running", "next", "done") for row in data[key]
                if row["number"] == number), None)
    if row is None:
        unread = ", ".join(row["project"] for row in data["unread"])
        raise Problem(". ".join(filter(None, (f"no item of the list has the number {number}",
                                              unread and f"Not read: {unread}", note))))
    # Two projects can have one name, so the folder is the one that the number belongs to.
    text = "\n".join(clean_lines(full_text(row, manager_state.folder_behind(number)))).strip("\n")
    return f"{line_of(row).strip()}\n\n{text or 'It has no text.'}", note
