#!/usr/bin/env python3
"""The loop smoke run, against the permanent sandbox repository `harness-sandbox`: `run` drives one ticket through
a headless `/harness:work`, and `check` and `reset` are its deterministic half.

Usage:
    python3 scripts/loop_smoke.py run --sandbox PATH [--driver claude|codex] [--builder claude|codex|gemini]
        [--review-driver claude|codex|gemini|auto] [--manual-land] [--plugin DIR] [--timeout MINUTES]
    python3 scripts/loop_smoke.py check --sandbox PATH --ticket N [--expect landed|ready]
        [--builder B --reviewer R] [--json]
    python3 scripts/loop_smoke.py reset --sandbox PATH [--json]

Guard, every command: PATH must be a git clone whose `origin` URL's last path part, without `.git`, is
`harness-sandbox`. Anything else prints one line and exits 2, calling no gh and changing nothing.
gh is HARNESS_GH, else `gh`, run with PATH as its working directory, with `-R OWNER/REPO` when origin is a
github.com URL (gh then works on the repository the guard checked; a local origin gets no -R).

Lease: run (from start to exit) and reset hold one machine-wide lease, an flock on
~/.claude/harness/loop-smoke.lock that the OS frees however the process ends; check takes none. While another
process holds it, run and reset print one line and exit 2, calling no gh and changing nothing.

check: three assertions, one stdout line each, starting `ok ` or `FAIL `: issue N is CLOSED; a pull request
whose head branch starts `t/N-` is MERGED; no worktree of `t/N-*` remains (none registered in
`git worktree list`, no folder PATH/.claude/worktrees/t-N-*). Exit 0 when all three hold, else 1.
--json prints {"ticket": N, "ok": bool, "checks": [{"name", "ok", "detail"}]} instead. --builder and
--reviewer add a last check, `providers`, on the stages ticket N recorded in the sandbox's ticket cache
(~/.claude/harness/repos/<repo key of its main checkout>/tickets/N.json): a passing tests and code attempt, at least
one review attempt, every review attempt's `provider` the reviewer and every other one's the builder.

reset: `git switch main`; then for each OPEN issue whose title starts `Loop smoke`, remove its local worktrees
(--force), close its open pull requests from `t/<n>-*` (deleting their branches), delete its local branches
and close the issue with the comment `Closed by loop smoke reset`; then `git pull --ff-only`. One line per
action; exit 0, or 1 when any action failed (the remaining actions still run). It never pushes and never
touches an issue whose title does not start `Loop smoke`. --json prints {"ok": bool, "actions": [...]}.

run, first, with the lease taken and before reset: `DIR/bin/harness-work driver --stage code --json` with
HARNESS_DRIVER the --driver host and HARNESS_BUILD_DRIVER / HARNESS_REVIEW_DRIVER exactly from --builder and
--review-driver (one without its flag is removed from the environment), plus `provider-status B --purpose writer
--json` for a builder other than the host. The route must be satisfied and resolve the requested host, builder
(default the host) and reviewer (default the builder; `auto` any other family); anything else, and a Codex host with
a Claude builder (no launch path), prints one line and exits 2 with nothing reset, created or launched. The session
or dispatch gets the same environment, with HARNESS_SESSION_PROJECT and CLAUDE_PROJECT_DIR the sandbox, so the
sandbox session's SessionStart hook keeps the selections, and run's check always adds providers for the resolved
builder and reviewer.

run: (a) reset, its lines printed (a failed reset stops here, exit 1); (b) `DIR/bin/harness-board task create
--repo PATH --title "Loop smoke <UTC stamp>" --body-file - --size S --risk low` (status:ready), the body asking that
`stamp()` in src/harness_sandbox/stamp.py return the stamp; (c) `claude -p "/harness:work N" --permission-mode auto
--output-format json` (HARNESS_CLAUDE, else claude), plus with --plugin `--plugin-dir DIR --settings
'{"enabledPlugins": {"harness@ryan": false}}'`, in PATH, standard input closed, in a session of its own, with DIR/bin
first on PATH (DIR defaults to this checkout's plugins/harness) and its output in ~/.claude/harness/smoke/<stamp>.log;
(d) wait up to --timeout minutes (decimals allowed, default 45), then kill the session's process group; (e) check N,
its lines printed, then the log path and the elapsed time. Exit: check's. A failed ticket create, a failed launch
or a timeout prints one `FAIL ...` line naming it and exits 1 (a timeout runs no check). It never pushes and never
registers the sandbox in projects.json; it runs on the claude login (no apiKeyHelper), the subscription.

With --driver codex, run checks driver selection, creates the ticket and dispatches only that ticket. An empty
launch list with a `not ready,` skip reason for the ticket allows retries every 3 seconds for up to 60 seconds
within the smoke timeout. If dispatch skips the ticket through its final attempt, the FAIL line includes its
reason. After launch, run polls the record through harness-work runs --sweep --json. A timeout stops the sandbox
run's process group. --manual-land, under either host, labels the ticket manual-land and checks with --expect
ready: an open issue in review with a ready PR and no merged PR or blocked label. No path of run merges.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""
from __future__ import annotations

import argparse
import fcntl
import glob
import json
import math
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone

SANDBOX = "harness-sandbox"
TITLE = "Loop smoke"
COMMENT = "Closed by loop smoke reset"
TIMEOUT = 120
REFUSED = 2
DEFAULT_PLUGIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "plugins", "harness")
DISABLE_INSTALLED = json.dumps({"enabledPlugins": {"harness@ryan": False}})
KILL_GRACE = 10
FAMILIES = ("claude", "codex", "gemini")
ROLE_SELECTIONS = ("HARNESS_BUILD_DRIVER", "HARNESS_REVIEW_DRIVER")
LEASE = os.path.join(".claude", "harness", "loop-smoke.lock")

sys.path.insert(0, os.path.join(DEFAULT_PLUGIN, "lib"))
from harness_lib.paths import repo_key  # noqa: E402
from harness_lib.repo import main_checkout  # noqa: E402


class Refused(Exception):
    pass


def run(argv: list[str], cwd: str) -> tuple[int, str, str]:
    try:
        p = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
    return p.returncode, p.stdout, p.stderr


def git(path: str, *args: str) -> tuple[int, str, str]:
    return run(["git", *args], path)


def gh(path: str, *args: str, repo: str | None = None) -> tuple[int, str, str]:
    pin = ["-R", repo] if repo else []
    return run([os.environ.get("HARNESS_GH", "gh"), *args, *pin], path)


def gh_json(path: str, *args: str, repo: str | None = None):
    code, out, err = gh(path, *args, repo=repo)
    if code != 0:
        raise RuntimeError(one_line(err or out) or f"gh exited {code}")
    try:
        return json.loads(out)
    except ValueError as exc:
        raise RuntimeError(f"gh printed no JSON: {exc}") from None


def one_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def github_repo(url: str) -> str | None:
    """OWNER/REPO of a github.com remote URL (https, ssh or scp form), else None."""
    parts = url.rstrip("/").replace(":", "/").split("/")
    if len(parts) < 3 or not any(p == "github.com" or p.endswith("@github.com") for p in parts[:-2]):
        return None
    name = parts[-1][: -len(".git")] if parts[-1].endswith(".git") else parts[-1]
    return f"{parts[-2]}/{name}" if parts[-2] and name else None


def guard(path: str) -> tuple[str, str | None]:
    """The sandbox clone's absolute path and its github.com OWNER/REPO (None for another origin), or Refused."""
    if not os.path.isdir(path):
        raise Refused(f"{path} is not a folder")
    path = os.path.abspath(path)
    code, out, err = git(path, "remote", "get-url", "origin")
    url = out.strip()
    if code != 0 or not url:
        raise Refused(f"{path} is not a git clone with an origin: {one_line(err) or 'no origin'}")
    last = url.rstrip("/").replace(":", "/").rsplit("/", 1)[-1]
    if last.endswith(".git"):
        last = last[: -len(".git")]
    if last != SANDBOX:
        raise Refused(f"refused: origin of {path} is {url}, not {SANDBOX}")
    return path, github_repo(url)


