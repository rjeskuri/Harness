"""`harness-work finish N --pr P --json` (#635): the work loop's steps 7 to 9 (the CI wait, the head review coverage,
ready, land --catch-up --loop) as one resumable foreground command that launches no model.

The contract these tests hold it to (docs/design.md has it in full):
- stdout is one JSON object: {"ticket": N, "pr": P, "outcome", "observed_head" (the PR head it last saw),
  "checked_head" (the head whose completed checks it judged, null when none), "reviewed_head" (the commit of the
  latest harness review, null when none), "evidence" {...}, "counters" {...}, "next" (the orchestrator's next action:
  a non-empty line on every outcome but landed)}. Exits: landed 0, manual-land 9; ci-fix, not-started, review,
  conflict, owner-input, park, refused and post-merge 1. A bad invocation, a flag finish does not take
  (--accept-findings, --discard) included, is the existing parser's (harness_lib.cli.Parser): one line on stderr naming it, nothing on
  stdout, exit 1, before any gh call.
- evidence: on ci-fix `failed` (the failed checks' names) and `logs` ([{"run", "name", "tail"}]) as
  `harness-pr checks P --head H --json` reports them; on conflict `conflicts` (the paths); whenever a land ran,
  `land`: that land's own --json document (#634: merged, merge_commit, catch_up_head, cleanup, canary, ...).
- Pending checks are waited inside the process: 13 initial windows of 420 s (91 minutes, #844), then park; the
  land's initial call and 12 consecutive reruns on pending, then park. Running finish again resets neither, and
  pending records no CI attempt. When every failed check is a job GitHub never started (#844), at the head or at the
  merge of main the land pushed: not-started, naming the job and its page and not GitHub's reason, with no CI
  attempt, no notification and nothing kept, so the next finish judges the same head afresh. Any other
  completed CI result is recorded once in harness-work's attempt store (`ci fail`), a later check run on the same
  commit being a new result, and the existing stage policy answers (retry and escalate: ci-fix; park).
- Only the existing operations change anything: `harness-pr ready` (reconciled, never repeated once done) and
  `harness-pr land --catch-up --loop` (its receipt, lock, gates, catch-up, cleanup stop, canary and dispatch). A
  head that is the reviewed commit or adds only clean merges of main to it (autoland.at_head) is covered; a fix, a
  hand-resolved merge or no review at all is a `review` handoff, before ready. Two conflict resolutions, then park.
  Before acting, finish checks that the ticket, the PR and its branch belong together in the selected repository
  and reads the ticket's labels: needs-input is the owner-input handoff, a failed read refuses with nothing done.

The fixtures are pr_support's (the scripted fake gh, the harness-board and harness-work stand-ins on PATH, the
recorded `claude`) and a real project per test or row, not written in Python: a bare origin; the main checkout
`proj` (package.json, a GitHub Actions workflow running `npm test`, an executable scripts/smoke.sh canary logging
each run to SMOKE_LOG); the ticket worktree on BRANCH with widget.js and test/widget.test.js committed as "Add the
widget" and pushed (self.head0); a clone `elsewhere` moving origin's main as other PRs do; the ticket cache of #12
(as `harness-work start` leaves it, with its tests, code and review passes) and a clean local review round of the
head. `codex`, `npm`, `node` and `npx` on PATH only log that they ran (TOOLS_LOG).

In front of fakegh sits a "finish" gh answering from the bare origin what GitHub derives from it: `gh pr view 34`
(its head origin's ticket branch; draft until `gh pr ready 34`; its checks per head, by sha, else per pushed head in
order of first sight; MERGED with the mergeCommit after the merge), `gh pr ready 34`, `gh pr merge 34` (a squash of
the head's tree onto origin's main, the branch deleted, after running the scenario's `nested` invocations and,
with `die_after_merge`, killing the process group of the finish that asked), the compare of main with a commit and
PR 34's commits. Every other gh call goes to fakegh.

The time model: HARNESS_POLL_SECONDS (harness-pr's poll interval) is 1000 s here, longer than a 420 s window, so
each wait window (`harness-pr checks P --head H --wait --timeout 420`) and each land call (`land --catch-up`, whose
--timeout is 420 s) reads the checks once and returns at once. The checks at a head move one step per such read: a
view of PR 34 whose --json is `headRefOid,statusCheckRollup` (the pinned checks' poll) or land's own field list.
Any other view shows the last step without moving it.

Run: python3 -m unittest discover -s plugins/harness/tests -p test_work_finish.py -v
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import unittest

import fakegh
import inproc_runner
import pr_support
from git_template_support import TemplateGitRepo
from gitrepo_support import run_in_process
from pr_support import (BINS, BRANCH, EPIC_SAID, FAKEGH, FIXTURE_A, FIXTURE_B, GIT, GREEN, LAND_FIELDS, PENDING, RAN,
                        REPO_VIEW, SH, TICKET_12_BODY, PrTest, at, board_ticket, check_run, codex_review, executable,
                        files_calls, gate_calls, harness_review, job_calls, job_url, land_view, pr_data,
                        status_context, write)

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(os.path.dirname(HERE), "bin", "harness-work")
HOOKS = os.path.join(os.path.dirname(HERE), "hooks")

# The finish gh: argv[1] the git binary, argv[2] fakegh, the rest gh's own arguments. FINISHGH_SCENARIO names its
# JSON: {"origin", "branch", "view": PR 34's other fields, "rollups": {name: statusCheckRollup}, "checks": {sha:
# [name per poll, the last repeating]}, "new_heads": [[name per poll, ...] per other head, in order of first sight],
# "polls": [the --json field lists that read the checks as a poll], "draft", "squash", "nested": [argv, ...], "cwd",
# "die_after_merge", "spare_pgid": the test runner's process group, never killed}. Its state sits beside it in
# .state.json ("answered": [[sha, checks name, fields, polled] per view of PR 34], "polled": {sha: polls}, "new",
# "ready", "merged", "merged_head", "merged_checks", "answered_at_merge"); the nested runs' results in .nested.json.
FINISH_GH = r'''import json, os, re, signal, subprocess, sys

GIT, FAKEGH, ARGV = sys.argv[1], sys.argv[2], sys.argv[3:]
SCENARIO = os.environ["FINISHGH_SCENARIO"]
with open(SCENARIO, encoding="utf-8") as fh:
    SC = json.load(fh)
STATE = SCENARIO + ".state.json"
PULLS = "repos/o/r/pulls/34/commits"


def git(*args):
    done = subprocess.run([GIT, "--git-dir", SC["origin"], "-c", "commit.gpgsign=false"] + list(args),
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return done.returncode, done.stdout.strip()


def sha_of(rev):
    code, out = git("rev-parse", "--verify", "--quiet", rev + "^{commit}")
    return out if code == 0 and out else None


def load():
    if not os.path.exists(STATE):
        return {}
    with open(STATE, encoding="utf-8") as fh:
        return json.load(fh)


def save(state):
    tmp = "%s.%d.tmp" % (STATE, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, STATE)


def log():
    with open(os.environ["FAKEGH_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": ARGV, "stdin": ""}) + "\n")


def answer(data):
    if "--jq" in ARGV:
        expr = ARGV[ARGV.index("--jq") + 1]
        if expr != ".":
            if not re.fullmatch(r"(\.[A-Za-z_]\w*)+", expr):
                sys.stderr.write("finishgh: unsupported --jq " + expr + "\n")
                sys.exit(1)
            for key in expr[1:].split("."):
                data = data.get(key) if isinstance(data, dict) else None
        sys.stdout.write((data if isinstance(data, str) else json.dumps(data)) + "\n")
    else:
        sys.stdout.write(json.dumps(data))
    sys.exit(0)


def asked():
    k = ARGV.index("--json")
    return ARGV[k + 1] if k + 1 < len(ARGV) else ""


def checks_name(state, sha, poll):
    seq = SC["checks"].get(sha)
    if seq is None:
        new = state.setdefault("new", [])
        if sha not in new:
            new.append(sha)
        heads = SC.get("new_heads") or [["green"]]
        seq = heads[min(new.index(sha), len(heads) - 1)]
    polled = state.setdefault("polled", {})
    n = polled.get(sha, 0)
    if poll:
        polled[sha] = n + 1
        return seq[min(n, len(seq) - 1)]
    return seq[min(max(n - 1, 0), len(seq) - 1)]


def view():
    state = load()
    fields = asked()
    poll = fields in SC["polls"]
    if state.get("merged"):
        shown, name, poll = state["merged_head"], state["merged_checks"], False
        more = {"state": "MERGED", "mergeCommit": {"oid": state["merged"]}, "isDraft": False}
    else:
        shown = sha_of("refs/heads/" + SC["branch"])
        name = checks_name(state, shown, poll)
        more = {"state": "OPEN", "mergeCommit": None, "isDraft": bool(SC["draft"]) and not state.get("ready")}
    state.setdefault("answered", []).append([shown, name, fields, poll])
    save(state)
    log()
    answer(dict(SC["view"], headRefOid=shown, statusCheckRollup=SC["rollups"][name], **more))


def ready():
    log()
    state = load()
    state["ready"] = True
    save(state)
    sys.exit(0)


def run_nested():
    env = dict(os.environ, FINISHGH_NESTED="1")
    env.pop("HARNESS_GH_LOGGED", None)
    results = []
    for argv in SC["nested"]:
        try:
            done = subprocess.run(argv, cwd=SC["cwd"], env=env, capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, timeout=60)
            results.append({"argv": argv, "exit": done.returncode, "stdout": done.stdout, "stderr": done.stderr})
        except subprocess.TimeoutExpired:
            results.append({"argv": argv, "exit": None, "stdout": "", "stderr": "still running after 60 s"})
    with open(SCENARIO + ".nested.json", "w", encoding="utf-8") as fh:
        json.dump(results, fh)


def merge():
    log()
    if SC.get("nested") and not os.environ.get("FINISHGH_NESTED"):
        run_nested()
    state = load()
    if state.get("merged"):
        sys.stderr.write("GraphQL: Pull request #34 is already merged (mergePullRequest)\n")
        sys.exit(1)
    head, main = sha_of("refs/heads/" + SC["branch"]), sha_of("refs/heads/main")
    tree = git("rev-parse", head + "^{tree}")[1]
    commit = git("commit-tree", tree, "-p", main, "-m", SC["squash"])[1]
    git("update-ref", "refs/heads/main", commit, main)
    git("update-ref", "-d", "refs/heads/" + SC["branch"])
    answered = state.get("answered", [])
    name = next((a[1] for a in reversed(answered) if a[0] == head), "none")
    state.update(merged=commit, merged_head=head, merged_checks=name, answered_at_merge=len(answered))
    save(state)
    if SC.get("die_after_merge") and os.getpgrp() != SC.get("spare_pgid"):
        os.killpg(os.getpgrp(), signal.SIGKILL)   # the finish that asked dies with the merge done on GitHub
    sys.exit(0)


def compare(token):
    base, _, head = token.split("/compare/", 1)[1].partition("...")
    head_sha, base_sha = sha_of(head), sha_of("refs/heads/" + base)
    if not head_sha or not base_sha:
        return                                # not a commit of this origin: fakegh answers
    log()
    behind = int(git("rev-list", "--count", head_sha + ".." + base_sha)[1])
    ahead = int(git("rev-list", "--count", base_sha + ".." + head_sha)[1])
    status = "diverged" if behind and ahead else "behind" if behind else "ahead" if ahead else "identical"
    answer({"behind_by": behind, "ahead_by": ahead, "status": status, "total_commits": ahead})


def commits():
    out = git("rev-list", "--reverse", "--parents", "refs/heads/main..refs/heads/" + SC["branch"])[1]
    items = []
    for line in out.splitlines():
        sha, *parents = line.split()
        when = "2026-10-12T09:00:00Z"
        items.append({"sha": sha, "parents": [{"sha": p} for p in parents],
                      "commit": {"message": "Commit " + sha[:7], "author": {"name": "Test", "date": when},
                                 "committer": {"name": "Test", "date": when}}})
    answer([items] if "--slurp" in ARGV else items)


if ARGV[:3] == ["pr", "view", "34"] and "--json" in ARGV:
    view()
if ARGV[:3] == ["pr", "ready", "34"]:
    ready()
if ARGV[:3] == ["pr", "merge", "34"]:
    merge()
if ARGV[:1] == ["api"]:
    for tok in ARGV:
        if tok.startswith("repos/o/r/compare/"):
            compare(tok)
        if tok.split("?")[0] == PULLS:
            log()
            commits()
os.execv(sys.executable, [sys.executable, "-I", "-S", FAKEGH] + ARGV)
'''

SMOKE_SCRIPT = """#!/bin/sh
printf 'canary ran in %s\\n' "$(pwd -P)" >> "$SMOKE_LOG"
exit 0
"""
# The project: not Python. Its CI is GitHub Actions running npm; nothing runs it here (TOOLS_LOG would show it).
PROJECT = {
    "README.md": "# proj\n",
    "package.json": '{"name": "proj", "version": "1.0.0", "scripts": {"test": "node test/widget.test.js"}}\n',
    ".github/workflows/ci.yml": ("name: CI\non: pull_request\njobs:\n  unit-tests:\n    runs-on: ubuntu-latest\n"
                                 "    steps:\n      - uses: actions/checkout@v4\n      - run: npm ci\n"
                                 "      - run: npm test\n"),
    ".claude/settings.json": '{"env": {"HARNESS_TEST_CMD": "npm test"}}\n',
    "scripts/smoke.sh": SMOKE_SCRIPT,
}
BRANCH_FILES = {"widget.js": "module.exports = () => 2;\n",
                "test/widget.test.js": "require('assert').strictEqual(require('../widget')(), 2);\n"}
JS_FILES = sorted(BRANCH_FILES)

PINNED = "headRefOid,statusCheckRollup"       # harness-pr checks --head H: one view per poll (#634)
RUN_1, RUN_2 = "81110001", "82220002"
UNSTARTED_URL = job_url(9001, "83330003")    # the page of the job GitHub never started (#844)
LOG_1 = "FAIL test/widget.test.js\n  AssertionError: expected 2 frobs, got 1 (first run)\n"
LOG_2 = "FAIL test/widget.test.js\n  AssertionError: expected 2 frobs, got 0 (the re-run)\n"


def run_url(run):
    return job_url(7, run)


UNSTARTED = check_run("browser-tests", conclusion="FAILURE", url=UNSTARTED_URL)
ROLLUPS = {"green": GREEN, "pending": PENDING, "none": [], "status": [status_context("unit-tests", "SUCCESS")],
           "unstarted": [UNSTARTED, check_run("lint")],
           "unstarted_red": [UNSTARTED, check_run("unit-tests", conclusion="FAILURE", url=run_url(RUN_1))],
           "red": [check_run("unit-tests", conclusion="FAILURE", url=run_url(RUN_1)), check_run("lint")],
           "red_rerun": [check_run("unit-tests", conclusion="FAILURE", url=run_url(RUN_2)), check_run("lint")]}
P, G = "pending", "green"
SQUASH = "Add the widget (#34)"
OUTCOME_KEYS = ("ticket", "pr", "outcome", "observed_head", "checked_head", "reviewed_head", "evidence", "counters",
                "next")
BOARD_WRITES = ("status", "needs-input", "park", "comment", "close", "promote", "retype", "unpark")
GH_WRITES = {("pr", "ready"), ("pr", "merge"), ("pr", "comment"), ("pr", "edit"), ("pr", "close"),
             ("issue", "edit"), ("issue", "comment"), ("issue", "close")}
PASSES = [{"stage": s, "tier": "opus", "effort": "high", "result": "pass", "at": f"2026-12-06T0{k}:00:00Z"}
          for k, s in enumerate(("tests", "code", "review"), 1)]
CI_FAIL = {"stage": "ci", "tier": "opus", "effort": "high", "result": "fail", "at": "2026-12-06T05:00:00Z"}
FROBS_ONCE = ("widget.js", 1, "high", "Frobs only once on empty input.")
HEAD_57 = hashlib.sha1(b"the head of PR 57").hexdigest()
FINISH_CMD = "harness-work finish 12 --pr 34 --json"
FAKES = {}


def view_57():
    """PR 57: another ticket's PR (#13), on its own branch."""
    view = dict(pr_data(FIXTURE_B))
    view.update(land_view(headRefOid=HEAD_57, headRefName="t/13-add-the-gizmo", closingIssuesReferences=[{"number": 13}],
                          url="https://github.com/o/r/pull/57", title="Add the gizmo (#13)", isDraft=True))
    return view


