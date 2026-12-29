"""Shared by the tests of what a session may merge itself (land_owner.py, #452 and #845): test_land_owner,
test_land_unasked, test_codex_pretool, test_codex_pretool_rules and test_gemini_pretool. Not a test module (no
`test_` prefix): discovery and scripts/run_suite.py skip it.

It holds the fake gh (fakegh.py behind a wrapper written once per module, and a second one that never answers the calls
SLOW_GH names), what GitHub says about a pull request the land rule judges (pull: its labels, tickets, files, reviews,
checks and commits, in gh's own shapes), and an `origin` git can fetch (add_origin).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import fakegh
import gitrepo_support
import guards_support
from guards_support import SYSTEM_PATH
from pr_support import HEAD_SHA, changed_file, check_run, clean_review, status_context

TESTS = Path(__file__).resolve().parent
SLUG = "o/proj"
BRANCH = "t/40-fix-login"          # the pull requests' head branch
OWNER_PATH = "scripts/verify.sh"   # an owner path everywhere
PROJECT_PATH = "billing/rates.py"  # one of this project: the HARNESS_MANUAL_PATHS its main commits
SETTINGS = {"env": {"HARNESS_MANUAL_PATHS": "billing/**"}}
DOWN = {"stderr": "HTTP 502: Bad Gateway (https://api.github.com/graphql)\n", "exit": 1}

# The fake gh: fakegh.py run under this interpreter, so FAKEGH_SCENARIO and FAKEGH_LOG work as they always do.
WRAPPER = """#!@PYTHON@ -IS
import runpy
import sys

FAKEGH = @FAKEGH@
sys.argv[0] = FAKEGH
runpy.run_path(FAKEGH, run_name="__main__")
"""
# The same, but a call whose arguments hold $SLOW_GH gets no answer.
SLOW = """#!/bin/sh
case "$*" in *"$SLOW_GH"*) exec sleep 60;; esac
exec "@GH@" "$@"
"""

GH: dict = {}


def setUpModule() -> None:
    """guards_support's shared folder, and the fake ghs once for every test: a new executable costs time on macOS.
    A hook run in the test's own process gets the fake's answers in memory."""
    guards_support.setUpModule()
    folder = guards_support._SHARED["base"] / "bin"
    folder.mkdir()
    for name, text in (("gh", WRAPPER), ("slow-gh", SLOW)):
        GH[name] = folder / name
        GH[name].write_text(text.replace("@PYTHON@", sys.executable).replace("@GH@", str(folder / "gh"))
                            .replace("@FAKEGH@", repr(str(TESTS / "fakegh.py"))), encoding="utf-8")
        GH[name].chmod(0o755)
    gitrepo_support.register_inproc_fakegh(str(GH["gh"]))


def tearDownModule() -> None:
    guards_support.tearDownModule()


def gh_env(scenario) -> dict:
    """The environment that gives a hook the fake gh, on HARNESS_GH and first on PATH, answering `scenario`."""
    gh = GH["gh"]
    return {"HARNESS_GH": str(gh), "PATH": str(gh.parent) + os.pathsep + SYSTEM_PATH,
            "FAKEGH_SCENARIO": str(scenario)}


def write_scenario(path, calls, **more) -> Path:
    Path(path).write_text(json.dumps(dict({"calls": list(calls)}, **more)), encoding="utf-8")
    return Path(path)


# ---------------------------------------------------------------- a pull request, as gh and GitHub's REST API show it

RAN = check_run("verify")
SKIPPED = check_run("docs", conclusion="SKIPPED")
FAILED = check_run("lint", conclusion="FAILURE")
RUNNING = check_run("slow", status="IN_PROGRESS", conclusion="")
STATUS = status_context("verify", "SUCCESS")       # any session can post one, so it proves nothing
CHORE, TASK = {40: ["chore", "status:in-review"]}, {40: ["task", "risk:high", "status:in-review"]}
SMALL = (changed_file("src/app.py", 3, 1),)
BIGGER = tuple(changed_file(f"src/part_{k}.py", 40, 10) for k in range(5))


def review_of(commit=HEAD_SHA) -> dict:
    """A harness review without findings of `commit`."""
    return clean_review(commit)[0]


def commit(sha: str, *parents: str) -> dict:
    """One commit as GitHub's pulls/N/commits lists it."""
    return {"sha": sha, "parents": [{"sha": p} for p in parents]}


def gh_labels(names, owner: int) -> list:
    return [{"id": f"LA_{owner}_{i}", "name": name, "description": "", "color": "ededed"} for i, name in enumerate(names)]


def closing_ref(ticket: int) -> dict:
    return {
        "id": f"I_kwDO{ticket:04d}",
        "number": ticket,
        "repository": {"id": "R_kgDO1", "name": "proj", "owner": {"id": "U_1", "login": "o"}},
        "url": f"https://github.com/{SLUG}/issues/{ticket}",
    }