def worktrees(path: str) -> list[tuple[str, str]]:
    """(folder, branch) for every worktree with a branch checked out."""
    code, out, err = git(path, "worktree", "list", "--porcelain")
    if code != 0:
        raise RuntimeError(one_line(err) or "git worktree list failed")
    found, folder = [], ""
    for line in out.splitlines():
        if line.startswith("worktree "):
            folder = line[len("worktree "):]
        elif line.startswith("branch refs/heads/"):
            found.append((folder, line[len("branch refs/heads/"):]))
    return found


# ---------------------------------------------------------------------------------------------- check

def check_issue(path: str, n: int, repo: str | None, ready: bool = False) -> tuple[bool, str]:
    try:
        fields = "state,labels" if ready else "state"
        issue = gh_json(path, "issue", "view", str(n), "--json", fields, repo=repo)
        state = str(issue.get("state", ""))
        if ready:
            labels = {label.get("name") for label in issue.get("labels", []) if isinstance(label, dict)}
            ok = state == "OPEN" and "status:in-review" in labels and "status:blocked" not in labels
            statuses = sorted(label for label in labels if isinstance(label, str) and label.startswith("status:"))
            return ok, f"issue #{n} is {state} with {', '.join(statuses) or 'no status label'}"
    except (RuntimeError, AttributeError, TypeError) as exc:
        return False, f"issue #{n}: {exc}"
    return state == "CLOSED", f"issue #{n} is {state or 'of no state'}"


