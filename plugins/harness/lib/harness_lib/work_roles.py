"""Supervised role execution, writer settlement, driver preview, and provider status (#787)."""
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

from harness_lib.golden import needs_no_docs
from harness_lib.work_core import *
from harness_lib.work_budgets import *
from harness_lib.work_runs import *
from harness_lib.work_stages import *

BUNDLE_TIMEOUT = None
COMMITTING_ROLES = ("test-author", "coder")   # the breaker's scratch is never committed
GIT_LOCATION = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE")

def after_tickets(n, ready, live, held):
    """--after N: (the tickets to dispatch as --only would, the `after` record, the `held` tickets passed over). The
    ready tickets whose blockers include N, else the first ready ticket in ready's order without a live run, else
    none; a ticket the owner stopped (`held`, #842) is never one of them."""
    unblocked = [r["number"] for r in ready if isinstance(r.get("number"), int)
                 and n in (r.get("blocked_by") if isinstance(r.get("blocked_by"), list) else [])]
    passed = [m for m in unblocked if m in held]
    unblocked = [m for m in unblocked if m not in held]
    nxt = None
    if not unblocked:
        for m in (r["number"] for r in ready if isinstance(r.get("number"), int)):
            if m in held:
                if m not in passed:
                    passed.append(m)
            elif m not in live:
                nxt = m
                break
    return (unblocked or ([nxt] if nxt is not None else []),
            {"ticket": n, "unblocked": unblocked, "next": nxt}, passed)


def after_text(after):
    if "successor" in after:
        return f"after #{after['ticket']}: saved successor #{after['successor']}"
    if after["unblocked"]:
        return f"after #{after['ticket']}: {', '.join(f'#{n}' for n in after['unblocked'])} unblocked"
    if after["next"] is not None:
        return f"after #{after['ticket']}: none unblocked; next ready #{after['next']}"
    return f"after #{after['ticket']}: nothing ready"


def is_ops(repo, row):
    """Whether a dispatch candidate is an ops ticket: its ready row's type, else its ticket cache's."""
    kind = row.get("type") or (read_cache(repo, row["number"]) or {}).get("type")
    return kind == "ops"


def is_needs_local(repo, row):
    """Whether a dispatch candidate is flagged/labeled needs-local (from its ready row or ticket cache)."""
    sources = (row, read_cache(repo, row["number"]) or {})
    for src in sources:
        flags = src.get("flags")
        if isinstance(flags, list) and "needs-local" in flags:
            return True
        labels = src.get("labels")
        if isinstance(labels, list):
            for lb in labels:
                name = lb.get("name") if isinstance(lb, dict) else lb
                if isinstance(name, str) and name.strip().lower() == "needs-local":
                    return True
    return False


def skip_local_enabled(args):
    """Whether this host skips needs-local and ops tickets (--skip-local or machine HARNESS_SKIP_LOCAL=1, #444/#713)."""
    if getattr(args, "skip_local", False):
        return True
    raw = setting("HARNESS_SKIP_LOCAL", settings_env(os.path.expanduser("~"), ("settings.json",)))
    return str(raw or "").strip().lower() in ("1", "true", "yes")


def answered_needs_input(repo, n):
    """Ticket n is status:needs-input and the owner has answered since its question (harness-board answers)."""
    try:
        if "status:needs-input" not in issue_labels(repo, n):
            return False
        return bool(board_json(repo, "answers", n, "--json"))
    except Problem:
        return False


def routing_of(repo):
    """load_routing for the main checkout, each problem warned once and remembered in REPORTED."""
    routing = load_routing(repo.main)
    for problem in routing["problems"]:
        warn(problem)
        repo._reported.add(one_line(problem))
    return routing


def clean_role_head(cwd, expected):
    if git_ok(cwd, "status", "--porcelain", "--untracked-files=all").strip():
        raise Problem(f"dirty worktree: {cwd}")
    head = git_ok(cwd, "rev-parse", "HEAD").strip()
    if expected and head != expected:
        raise Problem(f"HEAD is {head}, expected {expected}")
    return head


def codex_unready(repo, env, *more):
    """What `harness-codex check --json --repo <main> [more]` (beside this tool) says is not ready, as `name: detail`
    texts; [] when it is ready. Problem when its reply cannot be read."""
    checker = str(Path(here_dir()) / "harness-codex")
    # Include up to two 90-second guard probes in addition to the prerequisites.
    result = run([checker, "check", "--json", "--repo", repo.main, *more], cwd=repo.main, env=env, timeout=270)
    try:
        reply = json.loads(result.stdout)
        items = reply["items"]
        if not isinstance(items, list) or not items:
            raise ValueError()
        failures = [f"{item['name']}: {item['detail']}" for item in items if item["ok"] is not True]
    except (ValueError, KeyError, TypeError):
        raise Problem("could not read harness-codex check readiness") from None
    if result.returncode or failures or reply.get("ready") is not True:
        return failures or ["readiness check failed"]
    return []


