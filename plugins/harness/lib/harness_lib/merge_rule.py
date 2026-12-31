"""What a pull request needs before it is merged (#840, #843), in two halves, so that a tool and a hook judge by the
same rule. The pure half makes no gh or git call: judge(facts) answers allow, owner or refuse with one reason, from
check_ran (a check that really ran), above_chore (what is more than a small chore needs a harness review of its head)
and owner_waits (what only the owner lands). The reading half gathers those facts from gh and git in the main checkout:
path_facts (all that owner_waits needs) and gather_facts (all that judge needs), each call bounded by an optional
deadline. A fact that cannot be read is a Problem, never a guess: the caller refuses, adding RETRY. See docs/design.md.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import json

from harness_lib import autoland
from harness_lib.cli import Problem
from harness_lib.cost import label_fields
from harness_lib.issues import Issues, Rest
from harness_lib.settings import glob_match, patterns
from harness_lib.text import as_list

ALLOW, OWNER, REFUSE = "allow", "owner", "refuse"
OWNER_PATHS = (".github/workflows/**", "scripts/verify.sh", ".claude/settings.json")   # and HARNESS_MANUAL_PATHS
GUARD_FILES = ("**/hooks/**", ".githooks/**")       # never part of a small chore
CHORE_FILES = 3                                     # a small chore at most, outside tests
CHORE_LINES = 60                                    # added plus deleted
FILES_LISTED = 3000                                 # GitHub lists no more changed files of a pull request
SETTINGS = ".claude/settings.json"
BY_HAND = "the owner can still merge it by hand in their own terminal"
RETRY = f"retry once gh and git answer; {BY_HAND}"  # what a refusal for an unreadable fact ends with


# --------------------------------------------------------------- the rule: pure functions over facts
def check_ran(entries):
    """(whether a check really ran and succeeded, the reason when none did, else "") from the check entries of one
    head (autoland.check_entries). Only a check run whose conclusion is SUCCESS counts, whatever its name: a skipped
    or neutral run did no work, and any session with the owner's login can post a commit status. A failed or a
    pending entry beside it is not judged here: that is autoland.overall's answer, which the caller reads first."""
    if any(e["kind"] == "run" and e["bucket"] == "pass" and e["state"] == "SUCCESS" for e in entries):
        return True, ""
    seen = ", ".join(f"{e['name']} ({'commit status' if e['kind'] == 'status' else e['state'].lower()})"
                     for e in entries)
    return False, f"no check ran (only {seen})" if seen else "no check ran (none is registered)"


def _touched(facts, globs):
    """The first changed path (`files`, a rename's old path included) that one of `globs` matches, or None."""
    return next((path for path in facts["files"] if any(glob_match(g, path) for g in globs)), None)


def owner_waits(facts):
    """Why only the owner lands the pull request, "" when anyone may: it touches one of OWNER_PATHS or of
    `project_paths`, the project's own globs. path_facts reads all it needs."""
    path = _touched(facts, (*OWNER_PATHS, *facts["project_paths"]))
    return f"it touches {path}, a path only the owner lands" if path else ""


def above_chore(facts):
    """Why the pull request is more than a small chore, "" when it is one: it closes no ticket or only chores
    (`types`, {ticket: its type}), touches no owner path and no guard file, and changes at most CHORE_FILES files and
    CHORE_LINES lines outside tests."""
    for number, kind in facts["types"].items():
        if kind != "chore":
            return f"it closes #{number}, {f'of type {kind}' if kind else 'which has no type'}"
    why, guard = owner_waits(facts), _touched(facts, GUARD_FILES)
    if why or guard:
        return why or f"it touches {guard}, a guard file"
    files, lines = facts["nontest_files"], facts["nontest_lines"]
    if files > CHORE_FILES or lines > CHORE_LINES:
        return (f"it changes {files} files and {lines} lines outside tests (at most {CHORE_FILES} and "
                f"{CHORE_LINES})")
    return ""


def judge(facts):
    """(ALLOW, OWNER or REFUSE, the reason) for the facts of one head (gather_facts). REFUSE: no check ran, the latest
    harness review does not cover the head, or there is none and the change is more than a small chore. OWNER: nothing
    is missing, and only the owner lands one of its paths. No flag reaches this, and the review's findings are the
    caller's."""
    ran, why = check_ran(facts["checks"])
    if not ran:
        return REFUSE, f"{why} at its head"
    review, head = facts["review"], facts["head"][:7]
    if review is None:
        why = above_chore(facts)
        if why:
            return REFUSE, f"no harness review covers its head {head}, and it is more than a small chore: {why}"
    elif not facts["covered"]:
        return REFUSE, (f"the latest harness review ({review.get('submitted_at')}) is of "
                        f"{facts['reviewed'][:7] or 'no commit'}, and the head {head} is not that commit with only "
                        "clean merges of main after it")
    why = owner_waits(facts)
    if why:
        return OWNER, why
    return ALLOW, "a harness review covers its head" if review else "it is a small chore whose check ran"


