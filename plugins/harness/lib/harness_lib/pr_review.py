"""PR body rendering and inline review posting (`harness-pr review`) (#787)."""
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

from harness_lib.pr_core import *
from harness_lib.pr_gates import *

def show_ticket(repo, number):
    out = board(repo, "show", str(number), "--json")
    try:
        data = json.loads(out)
    except ValueError:
        raise Problem(f"harness-board show {number} printed something other than JSON") from None
    if not isinstance(data, dict):
        raise Problem(f"harness-board show {number} printed no ticket")
    return data


def red_record(repo):
    """The branch's red record from harness-red status, or None when there is none."""
    done = tool("harness-red", ["status", "--json", "--worktree", repo.root], repo.root, check=False)
    if done.returncode != 0:
        return None
    try:
        data = json.loads(done.stdout)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("no_tests") is True:    # a no-tests ticket has no red run
        return None
    return data


def first_paragraph(text):
    lines = []
    for line in (text or "").strip().splitlines():
        if not line.strip():
            break
        lines.append(line.strip())
    return " ".join(lines)


def tests_block(items, red):
    lines = [f"- {item}" for item in items] or ["None listed on the ticket."]
    files = (red or {}).get("run_files") or (red or {}).get("test_files") or []
    files = [f for f in files if isinstance(f, str) and f]
    if files:
        lines += ["", "Test files run: " + ", ".join(f"`{f}`" for f in files)]
    return "\n".join(lines)


def review_summary(findings):
    if findings is None:
        return "No review attached."
    if not findings:
        return "No findings."
    c = severity_counts(findings)
    lines = [f"{plural(len(findings), 'finding')}: {c['high']} high, {c['medium']} medium, {c['low']} low."]
    highs = [f for f in findings if f["severity"] == "high"]
    if highs:
        lines += ["", "High:"] + [f"- {where(f)}: {indented(f['body'])}" for f in highs]
    return "\n".join(lines)


def render(template, values):
    """One pass of {{name}} substitution, so a value that contains braces is left alone."""
    return PLACEHOLDER.sub(lambda m: values.get(m.group(1), m.group(0)), template)


def pr_body(number, ticket, red, verify_text, findings, notes=None, review=None, documents=None):
    """The PR body from the template; `review`, when given, is an open PR's Review section text, kept in place of
    the summary of `findings`; `documents`, when given, is the Documents section's text."""
    sections = ticket.get("sections") if isinstance(ticket.get("sections"), dict) else {}
    dod = [str(x).strip() for x in sections.get("definition_of_done") or [] if str(x).strip()]
    tests = [str(x).strip() for x in sections.get("tests") or [] if str(x).strip()]
    risky = ticket.get("risk") == "high" or "risk:high" in (ticket.get("labels") or [])
    values = {
        "number": str(number),
        "summary": first_paragraph(sections.get("request")) or ticket.get("title") or f"Ticket #{number}.",
        "notes_section": f"## Notes\n{notes}\n\n" if notes else "",
        "dod_checklist": "\n".join(dod) or "None listed on the ticket.",
        "tests_list": tests_block(tests, red),
        "red_kind": str(red.get("kind") or "unknown") if red else "none",
        "red_exit": str(red.get("exit")) if red else "-",
        "red_tail": "none: the ticket is no-tests" if "no-tests" in (ticket.get("flags") or [])
        else fence_safe(tail(red.get("tail"), RED_TAIL_LINES)) if red else "No red run recorded on this branch.",
        "verify_tail": fence_safe(tail(verify_text, VERIFY_TAIL_LINES)) if verify_text is not None
        else "No verify log attached.",
        "documents_section": f"## Documents\n{documents}\n\n" if documents else "",
        "review_summary": review if review is not None else review_summary(findings),
        "risks": HIGH_RISK if risky else NO_RISK,
    }
    path = TEMPLATES / "pr_body.md"
    return render(read_text(str(path), "template"), values)


def created_pr(out):
    found = PR_URL.findall(out)
    if not found:
        raise Problem(f"gh pr create printed no pull request URL: {first_line(out)[:80]}")
    url = [m.group(0) for m in PR_URL.finditer(out)][-1]
    return int(found[-1]), url