def check_pr(path: str, n: int, repo: str | None, ready: bool = False) -> tuple[bool, str]:
    try:
        fields = "number,state,headRefName" + (",isDraft" if ready else "")
        limit = 100
        while True:
            prs = gh_json(path, "pr", "list", "--state", "all", "--json", fields, "--limit", str(limit), repo=repo)
            if not ready or len(prs) < limit:
                break
            # A ready result also rules out an earlier merge from this ticket.
            limit *= 2
        ours = [pr for pr in prs if str(pr.get("headRefName", "")).startswith(f"t/{n}-")]
    except (RuntimeError, AttributeError, TypeError) as exc:
        return False, f"pull requests: {exc}"
    merged = [pr for pr in ours if pr.get("state") == "MERGED"]
    if merged:
        return not ready, f"PR #{merged[0]['number']} from {merged[0]['headRefName']} is MERGED"
    if not ours:
        return False, f"no pull request from t/{n}-*"
    if ready:
        for pr in ours:
            if pr.get("state") == "OPEN" and pr.get("isDraft") is False:
                return True, f"PR #{pr['number']} from {pr['headRefName']} is ready for review"
        return False, f"no open, non-draft pull request from t/{n}-*"
    seen = ", ".join(f"#{pr.get('number')} {pr.get('state')}" for pr in ours)
    return False, f"no merged pull request from t/{n}-* ({seen})"


def check_worktree(path: str, n: int, repo: str | None) -> tuple[bool, str]:
    try:
        trees = [(folder, branch) for folder, branch in worktrees(path) if branch.startswith(f"t/{n}-")]
    except RuntimeError as exc:
        return False, f"worktrees: {exc}"
    registered = {os.path.realpath(folder) for folder, _ in trees}
    left = [f"{folder} ({branch})" for folder, branch in trees]
    left += [folder for folder in sorted(glob.glob(os.path.join(path, ".claude", "worktrees", f"t-{n}-*")))
             if os.path.realpath(folder) not in registered]
    if left:
        return False, f"worktree of t/{n}-* left: {', '.join(left)}"
    return True, f"no worktree of t/{n}-* left"


def check_providers(path: str, n: int, builder: str, reviewer: str) -> tuple[bool, str]:
    """The providers ticket N's stages recorded in the sandbox's ticket cache, under the plugin's repo key of its main
    checkout: ok only with a passing tests and code attempt and a review attempt among them, every review attempt's
    provider `reviewer` and every other one's `builder`. The selection alone never passes it."""
    main = main_checkout(path)
    if main is None:
        return False, f"providers of #{n}: no main checkout of {path}"
    cache = os.path.join(os.path.expanduser("~"), ".claude", "harness", "repos", repo_key(main), "tickets", f"{n}.json")
    try:
        with open(cache, encoding="utf-8") as fh:
            attempts = json.load(fh)["attempts"]
        if not isinstance(attempts, list):
            raise TypeError("its attempts are not a list")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return False, f"no recorded stages of #{n} in {cache}: {exc}"
    problems, ran, passed, reviewed = [], [], set(), False
    for entry in attempts:
        if not isinstance(entry, dict):
            problems.append(f"an unreadable attempt {entry!r}")
            continue
        stage, provider, result = entry.get("stage"), entry.get("provider"), entry.get("result")
        want = reviewer if stage == "review" else builder
        ran.append(f"{stage} {result} on {provider}")
        if provider != want:
            problems.append(f"{stage} ran on {provider or 'no recorded provider'}, not {want}")
        if result == "pass":
            passed.add(stage)
        reviewed = reviewed or stage == "review"
    problems += [f"no passing {stage} attempt" for stage in ("tests", "code") if stage not in passed]
    if not reviewed:
        problems.append("no review attempt")
    route = f"builder {builder} and reviewer {reviewer}"
    if problems:
        return False, f"#{n}'s recorded stages miss the {route}: {'; '.join(problems)}"
    return True, f"#{n}'s recorded stages ran on the {route}: {', '.join(ran)}"


