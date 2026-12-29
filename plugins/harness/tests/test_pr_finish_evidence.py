"""Pinned CI evidence and resumable landing receipts (#634).

`harness-pr checks P --head H [--wait] [--timeout S] --json` reads the PR's head and its checks in one view and says
which revision the checks it reports belong to: its JSON is the unpinned document plus `requested_head` (H), `head`
(the headRefOid of the view whose checks it lists) and `outcome` (success, failure, pending, none, head-changed or,
when every failed check is a job GitHub never started, not-started: #844, test_pr.py).
Only checks of H itself are a success of H; a PR whose head moved off H is head-changed, exit nonzero, never a
success or a CI failure of H. Without --head the document and exits are as before.

`harness-pr land P --catch-up --loop --json` prints one JSON document on stdout (its progress goes to stderr) and
keeps land's exits (0 landed, 8 pending, 9 manual-land, 1 anything else): {"pr", "outcome": landed | pending |
ci-failure | not-started | uncovered-review | conflict | manual-land | refused | post-merge, "head" (the PR head the
land judged),
"checks_state" (success, none, ... at that head), "failed" (the failed checks' names), "reviewed_head" (the latest
harness review's commit, null when there is none), "catch_up_head" (the merge of main the land pushed, null when it
pushed none), "conflicts" (the conflicted paths), "merged", "merge_commit" (null while unknown), "cleanup" (done,
unknown, ...), "canary" (healthy, degraded, failed, none, unknown), "reason" (why it did not land)}. It keeps a
receipt per PR in the repository's state area, ~/.claude/harness/repos/<key>/lands/<P>.json: a completed land is
returned from it again without another merge, cleanup, canary, ticket update or dispatch; a land interrupted or
stopped after the merge is a post-merge handoff on retry, never replayed; a receipt that is missing, unreadable or
names another merge commit than GitHub's returns no `landed`; a land overlapping another of the same PR is refused at
once, one of another PR is not held up. A plain land (no --json) keeps its cleanup resume and the owner's land of a
manual-land PR.

The fixtures are pr_support's (the scripted fake gh, the harness-board and harness-work stand-ins) and, for the land,
a real project per test or row: a bare origin, the main checkout `proj` (README.md and an executable
scripts/smoke.sh that logs each run to SMOKE_LOG and, with SMOKE_KILL set, kills the land that runs it), the ticket
worktree on BRANCH pushed with an upstream, and a clone `elsewhere` that moves origin's main as other PRs landing do.
In front of fakegh sits a "live" gh that answers from the bare origin what GitHub derives from it: `gh pr view 34`
(its head origin's ticket branch, shown `lag` views late after it moves; its checks named per head: by sha, else per
pushed head in order, one name per view, the last repeating; its state and mergeCommit), the compare of main with a
commit of origin, PR 34's commits, and `gh pr merge 34`: a squash commit of the head's tree on origin's main (the
branch deleted), after running the scenario's `nested` invocations (each a land overlapping this one) and before,
with `die_after_merge`, killing the land that asked. PR 57 is a fake one the live gh merges by state alone. Every other
gh call goes to fakegh. The checks tests use fakegh alone: one scripted view per poll.

Run: python3 -m unittest discover -s plugins/harness/tests -p test_pr_finish_evidence.py -v
"""

from __future__ import annotations

import hashlib
import signal
import unittest

import pr_support
from gitrepo_support import run_in_process
from pr_support import *  # noqa: F401,F403