def bash_hooks():
    """The PreToolUse Bash hooks hooks.json wires, in order, but readonly_allow.py (it never denies)."""
    with open(os.path.join(HOOKS, "hooks.json"), encoding="utf-8") as fh:
        entries = json.load(fh)["hooks"]["PreToolUse"]
    group = next(e for e in entries if e["matcher"] == "Bash")
    names = [os.path.basename(h["args"][0]) for h in group["hooks"]]
    return [n for n in names if n != "readonly_allow.py"]


def setUpModule():
    pr_support.setUpModule()
    root = BINS["root"]
    script = write(os.path.join(root, "finishgh.py"), FINISH_GH)
    livebin, toolbin = os.path.join(root, "livebin"), os.path.join(root, "toolbin")
    gh = executable(os.path.join(livebin, "gh"),
                    f'#!{SH}\nprintf \'%s\\n\' "gh $*" >> "$ORDER_LOG"\n'
                    f'exec "{sys.executable}" -I -S "{script}" "{GIT}" "{FAKEGH}" "$@"\n')
    for name in ("codex", "npm", "node", "npx"):
        executable(os.path.join(toolbin, name), f'#!{SH}\nprintf \'%s\\n\' "{name} $*" >> "$TOOLS_LOG"\nexit 0\n')
    FAKES.update(livebin=livebin, toolbin=toolbin, gh=gh)