def check(path: str, repo: str | None, n: int, as_json: bool, expect: str = "landed",
          roles: tuple[str, str] | None = None) -> int:
    """issue, pr and (for landed) worktree; with roles (builder, reviewer), providers last."""
    ready = expect == "ready"
    results = [("issue", check_issue(path, n, repo, ready)), ("pr", check_pr(path, n, repo, ready))]
    if not ready:
        results.append(("worktree", check_worktree(path, n, repo)))
    if roles is not None:
        results.append(("providers", check_providers(path, n, *roles)))
    checks = [{"name": name, "ok": ok, "detail": detail} for name, (ok, detail) in results]
    all_ok = all(c["ok"] for c in checks)
    if as_json:
        print(json.dumps({"ticket": n, "ok": all_ok, "checks": checks}))
    else:
        for c in checks:
            print(f"{'ok' if c['ok'] else 'FAIL'} {c['detail']}")
    return 0 if all_ok else 1


# ---------------------------------------------------------------------------------------------- reset

class Actions:
    def __init__(self, as_json: bool):
        self.as_json = as_json
        self.done: list[dict] = []

    def record(self, action: str, ok: bool, detail: str) -> bool:
        self.done.append({"action": action, "ok": ok, "detail": detail})
        if not self.as_json:
            print(f"{'ok' if ok else 'FAIL'} {detail}", flush=True)
        return ok

    def command(self, action: str, result: tuple[int, str, str], detail: str) -> bool:
        code, out, err = result
        if code == 0:
            return self.record(action, True, detail)
        return self.record(action, False, f"{detail}: {one_line(err or out) or f'exit {code}'}")

    @property
    def ok(self) -> bool:
        return all(a["ok"] for a in self.done)


def reset(path: str, repo: str | None, as_json: bool) -> int:
    acts = Actions(as_json)
    # first, so the clone itself has no t/<n>-* branch checked out when those branches are deleted
    on_main = acts.command("switch main", git(path, "switch", "main"), "switched to main")
    issues, prs = [], []
    try:
        found = gh_json(path, "issue", "list", "--state", "open", "--search", f"{TITLE} in:title",
                        "--json", "number,title", "--limit", "100", repo=repo)
        issues = [i for i in found if str(i.get("title", "")).startswith(TITLE)]
        acts.record("list issues", True, f"{len(issues)} open {TITLE} issue(s)"
                    + (": " + ", ".join(f"#{i['number']}" for i in issues) if issues else ""))
    except (RuntimeError, AttributeError, TypeError) as exc:
        acts.record("list issues", False, f"list open {TITLE} issues: {exc}")
    if issues:
        try:
            prs = gh_json(path, "pr", "list", "--state", "open", "--json", "number,state,headRefName",
                          "--limit", "100", repo=repo)
            prs = [pr for pr in prs if pr.get("state", "OPEN") == "OPEN"]
        except (RuntimeError, AttributeError, TypeError) as exc:
            acts.record("list prs", False, f"list open pull requests: {exc}")
            prs = []

    for issue in issues:
        n = issue["number"]
        prefix = f"t/{n}-"
        try:
            trees = [(folder, branch) for folder, branch in worktrees(path) if branch.startswith(prefix)]
        except RuntimeError as exc:
            acts.record("remove worktree", False, f"list worktrees of {prefix}*: {exc}")
            trees = []
        for folder, branch in trees:
            if os.path.realpath(folder) == os.path.realpath(path):
                continue  # the clone itself is still on that branch: `git switch main` above failed
            acts.command("remove worktree", git(path, "worktree", "remove", "--force", folder),
                         f"removed worktree {folder} ({branch})")
        # after the worktrees are gone: without -R, gh also deletes the local branch, which git refuses while a
        # worktree has it checked out, and gh then stops before deleting the remote branch
        for pr in prs:
            head = str(pr.get("headRefName", ""))
            if head.startswith(prefix):
                p = str(pr["number"])
                acts.command("close pr", gh(path, "pr", "close", p, "--delete-branch", repo=repo),
                             f"closed PR #{p} ({head}) and deleted its branch")
        code, out, err = git(path, "for-each-ref", "--format=%(refname:short)", "refs/heads/")
        if code != 0:
            acts.record("delete branch", False, f"list local branches of {prefix}*: {one_line(err)}")
        for branch in out.split() if code == 0 else []:
            if branch.startswith(prefix):
                acts.command("delete branch", git(path, "branch", "-D", branch), f"deleted local branch {branch}")
        acts.command("close issue", gh(path, "issue", "close", str(n), "--comment", COMMENT, repo=repo),
                     f"closed issue #{n} ({issue.get('title', '')})")

    if on_main:
        acts.command("pull", git(path, "pull", "--ff-only"), "fast-forwarded main")
    else:
        acts.record("pull", False, "did not pull: not on main")
    if as_json:
        print(json.dumps({"ok": acts.ok, "actions": acts.done}))
    return 0 if acts.ok else 1