# The live gh: argv[1] the git binary, argv[2] fakegh, the rest gh's own arguments. LIVEGH_SCENARIO names its JSON:
# {"origin", "branch", "number", "view": PR 34's other fields, "rollups": {name: statusCheckRollup}, "checks": {sha:
# name}, "new_heads": [[name per view, ...] per pushed head], "moves": {"<k>": ref}, "lag": views, "squash": the
# squash commit's message, "nested": [argv, ...], "cwd": theirs, "die_after_merge": bool, "fakes": {"57": {"view",
# "merge_commit"}}}; its state is kept beside it in .state.json ("answered": [[sha, checks name] per view of PR 34],
# "merged", "merged_head", "answered_at_merge"), the nested runs' results in .nested.json.
LIVE_GH = r'''import json, os, re, signal, subprocess, sys

GIT, FAKEGH, ARGV = sys.argv[1], sys.argv[2], sys.argv[3:]
SCENARIO = os.environ["LIVEGH_SCENARIO"]
with open(SCENARIO, encoding="utf-8") as fh:
    SC = json.load(fh)
STATE = SCENARIO + ".state.json"
NUMBER = SC["number"]
FAKES = SC.get("fakes") or {}
PULLS = "repos/o/r/pulls/" + NUMBER + "/commits"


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
                sys.stderr.write("livegh: unsupported --jq " + expr + "\n")
                sys.exit(1)
            for key in expr[1:].split("."):
                data = data.get(key) if isinstance(data, dict) else None
        sys.stdout.write((data if isinstance(data, str) else json.dumps(data)) + "\n")
    else:
        sys.stdout.write(json.dumps(data))
    sys.exit(0)


def checks_at(state, sha):
    if sha in SC["checks"]:
        return SC["checks"][sha]
    new = state.setdefault("new", [])
    if sha not in new:
        new.append(sha)
        ref = SC.get("moves", {}).get(str(len(new)))
        if ref:                               # main moves while the checks at this pushed head run
            git("update-ref", "refs/heads/main", ref)
    heads = SC.get("new_heads") or [["none"]]
    seq = heads[min(new.index(sha), len(heads) - 1)]
    seen = state.setdefault("seen", {})
    n = seen.get(sha, 0)
    seen[sha] = n + 1
    return seq[min(n, len(seq) - 1)]


def view():
    state = load()
    if state.get("merged"):
        shown, name = state["merged_head"], state["merged_checks"]
        more = {"state": "MERGED", "mergeCommit": {"oid": state["merged"]}}
    else:
        actual = sha_of("refs/heads/" + SC["branch"])
        shown = state.get("shown") or actual
        if actual != shown:                   # the branch moved: GitHub shows the old head for `lag` more views
            if state.get("lag_for") != actual:
                state["lag_for"], state["lag_left"] = actual, SC.get("lag", 0)
            if state["lag_left"] > 0:
                state["lag_left"] -= 1
            else:
                shown = actual
        state["shown"] = shown
        name = checks_at(state, shown)
        more = {"state": "OPEN", "mergeCommit": None}
    state.setdefault("answered", []).append([shown, name])
    save(state)
    log()
    answer(dict(SC["view"], headRefOid=shown, statusCheckRollup=SC["rollups"][name], **more))


def run_nested():
    env = dict(os.environ, LIVEGH_NESTED="1")
    env.pop("HARNESS_GH_LOGGED", None)
    results = []
    for argv in SC["nested"]:
        try:
            done = subprocess.run(argv, cwd=SC["cwd"], env=env, capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, timeout=30)
            results.append({"argv": argv, "exit": done.returncode, "stdout": done.stdout, "stderr": done.stderr})
        except subprocess.TimeoutExpired:
            results.append({"argv": argv, "exit": None, "stdout": "", "stderr": "still running after 30 s"})
    with open(SCENARIO + ".nested.json", "w", encoding="utf-8") as fh:
        json.dump(results, fh)


def merge():
    log()
    if SC.get("nested") and not os.environ.get("LIVEGH_NESTED"):
        run_nested()
    state = load()
    if state.get("merged"):
        sys.stderr.write("GraphQL: Pull request #" + NUMBER + " is already merged (mergePullRequest)\n")
        sys.exit(1)
    head, main = sha_of("refs/heads/" + SC["branch"]), sha_of("refs/heads/main")
    tree = git("rev-parse", head + "^{tree}")[1]
    commit = git("commit-tree", tree, "-p", main, "-m", SC["squash"])[1]
    git("update-ref", "refs/heads/main", commit, main)
    git("update-ref", "-d", "refs/heads/" + SC["branch"])
    answered = state.get("answered", [])
    name = next((n for s, n in reversed(answered) if s == head), "none")
    state.update(merged=commit, merged_head=head, merged_checks=name, answered_at_merge=len(answered))
    save(state)
    if SC.get("die_after_merge"):             # the land that asked dies with the merge done on GitHub
        os.kill(os.getppid(), signal.SIGKILL)
    sys.exit(0)


def fake_view(number):
    merged = load().get("fake_merged", {}).get(number)
    log()
    answer(dict(FAKES[number]["view"], state="MERGED" if merged else "OPEN",
                mergeCommit={"oid": merged} if merged else None))


def fake_merge(number):
    log()
    state = load()
    done = state.setdefault("fake_merged", {})
    if number in done:
        sys.stderr.write("GraphQL: Pull request #" + number + " is already merged (mergePullRequest)\n")
        sys.exit(1)
    done[number] = FAKES[number]["merge_commit"]
    save(state)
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


if ARGV[:2] == ["pr", "view"] and "--json" in ARGV and len(ARGV) > 2:
    if ARGV[2] == NUMBER:
        view()
    if ARGV[2] in FAKES:
        fake_view(ARGV[2])
if ARGV[:2] == ["pr", "merge"] and len(ARGV) > 2:
    if ARGV[2] == NUMBER:
        merge()
    if ARGV[2] in FAKES:
        fake_merge(ARGV[2])
if ARGV[:1] == ["api"]:
    for tok in ARGV:
        if tok.startswith("repos/o/r/compare/"):
            compare(tok)
        if tok.split("?")[0] == PULLS:
            log()
            commits()
os.execv(sys.executable, [sys.executable, "-I", "-S", FAKEGH] + ARGV)
'''

# The project's canary: each run logged; with SMOKE_KILL set it kills the land that runs it (its parent) mid-run.
SMOKE_SCRIPT = """#!/bin/sh
printf 'canary ran in %s\\n' "$(pwd -P)" >> "$SMOKE_LOG"
if [ -n "$SMOKE_KILL" ]; then kill -9 "$PPID"; fi
exit 0
"""

LIVE = {}


def setUpModule():
    pr_support.setUpModule()
    script = write(os.path.join(BINS["root"], "livegh.py"), LIVE_GH)
    livebin = os.path.join(BINS["root"], "livebin")
    gh = executable(os.path.join(livebin, "gh"),
                    f'#!{SH}\nprintf \'%s\\n\' "gh $*" >> "$ORDER_LOG"\n'
                    f'exec "{sys.executable}" -I -S "{script}" "{GIT}" "{FAKEGH}" "$@"\n')
    LIVE.update(bin=livebin, gh=gh)


def tearDownModule():
    pr_support.tearDownModule()


RED = [check_run("unit-tests", conclusion="FAILURE"), check_run("lint"), status_context("e2e/smoke", "FAILURE")]
RED_NAMES = {"unit-tests", "e2e/smoke"}
UNSTARTED = [check_run("browser-tests", conclusion="FAILURE", url=job_url(9001)), check_run("lint")]
ROLLUPS = {"green": GREEN, "pending": PENDING, "red": RED, "none": [], "unstarted": UNSTARTED,
           "unstarted_red": UNSTARTED + RED}
SQUASH = "Add the widget (#34)"
LAND = ("land", "34", "--catch-up", "--loop", "--json")
LEGACY_CHECKS_KEYS = {"number", "state", "checks", "failed", "pending", "logs"}
# The evidence a landed document carries, compared between a land and its repeats.
EVIDENCE = ("pr", "head", "checks_state", "reviewed_head", "catch_up_head", "merged", "merge_commit", "cleanup",
            "canary")
