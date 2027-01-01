"""Fixtures of the harness-manager suite (test_manager_*.py): what GitHub answers for each registered project, and the
tool run at a chosen time.

A project's GitHub is the two calls the list makes (#923): the page(s) of open issues with their comments, from
`issue` and the builders on top of it (`ready`, `asking`, `parked`, ...), and the open pull requests (`pull_request`).
`ManagerTest.github` puts both in front of the project's scenario. The comment bodies are written out as
`harness-board needs-input` and `harness-board park` post them, evidence and reply line included.

Each test's first run of the tool is a real process, its further runs are in this process
(gitrepo_support.run_in_process); `start` is always a process of its own. A module that uses ManagerTest imports
setUpModule and tearDownModule with it.

The tool keeps its state (#924) in `ManagerTest.state`, in the test's own home, so the calls of one test share it.

What runs on this machine (#914): `run_of` and `ended_run` write the run records and `ticket_record` a ticket's record,
all at times relative to NOW (`ago`, `ahead`). `sessions` sets what `claude agents` lists from now on, from `chat`,
`by_hand` and `session_of` (the session of a run); `limited` writes the transcript of a session on a usage limit, and
`transcript` any other (#926), from `answered`, `tool_result`, `typed` (#917) and work_support's `prompted`.

What `show` reads (#926): `github` serves each open issue through REST too, as harness_lib.issues reads it, and the
issues `closed` through REST alone. `tool_env` holds what the session that runs the tool adds to its environment.
The committed settings that say whether a project is private cannot be read after `damage_settings`, where git itself
fails, or inside `git_fails`, where git gives no answer.

The stored tasks (#917) are TasksTest's, with WATCHED_CLAUDE in front of the fake `claude`. Where one tool must read on
GitHub what another one wrote (#942), `live_github` takes the place of `github`, and `statuses` reads it.
QueueTest adds the owner's order and the ticks of the watchdog (#940, #944), and a role that runs (`live_role`).
SlotsTest adds how long a worker has written nothing (#922), and the `notifications` that a fake terminal-notifier got.

The subscriptions (#915): HARNESS_MANAGER_USAGE=off starts no reading of them, so that no process outlives a test. Only
test_manager_watch.py reads them, from fakes of its own.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import unicodedata
from unittest import mock

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fakegh  # noqa: E402
from gitrepo_support import run_in_process  # noqa: E402
from test_work_watchdog import FAKE_NOTIFY  # noqa: E402
from work_support import (  # noqa: E402
    BINS, MARK, SH, ProjectsTest, after_turn, executable, limited_transcript, read_text, routed_bins, setUpModule,
    sha12, tearDownModule, usage_limit_refusal, write)

__all__ = ["setUpModule", "tearDownModule"]

MANAGER = os.path.join(os.path.dirname(HERE), "bin", "harness-manager")
BOARD = os.path.join(os.path.dirname(HERE), "bin", "harness-board")
NOW = "2026-12-31T09:00:00Z"
ZONE = "America/New_York"       # where this Mac is in the tests: in winter five hours behind UTC
OWNER = "owner"                 # viewer.login: the account gh is logged in with
STRANGER = "stranger"
BOT = "github-actions"          # the deploy guard's login, as GraphQL names it
CREATED = "2026-12-01T08:00:00Z"
AT = "2026-12-30T08:00:00Z"     # when a question was asked or a ticket was parked, unless a test says
# The end of a failed run's output. It names a ticket that is no follow-up, and it "recommends" something.
EVIDENCE = "FAIL: test_import (#99)\nnotice: we recommend that you upgrade pip.\nTimeoutError: 30 s"
PR_FIELDS = {"number", "title", "isDraft", "labels", "headRefName", "author"}
ISSUE_FIELDS = ("viewer", "number", "title", "url", "createdAt", "labels", "blockedBy", "subIssuesSummary", "comments")
KINDS = ("question", "parked", "pr", "close", "run", "chat", "plan", "finding", "pattern", "golden")
SECTIONS = ("Needs you", "Running", "Next", "Done")
PLAN = "/harness:plan --no-interview "
DARK, SORT = "add a dark mode", "sort the exports by date"      # the words of two tasks
PLANNER = "c0000071"            # the chat of a task that the manager started

# In front of the routed fake `claude`. Each `agents` and `--bg` call adds one line to <FAKECLAUDE_LOG>.watched: whether
# another process held the dispatch lock then ("held", "free", or "none" before the lock is there), and the files of the
# stored tasks. The call that FAKECLAUDE_FAIL names fails. With FAKECLAUDE_TOGETHER=N, `agents` answers once N processes
# have asked (or after five seconds), so that none of them has seen what another one starts. Every session that starts
# has an id of its own: c0000001, c0000002, ... With FAKECLAUDE_LIST_STARTED, `agents` lists each of them as working from
# its start on, unless FAKECLAUDE_AGENTS says otherwise. With FAKECLAUDE_GATE, no session starts before that file is there
# (or twenty seconds are over); <FAKECLAUDE_GATE>.reached says that one waits.
WATCHED_CLAUDE = """#!{python} -IS
import fcntl, glob, json, os, sys, time
argv, log, home = sys.argv[1:], os.environ["FAKECLAUDE_LOG"], os.path.join(os.environ["HOME"], ".claude", "harness")
call = "agents" if argv[:1] == ["agents"] else "--bg" if "--bg" in argv else None
if call:
    lock = "none"
    if os.path.exists(os.path.join(home, "dispatch.lock")):
        with open(os.path.join(home, "dispatch.lock"), "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock = "free"
            except BlockingIOError:
                lock = "held"
    tasks = {{}}
    for path in glob.glob(os.path.join(home, "manager", "tasks", "*.json")):
        with open(path, encoding="utf-8") as fh:
            tasks[os.path.basename(path)] = fh.read()
    with open(log + ".watched", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"call": call, "lock": lock, "tasks": tasks}}) + "\\n")
    if os.environ.get("FAKECLAUDE_FAIL") == call:
        sys.exit("Error: the supervisor is not reachable")