def diff_path(text):
    text = text.rstrip("\n")
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        text = text[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if text == "/dev/null":
        return None
    return text[2:] if text.startswith("b/") else text


def diff_lines(text):
    """{(path, new-side line)} for every added or context line in a unified diff."""
    found = set()
    path, line_no, old_left, new_left = None, 0, 0, 0
    for raw in text.splitlines():
        if old_left > 0 or new_left > 0:
            if raw.startswith("\\"):                  # \ No newline at end of file
                continue
            tag = raw[:1]
            if tag == "-":
                old_left -= 1
                continue
            if path:
                found.add((path, line_no))
            line_no += 1
            new_left -= 1
            if tag != "+":                             # a context line (or an empty one with its space stripped)
                old_left -= 1
            continue
        if raw.startswith("diff --git "):
            path = None
        elif raw.startswith("+++ "):
            path = diff_path(raw[4:])
        else:
            m = HUNK.match(raw)
            if m:
                old_left = int(m.group(1)) if m.group(1) is not None else 1
                line_no = int(m.group(2))
                new_left = int(m.group(3)) if m.group(3) is not None else 1
    return found


def fix_lines(root, base, head):
    """{(path, new-side line)} of the lines `head` added or changed since `base`: the `+` lines of the zero-context
    diff, no context lines (unlike the inline placement's diff_lines over the full diff)."""
    return diff_lines(git_ok(root, "diff", "--unified=0", "--no-color", "--no-ext-diff", base, head))


def merged_findings(groups, unresolved):
    """The findings of `groups` in order, one entry per finding_key ([path, body]); an unresolved prior blocker's key
    keeps the blocker as recorded, whichever reviewer repeated it."""
    blockers = {tuple(finding_key(f)): f for f in unresolved}
    merged, seen = [], set()
    for group in groups:
        for f in group:
            k = tuple(finding_key(f))
            if k not in seen:
                seen.add(k)
                merged.append(blockers.get(k, f))
    return merged


def off_fix_demoted(findings, lines, prior):
    """`findings` with each new high or medium (its key not one of the `prior` blockers') whose (path, line) is not
    in `lines` recorded as low (#519); a finding with no line is off the fix."""
    return [dict(f, severity="low") if f["severity"] in ("high", "medium") and tuple(finding_key(f)) not in prior
            and (f["path"], f["line"]) not in lines else f for f in findings]


def review_body(model, findings, outside):
    c = severity_counts(findings)
    parts = [f"Harness review ({model}): {plural(len(findings), 'finding')}, {c['high']} high, "
             f"{c['medium']} medium, {c['low']} low."]
    if outside:
        parts.append("\n".join(["Not on a changed line:"] + [f"- {where(f)} [{f['severity']}] {indented(f['body'])}"
                                                            for f in outside]))
    parts.append(MARKER)
    return "\n\n".join(parts)


def post_review(repo, number, findings, model, checked, head=None, receipt_marker=None, *, named_summary=False):
    """Post `findings` on PR `number` as one COMMENT review carrying the harness marker, inline where they sit on
    the diff, the rest listed in its body; no findings posts `Harness review: no findings. Checked: <checked>`.
    Returns (review_id, inline, outside): the id GitHub gave the review (None for a no-findings post, or when the
    reply names none) and the findings posted inline and in the body. Problem when the post fails."""
    suffix = "\n\n" + receipt_marker if receipt_marker else ""
    if not findings and head is None:
        gh(["pr", "review", str(number), "--comment", "-b",
            f"Harness review: no findings. Checked: {checked}\n\n{MARKER}"], repo.root)
        return None, [], []
    slug = repo.slug()
    if head and not findings:
        body = (review_body(model, [], []) if named_summary else
                f"Harness review: no findings. Checked: {checked}\n\n{MARKER}") + suffix
        gh(["api", "-X", "POST", f"repos/{slug}/pulls/{number}/reviews", "--input", "-"], repo.root,
           stdin=json.dumps({"event": "COMMENT", "body": body, "commit_id": head}))
        return None, [], []
    diff = gh_run(["pr", "diff", str(number)], repo.root)
    if diff.returncode != 0:
        warn("harness-pr", f"gh pr diff {number} failed ({first_line(diff.stderr) or f'exit {diff.returncode}'}); "
                           "every finding goes in the review body")
        lines = set()
    else:
        lines = diff_lines(diff.stdout)
    inline, outside = [], []
    for f in findings:
        (inline if f["path"] and f["line"] and (f["path"], f["line"]) in lines else outside).append(f)
    comments = [{"path": f["path"], "line": f["line"], "side": "RIGHT",
                 "body": f"[{f['severity']}] {f['body']}\n\n{MARKER}"} for f in inline]
    call = ["api", "-X", "POST", f"repos/{slug}/pulls/{number}/reviews", "--input", "-"]
    payload = {"event": "COMMENT", "body": review_body(model, findings, outside) + suffix, "comments": comments}
    if head:
        payload["commit_id"] = head
    done = gh_run(call, repo.root, stdin=json.dumps(payload))
    if done.returncode != 0 and comments and (not receipt_marker or "422" in done.stderr):
        warn("harness-pr",
             f"GitHub refused the inline comments ({first_line(done.stderr) or f'exit {done.returncode}'}); "
             "posting every finding in the review body")
        inline, outside = [], findings
        payload.update(body=review_body(model, findings, outside) + suffix, comments=[])
        done = gh_run(call, repo.root, stdin=json.dumps(payload))
    if done.returncode != 0:
        raise Problem(f"{describe(call)} failed: {first_line(done.stderr) or f'exit {done.returncode}'}")
    try:
        reply = json.loads(done.stdout)
    except ValueError:
        reply = None
    review_id = reply.get("id") if isinstance(reply, dict) else None
    if not isinstance(review_id, int) or isinstance(review_id, bool):
        review_id = None
    return review_id, inline, outside


def update_review(repo, number, review_id, findings, inline, model, checked, receipt_marker):
    """Rewrite the body of the harness review `review_id` on PR `number` (#517) to the one post_review would post
    for `findings`, those in `inline` already posted inline and the rest listed, the receipt marker kept; its inline
    comments stay as they are. Problem when the id is unknown or the PUT fails."""
    if not isinstance(review_id, int) or isinstance(review_id, bool):
        raise Problem("the review's id is unknown")
    if findings:
        body = review_body(model, findings, [f for f in findings if f not in inline])
    else:
        body = f"Harness review: no findings. Checked: {checked}\n\n{MARKER}"
    gh(["api", "-X", "PUT", f"repos/{repo.slug()}/pulls/{number}/reviews/{review_id}", "--input", "-"], repo.root,
       stdin=json.dumps({"body": body + "\n\n" + receipt_marker}))


def cmd_review(args):
    repo_arg = getattr(args, "repo", None)
    repo = open_repo(repo_arg) if repo_arg else open_repo()
    number = args.number
    findings = load_findings(args.findings)
    _review_id, inline, outside = post_review(repo, number, findings, args.model, args.checked)
    if not findings:
        print(f"PR #{number}: review posted, no findings")
        return 0
    print(f"PR #{number}: review posted, {plural(len(findings), 'finding')} "
          f"({len(inline)} inline, {len(outside)} in the body)")
    return 0