def tearDownModule():
    pr_support.tearDownModule()


class FinishFixture(PrTest):
    """A real project per test or row (new_repos), the finish gh in front of fakegh, and the land's conversation.
    Each test's first `harness-work finish` is a process of its own; later ones go through run_in_process with the
    same argv, cwd and environment, except `process=True` (a finish that is killed), always a process of its own."""

    ran_a_process = False
    ran_a_hook = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._finish_tmpl = TemplateGitRepo.create(
            files=PROJECT,
            executable_files=("scripts/smoke.sh",),
            exclude_lines=(".claude/worktrees/",),
            branch=BRANCH,
            worktree_rel=os.path.join(".claude", "worktrees", "t-12-add-the-widget"),
            worktree_files=BRANCH_FILES,
            push_branch=True,
            track_branch=False,
            extra_clone="elsewhere",
            origin_name="origin.git",
            repo_name="proj",
            commit_message="First",
            worktree_commit_message="Add the widget",
        )
        cls.addClassCleanup(cls._finish_tmpl.cleanup)

    # ----------------------------------------------------------- the project
    def make_repos(self):
        self.new_repos()

    def new_repos(self, status="in-progress", attempts=(), labels=()):
        """A fresh project under tmp/r<k> (see the module docstring), ticket #12 started on BRANCH with `status`,
        its attempts (the three passes, then `attempts`) and the labels task, status:<status> and `labels` (on
        GitHub, in its cache and in harness-board show), and a clean harness review of self.head0 on GitHub and in
        the local rounds."""
        self.built = getattr(self, "built", 0) + 1
        root = self.mk(f"r{self.built}")
        tmpl = type(self)._finish_tmpl
        cloned = tmpl.clone_to(root)
        self.origin = str(cloned.origin)
        self.main = str(cloned.repo)
        self.wt = str(cloned.worktree)
        self.elsewhere = str(cloned.extra_clone)
        self.base = tmpl.base_sha
        self.head0 = tmpl.worktree_sha
        self.moved = 0
        self.issue_labels = ["task", f"status:{status}", *labels]
        self.labels_unreadable = False
        self.reviews = [(self.head0, ())]
        self.rounds = []
        self.write_ticket(status, attempts, labels)
        self.add_round(self.head0)

    def ticket_record(self, status, labels=()):
        names = ["task", f"status:{status}", "size:M", "risk:low", *labels]
        return dict(board_ticket("low"), status=status, labels=names, tier="opus",
                    parent={"number": 3, "title": "Widgets", "goal": ""})

    def write_ticket(self, status="in-progress", attempts=(), labels=()):
        self.record = self.ticket_record(status, labels)
        cache = dict(self.record, branch=BRANCH, worktree=self.wt, started_at="2026-12-06T08:00:00Z",
                     attempts=[dict(a) for a in PASSES] + [dict(a) for a in attempts])
        write(self.state_path("tickets", "12.json"), json.dumps(cache))
        self.board_outputs()

    def board_outputs(self, unreadable=False):
        """harness-board's canned answers: the ticket's record for show (with `unreadable`, show fails as a failed
        gh read makes it), no answers, the epic check's line."""
        show = ({"stderr": "harness-board: gh issue view 12 failed: HTTP 502: Bad Gateway (fake)\n", "exit": 1}
                if unreadable else {"stdout": json.dumps(self.record) + "\n"})
        self.outputs(**{"harness-board": {"epic-check": {"stdout": EPIC_SAID}, "show": show,
                                          "answers": {"stdout": "[]\n"}}})

    def add_round(self, head, findings=()):
        """A review round of `head` in the local rounds, as `harness-pr findings` records it."""
        k = len(self.rounds) + 1
        blocking = [{"path": p, "line": n, "severity": s, "body": b} for p, n, s, b in findings
                    if s in ("high", "medium")]
        self.rounds.append({"round": k, "at": f"2026-12-06T1{k}:00:00Z", "head": head, "base": self.base,
                            "blocking": blocking, "low": [], "outside": [], "pr": 34, "review_id": 100 + k})
        write(self.state_path("reviews", "12", "rounds.json"), json.dumps(self.rounds))

    def no_reviews(self):
        self.reviews, self.rounds = [], []
        write(self.state_path("reviews", "12", "rounds.json"), "[]")

    def reviewed(self, head, findings=()):
        """A fresh harness review of `head` (posted after every earlier one, recorded as a local round), the
        conversation kept."""
        self.reviews.append((head, tuple(findings)))
        self.add_round(head, findings)
        self.conversation(keep=True)

    def main_commits(self, commits):
        """A commit in `elsewhere` for each (files, message), on origin's main as it is now, pushed together; the
        last one's sha."""
        self.git(self.elsewhere, "fetch", "-q", "origin")
        self.git(self.elsewhere, "reset", "-q", "--hard", "origin/main")
        for files, message in commits:
            for path, text in files.items():
                write(os.path.join(self.elsewhere, path), text)
            self.git(self.elsewhere, "add", "-A")
            self.git(self.elsewhere, "commit", "-q", "-m", message)
        self.git(self.elsewhere, "push", "-q", "origin", "HEAD:refs/heads/main")
        return self.git(self.elsewhere, "rev-parse", "HEAD")

    def advance_main(self, n=1):
        """`n` commits on origin's main, each adding a file of its own outside the PR's; main's new sha."""
        commits = []
        for _ in range(n):
            self.moved += 1
            commits.append(({f"notes/change_{self.moved}.md": f"change {self.moved}\n"},
                            f"Another PR lands ({self.moved})"))
        return self.main_commits(commits)

    def conflict_on_main(self, k):
        """Main changes widget.js, which the branch changes too; main's new sha."""
        return self.main_commits([({"widget.js": f"module.exports = () => {10 + k};  // main {k}\n"},
                                   f"Main changes the widget ({k})")])

    def git_try(self, repo, *args):
        return subprocess.run([GIT, "-C", repo, "-c", "commit.gpgsign=false"] + list(args), env=self.env(),
                              capture_output=True, text=True)

    def commit_on_branch(self, files, message):
        """A commit of `files` on the ticket branch in its worktree, pushed; its sha."""
        for path, text in files.items():
            write(os.path.join(self.wt, path), text)
        self.git(self.wt, "add", "-A")
        self.git(self.wt, "commit", "-q", "-m", message)
        self.git(self.wt, "push", "-q", "origin", BRANCH)
        return self.git(self.wt, "rev-parse", "HEAD")

    def merge_main_by_hand(self, resolve=None, edit=None):
        """origin/main merged into the ticket branch in its worktree and pushed: a clean merge (neither given), a
        conflict resolved by writing `resolve` ({path: text}), or a clean merge whose tree `edit` changes before it
        is committed; the merge's sha."""
        self.git(self.wt, "fetch", "-q", "origin")
        if resolve is None and edit is None:
            self.git(self.wt, "merge", "-q", "--no-edit", "origin/main")
        else:
            done = self.git_try(self.wt, "merge", "-q", "--no-commit", "--no-ff", "origin/main")
            if resolve is not None:
                self.assertNotEqual(done.returncode, 0, "the merge of main should conflict")
            else:
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            for path, text in (resolve if resolve is not None else edit).items():
                write(os.path.join(self.wt, path), text)
            self.git(self.wt, "add", "-A")
            self.git(self.wt, "commit", "-q", "--no-edit")
        self.git(self.wt, "push", "-q", "origin", BRANCH)
        return self.git(self.wt, "rev-parse", "HEAD")

    def origin_rev(self, ref):
        return self.git(self.origin, "rev-parse", ref)

    def origin_refs(self):
        return self.git(self.origin, "for-each-ref", "--format=%(refname) %(objectname)")

    def parents(self, sha):
        return self.git(self.origin, "rev-list", "--parents", "-n1", sha).split()[1:]

    # ----------------------------------------------------------- the fakes
    def live_path(self):
        return os.path.join(self.tmp, "finishgh.json")

    def smoke_log(self):
        return os.path.join(self.tmp, "smoke-runs.log")

    def tools_log(self):
        return os.path.join(self.tmp, "tools.log")

    def env(self, stubs=True, **extra):
        env = super().env(stubs=stubs)
        env.update(PATH=os.pathsep.join([FAKES["livebin"], FAKES["toolbin"], env["PATH"]]), HARNESS_GH=FAKES["gh"],
                   FINISHGH_SCENARIO=self.live_path(), SMOKE_LOG=self.smoke_log(), TOOLS_LOG=self.tools_log(),
                   HARNESS_POLL_SECONDS="1000")
        env.update(extra)
        return env

    def live(self, checks=None, new_heads=(), labels=(), nested=(), die_after_merge=False):
        """The finish gh's scenario, its state, the nested results and the canary log reset: `checks` {sha: [name
        per poll]} (self.head0 green by default), `new_heads` the names per poll of each other head in order of
        first sight (green when none), `labels` on PR 34, `nested` the argvs run inside `gh pr merge 34`."""
        view = dict(pr_data(FIXTURE_A))
        view.update(land_view(labels=[{"name": n} for n in labels]))
        view["files"] = [{"path": p, "additions": 3, "deletions": 0} for p in JS_FILES]
        for key in ("headRefOid", "statusCheckRollup", "mergeCommit", "state", "isDraft"):
            view.pop(key, None)
        path = self.live_path()
        write(path, json.dumps({
            "origin": self.origin, "branch": BRANCH, "view": view, "rollups": ROLLUPS,
            "checks": {self.head0: [G]} if checks is None else {k: list(v) for k, v in checks.items()},
            "new_heads": [list(s) for s in new_heads], "polls": [PINNED, LAND_FIELDS], "draft": True,
            "squash": SQUASH, "nested": [list(a) for a in nested], "cwd": self.main,
            "die_after_merge": die_after_merge, "spare_pgid": os.getpgrp()}))
        for leftover in (path + ".state.json", path + ".nested.json", self.smoke_log(), self.tools_log()):
            if os.path.exists(leftover):
                os.unlink(leftover)

    def live_update(self, **changes):
        """The scenario changed in place, its state kept."""
        with open(self.live_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        data.update(changes)
        write(self.live_path(), json.dumps(data))

    def live_state(self):
        path = self.live_path() + ".state.json"
        if not os.path.exists(path):
            return {}
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def nested_results(self):
        with open(self.live_path() + ".nested.json", encoding="utf-8") as fh:
            return json.load(fh)

    def conversation(self, keep=False, *, review_fixture=harness_review, pr_comments=()):
        """fakegh's part: self.reviews as harness reviews (each (commit, findings), posted in that order), the
        account, the repository, ticket #12 with self.issue_labels (its reads failing with self.labels_unreadable),
        PR #34's comments, the Resolution's reads, PR 57, the failed runs' logs and the failed jobs (7 ran, 9001 never
        started). Without `keep` every log is cleared."""
        reviews = []
        for k, (sha, findings) in enumerate(self.reviews):
            review, comments = review_fixture(101 + k, at(10 + k), inline=findings)
            reviews.append((dict(review, commit_id=sha), comments))
        issue = {"state": "OPEN", "labels": [{"name": n} for n in self.issue_labels], "comments": []}
        calls = []
        if self.labels_unreadable:
            calls.append(fakegh.rest_entry("issues/12", "GET", exact=True, stderr="HTTP 502: Bad Gateway (fake)\n",
                                           exit=1))
        calls += gate_calls(reviews) + [
            fakegh.issue_entry(34, pull_request=True, comments=list(pr_comments)),
            {"match": ["api", "user"], "contains": ["--jq"], "stdout": "rjeskuri\n"},
            {"match": ["api", "user"], "stdout_json": {"login": "rjeskuri", "type": "User"}},
            REPO_VIEW,
            {"match": ["issue", "view", "12", "--json", "state,labels,comments"], "stdout_json": issue},
            {"match": ["issue", "edit", "12"], "stdout": ""},
            *files_calls(34, JS_FILES),
            {"match": ["issue", "view", "12"],
             "stdout_json": dict(issue, number=12, title="Add the widget", body=TICKET_12_BODY,
                                 url="https://github.com/o/r/issues/12")},
            {"match": ["issue", "comment", "12"], "stdout": "https://github.com/o/r/issues/12#issuecomment-1\n"},
            {"contains": ["repos/o/r/issues/12/comments"], "stdout_json": []},
            {"match": ["pr", "view", "57"], "stdout_json": view_57()},
            {"match": ["run", "view", RUN_1], "stdout": LOG_1},
            {"match": ["run", "view", RUN_2], "stdout": LOG_2},
            *job_calls(7, **RAN), *job_calls(9001),
        ]
        if keep:
            write(self.scenario_path, json.dumps({"calls": fakegh.as_rest(calls)}))
        else:
            self.scenario(calls)

    def finish(self, *extra, number=12, pr=34, process=False, **env):
        args = ["finish", str(number), "--pr", str(pr), "--json", *extra]
        run_env = self.env(**env)
        if process or not inproc_runner.can_run_inproc(WORK, args, run_env):
            return subprocess.run([sys.executable, WORK, *args], cwd=self.main, env=run_env,
                                  capture_output=True, text=True, timeout=300, start_new_session=True)
        return inproc_runner.run_cli(WORK, args=args, cwd=self.main, env=run_env)

    # ----------------------------------------------------------- what happened
    def answered(self):
        return self.live_state().get("answered", [])

    def polls(self, sha, since=0):
        """The reads of the checks at `sha` (views that poll them) after the first `since` views."""
        return sum(1 for a in self.answered()[since:] if a[0] == sha and a[3])

    def merges(self):
        return [a for a in self.gh_argv() if a[:3] == ["pr", "merge", "34"]]

    def readies(self):
        return [a for a in self.gh_argv() if a[:3] == ["pr", "ready", "34"]]

    def squashes(self):
        return self.git(self.origin, "log", "--format=%s", "main").splitlines().count(SQUASH)

    def lines(self, path):
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [line for line in fh.read().splitlines() if line]

    def smoke_runs(self):
        return self.lines(self.smoke_log())

    def board(self, verb, number=12):
        return [a for a in self.stub_calls("harness-board") if a[:2] == [verb, str(number)]]

    def landed_comments(self):
        return [a for a in self.board("comment") if "--body" in a and a[a.index("--body") + 1].startswith("Landed in")]

    def model_calls(self):
        """Every model launch: the recorded `claude` and the logging `codex`."""
        return self.stub_calls("claude") + [x for x in self.lines(self.tools_log()) if x.split()[0] == "codex"]

    def project_ci_runs(self):
        return [x for x in self.lines(self.tools_log()) if x.split()[0] in ("npm", "node", "npx")]

    def attempts(self, number=12):
        with open(self.state_path("tickets", f"{number}.json"), encoding="utf-8") as fh:
            return json.load(fh).get("attempts") or []

    def ci_fails(self):
        return [a for a in self.attempts() if a.get("stage") == "ci" and a.get("result") == "fail"]

    def effects(self):
        """Every one-time effect of landing PR 34, and the parks, counted in the fake external state."""
        return {"merge calls": len(self.merges()), "squash commits on main": self.squashes(),
                "canary runs": len(self.smoke_runs()), "ticket closes": len(self.board("close")),
                "Landed in comments": len(self.landed_comments()), "dispatches": len(self.dispatches()),
                "parks": len(self.board("park"))}

    ONE_LAND = {"merge calls": 1, "squash commits on main": 1, "canary runs": 1, "ticket closes": 1,
                "Landed in comments": 1, "dispatches": 1, "parks": 0}
    NOTHING = {"merge calls": 0, "squash commits on main": 0, "canary runs": 0, "ticket closes": 0,
               "Landed in comments": 0, "dispatches": 0, "parks": 0}

    def mutations(self):
        """Every change finish could make: gh writes (ready, merge, comments, labels), harness-board writes and
        dispatches."""
        gh = [a for a in self.gh_argv() if tuple(a[:2]) in GH_WRITES]
        board = [["harness-board"] + a for a in self.stub_calls("harness-board") if a[:1] and a[0] in BOARD_WRITES]
        return gh + board + [["harness-work"] + d["argv"] for d in self.dispatches()]

    # ----------------------------------------------------------- asserts
    def result(self, p, code, outcome, ticket=12, pr=34):
        """finish's exit is `code` and its stdout one JSON object of the contract whose outcome is `outcome`;
        the object."""
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.returncode, code, f"stdout:\n{p.stdout}\nstderr:\n{p.stderr}")
        try:
            data = json.loads(p.stdout)
        except ValueError:
            self.fail(f"stdout is not one JSON document:\n{p.stdout}\nstderr:\n{p.stderr}")
        self.assertIsInstance(data, dict, p.stdout)
        self.assertEqual(data.get("outcome"), outcome, data)
        self.assertEqual((data.get("ticket"), data.get("pr")), (ticket, pr), data)
        self.assertEqual([k for k in OUTCOME_KEYS if k not in data], [], data)
        self.assertIsInstance(data["evidence"], dict, data)
        self.assertIsInstance(data["counters"], dict, data)
        if outcome != "landed":
            self.assertTrue(isinstance(data["next"], str) and data["next"].strip(), data)
        return data

    def assertNotStarted(self, p):
        """`p` is finish's not-started (#844): `next` names the job and says to open its page, the evidence names the
        job, and the document (what goes on the ticket) links the page and never repeats GitHub's reason; no CI
        attempt, merge, park, dispatch or model, and no notification but ready's own. The document."""
        data = self.result(p, 1, "not-started")
        self.assertIn("browser-tests", data["next"])
        self.assertRegex(data["next"].lower(), r"\bopen\b")
        self.assertIn("browser-tests", json.dumps(data["evidence"]))
        self.assertIn(UNSTARTED_URL, p.stdout)
        for reason in ("not started because", "spending limit"):
            self.assertNotIn(reason, p.stdout)
        self.assertEqual(self.ci_fails(), [])
        self.assertEqual(self.effects(), self.NOTHING)
        self.assertEqual(self.model_calls(), [])
        self.assertEqual([n for n in self.notifications() if "ready for review" not in json.dumps(n)], [])
        return data

    def land_doc(self, data):
        land = data["evidence"].get("land")
        self.assertIsInstance(land, dict, data)
        return land

    # ----------------------------------------------------------- the guards
    def hook_env(self):
        return PrTest.env(self)               # the plain fakegh: the hooks' gh reads are scripted calls

    def hook_gh(self, pr_labels=(), ticket_labels=(), unreadable=False):
        """What land_owner reads: PR 34 (closing #12) with `pr_labels`, ticket #12 with `ticket_labels`; with
        `unreadable` the PR read fails."""
        view = {"number": 34, "labels": [{"name": n} for n in pr_labels], "closingIssuesReferences": [{"number": 12}]}
        failed = {"stderr": "HTTP 502: Bad Gateway (fake)\n", "exit": 1}
        self.scenario([
            dict({"match": ["pr", "view", "34"]}, **(failed if unreadable else {"stdout_json": view})),
            {"match": ["issue", "view", "12"], "stdout_json": {"labels": [{"name": n} for n in ticket_labels]}},
        ], rest=False)

    def run_hook(self, script, event, args=()):
        stdin = json.dumps(event)
        if not self.ran_a_hook:
            self.ran_a_hook = True
            r = subprocess.run([sys.executable, script, *args], input=stdin, capture_output=True, text=True,
                               env=self.hook_env(), cwd=self.main, timeout=90)
        else:
            r = run_in_process(script, args=args, stdin=stdin, cwd=self.main, env=self.hook_env())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def denial(self, r):
        """The deny reason in a hook's answer, or None."""
        if not r.stdout.strip():
            return None
        out = json.loads(r.stdout).get("hookSpecificOutput") or {}
        return out.get("permissionDecisionReason") or "deny" if out.get("permissionDecision") == "deny" else None

    def event(self, command, cwd, **more):
        data = {"session_id": "sess-1", "transcript_path": "/dev/null", "cwd": cwd, "permission_mode": "default",
                "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
                "tool_use_id": "toolu_01"}
        data.update(more)
        return data

    def claude_denials(self, command, agent=None, cwd=None):
        """The deny reasons of the Bash hooks hooks.json runs before a Claude Bash call of `command` (from the
        subagent `agent`, else the main session)."""
        more = {"agent_id": "agent-1", "agent_type": agent} if agent else {}
        event = self.event(command, cwd or self.main, **more)
        found = []
        for name in bash_hooks():
            reason = self.denial(self.run_hook(os.path.join(HOOKS, name), event))
            if reason:
                found.append(f"{name}: {reason}")
        return found

    def codex_denial(self, command, role=None, cwd=None):
        """codex_pretool.py's deny reason for a Codex Bash call of `command` in the process role `role` (None: the
        main Codex session)."""
        event = self.event(command, cwd or self.main, permission_mode="bypassPermissions", model="codex",
                           turn_id="turn-1")
        return self.denial(self.run_hook(os.path.join(HOOKS, "codex_pretool.py"), event,
                                         ["--role", role] if role else []))