gate = os.environ.get("FAKECLAUDE_GATE")
if call == "--bg" and gate:
    open(gate + ".reached", "a").close()
    end = time.monotonic() + 20
    while not os.path.exists(gate) and time.monotonic() < end:
        time.sleep(0.01)
together = int(os.environ.get("FAKECLAUDE_TOGETHER") or 0)
if call == "agents" and together:
    open(log + ".asked.%d" % os.getppid(), "a").close()
    end = time.monotonic() + 5
    while len(glob.glob(glob.escape(log) + ".asked.*")) < together and time.monotonic() < end:
        time.sleep(0.01)
if call == "agents" and os.environ.get("FAKECLAUDE_LIST_STARTED"):
    rows = json.loads(os.environ.get("FAKECLAUDE_AGENTS") or "[]")
    listed = [row.get("id") for row in rows]
    started = ["c%07d" % int(path.rsplit(".", 1)[1]) for path in glob.glob(glob.escape(log) + ".session.*")]
    rows += [{{"id": short, "sessionId": short + "-0000-4000-8000-000000000001", "cwd": home, "name": short,
              "kind": "background", "state": "working"}} for short in sorted(started) if short not in listed]
    os.environ["FAKECLAUDE_AGENTS"] = json.dumps(rows)
if call == "--bg":
    n = 1
    while True:
        try:
            os.mkdir(log + ".session.%d" % n)
            break
        except FileExistsError:
            n += 1
    os.environ["FAKECLAUDE_BG_ID"] = "c%07d" % n
