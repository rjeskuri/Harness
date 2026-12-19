"""Ticket start, stage/attempt recording, advance, loop runner, cloud, and cost commands (#787)."""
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

ROLE_STAGES = {"test-author": ("tests",), "test-breaker": ("breaker",), "coder": ("code", "fix", "ci"),
               "reviewer": ("review", "fix")}
STAGE_ROLES = {"tests": "test-author", "breaker": "test-breaker", "code": "coder", "fix": "coder", "ci": "coder",
               "review": "reviewer"}
PR_FIELDS = "number,url,createdAt,mergedAt,headRefName"
RUN_FIELDS = "databaseId,status,conclusion,createdAt,startedAt,updatedAt"

def cmd_start(repo, args):
    ticket = start_ticket(repo, args.number, args.venue, announce=True)
    context = board(repo, "show", args.number, "--markdown").rstrip("\n")
    data = {"number": ticket["number"], "branch": ticket["branch"], "worktree": ticket["worktree"],
            "tier": ticket["tier"], "previous_status": ticket["previous_status"], "waiting": ticket["waiting"],
            "answers": ticket["answers"], "context": context}
    if ticket["type"] == "ops":
        data.update(ops=True, before_dir=ticket["before_dir"], resume=False, pr=None)
        text = (f"Ops ticket: no branch or worktree; save the before-values in {ticket['before_dir']} before any "
                f"write.\n\n{context}")
    else:
        data["resume"], data["pr"] = resume_state(repo, ticket["branch"], ticket["worktree"])
        text = f"{ticket['worktree']}\n\n{context}"
    if data["resume"]:
        where = f"open PR #{data['pr']}" if data["pr"] else "commits and no open PR"
        text += f"\n\nResume: {ticket['branch']} already has {where}; pick up where it stopped, not at the tests."
    if ticket["waiting"]:
        text += f"\n\n#{ticket['number']} is status:needs-input with no answer yet; its status is unchanged."
    elif ticket["answers"]:
        bodies = [str(a.get("body") or "").strip() if isinstance(a, dict) else str(a) for a in ticket["answers"]]
        text += "\n\n## Answers\n\n" + "\n\n".join(b for b in bodies if b)
    emit(wants_json(args), data, text)


def cmd_cloud(repo, args):
    n = args.number
    until = exhausted_until(load_budgets()["cloud"])
    if until:
        raise Problem(f"the cloud budget is exhausted until {iso(until)}; nothing started. Run #{n} here with "
                      f"/harness:work {n}, or `harness-work budget reset cloud` once cloud sessions work again")
    unended = [r for r in load_runs() if r.get("ticket") == n and is_cloud(r) and not r.get("ended_at")
               and of_repo(r, repo)]
    if unended:
        raise Problem(f"#{n} already has a cloud run that has not ended: {unended[0].get('id')} "
                      f"({unended[0].get('url')}); follow it with harness-work runs --sweep")
    labels = issue_labels(repo, n)
    if "needs-local" in labels or "ops" in labels:
        what = "an ops ticket" if "ops" in labels else "labelled needs-local"
        raise Problem(f"#{n} is {what}: it needs this machine; run it here with /harness:work {n}")
    if "status:needs-input" in labels and not board_json(repo, "answers", n, "--json"):
        raise Problem(f"#{n} is status:needs-input with no answer since its question; nothing started. Answer it "
                      f"on the ticket, then run harness-work cloud {n} again")
    if shutil.which(claude_exe()) is None:
        raise Problem(f"claude not found ({claude_exe()}); nothing started")
    found = gh_json(repo, ["repo", "view", "--json", "nameWithOwner"])
    slug = found.get("nameWithOwner") if isinstance(found, dict) else None
    if not isinstance(slug, str) or "/" not in slug:
        raise Problem("gh repo view printed no owner/name; nothing started")
    file_env, foreign = settings_env(repo.main), other_project(repo.main)
    verify = (project_setting("CLAUDE_VERIFY_CMD", file_env, foreign)
              or project_setting("HARNESS_TEST_CMD", file_env, foreign))
    ticket = start_ticket(repo, n, "cloud")
    branch = ticket["branch"]
    pushed = git(ticket["worktree"], "push", "-u", "origin", branch)
    if pushed.returncode != 0:
        why = last_line(pushed.stderr) or f"exit {pushed.returncode}"
        raise Problem(f"git push of {branch} to origin failed ({why}); no cloud session launched")
    context = board(repo, "show", n, "--markdown")
    record = launch_cloud(repo, ticket, cloud_prompt(slug, ticket, verify, context))
    try:
        board(repo, "comment", n, "--body", f"Cloud session on {branch}: {record['url']}")
    except Problem as err:
        warn(f"#{n}: cannot comment the session URL on the ticket: {err}")
    emit(wants_json(args), record, f"#{n} cloud on {branch} ({record['url']})\nFollow it with `harness-work runs "
                                   f"--sweep`; once it is done, bring it home here with /harness:work {n}.")


