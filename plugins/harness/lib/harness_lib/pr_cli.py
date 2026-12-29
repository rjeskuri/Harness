"""CLI argument parser and main entrypoint for harness-pr (#787)."""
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
from harness_lib.pr_review import *
from harness_lib.pr_findings import *
from harness_lib.pr_revert import *
from harness_lib.pr_land import *

COMMANDS = {
    "gpt-status": cmd_gpt_status, "open": cmd_open, "review": cmd_review, "findings": cmd_findings,
    "checks": cmd_checks, "ready": cmd_ready, "comments": cmd_comments, "learn": cmd_learn,
    "awaiting": cmd_awaiting, "land": land_command, "revert": cmd_revert, "gate": cmd_gate,
}

def number_arg(text):
    digits = text.lstrip("#")
    if not digits.isdigit() or int(digits) <= 0:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}")
    return int(digits)


def seconds_arg(text):
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of seconds: {text!r}") from None
    if not value > 0:
        raise argparse.ArgumentTypeError(f"not a positive number of seconds: {text!r}")
    return value


def sha_arg(text):
    if not SHA_TEXT.fullmatch(text.strip()):
        raise argparse.ArgumentTypeError(f"not a commit sha (7 to 40 hex digits): {text!r}")
    return text.strip().lower()


def rounds_arg(text):
    if not text.isdigit() or int(text) <= 0:
        raise argparse.ArgumentTypeError(f"not a positive number of rounds: {text!r}")
    return int(text)


