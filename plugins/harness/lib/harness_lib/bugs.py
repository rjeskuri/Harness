"""The bug list behind harness-bugs: one line per bug in `<git common dir>/harness-bugs/bugs.md`, one file for the
main checkout and every linked worktree, never in git status. See docs/design.md (State).

A noted line is `- <text> [<id> <date> #<ticket> review private not <patterns> at <place>]`, the last five only when
given. The bracket is the one that the line's last character closes, so a text may hold any brackets, a place only
paired ones.
`- <text>` without such a bracket was typed by hand: the next `add` gives it an id and the day's date. `review` marks
a line that `sync_ticket` owns, one per finding of a ticket's recorded review rounds (#866).

A pattern (#867) is a section `## <number>. <title>`: `Change: <what removes the kind>`, any other `Key: value` lines,
then its bug lines. A line in any other section is open. `group` moves open lines into patterns as an answer says and
notes `Grouped: <time>, open <digest>` above the first section; `note_failure` puts `Failed: <time> <reason>` under it,
which the next success takes away (#868).

`check` stores what a look into the code found (#869): `Change:`, `Checked: <day> real|topic <lines>`, up to ten
`Also at: <path>:<line> | <why>` and `Covered by: #<ticket>, ...`; `not 1,4` in a line's bracket names the patterns that
a check took it out of. `fixed` stores `Fixed: <day> <lines>` and `planned` `Planned: <day> #<ticket> <lines>` (#958),
which goes with the first check that the pattern needs because it has grown since. A line with one of these keys in
another form is the owner's own text and stays.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
from contextlib import contextmanager

from harness_lib.cli import Problem
from harness_lib.repo import RepoError, repo_facts
from harness_lib.reviews import (dismissed, finding_key, finding_pattern, first_sentence, listed, load_rounds,
                                 reviewed_tickets, shortened, text_sha256)
from harness_lib.secret_patterns import COMPILED
from harness_lib.text import first_line, now_iso, one_line, write_text

LIMIT = 140  # characters in a text given to `add` or taken from a finding; a line typed by hand may be longer
TITLE_LIMIT, CHANGE_LIMIT = 80, 600  # characters in a new pattern's title and in its change
WHY_LIMIT, PLACES = 200, 10  # characters in another place's `at` and in its `why`; how many places are stored
MIN_LINES, MIN_TICKETS = 3, 2  # what a new pattern needs, and what a check must leave of one
EXAMPLES = 8  # lines of a pattern that a grouper gets
TOP, OVERDUE_DAYS = 3, 4  # patterns in `summary`; a grouping is overdue when more days than this have passed
HEADING = "## Not grouped"
NEW_FILE = f"""# Bugs

One line per bug: the kind of mistake first, then what goes wrong. To add one by hand, write `- <text>` under "Not grouped".