def codex_ticket_route(cache, stage):
    if stage == "planner":
        return codex_planner_route()
    fields = cost.label_fields(ticket_marks(cache))
    risk = fields["risk"] or cache.get("risk")
    if stage == "review":
        return codex_review_route(risk)
    return codex_code_route(fields["type"] or cache.get("type"), fields["size"] or cache.get("size"), risk)


def gemini_ticket_route(cache, stage):
    fields = cost.label_fields(ticket_marks(cache))
    risk = fields["risk"] or cache.get("risk")
    if stage == "review":
        return gemini_review_route(risk)
    return gemini_code_route(fields["type"] or cache.get("type"), fields["size"] or cache.get("size"), risk)


def stage_route(repo, cache, stage):
    """(route tier, route effort, default tier) for `stage`: the route harness_lib.routing gives it from the cache's
    labels and the current settings (review_route for review, code_route for every other stage), and the tier an
    attempt without --tier ran at. That is the route's tier, except that a coding stage keeps a cached sonnet or opus
    (the effective tier harness-board wrote); a cached fable is the pre-#239 rubric's and yields to the route. A
    cache without labels routes from its cached tier (opus when it has none) as `harness-board tier` does
    (cached_code_route: a cached fable reads as opus xhigh, and the code settings still decide); the review stage
    reads it the same way without the code settings."""
    cached = cache.get("tier") if cache.get("tier") in TIERS else None
    labels = cache.get("labels")
    routing = load_routing(repo.main)
    for problem in routing["problems"]:
        warn(problem)
    if not isinstance(labels, list):
        route = cached_code_route(cached or DEFAULT_TIER, {} if stage == "review" else routing)
        return route["tier"], route["effort"], route["tier"]
    names = [x.get("name") if isinstance(x, dict) else x for x in labels]
    kind = cost.label_fields([x for x in names if isinstance(x, str)])
    if stage == "review":
        route = review_route(kind["risk"], routing)
    else:
        route = code_route(kind["type"], kind["size"], kind["risk"], routing)
        if cached in ("sonnet", "opus"):
            return route["tier"], route["effort"], cached
    return route["tier"], route["effort"], route["tier"]


def ticket_cache(repo, n):
    cache = read_cache(repo, n)
    if cache is None:
        raise Problem(f"no ticket cache for #{n} ({repo.ticket_path(n)}); run harness-work start {n} first")
    return cache


def selected_provider(repo, stage):
    """The provider selected for `stage` (providers.stage_provider: the reviewer for review, the builder for every
    other stage), Problem when the stage has no route."""
    provider, problem = providers.stage_provider(repo.main, stage, provider_hold,
                                                 gemini_checker=Path(here_dir()) / "harness-gemini", clock=now())
    if problem:
        raise Problem(problem)
    return provider


def selection_name(stage):
    return "the reviewer `driver --stage review` selects" if stage == "review" else "the builder"


