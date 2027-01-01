"""PR checks, review gate, ready, comments, learn, awaiting, and gate commands (#787)."""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

from harness_lib import autoland, golden, owner_words
from harness_lib.merge_rule import owner_waits, path_facts
from harness_lib.pr_core import *
from harness_lib.pr_core import _host_fn
from harness_lib.snapshot import pinned_env

CHECK_WORDS = {"success": "green", "failure": "red", "pending": "pending", "none": "none"}
JOB_URL = re.compile(r"/actions/runs/\d+/job/(\d+)")
NOT_STARTED = "The job was not started because"    # how GitHub's annotation on a job it never started begins (#844)
SOURCE_SHOWN = 5             # source files named when a pull request leaves the golden documents behind

def check_entries(rollup):
    """The lib's check_entries (so checks, land and the gate agree) over the rollup read through as_list."""
    return lib_check_entries(as_list(rollup))


def failed_logs(repo, failed):
    """[{"run", "name", "tail"}] for the failed checks that are GitHub Actions runs."""
    logs, seen = [], set()
    for e in failed:
        m = RUN_URL.search(e["url"])
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        done = gh_run(["run", "view", m.group(1), "--log-failed"], repo.root, timeout=120)
        text = tail(done.stdout, RUN_LOG_LINES) if done.returncode == 0 else \
            f"(gh run view {m.group(1)} --log-failed failed: {first_line(done.stderr) or f'exit {done.returncode}'})"
        logs.append({"run": m.group(1), "name": e["name"], "tail": text})
    return logs


def job_never_started(repo, entry):
    """Whether the failed check is a job GitHub never started (#844), by all four signs: its conclusion is failure, it
    has no steps, its runner name is empty, and an annotation starts with NOT_STARTED. A job or annotations that
    cannot be read, or not in the shape GitHub gives them, say no: the check stays an ordinary failure."""
    m = JOB_URL.search(entry["url"])
    if entry["kind"] != "run" or entry["state"] != "FAILURE" or not m:
        return False
    try:
        job = gh_json(["api", f"repos/{repo.slug()}/actions/jobs/{m.group(1)}"], repo.root)
        if not isinstance(job, dict) or job.get("conclusion") != "failure" or job.get("steps") != [] \
                or job.get("runner_name", "?") not in ("", None):
            return False
        notes = api_list(repo, f"repos/{repo.slug()}/check-runs/{m.group(1)}/annotations")
    except Problem:
        return False
    return any(isinstance(n, dict) and str(n.get("message") or "").startswith(NOT_STARTED) for n in notes)


def never_started(repo, entries):
    """The failed checks among `entries` when every one of them is a job GitHub never started, else []. Only failed
    checks are read from GitHub, up to the first ordinary failure."""
    failed = [e for e in entries if e["bucket"] == "fail"]
    return failed if all(job_never_started(repo, e) for e in failed) else []


def not_started_text(number, never, at=""):
    """What checks and land say of never_started's checks: their names and pages, never GitHub's reason."""
    return (f"GitHub never started {', '.join(e['name'] for e in never)} on PR #{number}{at}; open each job's page to "
            f"see why: {', '.join(e['url'] for e in never)}")


def pinned_to(observed, head):
    """Whether the observed headRefOid is the commit --head named (its full sha, or a prefix of 7 or more)."""
    return bool(observed) and observed.lower().startswith(head.lower())