# --------------------------------------------------------------- the facts, from gh and git
def main_env(main, deadline=None, ref="origin/main"):
    """The `env` of the .claude/settings.json committed at `ref`; {} only when that commit has no such file
    (git ls-tree lists none). Problem for a git call that fails, a file that is not JSON or an `env` that is not an
    object: settings.committed_env answers {} to all of these, which would drop the owner's list."""
    if not git_out(main, "ls-tree", ref, "--", SETTINGS, deadline=deadline).strip():
        return {}
    text = git_out(main, "show", f"{ref}:{SETTINGS}", deadline=deadline)
    name = ref.rpartition("/")[2]
    try:
        data = json.loads(text)
    except ValueError:
        raise Problem(f"{SETTINGS} on {name} is not JSON") from None
    env = data.get("env", {}) if isinstance(data, dict) else None
    if not isinstance(env, dict):
        raise Problem(f"{SETTINGS} on {name} has no env object")
    return env


def git_out(main, *args, deadline=None):
    return autoland.git_call(main, *args, deadline=deadline).stdout


def path_facts(main, slug, number, deadline=None):
    """What PR `number` of `slug` changes, as GitHub lists it now, beside main's settings after a fetch of origin:
    {files (a rename's old path too), nontest_files, nontest_lines, project_paths (the HARNESS_MANUAL_PATHS main
    commits)}. Problem when any of it cannot be read whole, `deadline` (a time.monotonic() value) passing included."""
    autoland.fetch_origin(main, deadline=deadline)
    env = main_env(main, deadline)
    listed = env.get("HARNESS_MANUAL_PATHS", "")
    if isinstance(listed, bool) or not isinstance(listed, (str, int, float)):
        raise Problem(f"HARNESS_MANUAL_PATHS in {SETTINGS} on main is not a string")
    tests = autoland.committed_test_patterns(main, env=env)
    files, count, lines = autoland._files(main, slug, number, tests, deadline)
    if len(files) >= FILES_LISTED:
        raise Problem(f"GitHub lists at most {FILES_LISTED} changed files, so its list may be cut")
    return {"files": files, "nontest_files": count, "nontest_lines": lines, "project_paths": patterns(str(listed))}


def ticket_types(main, view, deadline=None):
    """{ticket: its type, None without one} of the tickets the PR `view` closes, read through REST; a ticket with
    several type labels has the board's (cost.LABEL_TYPES, the first present wins)."""
    types = {}
    for ref in as_list(view.get("closingIssuesReferences")):
        n = ref.get("number")
        if isinstance(n, int) and n not in types:
            rest = Rest(main, timeout=autoland.time_left(deadline, autoland.GH_TIMEOUT))
            issue = Issues(rest).view(n, "labels")
            if not isinstance(issue, dict):
                raise Problem(f"gh issue view {n} printed no issue")
            types[n] = label_fields([label["name"] for label in issue["labels"]])["type"]
    return types


def gather_facts(main, slug, number, view, deadline=None):
    """The facts judge reads about PR `number` of `slug`, for the head its `view` shows (gh pr view's headRefOid,
    headRefName, statusCheckRollup and closingIssuesReferences, read by the caller, who pins the merge to that head):
    path_facts' and {head, checks, reviews (all of them, for the caller's findings), review (the latest harness
    review or None), reviewed (its commit, "" for none), covered (autoland.at_head), types (ticket_types, read only
    when there is no review, else None)}. Problem naming the first call that fails or outlives `deadline`."""
    head = str(view.get("headRefOid") or "")
    if not head:
        raise Problem(f"gh pr view {number} printed no headRefOid")
    facts = path_facts(main, slug, number, deadline)
    pull = f"repos/{slug}/pulls/{number}"
    reviews = autoland._pages(["api", "--paginate", f"{pull}/reviews"], main, deadline)
    review = autoland.newest_review(reviews)
    reviewed = str(review.get("commit_id") or "") if review else ""
    covered = reviewed == head
    if reviewed and not covered:
        commits = autoland._pages(["api", "--paginate", f"{pull}/commits"], main, deadline)
        covered = autoland.at_head(main, reviewed, head, str(view.get("headRefName") or ""), commits, deadline)
    facts.update(head=head, checks=autoland.check_entries(view.get("statusCheckRollup")), reviews=reviews,
                 review=review, reviewed=reviewed, covered=covered,
                 types=ticket_types(main, view, deadline) if review is None else None)
    return facts
