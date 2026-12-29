"""The bug list behind harness-bugs: one line per bug in `<git common dir>/harness-bugs/bugs.md`, one file for the
main checkout and every linked worktree, never in git status. See docs/design.md (State).

A noted line is `- <text> [<id> <date> #<ticket> private at <place>]`, the last three only when given. The bracket
is the one that the line's last character closes, so a text may hold any brackets, a place only paired ones.
`- <text>` without such a bracket was typed by hand: the next write gives it an id and the day's date.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import os
import re
import secrets
import subprocess
from contextlib import contextmanager

from harness_lib.cli import Problem
from harness_lib.repo import RepoError, repo_facts
from harness_lib.secret_patterns import COMPILED
from harness_lib.text import first_line, one_line, write_text

LIMIT = 140  # characters in a text given to `add`; a line typed by hand may be longer
HEADING = "## Not grouped"
NEW_FILE = f"""# Bugs

One line per bug: the kind of mistake first, then what goes wrong. To add one by hand, write `- <text>` under "Not grouped".

{HEADING}
"""
STAMP = re.compile(r"([0-9a-f]{8}) ([0-9]{4}-[0-9]{2}-[0-9]{2})(?= |$)")
MARKS = re.compile(r"(?: #([0-9]+))?( private)?(?: at (.+))?")


def _git(path, *args):
    try:
        return subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, encoding="utf-8",
                              errors="surrogateescape", stdin=subprocess.DEVNULL, timeout=60)
    except FileNotFoundError:
        raise Problem("git not found on PATH") from None
    except subprocess.TimeoutExpired:
        raise Problem(f"git {args[0]} timed out in {path}") from None


def bugs_path(repo):
    """The absolute path of the bug list of the repository holding `repo`, whether or not it exists."""
    try:
        common_dir = repo_facts(repo, _git, first_line)[1]
    except RepoError as err:
        raise Problem(str(err)) from None
    return os.path.join(common_dir, "harness-bugs", "bugs.md")


def today():
    """The UTC day; HARNESS_NOW (a UTC stamp) pins it."""
    pinned = os.environ.get("HARNESS_NOW", "")
    if not pinned:
        return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    try:
        return dt.datetime.strptime(pinned, "%Y-%m-%dT%H:%M:%SZ").strftime("%Y-%m-%d")
    except ValueError:
        raise Problem(f"HARNESS_NOW must be a UTC stamp YYYY-MM-DDTHH:MM:SSZ, not {pinned!r}") from None


def redact(text):
    """`text` with every secret-shaped value replaced."""
    for _name, pattern in COMPILED:
        text = pattern.sub("[secret]", text)
    return text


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
    """The fields of a `- <text>` line, id and date None when it was typed by hand; None when it cannot be read."""
    body = line[2:].strip()
    entry = {"id": None, "date": None, "ticket": None, "at": None, "private": False, "text": body}
    opening = _opening(body)
    inside = body[opening + 1:-1] if opening >= 0 else ""
    stamp = STAMP.match(inside)
    if stamp:
        marks = MARKS.fullmatch(inside, stamp.end())
        if not marks:                 # an id with marks this version does not know: never taken for a text
            return None
        entry.update(id=stamp[1], date=stamp[2], ticket=int(marks[1]) if marks[1] else None, at=marks[3],
                     private=bool(marks[2]), text=body[:opening].rstrip())
    return entry if entry["text"] else None


def render(entry):
    """`<text> [<marks>]`, a noted line without its `- `; the text alone while it has no id."""
    if not entry["id"]:
        return entry["text"]
    marks = f"{entry['id']} {entry['date']}"
    if entry["ticket"] is not None:
        marks += f" #{entry['ticket']}"
    if entry["private"]:
        marks += " private"
    if entry["at"] is not None:
        marks += f" at {entry['at']}"      # last, because a path may hold spaces
    return f"{entry['text']} [{marks}]"


# --------------------------------------------------------------- the file
def _unreadable(path, index, why):
    return Problem(f"line {index + 1} of {path} {why}; nothing was changed")


def _load(path):
    """(lines, entries): the file's lines as they are (a new file's when it is missing or empty) and the parsed bug
    lines by their index. Problem with the line's number for the first line that cannot be read."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except FileNotFoundError:
        data = b""
    except OSError as err:
        raise Problem(f"cannot open {path}: {err.strerror or err}") from None
    lines, entries, ids, section = [], {}, set(), False
    for index, raw in enumerate((data if data.strip() else NEW_FILE.encode()).split(b"\n")):
        try:
            line = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise _unreadable(path, index, "is not UTF-8") from None
        lines.append(line)
        if line.rstrip() == HEADING and not section:
            section = True
        elif section and line.startswith("- "):
            entry = parse(line)
            if entry is None:
                raise _unreadable(path, index, "cannot be read as a bug")
            if entry["id"] in ids:
                raise _unreadable(path, index, f"repeats the id {entry['id']}")
            if entry["id"]:
                ids.add(entry["id"])
            entries[index] = entry
        elif line.strip() and (section or line.startswith(("- ", "## "))):
            raise _unreadable(path, index, f"cannot be read: a bug is `- <text>` under `{HEADING}`")
    if not section:
        raise Problem(f"{path} has no line `{HEADING}`; nothing was changed")
    return lines, entries


