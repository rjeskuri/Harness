"""The findings of the daily review behind `harness-golden review`, `list`, `show`, `planned` and `drop`: places in a
project that no longer agree, in `<git common dir>/harness-golden/findings.json`, one file for the main checkout and
every linked worktree, never in git status. See docs/design.md (State).

The file is {"findings": [...], "reviewed": {"sha", "at"}, "last_run": {"at", "outcome", "reason"}}. `reviewed` is the
commit of the last review whose answer was good and the time that it was stored, `last_run` how the last review ended,
also one that stored no answer. Keys this version does not know stay. A finding has `number`, `kind`, `title`, `change`,
`private`, `proof` ([{"at": "<path>:<line>", "quote"}]), `sha`, the commit it was proven in, `state` (`open`, `closed`:
it no longer holds, `dropped`: the owner ended it) and `why` it ended, null while it is open. An open one whose fix is
planned also has `planned`, the number of its ticket (#964). An ended finding stays, so its number is never given again.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import json
import os
import posixpath
import re

from harness_lib import bugs, golden
from harness_lib.backups import SHA_RE
from harness_lib.cli import Problem
from harness_lib.issues import Issues, Rest
from harness_lib.snapshot import common_dir
from harness_lib.text import one_line, write_json

KINDS = ("contradiction", "disagree", "rule", "decision")
TITLE_LIMIT, CHANGE_LIMIT, QUOTE_LIMIT, WHY_LIMIT = 120, 600, 200, 200  # characters
MOST = 5  # new findings stored from one answer
PLACE = re.compile(r"(.+):([0-9]{1,9})")
GONE = "none of its quotes is in its file any more"
LEFT = "left for the next night"  # the outcome of a project that was due and had no turn in a pass over all projects


# --------------------------------------------------------------- the file
def findings_path(repo):
    """The absolute path of the findings of the repository holding `repo`, whether or not it exists."""
    return os.path.join(str(common_dir(golden.toplevel(repo))), "harness-golden", "findings.json")


def _is_finding(item):
    """Whether `item` of the file has every field that this module reads, in its type."""
    return (isinstance(item, dict) and type(item.get("number")) is int and isinstance(item.get("private"), bool)
            and all(isinstance(item.get(key), str) for key in ("kind", "title", "change", "sha", "state"))
            and isinstance(item.get("why"), (str, type(None))) and isinstance(item.get("proof"), list)
            and type(item.get("planned")) in (int, type(None))
            and all(isinstance(place, dict) and isinstance(place.get("at"), str) and PLACE.fullmatch(place["at"])
                    and isinstance(place.get("quote"), str) for place in item["proof"]))


def _load(path):
    """What the file holds, without one an object with no findings; Problem when it cannot be read."""
    try:
        with open(path, "rb") as fh:
            data = json.loads(fh.read().decode("utf-8"))
    except FileNotFoundError:
        return {"findings": []}
    except OSError as err:
        raise Problem(f"cannot open {path}: {err.strerror or err}") from None
    except (ValueError, RecursionError) as err:
        raise Problem(f"cannot read {path}: {err}; nothing was changed") from None
    found = data.get("findings") if isinstance(data, dict) else None
    if not isinstance(found, list) or not all(map(_is_finding, found)):
        raise Problem(f"cannot read {path}: it does not hold a list of findings; nothing was changed")
    return data


def _write(path, data):
    write_json(path, data, prefix=".findings-")


def _numbered(data, number):
    for finding in data["findings"]:
        if finding["number"] == number:
            return finding
    raise Problem(f"there is no finding {number}")


def listed(path, ended=False):
    """The open findings in the order of their numbers, with `ended` also the closed and dropped ones."""
    return [finding for finding in _load(path)["findings"] if ended or finding["state"] == "open"]


def reviewed(path):
    """The commit of the last review whose answer was good, None when the file names none."""
    last = _load(path).get("reviewed")
    sha = last.get("sha") if isinstance(last, dict) else None
    return sha if isinstance(sha, str) and SHA_RE.fullmatch(sha) else None


def last_run(path):
    """How the last review ended, {"at", "outcome", "reason"}, each a text or None; None before the first one."""
    last = _load(path).get("last_run")
    if not isinstance(last, dict):
        return None
    return {key: last[key] if isinstance(last.get(key), str) else None for key in ("at", "outcome", "reason")}


def waiting(path):
    """The place of the file's project in a pass over all projects, the lowest first: one that the last pass left over,
    then one that was never reviewed, then the one reviewed longest ago."""
    last, done = (found if isinstance(found, dict) else {} for found in map(_load(path).get, ("last_run", "reviewed")))
    return last.get("outcome") != LEFT, str(done.get("at") or "")


def show(path, number, public=False):
    """Finding `number`; with `public` a Problem, without its text, for a private one."""
    finding = _numbered(_load(path), number)
    if public and finding["private"]:
        raise Problem(f"finding {number} is private")
    return finding


def planned(path, number, ticket):
    """Note that the fix of the open finding `number` is planned in `ticket`, in place of an earlier one, and give the
    finding."""
    with bugs.lock(path):
        data = _load(path)
        finding = _numbered(data, number)
        if finding["state"] != "open":
            raise Problem(f"finding {number} is {finding['state']}, so there is no fix to plan")
        finding["planned"] = ticket
        _write(path, data)
    return finding


def _end(finding, state, why):
    finding.update(state=state, why=why)
    finding.pop("planned", None)


def drop(path, number, why):
    """End finding `number` for good, a closed one too, and give it."""
    why = bugs.answer_text(why, WHY_LIMIT, "the why")
    with bugs.lock(path):
        data = _load(path)
        finding = _numbered(data, number)
        _end(finding, "dropped", why)
        _write(path, data)
    return finding


def note_run(path, outcome, reason=None):
    """Write that a review ended now without an answer to store, and change nothing else."""
    with bugs.lock(path):
        data = _load(path)
        data["last_run"] = {"at": bugs.now(), "outcome": outcome, "reason": reason}
        _write(path, data)


# --------------------------------------------------------------- an answer
def _place(at, what):
    """The place `at` with its path and line in their plain form; Problem, without the value, for one that must not
    be."""
    match = PLACE.fullmatch(at) if isinstance(at, str) else None
    if not match or bugs.UNWRITABLE.search(at):
        raise Problem(f"{what} is not <path>:<line>")
    if bugs.redact(at) != at:
        raise Problem(f"{what} holds a secret-shaped value")
    path = posixpath.normpath(match[1])
    if path.startswith("/") or path.split("/")[0] == "..":
        raise Problem(f"{what} is outside the repository")
    return f"{path}:{int(match[2])}"


def _finding(item, what):
    """An answer's finding as it is written; Problem, without the value, for the first thing in it that must not be."""
    if not isinstance(item, dict):
        raise Problem(f"{what} is not an object")
    if item.get("kind") not in KINDS:
        raise Problem(f"the kind of {what} is not one of {', '.join(KINDS)}")
    if not isinstance(item.get("private"), bool):
        raise Problem(f"`private` of {what} is not true or false")
    proof = item.get("proof")
    if not isinstance(proof, list) or not all(isinstance(place, dict) for place in proof):
        raise Problem(f"the proof of {what} is not a list of objects")
    return {"kind": item["kind"], "title": bugs.answer_text(item.get("title"), TITLE_LIMIT, f"the title of {what}"),
            "change": bugs.answer_text(item.get("change"), CHANGE_LIMIT, f"the change of {what}"),
            "private": item["private"],
            "proof": [{"at": _place(place.get("at"), f"place {n} of {what}"),
                       "quote": bugs.answer_text(place.get("quote"), QUOTE_LIMIT, f"quote {n} of {what}")}
                      for n, place in enumerate(proof, 1)]}


