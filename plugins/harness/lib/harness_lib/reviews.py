"""Review rounds: one ticket's harness reviews, recorded by `harness-pr findings` and read by
`harness-work stage`. One folder per ticket at ~/.claude/harness/repos/<key>/reviews/<ticket>/,
holding `rounds.json` (the list of rounds, oldest first), `rulings.json` (the `Ruling:` lines
gathered so far) and `tickets.json` (the out-of-scope findings ticketed so far, each
{"key": [path, body], "number": n}). A round is

    {"round": 1, "at": "2026-10-26T10:00:00Z", "head": "<sha>", "base": "<sha>",
     "blocking": [...], "low": [...], "outside": [...], "pr": null, "review_id": null}

and each finding is {"path", "line", "severity", "body"} as harness-pr's load_findings normalises
it, plus `pattern`, the kind of mistake in one line, when the reviewer named it (#866: for bugs.md,
never posted). A round may also hold `dismissed` (#515): the findings the owner dismissed (dismissals.py),
each with `from` (blocking, low or outside), `why` and `url` added. See docs/design.md (State).

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import hashlib
import os
import re

from harness_lib.text import harness_home, one_line, read_json, write_json

PREFIX = ".reviews-"
SENTENCE_END = re.compile(r"[.!?](?= |$)")


# --------------------------------------------------------------- paths
def reviews_dir(key, ticket):
    """~/.claude/harness/repos/<key>/reviews/<ticket>."""
    return harness_home("repos", key, "reviews", str(ticket))


def rounds_path(key, ticket):
    return os.path.join(reviews_dir(key, ticket), "rounds.json")


def rulings_path(key, ticket):
    return os.path.join(reviews_dir(key, ticket), "rulings.json")


def tickets_path(key, ticket):
    return os.path.join(reviews_dir(key, ticket), "tickets.json")


def reviewed_tickets(key):
    """The numbers of the tickets with a reviews folder, in order; [] when there is none."""
    try:
        names = os.listdir(harness_home("repos", key, "reviews"))
    except FileNotFoundError:
        return []
    return sorted(int(name) for name in names if re.fullmatch(r"[1-9][0-9]*", name))


# --------------------------------------------------------------- rounds
def load_rounds(key, ticket):
    """The ticket's rounds, oldest first; [] when rounds.json is missing, unreadable or not a list."""
    rounds = read_json(rounds_path(key, ticket))
    return [r for r in rounds if isinstance(r, dict)] if isinstance(rounds, list) else []


def _number(rnd, fallback):
    k = rnd.get("round")
    return k if isinstance(k, int) and not isinstance(k, bool) else fallback


def save_round(key, ticket, rnd):
    """Record `rnd` and return it numbered: the latest round's number plus one, or, when its `head`
    equals the latest round's, in place of that round with its number. Any `round` in `rnd` is
    ignored."""
    rounds = load_rounds(key, ticket)
    latest = rounds[-1] if rounds else None
    if latest is not None and latest.get("head") == rnd.get("head"):
        k = _number(latest, len(rounds))
        rounds.pop()
    else:
        k = _number(latest, len(rounds)) + 1 if latest is not None else 1
    saved = {"round": k}
    saved.update((name, value) for name, value in rnd.items() if name != "round")
    rounds.append(saved)
    write_json(rounds_path(key, ticket), rounds, prefix=PREFIX)
    return saved


def latest_round(key, ticket):
    """The ticket's latest round, or None when none is recorded."""
    rounds = load_rounds(key, ticket)
    return rounds[-1] if rounds else None


def listed(rnd, name):
    """The findings in the round's list `name`, [] when absent or broken."""
    found = rnd.get(name) if isinstance(rnd, dict) else None
    return [f for f in found if isinstance(f, dict)] if isinstance(found, list) else []


def blocking(rnd):
    """The round's blocking findings (high or medium, on a file the ticket changed)."""
    return listed(rnd, "blocking")


def dismissed(rnd):
    """The round's dismissed findings (its optional `dismissed` list), [] when absent or broken."""
    return listed(rnd, "dismissed")


def finding_pattern(f):
    """The `pattern` of a finding or a verdict on one line; "" when it is absent, blank or not a text."""
    pattern = f.get("pattern")
    # JSON can hold a lone surrogate, which a UTF-8 file cannot: it becomes "?"
    return one_line(pattern.encode("utf-8", "replace").decode("utf-8")) if isinstance(pattern, str) else ""


def first_sentence(text):
    """The text's first sentence on one line, without its closing `.`, `!` or `?`."""
    text = one_line(text)
    m = SENTENCE_END.search(text)
    return text[:m.start()] if m else text


def shortened(text, limit):
    """`text`, or its start and `…` in at most `limit` characters, cut at a word when it can."""
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    word = cut.rsplit(" ", 1)[0].rstrip(" .,;:")
    return (word if len(word) >= limit // 2 else cut.rstrip()) + "…"


# --------------------------------------------------------------- rulings
def load_rulings(key, ticket):
    """The `Ruling:` lines recorded for the ticket, in first-seen order; [] when none or broken."""
    rulings = read_json(rulings_path(key, ticket))
    return [r for r in rulings if isinstance(r, str)] if isinstance(rulings, list) else []


def add_rulings(key, ticket, lines):
    """Add the `lines` not yet recorded (by text, first-seen order kept) and return all of them.
    The file is written only when something new arrives."""
    rulings = load_rulings(key, ticket)
    new = [line for i, line in enumerate(lines) if line not in rulings and line not in lines[:i]]
    if new:
        rulings += new
        write_json(rulings_path(key, ticket), rulings, prefix=PREFIX)
    return rulings


# --------------------------------------------------------------- the GPT check's brief
def text_sha256(text):
    """The sha256 hex digest of `text` encoded as UTF-8: harness-pr's `brief_sha256`, the digest of the
    exact brief Sol checked, saved in the paired findings' receipt and compared before a saved result is
    posted (#514). The tools make no digest themselves, so it lives here."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------- out-of-scope tickets
def finding_key(f):
    """The key an out-of-scope finding is ticketed under: [path, body], whatever its line or severity."""
    return [str(f.get("path") or ""), str(f.get("body") or "")]


def load_tickets(key, ticket):
    """The out-of-scope tickets made for the ticket, oldest first, each {"key": [path, body], "number": n};
    [] when none or broken."""
    found = read_json(tickets_path(key, ticket))
    if not isinstance(found, list):
        return []
    return [t for t in found if isinstance(t, dict) and isinstance(t.get("key"), list)
            and isinstance(t.get("number"), int) and not isinstance(t.get("number"), bool)]


def add_ticket(key, ticket, finding, number):
    """Record that `finding` became ticket `number` and return every ticket recorded. A key already
    recorded keeps its first number and writes nothing."""
    tickets = load_tickets(key, ticket)
    k = finding_key(finding)
    if any(t["key"] == k for t in tickets):
        return tickets
    tickets.append({"key": k, "number": number})
    write_json(tickets_path(key, ticket), tickets, prefix=PREFIX)
    return tickets