def run_identity(repo, n, stage, args):
    """(provider, tier, effort, observed_model) of the completed role run `args.run` (#653), from its record
    (roles.load_role): its `driver`, its requested `model` and `effort`, and its own nonblank `observed_model`, else
    None. Problem, recording nothing, beside --tier or --effort, for a run that is missing, another ticket's, of a role
    that does not run `stage`, of another stage, not ended, or whose driver is not the provider selected for `stage`
    (selected_provider, #660: fix and ci are the builder's, so a reviewer's re-check of another family never records
    fix)."""
    rid = args.run
    if args.tier or args.effort:
        raise Problem("--run takes the run's model and effort from its record; drop --tier and --effort")
    record = roles.load_role(repo.key, rid)
    if record.get("ticket") != n:
        raise Problem(f"role run {rid} is for ticket {record.get('ticket')!r}, not #{n}")
    role, own = record.get("role"), record.get("stage")
    if stage not in ROLE_STAGES.get(role, ()):
        raise Problem(f"role run {rid} is a {role} run; it does not record the {stage} stage")
    if own and own != stage:
        raise Problem(f"role run {rid} ran the {own} stage, not {stage}")
    if not record.get("ended_at"):
        raise Problem(f"role run {rid} has not ended; `harness-work role wait {rid}` first")
    provider, tier = record.get("driver"), record.get("model")
    selected = selected_provider(repo, stage)
    if provider != selected:
        raise Problem(f"role run {rid} ran on {provider!r}, but {selection_name(stage)} runs the {stage} stage: "
                      f"{selected}; record it with --run of a {selected} {STAGE_ROLES[stage]} run")
    if not isinstance(tier, str) or not tier.strip():
        raise Problem(f"role run {rid} records no model")
    observed = record.get("observed_model")
    observed = observed.strip() if isinstance(observed, str) and observed.strip() else None
    return provider, tier, record.get("effort"), observed


def routed_identity(repo, cache, args):
    """(provider, tier, effort, None) of an attempt without --run: the stage's provider (selected_provider: the
    reviewer for review, the builder for every other stage) and its route, --tier and --effort overriding. A Codex
    stage takes codex_ticket_route whatever the Claude settings say; a Claude one stage_route. Problem when that
    provider is not the host's family (HARNESS_DRIVER as `driver` resolves it, #660): a mixed stage records only
    through --run, so the host never books its own work as another family's. ci is exempt: finish records its CI
    results without a run."""
    provider = selected_provider(repo, args.stage)
    host = drivers.resolve_driver(repo.main)["driver"]
    if provider != host and args.stage != "ci":
        role = STAGE_ROLES[args.stage]
        raise Problem(f"{selection_name(args.stage)} runs the {args.stage} stage of #{args.number}: {provider}, not "
                      f"this {host} host; run it as a {provider} {role} (`harness-work role start {role}`, then "
                      f"`role wait`) and record it with --run <that run's id>")
    codex = provider == "codex"
    gemini = provider == "gemini"
    allowed = (CODEX_CODER, CODEX_REVIEWER) if codex else (GEMINI_LADDER if gemini else TIERS)
    if args.tier and args.tier not in allowed:
        raise Problem(f"invalid tier {args.tier!r} for {provider}: choose from {', '.join(allowed)}")
    if codex:
        route = codex_ticket_route(cache, args.stage)
        route_tier = default_tier = route["tier"]
        route_effort = route["effort"]
    elif gemini:
        route = gemini_ticket_route(cache, args.stage)
        route_tier = default_tier = route["tier"]
        route_effort = route["effort"]
    else:
        route_tier, route_effort, default_tier = stage_route(repo, cache, args.stage)
    tier = args.tier or default_tier
    return provider, tier, args.effort or (route_effort if codex or tier == route_tier else None), None


def record_attempt(repo, cache, args):
    """Append args' attempt to ticket args.number's cache `cache`, write it and return the failure policy's answer
    as attempt's --json object. attempt and stage both record through here. The entry's identity is the role run's
    with --run (run_identity), else the stage's route (routed_identity)."""
    n = args.number
    if getattr(args, "run", None):
        provider, tier, effort, observed = run_identity(repo, n, args.stage, args)
    else:
        provider, tier, effort, observed = routed_identity(repo, cache, args)
    attempts = cache.get("attempts") if isinstance(cache.get("attempts"), list) else []
    entry = {"stage": args.stage, "tier": tier, "effort": effort, "result": args.result, "at": iso(now())}
    if provider in ("codex", "gemini"):
        entry["driver"] = provider
    entry.update(provider=provider, observed_model=observed)
    if getattr(args, "observed", None):       # finish (#635): the completed CI result this attempt records
        entry["observed"] = args.observed
    attempts.append(entry)
    cache["attempts"] = attempts
    write_json(repo.ticket_path(n), cache)
    return attempt_answer(n, attempts)