def _answer(text):
    """(findings, {number: (holds, why)}) of the answer in `text`, all of it checked but the proof."""
    answer = bugs.parsed(text)
    if not isinstance(answer, dict) or not all(isinstance(answer.get(key), list) for key in ("findings", "known")):
        raise Problem("the answer is not an object with the lists `findings` and `known`")
    known = {}
    for n, item in enumerate(answer["known"], 1):
        what = f"known finding {n} of the answer"
        number, holds = (item.get("number"), item.get("holds")) if isinstance(item, dict) else (None, None)
        if type(number) is not int or not isinstance(holds, bool):      # not isinstance: true would be the number 1
            raise Problem(f"{what} is not an object with a number and `holds` true or false")
        if number in known:
            raise Problem(f"{what} repeats a number")
        known[number] = holds, bugs.answer_text(item.get("why"), WHY_LIMIT, f"the why of {what}")
    return [_finding(item, f"finding {n} of the answer") for n, item in enumerate(answer["findings"], 1)], known


# --------------------------------------------------------------- the proof
def _split(place):
    path, line = PLACE.fullmatch(place["at"]).groups()
    return path, int(line)


def _read_lines(top, sha, findings):
    """{path: its lines, a run of spaces as one} of each file of the commit that the `findings` name; a symlink or a
    submodule is no file."""
    entries = golden.read_entries(top, sha)
    named = {_split(place)[0] for finding in findings for place in finding["proof"]}
    paths = [path for path in sorted(named & entries.keys())
             if entries[path][0] not in (golden.SYMLINK, golden.SUBMODULE)]
    texts = golden.read_blobs(top, [entries[path][1] for path in paths])
    return {path: [one_line(line) for line in text.split("\n")] for path, text in zip(paths, texts)}