def parser():
    ap = Parser(prog="harness-pr", description="Pull requests for tickets: open, review, findings, checks, ready, "
                                               "comments, learn, awaiting, land, gate, revert.")
    ap.suggest_on_error = False  # Python 3.15 enables suggestions by default.
    sub = ap.add_subparsers(dest="cmd",
                            metavar="{gpt-status,open,review,findings,checks,ready,comments,learn,awaiting,land,gate,revert}")
    sub.required = True

    with_repo = argparse.ArgumentParser(add_help=False)
    with_repo.add_argument("--repo", "--worktree", dest="repo", metavar="PATH",
                           help="repository or worktree path (default: the cwd)")

    status = sub.add_parser("gpt-status", help="show GPT policy and availability")
    status.add_argument("--worktree", "--repo", dest="worktree", default=".", metavar="PATH")
    status.add_argument("--json", action="store_true")

    op = sub.add_parser("open", help="push the ticket branch and open (or update) its draft PR")
    op.add_argument("number", type=number_arg, metavar="N", help="the ticket")
    op.add_argument("--worktree", "--repo", dest="worktree", metavar="PATH", help="the ticket worktree (default: the cwd)")
    op.add_argument("--verify-log", metavar="F", help=f"the verify output; its last {VERIFY_TAIL_LINES} lines go in")
    op.add_argument("--review", metavar="F", help="the reviewer's findings JSON")
    op.add_argument("--notes", metavar="F", help="markdown for a Notes section: a second pass, out-of-scope files")
    op.add_argument("--json", action="store_true", help='print {"number", "url"}')

    rv = sub.add_parser("review", parents=[with_repo], help="post the reviewer's findings as a COMMENT review, inline where possible")
    rv.add_argument("number", type=number_arg, metavar="P", help="the pull request")
    rv.add_argument("--findings", required=True, metavar="F", help='[{"path", "line", "severity", "body"}]')
    rv.add_argument("--checked", metavar="TEXT", default=DEFAULT_CHECKED, help="what was checked (no findings)")
    rv.add_argument("--model", metavar="NAME", default="opus", help="the reviewer's model, named in the review")

    fd = sub.add_parser("findings", help="split a review by the ticket's changed files, record the round, notes")
    fd.add_argument("number", type=number_arg, metavar="N", help="the ticket")
    fd.add_argument("--worktree", "--repo", dest="worktree", metavar="PATH", help="the ticket worktree (default: the cwd)")
    fd.add_argument("--head", help="require a clean worktree and open PR at the reviewed commit; pin the review to it")
    fd.add_argument("--review-run", metavar="ID",
                    help="publish the completed reviewer run at --head as the primary review: a Claude, Codex or "
                         "Gemini bundle run bound to this head, the round's review base and its manifest and output "
                         "digests, covering every changed path, or a Codex checkout run")
    fd.add_argument("--review", metavar="F", help="the reviewer's output: its findings array, then the verdict")
    fd.add_argument("--rulings", metavar="R", help="a file whose `Ruling:` lines go in the notes")
    fd.add_argument("--model", metavar="NAME",
                    help=f"the reviewer's model, named in the posted review ({DEFAULT_MODEL})")
    fd.add_argument("--gpt-check", action="store_true",
                    help="run an independent Sol check: publish and record immediately when candidates and prior "
                         "blockers are both empty, else stop at candidates for the reviewer's triage")
    fd.add_argument("--gpt-triage", metavar="V",
                    help="the reviewer's verdicts on the GPT check's candidates at --head: publish and record")
    fd.add_argument("--latest", action="store_true", help="print the latest recorded round; write nothing")
    fd.add_argument("--refresh", action="store_true",
                    help="apply the owner's dismissals to the latest round again, at its head; no review, no post")
    fd.add_argument("--json", action="store_true")

    ck = sub.add_parser("checks", parents=[with_repo], help="the PR's checks: 0 green, 1 failed, 8 pending")
    ck.add_argument("number", type=number_arg, metavar="P")
    ck.add_argument("--head", type=sha_arg, metavar="H",
                    help="only checks of this head count: a PR whose head is another is head-changed, exit 1")
    ck.add_argument("--wait", action="store_true", help="poll until the checks finish")
    ck.add_argument("--timeout", type=seconds_arg, default=1200.0, metavar="SECONDS", help="with --wait (1200)")
    ck.add_argument("--json", action="store_true")

    rd = sub.add_parser("ready", parents=[with_repo], help="mark the PR ready, the ticket in-review, and notify")
    rd.add_argument("number", type=number_arg, metavar="P")
    rd.add_argument("--ticket", type=number_arg, metavar="N", help="default: the issue the PR closes")

    cm = sub.add_parser("comments", parents=[with_repo], help="review threads, reviews and comments, without the harness's own")
    cm.add_argument("number", type=number_arg, metavar="P")
    cm.add_argument("--since", metavar="ISO", help="only what is newer")
    cm.add_argument("--unresolved", action="store_true", help="unresolved review threads only")
    cm.add_argument("--json", action="store_true")

    lr = sub.add_parser("learn", parents=[with_repo], help="the PRs merged and the tickets parked since the last learn run")
    lr.add_argument("--since", metavar="ISO",
                    help=f"the window's start (default: the last run, else {LEARN_DAYS} days ago)")
    lr.add_argument("--mark", action="store_true", help="record now as the last learn run; list nothing")
    lr.add_argument("--json", action="store_true")

    aw = sub.add_parser("awaiting", parents=[with_repo], help="your open, non-draft PRs")
    aw.add_argument("--all-projects", action="store_true", help="every registered project with an origin remote")
    aw.add_argument("--json", action="store_true")

    ld = sub.add_parser("land", parents=[with_repo], help="squash-merge, remove the worktree and branch, update main, close the ticket")
    ld.add_argument("number", type=number_arg, metavar="P")
    ld.add_argument("--discard", action="store_true", help="discard uncommitted changes and commits outside the PR head")
    ld.add_argument("--accept-findings", action="store_true",
                    help="land even though the latest harness review has high or medium findings at the head")
    ld.add_argument("--catch-up", action="store_true",
                    help="while behind main, merge origin/main in the ticket worktree and push; wait for the "
                         "checks; then land")
    ld.add_argument("--rounds", type=rounds_arg, default=CATCH_UP_ROUNDS, metavar="N",
                    help=f"with --catch-up: merges of main at most ({CATCH_UP_ROUNDS})")
    ld.add_argument("--timeout", type=seconds_arg, default=CATCH_UP_TIMEOUT, metavar="SECONDS",
                    help=f"with --catch-up: for all its check waits together, then exit 8 ({CATCH_UP_TIMEOUT:g})")
    ld.add_argument("--loop", action="store_true",
                    help="the /harness:work loop is landing it: the Cost block records `Landed by: loop`, else hand; "
                         "a manual-land PR, or one that touches an owner path, exits 9, nothing merged")
    ld.add_argument("--json", action="store_true",
                    help='print {"pr", "outcome", "head", ...} on stdout, progress on stderr; keep a receipt and '
                         "never replay a merged PR's land")

    gt = sub.add_parser("gate", parents=[with_repo], help="the auto-land verdict: land, wait, fix or manual, and why")
    gt.add_argument("number", type=number_arg, metavar="P")
    gt.add_argument("--json", action="store_true", help='print {"pr", "verdict", "code", "reason", "rule", '
                                                        '"head", "ticket"}')

    rt = sub.add_parser("revert", parents=[with_repo], help="revert a landed PR on main, file an incident bug, reopen the ticket")
    rt.add_argument("target", type=revert_target, metavar="P|SHA", help="a merged PR, or the commit it landed as")
    rt.add_argument("--reason", metavar="TEXT", default=DEFAULT_REASON, help="why, for the ticket and the bug")
    rt.add_argument("--evidence-file", metavar="F", help="the failing check's output, for the ticket and the bug")
    rt.add_argument("--json", action="store_true", help='print {"pr", "sha", "revert", "ticket", "bug"}')
    return ap


def main(**_bindings):
    args = parser().parse_args()
    try:
        code = COMMANDS[args.cmd](args)
    except Problem as err:
        sys.stdout.flush()
        sys.exit(f"harness-pr: {one_line(err)}")
    sys.exit(code)