def entry_provider(entry):
    """The provider an attempt entry records; an entry from before #653 is Codex's when it carries `driver: codex`,
    else Claude's."""
    if entry.get("provider") in providers.PROVIDERS:
        return entry["provider"]
    return "codex" if entry.get("driver") == "codex" else "claude"


def attempt_answer(n, attempts):
    """attempt's --json answer for the last of `attempts`: the failure policy applied to its stage's run of
    consecutive fails ending with it, whichever provider ran each (fix: two rounds, never escalate; breaker: done),
    an escalation on the ladder of the provider that ran it."""
    entry = attempts[-1]
    stage, result, tier, effort = entry.get("stage"), entry.get("result"), entry.get("tier"), entry.get("effort")
    provider = entry_provider(entry)
    failures = 0
    for e in reversed([a for a in attempts if isinstance(a, dict) and a.get("stage") == stage]):
        if e.get("result") != "fail":
            break
        failures += 1
    action = cost.attempt_action(stage, result, failures)
    nxt = next_attempt_route(tier, effort, provider) if action == "escalate" else None
    if action == "escalate" and nxt is None:
        action = "park"
    next_tier, next_effort = nxt or (None, None)
    return {"number": n, "stage": stage, "result": result, "tier": tier, "effort": effort, "provider": provider,
            "observed_model": entry.get("observed_model"), "failures": failures, "action": action,
            "next_tier": next_tier, "next_effort": next_effort}


def answer_text(data):
    """attempt's text answer: `done`, `retry`, `escalate <tier> [<effort>]` or `park`."""
    return " ".join(x for x in (data["action"], data["next_tier"], data["next_effort"]) if x)


def cmd_attempt(repo, args):
    data = record_attempt(repo, ticket_cache(repo, args.number), args)
    emit(wants_json(args), data, answer_text(data))


def ticket_marks(cache):
    """The cache's label names and flags, plus `risk:<risk>` from its risk: where stage reads risk:high and
    no-tests."""
    labels = cache.get("labels") if isinstance(cache.get("labels"), list) else []
    flags = cache.get("flags") if isinstance(cache.get("flags"), list) else []
    marks = [x.get("name") if isinstance(x, dict) else x for x in labels] + flags
    if isinstance(cache.get("risk"), str):
        marks.append("risk:" + cache["risk"])
    return {m for m in marks if isinstance(m, str)}


def _in_ci_fix(cache):
    """True when the latest recorded `ci` attempt failed (a `finish` `ci-fix` loop is active)."""
    attempts = cache.get("attempts") if isinstance(cache.get("attempts"), list) else []
    for entry in reversed(attempts):
        if isinstance(entry, dict) and entry.get("stage") == "ci":
            return entry.get("result") == "fail"
    return False


def _run_failed(repo, args):
    """True when `--run` names an ended role run whose outcome was not `ok`."""
    rid = getattr(args, "run", None)
    if not rid:
        return False
    try:
        record = roles.load_role(repo.key, rid)
    except Problem:
        return False
    return bool(record.get("ended_at")) and record.get("outcome") != "ok"


def stage_refusal(n, stage, result, marks, found, *, ci_fix=False, run_failed=False):
    """Why `stage` must not record this attempt, or None. `found` is the latest review round's blocking count
    (None without a round), read for review and fix only."""
    if stage in ("tests", "breaker") and "no-tests" in marks:
        return f"#{n} is flagged no-tests; it has no {stage} stage"
    if stage == "breaker" and "risk:high" not in marks:
        return f"#{n} is not risk:high; the breaker runs only on risk:high tickets"
    if stage not in ("review", "fix"):
        return None
    if found is None:
        return f"no review round recorded for #{n}; run harness-pr findings first"
    if stage == "fix" and result == "fail" and found == 0 and (ci_fix or run_failed):
        return None
    if stage == "fix" and (result == "pass") == (found > 0):
        findings = f"{found} blocking finding" + ("" if found == 1 else "s")
        return (f"fix {result} on #{n}: its latest review round has {findings}; "
                f"fix {result} needs {'none' if result == 'pass' else 'at least one'}")
    return None


