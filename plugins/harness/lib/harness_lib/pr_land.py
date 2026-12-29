"""Pull request landing, catch-up, cleanup, canary, and receipt persistence (#787)."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

from harness_lib.active_plugin import publish_snapshot as publish_active_plugin
from harness_lib.merge_rule import BY_HAND, OWNER, REFUSE, RETRY, check_ran, gather_facts as rule_facts, judge, \
    owner_waits, path_facts
from harness_lib.pr_core import *
from harness_lib.pr_gates import *
from harness_lib.pr_review import *
from harness_lib.pr_findings import *
from harness_lib.pr_revert import *

LAND_OUTCOMES = ("landed", "pending", "ci-failure", "not-started", "uncovered-review", "conflict", "manual-land",
                 "refused", "post-merge")
CANARY_RESULTS = ("healthy", "degraded", "failed", "none", "skipped")    # a canary that finished, or never ran
HEAD_MODIFIED = "head branch was modified"    # GitHub's refusal of a merge whose --match-head-commit is stale
LAND_EXITS = {"landed": 0, "pending": 8, "manual-land": OWNER_LANDS}

def worktree_for(main, branch):
    """The path of the worktree that has `branch` checked out, or None."""
    return next((w.path for w in worktree_entries(main, git_ok) if w.branch == branch), None)


def stop_land_cleanup(number, reason, commits=""):
    if commits:
        print(f"Commits absent from the merged PR head:\n{commits}")
        sys.stdout.flush()
    raise Problem(f"PR #{number} is merged, but {reason}; cleanup stopped "
                  f"(harness-pr land {number} --discard finishes it)")


def cleanup_tip(main, number, branch):
    """The current local branch tip, or empty when the branch is absent."""
    try:
        ref = git(main, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    except Problem as err:
        stop_land_cleanup(number, f"could not read the tip of {branch}: {err}")
    if ref.returncode == 1 and not ref.stderr:
        return ""
    tip = ref.stdout.strip()
    if ref.returncode != 0 or not tip:
        stop_land_cleanup(number, f"could not read the tip of {branch}: "
                          f"{last_line(ref.stderr) or f'exit {ref.returncode}'}")
    return tip


def check_cleanup_tip(main, number, branch, tip, head):
    """Only a branch whose history is in the exact merged PR head is safe to delete."""
    commits = ""
    try:
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", head):
            raise Problem("GitHub did not report the merged PR head (headRefOid)")
        if git(main, "--no-replace-objects", "cat-file", "-t", head).stdout.strip() != "commit":
            git_ok(main, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "origin",
                   f"refs/pull/{number}/head", timeout=PUSH_TIMEOUT)
            if git(main, "--no-replace-objects", "cat-file", "-t", head).stdout.strip() != "commit":
                raise Problem(f"the fetched PR ref did not supply commit {head}")
        ancestry = git(main, "--no-replace-objects", "merge-base", "--is-ancestor", tip, head)
        if ancestry.returncode == 0:
            return
        if ancestry.returncode != 1:
            raise Problem(f"git merge-base failed: {last_line(ancestry.stderr) or f'exit {ancestry.returncode}'}")
        commits = git_ok(main, "--no-replace-objects", "log", "--oneline", f"{head}..{tip}", "--").strip()
    except Problem as err:
        stop_land_cleanup(number, f"could not verify {branch} against the merged PR head: {err}")
    stop_land_cleanup(number, f"branch {branch} holds commits absent from the merged PR head {head[:12]}", commits)


def require_same_cleanup_tip(main, number, branch, tip, head):
    current = cleanup_tip(main, number, branch)
    if current != tip:
        if current:
            check_cleanup_tip(main, number, branch, current, head)
        stop_land_cleanup(number, f"the tip of {branch} changed during cleanup")


def delete_land_branch(main, branch, tip):
    """Keep branch -D's checked-out-branch check and verify the tip while Git holds the ref lock."""
    prior_hook = git_ok(main, "rev-parse", "--path-format=absolute", "--git-path", "hooks/reference-transaction").strip()
    with tempfile.TemporaryDirectory(prefix="harness-land-") as folder:
        hook = Path(folder, "reference-transaction")
        write_text(hook, r"""#!/bin/sh
if [ "$1" = prepared ]; then
    # Git may have already removed the packed ref in an earlier transaction.
    current=$(git rev-parse --verify --quiet "$HARNESS_LAND_REF" </dev/null) || [ "$?" -eq 1 ] || exit 1
    if [ -n "$current" ] && [ "$current" != "$HARNESS_LAND_TIP" ]; then
        printf '%s\n' "branch tip changed during cleanup" >&2
        exit 1
    fi
fi
if [ -x "$HARNESS_LAND_PRIOR_HOOK" ]; then
    export GIT_CONFIG_PARAMETERS="$HARNESS_LAND_PRIOR_CONFIG"
    exec "$HARNESS_LAND_PRIOR_HOOK" "$@"
fi
""", prefix=".harness-pr-")
        hook.chmod(0o700)
        prior_config = os.environ.get("GIT_CONFIG_PARAMETERS", "")
        quoted_folder = folder.replace("'", "'\\''")
        env = dict(os.environ, GIT_CONFIG_PARAMETERS=f"{prior_config} 'core.hooksPath={quoted_folder}'".lstrip(),
                   HARNESS_LAND_PRIOR_CONFIG=prior_config, HARNESS_LAND_PRIOR_HOOK=prior_hook,
                   HARNESS_LAND_REF=f"refs/heads/{branch}", HARNESS_LAND_TIP=tip)
        return git(main, "branch", "-D", branch, env=env)


def view_files(data):
    """The changed paths a `gh pr view --json files` answer holds (GitHub stops at 100)."""
    return [f["path"] for f in as_list(data.get("files")) if isinstance(f, dict) and isinstance(f.get("path"), str)
            and f["path"]]


def changed_files(repo, number, cwd):
    """Every path PR `number` changes, in GitHub's order, from the paginated files endpoint (`gh pr view --json
    files` stops at 100). --slurp makes gh print one array of the page arrays instead of the pages back to back."""
    endpoint = f"repos/{repo.slug()}/pulls/{number}/files?per_page=100"
    pages = gh_json(["api", endpoint, "--paginate", "--slurp"], cwd)
    if not isinstance(pages, list):
        raise Problem(f"gh api {endpoint} printed no list of files")
    paths = []
    for page in pages:
        for f in (page if isinstance(page, list) else [page]):
            name = f.get("filename") if isinstance(f, dict) else None
            if isinstance(name, str) and name:
                paths.append(name)
    return paths