{HEADING}
"""
STAMP = re.compile(r"([0-9a-f]{8}) ([0-9]{4}-[0-9]{2}-[0-9]{2})(?= |$)")
MARKS = re.compile(r"(?: #([0-9]+))?( review)?( private)?(?: not ([1-9][0-9]*(?:,[1-9][0-9]*)*))?(?: at (.+))?")
PATTERN = re.compile(r"## ([1-9][0-9]*)\. +(\S.*)")
NOTES = ("Grouped: ", "Failed: ")  # how the head's lines start that tell of the last grouping
GROUPED = re.compile(r"Grouped: ([0-9]{4}-[0-9]{2}-[0-9]{2})T[0-9:]+Z, open ([0-9a-f]{8})\s*")
KEY = re.compile(r"([A-Za-z][A-Za-z -]*):(?: (.*))?")
DAY = "([0-9]{4}-[0-9]{2}-[0-9]{2})"
FORMS = {  # the values that `check`, `fixed` and `planned` write, by their key
    "Checked": re.compile(DAY + " (real|topic) ([0-9]{1,9})"),
    "Also at": re.compile(r"(.+?:[0-9]{1,9}) \| (.+)"),
    "Covered by": re.compile("#[0-9]{1,9}(?:, #[0-9]{1,9})*"),
    "Fixed": re.compile(DAY + " ([0-9]{1,9})"),
    "Planned": re.compile(DAY + " #([1-9][0-9]{0,8}) ([0-9]{1,9})"),
}
UNWRITABLE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")  # control characters, and halves that UTF-8 cannot hold


def _git(path, *args):
    try:
        return subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, encoding="utf-8",
                              errors="surrogateescape", stdin=subprocess.DEVNULL, timeout=60)
    except FileNotFoundError:
        raise Problem("git not found on PATH") from None
    except subprocess.TimeoutExpired:
        raise Problem(f"git {args[0]} timed out in {path}") from None


def _facts(repo):
    """(common git dir, state key) of the repository holding `repo`."""
    try:
        _root, common_dir, _main, key = repo_facts(repo, _git, first_line)
    except RepoError as err:
        raise Problem(str(err)) from None
    return common_dir, key


def _list_path(common_dir):
    return os.path.join(common_dir, "harness-bugs", "bugs.md")


def bugs_path(repo):
    """The absolute path of the bug list of the repository holding `repo`, whether or not it exists."""
    return _list_path(_facts(repo)[0])


def now():
    """The UTC second, as 2026-10-16T12:34:56Z; HARNESS_NOW (such a stamp) pins it."""
    pinned, stamp = os.environ.get("HARNESS_NOW", ""), "%Y-%m-%dT%H:%M:%SZ"
    if not pinned:
        return now_iso()
    try:
        return dt.datetime.strptime(pinned, stamp).strftime(stamp)
    except ValueError:
        raise Problem(f"HARNESS_NOW must be a UTC stamp YYYY-MM-DDTHH:MM:SSZ, not {pinned!r}") from None


def today():
    """The UTC day of `now`."""
    return now()[:10]


def redact(text):
    """`text` with every secret-shaped value replaced."""
    for _name, pattern in COMPILED:
        text = pattern.sub("[secret]", text)
    return text


def writable(text):
    """`text` as it may be written or sent: on one line, without a secret-shaped value or a control character."""
    return UNWRITABLE.sub("?", one_line(redact(text)))


def reason(err):
    """Why a run of Claude failed, for the exception `err`."""
    return writable(str(err) if isinstance(err, Problem) else f"{type(err).__name__}: {err}")


# --------------------------------------------------------------- one line
def _opening(text):
    """Where the bracket opens that the last character of `text` closes; -1 when there is none."""
    depth = 0
    if text.endswith("]"):
        for at in range(len(text) - 1, -1, -1):
            depth += {"]": 1, "[": -1}.get(text[at], 0)
            if depth == 0:
                return at
    return -1


def parse(line):
    """The fields of a `- <text>` line, id and date None when it was typed by hand, `not` only when it has that mark;
    None when it cannot be read."""
    body = line[2:].strip()
    entry = {"id": None, "date": None, "ticket": None, "at": None, "review": False, "private": False, "text": body}
    opening = _opening(body)
    inside = body[opening + 1:-1] if opening >= 0 else ""
    stamp = STAMP.match(inside)
    if stamp:
        marks = MARKS.fullmatch(inside, stamp.end())
        if not marks:                 # an id with marks this version does not know: never taken for a text
            return None
        entry.update(id=stamp[1], date=stamp[2], ticket=int(marks[1]) if marks[1] else None, at=marks[5],
                     review=bool(marks[2]), private=bool(marks[3]), text=body[:opening].rstrip())
        if marks[4]:
            entry["not"] = [int(number) for number in marks[4].split(",")]
    return entry if entry["text"] else None


def render(entry):
    """`<text> [<marks>]`, a noted line without its `- `; the text alone while it has no id."""
    if not entry["id"]:
        return entry["text"]
    marks = f"{entry['id']} {entry['date']}"
    if entry["ticket"] is not None:
        marks += f" #{entry['ticket']}"
    if entry["review"]:
        marks += " review"
    if entry["private"]:
        marks += " private"
    if entry.get("not"):
        marks += f" not {','.join(map(str, entry['not']))}"
    if entry["at"] is not None:
        marks += f" at {entry['at']}"      # last, because a path may hold spaces
    return f"{entry['text']} [{marks}]"


# --------------------------------------------------------------- the file
def _unreadable(path, index, why):
    return Problem(f"line {index + 1} of {path} {why}; nothing was changed")


def _load(path):
    """(lines, entries, patterns): the file's lines as they are (a new file's when it is missing or empty), the parsed
    bug lines, those of every `## ` section, by their index, and the patterns by number, each with its `heading`, `at`,
    that line's index, `title`, `change` ("" without one), `head`, its keys as {index: (key, value)}, and `bugs`, the
    indexes of its lines. Problem with the line's number for the first line that cannot be read."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except FileNotFoundError:
        data = b""
    except OSError as err:
        raise Problem(f"cannot open {path}: {err.strerror or err}") from None
    lines, entries, ids, section, ungrouped = [], {}, set(), False, False
    patterns, pattern = {}, None      # `pattern` is the one whose section the line is in
    for index, raw in enumerate((data if data.strip() else NEW_FILE.encode()).split(b"\n")):
        try:
            line = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise _unreadable(path, index, "is not UTF-8") from None
        lines.append(line)
        is_ungrouped = line.rstrip() == HEADING
        if line.startswith("## ") and not (is_ungrouped and ungrouped):     # that heading stands once
            section, ungrouped, pattern = True, ungrouped or is_ungrouped, None
            heading = PATTERN.fullmatch(line.rstrip())
            if heading:
                pattern = {"heading": heading[0], "at": index, "title": heading[2], "change": "", "head": {},
                           "bugs": []}
                if patterns.setdefault(int(heading[1]), pattern) is not pattern:
                    raise _unreadable(path, index, f"repeats the pattern number {heading[1]}")
        elif section and line.startswith("- "):
            entry = parse(line)
            if entry is None:
                raise _unreadable(path, index, "cannot be read as a bug")
            if entry["id"] in ids:
                raise _unreadable(path, index, f"repeats the id {entry['id']}")
            if entry["id"]:
                ids.add(entry["id"])
            entries[index] = entry
            if pattern:
                pattern["bugs"].append(index)
        elif pattern and not pattern["bugs"] and KEY.fullmatch(line.rstrip()):
            key, value = KEY.fullmatch(line.rstrip()).groups()
            value = (value or "").strip()
            pattern["head"][index] = key, value
            if key == "Change":
                pattern["change"] = pattern["change"] or value
        elif line.strip() and (section or line.startswith("- ")):
            raise _unreadable(path, index, f"cannot be read: a bug is `- <text>` under `{HEADING}`")
    if not ungrouped:
        raise Problem(f"{path} has no line `{HEADING}`; nothing was changed")
    return lines, entries, patterns