def cmd_checks(args, *, open_repo_fn=None, pr_view_fn=None):
    _open = open_repo_fn or open_repo
    repo_arg = getattr(args, "repo", None)
    repo = _open(repo_arg) if repo_arg else _open()
    _pr_view = pr_view_fn or pr_view
    number = args.number
    head = getattr(args, "head", None)        # --head H (#634): the head and its checks from one view
    interval = poll_interval()
    deadline = time.monotonic() + args.timeout
    started = time.monotonic()
    empty_polls = 0
    observed = None
    while True:
        if head:
            view = _pr_view(repo, number, "headRefOid,statusCheckRollup")
            observed = str(view.get("headRefOid") or "")
            if not observed:
                raise Problem(f"gh pr view {number} printed no headRefOid")
        else:
            view = _pr_view(repo, number, "statusCheckRollup")
        entries = check_entries(view.get("statusCheckRollup"))
        state = overall(entries)
        if head and not pinned_to(observed, head):
            break                             # another head's checks: never a result of H
        empty_polls = empty_polls + 1 if state == "none" else 0
        if not args.wait or state in ("success", "failure"):
            break
        if state == "none" and empty_polls >= NO_CHECKS_POLLS:
            break
        if time.monotonic() + interval > deadline:
            break
        time.sleep(interval)
    moved = bool(head) and not pinned_to(observed, head)
    failed = [e for e in entries if e["bucket"] == "fail"]
    pending = [e for e in entries if e["bucket"] == "pending"]
    never = never_started(repo, failed) if head and not moved else []
    logs = failed_logs(repo, failed) if failed and not moved and not never else []    # a job never started has none
    if args.json:
        shown = [{key: e[key] for key in ("name", "state", "bucket", "url")} for e in entries]
        data = {"number": number, "state": state, "checks": shown,
                "failed": [e["name"] for e in failed], "pending": [e["name"] for e in pending], "logs": logs}
        if head:
            data.update(requested_head=head, head=observed,
                        outcome="head-changed" if moved else "not-started" if never else state)
        if never:
            data["not_started"] = [e["name"] for e in never]
        emit(True, data, "")
    if moved:
        if not args.json:
            print(f"PR #{number}: the head is {observed[:7]}, not {head[:7]}; no checks of {head[:7]} to report")
        sys.stdout.flush()
        sys.stderr.write(f"harness-pr: PR #{number} moved from {head[:7]} to {observed[:7]}; "
                         f"its checks are not {head[:7]}'s\n")
        return 1
    at = f" at {observed[:7]}" if head else ""
    if state == "none":
        warn("harness-pr", f"no checks registered on PR #{number}")
        return 0
    if state == "success":
        if not args.json:
            print(f"PR #{number}: checks green{at} ({', '.join(e['name'] for e in entries)})")
        return 0
    if state == "pending":
        waited = f" after {round(time.monotonic() - started)} s" if args.wait else ""
        if not args.json:
            print(f"PR #{number}: checks pending{at}{waited}: {', '.join(e['name'] for e in pending)}")
        return 8
    if not args.json:
        print(f"PR #{number}: checks failed{at}: " + ", ".join(f"{e['name']} ({e['state'].lower()})" for e in failed))
        for log in logs:
            print(f"\n--- {log['name']}: gh run view {log['run']} --log-failed (last {RUN_LOG_LINES} lines) ---")
            print(log["tail"])
    sys.stdout.flush()
    said = not_started_text(number, never) if never else \
        f"checks failed on PR #{number}: {', '.join(e['name'] for e in failed)}"
    sys.stderr.write(f"harness-pr: {said}\n")
    return 1


def api_list(repo, path):
    """Every item of a REST list endpoint, all pages (gh may print one JSON array per page)."""
    call = ["api", "--paginate", path]
    text = gh(call, repo.root).strip()
    decoder, items, at = json.JSONDecoder(), [], 0
    while at < len(text):
        try:
            page, at = decoder.raw_decode(text, at)
        except ValueError:
            raise Problem(f"{describe(call)} printed something other than JSON: {first_line(text[at:])[:80]}") \
                from None
        if not isinstance(page, list):
            raise Problem(f"{describe(call)} printed something other than a list")
        items += page
        while at < len(text) and text[at].isspace():
            at += 1
    return items


def latest_harness_review(reviews):
    """The submitted review with the newest submitted_at whose body carries the harness marker, or None."""
    found = [(parse_iso(r.get("submitted_at")), r) for r in reviews
             if isinstance(r, dict) and MARKER in (r.get("body") or "") and parse_iso(r.get("submitted_at"))]
    return max(found, key=lambda pair: pair[0])[1] if found else None


def short(text, n=100):
    text = one_line(text)
    return text if len(text) <= n else text[:n - 3] + "..."