def resolution_body(data, files, sha, url):
    """The `**Resolution**` comment for a landed PR, from `gh pr view --json body,url` and its changed `files`: the
    Summary and Notes sections, the files changed, the Definition of done as landed, the red-run and verify lines, the PR and
    the squash sha. What the body lacks is left out."""
    body = data.get("body") or ""
    sections = body_sections(body)
    red, verify = evidence(without_section(body, "notes"))     # the proof lines are the Tests', not the Notes'
    url = data.get("url") or url
    parts = [RESOLUTION]
    if sections.get("summary", "").strip():
        parts += ["", sections["summary"]]
    if sections.get("notes", "").strip():
        parts += ["", "Notes:", sections["notes"]]
    if files:
        parts += ["", f"Files changed ({len(files)}):"] + [f"- `{path}`" for path in files]
    if sections.get("definition of done", "").strip():
        parts += ["", "Definition of done:", sections["definition of done"]]
    closing = ([red] if red else []) + ([f"Verify: {verify}"] if verify else []) \
        + ([f"PR: {url}"] if url else []) + ([f"Squash commit: {sha}"] if sha else [])
    if closing:
        parts += [""] + closing
    return "\n".join(parts)


def landed_here(body, sha, pr):
    """Whether a (non-Resolution) comment records this landing: `Landed in <sha>` with this sha as a whole token,
    or `Landed in PR #<pr>` with this number as a whole token; an earlier pass's `Landed in` does not count."""
    marks = [rf"{LANDED} PR #{pr}(?!\d)"] + ([rf"{LANDED} {re.escape(sha)}(?![0-9A-Za-z])"] if sha else [])
    return any(re.search(mark, body) for mark in marks)


def resolution_here(body, url):
    """Whether a comment is this landing's Resolution: a `**Resolution**` whose `PR:` line is this PR's `url`."""
    return bool(url) and body.startswith(RESOLUTION) \
        and any(line.strip() == f"PR: {url}" for line in body.splitlines())


def cost_block(repo, number, pr, landed_by):
    """`harness-work cost N --pr P --markdown --landed-by loop|hand` for the ticket, stripped; "" when it prints
    nothing. A run that fails, times out or cannot start is one warning line and "": the land goes on without
    the block."""
    try:
        done = tool("harness-work", ["cost", str(number), "--pr", str(pr), "--markdown", "--landed-by", landed_by,
                                     "--repo", repo.main], repo.main, check=False)
    except Problem as err:
        warn("harness-pr", f"no cost block for #{number}: {err}")
        return ""
    if done.returncode != 0:
        warn("harness-pr", f"no cost block for #{number}: {first_line(done.stderr) or f'exit {done.returncode}'}")
        return ""
    return (done.stdout or "").strip()


def land_ticket(repo, number, sha, pr, resolution, url=None, landed_by="hand"):
    """Close the ticket when GitHub has not, drop its status labels, comment the Resolution (`resolution()`, with
    the Cost block recording `landed_by`) and
    then `Landed in <sha>` unless the ticket already has this landing's own (a resumed land; this landing's
    `Landed in` there means both are), check its epic. Only this landing's comments count: `Landed in` this sha
    or this PR (with no sha, the Squash commit of this PR's Resolution), and a Resolution naming this PR's
    `url`; a reopened ticket's earlier pass leaves its own, which
    do not, so its second landing gets a Resolution and `Landed in` of its own. (summary, error)."""
    done = []
    ticket = issues(repo.main)
    try:
        info = ticket.view(number, TICKET_FIELDS)
        info = info if isinstance(info, dict) else {}
        if str(info.get("state", "")).upper() != "CLOSED":
            board(repo, "close", str(number))
            done.append("closed")
        else:
            done.append("closed by GitHub")
        statuses = [label.get("name") for label in as_list(info.get("labels"))
                    if str(label.get("name") or "").startswith("status:")]
        if statuses:
            ticket.edit_labels(number, remove=statuses)
            done.append("status labels removed")
        bodies = [(c.get("body") or "").lstrip() for c in as_list(info.get("comments"))]
        mine = [b for b in bodies if resolution_here(b, url)]
        # no sha this run: an earlier run of this landing that knew it left it as its Resolution's Squash commit
        shas = [sha] if sha else [m.group(1) for b in mine
                                  for m in re.finditer(r"^\s*Squash commit: (\S+)\s*$", b, re.MULTILINE)]
        if any(landed_here(b, s, pr) for b in bodies if not b.startswith(RESOLUTION) for s in shas or [""]):
            done.append("landed comment already there")
        else:
            # the Resolution goes first: a land that stops between the two still finds `Landed in` missing
            if not mine:
                text = resolution()                # the PR's, shared by its tickets; the Cost block is this one's
                block = cost_block(repo, number, pr, landed_by)
                board(repo, "comment", str(number), "--body", f"{text}\n\n{block}" if block else text)
            board(repo, "comment", str(number), "--body", f"{LANDED} {sha}" if sha else f"{LANDED} PR #{pr}")
            done.append("commented")
        parent = ticket_parent(repo, number)
        if parent:
            said = first_line(board(repo, "epic-check", str(parent)))
            done.append(f"epic check: {said or f'#{parent} checked'}")
    except Problem as err:
        return f"#{number} {', '.join(done) or 'unchanged'}", str(err)
    return f"#{number} {', '.join(done)}", None


class LandStop(Problem):
    """A land stopping before the merge for a reason land --json names: its `outcome` (ci-failure, not-started,
    conflict, uncovered-review, pending; any plain Problem before the merge is refused) and the evidence it carries."""

    def __init__(self, message, outcome, **evidence):
        super().__init__(message)
        self.outcome, self.evidence = outcome, evidence


def land_document(number):
    """land --json's document before anything is known (docs/design.md has each field)."""
    return {"pr": number, "outcome": None, "head": None, "checks_state": None, "failed": [], "reviewed_head": None,
            "catch_up_head": None, "conflicts": [], "merged": None, "merge_commit": None, "cleanup": None,
            "canary": None, "revert": None, "reason": None}