def _tickets(bugs):
    """How many tickets the lines come from; those without a ticket count as one ticket per day."""
    return len({entry["date"] if entry["ticket"] is None else entry["ticket"] for entry in bugs})


def _stored(pattern, key):
    """What `check`, `fixed` or `planned` stored under `key`, a match of its form for each line."""
    found = (FORMS[key].fullmatch(value) for name, value in pattern["head"].values() if name == key)
    return [match for match in found if match]


def _check(pattern):
    """The pattern's last check, {"verdict", "date", "count"}; None without one."""
    stored = _stored(pattern, "Checked")
    return {"verdict": stored[0][2], "date": stored[0][1], "count": int(stored[0][3])} if stored else None


def _is_topic(pattern):
    return (_check(pattern) or {}).get("verdict") == "topic"


def _needs_check(last, count):
    """Whether a pattern of `count` lines needs a check after its `last` one; a topic never does."""
    return last is None or last["verdict"] != "topic" and 2 * count >= 3 * last["count"]


def _state(pattern, bugs):
    """The pattern's check, whether it needs one, how many of its lines `bugs` are dated after the day it was marked
    fixed, None when it never was, and the ticket its fix is planned in, None without one."""
    last, fix, plan = _check(pattern), _stored(pattern, "Fixed"), _stored(pattern, "Planned")
    return {"check": last, "needs_check": _needs_check(last, len(bugs)),
            "since_fixed": sum((entry["date"] or "") > fix[0][1] for entry in bugs) if fix else None,
            "planned": int(plan[0][2]) if plan else None}


def is_private(pattern):
    """Whether all lines of the pattern, as `read` gives it, are private: then its title and its change would tell what
    they hide."""
    return 0 < pattern["private"] == pattern["count"]


def _read(path):
    """(what `read` gives, the patterns and the lines as `_load` gives them)."""
    lines, entries, patterns = _load(path)
    counts, home = [], {}
    for number, pattern in patterns.items():
        bugs = [entries[i] for i in pattern["bugs"]]
        home.update(dict.fromkeys(pattern["bugs"], number))
        counts.append({"number": number, "title": pattern["title"], "change": pattern["change"], "count": len(bugs),
                       "tickets": _tickets(bugs), "private": sum(entry["private"] for entry in bugs),
                       **_state(pattern, bugs)})
    return {"patterns": sorted(counts, key=lambda p: (-p["count"], p["number"])),
            "lines": [{**entry, "pattern": home.get(i)} for i, entry in entries.items()]}, patterns, lines


def read(path):
    """{"patterns", "lines"}: every pattern with its counts and its state, the largest first, and every bug line in file
    order with its pattern's number, None while it is open; both empty without a file."""
    return _read(path)[0]


def _numbered(patterns, number):
    if number not in patterns:
        raise Problem(f"there is no pattern {number}")
    return patterns[number]


def show(path, number, public=False):
    """Pattern `number` as `read` gives it, with the other `places`, the tickets it is `covered_by` and its `lines`.
    `public` leaves out the private lines and, when there is one, every place, their number then being `other_places`;
    it is a Problem for a private pattern."""
    data, patterns, _lines = _read(path)
    stored = _numbered(patterns, number)
    pattern = next(p for p in data["patterns"] if p["number"] == number)
    if public and is_private(pattern):
        raise Problem(f"pattern {number} is private")
    places = [{"at": place[1], "why": place[2]} for place in _stored(stored, "Also at")]
    hidden = {"places": [], "other_places": len(places)} if public and pattern["private"] and places else {}
    return {**pattern, "places": places,
            "covered_by": [int(n) for match in _stored(stored, "Covered by") for n in re.findall("[0-9]+", match[0])],
            **hidden, "lines": [entry for entry in data["lines"]
                                if entry["pattern"] == number and not (public and entry["private"])]}


@contextmanager
def lock(path):
    """One writer at a time: a lock on the folder of the file `path`, made when missing."""
    folder = os.path.dirname(path)
    try:
        os.makedirs(folder, exist_ok=True)
        handle = os.open(folder, os.O_RDONLY)
    except OSError as err:
        raise Problem(f"cannot open {folder}: {err.strerror or err}") from None
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def _append(lines, noted, heading=HEADING):
    """Put the `noted` lines at the end of the section under `heading`."""
    start = next(i for i, line in enumerate(lines) if line.rstrip() == heading) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    while not lines[end - 1].strip():
        end -= 1
    lines[end:end] = ([] if lines[end - 1].startswith("- ") else [""]) + noted


def _insert(lines, at, block):
    """Put the `block` before the line at index `at`, a blank line above it."""
    lines[at:at] = ([""] if at and lines[at - 1].strip() else []) + block


def _new_id(entries):
    ids = {entry["id"] for entry in entries.values()}
    while True:
        fresh = secrets.token_hex(4)
        if fresh not in ids:
            return fresh


def _give_ids(lines, entries):
    """Give every line typed by hand its id and date; whether there was one."""
    typed = [index for index, entry in entries.items() if entry["id"] is None]
    for index in typed:
        entries[index].update(id=_new_id(entries), date=today())
        lines[index] = f"- {render(entries[index])}"
    return bool(typed)


def _write(path, lines):
    write_text(path, "\n".join(lines).rstrip("\n") + "\n", prefix=".bugs-")