os.execv({claude!r}, [{claude!r}] + argv)
"""


# --------------------------------------------------------------- what GitHub answers
def comment(login, at, body):
    """One comment; `login` None is an account that was deleted."""
    return {"author": {"login": login} if login else None, "createdAt": at, "body": body}


def with_evidence(parts, evidence):
    return parts + ([f"```\n{evidence}\n```"] if evidence else [])


def question(number, text, at=AT, evidence=None, login=OWNER):
    """The comment `harness-board needs-input` posts on ticket `number`."""
    parts = with_evidence(["**Needs your input**", text], evidence)
    return comment(login, at, "\n\n".join([*parts, f"Reply in a comment; /harness:work {number} picks it up."]) + MARK)


def parking(number, reason, *follow_ups, at=AT, evidence=EVIDENCE, login=OWNER):
    """The comment `harness-board park` posts on ticket `number`: one follow-up as the ticket it filed itself, several
    as the tickets it was split into."""
    refs = ", ".join(f"#{m}" for m in follow_ups)
    if len(follow_ups) == 1:
        refs += f" (proposed; `harness-board promote {follow_ups[0]}` runs it)"
    parts = with_evidence(["**Parked**", reason], evidence)
    parts.append(f"Follow-up: {refs}\nRetry #{number}: `harness-board status {number} ready`")
    return comment(login, at, "\n\n".join(parts) + MARK)


def issue(number, *labels, title=None, created=CREATED, comments=(), blocked_by=(), sub_issues=(0, 0), labelled=(),
          body="## Request\nDo it.\n"):
    """One open issue of the first call. `blocked_by`: numbers of open blockers, or (number, state); `sub_issues`:
    (all, closed); `labelled`: (time, label) of each time a label was added. `github` fills in the url."""
    blockers = [b if isinstance(b, tuple) else (b, "OPEN") for b in blocked_by]
    return {"number": number, "title": title or f"Ticket {number}", "url": None, "body": body,
            "createdAt": created, "labels": {"nodes": [{"name": name} for name in labels]},
            "blockedBy": {"nodes": [{"number": n, "state": state} for n, state in blockers]},
            "subIssuesSummary": {"total": sub_issues[0], "completed": sub_issues[1]},
            "comments": {"nodes": list(comments)},
            "timelineItems": {"nodes": [{"createdAt": at, "label": {"name": name}} for at, name in labelled]}}


def task(number, status, *labels, **fields):
    return issue(number, "task", f"status:{status}", *labels, **fields)


def ready(number, *labels, **fields):
    return task(number, "ready", *labels, **fields)


def proposed(number, *labels, **fields):
    return task(number, "proposed", *labels, **fields)


def epic(number, total, closed, status="proposed", **fields):
    return issue(number, "epic", f"status:{status}", sub_issues=(total, closed), **fields)


def asking(number, text="Which date format should the importer write?", at=AT, evidence=None, later=(), **fields):
    """A `status:needs-input` ticket: its question asked at `at`, then the comments `later`."""
    fields.setdefault("created", at)
    return task(number, "needs-input", comments=[question(number, text, at, evidence), *later],
                labelled=[(at, "status:needs-input")], **fields)


def parked(number, *follow_ups, reason="tests time out", at=AT, comments=None, **fields):
    """A parked ticket: `status:blocked` since `at`, with the comment that names `follow_ups` (or `comments`)."""
    fields.setdefault("created", at)
    if comments is None:
        comments = [parking(number, reason, *follow_ups, at=at)]
    return task(number, "blocked", comments=comments, labelled=[(at, "status:blocked")], **fields)


def pull_request(number, branch, *labels, title=None, draft=False, author=OWNER):
    """One open pull request of the second call. `github` fills in the url."""
    return {"number": number, "title": title or f"Pull request {number}", "url": None, "isDraft": draft,
            "labels": [{"name": name} for name in labels], "headRefName": branch,
            "author": {"is_bot": False, "login": author, "name": ""}}


def page(issues, cursor=None):
    """One page of the first call; `cursor` is where the next one starts, None on the last page."""
    return {"data": {"viewer": {"login": OWNER}, "repository": {"issues": {
        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}, "nodes": list(issues)}}}}


def plan(count, *questions, title="Dark mode"):
    """What the planner hands to `plan apply`: an epic with `count` tickets. The first of them waits for the second, so
    it is opened last and cannot start first."""
    return {"epic": {"title": title, "body": "## Goal\nEasy on the eyes.\n", "size": "M", "risk": "low"},
            "tasks": [{"index": i, "title": f"{title}, part {i}", "body": "## Request\nDo it.\n", "type": "task",
                       "size": "S", "risk": "low", "flags": [], "blocked_by": [2] if i == 1 < count else []}
                      for i in range(1, count + 1)],
            "open_questions": list(questions)}


# --------------------------------------------------------------- what runs on this machine
def ahead(**delta):
    """The UTC stamp this long after NOW."""
    return (dt.datetime.strptime(NOW, "%Y-%m-%dT%H:%M:%SZ") + dt.timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(**delta):
    """The UTC stamp this long before NOW."""
    return ahead(**{unit: -count for unit, count in delta.items()})


def epoch(stamp):
    """A UTC stamp in Unix seconds."""
    return int(dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp())


def session_id(short):
    """The full id of the background session that `claude agents` lists as `short`."""
    return f"{short}-0000-4000-8000-000000000001"


def chat(short, state, cwd, name="Look at the logs", started=None, **fields):
    """One background session as `claude agents --json --all` prints it."""
    return {"id": short, "sessionId": session_id(short), "cwd": cwd, "name": name, "kind": "background",
            "state": state, "startedAt": epoch(started or ago(hours=1)) * 1000, **fields}


def by_hand(cwd, name, status):
    """One session that the owner opened in a terminal: it has a status, no state and no id."""
    return {"sessionId": "d0000001-0000-4000-8000-000000000001", "cwd": cwd, "name": name, "kind": "interactive",
            "status": status, "pid": 4711, "startedAt": epoch(ago(hours=1)) * 1000}


def moment(stamp):
    """A UTC stamp as a transcript writes it."""
    return stamp.replace("Z", ".000Z")


def answered(message, when, *parts, sidechain=False):
    """One assistant message as a transcript holds it: an entry for each content block, all with the message's id.
    Each of `parts` is a text, or None for a tool call."""
    return [{"type": "assistant", "isSidechain": sidechain, "timestamp": moment(when), "message": {
        "id": f"msg_{message}", "role": "assistant", "model": "claude-opus-5-6",
        "content": [{"type": "tool_use", "id": f"toolu_{message}", "name": "Bash", "input": {"command": "ls -l"}}
                    if part is None else {"type": "text", "text": part}]}} for part in parts]


def tool_result(when, size=20):
    """What a tool printed: `size` characters."""
    return {"type": "user", "isSidechain": False, "timestamp": moment(when), "message": {
        "role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "x" * size}]}}


def typed(text, when, uuid, queued=False, kind="human"):
    """A message that reached a session, in the form Claude Code writes while the session waits or, `queued`, while it
    works. The owner typed it, unless `kind` says who else sent it (`peer`, `task-notification`)."""
    entry = {"uuid": uuid, "timestamp": moment(when), "isSidechain": False}
    if queued:
        return {**entry, "type": "attachment", "attachment": {
            "type": "queued_command", "prompt": text, "commandMode": "prompt", "origin": {"kind": kind}}}
    return {**entry, "type": "user", "origin": {"kind": kind}, "message": {"role": "user", "content": text}}


def failing_claude():
    """A `claude` whose every call fails, made once per module beside setUpModule's bins."""
    path = os.path.join(BINS["root"], "failingbin", "claude")
    if not os.path.exists(path):
        executable(path, f"#!{SH}\necho 'Error: the supervisor is not reachable' >&2\nexit 1\n")
    return path


def watched_claude():
    """The path of WATCHED_CLAUDE, made once per module beside setUpModule's bins."""
    path = os.path.join(BINS["root"], "watchedbin", "claude")
    if not os.path.exists(path):
        executable(path, WATCHED_CLAUDE.format(python=sys.executable, claude=os.path.join(routed_bins(), "claude")))
    return path


# --------------------------------------------------------------- what the tool printed
class Listing(dict):
    """A parsed `list --json`: a key that is not in it fails the test."""
    def __missing__(self, key):
        raise AssertionError(f"list --json has no {key!r}")


def ids(rows):
    return [row["id"] for row in rows]


def numbered(data):
    """The numbered rows of a `list --json`, those of every section."""
    return [row for key in ("needs_you", "running", "next", "done", "proposals") for row in data.get(key, [])]


def numbers(data):
    """{item id: number} of a `list --json`."""
    return {row["id"]: row["number"] for row in numbered(data)}