def next_step(data, marks, found, breaker_required):
    """The work loop's step after the attempt `data`: the same stage on retry or escalate, park, or the
    stage done leads to (a breaker failure is done: code, with the gaps as requirements)."""
    stage, action = data["stage"], data["action"]
    if action == "park":
        return "park"
    if action != "done":
        return stage
    if stage in ("review", "fix"):
        return "fix" if found else "ci"
    high = "risk:high" in marks
    return {"tests": "breaker" if high and breaker_required else "code", "breaker": "code", "code": "review",
            "ci": "ready"}[stage]


def cmd_stage(repo, args):
    n = args.number
    cache = ticket_cache(repo, n)
    marks = ticket_marks(cache)
    if args.breaker_required and (args.stage != "tests" or "risk:high" not in marks):
        raise Problem("--breaker-required is for the tests stage of a risk:high ticket")
    found = None
    if args.stage in ("review", "fix"):
        rnd = reviews.latest_round(repo.key, n)
        found = None if rnd is None else len(reviews.blocking(rnd))
    why = stage_refusal(
        n,
        args.stage,
        args.result,
        marks,
        found,
        ci_fix=_in_ci_fix(cache),
        run_failed=_run_failed(repo, args),
    )
    if why:
        raise Problem(why)
    data = record_attempt(repo, cache, args)
    worktree = cache.get("worktree")
    if args.stage == "code" and args.result == "pass" and worktree and os.path.isdir(worktree):
        commit = git(worktree, "show", "--no-show-signature", "-s", "--format=%H %cI", "HEAD")
        if commit.returncode == 0:
            fields = commit.stdout.strip().split()
            if len(fields) == 2:
                try:
                    timeline.remember(repo.key, n, "coder commit", fields[0], fields[1])
                except OSError as err:
                    warn(f"could not record commit time: {err}")
    data["next"] = next_step(data, marks, found, args.breaker_required)
    emit(wants_json(args), data, f"{answer_text(data)}\nnext: {data['next']}")


def _advance_route(repo, cache, to_stage, *, dry_run=False):
    """Resolve (provider, tier, effort) for `advance`'s target stage."""
    try:
        provider = selected_provider(repo, to_stage)
    except Problem:
        if not dry_run:
            raise
        provider = drivers.resolve_driver(repo.main)["driver"]
    if provider == "codex":
        route = codex_ticket_route(cache, to_stage)
        return provider, route["tier"], route["effort"]
    if provider == "gemini":
        route = gemini_ticket_route(cache, to_stage)
        return provider, route["tier"], route["effort"]
    route_tier, route_effort, default_tier = stage_route(repo, cache, to_stage)
    return provider, default_tier, route_effort if default_tier == route_tier else None


