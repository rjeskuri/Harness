"""The configured independent review (#657, #658): the families that built a ticket's branch, and whether the local
round of a reviewed commit certifies the review HARNESS_REVIEW_DRIVER requires. `harness-pr findings --review-run`
applies the families before it publishes a round; `harness-pr ready`, `harness-pr land` and `harness-work finish`
apply `gap` inside their existing review gates (docs/design.md)."""
from __future__ import annotations

import re

from harness_lib.drivers import FAMILIES, REVIEW_CHOICES, resolve_choice
from harness_lib.reviews import load_rounds
from harness_lib.text import harness_home, read_json

WRITING_STAGES = ("tests", "code", "fix", "ci")       # the attempts whose provider built the branch (#653)
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
UNAVAILABLE = "unavailable"                           # no review can meet the requirement
UNCOVERED = "uncovered"                               # the head needs an independent review


def builder_families(key, number):
    """The families that built the ticket's branch: the `provider` of each writing-stage attempt in the ticket cache
    (#653). None, never independent, when no such attempt is recorded or one names no known family (an entry from
    before #653 is not taken for Claude)."""
    cache = read_json(harness_home("repos", key, "tickets", f"{number}.json"))
    attempts = cache.get("attempts") if isinstance(cache, dict) else None
    providers = [a.get("provider") for a in attempts if isinstance(a, dict) and a.get("stage") in WRITING_STAGES] \
        if isinstance(attempts, list) else []
    if not providers or not all(isinstance(p, str) and p in FAMILIES for p in providers):
        return None
    return set(providers)


def gap(main, key, tickets, reviewed):
    """Why the review of `reviewed` (the latest harness review's commit, "" for none) does not meet the configured
    independent review, as (UNAVAILABLE or UNCOVERED, reason); None when it does or when none is configured.

    HARNESS_REVIEW_DRIVER is read as drivers.resolve_choice reads it; unset or blank, nothing more is read and the
    answer is None. Otherwise, for each ticket `tickets()` names, the local round whose `head` is `reviewed` (the
    last such) certifies only when its `primary` is a bundle run (a `receipt_sha256`) recorded `independent` whose
    family is none of the builder families read now. UNAVAILABLE: an invalid value, no ticket, an unknown builder,
    the named reviewer among the builders, or `auto` with every family a builder. UNCOVERED: no harness review, no
    local round of it (an unreadable round store has none), or a round that does not certify. Recorded evidence
    only: no reviewer's live readiness, and no run folder is read again."""
    choice, source, problem = resolve_choice(main, "HARNESS_REVIEW_DRIVER", REVIEW_CHOICES)
    if source == "default":
        return None
    if problem:
        return UNAVAILABLE, f"the configured independent review is unavailable: {problem}"
    setting = f"HARNESS_REVIEW_DRIVER={choice}"
    numbers = tickets()
    if not numbers:
        return UNAVAILABLE, f"the independent review {setting} requires is unavailable: no ticket holds its rounds"
    for n in numbers:
        builders = builder_families(key, n)
        if not builders:
            return UNAVAILABLE, (f"the independent review {setting} requires is unavailable: no attempt of #{n} "
                                 "names the provider that built it")
        if (choice == "auto" and builders >= set(FAMILIES)) or choice in builders:
            return UNAVAILABLE, (f"the independent review {setting} requires is unavailable: "
                                 f"{', '.join(sorted(builders))} built #{n}")
        if not reviewed:
            return UNCOVERED, f"{setting} requires an independent review of the head, and there is no harness review"
        rounds = [r for r in load_rounds(key, n) if r.get("head") == reviewed]
        primary = rounds[-1].get("primary") if rounds else None
        if not rounds:
            why = f"#{n} has no local review round of it"
        elif not isinstance(primary, dict):
            why = "its round names no reviewer run (a legacy, Claude-only or Sol-paired review)"
        elif not (isinstance(primary.get("receipt_sha256"), str) and SHA256_HEX.fullmatch(primary["receipt_sha256"])):
            why = f"{primary.get('run')} is no bundle run with a receipt"
        elif primary.get("family") not in FAMILIES:
            why = f"{primary.get('run')} names no known family"
        elif primary["family"] in builders:
            why = f"{primary['family']} also built #{n}"
        elif primary.get("independent") is not True:
            why = "its round does not record the run independent"
        else:
            continue
        return UNCOVERED, f"{setting} requires an independent review, and the review of {reviewed[:7]} is not: {why}"
    return None