class Landing:
    """What a land knows as it goes: the --json document, and (--json only) its receipt lands/<P>.json in the
    repository's state area, written at the merge boundary and at each step after it. A plain land writes no
    receipt; it reads one only to leave alone a merged PR whose --json land finished."""

    def __init__(self, repo, number, as_json):
        self.repo, self.number, self.as_json = repo, number, as_json
        self.path = repo.state("lands", f"{number}.json")
        self.phase = None                     # None before the merge; merging, merged, completed
        self.doc = land_document(number)

    @contextlib.contextmanager
    def lock(self):
        """The PR's land lock (flock on lands/<P>.lock, gone with the process however it ends), held for the whole
        land; another land of the same PR holding it refuses this one at once, changing nothing. A plain land that
        cannot open the lock file warns and goes on as before; --json refuses."""
        path, held = Path(self.repo.state("lands", f"{self.number}.lock")), None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            held = path.open("a")             # created when missing, never written: only its flock counts
        except OSError as err:
            if self.as_json:
                raise Problem(f"cannot open the land lock {short_home(str(path))}: {err.strerror or err}; "
                              "nothing landed") from None
            warn("harness-pr", f"cannot open the land lock {short_home(str(path))} ({err.strerror or err}); "
                               "landing without it")
        if held is None:
            yield
            return
        with held:
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Problem(f"another land of PR #{self.number} is running; nothing done") from None
            except OSError as err:
                raise Problem(f"cannot lock {short_home(str(path))}: {err.strerror or err}; nothing done") from None
            yield

    def note(self, **evidence):
        """Evidence for the document; nothing written (before the merge a land leaves no receipt)."""
        self.doc.update(evidence)

    def judged(self, view):
        """The head, its checks and whether it is merged, from a view the land judged."""
        entries = check_entries(view.get("statusCheckRollup"))
        self.doc.update(head=str(view.get("headRefOid") or "") or None, checks_state=overall(entries),
                        failed=[e["name"] for e in entries if e["bucket"] == "fail"],
                        merged=str(view.get("state") or "OPEN").upper() == "MERGED")

    def record(self, phase=None, **evidence):
        """Note `evidence` and move to `phase`; --json writes the receipt. One that cannot be written at the merge
        boundary refuses (nothing merged); after the merge it is a warning, and a retry finds the land unfinished."""
        self.doc.update(evidence)
        phase = phase or self.phase
        if self.as_json:
            try:
                write_json(self.path, dict(self.doc, phase=phase, at=now_iso()), prefix=".land-")
            except OSError as err:
                said = f"cannot write the land receipt {short_home(self.path)}: {err.strerror or err}"
                if phase == "merging":
                    raise Problem(said + "; nothing merged") from None
                warn("harness-pr", said)
        self.phase = phase

    def receipt(self, sha):
        """(the receipt, why it cannot vouch for GitHub's merge commit `sha` or None)."""
        if not os.path.exists(self.path):
            return None, f"no receipt of a --json land ({short_home(self.path)})"
        kept = read_json(self.path)
        if not isinstance(kept, dict) or kept.get("pr") != self.number:
            return None, f"its receipt {short_home(self.path)} is unreadable"
        if not sha:
            return None, "GitHub named no merge commit"
        if kept.get("phase") == "merging" and not kept.get("merge_commit"):
            return None, "its land was interrupted at the merge"
        if kept.get("merge_commit") != sha:
            return None, f"its receipt names {str(kept.get('merge_commit') or 'no merge commit')[:12]}, not {sha[:12]}"
        return kept, None

    def finished(self, sha):
        """Whether a --json land of this PR landed it as GitHub's merge commit `sha` and finished every step."""
        kept, _ = self.receipt(sha)
        return bool(kept) and kept.get("phase") == "completed" and kept.get("outcome") == "landed"

    def settle(self):
        """--json on a merged PR: never resumed. A completed receipt naming GitHub's merge commit is the document
        again; anything else is the post-merge handoff, vouching only for the steps a matching receipt recorded as
        finished (cleanup done, a canary result), every other step unknown."""
        number, sha, why = self.number, "", None
        try:
            merged = pr_view(self.repo, number, "mergeCommit", self.repo.main).get("mergeCommit")
            sha = str(merged.get("oid") or "") if isinstance(merged, dict) else ""
        except Problem as err:
            why = f"its merge commit could not be read: {err}"
        kept, unmatched = self.receipt(sha)
        if kept and kept.get("phase") == "completed" and kept.get("outcome") in LAND_OUTCOMES:
            self.doc = {key: kept.get(key, value) for key, value in self.doc.items()}
            return
        self.doc.update(outcome="post-merge", merged=True, merge_commit=sha or None, cleanup="unknown",
                        canary="unknown")
        if kept:
            self.doc.update({key: kept.get(key) for key in ("head", "checks_state", "failed", "reviewed_head",
                                                             "catch_up_head", "revert")})
            if kept.get("cleanup") == "done":
                self.doc["cleanup"] = "done"
            if kept.get("canary") in CANARY_RESULTS:
                self.doc["canary"] = kept["canary"]
            why = "its land stopped or was interrupted after the merge"
        self.doc["reason"] = (f"PR #{number} is merged{f' as {sha[:12]}' if sha else ''}, but {why or unmatched}; "
                              f"nothing replayed: harness-pr land {number} finishes it")

    def stopped(self, err):
        """The document for a land that raised `err`: before the merge its outcome (LandStop's, else refused);
        at the merge, what GitHub says happened; after it, the post-merge handoff, kept in the receipt."""
        reason = one_line(err) if isinstance(err, Problem) else f"{type(err).__name__}: {one_line(err)}"
        if self.phase is None:
            stop = err if isinstance(err, LandStop) else None
            self.doc.update(stop.evidence if stop else {}, outcome=stop.outcome if stop else "refused",
                            reason=reason)
        elif self.phase == "merging":        # the merge call failed or never answered: ask GitHub
            try:
                seen = pr_view(self.repo, self.number, "state,mergeCommit", self.repo.main)
            except Problem as again:
                self.doc.update(outcome="post-merge", merged=None, cleanup="unknown", canary="unknown",
                                reason=f"{reason}; whether PR #{self.number} merged is unknown ({one_line(again)})")
                return
            if str(seen.get("state") or "").upper() != "MERGED":
                self.doc.update(outcome="refused", merged=False, reason=reason)
                return
            merged = seen.get("mergeCommit")
            sha = str(merged.get("oid") or "") if isinstance(merged, dict) else ""
            self.doc.update(outcome="post-merge", merged=True, merge_commit=sha or None, cleanup="unknown",
                            canary="unknown", reason=f"{reason}; but GitHub shows PR #{self.number} merged")
        elif self.phase == "merged":
            canary = "unknown" if self.doc["canary"] == "running" else self.doc["canary"]
            self.record(outcome="post-merge", cleanup="done" if self.doc["cleanup"] == "done" else "stopped",
                        canary=canary, reason=reason)