def _fits(at):
    """Whether the place reads back from a line's bracket: it is on one line, its brackets in pairs."""
    return len(at.splitlines()) == 1 and _opening(f"[{at}]") == 0


def _checked(text, at):
    """(text, at) as they are written; Problem, without the value, for one that must not be."""
    text = one_line(text)
    if not text:
        raise Problem("the text is empty")
    if len(text) > LIMIT:
        raise Problem(f"the text has {len(text)} characters, more than {LIMIT}")
    if at is not None:
        at = at.strip()
        if not _fits(at):
            raise Problem("--at takes one place on one line, its brackets in pairs")
    for what, value in (("text", text), ("place", at or "")):
        if redact(value) != value:
            raise Problem(f"the {what} holds a secret-shaped value")
    return text, at


def add(path, text, *, at=None, ticket=None, private=False):
    """Note a bug; (what happened, its fields), the first `added`, `already noted` or `now private`. The same text,
    ticket and place on the same day are one line, but never a review's, which goes when its finding does. Lines typed
    by hand get their id and date in the same write."""
    text, at = _checked(text, at)
    day = today()
    with lock(path):
        lines, entries, _patterns = _load(path)
        typed = _give_ids(lines, entries)
        wanted = {"date": day, "ticket": ticket, "at": at, "review": False, "text": text}
        index = next((i for i, entry in entries.items() if wanted.items() <= entry.items()), None)
        if index is None:
            entry, result = {"id": _new_id(entries), "private": private, **wanted}, "added"
            _append(lines, [f"- {render(entry)}"])
        elif private and not entries[index]["private"]:
            entry, result = entries[index], "now private"
            entry["private"] = True
            lines[index] = f"- {render(entry)}"
        else:
            entry, result = entries[index], "already noted"
        if typed or result != "already noted":
            _write(path, lines)
    return result, entry


# --------------------------------------------------------------- the patterns
def counted(n, word):
    """`1 line`, `2 lines`."""
    return f"{n} {word}" + ("" if n == 1 else "s")


def _open(entries, patterns):
    """The bug lines that are in no pattern, by their index."""
    grouped = {i for pattern in patterns.values() for i in pattern["bugs"]}
    return {i: entry for i, entry in entries.items() if i not in grouped}


def _digest(ids):
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()[:8]


def _notes(lines):
    """(the index of the first section, those of the `Grouped:` and the `Failed:` line above it, None without one)."""
    head = next(i for i, line in enumerate(lines) if line.startswith("## "))
    return head, *(next((i for i in range(head) if lines[i].startswith(note)), None) for note in NOTES)


def _set_notes(lines, new):
    """Put the lines `new` in the place of the `Grouped:` and the `Failed:` line."""
    head, *notes = _notes(lines)
    old = sorted(i for i in notes if i is not None)
    for i in reversed(old):
        del lines[i]
    if old:
        lines[old[0]:old[0]] = new
    else:
        _insert(lines, head, [*new, ""])


def _day(text):
    """The date in `text`, YYYY-MM-DD; None when it is no day of the calendar."""
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


def _last_success(lines):
    """(day, digest) of the `Grouped:` line; (None, None) without one that can be read."""
    _head, grouped, _failed = _notes(lines)
    noted = GROUPED.fullmatch(lines[grouped]) if grouped is not None else None
    day = _day(noted[1]) if noted else None
    return (day, noted[2]) if day else (None, None)


def last_grouping(path):
    """(the day of the last success or None, how many lines are open)."""
    lines, entries, patterns = _load(path)
    return _last_success(lines)[0], len(_open(entries, patterns))


def _overdue(lines, bugs, today):
    """{"since", "reason"} when the last success, or without one the oldest dated line, is more than OVERDUE_DAYS
    before `today`; None when it is not, or when there is no line. `since` is the success's day, None without one."""
    success = _last_success(lines)[0]
    oldest = min(filter(None, (_day(entry["date"]) for entry in bugs if entry["date"])), default=None)
    start = success or oldest
    if not bugs or start is None or (today - start).days <= OVERDUE_DAYS:
        return None
    failed = _notes(lines)[2]
    reason = lines[failed].strip().split(None, 2)[2:] if failed is not None else []      # `Failed: <time> <reason>`
    return {"since": success.isoformat() if success else None, "reason": reason[0] if reason else "no run since"}


def is_proposal(pattern):
    """Whether the digest and the manager's list (#966) propose the fix of a pattern that `_current` gives: it needs no
    check, and no ticket has its fix yet."""
    return not pattern["planned"] and not pattern["needs_check"]


def _current(data, patterns):
    """The patterns of `_read` that are not dealt with, the largest first: no topic, none without a line and no fixed
    one without a later line. A private one's title and change are None."""
    return [{**pattern, **({"title": None, "change": None} if is_private(pattern) else {})}
            for pattern in data["patterns"] if pattern["count"] and pattern["since_fixed"] != 0
            and not _is_topic(patterns[pattern["number"]])]


def proposals(path):
    """Every pattern whose fix is proposed (`is_proposal`), as `_current` gives it; none without a file. Only reads."""
    data, patterns, _lines = _read(path)
    return [pattern for pattern in _current(data, patterns) if is_proposal(pattern)]


