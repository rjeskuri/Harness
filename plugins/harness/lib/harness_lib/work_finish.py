"""Resumable PR finish, CI wait, head coverage, ready, and autoland (`harness-work finish`) (#787)."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import datetime as dt
import fcntl
import glob
import json
import math
import os
from pathlib import Path
import plistlib
import pty
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import time
from urllib.parse import quote

from harness_lib.work_core import *
from harness_lib.work_budgets import *
from harness_lib.work_runs import *
from harness_lib.work_stages import *
FINISH_WINDOWS = 13           # CI wait windows at one head before the land, each a harness-pr checks --wait: 91 min
FINISH_WAIT = 420             # seconds of one window, and of one land call's waits (land's own --timeout)
LAND_PENDING_CALLS = 13       # the land's initial call and 12 consecutive reruns, each ending pending: 91 min too
LAND_CALLS = 5                # land calls that did not end pending, over every finish of the PR
CONFLICT_ROUNDS = 2           # conflict resolutions; the conflict after them parks
HEAD_MOVES = 3                # new heads one finish follows during its CI wait before it parks
FINISH_EXITS = {"landed": 0, "manual-land": 9}    # every other outcome exits 1
FINISH_VIEW = "number,state,isDraft,headRefOid,headRefName,closingIssuesReferences,labels,mergeCommit"
LAND_RUN_TIMEOUT = 1800       # one land call: its waits, then the merge, cleanup, canary and dispatch
REVIEW_TOTAL = re.compile(r"^Harness review \([^)]*\): (\d+) findings?\b")   # harness-pr's summary-line total


def handoff(outcome, said, **evidence):
    """Where a finish stops: the lib's Problem, its message the orchestrator's next action, carrying the outcome
    and the evidence for it as `handoff` (which tells it from a refusal in cmd_finish)."""
    stop = Problem(said)
    stop.handoff = {"outcome": outcome, "next": said, "evidence": evidence}
    return stop


@contextmanager
def finish_lock(repo, n):
    """Ticket n's finish lock (flock on finish/<n>.lock in the repository's state), held for the whole finish and
    gone with the process; one already held refuses at once (waiting would deadlock a finish nested in its land)."""
    path = harness_home("repos", repo.key, "finish", f"{n}.lock")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        lock = open(path, "a")
    except OSError as err:
        raise Problem(f"cannot open the finish lock {path}: {err.strerror or err}") from None
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Problem(f"another finish of #{n} is running; nothing done") from None
        except OSError as err:
            raise Problem(f"cannot lock {path}: {err.strerror or err}") from None
        yield


def api_items(repo, path):
    """Every item of a REST list endpoint, all pages (gh may print one JSON array per page), as harness-pr reads
    them."""
    text = ghlib.gh(["api", "--paginate", path], repo.main, pick=last_line, errors="surrogateescape",
                    timeout=GH_TIMEOUT, describe=lambda a: " ".join(a[:2]), texts=WORK_GH_TEXTS).strip()
    decoder, items, at = json.JSONDecoder(), [], 0
    while at < len(text):
        try:
            page, at = decoder.raw_decode(text, at)
        except ValueError:
            raise Problem(f"gh api {path} printed something other than JSON") from None
        if not isinstance(page, list):
            raise Problem(f"gh api {path} printed something other than a list")
        items += page
        while at < len(text) and text[at].isspace():
            at += 1
    return items


def observation(head, entries):
    """The key of a completed CI result: its head and its checks (each name with its run's URL, else its state), so
    the same result is recorded once and a later check run on the same commit is a new one."""
    seen = sorted([str(e.get("name")), str(e.get("url") or e.get("state") or "")] for e in entries
                  if isinstance(e, dict))
    return f"ci {head} " + json.dumps(seen, separators=(",", ":"))


class Finish:
    """One `finish N --pr P` (docs/design.md, harness-work finish): its output document, and its state
    finish/<N>.json in the repository's state, whose counters every finish of the PR shares."""

    def __init__(self, n, pr):
        self.repo, self.n, self.pr, self.path, self.state = None, n, pr, None, None
        self.doc = {"ticket": n, "pr": pr, "outcome": None, "observed_head": None, "checked_head": None,
                    "reviewed_head": None, "evidence": {}, "counters": {}, "next": None}

    # ----- the state
    def load(self):
        self.path = harness_home("repos", self.repo.key, "finish", f"{self.n}.json")
        state = {"pr": self.pr, "head": None, "windows": 0, "readied": False, "land_calls": 0, "land_pending": 0,
                 "conflicts": 0, "land_heads": []}
        kept = read_json(self.path) if os.path.exists(self.path) else {}
        if not isinstance(kept, dict):
            raise Problem(f"cannot read the finish state {self.path}")
        if kept.get("pr") == self.pr:         # another PR of the ticket starts afresh
            for key in ("windows", "land_calls", "land_pending", "conflicts"):
                value = kept.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    state[key] = value
            state["head"] = kept["head"] if isinstance(kept.get("head"), str) else None
            state["readied"] = kept.get("readied") is True
            heads = kept.get("land_heads")
            state["land_heads"] = [h for h in heads if isinstance(h, str)] if isinstance(heads, list) else []
        self.state = state

    def save(self, **changes):
        self.state.update(changes)
        write_json(self.path, dict(self.state, ticket=self.n, at=iso(now())))

    def new_head(self, head):
        """Genuinely new work at `head`: its own CI windows and pending land calls."""
        self.save(head=head, windows=0, land_pending=0, land_heads=[])

    # ----- the tools
    def tool(self, args, timeout):
        env = dict(os.environ, CLAUDE_PROJECT_DIR=self.repo.main)
        return run([sibling("harness-pr")] + args, cwd=self.repo.main, env=env, timeout=timeout)

    def tool_json(self, args, timeout):
        done = self.tool(args, timeout)
        try:
            data = json.loads(done.stdout)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise Problem(f"harness-pr {' '.join(args[:2])}: {last_line(done.stderr) or f'exit {done.returncode}'}")
        return data

    def view(self):
        data = gh_json(self.repo, ["pr", "view", str(self.pr), "--json", FINISH_VIEW])
        if not isinstance(data, dict) or not data.get("headRefOid"):
            raise Problem(f"gh pr view {self.pr} printed no headRefOid")
        return data

    def checks(self, head, wait):
        """harness-pr checks P --head H --json: one window of FINISH_WAIT s with `wait`, else one look."""
        waits = ["--wait", "--timeout", str(FINISH_WAIT)] if wait else []
        return self.tool_json(["checks", str(self.pr), "--head", head, "--json"] + waits, FINISH_WAIT + 180)

    # ----- the run
    def run(self):
        repo, n, pr = self.repo, self.n, self.pr
        cache = ticket_cache(repo, n)
        view = self.view()
        head = str(view["headRefOid"])
        self.doc["observed_head"] = head
        closes = [r.get("number") for r in view.get("closingIssuesReferences") or [] if isinstance(r, dict)
                  and isinstance(r.get("number"), int)]
        if n not in closes:
            raise Problem(f"PR #{pr} does not close #{n} (it closes {', '.join(f'#{c}' for c in closes) or 'none'})")
        branch, on = cache.get("branch"), view.get("headRefName")
        if not branch or on != branch:
            raise Problem(f"PR #{pr} is on {on or 'no branch'}, not on #{n}'s branch in {repo.main} "
                          f"({branch or 'none recorded'})")
        labels = {}
        for t in closes:
            try:
                labels[t] = issue_labels(repo, t)
            except Problem as err:
                raise Problem(f"cannot read the labels of #{t} ({err})") from None
        pr_labels = [x.get("name") for x in view.get("labels") or [] if isinstance(x, dict)]
        manual = MANUAL_LAND in pr_labels or any(MANUAL_LAND in names for names in labels.values())
        self.load()
        state = str(view.get("state") or "").upper()
        if state == "MERGED":
            return self.land(head, settle=True)
        if state != "OPEN":
            raise Problem(f"PR #{pr} is {state.lower() or 'not open'}; nothing to finish")
        if "status:needs-input" in labels[n]:
            raise handoff("owner-input", f"#{n} waits in needs-input for the owner's answer: end the turn; the next "
                                         f"/harness:work {n} goes on once he answers")
        if head != self.state["head"] and head not in self.state["land_heads"]:
            self.new_head(head)
        if head not in self.state["land_heads"]:      # a head the land pushed: the land waits for its checks
            head = self.ci_wait(head)
        self.cover(view, head, closes)
        self.ready(view, labels[n])
        fallback_manual = independence.requires_manual_land(
            self.repo.main, self.repo.key, closes, self.doc.get("reviewed_head") or "", labels
        )
        if manual or fallback_manual:
            lead = fallback_manual or f"PR #{pr} is manual-land and ready"
            raise handoff("manual-land", f"{lead}: only the owner lands it, with "
                                         f"/harness:land {pr}. End the turn and report that it waits for him; no "
                                         "park and no dispatch")
        self.land(head)

    def ci_wait(self, head):
        """The checks at `head` before the land; the head judged green (or with no checks)."""
        moves = 0
        while True:
            look = self.state["windows"] >= FINISH_WINDOWS      # windows spent: one look, no wait
            checks = self.checks(head, wait=not look)
            outcome = checks.get("outcome")
            if outcome == "head-changed":
                head, moves = str(checks.get("head") or ""), moves + 1
                self.doc["observed_head"] = head or None
                if not head or moves > HEAD_MOVES:
                    raise self.park("ci", f"the head of PR #{self.pr} kept moving during the CI wait")
                self.new_head(head)
                continue
            if outcome == "pending":
                if not look:
                    self.save(windows=self.state["windows"] + 1)
                if look or self.state["windows"] >= FINISH_WINDOWS:
                    waiting = [{"name": e.get("name"), "url": e.get("url")} for e in checks.get("checks") or []
                               if isinstance(e, dict) and e.get("bucket") == "pending"]
                    raise self.park("ci", f"checks still pending at {head[:7]} after {FINISH_WINDOWS} waits of "
                                          f"{FINISH_WAIT} s", pending=waiting)
                continue
            if outcome == "not-started":
                raise self.not_started(head, checks)
            if outcome == "failure":
                self.ci_failed(head, checks)
            if outcome not in ("success", "none"):
                raise Problem(f"harness-pr checks {self.pr} answered {outcome!r}")
            if outcome == "success":
                self.doc["checked_head"] = head
                self.ci_attempt(head, "pass", checks.get("checks") or [])
            return head

    def ci_attempt(self, head, result, entries):
        """The CI result recorded once (harness-work's attempt store, the entry's `observed` key), and the stage
        policy's answer for it, again for a result an earlier finish recorded."""
        key = observation(head, entries)
        cache = ticket_cache(self.repo, self.n)
        attempts = cache.get("attempts") if isinstance(cache.get("attempts"), list) else []
        for k, entry in enumerate(attempts):
            if isinstance(entry, dict) and entry.get("observed") == key:
                return attempt_answer(self.n, attempts[:k + 1])
        return record_attempt(self.repo, cache, argparse.Namespace(number=self.n, stage="ci", result=result,
                                                                   tier=None, effort=None, observed=key))

    def ci_failed(self, head, checks):
        failed = [e for e in checks.get("checks") or [] if isinstance(e, dict) and e.get("bucket") == "fail"]
        names = checks.get("failed") or [e.get("name") for e in failed]
        evidence = {"failed": names, "logs": checks.get("logs") or []}
        self.doc["checked_head"] = head
        answer = self.ci_attempt(head, "fail", failed or [{"name": x, "state": "FAILURE"} for x in names])
        said = f"CI failed at {head[:7]}: {', '.join(str(x) for x in names)}"
        if answer["action"] == "park":
            raise self.park("ci", f"{said}; the CI stage has no round left ({answer['failures']} failures in a row)",
                            **evidence)
        at = ""
        if answer["action"] == "escalate":
            at = " at " + " ".join(x for x in (answer["next_tier"], answer["next_effort"]) if x)
        raise handoff("ci-fix", f"{said}. A #{self.n} fix round{at}: a coder briefed with evidence.logs, the files "
                                f"and the head fixes it, runs harness-red run and commits; git push in the "
                                f"worktree, then harness-work finish {self.n} --pr {self.pr} --json", **evidence)

    def not_started(self, head, checks):
        """The not-started handoff (#844): every failed check at `head` is a job GitHub never started, which no coder
        can fix, so the ticket is parked. No CI attempt is recorded and the answer is not kept: a later finish judges
        the same head afresh. It names the jobs and links their pages, never GitHub's reason."""
        jobs = [{"name": e.get("name"), "url": e.get("url")} for e in checks.get("checks") or []
                if isinstance(e, dict) and e.get("bucket") == "fail"] or \
            [{"name": x, "url": None} for x in checks.get("failed") or []]
        links = ", ".join(str(j["url"]) for j in jobs if j["url"])
        self.doc["checked_head"] = head
        return self.park("ci", f"GitHub never started {', '.join(str(j['name']) for j in jobs)} at {head[:7]}; open "
                               f"each job's page to see why{f': {links}' if links else ''}",
                         outcome="not-started", not_started=jobs)

    def cover(self, view, head, closes):
        """The latest harness review covers `head` (autoland.at_head, as land judges it), certifies the independent
        review HARNESS_REVIEW_DRIVER requires (independence.gap, as ready and land judge it; one no review can meet
        is a refusal) and has no high or medium finding the owner has not dismissed; else the review handoff, or a
        refusal."""
        repo, pr, main = self.repo, self.pr, self.repo.main
        found = gh_json(repo, ["repo", "view", "--json", "nameWithOwner"])
        slug = found.get("nameWithOwner") if isinstance(found, dict) else None
        if not isinstance(slug, str) or "/" not in slug:
            raise Problem("gh repo view did not name the repository")
        reviews = api_items(repo, f"repos/{slug}/pulls/{pr}/reviews")
        marked = [(parse_iso(r.get("submitted_at")), r) for r in reviews if isinstance(r, dict)
                  and autoland.REVIEW_MARKER in (r.get("body") or "") and parse_iso(r.get("submitted_at"))]
        review = max(marked, key=lambda pair: pair[0])[1] if marked else None
        reviewed = str(review.get("commit_id") or "") if review else ""
        self.doc["reviewed_head"] = reviewed or None
        covered = bool(reviewed) and reviewed == head
        if reviewed and not covered:
            commits = [c for c in api_items(repo, f"repos/{slug}/pulls/{pr}/commits") if isinstance(c, dict)]
            autoland.fetch_origin(main)                 # at_head reads origin/main
            covered = autoland.at_head(main, reviewed, head, str(view.get("headRefName") or ""), commits)
        gap = independence.gap(main, repo.key, lambda: closes, reviewed)
        if gap and gap[0] == independence.UNAVAILABLE:     # the configured independent review (#658)
            raise Problem(f"{gap[1]}; nothing readied")
        if not covered:
            what = f"the latest is of {reviewed[:7]}" if reviewed else f"PR #{pr} has none"
            raise handoff("review", f"no harness review covers the head {head[:7]} ({what}, and only clean merges "
                                    f"of main may follow the reviewed commit): review the head (steps 5 and 6), "
                                    f"then harness-work finish {self.n} --pr {pr} --json")
        if gap:
            raise handoff("review", f"{gap[1]}: review the head again (steps 5 and 6), then harness-work finish "
                                    f"{self.n} --pr {pr} --json")
        blocking, unlisted = self.blockers(review, reviews, slug, closes)
        if blocking or unlisted:
            items = [f"{f.get('path') or '(no path)'}:{f.get('line')} [{f.get('severity')}] "
                     f"{one_line(f.get('body') or '')[:100]}" for f in blocking]
            items += [f"{unlisted} more not listed (see the review)"] if unlisted else []
            raise Problem(f"the latest harness review of PR #{pr} ({reviewed[:7]}) has {len(blocking) + unlisted} "
                          f"high or medium finding(s) at the head: {'; '.join(items)}; nothing readied")

    def blockers(self, review, reviews, slug, closes):
        """(the review's high and medium findings less the owner's dismissals, how many more its summary counts),
        read as land reads them; a failed read of the dismissals leaves every finding counting."""
        body = review.get("body") or ""
        if body.startswith(autoland.NO_FINDINGS):
            return [], 0
        comments = api_items(self.repo, f"repos/{slug}/pulls/{self.pr}/comments")
        found = dismissals.review_findings(review, dismissals.review_comments(comments, review.get("id")))
        blocking = [f for f in found if f.get("severity") != "low"]
        counts = autoland.review_counts(body)
        if counts is not None:
            unlisted = max(counts["high"] + counts["medium"] - len(blocking), 0)
        else:
            total = REVIEW_TOTAL.match(body)
            unlisted = max(int(total.group(1)) - len(found), 0) if total else 0
        if blocking:
            try:
                requests = dismissals.read(self.repo.main, closes, self.pr)
                snapshots = dismissals.github_snapshots(self.repo.main, self.pr, reviews)
                blocking = dismissals.apply(blocking, dismissals.resolve(requests, snapshots)[0])[0]
            except Problem as err:
                warn(f"cannot read the owner's dismissals on PR #{self.pr} ({err}); every finding counts")
        return blocking, unlisted

    def ready(self, view, ticket_labels):
        """harness-pr ready once: a PR no longer a draft that this finish readied, or whose ticket is in review,
        is not readied again (ready moves the status and notifies)."""
        if not view.get("isDraft") and (self.state["readied"] or "status:in-review" in ticket_labels):
            if not self.state["readied"]:
                self.save(readied=True)
            return
        done = self.tool(["ready", str(self.pr)], TOOL_TIMEOUT)
        if done.returncode != 0:
            try:
                readied = not self.view().get("isDraft")
            except Problem:
                readied = False
            if readied:                               # gh readied it before the refusal: never again
                self.save(readied=True)
            raise Problem(f"harness-pr ready {self.pr}: {last_line(done.stderr) or f'exit {done.returncode}'}")
        self.save(readied=True)

    def land(self, head, settle=False):
        """harness-pr land P --catch-up --loop --json until it stops on anything but pending, within the caps; on
        a merged PR (`settle`) one call, which only reads its receipt, counted nowhere."""
        st = self.state
        while True:
            if not settle:
                if st["land_calls"] >= LAND_CALLS:
                    raise self.park("land", f"{LAND_CALLS} land calls made without landing PR #{self.pr}")
                if st["land_pending"] >= LAND_PENDING_CALLS and \
                        self.checks(head, wait=False).get("outcome") == "pending":
                    raise self.park("land", f"checks still pending at {head[:7]} after {LAND_PENDING_CALLS} land "
                                            "calls in a row")
                self.save(land_calls=st["land_calls"] + 1)      # counted before the call: a killed finish keeps it
            doc = self.tool_json(["land", str(self.pr), "--catch-up", "--loop", "--json"], LAND_RUN_TIMEOUT)
            self.note(doc)
            if doc.get("outcome") == "pending" and not settle:
                heads = list(st["land_heads"])
                for h in (doc.get("head"), doc.get("catch_up_head")):
                    if isinstance(h, str) and h and h not in heads:
                        heads.append(h)
                self.save(land_calls=st["land_calls"] - 1, land_pending=st["land_pending"] + 1, land_heads=heads)
                head = doc.get("catch_up_head") or doc.get("head") or head
                if st["land_pending"] >= LAND_PENDING_CALLS:
                    raise self.park("land", f"checks still pending at {head[:7]} after {LAND_PENDING_CALLS} land "
                                            "calls in a row")
                continue
            if not settle:
                self.save(land_pending=0)
            return self.landed(doc, head)

    def note(self, doc):
        self.doc["evidence"]["land"] = doc
        if isinstance(doc.get("head"), str) and doc["head"]:
            self.doc["observed_head"] = doc["head"]
            if doc.get("checks_state") in ("success", "failure"):
                self.doc["checked_head"] = doc["head"]
        if isinstance(doc.get("reviewed_head"), str) and doc["reviewed_head"]:
            self.doc["reviewed_head"] = doc["reviewed_head"]

    def landed(self, doc, head):
        """The land's outcome as finish's: landed, or a handoff."""
        outcome, reason, pr = doc.get("outcome"), one_line(str(doc.get("reason") or "")), self.pr
        if outcome == "landed":
            self.doc["outcome"] = "landed"
            self.doc["next"] = (f"PR #{pr} landed as {str(doc.get('merge_commit') or '')[:12]}: report it and run "
                                "nothing after it (the land dispatched what it unblocked)")
            return
        if outcome == "post-merge":
            sha = str(doc.get("merge_commit") or "")[:12]
            if doc.get("canary") == "failed":
                after, what = "canary-failed", "the canary failed after the merge" + (
                    f" and main was reverted as {str(doc['revert'])[:12]}" if doc.get("revert") else "")
            elif doc.get("cleanup") == "stopped":
                after, what = "cleanup-stopped", f"its cleanup stopped: {reason}"
            else:
                after, what = "unfinished", reason or "its land stopped or was interrupted after the merge"
            raise handoff("post-merge", f"PR #{pr} is merged{f' as {sha}' if sha else ''}, but {what}. Report it "
                                        f"from evidence.land and dispatch nothing; harness-pr land {pr}, run by "
                                        "hand, finishes an unfinished land", after_merge=after)
        if outcome == "manual-land":
            raise handoff("manual-land", f"PR #{pr} is manual-land: only the owner lands it, with /harness:land "
                                         f"{pr}. End the turn; no park and no dispatch")
        if outcome in ("ci-failure", "not-started"):
            at = str(doc.get("head") or head)
            checks = self.checks(at, wait=False)      # the failed runs' logs, or the pages of jobs never started
            seen = checks.get("outcome")
            if seen not in ("failure", "not-started"):      # the checks moved on: what the land saw stands
                seen = "not-started" if outcome == "not-started" else "failure"
                checks = {"failed": doc.get("failed") or [], "logs": [], "checks": []}
            if seen == "not-started":
                self.save(land_calls=self.state["land_calls"] - 1)      # not kept, so it costs no land call
                raise self.not_started(at, checks)
            self.ci_failed(at, checks)
        if outcome == "uncovered-review":
            raise handoff("review", f"{reason}: review the head (steps 5 and 6), then harness-work finish {self.n} "
                                    f"--pr {pr} --json")
        if outcome == "conflict":
            self.save(conflicts=self.state["conflicts"] + 1)
            paths = [p for p in doc.get("conflicts") or [] if isinstance(p, str)]
            named = ", ".join(paths) or "GitHub names no file"
            if self.state["conflicts"] > CONFLICT_ROUNDS:
                raise self.park("land", f"PR #{pr} conflicts with main again after {CONFLICT_ROUNDS} resolutions "
                                        f"({named})", conflicts=paths)
            raise handoff("conflict", f"PR #{pr} conflicts with main ({named}), nothing pushed: a #{self.n} fix "
                                      "round merges origin/main into the branch in the worktree, resolves and "
                                      "commits, runs harness-red run and pushes; then harness-work finish "
                                      f"{self.n} --pr {pr} --json", conflicts=paths)
        raise self.park("land", f"harness-pr land did not land PR #{pr}: {reason or outcome}")

    def park(self, stage, reason, outcome="park", **evidence):
        return handoff(outcome, f"park #{self.n}: harness-board park {self.n} --reason \"{stage}: {reason}\" "
                               f"--evidence-file <this output>, then harness-work dispatch --after {self.n}",
                       park={"stage": stage, "reason": reason}, **evidence)

    def stop(self, stop):
        self.doc.update(outcome=stop["outcome"], next=stop["next"])
        self.doc["evidence"].update(stop["evidence"])

    def document(self):
        st = self.state or {}
        self.doc["counters"] = {"wait_windows": st.get("windows", 0), "pending_land_calls": st.get("land_pending", 0),
                                "land_calls": st.get("land_calls", 0), "conflicts": st.get("conflicts", 0),
                                "caps": {"wait_windows": FINISH_WINDOWS, "pending_land_calls": LAND_PENDING_CALLS,
                                         "land_calls": LAND_CALLS, "conflicts": CONFLICT_ROUNDS}}
        return self.doc


def cmd_finish(args):
    """harness-work finish N --pr P: the work loop's steps 7 to 9 for a started ticket, one JSON document whatever
    happens (a bad invocation aside), exit 0 landed, 9 manual-land, else 1."""
    n, pr = args.number, args.pr
    fin = Finish(n, pr)
    try:
        fin.repo = open_repo(args.repo)
        with finish_lock(fin.repo, n):
            fin.run()
    except Problem as err:
        stop = getattr(err, "handoff", None)
        if stop is None:
            why = one_line(err)
            stop = handoff("refused", f"{why}. Nothing more done; once that is resolved, harness-work finish {n} "
                                      f"--pr {pr} --json", reason=why).handoff
        fin.stop(stop)
    data = fin.document()
    emit(wants_json(args), data, f"{data['outcome']}: {data['next']}")
    code = FINISH_EXITS.get(data["outcome"], 1)
    if code:
        sys.stdout.flush()
        sys.exit(code)