def red_stop(repo, number, entries, head=None):
    """The LandStop for red checks (`head` named by the catch-up): not-started when every failed one is a job GitHub
    never started (never_started, the judgment of harness-pr checks --head), else ci-failure."""
    at, end = (f" at {head[:7]}", "; nothing landed") if head else ("", "")
    never = never_started(repo, entries)
    if never:
        return LandStop(not_started_text(number, never, at + end), "not-started")
    return LandStop(f"checks are red on PR #{number}{at}: " + ", ".join(
        f"{e['name']} ({e['state'].lower()})" for e in entries if e["bucket"] == "fail") + end, "ci-failure")


def merge_preconditions(repo, number, view, landing):
    """Refuse a draft, a conflict, checks that are red or still running, or a head where no check ran
    (merge_rule.check_ran), whatever the flags; the view, fetched again while GitHub has not worked out
    mergeability. The checks judged are the returned view's own, at the headRefOid that is merged."""
    main = repo.main
    if view.get("isDraft"):
        raise Problem(f"PR #{number} is a draft; harness-pr ready {number} first")
    interval = poll_interval()
    for _ in range(MERGEABLE_RETRIES):
        if str(view.get("mergeable") or "").upper() != "UNKNOWN":
            break
        time.sleep(min(MERGEABLE_SLEEP, interval))
        view = pr_view(repo, number, LAND_FIELDS, main)
    landing.judged(view)
    mergeable = str(view.get("mergeable") or "").upper()
    if mergeable == "CONFLICTING":
        raise LandStop(f"PR #{number} conflicts with main; update the branch, then land again", "conflict")
    if mergeable == "UNKNOWN":
        warn("harness-pr", f"GitHub has not worked out whether PR #{number} merges cleanly; trying the merge")
    entries = check_entries(view.get("statusCheckRollup"))
    checks = overall(entries)
    if checks == "failure":
        raise red_stop(repo, number, entries)
    if checks == "pending":
        raise LandStop(f"checks are still running on PR #{number}: " + ", ".join(
            e["name"] for e in entries if e["bucket"] == "pending") + f"; harness-pr checks {number} --wait",
                       "pending")
    ran, why = check_ran(entries)
    if not ran:
        raise Problem(f"PR #{number}: {why} at its head; a land needs a check run that succeeded, whatever the flags; "
                      f"nothing merged; {BY_HAND}")
    return view


def land_gate(repo, number, view, accept, landing):
    """The head checks that hold for any land, at the view's headRefOid: not behind main; the merge rule
    (merge_rule.judge, #843) over facts read now: above a small chore the latest harness review covers the head, of
    the head itself or of a commit the head adds only clean merges of main to (autoland.at_head); the independent
    review a project configures; and that review's findings (findings_gate). A failed read any of them needs refuses
    whatever the flags. Why only the owner lands the PR (an owner path), "" when anyone may: --loop leaves it to
    him, and without --loop it lands, as a manual-land PR does."""
    main, head, branch = repo.main, str(view.get("headRefOid") or ""), str(view.get("headRefName") or "")
    try:
        if not head:
            raise Problem(f"gh pr view {number} printed no headRefOid")
        slug = repo.slug()
        behind = behind_main(main, slug, head)
    except Problem as err:
        raise Problem(f"cannot check whether PR #{number} is behind main: {err}") from None
    if behind:
        raise Problem(f"PR #{number} is behind main by {plural(behind, 'commit')} at {head[:7]}; merge origin/main "
                      f"into {branch or 'its branch'} and push, then harness-pr land {number} once the checks at "
                      "the new head are green")
    try:
        facts = rule_facts(main, slug, number, view)
    except Problem as err:
        raise Problem(f"cannot check whether a harness review of PR #{number} covers its head {head[:7]}, or whether "
                      f"it needs one: {err}; nothing merged; {RETRY}") from None
    review, reviewed = facts["review"], facts["reviewed"]
    landing.note(reviewed_head=reviewed or None)
    gap = independence_gap(main, repo.key, lambda: closing_numbers(view), reviewed)
    if gap and gap[0] == NO_INDEPENDENT:      # the configured independent review (#658), whatever the flags
        raise Problem(f"PR #{number}: {gap[1]}; nothing landed; {BY_HAND}")
    verdict, why = judge(facts)               # its check rule passed: merge_preconditions judged this same view
    if verdict == REFUSE or gap:
        raise LandStop(f"PR #{number}: {why if verdict == REFUSE else gap[1]}; review the head"
                       f"{' again' if review else ''}, then harness-pr land {number}; {BY_HAND}", "uncovered-review")
    if review is not None:
        findings_gate(repo, slug, number, view, review, facts["reviews"], accept)
    return why if verdict == OWNER else ""


def findings_gate(repo, slug, number, view, review, reviews, accept):
    """Refuse the high or medium findings of `review`, the latest harness review, which covers the view's head,
    whatever the commit dates (review_gate's date rule is ready's only), less those the owner dismissed (undismissed:
    the tickets the PR closes and the PR itself; `reviews` are the PR's); low findings never refuse.
    --accept-findings turns only this refusal, or a failed read of the review's inline comments, into a warning
    naming every listed high or medium finding, and reads no dismissal (they cannot change whether it lands)."""
    try:
        found, unlisted = review_findings(repo, slug, number, review)
    except Problem as err:
        if not accept:
            raise Problem(f"cannot check the harness review findings of PR #{number}: {err}") from None
        warn("harness-pr",
             f"cannot check the harness review findings of PR #{number} ({err}); landing it (--accept-findings)")
        return
    blocking = [f for f in found if f["severity"] != "low"]
    if blocking and not accept:               # a listed blocker, no override: read the owner's dismissals (#516)
        blocking = undismissed(repo, number, lambda: closing_numbers(view), reviews, blocking)
    if not blocking and not unlisted:
        return
    said = unaddressed(number, review, [f["text"] for f in blocking], unlisted,
                       "no commit after it" if review.get("commit_id") == view.get("headRefOid")
                       else "only clean merges of main after it")
    if not accept:
        raise Problem(said + f"; fix them and push, or harness-pr land {number} --accept-findings to land it anyway")
    warn("harness-pr", said + "; landing it (--accept-findings)")


