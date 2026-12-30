"""Fixtures of the harness-manager suite (test_manager_*.py): what GitHub answers for each registered project, and the
tool run at a chosen time.

A project's GitHub is the two calls the list makes (#923): the page(s) of open issues with their comments, from
`issue` and the builders on top of it (`ready`, `asking`, `parked`, ...), and the open pull requests (`pull_request`).
`ManagerTest.github` puts both in front of the project's scenario. The comment bodies are written out as
`harness-board needs-input` and `harness-board park` post them, evidence and reply line included.

Each test's first run of the tool is a real process, its further runs are in this process
(gitrepo_support.run_in_process). A module that uses ManagerTest imports setUpModule and tearDownModule with it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unicodedata

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fakegh  # noqa: E402
from gitrepo_support import run_in_process  # noqa: E402
from work_support import MARK, ProjectsTest, read_text, setUpModule, tearDownModule, write  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

MANAGER = os.path.join(os.path.dirname(HERE), "bin", "harness-manager")
NOW = "2026-12-31T09:00:00Z"
OWNER = "owner"                 # viewer.login: the account gh is logged in with
STRANGER = "stranger"
BOT = "github-actions"          # the deploy guard's login, as GraphQL names it
CREATED = "2026-12-01T08:00:00Z"
AT = "2026-12-30T08:00:00Z"     # when a question was asked or a ticket was parked, unless a test says
# The end of a failed run's output. It names a ticket that is no follow-up, and it "recommends" something.
EVIDENCE = "FAIL: test_import (#99)\nnotice: we recommend that you upgrade pip.\nTimeoutError: 30 s"
PR_FIELDS = {"number", "title", "isDraft", "labels", "headRefName", "author"}
ISSUE_FIELDS = ("viewer", "number", "title", "url", "createdAt", "labels", "blockedBy", "subIssuesSummary", "comments")
KINDS = ("question", "parked", "pr", "close")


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


def issue(number, *labels, title=None, created=CREATED, comments=(), blocked_by=(), sub_issues=(0, 0), labelled=()):
    """One open issue of the first call. `blocked_by`: numbers of open blockers, or (number, state); `sub_issues`:
    (all, closed); `labelled`: (time, label) of each time a label was added. `github` fills in the url."""
    blockers = [b if isinstance(b, tuple) else (b, "OPEN") for b in blocked_by]
    return {"number": number, "title": title or f"Ticket {number}", "url": None, "body": "## Request\nDo it.\n",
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


# --------------------------------------------------------------- what the tool printed
def ids(rows):
    return [row["id"] for row in rows]


def strings(data):
    """Every text in a parsed JSON value."""
    if isinstance(data, str):
        return [data]
    if isinstance(data, dict):
        data = list(data.values())
    return [text for part in data for text in strings(part)] if isinstance(data, list) else []


def control_characters(text):
    return sorted({c for c in text if unicodedata.category(c) == "Cc"})


def squeezed(line):
    """The line with single spaces and a project's ticket as `alpha#12`, however the columns are set."""
    return re.sub(r"\b(alpha|beta) #(?=\d)", r"\1#", " ".join(line.split()))


def blocks(text):
    """{number: its lines, squeezed} of each Needs you item in the text output. An item starts with its number and
    kind, and ends before a line that is empty, is not indented or starts with a number."""
    out, into = {}, None
    for line in text.splitlines():
        start = re.match(rf"\s*(\d+)\s+(?:{'|'.join(KINDS)})\s", line)
        if start:
            into = out[int(start.group(1))] = [squeezed(line)]
        elif into is None or not line.startswith(" ") or not line.strip() or re.match(r"\s*\d+\s", line):
            into = None
        else:
            into.append(squeezed(line))
    return out


class ManagerTest(ProjectsTest):
    """`alpha` and `beta`, registered in this order, with nothing open on GitHub until a test says what is."""
    PROJECTS = {"alpha": None, "beta": None}
    maxDiff = None

    def setUp(self):
        super().setUp()
        self.manager_ran = False
        for name in self.PROJECTS:
            self.github(name)

    # ----------------------------------------------------------- GitHub
    def github(self, name, issues=(), prs=(), per_page=100, fails=None):
        """What GitHub holds for project `name` from now on: its open issues, `per_page` a page, and its open pull
        requests. `fails` ("issues" or "prs") is the call that fails."""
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
        ]
        self.board(name)
        path = self.scenario_of(name)
        write(path, json.dumps({"calls": calls + json.loads(read_text(path))["calls"]}))

    # ----------------------------------------------------------- the tool
    def manager(self, *args):
        """harness-manager run at NOW, from a folder in no repository, where local time is not UTC."""
        env = self.env(HARNESS_NOW=NOW, TZ="America/New_York")
        if self.manager_ran:
            p = run_in_process(MANAGER, args, cwd=self.elsewhere, env=env)
        else:
            self.manager_ran = True
            p = subprocess.run([sys.executable, MANAGER, *args], cwd=self.elsewhere, env=env, capture_output=True,
                               text=True, encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)
        self.assertNotIn("Traceback", p.stderr)
        return p

    def ok(self, *args):
        """What a run that must succeed prints."""
        p = self.manager(*args)
        self.assertEqual(p.returncode, 0, f"harness-manager {' '.join(args)}: {p.stdout}{p.stderr}")
        return p.stdout

    def listing(self):
        """`list --json`, its items numbered from 1 in the order of this call: Needs you, then Next."""
        data = json.loads(self.ok("list", "--json"))
        rows = data["needs_you"] + data["next"]
        self.assertEqual([row["number"] for row in rows], list(range(1, len(rows) + 1)), ids(rows))
        self.assertEqual(len(set(ids(rows))), len(rows), f"two items share an id: {ids(rows)}")
        return data

    # ----------------------------------------------------------- what must hold
    def assertHas(self, item, **fields):
        """The item has these fields with these values; it may have more."""
        self.assertEqual({name: item.get(name, "missing") for name in fields}, fields)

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