# PR 57: another ticket's PR (#13), on another branch with no worktree here, that lands while PR 34's land runs.
HEAD_57 = hashlib.sha1(b"the head of PR 57").hexdigest()
BRANCH_57 = "t/13-add-the-gizmo"


def view_57():
    view = dict(pr_data(FIXTURE_B))
    view.update(land_view(headRefOid=HEAD_57, headRefName=BRANCH_57, closingIssuesReferences=[{"number": 13}],
                          url="https://github.com/o/r/pull/57", title="Add the gizmo (#13)"))
    return view


class FinishTest(PrTest):
    """A real project per test or row (new_repos), the live gh in front of fakegh, and the land conversation. Each
    test's first `harness-pr` run is a process of its own; later runs go through gitrepo_support.run_in_process with
    the same argv, cwd and environment, except `process`, always a process of its own (a land that is killed)."""

    ran_a_process = False

    def setUp(self):
        super().setUp()
        self.outputs(**{"harness-board": {"epic-check": {"stdout": EPIC_SAID}}})

    # ----------------------------------------------------------- the project
    def make_repos(self):
        self.new_repos()

    def new_repos(self):
        """A fresh project under tmp/r<k>: the bare origin; `proj` (README.md, scripts/smoke.sh, `.claude/worktrees/`
        excluded, the commit "First") pushed to it; the ticket worktree on BRANCH from main with widget.py and
        tests/test_widget.py committed as "Add the widget" and pushed with an upstream (self.head0); the clone
        `elsewhere`; and the cached parents of tickets #12 and #13, epic #3."""
        self.built = getattr(self, "built", 0) + 1
        root = self.mk(f"r{self.built}")
        self.origin, self.main = self.mk(f"r{self.built}", "origin.git"), self.mk(f"r{self.built}", "proj")
        self.git(self.origin, "init", "-q", "--bare", "-b", "main")
        self.git(self.main, "init", "-q", "-b", "main")
        write(os.path.join(self.main, "README.md"), "# proj\n")
        os.chmod(write(os.path.join(self.main, "scripts", "smoke.sh"), SMOKE_SCRIPT), 0o755)
        write(os.path.join(self.main, ".git", "info", "exclude"), ".claude/worktrees/\n")
        self.git(self.main, "add", "-A")
        self.git(self.main, "commit", "-q", "-m", "First")
        self.git(self.main, "remote", "add", "origin", self.origin)
        self.git(self.main, "push", "-q", "-u", "origin", "main")
        self.wt = os.path.join(self.main, ".claude", "worktrees", "t-12-add-the-widget")
        self.git(self.main, "worktree", "add", "-q", "--no-track", "-b", BRANCH, self.wt, "main")
        write(os.path.join(self.wt, "widget.py"), "def frob():\n    return 2\n")
        write(os.path.join(self.wt, "tests", "test_widget.py"), "def test_frob():\n    assert True\n")
        self.git(self.wt, "add", "-A")
        self.git(self.wt, "commit", "-q", "-m", "Add the widget")
        self.git(self.wt, "push", "-q", "-u", "origin", BRANCH)
        self.head0 = self.git(self.wt, "rev-parse", "HEAD")
        self.elsewhere = os.path.join(root, "elsewhere")
        subprocess.run([GIT, "clone", "-q", self.origin, self.elsewhere], env=self.env(), check=True,
                       capture_output=True)
        self.moved = 0
        for n in (12, 13):
            write(self.state_path("tickets", f"{n}.json"),
                  json.dumps({"number": n, "parent": {"number": 3, "title": "Widgets", "goal": ""}}))

    def main_commits(self, commits, ref="refs/heads/main"):
        """A commit in `elsewhere` for each (files, message), on origin's main as it is now (a land may have moved
        it), pushed together to `ref`; the last one's sha."""
        self.git(self.elsewhere, "fetch", "-q", "origin")
        self.git(self.elsewhere, "reset", "-q", "--hard", "origin/main")
        for files, message in commits:
            for path, text in files.items():
                write(os.path.join(self.elsewhere, path), text)
            self.git(self.elsewhere, "add", "-A")
            self.git(self.elsewhere, "commit", "-q", "-m", message)
        self.git(self.elsewhere, "push", "-q", "origin", f"HEAD:{ref}")
        return self.git(self.elsewhere, "rev-parse", "HEAD")

    def advance_main(self, n):
        """`n` commits on origin's main, each adding a file of its own outside the PR's; main's new sha."""
        commits = []
        for _ in range(n):
            self.moved += 1
            commits.append(({f"elsewhere/change_{self.moved}.py": f"CHANGE = {self.moved}\n"},
                            f"Another PR lands ({self.moved})"))
        return self.main_commits(commits)

    def origin_rev(self, ref):
        return self.git(self.origin, "rev-parse", ref)

    def origin_refs(self):
        return self.git(self.origin, "for-each-ref", "--format=%(refname) %(objectname)")

    def parents(self, sha):
        return self.git(self.origin, "rev-list", "--parents", "-n1", sha).split()[1:]

    def branch_exists(self):
        return subprocess.run([GIT, "-C", self.main, "rev-parse", "--verify", "--quiet", f"refs/heads/{BRANCH}"],
                              capture_output=True, env=self.env()).returncode == 0

    # ----------------------------------------------------------- the fakes
    def live_path(self):
        return os.path.join(self.tmp, "live.json")

    def env(self, stubs=True, **extra):
        env = super().env(stubs=stubs, **extra)
        env.update(PATH=LIVE["bin"] + os.pathsep + env["PATH"], HARNESS_GH=LIVE["gh"],
                   LIVEGH_SCENARIO=self.live_path(), SMOKE_LOG=os.path.join(self.tmp, "smoke-runs.log"))
        return env

    def live(self, checks=None, new_heads=(), lag=1, nested=(), die_after_merge=False, **view):
        """The live gh's scenario, its state, the nested results and the canary log reset: `checks` {sha: name}
        (the pre-merge head green by default), `new_heads` the names of each pushed head's checks view by view,
        `nested` the argvs run inside `gh pr merge 34`, and `view` PR 34's fields over land_view's."""
        fields = dict(pr_data(FIXTURE_A))
        fields.update(land_view())
        fields.update(view)
        for key in ("headRefOid", "statusCheckRollup", "mergeCommit", "state"):
            fields.pop(key, None)
        path = self.live_path()
        write(path, json.dumps({
            "origin": self.origin, "branch": BRANCH, "number": "34", "view": fields, "rollups": ROLLUPS,
            "checks": {self.head0: "green"} if checks is None else checks,
            "new_heads": [list(s) for s in new_heads], "moves": {}, "lag": lag, "squash": SQUASH,
            "nested": [list(a) for a in nested], "cwd": self.main, "die_after_merge": die_after_merge,
            "fakes": {"57": {"view": view_57(), "merge_commit": FIXTURE_B["sha"]}}}))
        for leftover in (path + ".state.json", path + ".nested.json", os.path.join(self.tmp, "smoke-runs.log")):
            if os.path.exists(leftover):
                os.unlink(leftover)

    def live_update(self, **changes):
        """The scenario changed in place, its state kept."""
        with open(self.live_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        data.update(changes)
        write(self.live_path(), json.dumps(data))

    def live_state(self):
        with open(self.live_path() + ".state.json", encoding="utf-8") as fh:
            return json.load(fh)

    def nested_results(self):
        with open(self.live_path() + ".nested.json", encoding="utf-8") as fh:
            return json.load(fh)

    def conversation(self, reviewed=None, extra=(), kind="task"):
        """fakegh's part of the land, its logs cleared: a clean harness review of the commit `reviewed` (the pre-merge
        head, self.head0, by default; "" for no review), the account, the repository, ticket #12 of type `kind` and
        the Resolution's reads; `extra` after."""
        reviews = [] if reviewed == "" else [clean_review(reviewed or self.head0)]
        issue = {"state": "OPEN", "labels": [{"name": kind}, {"name": "status:in-review"}], "comments": []}
        self.scenario(gate_calls(reviews) + [
            {"match": ["api", "user"], "contains": ["--jq"], "stdout": "rjeskuri\n"},
            {"match": ["api", "user"], "stdout_json": {"login": "rjeskuri", "type": "User"}},
            REPO_VIEW,
            {"match": ["issue", "view", "12", "--json", "state,labels,comments"], "stdout_json": issue},
            {"match": ["issue", "edit", "12"], "stdout": ""},
            *files_calls(34, FIXTURE_A["files"]),
            {"match": ["issue", "view", "12"],
             "stdout_json": dict(issue, number=12, title="Add the widget", body=TICKET_12_BODY,
                                 url="https://github.com/o/r/issues/12")},
            {"match": ["issue", "comment", "12"], "stdout": "https://github.com/o/r/issues/12#issuecomment-1\n"},
            {"contains": ["repos/o/r/issues/12/comments"], "stdout_json": []},
            *extra])

    def unrelated_calls(self):
        """fakegh's part of PR 57's land: level with main, a clean harness review of its head, ticket #13 and its
        Resolution."""
        issue = {"state": "OPEN", "labels": [{"name": "task"}, {"name": "status:in-review"}], "comments": []}
        return compare_calls(HEAD_57, 0) + gate_calls([clean_review(HEAD_57)], pull="repos/o/r/pulls/57") + [
            {"match": ["issue", "view", "13", "--json", "state,labels,comments"], "stdout_json": issue},
            {"match": ["issue", "edit", "13"], "stdout": ""},
            *files_calls(57, FIXTURE_B["files"]),
            {"match": ["issue", "view", "13"],
             "stdout_json": dict(issue, number=13, title="Add the gizmo", body=TICKET_12_BODY,
                                 url="https://github.com/o/r/issues/13")},
            {"match": ["issue", "comment", "13"], "stdout": "https://github.com/o/r/issues/13#issuecomment-1\n"},
            {"contains": ["repos/o/r/issues/13/comments"], "stdout_json": []}]

    def pr(self, *args, cwd=None, stubs=True, **env):
        if not self.ran_a_process:
            return self.process(*args, cwd=cwd, stubs=stubs, **env)
        return run_in_process(TOOL, args=args, cwd=cwd or self.main, env=self.env(stubs=stubs, **env))

    def process(self, *args, cwd=None, stubs=True, **env):
        self.ran_a_process = True
        return PrTest.pr(self, *args, cwd=cwd, stubs=stubs, **env)

    # ----------------------------------------------------------- what happened
    def merges(self, number="34"):
        return [a for a in self.gh_argv() if a[:3] == ["pr", "merge", number]]

    def squashes(self):
        return self.git(self.origin, "log", "--format=%s", "main").splitlines().count(SQUASH)

    def smoke_runs(self):
        path = os.path.join(self.tmp, "smoke-runs.log")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [line for line in fh.read().splitlines() if line]

    def board(self, verb, number=12):
        return [a for a in self.stub_calls("harness-board") if a[:2] == [verb, str(number)]]

    def landed_comments(self):
        return [a for a in self.board("comment") if "--body" in a and a[a.index("--body") + 1].startswith("Landed in")]

    def effects(self):
        """Every one-time effect of landing PR 34, counted in the fake external state."""
        return {"merge calls": len(self.merges()), "squash commits on main": self.squashes(),
                "canary runs": len(self.smoke_runs()), "ticket closes": len(self.board("close")),
                "Landed in comments": len(self.landed_comments()),
                "status label drops": sum(1 for a in self.gh_argv() if a[:3] == ["issue", "edit", "12"]
                                          and "--remove-label" in a),
                "dispatches": len(self.dispatches())}

    ONE_LAND = {"merge calls": 1, "squash commits on main": 1, "canary runs": 1, "ticket closes": 1,
                "Landed in comments": 1, "status label drops": 1, "dispatches": 1}

    # ----------------------------------------------------------- asserts
    def land_json(self, p, code, outcome):
        """The land's exit is `code` and its stdout one JSON document whose outcome is `outcome`; the document."""
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.returncode, code, f"stdout:\n{p.stdout}\nstderr:\n{p.stderr}")
        try:
            data = json.loads(p.stdout)
        except ValueError:
            self.fail(f"stdout is not one JSON document:\n{p.stdout}\nstderr:\n{p.stderr}")
        self.assertIsInstance(data, dict, p.stdout)
        self.assertEqual(data.get("outcome"), outcome, data)
        return data

    def assertNothingLanded(self, data, refs=None):
        """No merge (in the document and on GitHub), the worktree and branch kept, no ticket step, canary or
        dispatch; a reason given; with `refs`, every ref on origin as it was."""
        self.assertIs(data.get("merged"), False, data)
        self.assertTrue(isinstance(data.get("reason"), str) and data["reason"].strip(), data)
        self.assertEqual(self.merges(), [])
        self.assertTrue(os.path.isdir(self.wt), "the worktree should be kept")
        self.assertTrue(self.branch_exists())
        self.assertEqual((self.board("close"), self.smoke_runs(), self.dispatches()), ([], [], []))
        if refs is not None:
            self.assertEqual(self.origin_refs(), refs)

    def assertPostMerge(self, data, squash):
        self.assertIs(data.get("merged"), True, data)
        self.assertEqual(data.get("merge_commit"), squash, data)