def catch_up_worktree(main, number, branch, head):
    """The worktree to merge main in for PR `number`: the one with `branch` checked out, clean (nothing git status
    lists), its HEAD the PR's head `head`; else Problem, before anything changes."""
    wt = worktree_for(main, branch) if branch else None
    if not wt or not os.path.isdir(wt):
        raise Problem(f"PR #{number} is behind main, but no worktree has {branch or 'its branch'} checked out to "
                      "merge origin/main in; nothing merged")
    dirty = dirty_files(wt)
    if dirty:
        raise Problem(f"PR #{number} is behind main, but its worktree {wt} has uncommitted changes: "
                      f"{listing(dirty)}; nothing merged")
    at = git_ok(wt, "rev-parse", "HEAD").strip()
    if at != head:
        raise Problem(f"PR #{number} is behind main, but its worktree {wt} is at {at[:7]}, not the PR's head "
                      f"{head[:7]}; nothing merged")
    return wt


def merge_main_into(repo, number, branch, head):
    """One catch-up round in the head branch's worktree (catch_up_worktree): git fetch origin; git merge-tree of
    the head and origin/main, whose conflicts refuse naming the files before the worktree changes; git merge of that
    origin/main and git push of the branch (a failed push undoes the merge). The pushed merge commit's sha."""
    wt = catch_up_worktree(repo.main, number, branch, head)
    fetched = git(wt, "fetch", "origin", timeout=PUSH_TIMEOUT)
    if fetched.returncode != 0:
        raise Problem(f"git fetch origin failed in {wt}: {last_line(fetched.stderr) or f'exit {fetched.returncode}'}"
                      "; nothing merged")
    tip = git_ok(wt, "rev-parse", "--verify", "origin/main^{commit}").strip()
    tried = git(wt, "merge-tree", "--write-tree", "--name-only", "-z", head, tip)
    if tried.returncode == 1:                 # the tree's oid, then the conflicted files, then an empty field
        names = tried.stdout.split("\0")[1:]
        names = names[:names.index("")] if "" in names else names
        raise LandStop(f"merging origin/main ({tip[:7]}) into {branch} conflicts in {listing(names) or 'some files'}; "
                       f"nothing merged: merge it in {wt} and push, then harness-pr land {number} --catch-up",
                       "conflict", conflicts=names)
    if tried.returncode != 0:
        raise Problem(f"git merge-tree failed in {wt}: {last_line(tried.stderr) or f'exit {tried.returncode}'}; "
                      "nothing merged")
    merged = git(wt, "merge", "--no-ff", "--no-edit", "-m", f"Merge origin/main into {branch}", tip)
    if merged.returncode != 0:
        if git(wt, "rev-parse", "--quiet", "--verify", "MERGE_HEAD").returncode == 0:
            git(wt, "merge", "--abort")
        raise Problem(f"git merge of origin/main failed in {wt}: "
                      f"{last_line(merged.stderr) or last_line(merged.stdout) or f'exit {merged.returncode}'}; "
                      "nothing pushed")
    sha = git_ok(wt, "rev-parse", "HEAD").strip()
    pushed = git(wt, "push", "origin", branch, timeout=PUSH_TIMEOUT)
    if pushed.returncode != 0:
        undone = git(wt, "reset", "--quiet", "--keep", head).returncode == 0
        raise Problem(f"git push origin {branch} failed: {last_line(pushed.stderr) or f'exit {pushed.returncode}'}; "
                      + ("the merge was undone, nothing pushed" if undone else f"the merge {sha[:7]} is in {wt}, "
                                                                               "not pushed"))
    ticket = TICKET_BRANCH.match(branch)
    if ticket:
        try:
            remember_milestone(repo.key, int(ticket.group(1)), "catch-up pushed", sha, now_iso())
        except OSError as err:
            warn("harness-pr", f"could not record catch-up time: {err}")
    print(f"Merged origin/main ({tip[:7]}) into {branch} as {sha[:7]} and pushed it.")
    sys.stdout.flush()
    return sha


def catch_up_command(args):
    """The land --catch-up command as given, to run again after exit 8."""
    words = ["harness-pr", "land", str(args.number), "--catch-up"]
    if args.rounds != CATCH_UP_ROUNDS:
        words += ["--rounds", str(args.rounds)]
    if args.timeout != CATCH_UP_TIMEOUT:
        words += ["--timeout", f"{args.timeout:g}"]
    return " ".join(words + [f for f, on in (("--discard", args.discard),
                                             ("--accept-findings", args.accept_findings),
                                             ("--loop", args.loop), ("--json", getattr(args, "json", False)))
                             if on])


def catch_up(repo, number, view, args, landing):
    """land --catch-up, before the land's preconditions, from the PR view `view`. Each round, while the head is
    behind main and --rounds allows: merge origin/main into the branch and push it (merge_main_into). Then the
    checks at the head, after a push read only from a view whose headRefOid is the pushed merge, polled as checks
    --wait polls; main moving in the meantime takes another round. While nothing is pending and no check ran
    (merge_rule.check_ran), at a pushed merge or not, a check run may still register: NO_CHECKS_POLLS polls of that,
    and the view goes to merge_preconditions, which refuses it. Red checks at a pushed merge, or at a head that is
    not behind, refuse naming them; behind with no round left refuses naming the rounds. The latest view once the
    head is not behind and its checks are done; None, the way forward printed, when --timeout seconds (one deadline
    for every round's waits) run out first."""
    main, slug = repo.main, repo.slug()
    interval, started = poll_interval(), time.monotonic()
    deadline = started + args.timeout
    left, want, empty = args.rounds, None, 0
    while True:
        if str(view.get("state") or "OPEN").upper() != "OPEN":
            return view                       # merged or closed meanwhile: the land says what that means
        head = str(view.get("headRefOid") or "")
        if not head:
            raise Problem(f"gh pr view {number} printed no headRefOid")
        landing.judged(view)
        if want is None or head == want:      # until GitHub shows the pushed merge, its checks are not these
            entries = check_entries(view.get("statusCheckRollup"))
            checks = overall(entries)
            if want and checks == "failure":
                raise red_stop(repo, number, entries, head)
            try:
                behind = behind_main(main, slug, head)
            except Problem as err:
                raise Problem(f"cannot check whether PR #{number} is behind main: {err}") from None
            if behind and not left:
                raise Problem(f"PR #{number} is still behind main by {plural(behind, 'commit')} at {head[:7]} after "
                              f"{plural(args.rounds, 'catch-up round')} (--rounds {args.rounds}); nothing landed; "
                              f"{catch_up_command(args)} once main is quieter")
            if behind:
                branch = str(view.get("headRefName") or "")
                want, left, empty = merge_main_into(repo, number, branch, head), left - 1, 0
                landing.note(catch_up_head=want)
            elif checks == "failure":
                raise red_stop(repo, number, entries, head)
            elif checks == "pending":
                empty = 0
            else:
                ran, empty = check_ran(entries)[0], empty + 1
                if ran or empty >= NO_CHECKS_POLLS:
                    if ran and want:
                        print(f"checks green at {head[:7]}")
                        sys.stdout.flush()
                    return view
        if time.monotonic() + interval > deadline:
            waited = f"after {round(time.monotonic() - started)} s"
            if want and head != want:
                said = f"PR #{number}: GitHub does not show the pushed merge {want[:7]} as its head yet {waited}"
            else:
                pending = ", ".join(e["name"] for e in entries if e["bucket"] == "pending") or "no check ran yet"
                said = f"PR #{number}: checks pending at {head[:7]} {waited}: {pending}"
            print(said)
            print(f"Run the same command again: {catch_up_command(args)}")
            landing.note(reason=f"{said}; run the same command again")
            return None
        time.sleep(interval)
        view = pr_view(repo, number, LAND_FIELDS, main)


