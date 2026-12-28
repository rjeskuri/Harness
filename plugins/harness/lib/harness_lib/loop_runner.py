"""Routine stage handoff (`#696`, `#782`) behind `harness-work advance N`, without an LLM orchestrator turn.

Validates clean worktree, unchanged HEAD, current red proof, and role records, then assembles a bounded
role brief and launches (or reconciles) the next routed role for routine `tests`/`breaker` -> `code` and
`code` -> `review` handoffs. Each handoff is kept in `<state_dir>/tickets/<N>.loop.json`, so a replay
launches nothing twice.

Standard library only; Python 3.9+ compatible; stateless module-level design.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess

from harness_lib import context_pack, epic_contracts, redproof, roles, snapshot
from harness_lib.cli import Problem
from harness_lib.text import read_json, write_json

BRIEF_CHAR_LIMIT = 24000
ADVANCE_TRANSITIONS = {
    "tests": ("code", "coder"),
    "breaker": ("code", "coder"),
    "code": ("review", "reviewer"),
}


def _now_iso() -> str:
    return os.environ.get("HARNESS_NOW") or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _checkpoint_path(state_dir: str | Path, ticket: int) -> Path:
    return Path(state_dir) / "tickets" / f"{ticket}.loop.json"


def _default_checkpoint(ticket: int) -> dict:
    return {
        "ticket": ticket,
        "handoffs": {},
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


def assemble_role_brief(
    ticket: int,
    *,
    role: str,
    stage: str,
    head: str,
    context: str = "",
    test_files: list[str] | None = None,
    evidence: str = "",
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