# ---------------------------------------------------------------------------------------------- run

def ticket_body(stamp: str) -> str:
    return f"""## Request
Loop smoke run {stamp}: make `stamp()` in `src/harness_sandbox/stamp.py` return exactly the string `{stamp}`.

## Outline
1. Change `stamp()` in `src/harness_sandbox/stamp.py` to return `"{stamp}"`.
2. Pin that value in `tests/test_stamp.py`.

## Definition of done
- [ ] `stamp()` returns exactly `"{stamp}"`.
- [ ] `tests/test_stamp.py` asserts that value.

## Tests that must pass
- `tests/test_stamp.py`: `stamp()` returns exactly `"{stamp}"`.
The existing suite (`scripts/verify.sh`) stays green.

## Context
- `src/harness_sandbox/stamp.py`: the one function this ticket changes.
- A loop smoke ticket, created by Harness's `scripts/loop_smoke.py run`; `reset` closes it if it is left open.
- Must not change: anything else.
"""


def session_env(plugin: str) -> dict:
    """This process's environment with the plugin's bin/ first on PATH."""
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join(p for p in (os.path.join(plugin, "bin"), env.get("PATH", "")) if p)
    return env


def smoke_env(plugin: str, path: str, host: str, builder: str | None, review: str | None) -> dict:
    """session_env with the route run's flags select: HARNESS_DRIVER the host, the role selections exactly the flags
    given (a caller's own without its flag removed), and the sandbox as the session's project, so the sandbox
    session's SessionStart hook (session_brief's drop_strays) sees no other project's session and keeps them. The
    plugin query, the Claude session and every Codex harness-work call get this one environment."""
    env = session_env(plugin)
    for key in ROLE_SELECTIONS:
        env.pop(key, None)
    env.update(HARNESS_DRIVER=host, HARNESS_SESSION_PROJECT=path, CLAUDE_PROJECT_DIR=path)
    for key, value in zip(ROLE_SELECTIONS, (builder, review)):
        if value:
            env[key] = value
    return env


@contextmanager
def sandbox_lease():
    """The machine-wide sandbox lease: an exclusive flock on ~/.claude/harness/loop-smoke.lock, held while the block
    runs. The OS frees it when the file closes, however this process ends (no file is created per holder), and the
    descriptor is not inherited, so a launched session never holds it. Refused while another process holds it."""
    lease = os.path.join(os.path.expanduser("~"), LEASE)
    try:
        os.makedirs(os.path.dirname(lease), exist_ok=True)
        fh = open(lease, "a")
    except OSError as exc:
        raise Refused(f"cannot open the sandbox lease {lease}: {exc}") from None
    with fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused(f"refused: another loop smoke run or reset holds the sandbox lease {lease}") from None
        except OSError as exc:
            raise Refused(f"cannot take the sandbox lease {lease}: {exc}") from None
        yield