def pull(pr: int = 57, *, labels=(), tickets=None, files=SMALL, reviews=(), checks=(RAN,), head: str = HEAD_SHA,
         commits=(), slug: str = SLUG) -> list:
    """The fake gh's answers about pull request `pr`: by default a small chore whose one check succeeded, with no
    review. `tickets` are those it closes, each with its labels; `reviews` the harness reviews (review_of) and
    `commits` its commits, oldest first. `gh pr view` finds it by number, by URL and, for the first pull request in a
    scenario, as the current branch's; it prints only the fields asked for, as gh does."""
    tickets = CHORE if tickets is None else tickets
    url = f"https://github.com/{slug}/pull/{pr}"
    view = {"number": pr, "state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
            "headRefName": BRANCH, "headRefOid": head, "baseRefName": "main", "title": "Fix login (#40)", "url": url,
            "isCrossRepository": False, "labels": gh_labels(labels, pr), "statusCheckRollup": list(checks),
            "closingIssuesReferences": [closing_ref(n) for n in tickets]}
    calls = [dict(entry, stdout_json=view, fields=True) for entry in (
        {"contains": ["pr", "view", str(pr)]}, {"contains": ["pr", "view", url]}, {"match": ["pr", "view", "--json"]})]
    calls.append({"match": ["repo", "view"], "fields": True,
                  "stdout_json": {"nameWithOwner": SLUG, "url": f"https://github.com/{SLUG}"}})
    for what, rows in (("files", files), ("reviews", reviews), ("commits", commits)):
        calls.append(fakegh.rest_entry(f"pulls/{pr}/{what}", "GET", exact=True, stdout_json=list(rows)))
    for ticket, names in tickets.items():
        calls += [{"contains": ["issue", "view", str(ticket)], "fields": True,
                   "stdout_json": {"labels": gh_labels(names, ticket)}},
                  fakegh.issue_entry(ticket, state="OPEN", title=f"Ticket {ticket}", labels=list(names))]
    return calls


# ---------------------------------------------------------------- the rule, for each of the three CLIs

# What a refusal has to say: its meaning, not its words.
NO_CHECK = r"(?i)\b(no|none|without)\b[^\n]{0,60}\bchecks?\b"
A_CHECK = r"(?i)\bchecks?\b"
A_REVIEW = r"(?i)\breview"
THE_COMMAND = r"/harness:land 57\b"
TERMINAL = r"(?i)\bterminal\b"           # the owner can merge from his own, where no hook runs
RETRY = r"(?i)\bretry\b|\btry\b[^.;]{0,30}\bagain\b"
# (what PR 57 is, pull's arguments, what the refusal of a plain merge says; None: no decision)
RULE = (
    ("no check", {"checks": []}, NO_CHECK),
    ("only a skipped run", {"checks": [SKIPPED]}, NO_CHECK),
    ("a task without a review", {"tickets": TASK}, A_REVIEW),
    ("an owner path, reviewed", {"files": [changed_file(OWNER_PATH)], "reviews": [review_of()]}, THE_COMMAND),
    ("a small chore", {}, None),
    ("a bigger change, reviewed", {"tickets": TASK, "files": BIGGER, "reviews": [review_of()]}, None),
)


# ---------------------------------------------------------------- an origin git can fetch

def git(repo, env: dict, *args: str) -> str:
    return subprocess.run([gitrepo_support.GIT, "-C", str(repo), "-c", "commit.gpgsign=false", *args], check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


def serves(origin) -> str:
    """The ssh command that answers a fetch from `origin`: git hands it to a shell, and the `#` drops the host and
    the remote command git adds."""
    return f'"{gitrepo_support.GIT}" upload-pack "{origin}" #'


HANGS = "cat >/dev/null #"         # an ssh that never says anything, until git goes away


def serves_once(origin, marker) -> str:
    """The ssh command that answers the first fetch, which makes the folder `marker`, and never a later one."""
    first = f'"{gitrepo_support.GIT}" upload-pack "{origin}"'
    return f'if mkdir "{marker}" 2>/dev/null; then exec {first}; else cat >/dev/null; fi #'


def add_origin(repo, env: dict) -> Path:
    """`repo` (on main, one commit) gets SETTINGS on its main and the remote `origin`, git@github.com:o/proj.git, whose
    ssh is a bare repository beside it, so its URL names the project and a fetch works without a network. The bare
    repository, which has main and BRANCH; push to it by its path."""
    repo = Path(repo)
    origin = repo.parent / f"{repo.name}-origin.git"
    subprocess.run([gitrepo_support.GIT, "init", "-q", "--bare", "-b", "main", str(origin)], check=True,
                   capture_output=True, env=env)
    settings = repo / ".claude" / "settings.json"
    settings.parent.mkdir(exist_ok=True)
    settings.write_text(json.dumps(SETTINGS) + "\n", encoding="utf-8")
    for key, value in (("gc.auto", "0"), ("maintenance.auto", "false"), ("ssh.variant", "simple"),
                       ("core.sshCommand", serves(origin))):
        git(repo, env, "config", key, value)
    git(repo, env, "add", "-f", ".claude/settings.json")
    git(repo, env, "commit", "-q", "-m", "The project's settings")
    git(repo, env, "remote", "add", "origin", f"git@github.com:{SLUG}.git")
    git(repo, env, "push", "-q", str(origin), "main:refs/heads/main", f"main:refs/heads/{BRANCH}")
    git(repo, env, "fetch", "-q", "origin")
    return origin