def review_findings(repo, slug, number, review):
    """([finding], unlisted) of a harness review: its findings as posted, dismissals.review_findings' dicts (path,
    line, severity, body: the body's list and the inline comments, none when it says "no findings"; a finding
    without a recognisable severity is high), each with `text`, how a refusal names it (`path:line [severity] body`,
    an inline comment as it reads at the line it was posted on, original_line else line, the place a `dismiss`
    selector matches; cut to 100 characters). The inline comments are the review's in the PR's pulls/N/comments
    (dismissals.review_comments): GitHub's reviews/<id>/comments gives them no line (#533). unlisted is how many
    more high plus medium findings the summary line counts than are listed, the counts read by
    autoland.review_counts (a summary it cannot read: how many more findings of any severity the total counts, each
    as high)."""
    body = review.get("body") or ""
    if body.startswith("Harness review: no findings."):
        return [], 0
    comments = lib_review_comments(api_list(repo, f"repos/{slug}/pulls/{number}/comments"), review.get("id"))
    found = lib_review_findings(review, comments)
    listed = len(found) - len(comments)               # the body's list first, then one per inline comment in order
    for f in found[:listed]:
        place = f"{f['path']}:{f['line']}" if f["path"] and f["line"] is not None else f["path"] or "(no path)"
        f["text"] = f"{place} [{f['severity']}] {short(f['body'])}"
    for f, c in zip(found[listed:], comments):        # at the line a selector matches: where it was posted (#516)
        place = f"{c.get('path') or '(no path)'}" + (f":{f['line']}" if f["line"] is not None else "")
        f["text"] = f"{place} {short((c.get('body') or '').replace(MARKER, '').strip())}"
    counts = review_counts(body)
    if counts is not None:
        blockers = sum(1 for f in found if f["severity"] != "low")
        return found, max(counts["high"] + counts["medium"] - blockers, 0)
    m = REVIEW_COUNT.match(body)
    return found, max(int(m.group(1)) - len(found), 0) if m else 0


def review_gate(repo, number):
    """(the latest harness review, its high and medium findings, its low findings (review_findings' dicts), how
    many more high or medium findings its summary counts than it lists, the PR's reviews) when that review has
    findings and no commit on the PR is newer than it; else (review or None, [], [], 0, the reviews). A failing gh
    call raises Problem."""
    slug = repo.slug()
    reviews = api_list(repo, f"repos/{slug}/pulls/{number}/reviews")
    review = latest_harness_review(reviews)
    if review is None:
        return None, [], [], 0, reviews
    found, unlisted = review_findings(repo, slug, number, review)
    if not found and not unlisted:
        return review, [], [], 0, reviews
    submitted = parse_iso(review.get("submitted_at"))
    for c in api_list(repo, f"repos/{slug}/pulls/{number}/commits"):
        meta = c.get("commit") if isinstance(c, dict) else None
        meta = meta if isinstance(meta, dict) else {}
        when = None
        for who in ("committer", "author"):
            person = meta.get(who)
            when = when or (parse_iso(person.get("date")) if isinstance(person, dict) else None)
        if when is not None and when > submitted:
            return review, [], [], 0, reviews
    return (review, [f for f in found if f["severity"] != "low"], [f for f in found if f["severity"] == "low"],
            unlisted, reviews)


def undismissed(repo, number, tickets, reviews, blocking):
    """The `blocking` findings the owner has not dismissed (#516, harness_lib.dismissals): his `dismiss <path>:<line>
    <why>` and `dismiss <path> <why>` lines on the tickets `tickets()` names and on PR `number`, each resolved in the
    PR's harness reviews (`reviews` as the gate read them; the PR's review comments read again) and matched by
    finding_key. Any failed read, `tickets()` included, is one warning naming it, and every finding still counts;
    each request that dismisses nothing is one warning naming its selector and why."""
    try:
        requests = read_dismissals(repo.root, tickets(), number)
        snapshots = github_snapshots(repo.root, number, reviews)
    except Problem as err:
        warn("harness-pr", f"PR #{number}: cannot read the owner's dismissals ({err}); every finding counts")
        return blocking
    dismissed, unmatched = resolve_dismissals(requests, snapshots)
    for u in unmatched:
        warn("harness-pr", f"PR #{number}: dismiss {u['selector']} on {u['source']} dismisses nothing: {u['reason']}")
    return apply_dismissals(blocking, dismissed)[0]