def writer_preflight(repo, cwd, role, model, effort, env):
    failures = codex_unready(repo, env, "--target", cwd, "--role", role, "--model", model, "--effort", effort)
    if failures:
        raise Problem("Codex writer not ready: " + ", ".join(failures))


def writer_scratch(repo, ticket_tree, number, scratch):
    branch = git_ok(ticket_tree, "symbolic-ref", "--short", "HEAD").strip()
    expected = Path(harness_home("repos", repo.key, "scratch", branch.replace("/", "-")))
    if not scratch or Path(scratch).resolve() != expected or not expected.is_dir():
        raise Problem(f"test-breaker requires the harness-red scratch worktree for #{number}: {expected}")
    detached = Repo(str(expected))
    if (detached.main != repo.main or detached.root != str(expected)
            or git(str(expected), "symbolic-ref", "--quiet", "HEAD").returncode != 1
            or git_ok(str(expected), "rev-parse", "HEAD") != git_ok(ticket_tree, "rev-parse", "HEAD")):
        raise Problem(f"invalid or stale harness-red scratch for #{number}")
    return str(expected)


def writer_head(cwd, expected):
    head = git_ok(cwd, "rev-parse", "HEAD").strip()
    if expected and expected != head:
        raise Problem(f"HEAD is {head}, expected {expected}")
    return head


def writer_git_link(cwd, git_dir):
    """Refuse unless <cwd>/.git is still the regular file that points git at `git_dir`."""
    link = os.path.join(cwd, ".git")
    named = None
    if not os.path.islink(link) and os.path.isfile(link):
        try:
            with open(link, encoding="utf-8") as fh:
                text = fh.read()
        except (OSError, ValueError):
            text = ""
        if text.startswith("gitdir: "):
            named = text[len("gitdir: "):].strip()
    if not named or os.path.realpath(os.path.join(cwd, named)) != git_dir:
        raise Problem(f"{link} no longer points at {git_dir}")


def writer_git_dir(repo, cwd):
    """The linked worktree's git dir, found from the main checkout's side, which the sandbox cannot write: the
    <common>/worktrees/<name> whose gitdir file names <cwd>/.git. Its .git file must point there too."""
    common = os.path.join(repo.main, git_ok(repo.main, "rev-parse", "--git-common-dir").strip())
    admin = os.path.join(common, "worktrees")
    target = os.path.realpath(os.path.join(cwd, ".git"))
    for name in sorted(os.listdir(admin)) if os.path.isdir(admin) else []:
        try:
            with open(os.path.join(admin, name, "gitdir"), encoding="utf-8") as fh:
                named = fh.read().strip()
        except (OSError, ValueError):
            continue
        if named and os.path.realpath(os.path.join(admin, name, named)) == target:
            git_dir = os.path.realpath(os.path.join(admin, name))
            writer_git_link(cwd, git_dir)
            return git_dir
    raise Problem(f"cannot find the git directory of {cwd} in {admin}")