def _unproven(finding, lines):
    """Why the finding is refused; None when it has two places or more and every quote stands at its line."""
    if len({place["at"] for place in finding["proof"]}) < 2:
        return "fewer than two places"
    for place in finding["proof"]:
        path, line = _split(place)
        if path not in lines:
            return f"the commit has no file {path}"
        if not 1 <= line <= len(lines[path]) or place["quote"] not in lines[path][line - 1]:
            return f"the quote does not stand at {place['at']}"
    return None


def _has_quote(finding, lines):
    """Whether one of the finding's quotes is still in its file, on any line."""
    return any(place["quote"] in line for place in finding["proof"] for line in lines.get(_split(place)[0], ()))


def _keys(finding):
    """What makes two findings the same one: the kind with the path and the text of one place."""
    return {(finding["kind"], _split(place)[0], place["quote"]) for place in finding["proof"]}


def _closed(top, tickets):
    """Those of the `tickets` that are closed on GitHub; one that gh cannot read counts as open."""
    issues, closed = Issues(Rest(top)), set()
    for ticket in tickets:
        try:
            found = issues.view(ticket, "state")
        except Problem:
            continue
        if found and found["state"] == "CLOSED":
            closed.add(ticket)
    return closed


def review(repo, text, sha=None):
    """Store what the answer in `text` found in the commit `sha` (None: the project's main branch), or change nothing
    (Problem). First the open findings that no longer hold are closed, and a planned one that the answer says still
    holds loses its ticket when that is closed. Then a proven finding is new unless an open or a dropped one is the
    same. The commit is the reviewed one from now on, also when nothing was found.
    {"sha", "new": [finding], "closed": [finding], "refused": [{"title", "why"}], "known", "left", "unknown"}, the last
    three counts: known findings, new ones beyond the five, and numbers in the answer's `known` that no finding has."""
    items, said = _answer(text)
    top = golden.toplevel(repo)
    path = findings_path(top)
    sha, now = golden.resolve(top, golden.MAIN_REFS if sha is None else (sha,)), bugs.now()
    done = {"sha": sha, "new": [], "closed": [], "refused": [], "known": 0, "left": 0, "unknown": 0}
    still = {number for number, (holds, _why) in said.items() if holds}
    # gh is asked before the lock, so that no other call waits for it.
    closed = _closed(top, {finding["planned"] for finding in listed(path)
                           if finding.get("planned") and finding["number"] in still})
    with bugs.lock(path):
        data = _load(path)
        stored = data["findings"]
        still_open = [finding for finding in stored if finding["state"] == "open"]
        lines = _read_lines(top, sha, items + still_open)
        for finding in still_open:
            holds, why = said.get(finding["number"], (True, ""))
            if not holds or not _has_quote(finding, lines):
                _end(finding, "closed", GONE if holds else why)
                done["closed"].append(finding)
            elif finding["number"] in still and finding.get("planned") in closed:
                del finding["planned"]
        done["unknown"] = len(said.keys() - {finding["number"] for finding in stored})
        number = max((finding["number"] for finding in stored), default=0)
        seen = set().union(*(_keys(finding) for finding in stored if finding["state"] != "closed"))
        for item in items:
            refusal = _unproven(item, lines)
            if refusal:
                done["refused"].append({"title": item["title"], "why": refusal})
            elif not seen.isdisjoint(_keys(item)):
                done["known"] += 1
            elif len(done["new"]) == MOST:
                done["left"] += 1
            else:
                number += 1
                finding = {"number": number, **item, "sha": sha, "state": "open", "why": None}
                seen |= _keys(finding)
                stored.append(finding)
                done["new"].append(finding)
        data["reviewed"] = {"sha": sha, "at": now}
        data["last_run"] = {"at": now, "outcome": "reviewed", "reason": None}
        _write(path, data)
    return done