class FinishLand(FinishTest):
    def test_land_keeps_the_local_tip_when_github_merges_a_different_head(self):
        """The PR head changes after the gate, and the squash leaves out the original tip."""
        replacement = self.git(self.main, "commit-tree", f"{self.head0}^{{tree}}", "-p", self.head0,
                               "-m", "Replace the PR head")
        self.git(self.main, "push", "-q", "origin", f"{replacement}:refs/pull/34/head")
        subject = "Save local work"
        write(os.path.join(self.wt, "extra.py"), "EXTRA = 1\n")
        self.git(self.wt, "add", "extra.py")
        self.git(self.wt, "commit", "-q", "-m", subject)
        tip = self.git(self.wt, "rev-parse", "HEAD")
        self.git(self.wt, "push", "-q", "origin", BRANCH)
        self.live(checks={tip: "green"}, nested=[
            [GIT, "-C", self.origin, "update-ref", f"refs/heads/{BRANCH}", replacement, tip]])
        self.conversation(reviewed=tip)

        p = self.pr("land", "34")

        self.assertEqual(self.squashes(), 1)
        self.assertEqual(self.live_state()["merged_head"], replacement)
        report = p.stdout + p.stderr
        self.assertNotEqual(p.returncode, 0, report)
        self.assertNotIn("Traceback", report)
        self.assertTrue(os.path.isdir(self.wt), report)
        self.assertTrue(self.branch_exists(), report)
        self.assertEqual(self.git(self.wt, "rev-parse", "HEAD"), tip)
        self.assertRegex(report, rf"{tip[:7]}|{subject}")

    def test_json_land_reports_actual_catchup_evidence(self):
        """Behind main by 1: the land merges main in and pushes it (M), GitHub shows the old green head one view
        longer, then M's own checks run (pending, then green). Exit 0 and a landed document whose head and
        catch-up head are M, whose reviewed head is the reviewed pre-merge head, whose merge commit is the squash on
        origin's main, cleanup done and canary healthy; the merge waited for a green view of M itself."""
        tip = self.advance_main(1)
        self.live(new_heads=[["pending", "green"]])
        self.conversation()
        p = self.pr(*LAND)
        data = self.land_json(p, 0, "landed")
        state = self.live_state()
        merge, squash = state["merged_head"], self.origin_rev("refs/heads/main")
        self.assertEqual(self.parents(merge), [self.head0, tip], "M is the merge of main the land pushed")
        self.assertEqual(state["merged"], squash)
        expected = {"pr": 34, "head": merge, "checks_state": "success", "reviewed_head": self.head0,
                    "catch_up_head": merge, "merged": True, "merge_commit": squash, "cleanup": "done",
                    "canary": "healthy"}
        self.assertEqual({k: data.get(k, "(absent)") for k in expected}, expected)
        before_merge = state["answered"][:state["answered_at_merge"]]
        self.assertIn([merge, "pending"], before_merge)
        self.assertEqual(before_merge[-1], [merge, "green"], "the stale green head cannot satisfy M")
        self.assertEqual(self.effects(), self.ONE_LAND)
        self.assertFalse(os.path.exists(self.wt), "the worktree should be removed")
        self.assertFalse(self.branch_exists())

    def test_json_land_distinguishes_handoffs(self):
        """Each realistic stop is its own outcome with land's exit and the evidence of its cause, and nothing merged:
        a draft (refused, 1), red checks at the head (ci-failure, 1, naming the failed checks), a head that is a
        plain commit after the reviewed one (uncovered-review, 1, both revisions), main changing the same files
        (conflict, 1, the files, nothing pushed), checks at the pushed merge still pending at --timeout (pending, 8,
        the pushed merge) and a manual-land PR (manual-land, 9), which the owner's plain land then lands."""
        for name, view, checks, code, outcome in (
                ("a draft", {"isDraft": True}, {self.head0: "green"}, 1, "refused"),
                ("red checks at the head", {}, {self.head0: "red"}, 1, "ci-failure")):
            with self.subTest(name):
                self.live(checks=checks, **view)
                self.conversation()
                refs = self.origin_refs()
                data = self.land_json(self.pr(*LAND), code, outcome)
                self.assertNothingLanded(data, refs)
                if outcome == "ci-failure":
                    self.assertEqual(data.get("head"), self.head0, data)
                    self.assertEqual(data.get("checks_state"), "failure", data)
                    self.assertEqual(set(data.get("failed") or ()), RED_NAMES, data)

        with self.subTest("a plain commit after the reviewed head"):
            write(os.path.join(self.wt, "widget.py"), "def frob():\n    return 3  # after the review\n")
            self.git(self.wt, "commit", "-q", "-am", "Change after the review")
            self.git(self.wt, "push", "-q", "origin", BRANCH)
            later = self.git(self.wt, "rev-parse", "HEAD")
            self.live(checks={self.head0: "green", later: "green"})
            self.conversation()
            refs = self.origin_refs()
            data = self.land_json(self.pr(*LAND), 1, "uncovered-review")
            self.assertNothingLanded(data, refs)
            self.assertEqual((data.get("head"), data.get("reviewed_head")), (later, self.head0), data)

        with self.subTest("main changes the files the branch changes"):
            self.new_repos()
            self.main_commits([({"widget.py": "def frob():\n    return 7\n",
                                 "tests/test_widget.py": "def test_frob():\n    assert 7\n",
                                 "elsewhere/clean.py": "CLEAN = 1\n"}, "Main changes the widget too")])
            self.live()
            self.conversation()
            refs, head = self.origin_refs(), self.git(self.wt, "rev-parse", "HEAD")
            data = self.land_json(self.pr(*LAND), 1, "conflict")
            self.assertNothingLanded(data, refs)
            self.assertEqual(set(data.get("conflicts") or ()), {"widget.py", "tests/test_widget.py"}, data)
            self.assertEqual(self.git(self.wt, "rev-parse", "HEAD"), head)

        with self.subTest("checks at the pushed merge still pending at --timeout"):
            self.new_repos()
            tip = self.advance_main(1)
            self.live(new_heads=[["pending"]])
            self.conversation()
            data = self.land_json(self.pr(*LAND, "--timeout", "1", HARNESS_POLL_SECONDS="0"), 8, "pending")
            self.assertNothingLanded(data)
            merge = self.origin_rev(f"refs/heads/{BRANCH}")
            self.assertEqual(self.parents(merge), [self.head0, tip])
            self.assertEqual(data.get("catch_up_head"), merge, data)

        with self.subTest("a manual-land PR, then the owner's plain land"):
            self.new_repos()
            self.live(labels=[{"name": "manual-land"}])
            self.conversation()
            refs = self.origin_refs()
            data = self.land_json(self.pr(*LAND), 9, "manual-land")
            self.assertNothingLanded(data, refs)
            p = self.pr("land", "34", "--catch-up")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(len(self.merges()), 1)
            self.assertFalse(os.path.exists(self.wt), "the owner's land removes the worktree")

    def test_json_land_tells_a_job_that_never_started_from_a_failure(self):
        """#844: the head's only failed check is a job GitHub never started, at the PR's own head or at the merge of
        main the land just pushed: not-started, exit 1, the reason naming the job, the head still red and nothing
        merged. With checks that really failed beside it: ci-failure, as before."""
        for name, checks, outcome in (("at the head", "unstarted", "not-started"),
                                      ("beside a real failure", "unstarted_red", "ci-failure")):
            with self.subTest(name):
                self.live(checks={self.head0: checks})
                self.conversation(extra=job_calls(9001))
                refs = self.origin_refs()
                data = self.land_json(self.pr(*LAND), 1, outcome)
                self.assertNothingLanded(data, refs)
                self.assertEqual((data.get("head"), data.get("checks_state")), (self.head0, "failure"), data)
                self.assertIn("browser-tests", data["reason"])

        with self.subTest("at the pushed merge"):
            tip = self.advance_main(1)
            self.live(new_heads=[["pending", "unstarted"]])
            self.conversation(extra=job_calls(9001))
            data = self.land_json(self.pr(*LAND), 1, "not-started")
            self.assertNothingLanded(data)
            merge = self.origin_rev(f"refs/heads/{BRANCH}")
            self.assertEqual(self.parents(merge), [self.head0, tip], "the catch-up pushed M")
            self.assertEqual((data.get("head"), data.get("catch_up_head"), data.get("checks_state")),
                             (merge, merge, "failure"), data)
            self.assertIn("browser-tests", data["reason"])

    def test_completed_receipt_does_not_replay_landing_effects(self):
        """The land of a small chore with no harness review (#843) and green checks: landed, its evidence saying so
        (reviewed head null, checks success). Main moves; the same JSON land again returns the same landed evidence.
        With the receipt unreadable, naming another merge commit, or gone, it is a post-merge handoff (exit 1) instead;
        put back, landed again. Through all six calls: one merge, one squash on main, one canary run, one ticket close,
        one `Landed in`, one label drop, one dispatch, and no ref on origin changed by any repeat."""
        self.live(checks={self.head0: "green"})
        self.conversation(reviewed="", kind="chore")
        first = self.land_json(self.pr(*LAND), 0, "landed")
        squash = self.origin_rev("refs/heads/main")
        expected = {"pr": 34, "head": self.head0, "checks_state": "success", "reviewed_head": None,
                    "catch_up_head": None, "merged": True, "merge_commit": squash, "cleanup": "done",
                    "canary": "healthy"}
        self.assertEqual({k: first.get(k, "(absent)") for k in expected}, expected)
        receipt = self.state_path("lands", "34.json")
        self.assertTrue(os.path.isfile(receipt), "the land keeps its receipt in the repository's state area")
        with open(receipt, encoding="utf-8") as fh:
            kept = fh.read()
        self.assertIn(squash, kept)
        self.advance_main(1)
        refs = self.origin_refs()
        again = self.land_json(self.pr(*LAND), 0, "landed")
        self.assertEqual({k: again.get(k, "(absent)") for k in EVIDENCE}, {k: first.get(k) for k in EVIDENCE})
        for name, tamper in (("an unreadable receipt", lambda: write(receipt, '{"pr": 34, "outcome": "lan')),
                             ("a receipt naming another merge commit", lambda: write(receipt,
                                                                                     kept.replace(squash, "e" * 40))),
                             ("no receipt", lambda: os.unlink(receipt))):
            with self.subTest(name):
                tamper()
                data = self.land_json(self.pr(*LAND), 1, "post-merge")
                self.assertPostMerge(data, squash)
            write(receipt, kept)
        self.land_json(self.pr(*LAND), 0, "landed")
        self.assertEqual(self.effects(), self.ONE_LAND)
        self.assertEqual(self.origin_refs(), refs)

    def test_interrupted_land_reconciles_without_replaying_uncertain_effects(self):
        """A land killed right after GitHub merged, a land stopped at a dirty worktree, and a land killed while its
        canary runs: on retry each is a post-merge handoff (exit 1, merged, GitHub's merge commit) that changes
        nothing (no second merge; no cleanup, ticket step, canary or dispatch beyond the first run's), the first
        with cleanup unknown, the last with canary unknown; the dirty one's owner then drops the edit and the plain
        land finishes the cleanup. A land of PR 34 started while another is merging it is refused at once, and a
        land of PR 57 then lands."""
        with self.subTest("killed right after GitHub merged"):
            self.live(die_after_merge=True)
            self.conversation()
            p = self.process(*LAND)
            self.assertEqual(p.returncode, -signal.SIGKILL, p.stdout + p.stderr)
            squash = self.live_state()["merged"]
            self.live_update(die_after_merge=False)
            data = self.land_json(self.pr(*LAND), 1, "post-merge")
            self.assertPostMerge(data, squash)
            self.assertEqual(data.get("cleanup"), "unknown", data)
            self.assertEqual(len(self.merges()), 1)
            self.assertTrue(os.path.isdir(self.wt) and self.branch_exists(), "nothing cleaned up on the retry")
            self.assertEqual((self.board("close"), self.smoke_runs(), self.dispatches()), ([], [], []))

        with self.subTest("a dirty worktree stops the cleanup"):
            self.new_repos()
            widget = os.path.join(self.wt, "widget.py")
            write(widget, "def frob():\n    return 5  # not committed\n")
            self.live()
            self.conversation()
            first = self.land_json(self.pr(*LAND), 1, "post-merge")
            squash = self.origin_rev("refs/heads/main")
            self.assertPostMerge(first, squash)
            self.assertNotEqual(first.get("cleanup"), "done", first)
            again = self.land_json(self.pr(*LAND), 1, "post-merge")
            self.assertPostMerge(again, squash)
            self.assertEqual(len(self.merges()), 1)
            with open(widget, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "def frob():\n    return 5  # not committed\n")
            self.assertEqual((self.board("close"), self.smoke_runs(), self.dispatches()), ([], [], []))
            self.git(self.wt, "checkout", "--", "widget.py")
            p = self.pr("land", "34")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(self.effects(), self.ONE_LAND)
            self.assertFalse(os.path.exists(self.wt), "the plain land finishes the cleanup")

        with self.subTest("killed while the canary runs"):
            self.new_repos()
            self.live()
            self.conversation()
            p = self.process(*LAND, SMOKE_KILL="1")
            self.assertEqual(p.returncode, -signal.SIGKILL, p.stdout + p.stderr)
            squash = self.origin_rev("refs/heads/main")
            after_kill = self.effects()
            self.assertEqual((after_kill["canary runs"], after_kill["dispatches"]), (1, 0))
            data = self.land_json(self.pr(*LAND), 1, "post-merge")
            self.assertPostMerge(data, squash)
            self.assertEqual(data.get("canary"), "unknown", data)
            self.assertEqual(self.effects(), after_kill)

        with self.subTest("a land of the same PR and one of PR 57 while PR 34 merges"):
            self.new_repos()
            self.live(nested=[[sys.executable, TOOL, *LAND],
                              [sys.executable, TOOL, "land", "57", "--catch-up", "--loop", "--json"]])
            self.conversation(extra=self.unrelated_calls())
            data = self.land_json(self.pr(*LAND), 0, "landed")
            self.assertEqual(data.get("merge_commit"), self.origin_rev("refs/heads/main"), data)
            same, other = self.nested_results()
            self.assertEqual(same["exit"], 1, same)
            self.assertEqual(json.loads(same["stdout"]).get("outcome"), "refused", same)
            self.assertEqual(other["exit"], 0, other)
            landed_57 = json.loads(other["stdout"])
            self.assertEqual((landed_57.get("outcome"), landed_57.get("merge_commit")),
                             ("landed", FIXTURE_B["sha"]), other)
            self.assertEqual((len(self.merges("34")), len(self.merges("57"))), (1, 1))
            self.assertEqual((len(self.board("close", 12)), len(self.board("close", 13))), (1, 1))
            self.assertFalse(os.path.exists(self.wt), "PR 34's own land cleans up once")

    def test_legacy_checks_and_land_keep_their_contracts(self):
        """Unpinned checks keep their JSON (the same keys, no revision fields) and exits: green 0, pending 8, red 1,
        none registered 0. The plain land stops after the merge at a dirty worktree (exit 1) and, the edit dropped,
        resumes without a second merge; the owner's plain land (no --loop) lands a manual-land PR."""
        for name, checks, flags, code, state in (("green", "green", (), 0, "success"),
                                                 ("pending", "pending", (), 8, "pending"),
                                                 ("red", "red", ("--wait",), 1, "failure"),
                                                 ("none registered", "none", ("--wait",), 0, "none")):
            with self.subTest(f"checks: {name}"):
                self.live(checks={self.head0: checks})
                self.scenario([])
                p = self.pr("checks", "34", *flags, "--json")
                self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                data = json.loads(p.stdout)
                self.assertEqual((set(data), data["state"]), (LEGACY_CHECKS_KEYS, state))

        with self.subTest("the plain land's cleanup resume"):
            widget = os.path.join(self.wt, "widget.py")
            write(widget, "def frob():\n    return 5  # not committed\n")
            self.live()
            self.conversation()
            p = self.pr("land", "34", "--catch-up", "--loop")
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertEqual(len(self.merges()), 1)
            self.assertTrue(os.path.isdir(self.wt))
            self.assertEqual(self.board("close"), [])
            self.git(self.wt, "checkout", "--", "widget.py")
            p = self.pr("land", "34", "--loop")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            self.assertEqual(self.effects(), self.ONE_LAND)
            self.assertFalse(os.path.exists(self.wt))
            self.assertFalse(self.branch_exists())

        with self.subTest("the owner's land of a manual-land PR"):
            self.new_repos()
            self.live(labels=[{"name": "manual-land"}])
            self.conversation()
            p = self.pr("land", "34", "--catch-up")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(self.effects(), self.ONE_LAND)


