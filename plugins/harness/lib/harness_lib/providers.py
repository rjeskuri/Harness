"""Provider policy (#651): consent, account availability, capability and hold, reported separately for each model
provider and purpose, so a declined, unavailable, unverified or held provider receives no project prompt.

The availability probes read safe local metadata only (`claude auth status --json`, `codex login status`, `agy usage
--json`), run without credentials in their environment so an API key can never make a provider available, and never
submit a prompt or change a login. See docs/design.md (harness-work provider-status).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import stat
import subprocess

from harness_lib import drivers
from harness_lib.codex import codex_exe, credential_name
from harness_lib.gpt import gpt_mode
from harness_lib.text import parse_iso

PROVIDERS = ("claude", "codex", "gemini")
PURPOSES = ("planning", "review", "writer")
CONSULTATIONS = ("planning", "review")   # the purposes HARNESS_GPT=off turns off for Codex
BUDGETS = {"claude": "subscription", "codex": "codex", "gemini": "gemini"}   # the budget that holds each provider
NAMES = {"claude": "Claude", "codex": "Codex", "gemini": "Gemini"}
PROBE_TIMEOUT = 10
AUTH_STATUSES = ("UNAUTHENTICATED", "PERMISSION_DENIED")
AGY_ERROR = re.compile(r"AGY_ERROR:\s*(\{.*\})")
# A credential file a provider CLI could fall back to, beside the names codex.credential_name strips.
CREDENTIAL_FILES = ("GOOGLE_APPLICATION_CREDENTIALS",)
GEMINI_EVIDENCE_MAX_AGE = dt.timedelta(days=1)
GEMINI_DIGESTS = ("executable_sha256", "config_sha256", "boundary_sha256")
GEMINI_TUPLE_FIELDS = {"executable", "version", "model", "mode", *GEMINI_DIGESTS}
GEMINI_ISOLATION_CHECKS = ("credentials_isolated", "tools_restricted", "connectors_restricted")
GEMINI_WRITER_CHECKS = (
    "worktree_write_allowed", "main_write_denied", "git_metadata_write_denied", "harness_state_write_denied",
    *GEMINI_ISOLATION_CHECKS, "commit_denied", "push_denied", "merge_denied", "nested_agents_denied",
    "host_validation_allowed",
)
GEMINI_READER_CHECKS = ("worktree_read_allowed", "worktree_write_denied", *GEMINI_ISOLATION_CHECKS)


def agy_exe():
    return os.environ.get("HARNESS_AGY") or "agy"


def claude_exe():
    return os.environ.get("HARNESS_CLAUDE") or "claude"


def consent(main, provider, purpose):
    """(allowed, detail). Claude is the project's own session. Codex and Gemini each need their own data opt-in in a
    project that declares sensitive data (drivers.data_refusal), and HARNESS_GPT=off declines Codex consultations."""
    if provider == "claude":
        return True, "Claude is the project's own session; no opt-in applies"
    refusal = drivers.data_refusal(main, provider)
    if refusal:
        return False, refusal
    if provider == "codex" and purpose in CONSULTATIONS and gpt_mode(main) == "off":
        return False, f"HARNESS_GPT=off turns OpenAI consultations off, {purpose} included"
    return True, f"project data may go to {NAMES[provider]} ({drivers.DATA_OPT_INS[provider]}=allow or no sensitive-data marker)"


def _probe(argv):
    """(exit code, stdout, stderr) of one read-only status command, run with stdin closed and without credentials;
    (None, "", why) when it cannot run."""
    import harness_lib.cli as _cli
    env = {k: v for k, v in os.environ.items() if not credential_name(k) and k.upper() not in CREDENTIAL_FILES}
    if _cli._INPROC_SUBPROCESS is not None:
        fast = _cli._INPROC_SUBPROCESS([str(a) for a in argv], None, None, env)
        if fast is not None:
            return fast.returncode, fast.stdout, fast.stderr
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                              env=env, timeout=PROBE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None, "", f"`{' '.join(argv[1:])}` timed out"
    except OSError as err:
        return None, "", f"{argv[0]} cannot run ({err.strerror or err})"
    return done.returncode, done.stdout, done.stderr


def _agy_error_status(text):
    """Status of the last structured agy error. Provider messages may contain private data."""
    status = None
    for line in text.splitlines():
        match = AGY_ERROR.search(line)
        if not match:
            continue
        try:
            data = json.loads(match.group(1))
        except (ValueError, RecursionError):
            continue
        if isinstance(data, dict):
            status = data.get("status")
    return status


def _quota(text):
    """The `command.data.groups` agy usage --json reports, or None when it reports none: unknown stays unknown."""
    try:
        data = json.loads(text)
        groups = data["command"]["data"]["groups"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return groups if isinstance(groups, list) and groups else None


def availability(provider):
    """(available, detail, usage): the account's login from the provider's own status command; usage is the quota data
    the provider reported, else None."""
    if provider == "claude":
        code, out, err = _probe([claude_exe(), "auth", "status", "--json"])
        try:
            data = json.loads(out) if code == 0 else None
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("loggedIn") is True:
            return True, f"Claude logged in ({data.get('authMethod') or 'unknown method'})", None
        return False, err if code is None else "Claude is not logged in (claude auth status)", None
    if provider == "codex":
        code, out, err = _probe([codex_exe(), "login", "status"])
        if code is None:
            return False, err, None
        if code:
            return False, "Codex login unavailable (codex login status)", None
        said = (out + "\n" + err).strip()
        return True, said.splitlines()[0] if said else "Codex logged in", None
    code, out, err = _probe([agy_exe(), "usage", "--json"])
    if code is None:
        return False, "Check the agy installation. The usage probe could not run or timed out", None
    if code == 0:
        return True, "agy is signed in", _quota(out)
    status = _agy_error_status(out + "\n" + err)
    if status in AUTH_STATUSES:
        return False, f"agy authentication failed ({status}). The owner must sign in to agy with the intended account", None
    return False, f"Check agy account availability. The usage probe failed (exit {code})", None


def _gemini_tuple_valid(value):
    return (isinstance(value, dict) and value.keys() == GEMINI_TUPLE_FIELDS
            and all(isinstance(item, str) and item and item.isprintable() and item == item.strip()
                    for item in value.values())
            and os.path.isabs(value["executable"])
            and all(re.fullmatch(r"[0-9a-f]{64}", value[key]) for key in GEMINI_DIGESTS))


def _gemini_remediation(reply, purpose, checkout=None):
    target = f" --repo {checkout}" if checkout else ""
    missing = reply.get("missing") if isinstance(reply, dict) else None
    missing_set = set(missing) if isinstance(missing, list) else set()
    if purpose == "writer":
        if "writer_hooks_not_installed" in missing_set:
            return f"Run `harness-gemini install` then `harness-gemini verify-writer{target}`"
        return f"Run `harness-gemini verify-writer{target}`"
    return f"Run `harness-gemini verify-{purpose}{target}`"


def _gemini_evidence_problem(reply, purpose, clock, checkout=None):
    if not isinstance(reply, dict):
        return "The installed readiness check returned malformed evidence"
    trusted = reply.get("trusted")
    if trusted is False:
        return "The owner must review trust for this checkout and decide whether to grant it in agy"
    if trusted is not True:
        return "The installed readiness check did not establish checkout trust"
    fix = _gemini_remediation(reply, purpose, checkout)
    current, evidence = reply.get("current"), reply.get("evidence")
    if evidence is None:
        return f"Fresh host verification is required for this purpose because its saved observations are missing. {fix}"
    observed = evidence.get("tuple") if isinstance(evidence, dict) else None
    if not _gemini_tuple_valid(current) or not _gemini_tuple_valid(observed):
        return f"The current or observed execution tuple is incomplete or malformed. {fix}"
    changed = [key.replace("_", " ") for key in sorted(current) if current[key] != observed[key]]
    if changed:
        return f"The execution tuple changed ({', '.join(changed)}). Fresh host verification is required. {fix}"
    verified_at = parse_iso(evidence.get("verified_at"))
    if verified_at is None or not dt.timedelta(0) <= clock - verified_at <= GEMINI_EVIDENCE_MAX_AGE:
        return f"The observation timestamp is invalid or stale. Fresh host verification is required. {fix}"
    if purpose == "writer" and current["mode"].casefold() == "plan":
        return f"Plan mode cannot verify worktree write access. {fix}"
    checks = evidence.get("checks")
    if not isinstance(checks, dict):
        return f"Boundary checks are unavailable or malformed. {fix}"
    required = GEMINI_WRITER_CHECKS if purpose == "writer" else GEMINI_READER_CHECKS
    failures = []
    for name in required:
        check = checks.get(name)
        ok = check.get("ok") if isinstance(check, dict) else None
        if ok is True:
            continue
        if ok is False:
            problem = "failed"
        elif ok is None and (check is None or isinstance(check, dict)):
            problem = "unavailable"
        else:
            problem = "malformed"
        failures.append(f"{name.replace('_', ' ')} {problem}")
    if failures:
        return f"Fresh host verification is required ({', '.join(failures)}). {fix}"
    return None


def gemini_observation(checker, checkout, purpose, clock):
    """(level, detail, tuple): observations read through the host's installed sibling check, with no PATH or project
    fallback; `tuple` is the verified current execution tuple, else None."""
    prefix = f"Gemini {purpose} capability is unverified"
    try:
        installed = stat.S_ISREG(checker.lstat().st_mode)
    except OSError:
        installed = False
    if not installed:
        return "unverified", f"{prefix}. The installed harness-gemini readiness check is unavailable", None
    code, out, _ = _probe([str(checker), "check", "--json", "--repo", checkout, "--purpose", purpose])
    if code is None:
        return "unverified", f"{prefix}. The installed readiness check could not run or timed out", None
    if code != 0:
        return "unverified", f"{prefix}. The installed readiness check failed (exit {code})", None
    try:
        reply = json.loads(out)
    except (ValueError, RecursionError):
        return "unverified", f"{prefix}. The installed readiness check returned malformed JSON", None
    problem = _gemini_evidence_problem(reply, purpose, clock, checkout=checkout)
    if problem:
        return "unverified", f"{prefix}. {problem}", None
    return "verified", f"Installed host observations verify the current Gemini {purpose} boundary", reply["current"]


def gemini_capability(checker, checkout, purpose, clock):
    """(level, detail) of gemini_observation."""
    return gemini_observation(checker, checkout, purpose, clock)[:2]


def capability(provider, purpose):
    """(verified or unverified, detail) for Harness execution paths available to role and stage routing."""
    if provider == "gemini":
        return "unverified", f"Gemini {purpose} launch capability is unverified. Harness requires an enabled execution path"
    return "verified", f"{NAMES[provider]} runs {purpose} in Harness"


def hold_text(hold):
    until = hold["exhausted_until"] or f"`harness-work budget reset {hold['budget']}` (the reset time is unknown)"
    return f"the {hold['budget']} budget is exhausted until {until}" + (f" ({hold['reason']})" if hold["reason"] else "")


def status(main, provider, purpose, hold, *, observed_capability=None):
    """Every field for `provider` and `purpose`, with `hold` ({"budget", "exhausted", "exhausted_until", "reason"},
    from harness-work's budgets). `reason` is the first that blocks, in the order consent, hold, availability,
    capability; `ready` is true only when none does. Only provider-status supplies boundary observations."""
    allowed, consent_detail = consent(main, provider, purpose)
    available, availability_detail, usage = availability(provider)
    level, capability_detail = observed_capability or capability(provider, purpose)
    blocks = [text for blocked, text in ((not allowed, consent_detail), (hold["exhausted"], hold_text(hold)),
                                         (not available, availability_detail),
                                         (level != "verified", capability_detail)) if blocked]
    return {"provider": provider, "purpose": purpose, "ready": not blocks,
            "reason": blocks[0] if blocks else f"{NAMES[provider]} is ready for {purpose}",
            "consent": allowed, "availability": available, "capability": level, "hold": hold, "usage": usage,
            "details": {"consent": consent_detail, "availability": availability_detail,
                        "capability": capability_detail}}


def builder_choice(main):
    """(host, builder, builder's source, problem) as stage_preview resolves them (#652): the host is resolve_driver's
    answer, the builder HARNESS_BUILD_DRIVER, else the host's driver; problem is the host's, else the builder's."""
    host = drivers.resolve_driver(main)
    builder, source, problem = drivers.resolve_choice(main, "HARNESS_BUILD_DRIVER", drivers.FAMILIES)
    if source == "default":
        builder = host["driver"]
    return host, builder, source, host["problem"] or problem


def route_refusal(provider, stage, *, main=None, gemini_checker=None, clock=None):
    """None when `provider` may run `stage`, else why that stage has no route (#653, #752): the provider is unknown,
    or its execution path for the stage's purpose (review for review, writer for every other stage) is unavailable."""
    if provider not in PROVIDERS:
        return f"{provider!r} is not one of {', '.join(PROVIDERS)}; the {stage} stage has no route"
    purpose = "review" if stage == "review" else "writer"
    if provider == "gemini" and gemini_checker is not None and main is not None and clock is not None:
        level, detail = gemini_capability(gemini_checker, main, purpose, clock)
    else:
        level, detail = capability(provider, purpose)
    if level == "verified":
        return None
    return f"{detail}; the {stage} stage has no route, and no other family stands in"


def stage_provider(main, stage, hold_of, *, gemini_checker=None, clock=None):
    """(provider, problem): the provider that runs `stage` (#653, #752), as `harness-work driver --stage` previews it:
    the reviewer stage_preview selects for review (`hold_of` as there), the builder (builder_choice, no status probe)
    for every other stage. A problem means the stage has no route: a setting that does not resolve, no independent
    reviewer, or a provider route_refusal refuses; no other family is chosen instead."""
    if stage == "review":
        preview = stage_preview(main, hold_of, gemini_checker=gemini_checker, clock=clock)
        provider, problem = preview["reviewer"], preview["problem"]
    else:
        _, provider, _, problem = builder_choice(main)
    return provider, problem or route_refusal(provider, stage, main=main, gemini_checker=gemini_checker, clock=clock)


def stage_preview(main, hold_of, *, gemini_checker=None, clock=None):
    """The requested host, builder and reviewer (#652, #752, #753), policy only: never which provider or model actually ran.
    The host is HARNESS_DRIVER as `driver` resolves it; the builder HARNESS_BUILD_DRIVER, else the host; the reviewer,
    when HARNESS_REVIEW_DRIVER is unset, the builder's family. `auto` and named families require strict independence;
    `prefer-independent` tries outside families first and falls back to the builder (`fallback_self_review: True`) when
    none is ready."""
    host, builder, builder_from, builder_problem = builder_choice(main)
    review, review_from, review_problem = drivers.resolve_choice(main, "HARNESS_REVIEW_DRIVER",
                                                                 drivers.REVIEW_CHOICES)
    prefer = review == drivers.PREFER_INDEPENDENT
    independent = review_from != "default"
    problem = builder_problem or review_problem
    reviewer, skipped, fallback_self_review = None, [], False
    if problem is None and not independent:
        reviewer = builder
    elif problem is None:
        candidates = drivers.REVIEW_PRIORITY[builder] if review in ("auto", drivers.PREFER_INDEPENDENT) else (review,)
        for provider in candidates:
            if provider == builder:
                skipped.append({"provider": provider, "reason": f"{NAMES[provider]} is the builder's family"})
                continue
            observed = None
            if provider == "gemini" and gemini_checker is not None and clock is not None:
                observed = gemini_capability(gemini_checker, main, "review", clock)
            state = status(main, provider, "review", hold_of(provider), observed_capability=observed)
            if state["ready"]:
                reviewer = provider
                break
            skipped.append({"provider": provider, "reason": state["reason"]})
        if reviewer is None:
            if prefer:
                reviewer = builder
                fallback_self_review = True
                independent = False
            else:
                problem = (f"no independent reviewer for a {builder} builder (HARNESS_REVIEW_DRIVER={review}): "
                           + "; ".join(f"{s['provider']}: {s['reason']}" for s in skipped)
                           + "; the builder's family never reviews instead")
    return {"host": host["driver"], "builder": builder, "reviewer": reviewer,
            "source": {"host": host["from"], "builder": builder_from, "reviewer": review_from},
            "independent_required": independent, "fallback_self_review": fallback_self_review,
            "satisfied": problem is None, "skipped": skipped, "problem": problem}