def read(path):
    """Every bug line in file order; [] without a file."""
    return list(_load(path)[1].values())


@contextmanager
def _lock(path):
    """One writer at a time: a lock on the list's folder, made when missing."""
    folder = os.path.dirname(path)
    try:
        os.makedirs(folder, exist_ok=True)
        lock = os.open(folder, os.O_RDONLY)
    except OSError as err:
        raise Problem(f"cannot open {folder}: {err.strerror or err}") from None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)


def _checked(text, at):
    """(text, at) as they are written; Problem, without the value, for one that must not be."""
    text = one_line(text)
    if not text:
        raise Problem("the text is empty")
    if len(text) > LIMIT:
        raise Problem(f"the text has {len(text)} characters, more than {LIMIT}")
    if at is not None:
        at = at.strip()
        if len(at.splitlines()) != 1 or _opening(f"[{at}]") != 0:
            raise Problem("--at takes one place on one line, its brackets in pairs")
    for what, value in (("text", text), ("place", at or "")):
        if redact(value) != value:
            raise Problem(f"the {what} holds a secret-shaped value")
    return text, at


def add(path, text, *, at=None, ticket=None, private=False):
    """Note a bug; (what happened, its fields), the first `added`, `already noted` or `now private`. The same text,
    ticket and place on the same day are one line. Lines typed by hand get their id and date in the same write."""
    text, at = _checked(text, at)
    day = today()
    with _lock(path):
        lines, entries = _load(path)
        ids = {entry["id"] for entry in entries.values()}

        def new_id():
            fresh = secrets.token_hex(4)
            while fresh in ids:
                fresh = secrets.token_hex(4)
            ids.add(fresh)
            return fresh

        changed = {index for index, entry in entries.items() if entry["id"] is None}
        for index in changed:
            entries[index].update(id=new_id(), date=day)
        wanted = {"date": day, "ticket": ticket, "at": at, "text": text}
        index = next((i for i, entry in entries.items() if wanted.items() <= entry.items()), None)
        if index is None:
            while not lines[-1].strip():
                lines.pop()
            if lines[-1].rstrip() == HEADING:
                lines.append("")
            index, result = len(lines), "added"
            entries[index] = {"id": new_id(), "date": day, "ticket": ticket, "at": at, "private": private, "text": text}
            lines.append("")
            changed.add(index)
        elif private and not entries[index]["private"]:
            entries[index]["private"], result = True, "now private"
            changed.add(index)
        else:
            result = "already noted"
        for i in changed:
            lines[i] = f"- {render(entries[i])}"
        if changed:
            write_text(path, "\n".join(lines).rstrip("\n") + "\n", prefix=".bugs-")
    return result, entries[index]