def smoke_limit(main):
    """HARNESS_SMOKE_TIMEOUT in seconds: the environment, else `env` in the main checkout's .claude/settings.json
    (never the cwd's: a land may run from the ticket worktree it removes), else 300. A value that is not a positive
    finite number is one warning and the default."""
    raw = setting("HARNESS_SMOKE_TIMEOUT", settings_env(main, ("settings.json",)))
    if raw is None:
        return SMOKE_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if value > 0 and math.isfinite(value):
        return value
    warn("harness-pr", f"HARNESS_SMOKE_TIMEOUT={raw!r} is not a positive number of seconds; using {SMOKE_TIMEOUT:g}")
    return SMOKE_TIMEOUT


def land_canary(repo, number, sha, tickets, landing):
    """The canary after a land that pulled the main checkout (harness_lib.canary's run_canary): healthy changes
    nothing; degraded is one warning and a comment on each ticket, nothing reverted; failed reverts the merge `sha`
    on main as `revert` does (revert_landed, the canary's output as the evidence). (summary lines, problems, stands):
    a revert is a problem, so the land exits 1 naming it; `stands` is False for a failed canary, whether or not
    the revert worked, and the land then dispatches nothing. The verdict (none without a script) and the revert
    commit go to `landing` as they are known."""
    ran = run_canary(repo.main, smoke_limit(repo.main))
    landing.record(canary=ran[0] if ran else "none")
    if ran is None:
        return [], [], True
    verdict, said, output = ran
    if verdict == "healthy":
        return [f"Canary: {SMOKE} {said}."], [], True
    if verdict == "degraded":
        warn("harness-pr", f"{SMOKE} {said} after PR #{number} landed: degraded, nothing reverted")
        landed = f"landed in {sha[:7]}" if sha else "landed"
        body = f"`{SMOKE}` {said} in the main checkout after PR #{number} {landed}: degraded, nothing reverted."
        shown = tail(output, EVIDENCE_TAIL_LINES)
        if shown:
            body += f"\n\n```\n{fence_safe(shown)}\n```"
        problems = []
        for n in tickets:
            try:
                board(repo, "comment", str(n), "--body", body)
            except Problem as err:
                problems.append(f"ticket #{n}: the canary comment failed: {err}")
        return [f"Canary: {SMOKE} {said}: degraded, nothing reverted."], problems, True
    if not sha:
        return ([f"Canary: {SMOKE} {said}; nothing reverted."],
                [f"{SMOKE} {said}, but the merge commit is unknown, so nothing was reverted; "
                 f"harness-pr revert {number}"], False)
    try:
        result = revert_landed(repo, sha, f"{SMOKE} {said} in the main checkout after the land", output or None)
    except Problem as err:
        return ([f"Canary: {SMOKE} {said}; the revert failed."],
                [f"{SMOKE} {said}, and reverting {sha[:7]} failed: {err}; harness-pr revert {number} once that is "
                 "fixed"], False)
    revert, ticket = result["revert"], result["ticket"]
    landing.record(revert=revert)
    asked = f", ticket #{ticket} parked" if ticket else ""
    return ([f"Canary: {SMOKE} {said}, so the land was reverted:"] + [f"  {line}" for line in result["summary"]],
            [f"{SMOKE} {said} in the main checkout, so the merge was reverted in {revert[:7]} "
             f"(bug #{result['bug']}{asked})"], False)


def dispatch_after(repo, number):
    """`harness-work dispatch --after N --repo <main>` for a ticket the land closed (#390), no stdin, cwd the main
    checkout; its non-blank stdout lines, or else one `after #N: nothing started` line (#491). A run that fails,
    times out or cannot start is one warning line and that line with the reason in parentheses. A capacity hold
    schedules a retry and reports success."""
    why = None
    try:
        done = tool("harness-work", ["dispatch", "--after", str(number), "--repo", repo.main, "--defer-after"], repo.main,
                    check=False)
    except Problem as err:
        why = str(err)
    else:
        if done.returncode != 0:
            why = first_line(done.stderr) or f"exit {done.returncode}"
    if why is not None:
        warn("harness-pr", f"dispatch after #{number}: {why}")
        return [f"after #{number}: nothing started ({why})"]
    said = [line for line in (done.stdout or "").splitlines() if line.strip()]
    return said or [f"after #{number}: nothing started"]


def land_command(args):
    """harness-pr land: cmd_land under its PR's lock. With --json (#634) every human line goes to stderr and
    stdout is one document (Landing.doc) whatever happens, its outcome giving the exit (LAND_EXITS, else 1)."""
    as_json = getattr(args, "json", False)
    try:
        repo_arg = getattr(args, "repo", None)
        repo = open_repo(repo_arg) if repo_arg else open_repo()
    except Problem as err:
        if not as_json:
            raise
        emit(True, dict(land_document(args.number), outcome="refused", reason=one_line(err)), "")
        return 1
    landing = Landing(repo, args.number, as_json)
    if not landing.as_json:
        with landing.lock():
            return cmd_land(args, repo, landing)
    try:
        with contextlib.redirect_stdout(sys.stderr), landing.lock():
            cmd_land(args, repo, landing)
    except Exception as err:                  # the document says what stopped it, before or after the merge
        landing.stopped(err)
    sys.stderr.flush()
    landing.doc["outcome"] = landing.doc["outcome"] or "refused"
    emit(True, landing.doc, "")               # stdout again: the redirect ended with the land
    return LAND_EXITS.get(landing.doc["outcome"], 1)


