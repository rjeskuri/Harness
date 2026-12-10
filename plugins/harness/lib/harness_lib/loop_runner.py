"""Deterministic Python ticket loop runner and routine stage handoff (`#696`, `#782`, `#538`).

Powers two `harness-work` subcommands without LLM orchestrator turns:
- `harness-work advance N`: validates clean worktree, unchanged HEAD, current red proof, and role
  records, then assembles a bounded role brief and launches (or reconciles) the next routed role
  for routine `tests`/`breaker` -> `code` and `code` -> `review` handoffs.
- `harness-work run N`: executes the full ticket state machine (`start -> tests -> red -> code ->
  local tests -> PR -> review/fix -> finish`) with crash-safe checkpoint persistence at
  `<state_dir>/tickets/<N>.loop.json`, AST context pre-packing (`context_pack`), asymmetric stage
  routing (`routing.stage_route`), and the `#538` pre-review red-CI / red-test gate that prevents
  wasted reviewer re-checks on broken fix commits.

Standard library only; Python 3.9+ compatible; stateless module-level design.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from harness_lib import context_pack, drivers, epic_contracts, provider_failover, redproof, roles, routing, snapshot
from harness_lib.cli import Problem
from harness_lib.text import last_line, read_json, write_json

BRIEF_CHAR_LIMIT = 24000
EXIT_CODES = {
    "landed": 0,
    "manual-land": 9,
    "needs-input": 1,
    "park": 1,
}
ADVANCE_TRANSITIONS = {
    "tests": ("code", "coder"),
    "breaker": ("code", "coder"),
    "code": ("review", "reviewer"),
}
NEEDS_INPUT_RE = re.compile(r"(?im)^\s*Needs\s+input\s*:\s*(.+?)\s*$")
MAX_FIX_LOOPS = 6
MAX_FINISH_LOOPS = 4


def _now_iso() -> str:
    return os.environ.get("HARNESS_NOW") or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _checkpoint_path(state_dir: str | Path, ticket: int) -> Path:
    return Path(state_dir) / "tickets" / f"{ticket}.loop.json"


def _default_checkpoint(ticket: int) -> dict:
    return {
        "ticket": ticket,
        "outcome": None,
        "exit_code": None,
        "pr": None,
        "driver": None,
        "completed": {},
        "in_flight": None,
        "handoffs": {},
        "findings_rounds": {},
        "pending_findings": None,
        "finish": None,
        "updated_at": None,
    }


def load_checkpoint(state_dir: str | Path, ticket: int) -> dict:
    path = _checkpoint_path(state_dir, ticket)
    data = read_json(path) if path.exists() else None
    base = _default_checkpoint(ticket)
    if isinstance(data, dict) and data.get("ticket") == ticket:
        for key in base:
            if key in data:
                base[key] = data[key]
    return base


def save_checkpoint(state_dir: str | Path, ticket: int, state: dict) -> Path:
    path = _checkpoint_path(state_dir, ticket)
    payload = dict(state)
    payload["ticket"] = ticket
    payload["updated_at"] = _now_iso()
    write_json(path, payload, prefix=".loop-")
    return path


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    suffix = "\n...[truncated]\n"
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)] + suffix


def extract_needs_input(text: str) -> str | None:
    if not isinstance(text, str) or not text:
        return None
    match = NEEDS_INPUT_RE.search(text)
    if not match:
        return None
    question = match.group(1).strip()
    return question or None


def assemble_role_brief(
    ticket: int,
    *,
    role: str,
    stage: str,
    head: str,
    context: str = "",
    test_files: list[str] | None = None,
    evidence: str = "",
    findings: list[dict] | None = None,
    ci_logs: list[dict] | None = None,
    worktree: str | None = None,
    target_files: list[str] | None = None,
    state_dir: str | Path | None = None,
    epic_number: int | None = None,
    epic_body: str = "",
    max_chars: int = BRIEF_CHAR_LIMIT,
) -> str:
    """Build a bounded, deterministic role brief under `max_chars`."""
    sections = [
        f"# Ticket #{ticket} — {role} ({stage})",
        f"HEAD: {head}",
    ]
    if test_files:
        lines = "\n".join(f"- {p}" for p in test_files)
        sections.append(f"## Test files\n{lines}")
    if findings:
        items = []
        for item in findings:
            if not isinstance(item, dict):
                continue
            loc = f"{item.get('path') or '(file)'}:{item.get('line') or '?'}"
            sev = item.get("severity") or "medium"
            body = " ".join(str(item.get("body") or "").split())
            items.append(f"- [{sev}] {loc}: {body}")
        if items:
            sections.append("## Blocking findings\n" + "\n".join(items))
    if ci_logs:
        logs = []
        for entry in ci_logs:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name") or "check"
            tail = str(entry.get("tail") or "").strip()
            logs.append(f"### {name}\n{_truncate(tail, 2000)}")
        if logs:
            sections.append("## Failing CI / test logs\n" + "\n".join(logs))
    if evidence:
        sections.append(f"## Evidence\n{_truncate(evidence.strip(), 3000)}")

    fixed = "\n\n".join(sections)
    remaining = max_chars - len(fixed) - 4

    if context and remaining > 200:
        ctx_budget = min(remaining, 8000)
        ctx_block = "## Ticket context\n" + _truncate(context.strip(), ctx_budget - 20)
        fixed = fixed + "\n\n" + ctx_block
        remaining = max_chars - len(fixed) - 4

    if worktree and state_dir and remaining > 300:
        try:
            epic_bundle = epic_contracts.collect_epic_context(
                worktree,
                state_dir,
                ticket,
                epic_number=epic_number,
                epic_body=epic_body,
            )
            epic_md = epic_contracts.render_epic_context(epic_bundle, max_chars=min(remaining - 16, 4000))
            if epic_md:
                fixed = fixed + "\n\n" + epic_md
                remaining = max_chars - len(fixed) - 4
        except Exception:
            pass

    if worktree and target_files and remaining > 400:
        try:
            pack = context_pack.build_context_pack(
                worktree,
                target_files,
                max_chars=min(remaining - 32, 12000),
            )
            rendered = pack.get("rendered") if isinstance(pack, dict) else ""
            if rendered:
                fixed = fixed + "\n\n## Context pack\n" + _truncate(rendered, remaining - 24)
        except Exception:
            pass

    return _truncate(fixed, max_chars)


def _write_brief(state_dir: str | Path, ticket: int, stage: str, tag: str, text: str) -> Path:
    safe_tag = re.sub(r"[^A-Za-z0-9_.-]+", "-", tag)[:40] or "brief"
    path = Path(state_dir) / "briefs" / f"t-{ticket}-{stage}-{safe_tag}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _cache_context(cache: dict) -> str:
    parts = []
    if cache.get("title"):
        parts.append(f"Title: {cache['title']}")
    sections = cache.get("sections")
    if isinstance(sections, dict):
        for key, value in sections.items():
            if isinstance(value, list):
                body = "\n".join(str(x) for x in value)
            else:
                body = str(value or "")
            if body.strip():
                parts.append(f"### {key}\n{body.strip()}")
    return "\n\n".join(parts)


def _cache_marks(cache: dict) -> set[str]:
    labels = cache.get("labels") if isinstance(cache.get("labels"), list) else []
    flags = cache.get("flags") if isinstance(cache.get("flags"), list) else []
    marks = [x.get("name") if isinstance(x, dict) else x for x in labels] + list(flags)
    if isinstance(cache.get("risk"), str):
        marks.append("risk:" + cache["risk"])
    return {m for m in marks if isinstance(m, str)}


def advance_ticket(
    ticket: int,
    *,
    cache: dict,
    worktree: str,
    state_dir: str | Path,
    head: str,
    dirty: bool,
    red_record: dict | None,
    red_record_path: str | None,
    existing_roles: list[dict],
    provider: str,
    tier: str | None,
    effort: str | None,
    launch_fn=None,
    dry_run: bool = False,
    breaker_required: bool = False,
) -> dict:
    """Validate completed stage evidence and launch or reconcile the next routed role (`#696`)."""
    if not head or not isinstance(head, str):
        raise Problem(f"cannot determine HEAD for #{ticket} in {worktree}")
    if dirty:
        raise Problem(f"worktree {worktree} is dirty; commit or clean changes before advancing #{ticket}")

    attempts = cache.get("attempts") if isinstance(cache.get("attempts"), list) else []
    if not attempts:
        raise Problem(f"#{ticket} has no recorded stage attempts to advance from")
    latest = attempts[-1]
    if not isinstance(latest, dict) or latest.get("result") != "pass":
        st = latest.get("stage") if isinstance(latest, dict) else None
        res = latest.get("result") if isinstance(latest, dict) else None
        raise Problem(f"#{ticket} latest stage is {st}/{res}; only passed tests/breaker/code stages can advance")

    from_stage = latest.get("stage")
    if from_stage not in ADVANCE_TRANSITIONS:
        raise Problem(
            f"#{ticket} stage {from_stage!r} is not a routine advance handoff (expected tests, breaker, or code)"
        )

    marks = _cache_marks(cache)
    if from_stage == "tests" and breaker_required and "risk:high" in marks:
        to_stage, role = "breaker", "test-breaker"
    else:
        to_stage, role = ADVANCE_TRANSITIONS[from_stage]

    # Verify HEAD has not moved since the completed stage's recorded role commit.
    role_by_id = {r.get("id"): r for r in existing_roles if isinstance(r, dict) and r.get("id")}
    recorded_run = latest.get("run")
    if recorded_run:
        rec = role_by_id.get(recorded_run)
        if rec is None:
            raise Problem(f"recorded run {recorded_run} for #{ticket} ({from_stage}) is missing")
        rec_commit = rec.get("commit") or rec.get("head")
        if rec_commit and rec_commit != head:
            raise Problem(
                f"HEAD {head[:7]} moved since recorded {from_stage} run {recorded_run} ({rec_commit[:7]})"
            )
    else:
        prior_stage_roles = [
            r for r in existing_roles
            if isinstance(r, dict)
            and r.get("ticket") == ticket
            and r.get("stage") == from_stage
            and r.get("ended_at")
            and r.get("outcome") == "ok"
        ]
        if prior_stage_roles:
            newest = prior_stage_roles[-1]
            rec_commit = newest.get("commit") or newest.get("head")
            if rec_commit and rec_commit != head:
                raise Problem(
                    f"HEAD {head[:7]} moved since completed {from_stage} role {newest['id']} ({rec_commit[:7]})"
                )

    # For tests -> code/breaker, verify current red proof unless flagged no-tests.
    test_files: list[str] = []
    red_evidence = ""
    if from_stage == "tests" and "no-tests" not in marks:
        if not isinstance(red_record, dict) or not red_record_path:
            raise Problem(f"missing red proof for #{ticket}; run harness-red check before advancing")
        if not redproof.record_current(worktree, red_record, red_record_path):
            raise Problem(f"red proof for #{ticket} is stale for HEAD {head[:7]}; run harness-red reprove")
        test_files = [f for f in (red_record.get("test_files") or []) if isinstance(f, str)]
        red_evidence = str(red_record.get("tail") or "")
    elif isinstance(red_record, dict):
        test_files = [f for f in (red_record.get("test_files") or []) if isinstance(f, str)]

    # Check existing role records for target (ticket, to_stage, role) for conflicts or reconciliation.
    matching = [
        r for r in existing_roles
        if isinstance(r, dict)
        and r.get("ticket") == ticket
        and r.get("stage") == to_stage
        and r.get("role") == role
    ]
    active = [r for r in matching if not r.get("ended_at")]
    if len(active) > 1:
        raise Problem(f"conflicting active {role} runs for #{ticket} ({to_stage}): {len(active)} live records")
    if len(active) == 1:
        existing = active[0]
        ex_head = existing.get("head")
        if ex_head and ex_head != head:
            raise Problem(
                f"active {role} run {existing['id']} is pinned to {ex_head[:7]}, not HEAD {head[:7]}"
            )
        brief_file = existing.get("brief_file")
        if not brief_file or not os.path.isfile(brief_file):
            brief_text = assemble_role_brief(
                ticket,
                role=role,
                stage=to_stage,
                head=head,
                context=_cache_context(cache),
                test_files=test_files,
                evidence=red_evidence,
                worktree=worktree,
                target_files=test_files,
                state_dir=state_dir,
            )
            brief_file = str(_write_brief(state_dir, ticket, to_stage, head[:12], brief_text))
        return {
            "ticket": ticket,
            "from_stage": from_stage,
            "to_stage": to_stage,
            "role": role,
            "head": head,
            "provider": existing.get("driver") or provider,
            "tier": existing.get("model") or tier,
            "effort": existing.get("effort") if existing.get("effort") is not None else effort,
            "run_id": existing["id"],
            "brief_file": brief_file,
            "reused": True,
            "dry_run": dry_run,
        }

    # Check persisted checkpoint handoffs for replay idempotency (never let a dry-run suppress a real launch).
    cp = load_checkpoint(state_dir, ticket)
    handoffs = cp.get("handoffs") if isinstance(cp.get("handoffs"), dict) else {}
    handoff_key = f"{from_stage}:{to_stage}:{head}"
    prior = handoffs.get(handoff_key)
    if isinstance(prior, dict) and prior.get("run_id") and (dry_run or not prior.get("dry_run")):
        brief_file = prior.get("brief_file")
        if not brief_file or not os.path.isfile(brief_file):
            brief_text = assemble_role_brief(
                ticket,
                role=role,
                stage=to_stage,
                head=head,
                context=_cache_context(cache),
                test_files=test_files,
                evidence=red_evidence,
                worktree=worktree,
                target_files=test_files,
                state_dir=state_dir,
            )
            brief_file = str(_write_brief(state_dir, ticket, to_stage, head[:12], brief_text))
            prior["brief_file"] = brief_file
            handoffs[handoff_key] = prior
            cp["handoffs"] = handoffs
            save_checkpoint(state_dir, ticket, cp)
        return dict(prior, reused=True, dry_run=dry_run)

    # Also reconcile an already-completed role run at this exact head.
    completed_same = [
        r for r in matching
        if r.get("ended_at") and r.get("head") == head and r.get("outcome") == "ok"
    ]
    if len(completed_same) > 1:
        raise Problem(f"ambiguous completed {role} runs for #{ticket} ({to_stage}) at {head[:7]}")
    if len(completed_same) == 1:
        existing = completed_same[0]
        brief_file = existing.get("brief_file")
        if not brief_file or not os.path.isfile(brief_file):
            brief_text = assemble_role_brief(
                ticket,
                role=role,
                stage=to_stage,
                head=head,
                context=_cache_context(cache),
                test_files=test_files,
                evidence=red_evidence,
                worktree=worktree,
                target_files=test_files,
                state_dir=state_dir,
            )
            brief_file = str(_write_brief(state_dir, ticket, to_stage, head[:12], brief_text))
        return {
            "ticket": ticket,
            "from_stage": from_stage,
            "to_stage": to_stage,
            "role": role,
            "head": head,
            "provider": existing.get("driver") or provider,
            "tier": existing.get("model") or tier,
            "effort": existing.get("effort") if existing.get("effort") is not None else effort,
            "run_id": existing["id"],
            "brief_file": brief_file,
            "reused": True,
            "dry_run": dry_run,
        }

    # Assemble bounded brief and launch (or dry-run record).
    brief_text = assemble_role_brief(
        ticket,
        role=role,
        stage=to_stage,
        head=head,
        context=_cache_context(cache),
        test_files=test_files,
        evidence=red_evidence,
        worktree=worktree,
        target_files=test_files,
    )
    brief_path = _write_brief(state_dir, ticket, to_stage, head[:12], brief_text)

    if dry_run:
        run_id = roles.new_role_id(ticket, role)
    else:
        if launch_fn is None:
            raise Problem(f"no role launcher supplied for advancing #{ticket} to {to_stage}")
        launched = launch_fn(
            role=role,
            ticket=ticket,
            stage=to_stage,
            brief_file=str(brief_path),
            head=head,
            provider=provider,
            tier=tier,
            effort=effort,
        )
        run_id = launched.get("id") if isinstance(launched, dict) else str(launched)
        if not run_id:
            raise Problem(f"role launcher returned no run id for #{ticket} ({to_stage})")

    result = {
        "ticket": ticket,
        "from_stage": from_stage,
        "to_stage": to_stage,
        "role": role,
        "head": head,
        "provider": provider,
        "tier": tier,
        "effort": effort,
        "run_id": run_id,
        "brief_file": str(brief_path),
        "reused": False,
        "dry_run": dry_run,
    }
    handoffs[handoff_key] = dict(result)
    cp["handoffs"] = handoffs
    save_checkpoint(state_dir, ticket, cp)
    return result


def _terminal(state_dir: str | Path, ticket: int, cp: dict, outcome: str, **extra) -> dict:
    code = EXIT_CODES.get(outcome, 1)
    cp["outcome"] = outcome
    cp["exit_code"] = code
    cp["in_flight"] = None
    for key, val in extra.items():
        if key in ("pr", "finish", "reason", "question"):
            cp[key] = val
    save_checkpoint(state_dir, ticket, cp)
    out = {
        "ticket": ticket,
        "outcome": outcome,
        "exit_code": code,
        "pr": cp.get("pr"),
    }
    out.update(extra)
    return out


def _stage_route(stage: str, size: str, risk: str, driver: str, attempt: int,
                 override_tier: str | None = None, override_effort: str | None = None) -> tuple[str | None, str | None]:
    if override_tier is not None:
        return override_tier, override_effort
    try:
        route = routing.stage_route(stage, "task", size, risk, driver=driver, attempt=attempt)
        return route.get("tier"), route.get("effort")
    except Exception:
        return None, None


def _try_failover(deps, active_driver: str, stage: str, reason: str,
                  state_dir: str | Path, ticket: int, cp: dict) -> tuple[str | None, dict | None]:
    """Attempt cross-CLI failover on `usage-limit` (#786); returns (next_driver, decision)."""
    fn = getattr(deps, "failover_provider", None)
    if fn is None:
        return None, None
    decision = fn(active_driver, stage, reason)
    if isinstance(decision, dict) and decision.get("action") == "failover" and decision.get("to_provider"):
        nxt = str(decision["to_provider"])
        cp["driver"] = nxt
        save_checkpoint(state_dir, ticket, cp)
        return nxt, decision
    return None, decision if isinstance(decision, dict) else None


def run_ticket_loop(
    ticket: int,
    *,
    deps,
    state_dir: str | Path,
    driver: str | None = None,
) -> dict:
    """Execute the deterministic ticket loop with crash-safe checkpoint resume (`#782`, `#538`)."""
    cp = load_checkpoint(state_dir, ticket)
    if cp.get("outcome") in ("landed", "manual-land", "park"):
        return {
            "ticket": ticket,
            "outcome": cp["outcome"],
            "exit_code": cp.get("exit_code", EXIT_CODES.get(cp["outcome"], 1)),
            "pr": cp.get("pr"),
            "finish": cp.get("finish"),
        }

    info = deps.start_ticket(ticket)
    wt = info["worktree"]
    risk = info.get("risk") or "low"
    size = info.get("size") or "M"
    flags = set(info.get("flags") or ())
    context = info.get("context") or ""
    active_driver = driver or cp.get("driver") or "claude"
    cp["driver"] = active_driver
    if info.get("pr") and not cp.get("pr"):
        cp["pr"] = info["pr"]
    save_checkpoint(state_dir, ticket, cp)

    if info.get("waiting") and not info.get("answers"):
        return _terminal(state_dir, ticket, cp, "needs-input", reason="waiting for owner answer")

    completed = cp.get("completed") if isinstance(cp.get("completed"), dict) else {}
    cp["completed"] = completed

    # --------------------------------------------------------- Stage 1: tests + red proof
    if "no-tests" not in flags and "tests" not in completed:
        attempt = 1
        override_tier, override_effort = None, None
        extra_evidence = ""
        while True:
            head = deps.current_head(wt)
            in_flight = cp.get("in_flight")
            if (
                isinstance(in_flight, dict)
                and in_flight.get("role") == "test-author"
                and in_flight.get("stage") == "tests"
                and in_flight.get("base_head")
                and head != in_flight["base_head"]
                and deps.is_clean(wt)
            ):
                cp["in_flight"] = None
                save_checkpoint(state_dir, ticket, cp)
            else:
                tier, effort = _stage_route("tests", size, risk, active_driver, attempt, override_tier, override_effort)
                brief = assemble_role_brief(
                    ticket,
                    role="test-author",
                    stage="tests",
                    head=head,
                    context=context,
                    evidence=extra_evidence,
                    worktree=wt,
                    state_dir=state_dir,
                )
                brief_file = str(_write_brief(state_dir, ticket, "tests", f"a{attempt}-{head[:8]}", brief))
                cp["in_flight"] = {"role": "test-author", "stage": "tests", "base_head": head}
                save_checkpoint(state_dir, ticket, cp)
                res = deps.run_role(
                    "test-author",
                    ticket=ticket,
                    stage="tests",
                    brief_file=brief_file,
                    head=head,
                    tier=tier,
                    effort=effort,
                )
                cp["in_flight"] = None
                save_checkpoint(state_dir, ticket, cp)
                question = extract_needs_input(res.get("output") or "")
                if question:
                    deps.post_needs_input(ticket, question, res.get("output") or "")
                    return _terminal(state_dir, ticket, cp, "needs-input", question=question)
                if res.get("outcome") == "usage-limit":
                    nxt, _ = _try_failover(deps, active_driver, "tests", res.get("output") or "usage-limit",
                                           state_dir, ticket, cp)
                    if nxt:
                        active_driver = nxt
                        continue
                    reason = f"tests stage hit usage-limit on {active_driver} with no ready failover provider"
                    deps.park_ticket(ticket, reason, res.get("output") or "")
                    return _terminal(state_dir, ticket, cp, "park", reason=reason)
                if res.get("outcome") != "ok":
                    ans = deps.record_stage(ticket, "tests", "fail", run_id=res.get("id"))
                    if ans.get("action") == "park":
                        reason = f"tests stage exhausted: {last_line(res.get('output') or '') or res.get('outcome')}"
                        deps.park_ticket(ticket, reason, res.get("output") or "")
                        return _terminal(state_dir, ticket, cp, "park", reason=reason)
                    override_tier, override_effort = ans.get("next_tier"), ans.get("next_effort")
                    extra_evidence = str(res.get("output") or "")
                    attempt += 1
                    continue

            red = deps.red_check(wt)
            if not red.get("ok"):
                ans = deps.record_stage(ticket, "tests", "fail")
                if ans.get("action") == "park":
                    reason = f"tests stage failed red proof: {red.get('error') or red.get('kind') or 'not red'}"
                    deps.park_ticket(ticket, reason, json.dumps(red))
                    return _terminal(state_dir, ticket, cp, "park", reason=reason)
                override_tier, override_effort = ans.get("next_tier"), ans.get("next_effort")
                extra_evidence = f"Red check failed: {json.dumps(red)}"
                attempt += 1
                continue

            deps.record_stage(ticket, "tests", "pass")
            completed["tests"] = {
                "head": deps.current_head(wt),
                "test_files": list(red.get("test_files") or []),
            }
            save_checkpoint(state_dir, ticket, cp)
            break

    test_files = list((completed.get("tests") or {}).get("test_files") or [])

    # --------------------------------------------------------- Stage 2: code + local tests
    if "code" not in completed:
        attempt = 1
        override_tier, override_effort = None, None
        extra_evidence = ""
        while True:
            head = deps.current_head(wt)
            in_flight = cp.get("in_flight")
            if (
                isinstance(in_flight, dict)
                and in_flight.get("role") == "coder"
                and in_flight.get("stage") == "code"
                and in_flight.get("base_head")
                and head != in_flight["base_head"]
                and deps.is_clean(wt)
            ):
                cp["in_flight"] = None
                save_checkpoint(state_dir, ticket, cp)
            else:
                tier, effort = _stage_route("code", size, risk, active_driver, attempt, override_tier, override_effort)
                brief = assemble_role_brief(
                    ticket,
                    role="coder",
                    stage="code",
                    head=head,
                    context=context,
                    test_files=test_files,
                    evidence=extra_evidence,
                    worktree=wt,
                    target_files=test_files,
                    state_dir=state_dir,
                )
                brief_file = str(_write_brief(state_dir, ticket, "code", f"a{attempt}-{head[:8]}", brief))
                cp["in_flight"] = {"role": "coder", "stage": "code", "base_head": head}
                save_checkpoint(state_dir, ticket, cp)
                res = deps.run_role(
                    "coder",
                    ticket=ticket,
                    stage="code",
                    brief_file=brief_file,
                    head=head,
                    tier=tier,
                    effort=effort,
                )
                cp["in_flight"] = None
                save_checkpoint(state_dir, ticket, cp)
                question = extract_needs_input(res.get("output") or "")
                if question:
                    deps.post_needs_input(ticket, question, res.get("output") or "")
                    return _terminal(state_dir, ticket, cp, "needs-input", question=question)
                if res.get("outcome") == "usage-limit":
                    nxt, _ = _try_failover(deps, active_driver, "code", res.get("output") or "usage-limit",
                                           state_dir, ticket, cp)
                    if nxt:
                        active_driver = nxt
                        continue
                    reason = f"code stage hit usage-limit on {active_driver} with no ready failover provider"
                    deps.park_ticket(ticket, reason, res.get("output") or "")
                    return _terminal(state_dir, ticket, cp, "park", reason=reason)
                if res.get("outcome") != "ok":
                    ans = deps.record_stage(ticket, "code", "fail", run_id=res.get("id"))
                    if ans.get("action") == "park":
                        reason = f"code stage exhausted: {last_line(res.get('output') or '') or res.get('outcome')}"
                        deps.park_ticket(ticket, reason, res.get("output") or "")
                        return _terminal(state_dir, ticket, cp, "park", reason=reason)
                    override_tier, override_effort = ans.get("next_tier"), ans.get("next_effort")
                    extra_evidence = str(res.get("output") or "")
                    attempt += 1
                    continue

            local = deps.run_local_tests(wt)
            if not local.get("ok"):
                ans = deps.record_stage(ticket, "code", "fail")
                if ans.get("action") == "park":
                    reason = f"code stage failed local tests: {last_line(local.get('output') or '')}"
                    deps.park_ticket(ticket, reason, local.get("output") or "")
                    return _terminal(state_dir, ticket, cp, "park", reason=reason)
                override_tier, override_effort = ans.get("next_tier"), ans.get("next_effort")
                extra_evidence = str(local.get("output") or "")
                attempt += 1
                continue

            deps.record_stage(ticket, "code", "pass")
            completed["code"] = {"head": deps.current_head(wt)}
            save_checkpoint(state_dir, ticket, cp)
            break

    # --------------------------------------------------------- Stage 3: open PR
    if not cp.get("pr"):
        pr_info = deps.open_pr(ticket, wt)
        cp["pr"] = pr_info["number"]
        save_checkpoint(state_dir, ticket, cp)
    pr = cp["pr"]

    # --------------------------------------------------------- Stage 4: review / fix loop (#538 gate)
    findings_rounds = cp.get("findings_rounds") if isinstance(cp.get("findings_rounds"), dict) else {}
    cp["findings_rounds"] = findings_rounds
    pending_findings = cp.get("pending_findings")
    review_stage = "fix" if pending_findings else "review"
    fix_iterations = 0

    while True:
        if pending_findings:
            # Inner coder:fix loop enforces #538: NEVER invoke reviewer:fix on red local tests or red CI.
            ci_logs: list[dict] = []
            fix_attempt = 1
            override_tier, override_effort = None, None
            while True:
                fix_iterations += 1
                if fix_iterations > MAX_FIX_LOOPS:
                    reason = f"fix stage exceeded {MAX_FIX_LOOPS} rounds"
                    deps.park_ticket(ticket, reason)
                    return _terminal(state_dir, ticket, cp, "park", reason=reason)
                head = deps.current_head(wt)
                tier, effort = _stage_route("code", size, risk, active_driver, fix_attempt + 1,
                                            override_tier, override_effort)
                brief = assemble_role_brief(
                    ticket,
                    role="coder",
                    stage="fix",
                    head=head,
                    context=context,
                    test_files=test_files,
                    findings=pending_findings,
                    ci_logs=ci_logs,
                    worktree=wt,
                    target_files=test_files,
                    state_dir=state_dir,
                )
                brief_file = str(_write_brief(state_dir, ticket, "fix", f"a{fix_iterations}-{head[:8]}", brief))
                cp["in_flight"] = {"role": "coder", "stage": "fix", "base_head": head}
                save_checkpoint(state_dir, ticket, cp)
                res = deps.run_role(
                    "coder",
                    ticket=ticket,
                    stage="fix",
                    brief_file=brief_file,
                    head=head,
                    tier=tier,
                    effort=effort,
                )
                cp["in_flight"] = None
                save_checkpoint(state_dir, ticket, cp)
                question = extract_needs_input(res.get("output") or "")
                if question:
                    deps.post_needs_input(ticket, question, res.get("output") or "")
                    return _terminal(state_dir, ticket, cp, "needs-input", question=question)
                if res.get("outcome") == "usage-limit":
                    nxt, _ = _try_failover(deps, active_driver, "fix", res.get("output") or "usage-limit",
                                           state_dir, ticket, cp)
                    if nxt:
                        active_driver = nxt
                        continue
                    reason = f"fix stage hit usage-limit on {active_driver} with no ready failover provider"
                    deps.park_ticket(ticket, reason, res.get("output") or "")
                    return _terminal(state_dir, ticket, cp, "park", reason=reason)
                if res.get("outcome") != "ok":
                    ans = deps.record_stage(ticket, "fix", "fail", run_id=res.get("id"))
                    if ans.get("action") == "park":
                        reason = f"fix stage exhausted: {last_line(res.get('output') or '') or res.get('outcome')}"
                        deps.park_ticket(ticket, reason, res.get("output") or "")
                        return _terminal(state_dir, ticket, cp, "park", reason=reason)
                    override_tier, override_effort = ans.get("next_tier"), ans.get("next_effort")
                    fix_attempt += 1
                    continue

                # #538 Gate 1: local tests MUST be green before pushing / invoking reviewer.
                local = deps.run_local_tests(wt)
                if not local.get("ok"):
                    ans = deps.record_stage(ticket, "fix", "fail")
                    if ans.get("action") == "park":
                        reason = f"fix stage failed local tests: {last_line(local.get('output') or '')}"
                        deps.park_ticket(ticket, reason, local.get("output") or "")
                        return _terminal(state_dir, ticket, cp, "park", reason=reason)
                    ci_logs = [{"name": "local-tests", "tail": local.get("output") or ""}]
                    override_tier, override_effort = ans.get("next_tier"), ans.get("next_effort")
                    fix_attempt += 1
                    continue

                deps.push_branch(wt)
                pushed_head = deps.current_head(wt)

                # #538 Gate 2: PR CI checks MUST NOT be failing before invoking reviewer re-check.
                ci = deps.check_pr_ci(pr, pushed_head)
                if ci.get("state") == "failure":
                    ans = deps.record_stage(ticket, "ci", "fail")
                    if ans.get("action") == "park":
                        failed_names = ", ".join(str(x) for x in (ci.get("failed") or ["CI"]))
                        reason = f"CI failed during fix stage: {failed_names}"
                        deps.park_ticket(ticket, reason, json.dumps(ci))
                        return _terminal(state_dir, ticket, cp, "park", reason=reason)
                    ci_logs = list(ci.get("logs") or [])
                    if not ci_logs and ci.get("failed"):
                        ci_logs = [{"name": str(n), "tail": "CI check failed"} for n in ci["failed"]]
                    override_tier, override_effort = ans.get("next_tier"), ans.get("next_effort")
                    fix_attempt += 1
                    continue
                break

            pending_findings = None
            cp["pending_findings"] = None
            review_stage = "fix"
            save_checkpoint(state_dir, ticket, cp)

        head = deps.current_head(wt)
        round_key = f"{head}:{review_stage}"
        found = findings_rounds.get(round_key)
        if not isinstance(found, dict):
            tier, effort = _stage_route("review", size, risk, active_driver, 1)
            brief = assemble_role_brief(
                ticket,
                role="reviewer",
                stage=review_stage,
                head=head,
                context=context,
                test_files=test_files,
                worktree=wt,
                target_files=test_files,
            )
            brief_file = str(_write_brief(state_dir, ticket, review_stage, f"rev-{head[:8]}", brief))
            rev = deps.run_role(
                "reviewer",
                ticket=ticket,
                stage=review_stage,
                brief_file=brief_file,
                head=head,
                tier=tier,
                effort=effort,
            )
            question = extract_needs_input(rev.get("output") or "")
            if question:
                deps.post_needs_input(ticket, question, rev.get("output") or "")
                return _terminal(state_dir, ticket, cp, "needs-input", question=question)
            if rev.get("outcome") == "usage-limit":
                nxt, _ = _try_failover(deps, active_driver, review_stage, rev.get("output") or "usage-limit",
                                       state_dir, ticket, cp)
                if nxt:
                    active_driver = nxt
                    continue
                reason = f"{review_stage} stage hit usage-limit on {active_driver} with no ready failover provider"
                deps.park_ticket(ticket, reason, rev.get("output") or "")
                return _terminal(state_dir, ticket, cp, "park", reason=reason)
            if rev.get("outcome") != "ok":
                ans = deps.record_stage(ticket, review_stage, "fail", run_id=rev.get("id"))
                if ans.get("action") == "park":
                    reason = f"{review_stage} stage failed: {last_line(rev.get('output') or '') or rev.get('outcome')}"
                    deps.park_ticket(ticket, reason, rev.get("output") or "")
                    return _terminal(state_dir, ticket, cp, "park", reason=reason)
                continue

            found = deps.publish_findings(ticket, wt, head, rev["id"])
            findings_rounds[round_key] = found
            save_checkpoint(state_dir, ticket, cp)

        blocking = found.get("blocking") or []
        if blocking:
            if review_stage == "review":
                deps.record_stage(ticket, "review", "pass")
            else:
                ans = deps.record_stage(ticket, "fix", "fail")
                if ans.get("action") == "park":
                    reason = f"fix stage still has {len(blocking)} blocking finding(s)"
                    deps.park_ticket(ticket, reason, json.dumps(blocking))
                    return _terminal(state_dir, ticket, cp, "park", reason=reason)
            pending_findings = blocking
            cp["pending_findings"] = blocking
            save_checkpoint(state_dir, ticket, cp)
            continue

        deps.record_stage(ticket, review_stage, "pass")
        break

    # --------------------------------------------------------- Stage 5: finish & land
    for _ in range(MAX_FINISH_LOOPS):
        fin = deps.finish_pr(ticket, pr)
        outcome = fin.get("outcome")
        if outcome == "landed":
            return _terminal(state_dir, ticket, cp, "landed", pr=pr, finish=fin)
        if outcome == "manual-land":
            return _terminal(state_dir, ticket, cp, "manual-land", pr=pr, finish=fin)
        if outcome == "owner-input":
            return _terminal(state_dir, ticket, cp, "needs-input", pr=pr, finish=fin)
        if outcome == "ci-fix":
            logs = (fin.get("evidence") or {}).get("logs") or []
            head = deps.current_head(wt)
            tier, effort = _stage_route("code", size, risk, active_driver, 2)
            brief = assemble_role_brief(
                ticket,
                role="coder",
                stage="fix",
                head=head,
                context=context,
                test_files=test_files,
                ci_logs=logs,
                worktree=wt,
                target_files=test_files,
            )
            brief_file = str(_write_brief(state_dir, ticket, "fix", f"ci-{head[:8]}", brief))
            res = deps.run_role("coder", ticket=ticket, stage="fix", brief_file=brief_file,
                                head=head, tier=tier, effort=effort)
            if res.get("outcome") != "ok":
                reason = f"CI fix failed: {last_line(res.get('output') or '')}"
                deps.park_ticket(ticket, reason, res.get("output") or "")
                return _terminal(state_dir, ticket, cp, "park", pr=pr, reason=reason)
            local = deps.run_local_tests(wt)
            if not local.get("ok"):
                reason = f"CI fix local tests failed: {last_line(local.get('output') or '')}"
                deps.park_ticket(ticket, reason, local.get("output") or "")
                return _terminal(state_dir, ticket, cp, "park", pr=pr, reason=reason)
            deps.push_branch(wt)
            continue
        reason = fin.get("next") or f"finish stopped with {outcome}"
        return _terminal(state_dir, ticket, cp, "park", pr=pr, finish=fin, reason=reason)

    reason = f"finish exceeded {MAX_FINISH_LOOPS} rounds"
    deps.park_ticket(ticket, reason)
    return _terminal(state_dir, ticket, cp, "park", pr=pr, reason=reason)


def prepare_review_bundle(
    repo_main: str,
    worktree: str,
    state_dir: str | Path,
    *,
    ticket: int,
    stage: str,
    head: str,
    brief_file: str,
) -> tuple[str, str]:
    """Build the JSON review brief and offline discovery bundle required by bundle reviewers (`gemini`, `claude`).
    Returns `(bundle_path, json_brief_path)`."""
    base = None
    for ref in ("origin/main", "main", f"{head}~1"):
        proc = subprocess.run(
            ["git", "-C", worktree, "merge-base", ref, head],
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            base = proc.stdout.strip()
            break
    if not base:
        base = head
    diff_proc = subprocess.run(
        ["git", "-C", worktree, "diff", "--name-only", f"{base}..{head}"],
        capture_output=True, text=True, timeout=30,
    )
    changed_paths = [ln.strip() for ln in (diff_proc.stdout or "").splitlines() if ln.strip()]

    raw_brief = ""
    if brief_file and os.path.isfile(brief_file):
        raw_brief = Path(brief_file).read_text(encoding="utf-8", errors="replace")
    max_body = max(1024, snapshot.BRIEF_LIMIT - 2048)
    if len(raw_brief) > max_body:
        raw_brief = raw_brief[:max_body]

    mode = "fix" if stage == "fix" else "full"
    payload = {
        "ticket": ticket,
        "review": {"head": head, "base": base, "mode": mode},
        "brief": raw_brief,
    }
    json_brief = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    briefs_dir = Path(state_dir).resolve() / "briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    json_brief_path = (briefs_dir / f"t-{ticket}-{stage}-{head[:12]}.json").resolve()
    json_brief_path.write_text(json_brief, encoding="utf-8")
    catalog_path = (briefs_dir / f"t-{ticket}-{stage}-{head[:12]}.catalog.json").resolve()
    catalog_path.write_text(
        json.dumps({"paths": changed_paths, "evidence": [], "required": [], "relationships": []}, indent=2) + "\n",
        encoding="utf-8",
    )
    try:
        receipt = snapshot.discover(repo_main, head, json_brief, str(catalog_path))
    except (ValueError, OSError) as err:
        raise Problem(f"cannot prepare review discovery bundle for #{ticket}: {err}") from None
    return receipt["bundle"], str(json_brief_path)


class CliLoopDeps:
    """Production LoopDeps adapter driving sibling harness-* CLIs and git."""

    def __init__(self, repo_main: str, bin_dir: str, *, driver: str | None = None):
        self.repo_main = repo_main
        self.bin_dir = bin_dir
        self.driver = driver

    def _tool_path(self, name: str) -> str:
        candidate = os.path.join(self.bin_dir, name)
        return candidate if os.path.isfile(candidate) else name

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["CLAUDE_PROJECT_DIR"] = self.repo_main
        if self.driver:
            env["HARNESS_DRIVER"] = self.driver
        return env

    def _run_json(self, cmd: list[str], *, cwd: str | None = None, timeout: int = 900,
                  allow_nonzero: bool = False) -> dict:
        proc = subprocess.run(cmd, cwd=cwd or self.repo_main, env=self._env(),
                              capture_output=True, text=True, timeout=timeout)
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            data = None
        if isinstance(data, dict) and (proc.returncode == 0 or allow_nonzero):
            return data
        msg = last_line(proc.stderr) or last_line(proc.stdout) or f"exit {proc.returncode}"
        raise Problem(f"{os.path.basename(cmd[0])} {' '.join(cmd[1:3])}: {msg}")

    def start_ticket(self, ticket: int) -> dict:
        return self._run_json([self._tool_path("harness-work"), "start", str(ticket), "--json"])

    def current_head(self, worktree: str) -> str:
        proc = subprocess.run(["git", "-C", worktree, "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise Problem(f"git rev-parse HEAD failed in {worktree}: {last_line(proc.stderr)}")
        return proc.stdout.strip()

    def is_clean(self, worktree: str) -> bool:
        proc = subprocess.run(["git", "-C", worktree, "status", "--porcelain"],
                              capture_output=True, text=True, timeout=30)
        return proc.returncode == 0 and not proc.stdout.strip()

    def run_role(self, role: str, *, ticket: int, stage: str, brief_file: str,
                 head: str | None = None, tier: str | None = None, effort: str | None = None) -> dict:
        effective_driver = self.driver or drivers.resolve_driver(self.repo_main)["driver"]
        bundle_path = None
        launch_brief = brief_file
        if role == "reviewer" and effective_driver in ("gemini", "claude") and head:
            state_dir = Path(brief_file).resolve().parent.parent
            bundle_path, launch_brief = prepare_review_bundle(
                self.repo_main,
                self.repo_main,
                state_dir,
                ticket=ticket,
                stage=stage,
                head=head,
                brief_file=brief_file,
            )
        cmd = [
            self._tool_path("harness-work"), "role", "start", role,
            "--ticket", str(ticket),
            "--stage", stage,
            "--brief-file", launch_brief,
            "--json",
        ]
        if bundle_path:
            cmd += ["--bundle", bundle_path]
        if head:
            cmd += ["--head", head]
        if tier:
            cmd += ["--model", tier]
        if effort and effective_driver != "gemini":
            cmd += ["--effort", effort]
        if self.driver:
            cmd += ["--driver", self.driver]
        started = self._run_json(cmd)
        run_id = started["id"]
        waited = self._run_json(
            [self._tool_path("harness-work"), "role", "wait", run_id, "--json"],
            timeout=1200,
            allow_nonzero=True,
        )
        out_path = waited.get("output")
        output_text = ""
        if isinstance(out_path, str) and os.path.isfile(out_path):
            try:
                output_text = Path(out_path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        return {
            "id": run_id,
            "outcome": waited.get("outcome") or "failed",
            "output": output_text or waited.get("error") or "",
            "head": waited.get("commit") or waited.get("head") or head,
            "brief_file": brief_file,
        }

    def red_check(self, worktree: str) -> dict:
        proc = subprocess.run(
            [self._tool_path("harness-red"), "check", "--worktree", worktree, "--json"],
            cwd=self.repo_main,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=900,
        )
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            data = {}
        return dict(data, ok=(proc.returncode == 0)) if isinstance(data, dict) else {"ok": proc.returncode == 0}

    def run_local_tests(self, worktree: str) -> dict:
        proc = subprocess.run(
            [self._tool_path("harness-red"), "run", "--worktree", worktree],
            cwd=self.repo_main,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=900,
        )
        return {"ok": proc.returncode == 0, "output": (proc.stdout + "\n" + proc.stderr).strip()}

    def open_pr(self, ticket: int, worktree: str) -> dict:
        return self._run_json([self._tool_path("harness-pr"), "open", str(ticket), "--json"], cwd=worktree)

    def push_branch(self, worktree: str) -> dict:
        proc = subprocess.run(["git", "-C", worktree, "push"], capture_output=True, text=True, timeout=180)
        if proc.returncode != 0:
            raise Problem(f"git push failed in {worktree}: {last_line(proc.stderr)}")
        return {"ok": True, "head": self.current_head(worktree)}

    def check_pr_ci(self, pr: int, head: str) -> dict:
        data = self._run_json(
            [self._tool_path("harness-pr"), "checks", str(pr), "--head", head, "--wait", "--json"],
            timeout=900,
            allow_nonzero=True,
        )
        outcome = data.get("outcome") or "none"
        return {
            "state": outcome,
            "failed": data.get("failed") or [],
            "logs": data.get("logs") or [],
        }

    def publish_findings(self, ticket: int, worktree: str, head: str, review_run: str) -> dict:
        return self._run_json(
            [self._tool_path("harness-pr"), "findings", str(ticket), "--head", head,
             "--review-run", review_run, "--gpt-check", "--json"],
            cwd=worktree,
        )

    def record_stage(self, ticket: int, stage: str, result: str, *, run_id: str | None = None) -> dict:
        cmd = [self._tool_path("harness-work"), "stage", str(ticket), stage, result, "--json"]
        if run_id:
            cmd += ["--run", run_id]
        return self._run_json(cmd)

    def finish_pr(self, ticket: int, pr: int) -> dict:
        return self._run_json(
            [self._tool_path("harness-work"), "finish", str(ticket), "--pr", str(pr), "--json"],
            timeout=1800,
            allow_nonzero=True,
        )

    def post_needs_input(self, ticket: int, question: str, evidence: str = "") -> dict:
        cmd = [self._tool_path("harness-board"), "needs-input", str(ticket), "--question", question, "--json"]
        if evidence:
            cmd += ["--evidence", _truncate(evidence, 2000)]
        return self._run_json(cmd)

    def park_ticket(self, ticket: int, reason: str, evidence: str = "") -> dict:
        cmd = [self._tool_path("harness-board"), "park", str(ticket), "--reason", reason, "--json"]
        if evidence:
            cmd += ["--evidence", _truncate(evidence, 2000)]
        return self._run_json(cmd)

    def failover_provider(self, current_driver: str, stage: str, reason: str = "") -> dict:
        purpose = "review" if stage == "review" else "writer"
        decision = provider_failover.failover_on_usage_limit(
            current_driver,
            purpose=purpose,
            reason=reason or "usage-limit",
            main=self.repo_main,
        )
        if decision.get("action") == "failover" and decision.get("to_provider"):
            self.driver = decision["to_provider"]
        return decision