def cmd_advance(repo, args):
    n = args.number
    cache = ticket_cache(repo, n)
    worktree = cache.get("worktree")
    if not worktree or not os.path.isdir(worktree):
        raise Problem(f"no worktree for #{n} ({worktree or 'unset'}); run harness-work start {n} first")
    head_run = git(worktree, "rev-parse", "HEAD")
    if head_run.returncode != 0:
        raise Problem(f"cannot read HEAD in {worktree}: {last_line(head_run.stderr)}")
    head = head_run.stdout.strip()
    dirty_run = git(worktree, "status", "--porcelain")
    dirty = dirty_run.returncode != 0 or bool(dirty_run.stdout.strip())
    branch = cache.get("branch") or ""
    slug = branch.replace("/", "-") if branch else ""
    red_path = harness_home("repos", repo.key, "red", slug + ".json") if slug else None
    red_record = read_json(red_path) if red_path and os.path.isfile(red_path) else None
    existing = roles.roles_of(repo.key, n, strict=False, worktree=os.path.realpath(worktree))

    attempts = cache.get("attempts") if isinstance(cache.get("attempts"), list) else []
    latest = attempts[-1] if attempts and isinstance(attempts[-1], dict) else {}
    from_stage = latest.get("stage")
    marks = ticket_marks(cache)
    if from_stage == "tests" and args.breaker_required and "risk:high" in marks:
        to_stage = "breaker"
    else:
        to_stage = loop_runner.ADVANCE_TRANSITIONS.get(from_stage, ("code", "coder"))[0]
    provider, tier, effort = _advance_route(repo, cache, to_stage, dry_run=args.dry_run)

    def _launch_role(*, role, ticket, stage, brief_file, head, provider, tier, effort):
        launch_brief = brief_file
        bundle_path = None
        if role == "reviewer" and provider in ("gemini", "claude"):
            bundle_path, launch_brief = loop_runner.prepare_review_bundle(
                repo.main,
                worktree,
                harness_home("repos", repo.key),
                ticket=ticket,
                stage=stage,
                head=head,
                brief_file=brief_file,
            )
        cmd = [
            sibling("harness-work"), "role", "start", role,
            "--ticket", str(ticket),
            "--stage", stage,
            "--brief-file", launch_brief,
            "--head", head,
            "--json",
        ]
        if bundle_path:
            cmd += ["--bundle", bundle_path]
        if tier:
            cmd += ["--model", tier]
        if effort and provider != "gemini":
            cmd += ["--effort", effort]
        if provider:
            cmd += ["--driver", provider]
        env = dict(os.environ, CLAUDE_PROJECT_DIR=repo.main)
        done = run(cmd, cwd=repo.main, env=env, timeout=TOOL_TIMEOUT)
        try:
            data = json.loads(done.stdout)
        except ValueError:
            data = None
        if done.returncode != 0 or not isinstance(data, dict) or not data.get("id"):
            raise Problem(f"harness-work role start {role}: {last_line(done.stderr) or f'exit {done.returncode}'}")
        return data

    result = loop_runner.advance_ticket(
        n,
        cache=cache,
        worktree=worktree,
        state_dir=harness_home("repos", repo.key),
        head=head,
        dirty=dirty,
        red_record=red_record,
        red_record_path=red_path,
        existing_roles=existing,
        provider=provider,
        tier=tier,
        effort=effort,
        launch_fn=_launch_role,
        dry_run=args.dry_run,
        breaker_required=args.breaker_required,
    )
    status = "reused" if result["reused"] else ("dry-run" if result["dry_run"] else "launched")
    text = (f"#{n} {result['from_stage']} -> {result['to_stage']} ({result['role']}, {status}): "
            f"run={result['run_id']} head={result['head'][:7]} brief={result['brief_file']}")
    emit(wants_json(args), result, text)


def cmd_run(repo, args):
    deps = loop_runner.CliLoopDeps(repo.main, here_dir(), driver=args.driver)
    result = loop_runner.run_ticket_loop(
        args.number,
        deps=deps,
        state_dir=harness_home("repos", repo.key),
        driver=args.driver,
    )
    text = f"#{args.number}: {result['outcome']}" + (f" (PR #{result['pr']})" if result.get("pr") else "")
    emit(wants_json(args), result, text)
    code = int(result.get("exit_code") or 0)
    if code:
        sys.exit(code)


def gh_part(repo, args, shape, fetch=None):
    """gh's JSON for one part of the cost record (with `fetch`, what fetch() reads in place of the gh call `args`,
    which still names it), or None with one warning line naming the call when gh fails or prints something other
    than a `shape`."""
    try:
        data = gh_json(repo, args) if fetch is None else fetch()
    except Problem as err:
        warn(str(err))
        return None
    if not isinstance(data, shape):
        warn(f"gh {' '.join(args[:2])} printed no {'list' if shape is list else 'object'}")
        return None
    return data


