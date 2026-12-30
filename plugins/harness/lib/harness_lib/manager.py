"""The list behind `harness-manager list` (#923): what needs the owner and what is next, over all registered projects.

Two gh calls for each project (CALLS), all projects side by side, each within BUDGET seconds. Board sorts one
project's answers; listing() puts the projects together and numbers the items (manager_state.py), which is what
`--json` prints; render() makes the text of it. GitHub is only read. Contract: docs/contracts/bin-tools.md,
harness-manager.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import datetime as dt
import re
import shlex
import threading
import time

from harness_lib import manager_state
from harness_lib.bugs import UNWRITABLE, counted
from harness_lib.cli import Problem, warn
from harness_lib.gh import GhBatch, gh_binary, gh_exe
from harness_lib.owner_comments import author_login, is_question, question_text, replies_since
from harness_lib.pr_core import PARKED, TICKET_BRANCH
from harness_lib.registry import load_registry
from harness_lib.reviews import shortened
from harness_lib.text import as_list, first_line, one_line, parse_iso
from harness_lib.work_core import ANSI_RE, MANUAL_LAND, iso, now
from harness_lib.work_dispatch import _watchdog_repo as registered_repo

BUDGET = 10         # seconds for one project's git and gh calls
NEXT_SHOWN = 10     # Next in the text; the JSON has all
WIDTH = 160         # a longer reason or question is cut in the text
ACTIVE = ("status:ready", "status:blocked", "status:needs-input")   # what is counted of a project on hold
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


def clean(text):
    """`text` on one line, without escape sequences and control characters."""
    return one_line(UNWRITABLE.sub("", one_line(ANSI_RE.sub("", str(text or "")))))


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
    it waits for) and `active` (how many tickets are approved, parked or wait for an answer)."""

    def __init__(self, project, pages, prs):
        self.name, self.path, self.needs = project.name, project.path, []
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
            self.finished(n, names, self.issues[n]["subIssuesSummary"])
        for pr in prs:
            self.pull(pr)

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
        """Add an item about `thing`, an issue or a pull request. `since`: when it was asked or parked, a part of its
        id; without it the item is as old as its ticket."""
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
        return Board(project, *batch.results())
    finally:
        batch.close()


def read_all(projects):
    """[(project, its Board, None when it is left out, or the reason why it could not be read)], side by side."""
    gh, found = gh_binary(), {}

    def read(i, project):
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
    return [(project, found.get(i, f"timed out after {BUDGET} s")) for i, project in enumerate(projects)]


def folders_on_hold():
    """The folders on hold. A damaged holds.json does not stop the list: every project is shown, with a warning."""
    try:
        return manager_state.holds()
    except Problem as err:
        warn("harness-manager", f"{err}; until then no project counts as on hold")
        return set()


def listing():
    """What `harness-manager list --json` prints."""
    at = iso(now())
    projects, needs, tickets, waiting, on_hold, unread = [], [], [], [], [], []
    kept = set()        # the folders whose items keep their numbers although they are not listed
    boards, held = read_all(load_registry()), folders_on_hold()
    for project, board in boards:
        if board is None:
            continue
        folder = manager_state.folder_of(project)
        projects.append({"name": project.name, "path": project.path, "on_hold": folder in held})
        if isinstance(board, str):
            kept.add(folder)
            unread.append({"project": project.name, "why": board})
            continue
        if folder in held:
            kept.add(folder)
            on_hold.append({"project": project.name, "tickets": board.active})
            continue
        needs += [(order, folder, item) for order, item in board.needs]
        tickets += [("priority:high" not in board.labels[n], folder,
                     {"id": f"ticket:{project.name}#{n}", "kind": "ticket", "project": project.name, "ticket": n,
                      "title": clean(board.issues[n]["title"])}) for n in sorted(board.next)]
        waiting += [[f"{project.name}#{n}" for n in numbers] for numbers in board.waiting]
    # Both sorts keep the order of the projects, and in a project that of the numbers, for equal items.
    rows = [row[1:] for part in (needs, tickets) for row in sorted(part, key=lambda row: row[0])]
    # The state knows an item by its folder and its id without the project's name.
    numbers = manager_state.number([(folder, item["kind"] + item["id"][len(f"{item['kind']}:{item['project']}"):])
                                    for folder, item in rows], kept, at)
    rows = [{"number": number, **item} for number, (_, item) in zip(numbers, rows)]
    return {"at": at, "projects": projects, "needs_you": rows[:len(needs)], "next": rows[len(needs):],
            "waiting": {"count": len(waiting), "for": list(dict.fromkeys(name for names in waiting for name in names))},
            "on_hold": on_hold, "unread": unread}


def render(data):
    """The text of a listing."""
    lines = ["Needs you" + ("" if data["needs_you"] else ": nothing")]
    for item in data["needs_you"]:
        if item["kind"] == "question":
            advice = f"Suggested: {item['suggestion']}" if item["suggestion"] else "No suggestion."
            advice += f" Answer in a comment: {item['url']}"
        else:
            advice = f"Suggested: {item['suggestion'].replace('yes: ', 'yes, ', 1)} ({item['command']})"
        outcome = f"A yes {item['yes']}." if item["yes"] else f"Your answer lets #{item['ticket']} go on."
        lines += [f"{item['number']:>2}  {item['kind']}  {item['project']} #{item['pr'] or item['ticket']}  "
                  f"{item['title']}: {shortened(item['what'], WIDTH)}",
                  f"    {advice}", f"    {outcome} Frees {item['frees']}."]
    lines += ["", "Next" + ("" if data["next"] else ": nothing")]
    lines += [f"{item['number']:>2}  {item['project']} #{item['ticket']}  {item['title']}"
              for item in data["next"][:NEXT_SHOWN]]
    if len(data["next"]) > NEXT_SHOWN:
        lines.append(f"    {len(data['next']) - NEXT_SHOWN} more")
    waiting, rest = data["waiting"], []
    if waiting["count"]:
        rest.append(f"Waiting: {counted(waiting['count'], 'ticket')}, for {', '.join(waiting['for'])}")
    rest += [f"On hold: {row['project']}, {counted(row['tickets'], 'ticket')}" for row in data["on_hold"]]
    held = {project["name"] for project in data["projects"] if project["on_hold"]}
    rest += [f"Not read: {row['project']}{' (on hold)' if row['project'] in held else ''}: {row['why']}"
             for row in data["unread"]]
    return "\n".join(lines + ([""] + rest if rest else []))