def places(data, project, ticket):
    """Where a `list --json` shows the ticket: its key for each row about it."""
    return [key for key in ("needs_you", "running", "next", "done", "forgotten") for row in data[key]
            if (row["project"], row["ticket"]) == (project, ticket)]


def strings(data):
    """Every text in a parsed JSON value."""
    if isinstance(data, str):
        return [data]
    if isinstance(data, dict):
        data = list(data.values())
    return [text for part in data for text in strings(part)] if isinstance(data, list) else []


@contextlib.contextmanager
def git_fails(folder, error):
    """In this process, a git call that asks for something committed in the repository `folder` ends in `error` (it
    timed out, or could not start). Every other call runs, those that find the main checkout among them."""
    class Popen(subprocess.Popen):
        def __init__(self, args, *more, **options):
            words = [args] if isinstance(args, str) else [os.fspath(word) for word in args]
            words = " ".join(words).split()
            if (os.path.basename(words[0]) == "git" and folder in [*words, str(options.get("cwd"))]
                    and any(word in ("show", "cat-file", "ls-tree") or re.search(r"\bHEAD\b|settings\.json", word)
                            for word in words)):
                raise error
            super().__init__(args, *more, **options)

    with mock.patch.object(subprocess, "Popen", Popen):
        yield


def control_characters(text):
    return sorted({c for c in text if unicodedata.category(c) == "Cc"})


def squeezed(line):
    """The line with single spaces and a project's ticket as `alpha#12`, however the columns are set."""
    return re.sub(r"\b(alpha|beta) #(?=\d)", r"\1#", " ".join(line.split()))


def sections(text):
    """{section: its lines, from its heading on} of the text output; what is below the list counts with the last."""
    out, into = {}, []
    for line in text.splitlines():
        heading = re.match(rf"({'|'.join(SECTIONS)})\b", line)
        if heading:
            into = out[heading.group(1)] = []
        into.append(line)
    return out


def blocks(text):
    """{number: its lines, squeezed} of each Needs you item in the text output. An item starts with its number and
    kind, and ends before a line that is empty, is not indented or starts with a number."""
    out, into = {}, None
    for line in sections(text).get("Needs you", []):
        start = re.match(rf"\s*(\d+)\s+(?:{'|'.join(KINDS)})\s", line)
        if start:
            into = out[int(start.group(1))] = [squeezed(line)]
        elif into is None or not line.startswith(" ") or not line.strip() or re.match(r"\s*\d+\s", line):
            into = None
        else:
            into.append(squeezed(line))
    return out