def summary(common_dir, today):
    """What the digest says about the bug list on the UTC day `today`, a date (#870); None without a file. {"top": the
    TOP largest patterns of `_current`, one with a planned fix after all without, "more": how many others there are,
    "overdue": see `_overdue`}. `fixed` is the day of the fix, None without one, `places` the number of other places.
    Only reads."""
    path = _list_path(common_dir)
    try:
        os.stat(path)
    except FileNotFoundError:
        return None
    except OSError:      # _load says why it cannot be opened
        pass
    data, patterns, lines = _read(path)
    shown = _current(data, patterns)
    shown.sort(key=lambda pattern: pattern["planned"] is not None)      # stable: the largest first in each half
    top = []
    for pattern in shown[:TOP]:
        fix, places = (_stored(patterns[pattern["number"]], key) for key in ("Fixed", "Also at"))
        top.append({**{key: pattern[key] for key in ("number", "title", "change", "count", "private", "needs_check",
                                                     "since_fixed", "planned")},
                    "fixed": fix[0][1] if fix else None, "places": len(places)})
    return {"top": top, "more": len(shown) - len(top), "overdue": _overdue(lines, data["lines"], today)}


def nothing_new(path, fresh=False):
    """Whether there is nothing to ask a grouper: no line is open, or the open ones are those that the last success
    left; with `fresh`, there is no line at all. That is a success too and is noted, but makes no file."""
    with lock(path):
        lines, entries, patterns = _load(path)
        ids = {entry["id"] for entry in _open(entries, patterns).values()}
        if fresh:
            ask = bool(entries)
        else:      # a line typed by hand has no id yet, so it is new
            ask = bool(ids) and (None in ids or _digest(ids) != _last_success(lines)[1])
        if ask:
            return False
        if os.path.exists(path):
            _set_notes(lines, [f"Grouped: {now()}, open {_digest(ids)}"])
            _write(path, lines)
    return True


def note_failure(path, reason):
    """Write `Failed: <time> <reason>` under the `Grouped:` line and change nothing else; how many lines are open."""
    with lock(path):
        lines, entries, patterns = _load(path)
        _head, grouped, _failed = _notes(lines)
        _set_notes(lines, ([] if grouped is None else [lines[grouped]]) + [f"Failed: {now()} {reason}"])
        _write(path, lines)
    return len(_open(entries, patterns))


def request(path, fresh=False):
    """What a grouper gets: the patterns, but for the topics, each with up to EXAMPLES of its lines, and every open
    line, with `not` for the patterns it was taken out of; with `fresh` no pattern and every line, without that mark.
    Lines typed by hand get their id first."""
    with lock(path):
        lines, entries, patterns = _load(path)
        if _give_ids(lines, entries):
            _write(path, lines)
    if fresh:
        patterns = {}
    return {"patterns": [{"number": number, "title": pattern["title"], "change": pattern["change"],
                          "examples": [entries[i]["text"] for i in pattern["bugs"][:EXAMPLES]]}
                         for number, pattern in patterns.items() if not _is_topic(pattern)],
            "lines": [{key: entry[key] for key in ("id", "text", "ticket", *(() if fresh else ("not",)))
                       if key in entry}
                      for entry in _open(entries, patterns).values()]}


def read_answer(file):
    """What `file` holds, for `group` and `check`."""
    try:
        with open(file, "rb") as fh:
            return fh.read()
    except OSError as err:
        raise Problem(f"cannot read the answer {redact(file)}: {err.strerror or err}") from None


def parsed(text):
    """What an answer's JSON `text` holds."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError) as err:
        raise Problem(f"the answer is not JSON: {err}") from None


def answer_text(value, limit, what):
    """An answer's text `value` as it is written, on one line; Problem, without the value, for one that must not be."""
    text = one_line(value) if isinstance(value, str) else ""
    if not text:
        raise Problem(f"{what} is missing")
    if len(text) > limit:
        raise Problem(f"{what} has {len(text)} characters, more than {limit}")
    if redact(text) != text:
        raise Problem(f"{what} holds a secret-shaped value")
    if UNWRITABLE.search(text):
        raise Problem(f"{what} holds a control character")
    return text


def _answer(text):
    """The answer in `text`, an object with the lists `lines` and `new`; what they hold is not checked yet."""
    answer = parsed(text)
    if not isinstance(answer, dict) or not all(isinstance(answer.get(key), list) for key in ("lines", "new")):
        raise Problem("the answer is not an object with the lists `lines` and `new`")
    return answer


def _new_patterns(items):
    """{key: {"title", "change"}} of an answer's `new`, the texts as they are written; Problem, without the value, for
    the first that must not be."""
    found = {}
    for place, item in enumerate(items, 1):
        key = item.get("key") if isinstance(item, dict) else None
        if not isinstance(key, str) or key in found:
            raise Problem(f"new pattern {place} has no key of its own")
        found[key] = {field: answer_text(item.get(field), limit, f"the {field} of new pattern {place}")
                      for field, limit in (("title", TITLE_LIMIT), ("change", CHANGE_LIMIT))}
    return found