def merge_at(repo, number, slug, head, landing):
    """gh pr merge, squash, pinned with --match-head-commit to `head`, the head the gates checked (#551). When gh
    fails, the PR is read again: a head that moved on a PR not merged, or a refusal saying the head branch was
    modified, refuses as before the merge (nothing merged) naming the checked head and the new one (when the read
    gives it) and to review the head again; any other failure is gh's own Problem, at the merge."""
    main = repo.main
    try:
        gh(["pr", "merge", str(number), "-R", slug, "--squash", "--delete-branch", "--match-head-commit", head], main,
           timeout=120)
        return
    except Problem as err:
        refused = err
    seen, unread = {}, None
    try:
        seen = pr_view(repo, number, "headRefOid,state", main)
    except Problem as again:
        unread = one_line(again)
    now = str(seen.get("headRefOid") or "")
    if not now and unread is None:
        unread = f"gh pr view {number} printed no headRefOid"
    moved = bool(now) and now != head and str(seen.get("state") or "OPEN").upper() != "MERGED"
    if not moved and HEAD_MODIFIED not in str(refused).lower():
        raise refused
    landing.phase = None                      # GitHub refused at the pin: nothing merged, a refusal like the gates'
    if moved:
        raise Problem(f"PR #{number}: its head moved from {head[:7]}, the head the gates checked, to {now[:7]}; "
                      f"nothing merged: review the head again, then harness-pr land {number}") from None
    raise Problem(f"PR #{number}: GitHub refused the merge pinned to {head[:7]}, the head the gates checked "
                  f"({one_line(refused)}){f'; its new head could not be read ({unread})' if unread else ''}; "
                  f"nothing merged: review the head again, then harness-pr land {number}") from None


def owner_path_said(number, waits):
    """What land --loop says of a PR left to the owner for a path, `waits` being merge_rule.owner_waits' reason."""
    return f"PR #{number}: {waits}, with /harness:land {number}; {BY_HAND}"


def leave_to_owner(said, landing):
    """land --loop on a PR only the owner lands: say so, nothing merged; the exit."""
    print(f"harness-pr: {said}", file=sys.stderr)
    landing.note(outcome="manual-land", reason=said)
    return OWNER_LANDS