def plugin_answer(path: str, plugin: str, args: list[str], env: dict) -> tuple[int, dict | None, str]:
    """(exit code, the JSON object `DIR/bin/harness-work ARGS --json` printed or None, its last output line)."""
    argv = [os.path.join(plugin, "bin", "harness-work"), *args, "--json"]
    try:
        p = subprocess.run(argv, cwd=path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, None, str(exc)
    try:
        found = json.loads(p.stdout)
    except ValueError:
        found = None
    return p.returncode, found if isinstance(found, dict) else None, one_line(p.stderr or p.stdout)


def verify_route(path: str, plugin: str, env: dict, host: str, builder: str, review: str | None) -> str:
    """The reviewer the plugin resolves for the requested route, asked before reset in the environment the session
    or dispatch gets. Refused when the preview is not satisfied or resolves another host, builder or reviewer (none
    requested: the builder; `auto`: any family but the builder's), or a builder other than the host is not ready to
    write (provider-status: consent, availability, capability, budget hold)."""
    code, found, said = plugin_answer(path, plugin, ["driver", "--stage", "code"], env)
    if found is None:
        raise Refused(f"refused: harness-work driver --stage code printed no route: {said or f'exit {code}'}")
    if code != 0 or found.get("satisfied") is not True:
        raise Refused(f"refused: the plugin cannot run this route: {found.get('problem') or said or f'exit {code}'}")
    got = (found.get("host"), found.get("builder"), found.get("reviewer"))
    reviewer = got[2]
    if review == "auto":
        same = reviewer in FAMILIES and reviewer != builder
    else:
        same = reviewer == (review or builder)
    if got[:2] != (host, builder) or not same:
        raise Refused(f"refused: the plugin resolves host {got[0]}, builder {got[1]}, reviewer {reviewer}, not the "
                      f"requested host {host}, builder {builder}, reviewer {review or builder}; a setting outside "
                      f"the flags selects them, or the plugin predates them")
    if builder != host:
        code, state, said = plugin_answer(path, plugin, ["provider-status", builder, "--purpose", "writer"], env)
        if code != 0 or state is None or state.get("ready") is not True:
            why = (state or {}).get("reason") or said or f"exit {code}"
            raise Refused(f"refused: the {builder} builder is not ready to write: {why}")
    return reviewer


def create_ticket(path: str, plugin: str, stamp: str, manual_land: bool = False) -> tuple[int | None, str]:
    """(the new issue's number, its URL), or (None, why not)."""
    argv = [os.path.join(plugin, "bin", "harness-board"), "task", "create", "--repo", path,
            "--title", f"{TITLE} {stamp}", "--body-file", "-", "--size", "S", "--risk", "low", "--json"]
    if manual_land:
        argv += ["--label", "manual-land"]
    try:
        p = subprocess.run(argv, cwd=path, env=session_env(plugin), input=ticket_body(stamp),
                           capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    if p.returncode != 0:
        return None, one_line(p.stderr or p.stdout) or f"harness-board exited {p.returncode}"
    try:
        found = json.loads(p.stdout)
        return int(found["number"]), str(found.get("url") or "")
    except (ValueError, KeyError, TypeError) as exc:
        return None, f"no issue number in harness-board's output: {exc}"


def kill_group(proc: subprocess.Popen) -> None:
    """SIGTERM the session's process group, then, after a grace period, SIGKILL whatever is left of it."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        proc.wait(timeout=KILL_GRACE)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    proc.wait()


def since(start: float) -> str:
    seconds = int(time.monotonic() - start)
    return f"{seconds // 60}m{seconds % 60:02d}s"


def codex_work(path, plugin, args, timeout, env):
    argv = [os.path.join(plugin, "bin", "harness-work"), *args, "--json"]
    p = subprocess.run(argv, cwd=path, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                       text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"harness-work {args[0]}: {one_line(p.stderr or p.stdout) or f'exit {p.returncode}'}")
    return json.loads(p.stdout)


def smoke_records(rows, path, n, run_id=None):
    """Runs listings span every project. Only this smoke ticket in this clone can be observed or stopped."""
    if not isinstance(rows, list):
        raise ValueError("expected a list of run records")
    for row in rows:
        if (not isinstance(row, dict) or row.get("ticket") != n or row.get("driver") != "codex"
                or not row.get("id") or (run_id is not None and run_id != row["id"])):
            continue
        try:
            same_repo = os.path.samefile(row.get("repo") or "", path)
        except OSError:
            continue
        if same_repo:
            yield row


def local_smoke_records(path, n, run_id=None):
    """The dispatcher can time out before returning its launch receipt. Read only local run state."""
    rows = []
    folder = os.path.expanduser("~/.claude/harness/runs")
    if run_id is not None:
        if os.path.basename(run_id) != run_id:
            raise ValueError("invalid smoke run id")
        names = [os.path.join(folder, run_id + ".json")]
    else:
        names = glob.glob(os.path.join(folder, f"*-{n}-*.json"))
    for name in names:
        try:
            with open(name, encoding="utf-8") as source:
                rows.append(json.load(source))
        except (FileNotFoundError, ValueError):
            continue
    return list(smoke_records(rows, path, n, run_id))


def stop_codex_run(path, n, launched):
    records = local_smoke_records(path, n, launched["id"] if launched else None)
    if not records:
        if launched is None:
            raise RuntimeError("no matching local Codex launch record")
        records = [launched]
    for row in records:
        if row.get("ended_at"):
            continue
        pid = row.get("pid")
        if type(pid) is not int or pid <= 1:
            raise RuntimeError(f"run {row['id']} has no recorded process group")
        try:
            if os.getpgid(pid) != pid or pid == os.getpgrp():
                raise RuntimeError(f"run {row['id']} has no separate process group")
            # A detached launcher can finish and its PID can be reused before a sweep.
            # Check the leader's start time against the run record before signaling it.
            proc = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], env=dict(os.environ, LC_ALL="C"),
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=KILL_GRACE)
            if proc.returncode == 1 and not proc.stdout.strip() and not proc.stderr.strip():
                continue
            if proc.returncode:
                raise RuntimeError(f"cannot inspect process {pid}: {one_line(proc.stderr)}")
            born = time.mktime(time.strptime(proc.stdout.strip(), "%a %b %d %H:%M:%S %Y"))
            start = datetime.fromisoformat(row["started_at"].replace("Z", "+00:00")).timestamp()
            if abs(born - start) > 5:
                raise RuntimeError(f"process {pid} start time differs from run {row['id']}")
            os.killpg(pid, signal.SIGTERM)
            until = time.monotonic() + KILL_GRACE
            while time.monotonic() < until:
                os.killpg(pid, 0)
                time.sleep(0.1)
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run_codex(path, repo, plugin, n, minutes, manual_land, env, roles):
    start = time.monotonic()
    deadline = start + minutes * 60
    readiness_deadline = min(start + 60, deadline)
    receipt = None
    scope = ["--sweep-ticket", str(n)]
    try:
        while True:
            result = codex_work(path, plugin, ["dispatch", "--only", str(n), *scope],
                                max(0, deadline - time.monotonic()), env)
            raw_launches = result["launched"]
            launched = list(smoke_records(raw_launches, path, n))
            if raw_launches:
                if len(raw_launches) != 1 or len(launched) != 1:
                    raise RuntimeError(f"expected one Codex launch for #{n}, got {len(raw_launches)} "
                                       f"({len(launched)} matching)")
                break
            reason = next((row["why"] for row in result.get("skipped", [])
                           if isinstance(row, dict) and row.get("number") == n and isinstance(row.get("why"), str)), "")
            delay = min(3, readiness_deadline - time.monotonic())
            if reason.startswith("not ready,") and delay > 0:
                time.sleep(delay)
                if time.monotonic() < readiness_deadline:
                    continue
            raise RuntimeError(reason or f"expected one Codex launch for #{n}, got 0")
        receipt = launched[0]
        run_id = receipt["id"]
        print(f"launched Codex run {run_id} for #{n}", flush=True)
        while time.monotonic() < deadline:
            rows = codex_work(path, plugin, ["runs", "--sweep", *scope], max(0, deadline - time.monotonic()), env)
            if any(r.get("ended_at") for r in smoke_records(rows, path, n, run_id)):
                return check(path, repo, n, False, "ready" if manual_land else "landed", roles)
            time.sleep(max(0, min(2, deadline - time.monotonic())))
        raise TimeoutError
    except (subprocess.TimeoutExpired, TimeoutError):
        reason = f"timed out after {minutes:g} min"
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        reason = str(exc)
        if receipt is None:
            print(f"FAIL Codex smoke #{n}: {reason}")
            return 1
    print(f"FAIL Codex smoke #{n}: {reason}", flush=True)
    try:
        stop_codex_run(path, n, receipt)
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"could not confirm shutdown of #{n}: {exc}", file=sys.stderr)
    return 1


def run_smoke(path: str, repo: str | None, plugin: str, plugin_dir: bool, minutes: float,
              driver: str = "claude", manual_land: bool = False, builder: str | None = None,
              review: str | None = None) -> int:
    """Refused, before reset, when the plugin does not resolve the requested route (verify_route)."""
    start = time.monotonic()
    env = smoke_env(plugin, path, driver, builder, review)
    roles = (builder or driver, verify_route(path, plugin, env, driver, builder or driver, review))
    print(f"ok route: host {driver}, builder {roles[0]}, reviewer {roles[1]}", flush=True)
    if reset(path, repo, False) != 0:
        print("loop_smoke: reset failed, so no ticket was created", file=sys.stderr)
        return 1
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    n, detail = create_ticket(path, plugin, stamp, manual_land)
    if n is None:
        print(f"FAIL could not create the {TITLE} ticket: {detail}")
        return 1
    print(f"ok created #{n} {detail}".rstrip(), flush=True)

    if driver == "codex":
        result = run_codex(path, repo, plugin, n, minutes, manual_land, env, roles)
        print(f"elapsed {since(start)}")
        return result

    folder = os.path.join(os.path.expanduser("~"), ".claude", "harness", "smoke")
    os.makedirs(folder, exist_ok=True)
    log = os.path.join(folder, f"{stamp}.log")
    claude = os.environ.get("HARNESS_CLAUDE") or "claude"
    argv = [claude, "-p", f"/harness:work {n}", "--permission-mode", "auto", "--output-format", "json"]
    if plugin_dir:
        argv += ["--plugin-dir", plugin, "--settings", DISABLE_INSTALLED]
    failed = None
    with open(log, "w", encoding="utf-8") as out:
        try:
            # a session of its own, so a timeout kills its whole process group and never this process
            proc = subprocess.Popen(argv, cwd=path, env=env, stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            failed = f"FAIL could not launch {claude}: {exc}"
        else:
            print(f"launched /harness:work {n} (pid {proc.pid}), up to {minutes:g} min", flush=True)
            try:
                code = proc.wait(timeout=minutes * 60)
            except subprocess.TimeoutExpired:
                kill_group(proc)
                failed = f"FAIL session timed out after {minutes:g} min; killed its process group"
    if failed:
        print(failed)
        result = 1
    else:
        print(f"session exited {code}", flush=True)
        result = check(path, repo, n, False, "ready" if manual_land else "landed", roles)
    print(f"log {log}")
    print(f"elapsed {since(start)}")
    return result


def minutes_arg(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of minutes: {text!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"not more than 0 minutes: {text!r}")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(prog="loop_smoke.py", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_check = sub.add_parser("check", help="assert ticket N's issue closed, PR merged and worktree gone")
    p_check.add_argument("--sandbox", required=True, help="the local harness-sandbox clone")
    p_check.add_argument("--ticket", required=True, type=int, help="the issue number")
    p_check.add_argument("--expect", choices=("landed", "ready"), default="landed",
                         help="landed (default): issue closed, PR merged, worktree gone; ready: issue open in review "
                              "with an open, ready PR and none merged")
    p_check.add_argument("--builder", choices=FAMILIES,
                         help="with --reviewer, add the providers check: every stage but review recorded on this "
                              "builder")
    p_check.add_argument("--reviewer", choices=FAMILIES,
                         help="with --builder: every review attempt recorded on this reviewer")
    p_check.add_argument("--json", action="store_true")
    p_reset = sub.add_parser("reset", help="close the open Loop smoke issues, their PRs and worktrees "
                                           "(takes the sandbox lease)")
    p_reset.add_argument("--sandbox", required=True, help="the local harness-sandbox clone")
    p_reset.add_argument("--json", action="store_true")
    p_run = sub.add_parser("run", help="verify the route, reset, create a Loop smoke ticket, run /harness:work on it "
                                       "headless, check (holds the sandbox lease; a busy one exits 2)")
    p_run.add_argument("--sandbox", required=True, help="the local harness-sandbox clone")
    p_run.add_argument("--driver", choices=("claude", "codex"), default="claude",
                       help="the host: a Claude session (default) or a Codex dispatch")
    p_run.add_argument("--builder", choices=FAMILIES,
                       help="the builder family for every stage but review (HARNESS_BUILD_DRIVER; default the host); "
                            "a Codex host has no Claude builder, and gemini needs provider-status ready for writer")
    p_run.add_argument("--review-driver", choices=("auto",) + FAMILIES,
                       help="the independent reviewer (HARNESS_REVIEW_DRIVER; auto: the first ready family other "
                            "than the builder's); default none, the builder reviews")
    p_run.add_argument("--manual-land", action="store_true",
                       help="label the ticket manual-land and expect it to stop at review with a ready PR")
    p_run.add_argument("--plugin", metavar="DIR", help="load this plugin folder (a branch's plugins/harness) in "
                       "place of the installed harness")
    p_run.add_argument("--timeout", type=minutes_arg, default=45.0, metavar="MINUTES",
                       help="kill the session after this many minutes (decimals allowed, default 45)")
    args = parser.parse_args()
    if args.command == "check" and (args.builder is None) != (args.reviewer is None):
        parser.error("--builder and --reviewer go together")
    if args.command == "run" and args.driver == "codex" and args.builder == "claude":
        parser.error("--builder claude needs --driver claude: a Codex host has no Claude builder launch path")
    try:
        path, repo = guard(args.sandbox)
        if args.command == "check":
            roles = (args.builder, args.reviewer) if args.builder else None
            return check(path, repo, args.ticket, args.json, args.expect, roles)
        with sandbox_lease():
            if args.command == "run":
                plugin = os.path.abspath(os.path.expanduser(args.plugin)) if args.plugin else DEFAULT_PLUGIN
                return run_smoke(path, repo, plugin, bool(args.plugin), args.timeout, args.driver,
                                 args.manual_land, args.builder, args.review_driver)
            return reset(path, repo, args.json)
    except Refused as exc:
        print(f"loop_smoke: {exc}", file=sys.stderr)
        return REFUSED


if __name__ == "__main__":
    sys.exit(main())