def unaddressed(number, review, blocking, unlisted, after="no commit after it"):
    """The refusal: the high and medium findings listed, then a line for those the summary counts beyond them;
    `after` says what came after the review."""
    items = blocking + ([f"{unlisted} more high or medium not listed (see the review)"] if unlisted else [])
    return (f"PR #{number}: the latest harness review ({review.get('submitted_at')}) has "
            f"{plural(len(blocking) + unlisted, 'high or medium finding')} and {after}: " + "; ".join(items))


def label_owner_path(repo, number, tickets):
    """Whether PR `number` touches a path only the owner lands (merge_rule.owner_waits, #843); then `manual-land` is
    put on it and on each of `tickets`, whichever has it already: the sweep and the watchdog leave a ticket to the
    owner by its own label alone. A failed read or label is one warning naming it, and the ready goes on."""
    try:
        if not owner_waits(path_facts(repo.main, repo.slug(), number)):
            return False
    except Problem as err:
        warn("harness-pr", f"cannot tell whether PR #{number} touches a path only the owner lands ({err}), so no "
                           f"{MANUAL_LAND} label was set for one; run harness-pr ready {number} again")
        return False
    for n in [number, *tickets]:
        try:
            issues(repo.main).edit_labels(n, add=[MANUAL_LAND])
        except Problem as err:
            warn("harness-pr", f"cannot put the {MANUAL_LAND} label on #{n} ({err}); run harness-pr ready {number} "
                               "again")
    return True