def _placed(items, offered, numbers, new):
    """({pattern: [line index]}, how many were skipped) of an answer's `lines`, a pattern by its number or by its key
    in `new`. Skipped are an id that was not `offered` and one named before; Problem for a pattern that does not
    exist, and when every entry is skipped."""
    into, named, skipped = {}, set(), 0
    for item in items:
        if not isinstance(item, dict) or "pattern" not in item:
            raise Problem("an entry of the answer's `lines` is not an object with an id and a pattern")
        bug, pattern = item.get("id"), item["pattern"]
        if pattern is not None:
            if type(pattern) not in (int, str):      # not isinstance: true would be the number 1
                raise Problem("the answer names a pattern by something that is no number, key or null")
            if pattern not in (new if isinstance(pattern, str) else numbers):
                name = shortened(one_line(redact(str(pattern))), 40)
                raise Problem(f"the answer names pattern {name!r}, which does not exist")
        if not isinstance(bug, str) or bug not in offered or bug in named:
            skipped += 1
            continue
        named.add(bug)
        if pattern is not None:
            into.setdefault(pattern, []).append(offered[bug])
    if skipped and not named:
        raise Problem("no entry of the answer names an open line")
    return into, skipped


def _too_small(bugs):
    """Why the lines are no pattern of their own; None when they are."""
    if len(bugs) < MIN_LINES:
        return f"{counted(len(bugs), 'line')}, at least {MIN_LINES} needed"
    if _tickets(bugs) < MIN_TICKETS:
        return f"lines of {counted(_tickets(bugs), 'ticket')}, at least {MIN_TICKETS} needed"
    return None


def group(path, text, fresh=False, sent=None):
    """Check the answer in `text` and move the open lines into patterns as it says, or change nothing (Problem).
    `fresh` drops the patterns there are, with their checks and the lines' `not` marks, and places every line again. A
    topic takes no line, and no pattern takes one that a check took out of it: such a line stays open. A new pattern
    that is too small is left out, its lines stay open. `sent` are the ids of the lines that the
    grouper got (None: all): no other line is placed, and the noted digest leaves the others out, so that the next run
    asks about them.
    {"grouped", "new_patterns": [number], "open", "skipped", "left_out": [{"title", "why"}]}."""
    answer, stamp = _answer(text), now()
    new = _new_patterns(answer["new"])
    with lock(path):
        lines, entries, patterns = _load(path)
        _give_ids(lines, entries)
        was_open, kept = _open(entries, patterns), {} if fresh else patterns
        unplaced = {entry["id"]: i for i, entry in _open(entries, kept).items()}
        offered = {bug: i for bug, i in unplaced.items() if sent is None or bug in sent}
        into, skipped = _placed(answer["lines"], offered, kept, new)
        left_out, added, number = [], {}, max(kept, default=0)
        for key, pattern in new.items():
            bugs = into.pop(key, [])
            why = _too_small([entries[i] for i in bugs])
            if why:
                left_out.append({"title": pattern["title"], "why": why})
            else:
                number += 1
                added[number] = {**pattern, "bugs": bugs}
        if fresh and not added:
            raise Problem("the answer has no new pattern that can be used, so --fresh would leave none")
        for old, bugs in into.items():
            into[old] = [i for i in bugs if not _is_topic(kept[old]) and old not in entries[i].get("not", ())]
        for i, entry in entries.items():
            if fresh and entry.pop("not", None):
                lines[i] = f"- {render(entry)}"
        moved = {i for bugs in [*into.values(), *(pattern["bugs"] for pattern in added.values())] for i in bugs}
        still_open = {bug: i for bug, i in unplaced.items() if i not in moved}
        note = f"Grouped: {stamp}, open {_digest(bug for bug in still_open if bug in offered)}"
        _write(path, _regrouped(lines, moved, {kept[old]["heading"]: bugs for old, bugs in into.items() if bugs},
                                added, [i for i in still_open.values() if i not in was_open], fresh, note))
    return {"grouped": len(moved), "new_patterns": list(added), "open": len(still_open), "skipped": skipped,
            "left_out": left_out}


def _regrouped(lines, moved, into, added, freed, fresh, note):
    """The file's lines after a grouping: the `moved` lines (indexes) under the headings in `into` and in the `added`
    patterns, which stand before HEADING; with `fresh` without the old patterns, whose `freed` lines are open again;
    `note` as the head's `Grouped:` line."""
    out, dropped = [], False
    for i, line in enumerate(lines):
        if line.startswith("## "):
            dropped = fresh and PATTERN.fullmatch(line.rstrip()) is not None
        if not dropped and i not in moved:
            out.append(line)
    for heading, bugs in into.items():
        _append(out, [lines[i] for i in sorted(bugs)], heading)
    if freed:
        _append(out, [lines[i] for i in freed])
    block = []
    for number, pattern in added.items():
        block += [f"## {number}. {pattern['title']}", "", f"Change: {pattern['change']}", "",
                  *(lines[i] for i in sorted(pattern["bugs"])), ""]
    if block:
        _insert(out, next(i for i, line in enumerate(out) if line.rstrip() == HEADING), block)
    _set_notes(out, [note])
    return out