def cmd_land(args, repo, landing, *, worktree_for_fn=None):
    """Merge and clean up; on a PR that is already merged (an earlier land stopped during cleanup, or it
    was merged on GitHub), skip the preconditions and the merge and finish the cleanup. Under --json a merged PR
    is never resumed (Landing.settle), and from the merge on each step is recorded in the receipt."""
    main = repo.main
    number = args.number
    view = pr_view(repo, number, LAND_FIELDS, main)
    landing.judged(view)
    state = str(view.get("state") or "OPEN").upper()
    if args.loop:                             # only the owner lands a manual-land PR (#451): before anything merges
        try:
            gated = manual_land(view, closing_numbers(view), main)
        except Problem as err:
            raise Problem(f"cannot tell whether PR #{number} is manual-land: {err}; nothing landed; {RETRY}") from None
        if gated:
            return leave_to_owner(f"PR #{number} is manual-land: the owner lands it with /harness:land {number}",
                                  landing)
        if state == "OPEN":                   # nor one that touches an owner path (#843); a merged one is finished
            try:
                waits = owner_waits(path_facts(main, repo.slug(), number))
            except Problem as err:
                raise Problem(f"cannot tell whether PR #{number} touches a path only the owner lands: {err}; nothing "
                              f"landed; {RETRY}") from None
            if waits:
                return leave_to_owner(owner_path_said(number, waits), landing)
    if args.catch_up and state == "OPEN":
        view = catch_up(repo, number, view, args, landing)
        if view is None:
            landing.note(outcome="pending")
            return 8
        state = str(view.get("state") or "OPEN").upper()
    resume = state == "MERGED"
    if resume and landing.as_json:
        landing.settle()
        return LAND_EXITS.get(landing.doc["outcome"], 1)
    if resume:
        print("already merged, finishing cleanup")
        sys.stdout.flush()
    elif state == "CLOSED":
        raise Problem(f"PR #{number} was closed without being merged; nothing to land")
    elif state != "OPEN":
        raise Problem(f"PR #{number} is {state.lower()}, not open")
    else:
        view = merge_preconditions(repo, number, view, landing)
        waits = land_gate(repo, number, view, args.accept_findings, landing)
        if args.loop and waits:               # the head or main's list changed since the first look
            return leave_to_owner(owner_path_said(number, waits), landing)
    tickets = closing_numbers(view)
    if not tickets:
        warn("harness-pr", f"PR #{number} closes no issue (no Closes #N in its body); no ticket to close")
    branch = view.get("headRefName") or ""
    title = view.get("title") or ""

    if not resume:
        slug = repo.slug()
        landing.record("merging")             # the irreversible boundary: recorded before it is crossed
        merge_at(repo, number, slug, str(view.get("headRefOid") or ""), landing)
    sha, merged_head = "", view.get("headRefOid") if resume else None
    try:
        after_merge = pr_view(repo, number, "mergeCommit" if resume else "mergeCommit,headRefOid", main)
        if not resume:
            merged_head = after_merge.get("headRefOid")
        merged = after_merge.get("mergeCommit")
        sha = str(merged.get("oid") or "") if isinstance(merged, dict) else ""
    except Problem as err:
        warn("harness-pr", f"could not read the merge commit: {err}")
    if resume and landing.finished(sha):      # its --json land did every step: nothing to repeat
        print(f'PR #{number} "{title}" already landed as {sha[:12]}; its land finished every step, nothing to do.')
        return 0
    if not resume:
        landing.record("merged", merged=True, merge_commit=sha or None)
    merged_as = f" as {sha[:12]}." if sha else "."
    summary = [(f'PR #{number} "{title}" was already merged into main' if resume
                else f'Merged PR #{number} "{title}" into main') + merged_as]
    problems = []

    git(main, "worktree", "prune")            # forget worktrees whose folder was removed by hand
    wt = (worktree_for_fn or worktree_for)(main, branch) if branch else None
    vanished = None
    if wt and not os.path.isdir(wt):          # still listed (locked) but gone from disk: nothing to remove
        vanished, wt = wt, None
    if wt and os.path.realpath(wt) == main:
        problems.append(f"the main checkout is on {branch}; switch it to main, then git branch -D {branch}")
        summary.append(f"Worktree: the main checkout is on {branch}; nothing removed.")
    else:
        if wt:
            dirty = dirty_files(wt)
            if dirty and not args.discard:
                print(summary[0])
                print(f"The worktree {wt} has uncommitted changes: {listing(dirty)}")
                print(f"To finish: harness-pr land {number} --discard (drops them and completes the cleanup),"
                      " or by hand:")
                print(f"  git -C {main} worktree remove --force {wt}")
                print(f"  git -C {main} branch -D {branch}")
                sys.stdout.flush()
                raise Problem(f"PR #{number} is merged, but the worktree {wt} is dirty; cleanup stopped "
                              f"(harness-pr land {number} --discard finishes it)")
        tip = None
        if branch and not args.discard:
            tip = cleanup_tip(main, number, branch)
            if tip:
                check_cleanup_tip(main, number, branch, tip, merged_head)
            if wt:
                checked_out = git(wt, "symbolic-ref", "--quiet", "HEAD").stdout.strip()
                if not tip or checked_out != f"refs/heads/{branch}":
                    stop_land_cleanup(number, f"the worktree {wt} or branch {branch} changed during cleanup")
                require_same_cleanup_tip(main, number, branch, tip, merged_head)
        if wt:
            removed = git(main, "worktree", "remove", *(["--force"] if args.discard else []), wt)
            if removed.returncode != 0:
                problems.append(f"git worktree remove {wt} failed: {last_line(removed.stderr)}")
        exists = bool(tip) if tip is not None else bool(branch and cleanup_tip(main, number, branch))
        deleted = False
        if exists and not problems:
            gone = delete_land_branch(main, branch, tip) if tip else git(main, "branch", "-D", branch)
            deleted = gone.returncode == 0
            if not deleted:
                if tip:
                    require_same_cleanup_tip(main, number, branch, tip, merged_head)
                problems.append(f"git branch -D {branch} failed: {last_line(gone.stderr)}")
        where_line = (f"removed {wt}" if wt and not problems else f"kept {wt}" if wt
                      else f"{vanished} was already gone" if vanished else f"no worktree for {branch}")
        branch_line = (f"branch {branch} deleted" if deleted else f"branch {branch} kept" if exists
                       else f"no local branch {branch}")
        summary.append(f"Worktree: {where_line}; {branch_line}.")

    fetched = git(main, "fetch", "--prune", timeout=PUSH_TIMEOUT)
    if fetched.returncode != 0:
        problems.append(f"git fetch --prune failed: {last_line(fetched.stderr)}")
    on = current_branch(main)
    cleaned = []
    pulled_main = False                       # the main checkout now holds the landed content: the canary runs
    if on == "main":
        # what the pull brings in: main's upstream after the fetch, else the merge commit; no sha, no comparison
        identical, blocking, restored = [], [], None
        target = sha and (git(main, "rev-parse", "--verify", "--quiet", "@{upstream}^{commit}").stdout.strip()
                          or sha)
        if target and git(main, "merge-base", "--is-ancestor", "HEAD", target).returncode == 0:
            try:
                identical, blocking = fast_forward_blockers(main, target)
            except Problem as err:
                warn("harness-pr", f"could not compare the main checkout with the landed content: {err}")
        if blocking:
            problems.append(f"the main checkout {main} has uncommitted changes that differ from the landed content "
                            f"and that the fast-forward would overwrite: {listing(blocking)}; main not pulled")
        elif identical:
            restored = git(main, "--literal-pathspecs", "checkout", target, "--", *identical)
            if restored.returncode != 0:
                problems.append(f"git checkout {target[:12]} -- {listing(identical)} failed: "
                                f"{last_line(restored.stderr)}; main not pulled")
        if blocking or (restored is not None and restored.returncode != 0):
            main_line = "fetched; main not pulled"
        else:
            cleaned = identical
            pulled = git(main, "pull", "--ff-only", timeout=PUSH_TIMEOUT)
            if pulled.returncode != 0:
                problems.append(f"git pull --ff-only failed: {last_line(pulled.stderr)}")
            pulled_main = pulled.returncode == 0
            main_line = "fetched and fast-forwarded main" if pulled.returncode == 0 else "fetched; main not pulled"
            if pulled_main and os.path.isdir(os.path.join(main, "plugins", "harness")):
                try:
                    head_sha = git(main, "rev-parse", "--short=12", "HEAD").stdout.strip() or None
                    publish_active_plugin(main, commit_sha=head_sha)
                except OSError as err:
                    warn("harness-pr", f"could not refresh active-plugin snapshot: {err}")
    else:
        main_line = f"fetched; on {on or 'a detached HEAD'}, so main was not pulled"
    summary.append(f"Main checkout: {main_line if fetched.returncode == 0 else 'fetch failed'}.")
    summary.extend(f"  cleaned {name} (identical to the landed content)" for name in cleaned)
    landing.record(cleanup="stopped" if problems else "done")

    made = {}

    def resolution():
        """The Resolution comment, read from the PR once however many tickets it closes; every changed file from
        the files endpoint, or the PR view's (at most 100) when that fails."""
        if "text" not in made:
            try:
                data = pr_view(repo, number, "body,files,url", main)
            except Problem as err:
                raise Problem(f"the Resolution could not be written, so nothing was commented: {err}") from None
            files = view_files(data)
            try:
                listed = changed_files(repo, number, main)
            except Problem as err:
                warn("harness-pr", f"could not list PR #{number}'s files ({err}); the Resolution lists the "
                                   f"{len(files)} that gh pr view returned")
            else:
                files = listed if len(listed) >= len(files) else files
            made["text"] = resolution_body(data, files, sha, view.get("url"))
        return made["text"]

    ticket_lines = []
    closed = []
    for n in tickets:
        line, error = land_ticket(repo, n, sha, number, resolution, view.get("url"),
                                  "loop" if args.loop else "hand")
        ticket_lines.append(line)
        if error:
            problems.append(f"ticket #{n}: {error}")
        else:
            closed.append(n)
    summary.append("Ticket: " + ("; ".join(ticket_lines) if ticket_lines else "none linked") + ".")
    stands = True                             # False when the canary failed: the merge is (being) reverted
    if pulled_main:                           # after the ticket steps: a revert reopens the ticket they closed
        landing.record(canary="running")
        lines, trouble, stands = land_canary(repo, number, sha, tickets, landing)
        summary.extend(lines)
        problems.extend(trouble)
    else:
        landing.note(canary="skipped")        # main not pulled: no canary ran
    if stands:                                # last: what each closed ticket unblocks (#390)
        said = [line for n in closed for line in dispatch_after(repo, n)]
        if said:
            summary.extend(["Dispatch:"] + [f"  {line}" for line in said])
    print("\n".join(summary))
    landing.record("completed", outcome="post-merge" if problems else "landed",
                   reason=f"PR #{number} is merged, but: " + "; ".join(problems) if problems else None)
    if problems:
        sys.stdout.flush()
        raise Problem(f"PR #{number} is merged, but: " + "; ".join(problems))
    return 0