class Finish(FinishFixture):
    def test_finish_lands_after_owner_dismisses_native_codex_finding(self):
        finding = ("widget.js", 1, "high", "Frobs twice on empty input.")
        owner = {"author": {"login": "rjeskuri"}, "body": "dismiss widget.js:1 The caller rejects empty inputs.",
                 "createdAt": at(11), "url": "https://github.com/o/r/pull/34#issuecomment-77"}
        self.reviews = [(self.head0, [finding])]
        self.live()
        self.conversation(review_fixture=codex_review)

        blocked = self.result(self.finish(), 1, "refused")
        self.assertIn(finding[3], blocked["evidence"]["reason"])
        self.assertEqual((self.readies(), self.merges()), ([], []))

        self.conversation(keep=True, review_fixture=codex_review, pr_comments=[owner])
        p = self.finish()
        self.assertNotIn("cannot read the owner's dismissals", p.stderr)
        data = self.result(p, 0, "landed")
        self.assertEqual((data["reviewed_head"], data["checked_head"]), (self.head0, self.head0))
        self.assertEqual(self.live_state()["merged_head"], self.head0)
        self.assertEqual(len(self.readies()), 1)
        self.assertEqual(len(self.merges()), 1)

    def test_finish_waits_catches_up_and_lands_without_a_model(self):
        """Main is one commit ahead (another PR landed), the reviewed head's checks are pending, then green. One
        `finish 12 --pr 34 --json` readies the PR, lands it with the catch-up (a clean merge of main M, pushed,
        whose own checks go pending, then green) and returns 0, outcome landed: M observed and checked, the
        pre-merge head reviewed, the land's evidence (its merge commit the squash on origin's main, M its catch-up).
        It went through the land (its receipt, the canary, one dispatch: the land's own), ran no model and none of
        the project's own CI, and recorded no CI failure."""
        tip = self.advance_main(1)
        self.live(checks={self.head0: [P, G]}, new_heads=[[P, G]])
        self.conversation()
        data = self.result(self.finish(), 0, "landed")
        state = self.live_state()
        merge, squash = state["merged_head"], self.origin_rev("refs/heads/main")
        self.assertEqual(self.parents(merge), [self.head0, tip], "M is the clean merge of main the land pushed")
        self.assertEqual(state["merged"], squash)
        self.assertEqual((data["observed_head"], data["checked_head"], data["reviewed_head"]),
                         (merge, merge, self.head0), data)
        land = self.land_doc(data)
        self.assertEqual({k: land.get(k) for k in ("merged", "merge_commit", "head", "cleanup", "canary")},
                         {"merged": True, "merge_commit": squash, "head": merge, "cleanup": "done",
                          "canary": "healthy"}, land)
        polled = [a[1] for a in state["answered"][:state["answered_at_merge"]] if a[0] == merge and a[3]]
        self.assertIn(P, polled, "M's own checks were pending first")
        self.assertEqual(polled[-1], G, "the merge waited for M's own checks to go green")
        with open(self.state_path("lands", "34.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh).get("merge_commit"), squash, "merged through harness-pr land")
        self.assertEqual(self.effects(), self.ONE_LAND)
        self.assertEqual(len(self.readies()), 1)
        self.assertLess(self.position("gh pr ready 34"), self.position("gh pr merge 34"))
        self.assertEqual(self.model_calls(), [])
        self.assertEqual(self.project_ci_runs(), [], "GitHub Actions runs the project's CI, not finish")
        self.assertEqual(self.ci_fails(), [])
        self.assertFalse(os.path.exists(self.wt), "the land removes the worktree")

    def test_pending_caps_survive_restart_without_failed_attempts(self):
        """Pending checks are waited for inside finish, up to 13 initial windows and the land's initial call plus 12
        consecutive pending reruns (#844). Just inside both (green at the 13th window's poll, the pushed merge green
        at the 13th land call): landed. At either cap (still pending at the 13th window, or at the 13th land call,
        when one more poll would be green): park, nothing merged. Running finish again on the
        still-pending head waits no new window and makes no new land call, and no pending ever records a CI
        failure."""
        with self.subTest("just inside both caps"):
            self.advance_main(1)
            # the first land call pushes the merge and reads none of its checks: call 13 is their 12th read
            self.live(checks={self.head0: [P] * 12 + [G]}, new_heads=[[P] * 11 + [G]])
            self.conversation()
            self.result(self.finish(), 0, "landed")
            self.assertEqual(self.ci_fails(), [])
            self.assertEqual(len(self.merges()), 1)

        with self.subTest("pending at the 13th initial window"):
            self.new_repos()
            self.live(checks={self.head0: [P] * 13 + [G]})
            self.conversation()
            self.result(self.finish(), 1, "park")
            self.assertEqual((self.merges(), self.readies(), self.ci_fails()), ([], [], []))
            self.live_update(checks={self.head0: [P]})
            since = len(self.answered())
            self.result(self.finish(), 1, "park")
            self.assertLessEqual(self.polls(self.head0, since), 1, "a rerun gets no new wait windows")
            self.assertEqual((self.merges(), self.ci_fails()), ([], []))

        with self.subTest("pending at the 13th land call"):
            self.new_repos()
            tip = self.advance_main(1)
            self.live(new_heads=[[P] * 12 + [G]])
            self.conversation()
            self.result(self.finish(), 1, "park")
            merge = self.origin_rev(f"refs/heads/{BRANCH}")
            self.assertEqual(self.parents(merge), [self.head0, tip], "the land's catch-up pushed M")
            self.assertEqual((self.merges(), self.ci_fails()), ([], []))
            self.live_update(checks={self.head0: [G], merge: [P]})
            since = len(self.answered())
            self.result(self.finish(), 1, "park")
            self.assertLessEqual(self.polls(merge, since), 1, "a rerun gets no new pending land calls")
            self.assertEqual((self.merges(), self.ci_fails()), ([], []))

    def test_a_job_that_never_started_is_not_a_failure(self):
        """#844: the head's only failed check, after a pending window, is a job GitHub never started: not-started,
        exit 1, no ready and no attempt recorded; finish again answers the same. The answer is not kept: once the
        owner has started the job again and it is green, the next finish on the same head lands."""
        self.live(checks={self.head0: [P, "unstarted"]})
        self.conversation()
        for run in ("first", "again"):
            with self.subTest(run):
                data = self.assertNotStarted(self.finish())
                self.assertEqual(data["observed_head"], self.head0, data)
                self.assertEqual((self.readies(), len(self.attempts())), ([], len(PASSES)))
        self.live_update(checks={self.head0: [G]})
        self.result(self.finish(), 0, "landed")
        self.assertEqual((self.live_state()["merged_head"], self.ci_fails()), (self.head0, []))
        self.assertEqual(self.effects(), self.ONE_LAND)

    def test_a_real_failure_beside_it_still_needs_a_coder(self):
        """#844: a job that ran and failed beside one GitHub never started is the CI failure of today: ci-fix with the
        failed check and its log, one CI failure recorded, nothing readied or merged."""
        self.live(checks={self.head0: ["unstarted_red"]})
        self.conversation()
        data = self.result(self.finish(), 1, "ci-fix")
        self.assertIn("unit-tests", data["evidence"].get("failed") or [], data)
        self.assertTrue(any(str(x.get("run")) == RUN_1 and "got 1 (first run)" in (x.get("tail") or "")
                            for x in data["evidence"].get("logs") or []), data)
        self.assertEqual(len(self.ci_fails()), 1)
        self.assertEqual((self.merges(), self.readies()), ([], []))

    def test_after_the_catch_up_a_job_never_started(self):
        """#844: the reviewed head is green, main moved, and on the merge of main the land pushed the only failed check
        is a job GitHub never started: the same not-started, the pushed merge the head it saw. Once the job is green
        there, the next finish lands that merge."""
        tip = self.advance_main(1)
        self.live(new_heads=[[P, "unstarted"]])
        self.conversation()
        data = self.assertNotStarted(self.finish())
        merge = self.origin_rev(f"refs/heads/{BRANCH}")
        self.assertEqual(self.parents(merge), [self.head0, tip], "the land's catch-up pushed M")
        self.assertEqual(data["observed_head"], merge, data)
        self.live_update(checks={self.head0: [G], merge: [G]})
        self.result(self.finish(), 0, "landed")
        self.assertEqual((self.live_state()["merged_head"], self.ci_fails()), (merge, []))
        self.assertEqual(self.effects(), self.ONE_LAND)

    def test_finish_stops_when_no_check_ran(self):
        """The reviewed head has no check, or only a green commit status (#840): finish exits 1 and passes on that no
        check ran. Nothing is merged, no fix round is asked for and no CI failure is recorded: nothing failed."""
        for name, rollup in (("no check", "none"), ("only a green commit status", "status")):
            with self.subTest(name):
                if rollup != "none":
                    self.new_repos()
                self.live(checks={self.head0: [rollup]})
                self.conversation()
                p = self.finish(HARNESS_POLL_SECONDS="0.01")
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                outcome = json.loads(p.stdout)["outcome"]
                self.assertIn(outcome, ("refused", "park"))
                data = self.result(p, 1, outcome)
                self.assertSaysNoCheckRan(data["next"])
                self.assertEqual(self.effects(), self.NOTHING)
                self.assertEqual(self.ci_fails(), [])

    def test_completed_ci_observations_are_recorded_once(self):
        """Red checks at the reviewed head (run 81110001): ci-fix with the failed check and its run's log, one CI
        failure recorded. finish again with nothing new: the same handoff, still one failure. A re-run of CI on the
        same commit (run 82220002, red again) is a new completed result: a second failure, the handoff naming the
        new run and not the old one. Nothing is readied or merged."""
        self.live(checks={self.head0: ["red"]})
        self.conversation()
        first = self.result(self.finish(), 1, "ci-fix")
        self.assertEqual(first["checked_head"], self.head0, first)
        self.assertIn("unit-tests", first["evidence"].get("failed") or [], first)
        logs = first["evidence"].get("logs") or []
        self.assertTrue(any(str(x.get("run")) == RUN_1 and "got 1 (first run)" in (x.get("tail") or "")
                            for x in logs), first)
        self.assertEqual(len(self.ci_fails()), 1)

        again = self.result(self.finish(), 1, "ci-fix")
        same = ("failed", "logs")
        self.assertEqual((again["checked_head"], {k: again["evidence"].get(k) for k in same}, again["next"]),
                         (first["checked_head"], {k: first["evidence"].get(k) for k in same}, first["next"]))
        self.assertEqual(len(self.ci_fails()), 1, "the same completed failure is recorded once")

        self.live_update(checks={self.head0: ["red_rerun"]})
        rerun = self.result(self.finish(), 1, "ci-fix")
        evidence = json.dumps(rerun["evidence"])
        self.assertIn(RUN_2, evidence)
        self.assertIn("got 0 (the re-run)", evidence)
        self.assertNotIn(RUN_1, evidence, "the old run is not replayed")
        self.assertEqual(len(self.ci_fails()), 2, "a new check run on the same commit is a new result")
        self.assertEqual((self.merges(), self.readies()), ([], []))

    def test_repair_review_and_conflict_handoffs_resume_with_existing_caps(self):
        """Red checks: ci-fix with the run's evidence. The fix pushed (green): review, since a fix is not covered
        by the earlier review. Its review supplied while main changes widget.js too: the PR readied, then conflict
        naming widget.js, nothing pushed. Resolved by hand (and reviewed) twice, main conflicting again each time:
        conflict, then park, the third conflict being past the two resolutions. Ready ran once over all five
        calls and nothing merged. Two CI failures already recorded: the next red result parks, as the stage
        policy answers, instead of a third fix round."""
        self.live(checks={self.head0: ["red"]})
        self.conversation()
        data = self.result(self.finish(), 1, "ci-fix")
        self.assertIn("unit-tests", data["evidence"].get("failed") or [], data)
        self.assertTrue(any(str(x.get("run")) == RUN_1 for x in data["evidence"].get("logs") or []), data)

        fix = self.commit_on_branch({"widget.js": "module.exports = () => 2;  // fixed\n"}, "Fix the frob")
        data = self.result(self.finish(), 1, "review")
        self.assertEqual((data["observed_head"], data["reviewed_head"]), (fix, self.head0), data)
        self.assertEqual((self.merges(), self.readies()), ([], []), "no ready before the head is reviewed")

        self.reviewed(fix)
        self.conflict_on_main(1)
        head = fix
        for k in (1, 2):
            data = self.result(self.finish(), 1, "conflict")
            self.assertEqual(set(data["evidence"].get("conflicts") or ()), {"widget.js"}, data)
            self.assertEqual(self.origin_rev(f"refs/heads/{BRANCH}"), head, "a conflicting catch-up pushes nothing")
            head = self.merge_main_by_hand(resolve={"widget.js": f"module.exports = () => 2;  // resolved {k}\n"})
            self.reviewed(head)
            self.conflict_on_main(k + 1)
        self.result(self.finish(), 1, "park")
        self.assertEqual(self.merges(), [])
        self.assertEqual(len(self.readies()), 1, "ready is reconciled across resumes, never repeated")
        self.assertEqual(len(self.ci_fails()), 1)

        with self.subTest("the CI rounds already used"):
            self.new_repos(attempts=[CI_FAIL, CI_FAIL])
            self.live(checks={self.head0: ["red"]})
            self.conversation()
            self.result(self.finish(), 1, "park")
            self.assertEqual(len(self.ci_fails()), 3)
            self.assertEqual((self.merges(), self.readies()), ([], []))

    def test_clean_merge_coverage_does_not_cover_a_hand_resolved_merge(self):
        """The head a clean merge of main into the reviewed commit, made by hand and green: covered by the review
        of its parent, so finish lands it. The nearby heads, each green with the same review: a merge of main whose
        conflict was resolved by hand, a merge of main whose tree was edited before its commit, and an ordinary
        commit after the review are each a review handoff, as is a head with no harness review at all; none is
        readied or merged."""
        with self.subTest("a clean merge of main"):
            self.advance_main(1)
            clean = self.merge_main_by_hand()
            self.live(checks={clean: [G]})
            self.conversation()
            data = self.result(self.finish(), 0, "landed")
            self.assertEqual((data["observed_head"], data["reviewed_head"]), (clean, self.head0), data)
            self.assertEqual(len(self.merges()), 1)

        for name in ("a merge resolved by hand", "a merge whose tree differs", "an ordinary commit", "no review"):
            with self.subTest(name):
                self.new_repos()
                if name == "a merge resolved by hand":
                    self.conflict_on_main(1)
                    head = self.merge_main_by_hand(resolve={"widget.js": "module.exports = () => 2;  // kept\n"})
                elif name == "a merge whose tree differs":
                    self.advance_main(1)
                    head = self.merge_main_by_hand(edit={"widget.js": "module.exports = () => 3;\n"})
                elif name == "an ordinary commit":
                    head = self.commit_on_branch({"widget.js": "module.exports = () => 4;\n"}, "Tidy the widget")
                else:
                    head = self.head0
                    self.no_reviews()
                self.live(checks={head: [G]})
                self.conversation()
                data = self.result(self.finish(), 1, "review")
                self.assertEqual(data["observed_head"], head, data)
                self.assertEqual(data["reviewed_head"], None if name == "no review" else self.head0, data)
                self.assertEqual((self.merges(), self.readies()), ([], []))

    def test_manual_land_and_owner_input_stop_without_follow_on_actions(self):
        """`manual-land` on the PR, or on its ticket only: finish readies the PR and exits 9, outcome manual-land,
        with nothing merged, parked or dispatched and the worktree kept; finish again changes nothing (no second
        ready, status change or notification). A manual-land PR whose checks are red (ci-fix) or still pending at
        the 13th window (park) is neither readied nor merged. A ticket waiting in needs-input with no answer:
        owner-input, exit 1, with no ready, merge, park, dispatch, question or comment."""
        for where in ("the PR", "the ticket"):
            with self.subTest(f"manual-land on {where}"):
                if where == "the ticket":
                    self.new_repos(labels=("manual-land",))
                self.live(labels=["manual-land"] if where == "the PR" else [])
                self.conversation()
                self.result(self.finish(), 9, "manual-land")
                self.assertEqual(len(self.readies()), 1)
                self.assertEqual(self.effects(), self.NOTHING)
                self.assertTrue(os.path.isdir(self.wt))
                said = (len(self.board("status")), len(self.notifications()))
                self.result(self.finish(), 9, "manual-land")
                self.assertEqual(len(self.readies()), 1, "ready is not repeated")
                self.assertEqual((len(self.board("status")), len(self.notifications())), said)
                self.assertEqual(self.effects(), self.NOTHING)

        # #644: Codex manual-land tickets go through finish too, so CI that is red or still pending at the 13th
        # window readies nothing and merges nothing.
        for checks, outcome in ((["red"], "ci-fix"), ([P] * 13 + [G], "park")):
            with self.subTest(f"manual-land with {outcome} checks"):
                self.new_repos()
                self.live(checks={self.head0: checks}, labels=["manual-land"])
                self.conversation()
                self.result(self.finish(), 1, outcome)
                self.assertEqual((self.readies(), self.merges()), ([], []))

        with self.subTest("an unanswered needs-input question"):
            self.new_repos(status="needs-input")
            self.live()
            self.conversation()
            self.result(self.finish(), 1, "owner-input")
            self.assertEqual(self.mutations(), [], "no ready, merge, park, dispatch, question or comment")
            self.assertEqual(self.effects(), self.NOTHING)

    def test_finish_guards_reject_unauthorized_or_mismatched_invocations(self):
        """A ticket the PR does not close, a PR of another ticket's branch, a repository whose ticket names another
        branch, unreadable ticket labels and a review with a high finding are each refused (exit 1) with nothing
        changed: no ready, merge, comment, label, park or dispatch, and origin as it was. --accept-findings and
        --discard are not finish's flags: the parser refuses them (exit 1, naming the flag) before any gh call.
        Through the hooks: a read-only role (Claude's reviewer,
        researcher or planner, Codex's reviewer) and a Codex coder role cannot run finish, directly or wrapped; a
        subagent's finish of a manual-land PR is denied, and so is any finish whose labels cannot be read; the main
        session's finish of an ordinary PR, the main Codex session's finish of a manual-land PR (#644), and a
        reviewer's read-only harness-work call, go through."""
        other = self.mk("other")
        self.git(other, "init", "-q", "-b", "main")
        write(os.path.join(other, "README.md"), "# other\n")
        self.git(other, "add", "-A")
        self.git(other, "commit", "-q", "-m", "First")
        self.git(other, "remote", "add", "origin", "https://github.com/o/other.git")
        key = hashlib.sha1(os.path.realpath(other).encode()).hexdigest()[:12]
        write(os.path.join(self.home, ".claude", "harness", "repos", key, "tickets", "12.json"), json.dumps(dict(
            self.ticket_record("in-progress"), branch="t/12-tidy-the-logs", attempts=list(PASSES),
            worktree=os.path.join(other, ".claude", "worktrees", "t-12-tidy-the-logs"))))
        write(self.state_path("tickets", "13.json"), json.dumps(dict(
            self.ticket_record("in-progress"), number=13, title="Add the gizmo", branch="t/13-add-the-gizmo",
            worktree=os.path.join(self.main, ".claude", "worktrees", "t-13-add-the-gizmo"), attempts=list(PASSES))))
        refs = self.origin_refs()
        for name, args, ticket, pr in (
                ("a ticket the PR does not close", (), 13, 34),
                ("a PR of another ticket's branch", (), 12, 57),
                ("another repository's ticket", ("--repo", other), 12, 34),
                ("unreadable ticket labels", (), 12, 34),
                ("a high finding at the head", (), 12, 34)):
            with self.subTest(name):
                self.labels_unreadable = name == "unreadable ticket labels"
                self.board_outputs(unreadable=self.labels_unreadable)
                if name == "a high finding at the head":
                    self.reviews, self.rounds = [], []
                    self.reviewed(self.head0, [FROBS_ONCE])
                self.live()
                self.conversation()
                self.result(self.finish(*args, number=ticket, pr=pr), 1, "refused", ticket=ticket, pr=pr)
                self.assertEqual(self.mutations(), [])
                self.assertEqual(self.origin_refs(), refs)
        self.labels_unreadable = False
        self.board_outputs()
        for flag in ("--accept-findings", "--discard"):
            with self.subTest(flag):
                self.conversation()
                p = self.finish(flag)
                self.assertEqual((p.returncode, p.stdout), (1, ""), p.stderr)
                self.assertIn(flag, p.stderr, "the parser names the flag finish does not take")
                self.assertEqual((self.gh_calls(), self.mutations()), ([], []))

        with self.subTest("read-only roles through the Claude hooks"):
            self.hook_gh()
            for agent, command in (("harness:reviewer", FINISH_CMD),
                                   ("harness:reviewer", f"cd {self.wt} && {FINISH_CMD}"),
                                   ("harness:researcher", f"sh -c '{FINISH_CMD}'"),
                                   ("harness:planner", f"env HARNESS_X=1 {FINISH_CMD}"),
                                   ("harness:reviewer", f"timeout 900 {FINISH_CMD}")):
                self.assertTrue(self.claude_denials(command, agent, cwd=self.wt), f"{agent}: {command}")
            self.assertEqual(self.claude_denials("harness-work runs --json", "harness:reviewer", cwd=self.wt), [])
            self.assertEqual(self.claude_denials(FINISH_CMD), [], "the main session finishes an ordinary PR")

        with self.subTest("manual-land and unreadable labels through land_owner"):
            for pr_labels, ticket_labels, command in (
                    (["manual-land"], [], FINISH_CMD),
                    (["manual-land"], [], f"cd {self.main} && {FINISH_CMD}"),
                    ([], ["manual-land"], FINISH_CMD)):
                self.hook_gh(pr_labels, ticket_labels)
                self.assertTrue(self.claude_denials(command, "harness:coder"), f"{pr_labels} {ticket_labels}")
            self.hook_gh(unreadable=True)
            self.assertTrue(self.claude_denials(FINISH_CMD), "labels that cannot be read refuse a finish")

        with self.subTest("Codex roles through codex_pretool"):
            self.hook_gh()
            for role, command in (("coder", FINISH_CMD), ("coder", f"git status && {FINISH_CMD}"),
                                  ("coder", f"sh -c '{FINISH_CMD}'"), ("reviewer", FINISH_CMD)):
                self.assertIsNotNone(self.codex_denial(command, role), f"{role}: {command}")
            self.assertIsNone(self.codex_denial("harness-pr checks 34 --json", "coder"))
            self.assertIsNone(self.codex_denial(FINISH_CMD), "the main Codex session finishes an ordinary PR")
            self.hook_gh(["manual-land"])       # #644: codex-main's finish of a manual-land PR goes through
            self.assertIsNone(self.codex_denial(FINISH_CMD), "the main Codex session finishes a manual-land PR")
            self.assertIsNotNone(self.codex_denial(FINISH_CMD, "coder"), "a Codex coder's finish of it")

    def test_resume_does_not_repeat_merge_or_post_merge_effects(self):
        """A landed finish run again: landed, the same land evidence, one of each landing effect and no new
        attempt. A finish started while another is merging the PR: refused at once, and the first lands once with
        no attempt recorded twice. A finish killed right after GitHub merged, run again twice: post-merge (cleanup
        unknown) each time, no second merge and no cleanup, canary, close, park or dispatch. A dirty worktree
        stops the land's cleanup after the merge: post-merge (cleanup stopped), the edit kept, nothing repeated."""
        added = None
        with self.subTest("a landed finish run again"):
            self.live()
            self.conversation()
            first = self.result(self.finish(), 0, "landed")
            added = len(self.attempts()) - len(PASSES)
            again = self.result(self.finish(), 0, "landed")
            keys = ("merged", "merge_commit", "cleanup", "canary")
            self.assertEqual({k: self.land_doc(again).get(k) for k in keys},
                             {k: self.land_doc(first).get(k) for k in keys})
            self.assertEqual(self.land_doc(again)["merge_commit"], self.origin_rev("refs/heads/main"))
            self.assertEqual(self.effects(), self.ONE_LAND)
            self.assertEqual(len(self.readies()), 1)
            self.assertEqual(len(self.attempts()), len(PASSES) + added, "a repeat records nothing")

        with self.subTest("a finish overlapping the merge"):
            self.new_repos()
            self.live(nested=[[sys.executable, WORK, "finish", "12", "--pr", "34", "--json"]])
            self.conversation()
            self.result(self.finish(), 0, "landed")
            (inner,) = self.nested_results()
            self.assertEqual(inner["exit"], 1, inner)
            self.assertEqual(json.loads(inner["stdout"]).get("outcome"), "refused", inner)
            self.assertEqual(self.effects(), self.ONE_LAND)
            self.assertEqual(len(self.readies()), 1)
            if added is not None:
                self.assertEqual(len(self.attempts()), len(PASSES) + added, "the overlap records nothing")

        with self.subTest("killed right after GitHub merged"):
            self.new_repos()
            self.live(die_after_merge=True)
            self.conversation()
            p = self.finish(process=True)
            self.assertIn(p.returncode, (-signal.SIGKILL, 1), p.stdout + p.stderr)
            self.assertIn("merged", self.live_state(), f"GitHub should have merged PR 34:\n{p.stdout}{p.stderr}")
            squash = self.live_state()["merged"]
            self.live_update(die_after_merge=False)
            after_kill = self.effects()
            self.assertEqual(after_kill, dict(self.NOTHING, **{"merge calls": 1, "squash commits on main": 1}))
            counted = []
            for _ in range(2):
                data = self.result(self.finish(), 1, "post-merge")
                land = self.land_doc(data)
                self.assertEqual((land.get("merged"), land.get("merge_commit"), land.get("cleanup")),
                                 (True, squash, "unknown"), land)
                self.assertEqual(self.effects(), after_kill, "nothing after the merge is replayed")
                counted.append(len(self.attempts()))
            self.assertEqual(counted[0], counted[1], "a repeated post-merge records nothing")
            self.assertTrue(os.path.isdir(self.wt))

        with self.subTest("a dirty worktree stops the cleanup"):
            self.new_repos()
            widget = os.path.join(self.wt, "widget.js")
            write(widget, "module.exports = () => 5;  // not committed\n")
            self.live()
            self.conversation()
            for k in range(2):
                data = self.result(self.finish(), 1, "post-merge")
                land = self.land_doc(data)
                self.assertEqual((land.get("merged"), land.get("merge_commit")),
                                 (True, self.origin_rev("refs/heads/main")), land)
                if k == 0:
                    self.assertEqual(land.get("cleanup"), "stopped", land)
                self.assertNotEqual(land.get("cleanup"), "done", land)
                self.assertEqual(self.effects(), dict(self.NOTHING, **{"merge calls": 1,
                                                                        "squash commits on main": 1}))
            with open(widget, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "module.exports = () => 5;  // not committed\n")


if __name__ == "__main__":
    unittest.main()