# =========================================================================== pinned checks
H = hashlib.sha1(b"the head the checks are pinned to").hexdigest()
H_OTHER = hashlib.sha1(b"another head the checks are pinned to").hexdigest()
J = hashlib.sha1(b"the head pushed after H").hexdigest()
RUN_1, RUN_2 = "https://github.com/o/r/actions/runs/701/job/11", "https://github.com/o/r/actions/runs/701/job/12"
GREEN_RUNS = [check_run("build", url=RUN_1), check_run("lint", conclusion="SKIPPED", url=RUN_2),
              status_context("deploy/preview", "SUCCESS")]


class PinnedChecks(RowsInProcess, PrTest):
    """fakegh alone: `gh pr view 34 --json ...`, whatever the fields, answers one scripted view per call, its head
    and its checks together, the last repeating."""

    def views(self, *pairs):
        self.scenario([{"match": ["pr", "view", "34", "--json"],
                        "responses": [{"stdout_json": {"headRefOid": h, "statusCheckRollup": r}} for h, r in pairs]}])

    def polls(self):
        return sum(1 for a in self.gh_argv() if a[:2] == ["pr", "view"])

    def checks_json(self, p):
        self.assertNotIn("Traceback", p.stderr)
        try:
            data = json.loads(p.stdout)
        except ValueError:
            self.fail(f"exit {p.returncode}; stdout is not one JSON document:\n{p.stdout}\nstderr:\n{p.stderr}")
        self.assertIsInstance(data, dict, p.stdout)
        return data

    def test_pinned_checks_report_the_observed_revision(self):
        """--head H: checks of H itself, read with the head in one view. Pending then green with --wait polls until
        green, exit 0, success at H with each check and its run; green at the head asked for (another one) is
        success there; pending without --wait exit 8; red exit 1 naming the failed checks; none registered, after
        the waiter's polls, exit 0 with outcome none, never success."""
        rows = [("pending, then green", H, [(H, PENDING), (H, PENDING), (H, GREEN_RUNS)], ("--wait",), 0, "success", 3),
                ("green at another head asked for", H_OTHER, [(H_OTHER, GREEN_RUNS)], (), 0, "success", 1),
                ("pending, no --wait", H, [(H, PENDING)], (), 8, "pending", 1),
                ("red", H, [(H, RED)], ("--wait",), 1, "failure", 1),
                ("none registered", H, [(H, [])], ("--wait",), 0, "none", 6)]
        for name, asked, pairs, flags, code, outcome, polls in rows:
            with self.subTest(name):
                self.views(*pairs)
                p = self.pr("checks", "34", "--head", asked, *flags, "--json")
                self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                data = self.checks_json(p)
                self.assertEqual({k: data.get(k) for k in ("outcome", "requested_head", "head")},
                                 {"outcome": outcome, "requested_head": asked, "head": asked})
                self.assertEqual(self.polls(), polls)
                if outcome == "success":
                    self.assertEqual(data["state"], "success")
                    self.assertEqual([(e["name"], e["url"]) for e in data["checks"]],
                                     [("build", RUN_1), ("lint", RUN_2), ("deploy/preview", "https://ci.example/1")])
                if outcome == "failure":
                    self.assertEqual(set(data["failed"]), RED_NAMES)

    def test_changed_head_is_not_a_completed_check_of_the_requested_head(self):
        """--head H while the PR's head moves to J: whether J's checks are green or red, the result is head-changed
        at J (exit nonzero), never a success or a failure of H; so is a PR already at J without --wait, and the
        plain-text run exits nonzero too."""
        rows = [("moves to J, green there", [(H, PENDING), (J, GREEN)], ("--wait", "--timeout", "5"), True),
                ("moves to J, red there", [(H, PENDING), (J, RED)], ("--wait", "--timeout", "5"), True),
                ("already at J, no --wait", [(J, GREEN)], (), True),
                ("moves to J, plain text", [(H, PENDING), (J, GREEN)], ("--wait", "--timeout", "5"), False)]
        for name, pairs, flags, as_json in rows:
            with self.subTest(name):
                self.views(*pairs)
                p = self.pr("checks", "34", "--head", H, *flags, *(("--json",) if as_json else ()))
                self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertNotIn("Traceback", p.stderr)
                if not as_json:
                    self.assertNotIn("checks green", p.stdout)
                    continue
                data = self.checks_json(p)
                self.assertEqual({k: data.get(k) for k in ("outcome", "requested_head", "head")},
                                 {"outcome": "head-changed", "requested_head": H, "head": J})


if __name__ == "__main__":
    unittest.main()