# --------------------------------------------------------------- a check, a plan and a fix
def _result(text):
    """The checked result in `text`, {"verdict", "keep", "change", "places", "tickets"}: `keep` None without one, the
    `change` "" for a topic without one. Problem, without the value, for the first thing in it that must not be."""
    result = parsed(text)
    verdict = result.get("verdict") if isinstance(result, dict) else None
    if verdict not in ("real", "partly", "topic"):
        raise Problem("the answer is not an object with the `verdict` real, partly or topic")
    keep, change = result.get("keep"), result.get("change")
    if keep is None and verdict == "partly":
        raise Problem("the answer is partly, but has no `keep`")
    if keep is not None:
        if not isinstance(keep, list) or not all(isinstance(bug, str) for bug in keep):
            raise Problem("the answer's `keep` is not a list of line ids")
        if len(set(keep)) < len(keep):
            raise Problem("the answer's `keep` names a line twice")
    change = ("" if verdict == "topic" and change in (None, "")
              else answer_text(change, CHANGE_LIMIT, "the answer's change"))
    places, tickets = ([] if result.get(key) is None else result[key] for key in ("places", "tickets"))
    if not isinstance(places, list) or not all(isinstance(place, dict) for place in places):
        raise Problem("the answer's `places` is not a list of objects")
    places = [{key: answer_text(place.get(key), WHY_LIMIT, f"the `{key}` of place {n}") for key in ("at", "why")}
              for n, place in enumerate(places, 1)]
    for n, place in enumerate(places, 1):
        if not re.fullmatch(".+:[0-9]+", place["at"]):
            raise Problem(f"the `at` of place {n} is not <path>:<line>")
    if not isinstance(tickets, list) or not all(type(n) is int and 0 < n < 10 ** 9 for n in tickets):
        raise Problem("the answer's `tickets` is not a list of ticket numbers")
    return {"verdict": verdict, "keep": keep, "change": change, "places": places,
            "tickets": list(dict.fromkeys(tickets))}


def _existing(common_dir, places):
    """Those of the `places` that are in the main checkout's last commit, which the common git dir's HEAD names."""
    lengths, found = {}, []
    for place in places:
        file, _colon, line = place["at"].rpartition(":")
        if file not in lengths:
            blob = _git(common_dir, "cat-file", "blob", f"HEAD:{file}")
            text = "" if blob.returncode else blob.stdout
            lengths[file] = text.count("\n") + (text != "" and not text.endswith("\n"))
        if 1 <= int(line) <= lengths[file]:
            found.append(place)
    return found


def _others(lines, pattern, *keys):
    """The pattern's `Key: value` lines but for what `check`, `fixed` or `planned` stored under `keys`."""
    return [lines[i] for i, (key, value) in pattern["head"].items()
            if not (key in keys and FORMS[key].fullmatch(value))]


def _set_head(lines, pattern, keys):
    """Put the `keys` lines in the place of all that the pattern has above its bugs."""
    start = end = pattern["at"] + 1
    while end < len(lines) and (end in pattern["head"] or not lines[end].strip()):
        end += 1
    lines[start:end] = ["", *keys, ""]


def checkable(path, number):
    """Pattern `number` as `show` gives it, for a look into the code; Problem when it has no line. Lines typed by hand
    get their id first, because a result's `keep` names a line by it."""
    pattern = show(path, number)
    if not pattern["lines"]:
        raise Problem(f"pattern {number} has no line to check")
    if all(entry["id"] for entry in pattern["lines"]):
        return pattern
    with lock(path):
        lines, entries, _patterns = _load(path)
        if _give_ids(lines, entries):
            _write(path, lines)
    return show(path, number)


def _content(title, change, entries):
    return title, change, [render(entry) for entry in entries]


def check(path, number, text, asked=None, tickets=None):
    """Check the result in `text` of a look into the code and store it with pattern `number`, or change nothing
    (Problem). The lines that its `keep` does not name are open again and marked. When too few would stay, the pattern
    is a topic; a topic keeps its lines and its change. `asked` is what `checkable` gave before the look: when the
    pattern is not the same any more, its number may be another one's, and the result is refused. Of the result's
    tickets only those in `tickets` are stored, unless that is None. The note of a planned fix goes when the pattern
    needs this check and did not need one with the lines it was planned for. {"number", "verdict", "why": what made it a
    topic though the result says otherwise, or None, "stay", "back", "places": how many are stored, "left_out": how many
    do not exist, "over_limit": how many exist beyond the first PLACES}."""
    result = _result(text)
    if tickets is not None:
        result["tickets"] = [n for n in result["tickets"] if n in tickets]
    found = _existing(os.path.dirname(os.path.dirname(path)), result["places"])
    with lock(path):
        lines, entries, patterns = _load(path)
        pattern = _numbered(patterns, number)
        if asked and (_content(asked["title"], asked["change"], asked["lines"])
                      != _content(pattern["title"], pattern["change"], [entries[i] for i in pattern["bugs"]])):
            raise Problem(f"pattern {number} changed while Claude looked into the code, so nothing was stored")
        _give_ids(lines, entries)
        keep, bugs = result["keep"], {entries[i]["id"]: i for i in pattern["bugs"]}
        if not set(keep or ()) <= set(bugs):
            raise Problem(f"the answer's `keep` names a line that pattern {number} does not have")
        topic, why, back = result["verdict"] == "topic", None, []
        if keep is not None and not topic:
            why = _too_small([entries[bugs[bug]] for bug in keep])
            topic = why is not None
            back = [] if topic else [i for bug, i in bugs.items() if bug not in keep]
        change, stay = pattern["change"] if topic else result["change"], len(bugs) - len(back)
        others = _others(lines, pattern, "Checked", "Also at", "Covered by", "Planned")
        if pattern["change"]:      # the first one with a value counts; another one is left alone
            others.remove(next(lines[i] for i, (key, value) in pattern["head"].items() if key == "Change" and value))
        last, plan = _check(pattern), _stored(pattern, "Planned")
        if plan and (not _needs_check(last, len(bugs)) or _needs_check(last, int(plan[0][3]))):
            others.append(f"Planned: {plan[0][1]} #{plan[0][2]} {stay}")      # growth counts from this check on
        freed = []
        for i in back:
            entries[i]["not"] = sorted({*entries[i].get("not", ()), number})
            freed.append(f"- {render(entries[i])}")
        for i in reversed(back):      # they stand below the head, whose indexes stay
            del lines[i]
        _set_head(lines, pattern, [
            *([f"Change: {change}"] if change else []), f"Checked: {today()} {'topic' if topic else 'real'} {stay}",
            *(f"Also at: {place['at']} | {place['why']}" for place in found[:PLACES]),
            *(["Covered by: " + ", ".join(f"#{n}" for n in result["tickets"])] if result["tickets"] else []), *others])
        if freed:
            _append(lines, freed)
        _write(path, lines)
    return {"number": number, "verdict": "topic" if topic else "real", "why": why, "stay": stay, "back": len(back),
            "places": len(found[:PLACES]), "left_out": len(result["places"]) - len(found),
            "over_limit": len(found[PLACES:])}