class ManagerTest(ProjectsTest):
    """`alpha` and `beta`, registered in this order, with nothing open on GitHub until a test says what is. Each has a
    good golden page, because the list says when it is missing (#966)."""
    PROJECTS = {"alpha": None, "beta": None}
    GOLDEN_PAGE = "# Golden\n\nThe project is its [readme](../README.md).\n"
    maxDiff = None

    def setUp(self):
        super().setUp()
        self.manager_ran = False
        self.claude_answer = "[]"       # what `claude agents` prints
        self.claude = None              # the `claude` to run instead of the module's fake
        self.tool_env = {}              # what the session that runs the tool has in its environment
        self.state = os.path.join(self.home, ".claude", "harness", "manager")
        for name in self.PROJECTS:
            self.github(name)

    # ----------------------------------------------------------- GitHub and the registry
    def github(self, name, issues=(), prs=(), per_page=100, fails=None, closed=()):
        """What GitHub holds for project `name` from now on: its open issues, `per_page` a page, and its open pull
        requests. `fails` ("issues" or "prs") is the call that fails. `closed`: issues that only a read by their number
        finds."""
        issues = [dict(i, url=f"https://github.com/o/{name}/issues/{i['number']}") for i in issues]
        prs = [dict(p, url=f"https://github.com/o/{name}/pull/{p['number']}") for p in prs]
        starts = range(0, max(len(issues), 1), per_page)
        pages = [page(issues[i:i + per_page], f"after-{i + per_page}" if i != starts[-1] else None) for i in starts]
        broken = {"exit": 1, "stderr": "gh: \x1b[31mHTTP 502: Bad gateway (https://api.github.com/graphql)\n"}
        first = {"match": ["api", "graphql"], "contains": ["--paginate", "--slurp", "owner={owner}", "name={repo}"]}
        calls = [
            dict(first, **(broken if fails == "issues" else {"stdout_json": pages})),
            {"match": ["api", "graphql"], "exit": 1,
             "stderr": "fakegh: this answer needs --paginate --slurp -F owner={owner} -F name={repo}\n"},
            dict({"match": ["pr", "list"]}, **(broken if fails == "prs" else {"stdout_json": prs})),
            {"match": ["api", "user"], "stdout": OWNER + "\n"},
        ]
        for state, rows in (("OPEN", issues), ("CLOSED", closed)):
            calls += [fakegh.issue_entry(i["number"], title=i["title"], body=i["body"], state=state,
                                         createdAt=i["createdAt"], labels=i["labels"]["nodes"],
                                         comments=i["comments"]["nodes"]) for i in rows]
        self.board(name)
        path = self.scenario_of(name)
        write(path, json.dumps({"calls": calls + json.loads(read_text(path))["calls"]}))

    def live_github(self, name, *issues, new=50):
        """GitHub holds these open issues for project `name` from now on, and every write of a tool lasts (fakegh's
        "live"), so that the next tool reads it. The next issue that is opened there is number `new`."""
        calls = [{"match": ["repo", "view"], "stdout_json": {"nameWithOwner": f"o/{name}"}},
                 {"match": ["pr", "list"], "stdout_json": []}, {"match": ["api", "user"], "stdout": OWNER + "\n"},
                 fakegh.pulls_entry([])]
        calls += [fakegh.issue_entry(
            i["number"], title=i["title"], body=i["body"], state="OPEN", createdAt=i["createdAt"],
            url=f"https://github.com/o/{name}/issues/{i['number']}", labels=i["labels"]["nodes"],
            comments=i["comments"]["nodes"], blockedBy=[b["number"] for b in i["blockedBy"]["nodes"]], sub_issues=[])
            for i in issues]
        write(self.scenario_of(name), json.dumps(
            {"live": new, "slug": f"o/{name}", "login": OWNER, "calls": [*calls, fakegh.WORLD]}))

    def statuses(self, name):
        """{number: status} of the issues that live_github has for project `name` now; `closed` without its label."""
        return {n: "closed" if data["state"] == "CLOSED" else next(
            label["name"][len("status:"):] for label in data["labels"] if label["name"].startswith("status:"))
            for n, data in fakegh.live_issues(self.scenario_of(name)).items()}

    def frozen(self, name):
        """A copy of what GitHub holds for `name` now, for the `github` of `start`."""
        path = os.path.join(self.tmp, f"{name}.frozen.json")
        shutil.copy(self.scenario_of(name), path)
        return path

    def rename(self, name, to):
        """Register the folder of project `name` under the name `to`; the others stay as they are."""
        write(os.path.join(self.home, ".claude", "harness", "projects.json"), json.dumps({"version": 1, "projects": [
            {"path": path, "name": to if n == name else n} for n, path in self.projects.items()]}))

    def commit_settings_text(self, name, text):
        """Project `name`'s .claude/settings.json with this text, committed."""
        write(os.path.join(self.projects[name], ".claude", "settings.json"), text)
        self.git(self.projects[name], "add", "-A")
        self.git(self.projects[name], "commit", "-q", "-m", "Settings")

    def damage_settings(self, name):
        """Empty the object of project `name`'s committed .claude/settings.json, as a full disk can leave it: git
        still lists the file, and exits with 128 when it has to read it."""
        main = self.projects[name]
        blob = self.git(main, "rev-parse", "HEAD:.claude/settings.json")
        path = os.path.join(main, ".git", "objects", blob[:2], blob[2:])
        os.chmod(path, 0o644)
        write(path, "")

    # ----------------------------------------------------------- this machine
    def run_of(self, name, ticket, started, **fields):
        """The record of a run of project `name`'s ticket: in a background session that has not ended, unless `fields`
        say otherwise. The session of alpha #21 is b0000021, that of beta #21 b1000021."""
        main = os.path.realpath(self.projects[name])
        record = {"id": f"{sha12(main)}-{ticket}-{re.sub('[^0-9]', '', started)}", "repo": main,
                  "worktree": os.path.join(main, ".claude", "worktrees", f"t-{ticket}-x"), "venue": "bg",
                  "bg_id": f"b{list(self.projects).index(name)}{ticket:06d}", "started_at": started, **fields}
        return self.write_run(ticket, **record)

    def ended_run(self, name, ticket, hours, outcome="ok", **fields):
        """The record of a run of one hour that ended `hours` before NOW."""
        return self.run_of(name, ticket, ago(hours=hours + 1), ended_at=ago(hours=hours), outcome=outcome, **fields)

    def ticket_record(self, name, ticket, title, status, *attempts):
        """The ticket's record on this machine; `attempts`: (stage, result, time), the newest last."""
        key = sha12(os.path.realpath(self.projects[name]))
        write(os.path.join(self.home, ".claude", "harness", "repos", key, "tickets", f"{ticket}.json"), json.dumps(
            {"number": ticket, "title": title, "status": status,
             "attempts": [{"stage": stage, "result": result, "at": at} for stage, result, at in attempts]}))

    def sessions(self, *rows):
        """What `claude agents` lists from now on."""
        self.claude_answer = json.dumps(rows)

    @staticmethod
    def session_of(run, state="working", **fields):
        """The background session of a run, as `claude agents` lists it."""
        return chat(run["bg_id"], state, run["worktree"], f"the session of #{run['ticket']}", run["started_at"],
                    **fields)

    def limited(self, short, resets, *later):
        """The transcript of the background session `short`: half an hour before NOW it hit a usage limit that resets
        at the stamp `resets`, and after that came the entries `later`."""
        refusal = usage_limit_refusal(ago(minutes=30).replace("Z", ".000Z"), resets_at=epoch(resets))
        self.write_transcript(short, [*limited_transcript(session_id(short), refusal), *later])

    def transcript(self, short, *entries):
        """The transcript of the background session `short`: `entries`, then the lines that follow a turn, the last of
        which have no time."""
        self.write_transcript(short, [*entries, *after_turn(session_id(short), entries[-1]["timestamp"])])

    def write_transcript(self, short, entries):
        write(os.path.join(self.home, ".claude", "projects", "-tmp-alpha", session_id(short) + ".jsonl"),
              "".join(json.dumps(entry) + "\n" for entry in entries))

    # ----------------------------------------------------------- the tool
    def at(self, now, github=None):
        """The environment of a run at `now` (a UTC stamp), where local time is not UTC; `github` ({project: a
        scenario file}) replaces what GitHub answers this one run."""
        env = self.env(HARNESS_NOW=now, TZ=ZONE, FAKECLAUDE_AGENTS=self.claude_answer, HARNESS_MANAGER_USAGE="off")
        for name in ("LINES", "COLUMNS"):       # the size of the terminal in which the tests run
            env.pop(name, None)
        env.update(self.tool_env)
        if self.claude:
            env["HARNESS_CLAUDE"] = self.claude
        table = json.loads(env["FAKEGH_PROJECTS"])
        for name, path in (github or {}).items():
            table[os.path.realpath(self.projects[name])]["scenario"] = path
        env["FAKEGH_PROJECTS"] = json.dumps(table)
        return env

    def start(self, *args, now=NOW, github=None):
        """harness-manager started at `now` in a process of its own; killed when the test ends first."""
        p = subprocess.Popen([sys.executable, MANAGER, *args], cwd=self.elsewhere, env=self.at(now, github),
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             encoding="utf-8")

        def end():
            if p.poll() is None:
                p.kill()
            p.communicate()
        self.addCleanup(end)
        return p

    def manager(self, *args, now=NOW):
        """harness-manager run at `now`, from a folder in no repository."""
        env = self.at(now)
        if self.manager_ran:
            p = run_in_process(MANAGER, args, cwd=self.elsewhere, env=env)
        else:
            self.manager_ran = True
            p = subprocess.run([sys.executable, MANAGER, *args], cwd=self.elsewhere, env=env, capture_output=True,
                               text=True, encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)
        self.assertNotIn("Traceback", p.stderr)
        return p

    def ok(self, *args, now=NOW):
        """What a run that must succeed prints."""
        p = self.manager(*args, now=now)
        self.assertEqual(p.returncode, 0, f"harness-manager {' '.join(args)}: {p.stdout}{p.stderr}")
        return p.stdout

    def listing(self, *args, now=NOW):
        """`list --json` at `now`, once no two items share a number."""
        return self.checked(self.ok("list", "--json", *args, now=now))

    def checked(self, out):
        data = Listing(json.loads(out))
        found = numbers(data)
        self.assertEqual(len(found), len(numbered(data)), "two items share an id")
        self.assertEqual(len(set(found.values())), len(found), f"two items share a number: {found}")
        return data

    def hold_lock(self):
        """Take the lock of the numbers as another call would; close the file returned to release it."""
        os.makedirs(self.state, exist_ok=True)
        lock = open(os.path.join(self.state, "numbers.lock"), "a", encoding="utf-8")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        return lock

    def damage(self, name, change):
        """Put `change(what it holds)`, bytes both, into the state file `name`, which must be there."""
        path = os.path.join(self.state, name)
        self.assertTrue(os.path.isfile(path), f"harness-manager keeps no {name}")
        with open(path, "rb") as fh:
            content = fh.read()
        with open(path, "wb") as fh:
            fh.write(change(content))

    # ----------------------------------------------------------- what must hold
    def assertHas(self, item, **fields):
        """The item has these fields with these values; it may have more."""
        self.assertEqual({name: item.get(name, "missing") for name in fields}, fields)

    def assertEmpty(self, data, *keys):
        """These parts of a `list --json` are there and hold nothing."""
        self.assertEqual({key: data.get(key, "missing") for key in keys}, {key: [] for key in keys})

    def assertLine(self, text, section, row, *parts):
        """The one line of the text that has the row's title, squeezed: it is in this section, starts with the row's
        number and has all `parts`."""
        found = [(name, line) for name, lines in sections(text).items() for line in map(squeezed, lines)
                 if row["title"] in line]
        self.assertEqual([name for name, _ in found], [section], f"{row['title']} in:\n{text}")
        line = found[0][1]
        self.assertEqual(line.split()[0], str(row["number"]), line)
        self.assertEqual([part for part in parts if part not in line], [], line)
        return line

    def assertPrinted(self, data, text):
        """The text shows each Needs you item of `data` under its number in at most three lines: what it is, the
        command to type, and how many tickets a yes frees. Returns {id: its lines}."""
        shown = blocks(text)
        self.assertEqual(sorted(shown), sorted(item["number"] for item in data["needs_you"]), text)
        for item in data["needs_you"]:
            lines = shown[item["number"]]
            self.assertLessEqual(len(lines), 3, lines)
            for part in (item["kind"], " ".join(item["title"].split())):
                self.assertIn(part, lines[0])
            names = [f"{item['project']}#{n}" for n in (item["ticket"], item["pr"]) if n]
            if item["kind"] in ("chat", "finding", "pattern", "golden"):        # these have no ticket
                names = [item["project"] or "no project"]
            self.assertTrue(any(name in lines[0] for name in names), f"none of {names} in {lines[0]}")
            if item["command"]:
                self.assertIn(item["command"], " ".join(lines[1:]))
            if item["frees"]:
                self.assertIn(f"Frees {item['frees']}", lines[-1])
        return {item["id"]: shown[item["number"]] for item in data["needs_you"]}

    def assertWaiting(self, data, text, count, *names):
        """`count` tickets wait for the tickets `names` (`alpha#12`), in `data` and on one line of the text."""
        self.assertEqual(data["waiting"]["count"], count)
        self.assertCountEqual(data["waiting"]["for"], names)
        lines = [line for line in map(squeezed, text.splitlines()) if all(name in line for name in names)]
        self.assertEqual(len(lines), 1, text)
        self.assertRegex(lines[0], rf"\b{count}\b")

    def assertReadsOnly(self, name):
        """The calls for project `name` only read, and they ask GitHub for what the fixtures answer: gh prints only
        the fields it is asked for, and further pages only for a query that takes and returns the cursor."""
        calls = [entry["argv"] for entry in fakegh.log_entries(self.gh_log_of(name))]
        self.assertEqual({tuple(argv[:2]) for argv in calls}, {("api", "graphql"), ("pr", "list")})
        for argv in calls:
            if argv[0] == "pr":
                self.assertLessEqual(PR_FIELDS, set(argv[argv.index("--json") + 1].split(",")))
                continue
            query = next(arg for arg in argv if arg.startswith("query="))
            self.assertNotIn("mutation", query)
            for part in ("$endCursor", "hasNextPage", *ISSUE_FIELDS):
                self.assertIn(part, query)