def cost_extras(repo, record, cache, workers):
    """Fill the record's gh-backed parts in place: the PR (--pr, else the branch's), its lines, its CI runs, the
    ticket's needs-input count, the elapsed times and the labels the cache lacks. A failed call leaves its part
    null."""
    n, pr = record["ticket"], record["pr"]
    branch = cache.get("branch") if cache and isinstance(cache.get("branch"), str) else None
    info = None
    runs = []
    if pr is not None:
        info = gh_part(repo, ["pr", "view", str(pr), "--json", PR_FIELDS], dict)
    elif branch:
        found = gh_part(repo, ["pr", "list", "--head", branch], list, lambda: issues(repo).pulls(branch, "all", 10))
        info = cost.pick_pr(found)
        pr = record["pr"] = info["number"] if info else None
    info = info or {}
    if pr is not None:
        file_env = settings_env(repo.main, ("settings.json",))
        globs = [patterns(setting(name, file_env) or default) for name, default in
                 (("HARNESS_TEST_PATTERNS", DEFAULT_TEST_PATTERNS), ("HARNESS_SOURCE_EXEMPT", DEFAULT_SOURCE_EXEMPT))]
        pages = gh_part(repo, ["api", f"repos/{{owner}}/{{repo}}/pulls/{pr}/files?per_page=100", "--paginate",
                               "--slurp"], list)
        if pages is not None:
            record["lines"] = cost.line_counts(pages, *globs)
        head = info.get("headRefName") if isinstance(info.get("headRefName"), str) else branch
        if head:
            runs = gh_part(repo, ["run", "list", "--branch", head, "--json", RUN_FIELDS, "--limit", "100"], list)
            if runs is not None:
                record["ci"] = cost.ci_summary(runs)
    issue = gh_part(repo, ["issue", "view", str(n)], dict, lambda: issues(repo).view(n, "comments,labels"))
    comments = issue.get("comments") if issue and isinstance(issue.get("comments"), list) else None
    if issue is not None:
        record["needs_input"] = cost.needs_input_count(comments)
        labels = issue.get("labels") if isinstance(issue.get("labels"), list) else []
        names = [x.get("name") if isinstance(x, dict) else x for x in labels]
        for key, value in cost.label_fields([x for x in names if isinstance(x, str)]).items():
            if record[key] is None:
                record[key] = value
    started = (cache.get("started_at") if cache else None) or cost.started_from_comments(comments)
    ready = cost.ready_from_comments(comments, pr) if pr is not None else None
    landed = info.get("mergedAt") or None
    record["elapsed"] = cost.elapsed(started, info.get("createdAt") or None, ready, landed)
    record["landed_at"] = landed
    record["timeline"] = timeline.collect(repo.key, n, record["elapsed"] or {}, reviews.load_rounds(repo.key, n),
                                          runs or [], workers)


def cmd_cost(repo, args):
    """Ticket N's tokens and model time per stage and model, from transcripts and run logs.
    Save cost/<N>.json (replacing an earlier record) and print text, --json or --markdown."""
    n = args.number
    if args.landed_by not in (None,) + cost.LANDED_BY:
        raise Problem(f"--landed-by must be {' or '.join(cost.LANDED_BY)}, not {args.landed_by!r}")
    path = repo.cost_path(n)
    landed_by = args.landed_by
    if landed_by is None:       # a run without the flag keeps who landed it, as the saved record says
        saved = read_json(path)
        landed_by = saved.get("landed_by") if isinstance(saved, dict) else None
        landed_by = landed_by if landed_by in cost.LANDED_BY else None
    workers = [r for r in load_runs(ticket=n) if r.get("ticket") == n and of_repo(r, repo)]
    role_runs = roles.roles_of(repo.key, n, strict=False)
    usage = cost.ticket_usage(repo.main, n, runs=workers, role_runs=role_runs)
    cache = read_cache(repo, n)
    record = cost.build_record(n, repo.main, usage, cache, args.pr, iso(now()), landed_by)
    cost_extras(repo, record, cache, workers)
    write_json(path, record)
    if args.markdown:
        print(cost.render_markdown(record))
    else:
        emit(wants_json(args), record, f"{cost.render_text(record)}\nSaved {path}")