def golden_env(repo):
    """main's committed settings (`env`), at origin/main, else main, when the golden page is there and so the rule of
    documents_text applies (#959); None when it is not."""
    for ref in golden.MAIN_REFS[:2]:                   # without its last, HEAD
        sha = git(repo.root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").stdout.strip()
        if not sha:
            continue
        if golden.ENTRY not in tree_entries(repo.root, sha, [golden.ENTRY]):
            return None
        try:
            return pinned_env(repo.root, sha)
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            raise Problem(f"cannot read main's .claude/settings.json, which names the golden documents: {err}") \
                from None
    return None


def documents_text(paths, messages, env):
    """What `## Documents` says of a pull request that changes `paths` (a rename's old and new one) in commits with
    these `messages`: the golden documents it changes, else each reason its commits give for none. Problem when it
    changes source and has neither. `env` is golden_env's."""
    changed = sorted({path for path in paths if golden.is_document(path, env)})
    if changed:
        return "\n".join(f"- `{path}`" for path in changed)
    reasons = dict.fromkeys(reason for message in messages for reason in golden.no_docs_reasons(message))
    if reasons:
        return "\n".join(f"Docs: none, because {reason}" for reason in reasons)
    source = sorted({path for path in paths if golden.is_source(path, env)})
    if not source:
        return "No source changed, and no golden document."
    more = f" and {len(source) - SOURCE_SHOWN} more" if len(source) > SOURCE_SHOWN else ""
    raise Problem(f"source changed ({', '.join(source[:SOURCE_SHOWN])}{more}) but no golden document ("
                  f"{', '.join(dict.fromkeys(golden.document_globs(env)))}), and no commit says why not; commit a "
                  "change to each document this makes wrong, or a commit (an empty one will do) with this line in its "
                  "message: `Docs: none, because <reason>`")


def check_documents(repo, number):
    """documents_text's rule on PR `number`, from the files and commits GitHub lists for it: Problem when the PR
    breaks it or cannot be checked."""
    try:
        env = golden_env(repo)
        if env is None:
            return
        slug = repo.slug()
        paths = autoland._files(repo.main, slug, number, [])[0]
        commits = api_list(repo, f"repos/{slug}/pulls/{number}/commits?per_page=100")
    except Problem as err:
        raise Problem(f"cannot check the golden documents of PR #{number}: {err}") from None
    messages = [(c.get("commit") or {}).get("message") or "" for c in as_list(commits)]
    try:
        documents_text(paths, messages, env)
    except Problem as err:
        raise Problem(f"PR #{number}: {err}; push it, then harness-pr ready {number}") from None


def cmd_ready(args):
    repo_arg = getattr(args, "repo", None)
    repo = open_repo(repo_arg) if repo_arg else open_repo()
    number = args.number
    try:
        review, blocking, lows, unlisted, reviews = review_gate(repo, number)
    except Problem as err:
        raise Problem(f"cannot check the harness review findings of PR #{number}: {err}") from None
    def closing():
        return [args.ticket] if args.ticket else closing_numbers(pr_view(repo, number, "closingIssuesReferences"))
    if blocking:                              # only a listed blocker reads the owner's dismissals (#516)
        blocking = undismissed(repo, number, closing, reviews, blocking)
    if blocking or unlisted:
        raise Problem(unaddressed(number, review, [f["text"] for f in blocking], unlisted)
                      + f"; fix them, push, then harness-pr ready {number}")
    gap = independence_gap(repo.main, repo.key, closing, str(review.get("commit_id") or "") if review else "")
    if gap:                                   # the configured independent review (#658): nothing readied
        again = "" if gap[0] == NO_INDEPENDENT else f"; review the head again, then harness-pr ready {number}"
        raise Problem(f"PR #{number}: {gap[1]}{again}")
    check_documents(repo, number)
    gh(["pr", "ready", str(number)], repo.root)
    view = pr_view(repo, number, "url,title,closingIssuesReferences,labels")
    url, title = view.get("url") or "", view.get("title") or ""
    tickets = [args.ticket] if args.ticket else closing_numbers(view)
    try:
        gated = manual_land(view, tickets, repo.root)
    except Problem as err:
        gated = False
        warn("harness-pr", f"cannot tell whether PR #{number} is manual-land ({err}); no manual-land line")
    gated = label_owner_path(repo, number, tickets) or gated
    waits = f"manual-land: waiting for /harness:land {number}" if gated else ""
    error = None
    for n in tickets:
        try:
            board(repo, "status", str(n), "in-review", "--comment", f"PR #{number} ready for review: {url}")
        except Problem as err:
            error = error or err
    notify(f"{repo.name} PR #{number} ready for review: {title}" + (f"\n{waits}" if waits else ""),
           f"harness-{repo.key}-pr-{number}")
    print(f"PR #{number} ready for review: {url}")
    if waits:
        print(waits)
    if lows:
        warn("harness-pr", f"PR #{number}: {plural(len(lows), 'low finding')} left for the owner: "
             + "; ".join(f["text"] for f in lows))
    if not tickets:
        warn("harness-pr", f"PR #{number} names no ticket (no Closes #N, no --ticket); no status changed")
    if error:
        raise Problem(f"PR #{number} is ready, but {error}")
    return 0


def conversation_of(repo, number):
    owner, name = repo.slug().split("/", 1)
    data = gh_json(["api", "graphql", "-f", f"query={CONVERSATION}", "-f", f"owner={owner}", "-f", f"repo={name}",
                    "-F", f"number={number}"], repo.root)
    pr = ((data.get("data") or {}).get("repository") or {}).get("pullRequest") if isinstance(data, dict) else None
    if not isinstance(pr, dict):
        raise Problem(f"PR #{number} not found in {repo.slug()}")
    return pr


def entry(node):
    author = node.get("author") if isinstance(node.get("author"), dict) else {}
    return {"author": author.get("login") or "ghost", "body": node.get("body") or "",
            "created_at": node.get("createdAt") or "", "url": node.get("url") or ""}


def newer(node, since):
    when = parse_iso(node.get("createdAt") or node.get("created_at"))
    return since is None or (when is not None and when > since)


def conversation(pr, since=None, unresolved=False):
    """Threads, reviews and comments without the harness's own (its marks) and, with `since`, only the newer
    ones (a thread is kept whole when any comment in it is newer)."""
    def ours(node):
        return any(mark in (node.get("body") or "") for mark in owner_words.MARKS)

    threads = []
    for t in as_list(pr.get("reviewThreads")):
        nodes = [c for c in as_list(t.get("comments")) if not ours(c)]
        if not nodes or (unresolved and t.get("isResolved")) or not any(newer(c, since) for c in nodes):
            continue
        anchor = next((c for c in nodes if c.get("path")), nodes[0])
        threads.append({"resolved": bool(t.get("isResolved")), "path": anchor.get("path") or "",
                        "line": anchor.get("line"), "comments": [entry(c) for c in nodes]})
    if unresolved:
        return {"threads": threads, "reviews": [], "comments": []}
    reviews = [dict(entry(r), state=r.get("state") or "") for r in as_list(pr.get("reviews"))
               if (r.get("body") or "").strip() and not ours(r) and newer(r, since)]
    comments = [entry(c) for c in as_list(pr.get("comments"))
                if not ours(c) and newer(c, since)]
    return {"threads": threads, "reviews": reviews, "comments": comments}


def quoted_body(body):
    lines = (body or "").strip().splitlines() or [""]
    return "\n".join([lines[0]] + ["    " + line for line in lines[1:]])


def cmd_comments(args):
    repo_arg = getattr(args, "repo", None)
    repo = open_repo(repo_arg) if repo_arg else open_repo()
    number = args.number
    since = None
    if args.since is not None:
        since = parse_iso(args.since)
        if since is None:
            raise Problem(f"--since: not an ISO-8601 time: {args.since!r}")
    found = conversation(conversation_of(repo, number), since, args.unresolved)
    if args.json:
        emit(True, dict({"number": number}, **found), "")
        return 0
    if not any(found.values()):
        print(f"No {'unresolved threads' if args.unresolved else 'comments'} on PR #{number}.")
        return 0
    blocks = []
    for resolved in (False, True):
        group = [t for t in found["threads"] if t["resolved"] == resolved]
        if not group:
            continue
        lines = [f"## {'Resolved' if resolved else 'Unresolved'} threads ({len(group)})"]
        for t in group:
            spot = f"`{t['path']}:{t['line']}`" if t["line"] else f"`{t['path']}`" if t["path"] else "(general)"
            lines.append(f"- {spot} {t['comments'][0]['url']}".rstrip())
            lines += [f"  - **{c['author']}** ({c['created_at'][:10]}): {quoted_body(c['body'])}"
                      for c in t["comments"]]
        blocks.append("\n".join(lines))
    if found["reviews"]:
        blocks.append("\n".join([f"## Reviews ({len(found['reviews'])})"] + [
            f"- **{r['author']}** {r['state']} ({r['created_at'][:10]}): {quoted_body(r['body'])}"
            for r in found["reviews"]]))
    if found["comments"]:
        blocks.append("\n".join([f"## Comments ({len(found['comments'])})"] + [
            f"- **{c['author']}** ({c['created_at'][:10]}): {quoted_body(c['body'])}" for c in found["comments"]]))
    print("\n\n".join(blocks))
    return 0


def utc_stamp(when):
    return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def at_or_after(text, since):
    when = parse_iso(text)
    return when is not None and when >= since


def round_findings(key, ticket):
    """Every finding of the ticket's review rounds, each {"round", "severity", "path", "line", "body"}."""
    out = []
    for index, rnd in enumerate(load_rounds(key, ticket), 1):
        k = rnd.get("round") if isinstance(rnd.get("round"), int) else index
        for group in ("blocking", "low", "outside"):
            out += [{"round": k, "severity": f.get("severity"), "path": f.get("path"), "line": f.get("line"),
                     "body": f.get("body") or ""} for f in as_list(rnd.get(group)) if isinstance(f, dict)]
    return out


def parked_since(repo, since):
    """The `**Parked**` issue comments created at or after `since`, oldest first. The API's `since` filters by
    the last update, so the creation time is checked here."""
    endpoint = f"repos/{repo.slug()}/issues/comments?since={utc_stamp(since)}&per_page=100"
    pages = gh_json(["api", endpoint, "--paginate", "--slurp"], repo.root)
    if not isinstance(pages, list):
        raise Problem(f"gh api {endpoint} printed no list of comments")
    out = []
    for page in pages:
        for c in (page if isinstance(page, list) else [page]):
            if not isinstance(c, dict) or not at_or_after(c.get("created_at"), since):
                continue
            lines = (c.get("body") or "").strip().splitlines()
            if not lines or lines[0].strip() != PARKED:
                continue
            issue = re.search(r"/issues/(\d+)", c.get("issue_url") or c.get("html_url") or "")
            out.append({"ticket": int(issue.group(1)) if issue else None, "url": c.get("html_url") or "",
                        "created_at": c.get("created_at"), "reason": first_line("\n".join(lines[1:]))})
    return sorted(out, key=lambda p: parse_iso(p["created_at"]))


def merged_since(repo, since):
    """The PRs merged at or after `since`, oldest first, each with its ticket, review-round findings and
    conversation without the harness's own."""
    data = gh_json(["pr", "list", "--state", "merged", "--search", f"merged:>={utc_stamp(since)[:10]}", "--json",
                    "number,title,url,mergedAt,headRefName", "--limit", "100"], repo.root)
    prs = [p for p in as_list(data) if isinstance(p, dict) and at_or_after(p.get("mergedAt"), since)]
    out = []
    for p in sorted(prs, key=lambda p: parse_iso(p["mergedAt"])):
        ticket = TICKET_BRANCH.match(p.get("headRefName") or "")
        ticket = int(ticket.group(1)) if ticket else None
        out.append({"number": p.get("number"), "title": p.get("title") or "", "url": p.get("url") or "",
                    "merged_at": p.get("mergedAt"), "ticket": ticket,
                    "findings": round_findings(repo.key, ticket) if ticket is not None else [],
                    "comments": conversation(conversation_of(repo, p.get("number")))})
    return out


def learn_text(data):
    head = f"Since {data['since']}" + (f" (last learn run {data['last_run']})" if data["last_run"] else "")
    blocks = [head]
    for p in data["prs"]:
        ticket = f"ticket #{p['ticket']}" if p["ticket"] is not None else "no ticket"
        lines = [f"## PR #{p['number']} {p['title']} ({ticket}, merged {p['merged_at']})", p["url"]]
        for f in p["findings"]:
            spot = f"`{f['path']}:{f['line']}`" if f["line"] else f"`{f['path']}`" if f["path"] else "(no path)"
            lines.append(f"- round {f['round']} [{f['severity']}] {spot} {one_line(f['body'])}")
        talk = p["comments"]
        for t in talk["threads"]:
            spot = f"`{t['path']}:{t['line']}`" if t["line"] else f"`{t['path']}`" if t["path"] else "(general)"
            lines += [f"- thread {spot} **{c['author']}**: {one_line(c['body'])}" for c in t["comments"]]
        lines += [f"- review **{r['author']}** {r['state']}: {one_line(r['body'])}" for r in talk["reviews"]]
        lines += [f"- comment **{c['author']}**: {one_line(c['body'])}" for c in talk["comments"]]
        blocks.append("\n".join(lines))
    if not data["prs"]:
        blocks.append("No PRs merged.")
    parked = [f"- #{x['ticket']} {x['created_at']}: {x['reason']} {x['url']}".rstrip() for x in data["parked"]]
    blocks.append("\n".join(["Parked:"] + parked) if parked else "Parked: none")
    return "\n\n".join(blocks)


def cmd_learn(args):
    repo_arg = getattr(args, "repo", None)
    repo = open_repo(repo_arg) if repo_arg else open_repo()
    path = repo.state("learn.json")
    if args.mark:
        stamp = now_iso()
        write_json(path, {"last_run": stamp}, prefix=".learn-")
        emit(args.json, {"last_run": stamp}, f"learn run recorded at {stamp}")
        return 0
    record = read_json(path)
    last_run = record.get("last_run") if isinstance(record, dict) else None
    last_run = last_run if parse_iso(last_run) is not None else None
    if args.since is not None:
        since = parse_iso(args.since)
        if since is None:
            raise Problem(f"--since: not an ISO-8601 time: {args.since!r}")
    elif last_run is not None:
        since = parse_iso(last_run)
    else:
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=LEARN_DAYS)
    since = since.replace(microsecond=0)
    data = {"since": utc_stamp(since), "last_run": last_run, "prs": merged_since(repo, since),
            "parked": parked_since(repo, since)}
    emit(args.json, data, learn_text(data))
    return 0