class TasksTest(ManagerTest):
    """With the stored tasks of `harness-manager add` and a `claude` that gives every session an id of its own."""
    board_ran = False

    def setUp(self):
        super().setUp()
        self.claude = watched_claude()

    def starts(self):
        """The calls that started a background session, in order."""
        return [call for call in self.claude_calls() if "--bg" in call["argv"]]

    def started(self):
        """(project, prompt) of each background session that was started, in order."""
        return [(self.project_of(call["cwd"]), call["argv"][-1]) for call in self.starts()]

    def launched(self):
        """What each session was started for, in order: a ticket as `alpha#51`, a code task as its words."""
        found = [(project, prompt, re.match(r"/harness:work (\d+)", prompt)) for project, prompt in self.started()]
        return [f"{project}#{work[1]}" if work else prompt.replace(PLAN, "") for project, prompt, work in found]

    def task_path(self, name=""):
        return os.path.join(self.state, "tasks", name)

    def tasks(self):
        names = sorted(os.listdir(self.task_path())) if os.path.isdir(self.task_path()) else []
        return [self.read_json(self.task_path(name)) for name in names if name.endswith(".json")]

    def store(self, task, state, at, words=DARK, project="alpha", bg_id=None, kind="code"):
        """The file of a task, as `add` leaves it."""
        write(self.task_path(f"{task}.json"), json.dumps({
            "project": project, "path": os.path.realpath(self.projects[project]), "kind": kind, "words": words,
            "message": f"m-{task}", "at": at, "state": state, "bg_id": bg_id, "plan": None, "result": None}))

    # ----------------------------------------------------------- the chat of a task, and its plan (#942)
    def planning(self, kind="code"):
        """The task DARK, whose chat PLANNER works in alpha."""
        self.store("a", "started", ago(minutes=40), bg_id=PLANNER, kind=kind)
        self.sessions(chat(PLANNER, "working", self.projects["alpha"]))

    def run_board(self, *args, project="alpha", **session):
        """harness-board in the project's main checkout; without `session`, the environment of a session, it is run
        from the owner's terminal."""
        cwd, env = self.projects[project], {**self.at(NOW), **session}
        if self.board_ran:
            return run_in_process(BOARD, args, cwd=cwd, env=env)
        self.board_ran = True
        return subprocess.run([sys.executable, BOARD, *args], cwd=cwd, env=env, capture_output=True, text=True,
                              encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)

    def apply(self, spec, short=PLANNER, project="alpha", code=0):
        """`plan apply --json`, as the plan skill calls it, in the background session `short`; what it printed."""
        path = write(os.path.join(self.tmp, "plan.json"), json.dumps(spec))
        p = self.run_board("plan", "apply", "--file", path, "--json", project=project, CLAUDECODE="1",
                           CLAUDE_CODE_SESSION_ID=session_id(short),
                           CLAUDE_JOB_DIR=os.path.join(self.home, ".claude", "jobs", short))
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        if not code:
            self.assertEqual(json.loads(p.stdout)["epic"]["title"], spec["epic"]["title"])
        return p.stdout + p.stderr