def host_git(record, *args, input=None, index=None):
    """git on a writer's worktree from outside its sandbox: bound to the git dir recorded at start, never the
    worktree's .git file, and running no hook or fsmonitor the worktree could have rewritten."""
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCATION}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if index is not None:
        env["GIT_INDEX_FILE"] = index
    done = run(["git", "--git-dir=" + record["git_dir"], "--work-tree=" + record["cwd"],
                "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
               cwd=record["cwd"], input=input, env=env)
    if done.returncode:
        raise Problem(f"git {' '.join(args[:2])} failed: {last_line(done.stderr) or f'exit {done.returncode}'}")
    return done.stdout


def writer_changes(record):
    """Every path that differs from HEAD in the writer's worktree, staged or not, and its untracked files."""
    status = host_git(record, "--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all",
                      "--no-renames")
    return sorted({entry[3:] for entry in status.split("\0") if len(entry) > 3})


def same_as_red(cwd, rel, red):
    """`rel` in the worktree is the file, byte for byte, that the red record proved red."""
    path = os.path.join(cwd, rel)
    if rel not in red or os.path.islink(path) or not os.path.isfile(path):
        return False
    with open(path, "rb") as fh:
        return fh.read() == red[rel]


def split_violations(repo, record, paths):
    """The changed `paths` on the wrong side of the tests-first split for the run's role. A test file is one
    HARNESS_TEST_PATTERNS (the environment, then the main checkout's settings.json, as harness-red and tests_first
    read it) matches, or test configuration (settings.TEST_CONFIG), which the coder may change on a no-tests ticket.
    The test-author commits test files only; the coder none that differs from the red record's red-time bytes."""
    tests = patterns(setting("HARNESS_TEST_PATTERNS", settings_env(repo.main, ("settings.json",)))
                     or DEFAULT_TEST_PATTERNS)

    def test_file(path, config=True):
        return any(glob_match(p, path) for p in tests) or (config and any(glob_match(p, path) for p in TEST_CONFIG))

    if record["role"] == "test-author":
        return [p for p in paths if not test_file(p)]
    config = "no-tests" not in ticket_marks(read_cache(repo, record["ticket"]) or {})
    red_path = harness_home("repos", repo.key, "red", record["branch"].replace("/", "-") + ".json")
    red = read_json(red_path)
    red = (redproof.load_red_files(red_path, red) if isinstance(red, dict) else None) or {}
    return [p for p in paths if test_file(p, config) and not same_as_red(record["cwd"], p, red)]


def writer_boundary(record):
    """The provider name of a run whose recorded boundary is a verified writable one, else None: Codex's
    workspace-write sandbox, or a Gemini writer's verified execution tuple mode, never plan (#662). No provider's
    name stands in for another's."""
    driver = record.get("driver", "codex")
    if driver == "codex":
        return "Codex" if record.get("sandbox") == "workspace-write" else None
    execution = record.get("execution_tuple")
    if driver != "gemini" or "writer_owner" not in record or not isinstance(execution, dict):
        return None
    mode = execution.get("mode")
    return "Gemini" if mode and mode != gemini_role.MODE and record.get("sandbox") == mode else None


def commit_message(record, provider, report):
    """The message for the harness's commit of a writer's work: the first line of its `report`, a coder's lines that
    say why no golden document has to change (#956), and its role. Nothing else of the report."""
    parts = [first_line(report) or f"{provider} {record['role']} changes"]
    if record["role"] == "coder":
        # needs_no_docs also accepts a squash merge's list item; a report's line has to begin with the words.
        docs = [line.rstrip() for line in report.splitlines() if line.startswith("Docs:") and needs_no_docs(line)]
        if docs:
            parts.append("\n".join(docs))
    parts.append(f"Role: {record['role']} ({provider} {record['model']})")
    return "\n\n".join(parts) + "\n"


def writer_commit(repo, record):
    """For an ok sandboxed test-author or coder run not yet settled, the fields that settle it: its worktree's
    changes committed on its ticket branch from outside the sandbox (`commit`: the new HEAD, or None for no
    changes), or outcome error with any observed new HEAD if Git advanced it before the failure."""
    provider = writer_boundary(record)
    if record["outcome"] != "ok" or record["role"] not in COMMITTING_ROLES or provider is None or "commit" in record:
        return None
    commit_attempted = False
    try:
        writer_git_link(record["cwd"], record["git_dir"])
        branch = host_git(record, "symbolic-ref", "--short", "HEAD").strip()
        if branch != record["branch"]:
            raise Problem(f"the worktree is on {branch}, not {record['branch']}")
        head = host_git(record, "rev-parse", "HEAD").strip()
        if head != record["head"]:
            raise Problem(f"HEAD moved from {record['head']} to {head}")
        paths = writer_changes(record)
        offending = split_violations(repo, record, paths)
        if offending:
            rule = ("commits test files only" if record["role"] == "test-author"
                    else "commits no test file that differs from the red record")
            raise Problem(f"a {provider} {record['role']} {rule}: {', '.join(offending)}")
        if not paths:
            return {"commit": None}
        with open(record["output"], encoding="utf-8", errors="replace") as fh:
            message = commit_message(record, provider, fh.read())
        with git_index_transaction(record["git_dir"]) as staged:
            host_git(record, "--literal-pathspecs", "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul",
                     input="\0".join(paths), index=staged)
            commit_attempted = True
            host_git(record, "commit", "--no-verify", "-q", "-F", "-", index=staged, input=message)
        return {"commit": host_git(record, "rev-parse", "HEAD").strip()}
    except (Problem, OSError) as err:
        commit = None
        status = "nothing committed"
        if commit_attempted:
            try:
                current = host_git(record, "rev-parse", "HEAD").strip()
            except (Problem, OSError) as head_error:
                status = f"cannot verify HEAD after git commit ({head_error})"
            else:
                if current != head:
                    commit = current
                    status = f"HEAD advanced to {commit}"
        return {"commit": commit, "outcome": "error", "error": one_line(f"{status}: {err}")}


def role_target(repo, args, cache):
    """Ticket settings tree, execution directory and branch bound to the role."""
    branch = None
    writer = args.role in WRITER_ROLES
    cwd = repo.main
    if args.scratch and args.role != "test-breaker":
        raise Problem("--scratch is only for test-breaker")
    if args.role == "reviewer" or writer:
        if args.ticket is None:
            raise Problem(f"{args.role} requires --ticket")
        cwd = cache.get("worktree")
        if not cwd or not os.path.isdir(cwd):
            raise Problem(f"ticket #{args.ticket} has no worktree")
        linked = Repo(cwd)
        if linked.main != repo.main or linked.root != os.path.realpath(cwd) or linked.root == repo.main:
            raise Problem(f"ticket #{args.ticket} has no linked worktree in this repository")
    settings_tree = cwd
    if writer:
        branch = git_ok(cwd, "symbolic-ref", "--short", "HEAD").strip()
        if not re.fullmatch(fr"t/{args.ticket}-[^/]+", branch):
            raise Problem(f"worktree is not on ticket #{args.ticket}'s branch")
    if args.role == "test-breaker":
        cwd = writer_scratch(repo, cwd, args.ticket, args.scratch)
    return settings_tree, cwd, branch


def gemini_role_refusal(repo, role):
    """Check consent, hold and availability before refusing a Gemini reader without a bundle: only a verified bundle
    reviewer or researcher (#656) or a verified writer (#662, start_gemini_writer) has a launch path."""
    purpose = {"planner": "planning", "reviewer": "review"}.get(role)
    if purpose is None:
        raise Problem(f"unsupported read-only role: {role}")
    state = providers.status(repo.main, "gemini", purpose, provider_hold("gemini"))
    return f"Gemini {role} not started: {state['reason']}"


def cmd_provider_status(repo, args):
    observed = None
    if args.provider == "gemini":
        observed = providers.gemini_capability(Path(here_dir()) / "harness-gemini", repo.root, args.purpose, now())
    state = providers.status(repo.main, args.provider, args.purpose, provider_hold(args.provider),
                             observed_capability=observed)
    hold, details = state["hold"], state["details"]
    yes = {True: "yes", False: "no"}
    lines = [f"{args.provider} for {args.purpose}: {'ready' if state['ready'] else 'refused'} ({state['reason']})",
             f"consent: {yes[state['consent']]} ({details['consent']})",
             f"availability: {yes[state['availability']]} ({details['availability']})",
             f"capability: {state['capability']} ({details['capability']})",
             "hold: " + (providers.hold_text(hold) if hold["exhausted"] else f"the {hold['budget']} budget is available")]
    emit(args.json, state, "\n".join(lines))


def start_bundle_role(repo, args):
    if args.role not in ("reviewer", "researcher") or args.scratch:
        raise Problem("--bundle is for reviewer or researcher without --scratch")
    if args.role == "reviewer" and (args.ticket is None or not args.head or args.stage is None):
        raise Problem("a bundle reviewer requires --ticket, --head and --stage")
    if args.stage not in (None, "review", "fix") or (args.stage and args.ticket is None):
        raise Problem("a bundle stage requires --ticket and must be review or fix")
    timeout = BUNDLE_TIMEOUT if args.run_timeout is None else args.run_timeout
    if timeout is not None:
        if not math.isfinite(timeout) or timeout < 0:
            raise Problem("--run-timeout must be a finite nonnegative number of seconds")
        if timeout == 0:
            timeout = None
    purpose = "review" if args.role == "reviewer" else "planning"
    driver = args.provider
    native = driver == "claude"
    gemini = driver == "gemini"
    hold = subscription_hold if native else gemini_hold if gemini else codex_hold
    if gemini and args.effort is not None:
        raise Problem(f"Gemini {args.role} not started: --effort is unverified; the verified model fixes the effort")
    allowed, detail = providers.consent(repo.main, driver, purpose)
    if not allowed:
        raise Problem(detail)
    cache = ticket_cache(repo, args.ticket) if args.role == "reviewer" else {}
    target = role_target(repo, args, cache)[1] if args.role == "reviewer" else repo.root
    if native:
        tier, effort = DEFAULT_TIER, DEFAULT_EFFORT
        if args.role == "reviewer":
            tier, effort = stage_route(repo, cache, "review")[:2]
        model = args.model or tier
        if model != tier:
            effort = REVIEW_FABLE_EFFORT if model == "fable" else DEFAULT_EFFORT
        binary = claude_role.executable()
    elif gemini:
        model = effort = binary = None   # the verified execution tuple's, read immediately before launch
    else:
        route = codex_ticket_route(cache, "review" if args.role == "reviewer" else "planner")
        model, effort = args.model or route["tier"], route["effort"]
        binary = shutil.which(codex.codex_exe()) or codex.codex_exe()
    store = snapshot.bundle_store()
    if any(store.is_relative_to(Path(tree)) for tree in (repo.main, repo.root, target)):
        raise Problem("bundle material must be outside the project checkouts")
    rid = roles.new_role_id(args.ticket, args.role)
    location = Path.home().resolve() / ".claude" / "harness"
    run_root, state_root = location / "runs", location / "repos" / repo.key / "roles"
    if any(path.resolve() != path for path in (run_root, state_root)):
        raise Problem("bundle role state and output directories must not use symlinks")
    folder = run_root / rid
    with ExitStack() as owned:
        root = Path(tempfile.mkdtemp(prefix="role-", dir=store))
        owned.callback(shutil.rmtree, root)
        cwd = root / "evidence"
        cwd.mkdir(mode=0o700)
        receipt = snapshot.copy_discovery(args.bundle, repo.main, cwd)
        head = receipt["head"]
        if args.head is not None and args.head != head:
            raise Problem("requested head does not match the discovery receipt")
        brief = snapshot.read_approved_brief(args.brief_file, receipt["brief_sha256"])
        text = brief.decode("utf-8")
        base = None
        if args.ticket is not None:
            request = json.loads(text)
            review = request.get("review") if isinstance(request, dict) else None
            mode = "fix" if args.stage == "fix" else "full"
            if (not isinstance(review, dict) or type(request.get("ticket")) is not int
                    or request["ticket"] != args.ticket or review.get("head") != head
                    or review.get("mode", mode) != mode or not isinstance(review.get("base"), str)
                    or not snapshot.SHA_RE.fullmatch(review["base"])):
                raise Problem("approved brief does not bind the requested ticket, revisions and stage")
            base = review["base"]
            snapshot.git(repo.main, "merge-base", "--is-ancestor", base, head)
        prompt = render_role(Path(here_dir()).parent, args.role) + (
            "\n\nUse only the approved brief and the evidence in manifest.json, evidence.json and source/. "
            "These replace checkout, diff, test and external lookup instructions. Report gaps in the evidence.\n\n"
        ) + text
        # The manifest bytes copy_discovery validated against the receipt, kept beside the run's output for
        # harness-pr findings --review-run (#657).
        manifest = snapshot.read_regular(cwd / "manifest.json", snapshot.CATALOG_LIMIT)
        launch = None
        if not gemini:
            # Claude and Codex (#699) get the evidence as quoted text and an empty private cwd: none of it on disk.
            evidence = claude_role.inline_evidence(cwd)
            if native:
                prompt += evidence
            else:
                # The approved brief as baseInstructions and the evidence as the one turn input, within PROMPT_LIMIT.
                prompt = codex_toolfree.request(prompt, evidence.lstrip())
            shutil.rmtree(cwd)
            cwd = root / "session"
            cwd.mkdir(mode=0o700)
            if not native:
                launch = codex_toolfree.prepare(root, cwd, binary, model)
                binary = launch["executable"]
        execution = None
        if gemini:
            # A fresh host check for this start (#656): no earlier observation or run authorizes this tuple.
            execution = gemini_role.authorize(Path(here_dir()) / "harness-gemini", repo.root, args.role, purpose, now(),
                                              args.model, root)
            model, binary = execution["model"], execution["executable"]
        record = dict(id=rid, ticket=args.ticket, role=args.role, stage=args.stage, driver=driver, base=base,
                      model=model, effort=args.effort or effort, observed_model=None,
                      sandbox="read-only", cwd=str(cwd), private_identity=snapshot.bundle_identity(root.lstat()),
                      log=str(folder / "events.jsonl"), output=str(folder / "output.txt"), run_timeout=timeout,
                      started_at=iso(now()), ended_at=None, exit=None, outcome=None, error=None, **receipt)
        if native:
            record.update(observed_effort=None, observed_session_id=None)
        if gemini:
            record["execution_tuple"] = execution
        if launch:
            record["toolfree_launch"] = launch
        names = ("HOME", "TZ", "HARNESS_NOW", "CODEX_HOME") + (gemini_role.PASSED if gemini else ()) + (
            ("USER",) if native else ())   # the Claude CLI's keychain login needs USER (#733)
        env = {name: os.environ[name] for name in names if name in os.environ}
        with budget_lock():
            hold()
            allowed, detail = providers.consent(repo.main, driver, purpose)
            if not allowed:
                raise Problem(detail)
            if args.role == "reviewer":
                writer_head(role_target(repo, args, ticket_cache(repo, args.ticket))[1], head)
            roles.launch(repo.key, record, [os.path.abspath(binary) if os.path.sep in binary else binary], env, prompt,
                         files={"manifest.json": manifest})
            owned.pop_all()
    return record


def bind_writer(repo, args, locks, record, target):
    """Under the machine dispatch lock, entered on `locks` (#659): the writer's ticket worktree, scratch and branch
    still `target` (role_target's), its admission and owner, its start HEAD, and a committing role's ticket branch
    and git dir, which role wait settles against."""
    settings_tree, cwd, branch = target
    locks.enter_context(dispatch_lock())
    if role_target(repo, args, ticket_cache(repo, args.ticket)) != target:
        raise Problem("ticket worktree changed while checking writer readiness")
    worktree = os.path.realpath(settings_tree)
    admit_writer(repo, args.ticket, worktree)
    record.update(writer_owner=roles.host_identity(), worktree=worktree)
    writer_head(cwd, record["head"])
    if args.role in COMMITTING_ROLES:
        record.update(branch=branch, git_dir=writer_git_dir(repo, cwd))


def start_gemini_writer(repo, args):
    """A Gemini test-author, coder or test-breaker (#662): agy on the writer tuple the installed harness-gemini check
    verifies afresh for this start, in the ticket worktree (the breaker's harness-red scratch), with the canonical role
    rendered with Gemini's bindings. Its lease and baseline bind as a Codex writer's, and role wait settles it from
    outside the same way; the provider gets no Git authority from Harness."""
    refused = f"Gemini {args.role} not started"
    if args.effort is not None:
        raise Problem(f"{refused}: --effort is unverified; the verified model fixes the effort")
    target = role_target(repo, args, ticket_cache(repo, args.ticket) if args.ticket is not None else {})
    settings_tree, cwd, _ = target
    allowed, detail = providers.consent(repo.main, "gemini", "writer")
    if not allowed:
        raise Problem(f"{refused}: {detail}")
    head = writer_head(cwd, args.head)
    brief = Path(args.brief_file).read_bytes().decode("utf-8")
    prompt = render_role(Path(here_dir()).parent, args.role, "gemini") + "\n\n" + brief
    rid = roles.new_role_id(args.ticket, args.role)
    folder = Path(runs_dir()) / rid
    with ExitStack() as owned:
        # agy's log and TMPDIR: private, outside every checkout, and removed by the run's cleanup alone.
        root = Path(tempfile.mkdtemp(prefix="harness-gemini-writer-")).resolve()
        owned.callback(shutil.rmtree, root)
        if any(root.is_relative_to(Path(tree).resolve()) for tree in (repo.main, settings_tree, cwd)):
            raise Problem(f"{refused}: its private temporary folder must be outside the project checkouts")
        # A fresh host check for this start: no earlier observation or run authorizes this tuple.
        execution = gemini_role.authorize(Path(here_dir()) / "harness-gemini", repo.root, args.role, "writer", now(),
                                          args.model, root)
        record = dict(id=rid, ticket=args.ticket, role=args.role, stage=args.stage, driver="gemini",
                      model=execution["model"], effort=None, observed_model=None, sandbox=execution["mode"],
                      head=head, cwd=cwd, log=str(folder / "events.jsonl"), output=str(folder / "output.txt"),
                      brief_sha256=reviews.text_sha256(brief), started_at=iso(now()), ended_at=None, exit=None,
                      outcome=None, error=None, execution_tuple=execution, private_root=str(root),
                      private_identity=snapshot.bundle_identity(root.lstat()))
        env = {name: os.environ[name] for name in ("HOME", "TZ", "HARNESS_NOW", *gemini_role.PASSED)
               if name in os.environ}
        with ExitStack() as locks:
            bind_writer(repo, args, locks, record, target)
            locks.enter_context(budget_lock())
            # The last policy check, immediately before the prompt is sent (#651).
            gemini_hold()
            allowed, detail = providers.consent(repo.main, "gemini", "writer")
            if not allowed:
                raise Problem(f"{refused}: {detail}")
            roles.launch(repo.key, record, [execution["executable"]], env, prompt)
        owned.pop_all()
    return record


def start_gemini_planner(repo, args):
    """A Gemini read-only planner (#812): agy in plan mode on the planning tuple the installed harness-gemini check
    verifies afresh for this start, with the canonical planner role rendered with Gemini's bindings."""
    refused = f"Gemini {args.role} not started"
    if args.scratch:
        raise Problem("--scratch is only for test-breaker")
    if args.effort is not None:
        raise Problem(f"{refused}: --effort is unverified; the verified model fixes the effort")
    allowed, detail = providers.consent(repo.main, "gemini", "planning")
    if not allowed:
        raise Problem(f"{refused}: {detail}")
    gemini_hold()
    head = writer_head(repo.main, args.head)
    brief = Path(args.brief_file).read_bytes().decode("utf-8")
    prompt = render_role(Path(here_dir()).parent, args.role, "gemini") + "\n\n" + brief
    rid = roles.new_role_id(args.ticket, args.role)
    folder = Path(runs_dir()) / rid
    with ExitStack() as owned:
        root = Path(tempfile.mkdtemp(prefix="harness-gemini-planner-")).resolve()
        owned.callback(shutil.rmtree, root)
        if any(root.is_relative_to(Path(tree).resolve()) for tree in (repo.main, repo.root)):
            raise Problem(f"{refused}: its private temporary folder must be outside the project checkouts")
        execution = gemini_role.authorize(Path(here_dir()) / "harness-gemini", repo.root, args.role, "planning", now(),
                                          args.model, root)
        record = dict(id=rid, ticket=args.ticket, role=args.role, stage=args.stage, driver="gemini",
                      model=execution["model"], effort=None, observed_model=None, sandbox="read-only",
                      head=head, cwd=repo.main, log=str(folder / "events.jsonl"),
                      output=str(folder / "output.txt"), brief_sha256=reviews.text_sha256(brief),
                      started_at=iso(now()), ended_at=None, exit=None, outcome=None, error=None,
                      execution_tuple=execution, private_root=str(root),
                      private_identity=snapshot.bundle_identity(root.lstat()))
        env = {name: os.environ[name] for name in ("HOME", "TZ", "HARNESS_NOW", *gemini_role.PASSED)
               if name in os.environ}
        with budget_lock():
            gemini_hold()
            allowed, detail = providers.consent(repo.main, "gemini", "planning")
            if not allowed:
                raise Problem(f"{refused}: {detail}")
            roles.launch(repo.key, record, [execution["executable"]], env, prompt)
        owned.pop_all()
    return record


def print_role_start(record):
    print(json.dumps({key: record[key] for key in ("id", "role", "model", "effort", "pid", "log", "output")}))


def stop_role_run(repo, role_id, *, any_host=False):
    """End one role run and settle it, so that a stopped writer no longer holds its ticket. The settled record."""
    record = roles.stop_role(repo.key, role_id, any_host=any_host)
    if record["outcome"] is None:
        raise Problem(f"role {role_id} still has live or uncertain descendants")

    def settle(found):
        if found["outcome"] == "usage-limit":
            return mark_role_budget(found)
        if "writer_owner" in found and found["outcome"] == "ok":
            return {"outcome": "stopped", "error": "role stopped"}
        return None

    return roles.settle(repo.key, record["id"], settle, any_host=any_host)


def stop_ticket_roles(repo, n):
    """End ticket n's live role runs, whichever host launched them, and settle its writers, one that ended without a
    `role wait` too (#842). The ids of the runs that were live."""
    ended = []
    try:
        for record in roles.roles_of(repo.key, n):
            live = not record.get("ended_at") and roles.role_live(record)
            if live or ("writer_owner" in record and not record.get("released_at")):
                stop_role_run(repo, record["id"], any_host=True)
            if live:
                ended.append(record["id"])
    except (OSError, KeyError, TypeError, ValueError) as err:
        raise Problem(f"cannot stop the role runs of #{n}: {one_line(str(err))}") from None
    return ended


def cmd_role(repo, args):
    if args.action == "start":
        provider = args.provider
        if provider is None:
            provider = "gemini" if drivers.resolve_driver(repo.main)["driver"] == "gemini" else "codex"
            args.provider = provider
        if provider == "gemini":
            if args.bundle is None and args.role not in WRITER_ROLES and args.role != "planner":
                raise Problem(gemini_role_refusal(repo, args.role))
            if args.bundle is not None or args.role in WRITER_ROLES:
                gemini_hold()
        elif provider == "claude":
            if args.bundle is None:
                raise Problem("--driver claude requires a reviewer or researcher discovery bundle")
            subscription_hold()
        else:
            codex_hold()
        if args.bundle is not None:
            print_role_start(start_bundle_role(repo, args))
            return
        if args.run_timeout is not None:
            raise Problem("--run-timeout requires --bundle")
        if provider == "gemini":
            if args.role == "planner":
                print_role_start(start_gemini_planner(repo, args))
            else:
                print_role_start(start_gemini_writer(repo, args))
            return
        writer = args.role in WRITER_ROLES
        if not writer and args.role not in ("reviewer", "planner"):
            raise Problem(f"unsupported read-only role: {args.role}")
        cache = ticket_cache(repo, args.ticket) if args.ticket is not None and args.role != "planner" else {}
        settings_tree, cwd, branch = role_target(repo, args, cache)
        refusal = drivers.codex_refusal(repo.main)
        if refusal:
            raise Problem(refusal)
        check_head = writer_head if writer else clean_role_head
        head = check_head(cwd, args.head)
        brief = Path(args.brief_file).read_bytes().decode("utf-8")
        plugin = Path(here_dir()).parent
        prompt = render_role(plugin, args.role) + "\n\n" + brief
        env = codex.role_settings_env(child_env(repo), Path.home(), settings_tree)
        env.update(HARNESS_ROLE=args.role, HARNESS_DRIVER="codex", HARNESS_SESSION_PROJECT=repo.main,
                   PATH=os.pathsep.join([here_dir(), str(plugin / "shim"), env.get("PATH", "")]))
        env.pop("HARNESS_TICKET", None)
        if args.ticket is not None:
            env["HARNESS_TICKET"] = str(args.ticket)
        sandbox = "workspace-write" if writer else "read-only"
        route = codex_ticket_route(cache, "review" if args.role == "reviewer" else args.role)
        model = args.model or route["tier"]
        effort = args.effort or route["effort"]
        if writer:
            writer_preflight(repo, cwd, args.role, model, effort, env)
            extra = writer_flags(repo, plugin, cwd, model, effort, env)
        else:
            extra = codex.mcp_disables(cwd, env)
            flags = codex.role_flags(model, effort, sandbox, cwd, extra)
            config, _ = codex_config.read_config(codex.codex_exe(), Path(cwd), env, flags=flags, shell_only=True)
            codex.check_shell_environment(config, env)
        rid = roles.new_role_id(args.ticket, args.role)
        folder = Path(runs_dir()) / rid
        record = dict(id=rid, ticket=args.ticket, role=args.role, stage=args.stage, driver="codex",
                      model=model, effort=effort, sandbox=sandbox, head=head, cwd=cwd,
                      log=str(folder / "events.jsonl"), output=str(folder / "output.txt"),
                      brief_sha256=reviews.text_sha256(brief), started_at=iso(now()),
                      ended_at=None, exit=None, outcome=None, error=None)
        argv = codex.exec_argv(model, effort, sandbox, cwd, record["output"], extra)
        refusal = drivers.codex_refusal(repo.main)   # before the HEAD check, so revoked consent is what it reports
        if refusal:
            raise Problem(refusal)
        with ExitStack() as locks:
            if writer:
                bind_writer(repo, args, locks, record, (settings_tree, cwd, branch))
            else:
                check_head(cwd, head)
            locks.enter_context(budget_lock())
            # The last policy check, beside the hold's and immediately before the prompt is sent (#651): consent
            # revoked or a hold set while discovery and readiness ran starts nothing.
            codex_hold()
            refusal = drivers.codex_refusal(repo.main)
            if refusal:
                raise Problem(refusal)
            roles.launch(repo.key, record, argv, env, prompt)
        print_role_start(record)
        return
    if args.action == "stop":
        record = stop_role_run(repo, args.id)
        emit(args.json, record, record["outcome"])
        return
    if getattr(args, "no_timeout", False):
        wait_timeout = None
    else:
        if not math.isfinite(args.timeout) or args.timeout < 0:
            raise Problem("--timeout must be a finite nonnegative number of seconds")
        wait_timeout = args.timeout
    record = roles.wait_role(repo.key, args.id, wait_timeout)

    def settle(found):
        return mark_role_budget(found) if found["outcome"] == "usage-limit" else writer_commit(repo, found)

    if record["outcome"]:
        record = roles.settle(repo.key, record["id"], settle)
    if args.json:
        print(json.dumps(record))
    if record["outcome"] == "ok":
        if not args.json:
            print(record["output"])
    elif record["outcome"] is None:
        sys.exit(8)
    else:
        raise Problem(record["error"] or record["outcome"])


def cmd_driver(repo, args):
    if args.stage:
        return stage_preview(repo, args)
    choice = drivers.resolve_driver(repo.main)
    if choice["problem"] and not args.json:
        raise Problem(choice["problem"])
    source = choice["from"]
    if source == "project":
        source += f" {repo.main}/.claude/settings.json"
    elif source == "machine":
        source += " ~/.claude/settings.json"
    emit(args.json, choice, f"driver: {choice['driver']} (from {source})")
    if choice["problem"]:
        sys.exit(1)


def stage_preview(repo, args):
    """`driver --stage code|review` (#652, #752): the requested host, builder and reviewer, never execution evidence."""
    preview = {
        "stage": args.stage,
        "ticket": args.ticket,
        **providers.stage_preview(repo.main, provider_hold, gemini_checker=Path(here_dir()) / "harness-gemini", clock=now()),
    }
    if preview["problem"] and not args.json:
        raise Problem(preview["problem"])
    source = preview["source"]
    lines = [f"host: {preview['host']} (from {source['host']})",
             f"builder: {preview['builder']} (from {source['builder']})",
             f"reviewer: {preview['reviewer']} (from {source['reviewer']}"
             + ("; independent review required)" if preview["independent_required"] else ")")]
    lines += [f"skipped {s['provider']}: {s['reason']}" for s in preview["skipped"]]
    emit(args.json, preview, "\n".join(lines))
    if preview["problem"]:
        sys.exit(1)