def age(created):
    when = parse_iso(created)
    if when is None:
        return "?"
    minutes = max(0, int((dt.datetime.now(dt.timezone.utc) - when).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 24 * 60:
        return f"{minutes // 60}h"
    return f"{minutes // (24 * 60)}d"


def awaiting_in(repo, project=None):
    prs = gh_json(["pr", "list", "--author", "@me", "--state", "open", "--json", AWAIT_FIELDS], repo.root)
    rows = []
    for pr in prs if isinstance(prs, list) else []:
        if not isinstance(pr, dict) or pr.get("isDraft") or not pr.get("number"):
            continue
        number = int(pr["number"])
        threads = conversation(conversation_of(repo, number), unresolved=True)["threads"]
        tickets = closing_numbers(pr)
        m = TICKET_BRANCH.match(pr.get("headRefName") or "")
        ticket = tickets[0] if tickets else int(m.group(1)) if m else None
        row = {"number": number, "title": pr.get("title") or "", "ticket": ticket, "url": pr.get("url") or "",
               "created_at": pr.get("createdAt") or "", "age": age(pr.get("createdAt")),
               "checks": CHECK_WORDS[overall(check_entries(pr.get("statusCheckRollup")))],
               "unresolved": len(threads)}
        rows.append(dict({"project": project}, **row) if project else row)
    return rows


def registry_projects():
    fn = _host_fn("registry_projects", None)
    if fn is not None:
        return fn()
    path = harness_home("projects.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as err:
        raise Problem(f"cannot read file {path}: {err}") from None
    projects = data.get("projects") if isinstance(data, dict) else None
    out = []
    for p in projects if isinstance(projects, list) else []:
        if isinstance(p, dict) and isinstance(p.get("path"), str):
            out.append((p.get("name") or os.path.basename(p["path"].rstrip("/")), os.path.expanduser(p["path"])))
    return out


def cmd_awaiting(args, *, open_repo_fn=None, awaiting_in_fn=None, repo_cls=None, git_fn=None):
    _open_repo = open_repo_fn or open_repo
    _awaiting_in = awaiting_in_fn or awaiting_in
    _repo_cls = repo_cls or Repo
    _git = git_fn or git
    rows, errors = [], []
    if args.all_projects:
        for name, path in registry_projects():
            if not os.path.isdir(path) or _git(path, "remote", "get-url", "origin").returncode != 0:
                continue
            try:
                rows += _awaiting_in(_repo_cls(path), name)
            except Problem as err:
                errors.append(f"{name}: {err}")
    else:
        repo_arg = getattr(args, "repo", None)
        rows = _awaiting_in(_open_repo(repo_arg) if repo_arg else _open_repo())
    if args.json:
        emit(True, rows, "")
    elif not rows:
        print("No pull requests awaiting you.")
    else:
        head = (["PROJECT"] if args.all_projects else []) + ["PR", "TITLE", "TICKET", "AGE", "CHECKS", "UNRESOLVED",
                                                             "URL"]
        body = [([r["project"]] if args.all_projects else []) +
                [f"#{r['number']}", r["title"], f"#{r['ticket']}" if r["ticket"] else "-", r["age"], r["checks"],
                 str(r["unresolved"]), r["url"]] for r in rows]
        print(table([head] + body))
    for line in errors:
        warn("harness-pr", line)
    return 0


def cmd_gate(args):
    """The auto-land verdict for PR P: `<verdict>: <reason>`, or with --json {pr, verdict, code, reason, rule, head,
    ticket}; exit 0 whatever the verdict. A gh or git call that fails gives wait/gh naming it (fail closed)."""
    repo_arg = getattr(args, "repo", None)
    repo = open_repo(repo_arg) if repo_arg else open_repo()
    number, facts = args.number, {}
    try:
        fetch_origin(repo.main)
        settings = gate_settings(repo.main)
        if settings["autoland"]:
            facts = gather_facts(repo.main, repo.slug(), number)
        result = evaluate(facts, settings)
    except Problem as err:
        facts = getattr(err, "facts", None) or facts
        result = {"verdict": "wait", "code": "gh", "reason": one_line(err), "rule": None}
    out = dict({"pr": number}, **result, head=facts.get("head_sha"),
               ticket=(facts.get("ticket") or {}).get("number"))
    emit(args.json, out, f"{out['verdict']}: {out['reason']}")
    return 0


def cmd_gpt_status(args):
    status = gpt_status(os.path.abspath(args.worktree))
    emit(args.json, status, f"{status['mode']}: {status['reason']}")
    return 0