class QueueTest(TasksTest):
    """With the owner's order (`placed`) and the ticks of the watchdog (`tick`), on a machine with two places. GitHub is
    live_github's for every project."""
    machine_max = "2"

    def setUp(self):
        super().setUp()
        self.tool_env = {"FAKECLAUDE_LIST_STARTED": "1"}        # what a tick starts works from then on
        self.queue_path = os.path.join(self.state, "queue.json")
        for name in self.PROJECTS:
            self.live_github(name)

    def placed(self, *lines, on=True):
        """The owner's order, with the queue on."""
        write(self.queue_path, json.dumps({"version": 1, "on": on, "lines": list(lines)}))

    def lines(self):
        return self.read_json(self.queue_path)["lines"]

    def dispatch_path(self, name):
        return os.path.join(self.home, ".claude", "harness", "dispatch", name)

    def repo_path(self, name, *parts):
        """A file in the harness's state of project `name`."""
        key = sha12(os.path.realpath(self.projects[name]))
        return os.path.join(self.home, ".claude", "harness", "repos", key, *parts)

    def worker(self, **options):
        """A process in a group of its own, as a run or a role has one, that works until the test ends or stops it.
        `options` are Popen's."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"], start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                **options)
        threading.Thread(target=proc.wait, daemon=True).start()     # reaped at once, as launchd reaps a real one
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def live_role(self, name, number, started=ago(minutes=10)):
        """A role of project `name`'s ticket that still runs: (the path of its record, its process), which holds the
        lease that every live role has."""
        rid = f"20261231085000-{number}-coder-00112233aabbccdd"
        folder = os.path.join(self.runs_dir(), rid)
        with open(write(os.path.join(folder, "alive"), ""), "ab") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            proc = self.worker(pass_fds=(lease.fileno(),))
        return write(self.repo_path(name, "roles", f"{rid}.json"), json.dumps(
            {"id": rid, "ticket": number, "role": "coder", "stage": "code", "driver": "codex", "model": "m",
             "effort": "high", "sandbox": "full", "head": None, "cwd": os.path.realpath(self.projects[name]),
             "brief_sha256": "0" * 64, "log": write(os.path.join(folder, "events.jsonl"), ""),
             "output": os.path.join(folder, "output.txt"), "started_at": started, "ended_at": None, "exit": None,
             "outcome": None, "error": None, "pid": proc.pid})), proc

    def is_free(self, lock):
        """Whether no process holds this lock file of the dispatch folder."""
        path = self.dispatch_path(lock)
        if not os.path.exists(path):
            return True
        with open(path, "a", encoding="utf-8") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        return True

    def harness_work(self, *args, now=NOW, cwd=None):
        """harness-work in the environment of the manager's tests, from a folder in no repository."""
        return self.work(*args, cwd=cwd or self.elsewhere, env=self.at(now))

    def tick(self, *flags, now=NOW, cwd=None):
        p = self.harness_work("watchdog", *flags, now=now, cwd=cwd)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p


