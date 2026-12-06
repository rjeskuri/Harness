"""Provider policy (#651): consent, account availability, capability and hold, reported separately for each model
provider and purpose, so a declined, unavailable, unverified or held provider receives no project prompt.

The availability probes read safe local metadata only (`claude auth status --json`, `codex login status`, `agy usage
--json`), run without credentials in their environment so an API key can never make a provider available, and never
submit a prompt or change a login. See docs/design.md (harness-work provider-status).
"""
from __future__ import annotations

import json
import os
import re
import subprocess

from harness_lib import drivers
from harness_lib.codex import codex_exe, credential_name
from harness_lib.gpt import gpt_mode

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
    env = {k: v for k, v in os.environ.items() if not credential_name(k) and k.upper() not in CREDENTIAL_FILES}
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                              env=env, timeout=PROBE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None, "", f"`{' '.join(argv[1:])}` timed out"
    except OSError as err:
        return None, "", f"{argv[0]} cannot run ({err.strerror or err})"
    return done.returncode, done.stdout, done.stderr


def agy_error(text):
    """(status, short_error) of the last `AGY_ERROR: {...}` line in `text`, else (None, None)."""
    found = (None, None)
    for line in text.splitlines():
        match = AGY_ERROR.search(line)
        if not match:
            continue
        try:
            data = json.loads(match.group(1))
        except ValueError:
            continue
        if isinstance(data, dict):
            found = (str(data.get("status") or "") or None, str(data.get("short_error") or "") or None)
    return found


def _quota(text):
    """The `command.data.groups` agy usage --json reports, or None when it reports none: unknown stays unknown."""
    try:
        data = json.loads(text)
        groups = data["command"]["data"]["groups"]
    except (ValueError, KeyError, TypeError):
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
        return False, err, None
    if code == 0:
        return True, "agy is signed in", _quota(out)
    status, message = agy_error(out + "\n" + err)
    said = f"{status}: {message}" if status and message else status or message or f"exit {code}"
    if status in AUTH_STATUSES:
        return False, f"agy is not signed in ({said}); sign in to agy, Harness never uses an API key", None
    return False, f"agy usage failed ({said})", None


def capability(provider, purpose):
    """(verified or unverified, detail). Gemini stays unverified until #656 verifies an execution path."""
    if provider == "gemini":
        return "unverified", (f"Gemini {purpose} capability is unverified: Harness has no verified Gemini execution "
                              "path (docs/research/gemini-driver.md)")
    return "verified", f"{NAMES[provider]} runs {purpose} in Harness"


def hold_text(hold):
    until = hold["exhausted_until"] or f"`harness-work budget reset {hold['budget']}` (the reset time is unknown)"
    return f"the {hold['budget']} budget is exhausted until {until}" + (f" ({hold['reason']})" if hold["reason"] else "")


def status(main, provider, purpose, hold):
    """Every field for `provider` and `purpose`, with `hold` ({"budget", "exhausted", "exhausted_until", "reason"},
    from harness-work's budgets). `reason` is the first that blocks, in the order consent, hold, availability,
    capability; `ready` is true only when none does."""
    allowed, consent_detail = consent(main, provider, purpose)
    available, availability_detail, usage = availability(provider)
    level, capability_detail = capability(provider, purpose)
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


def route_refusal(provider, stage):
    """None when `provider` may run `stage`, else why that stage has no route (#653): the provider is unknown, or its
    capability for the stage's purpose (review for review, writer for every other stage) is not verified, as Gemini's
    is not until #656."""
    if provider not in PROVIDERS:
        return f"{provider!r} is not one of {', '.join(PROVIDERS)}; the {stage} stage has no route"
    level, detail = capability(provider, "review" if stage == "review" else "writer")
    if level == "verified":
        return None
    return f"{detail}; the {stage} stage has no route, and no other family stands in"


def stage_provider(main, stage, hold_of):
    """(provider, problem): the provider that runs `stage` (#653), as `harness-work driver --stage` previews it: the
    reviewer stage_preview selects for review (`hold_of` as there), the builder (builder_choice, no status probe) for
    every other stage. A problem means the stage has no route: a setting that does not resolve, no independent
    reviewer, or a provider route_refusal refuses; no other family is chosen instead."""
    if stage == "review":
        preview = stage_preview(main, hold_of)
        provider, problem = preview["reviewer"], preview["problem"]
    else:
        _, provider, _, problem = builder_choice(main)
    return provider, problem or route_refusal(provider, stage)


def stage_preview(main, hold_of):
    """The requested host, builder and reviewer (#652), policy only: never which provider or model actually ran.
    The host is HARNESS_DRIVER as `driver` resolves it; the builder HARNESS_BUILD_DRIVER, else the host; the reviewer,
    when HARNESS_REVIEW_DRIVER is unset, the builder's family. Any configured reviewer requires independence: the first
    candidate (the one named, or REVIEW_PRIORITY's for `auto`) outside the builder's family that status() finds ready
    for review, `hold_of(provider)` giving its budget's hold; none is a problem, never the builder's family instead."""
    host, builder, builder_from, builder_problem = builder_choice(main)
    review, review_from, review_problem = drivers.resolve_choice(main, "HARNESS_REVIEW_DRIVER",
                                                                 drivers.REVIEW_CHOICES)
    independent = review_from != "default"
    problem = builder_problem or review_problem
    reviewer, skipped = None, []
    if problem is None and not independent:
        reviewer = builder
    elif problem is None:
        for provider in drivers.REVIEW_PRIORITY[builder] if review == "auto" else (review,):
            if provider == builder:
                skipped.append({"provider": provider, "reason": f"{NAMES[provider]} is the builder's family"})
                continue
            state = status(main, provider, "review", hold_of(provider))
            if state["ready"]:
                reviewer = provider
                break
            skipped.append({"provider": provider, "reason": state["reason"]})
        if reviewer is None:
            problem = (f"no independent reviewer for a {builder} builder (HARNESS_REVIEW_DRIVER={review}): "
                       + "; ".join(f"{s['provider']}: {s['reason']}" for s in skipped)
                       + "; the builder's family never reviews instead")
    return {"host": host["driver"], "builder": builder, "reviewer": reviewer,
            "source": {"host": host["from"], "builder": builder_from, "reviewer": review_from},
            "independent_required": independent, "satisfied": problem is None, "skipped": skipped,
            "problem": problem}