def _note(path, number, key, mark=""):
    """Store `<key>: <today> <mark><lines>` with pattern `number`, in place of an earlier one; {"number", "date",
    "count"}. Its lines typed by hand get their date now, because a later one would make them count as come back after
    a fix."""
    with lock(path):
        lines, entries, patterns = _load(path)
        pattern, day = _numbered(patterns, number), today()
        _give_ids(lines, entries)
        count = len(pattern["bugs"])
        _set_head(lines, pattern, [*_others(lines, pattern, key), f"{key}: {day} {mark}{count}"])
        _write(path, lines)
    return {"number": number, "date": day, "count": count}


def planned(path, number, ticket):
    """Note that the fix of pattern `number` was planned today in `ticket`; {"number", "date", "count", "ticket"}."""
    if ticket >= 10 ** 9:      # its line could not be read back
        raise Problem(f"#{ticket} is no ticket number")
    return {**_note(path, number, "Planned", f"#{ticket} "), "ticket": ticket}


def fixed(path, number):
    """Note that pattern `number` was fixed today; {"number", "date", "count"}."""
    return _note(path, number, "Fixed")


# --------------------------------------------------------------- the reviews' lines
def _review_entry(bug, ticket, f, rnd):
    """The line's fields for finding `f` as round `rnd` recorded it, `bug` its id; the text not cut yet, and no place
    when the bracket cannot hold it."""
    at = finding_key(f)[0].strip()
    if at and f.get("line"):
        at = f"{at}:{f['line']}"
    day = str(rnd.get("at") or "")[:10]
    return {"id": bug, "date": day if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day) else today(), "ticket": ticket,
            "at": at if _fits(at) else None, "review": True, "private": False,
            "text": finding_pattern(f) or first_sentence(f.get("body") or "") or "(no body)"}


def sync_ticket(common_dir, ticket, rounds):
    """Bring the ticket's review lines in step with its recorded `rounds`: one line for each finding, by ticket and
    body, that a round has in blocking, low or outside and none dismissed. A line that is there, in any section, stays
    as it is; a review line of the ticket without such a finding goes; no other line changes, and none at all without
    a round. {"added": [id], "removed": [id], "skipped": [place]}: skipped are the findings whose line would hold a
    secret-shaped value, their places redacted."""
    done = {"added": [], "removed": [], "skipped": []}
    if not rounds:
        return done
    gone = {finding_key(f)[1] for rnd in rounds for f in dismissed(rnd)}
    found = {}
    for rnd in rounds:
        for f in listed(rnd, "blocking") + listed(rnd, "low") + listed(rnd, "outside"):
            body = finding_key(f)[1]
            if body not in gone:
                found.setdefault(text_sha256(f"{ticket}\n{body}")[:8], (f, rnd))
    path = _list_path(common_dir)
    with lock(path):
        lines, entries, _patterns = _load(path)
        noted, new = {entry["id"] for entry in entries.values()}, []
        for bug, (f, rnd) in found.items():
            if bug in noted:
                continue
            entry = _review_entry(bug, ticket, f, rnd)
            if any(redact(value) != value for value in (entry["text"], entry["at"] or "")):   # before the text is cut
                done["skipped"].append(one_line(redact(f"#{ticket} at {entry['at'] or 'no place'}")))
                continue
            entry["text"] = shortened(entry["text"], LIMIT)
            new.append(f"- {render(entry)}")
            done["added"].append(bug)
        stale = [i for i, entry in entries.items()
                 if entry["review"] and entry["ticket"] == ticket and entry["id"] not in found]
        done["removed"] = [entries[i]["id"] for i in stale]
        for i in reversed(stale):
            del lines[i]
        if new:
            _append(lines, new)
        if new or stale:
            _write(path, lines)
    return done


def sync(repo, ticket=None):
    """sync_ticket from the recorded rounds of `ticket`, or of every ticket, in the repository holding `repo`; what it
    did, together."""
    common_dir, key = _facts(repo)
    read(_list_path(common_dir))      # refuses a list that cannot be read also when no ticket has a round
    done = {"added": [], "removed": [], "skipped": []}
    for number in reviewed_tickets(key) if ticket is None else [ticket]:
        for name, items in sync_ticket(common_dir, number, load_rounds(key, number)).items():
            done[name] += items
    return done