# --------------------------------------------------------------- workers that hang
OLD = ago(hours=3)              # when a hung worker wrote last

# In front of WATCHED_CLAUDE. Each `stop` adds a line to <FAKECLAUDE_LOG>.stops: the session, and the run records as
# they were on disk then. With FAKECLAUDE_STOP_KILLS the watchdog dies there instead, and the session is not stopped.
STOPPED_CLAUDE = """#!{python} -IS
import glob, json, os, signal, sys
argv = sys.argv[1:]
if argv[:1] == ["stop"]:
    if os.environ.get("FAKECLAUDE_STOP_KILLS"):
        os.kill(os.getppid(), signal.SIGKILL)
        sys.exit(1)
    records = {{}}
    for path in glob.glob(os.path.join(os.environ["HOME"], ".claude", "harness", "runs", "*.json")):
        with open(path, encoding="utf-8") as fh:
            records[os.path.basename(path)[:-len(".json")]] = json.load(fh)
    with open(os.environ["FAKECLAUDE_LOG"] + ".stops", "a", encoding="utf-8") as fh:
        fh.write(json.dumps([argv[-1], records]) + "\\n")
os.execv({claude!r}, [{claude!r}] + argv)
"""
# ps, as the harness asks how long a process has run: longer than any run here, since HARNESS_NOW is not the real time.
OLD_PROCESSES = f"""#!{SH}
state=$(/bin/ps -o stat= -p "$4") || exit 1
echo "$state 10-00:00:00"
"""


def slots_bin():
    """The folder of SlotsTest's fakes, made once per module beside setUpModule's bins."""
    folder = os.path.join(BINS["root"], "slotsbin")
    if not os.path.isdir(folder):
        executable(os.path.join(folder, "claude"),
                   STOPPED_CLAUDE.format(python=sys.executable, claude=watched_claude()))
        executable(os.path.join(folder, "terminal-notifier"), FAKE_NOTIFY)
        executable(os.path.join(folder, "ps"), OLD_PROCESSES)
    return folder


def written(path, when, text=None):
    """The file, last written at the stamp `when`."""
    if text is not None:
        write(path, text)
    os.utime(path, (epoch(when),) * 2)
    return path


class SlotsTest(QueueTest):
    """With workers that can hang, and the notifications that were sent."""

    def setUp(self):
        super().setUp()
        self.claude = os.path.join(slots_bin(), "claude")
        self.notify_log = os.path.join(self.tmp, "notify.log")
        self.tool_env.update(NOTIFY_LOG=self.notify_log,
                             PATH=os.pathsep.join([slots_bin(), self.env()["PATH"]]))

    def transcript_path(self, short):
        return os.path.join(self.home, ".claude", "projects", "-tmp-alpha", session_id(short) + ".jsonl")

    def wrote(self, short, when, text="Reading the importer."):
        """The session `short` said this at `when`, and has written nothing since."""
        self.transcript(short, *answered("m1", when, text))
        return written(self.transcript_path(short), when)

    def session_run(self, ticket, when=OLD, text="Reading the importer."):
        """A run of alpha's ticket in a background session that wrote last at `when`."""
        run = self.run_of("alpha", ticket, ago(hours=5))
        self.wrote(run["bg_id"], when, text)
        return run

    def silence(self, *keys, since=OLD, minutes=115, at=ago(minutes=4)):
        """silence.json: these runs and chats wrote last at `since`, and at the last tick, at `at`, had been silent for
        so many minutes."""
        write(os.path.join(self.state, "silence.json"), json.dumps({"runs": {
            key: {"written_at": since, "silent": minutes * 60, "at": at} for key in keys}}))

    def record(self, run):
        return self.read_json(os.path.join(self.runs_dir(), run["id"] + ".json"))

    def notifications(self):
        """The text of each notification."""
        if not os.path.exists(self.notify_log):
            return []
        return [" ".join(json.loads(line)) for line in read_text(self.notify_log).splitlines()]
