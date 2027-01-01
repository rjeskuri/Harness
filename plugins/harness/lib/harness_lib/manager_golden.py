"""The three kinds of items under Needs you that come from files on this Mac (#966): an open finding of the daily review
(`finding`), a pattern of bugs whose fix the digest proposes (`pattern`), and a golden page that is missing, stale or
not filled in (`golden`). golden_findings.py, bugs.py and golden.py read them; no gh call and no model. manager.py puts
the items into the list and prints text() for `harness-manager show`. Contract: docs/contracts/bin-tools.md,
harness-manager.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import functools
import threading
import time

from harness_lib import bugs, golden, golden_findings
from harness_lib.cli import Problem

BUDGET = 10         # seconds for the files of all projects, which are read side by side
MOST = 3            # items of one kind that are listed for a project; the others are counted
FILES = {"finding": "the findings of the daily review", "pattern": "the bug patterns", "golden": "the golden page",
         None: "its findings, bug patterns and golden page"}        # what could not be read, None: none of the three
KINDS = ("finding", "pattern", "golden")
COUNTED = {"finding": ("more finding", "harness-golden list"), "pattern": ("more pattern", "harness-bugs list")}
PAGE_TICKETS = {"write the golden page of this project", "bring the golden page up to date"}    # their titles (#961)


@functools.lru_cache(maxsize=None)      # the pane asks every five seconds
def _paths(main):
    """The files of the findings and of the bugs; they stay where they are."""
    return golden_findings.findings_path(main), bugs.bugs_path(main)


@functools.lru_cache(maxsize=None)
def _checked(main, sha):
    """What `harness-golden check` finds in a commit, which is the same each time."""
    return golden.check(main, refs=(sha,))


def _item(project, kind, number, title, what, command):
    """An item as manager.py lists it. A yes starts nothing yet, so `yes` is null; the command is the owner's to type."""
    return {"id": f"{kind}{f':{number}' if number else ''}:{project.name}", "kind": kind, "project": project.name,
            "ticket": None, "pr": None, "title": title, "url": None, "what": what,
            "suggestion": f"yes: plan it in a Claude chat opened in {project.path}", "command": command,
            "follow_ups": [], "yes": None, "frees": 0}


def state_id(item):
    """What numbers.json calls an item of these kinds: its id without the project's name, `finding:4` or `golden`."""
    return item["id"][:-len(f":{item['project']}")]


def _findings(project, main):
    """The open findings without a planned fix, the newest first."""
    found = [finding for finding in golden_findings.listed(_paths(main)[0]) if not finding.get("planned")]
    for finding in sorted(found, key=lambda finding: finding["number"], reverse=True):
        n, hidden = finding["number"], finding["private"]
        places = [] if hidden else list(dict.fromkeys(place["at"] for place in finding["proof"]))[:2]
        yield _item(project, "finding", n, "a private finding" if hidden else finding["title"],
                    ", ".join([f"finding {n}", *places]), f"/harness:plan fix finding {n}")


def _patterns(project, main):
    """The patterns that the digest would propose, the largest first."""
    for pattern in bugs.proposals(_paths(main)[1]):
        n, what = pattern["number"], f"pattern {pattern['number']}"
        if pattern["title"]:
            what += f", {bugs.counted(pattern['count'], 'bug')}"
            what += f", {pattern['since_fixed']} since it was fixed" if pattern["since_fixed"] else ""
        yield _item(project, "pattern", n, pattern["title"] or "a private pattern", what,
                    f"/harness:plan fix bug pattern {n}")


def _page(project, main):
    """One item when the main branch has no golden page, or one that is stale or not filled in."""
    found = _checked(main, golden.resolve(main, golden.MAIN_REFS))
    what = ["missing"] if found["missing"] else []
    if found["stale"]:
        what.append(f"stale, {found['commits_behind']} source commits since the documents last changed")
    if found["unfilled"]:
        what.append(f"not filled in, {bugs.counted(len(found['unfilled']), 'placeholder')} left")
    if what:
        yield _item(project, "golden", None, golden.ENTRY, "; ".join(what), "/harness:plan write the golden page")


def _read(project, main):
    """{kind: its items, or why they cannot be read}; {None: why} for a repository that cannot be read."""
    def attempt(read_one, *args):
        try:
            return read_one(*args)
        except Exception as err:        # one file never stops the others
            return str(err) if isinstance(err, Problem) else f"{type(err).__name__}: {err}"
    paths = attempt(_paths, main)
    if isinstance(paths, str):
        return {None: paths}
    return {kind: attempt(lambda items: list(items(project, main)), items)
            for kind, items in zip(KINDS, (_findings, _patterns, _page))}


def read(projects):
    """What _read gives for each of `projects`, (project, its main checkout), side by side; {} for a None."""
    found = [{None: f"timed out after {BUDGET} s"} if row else {} for row in projects]

    def fill(i, row):
        found[i] = _read(*row)
    # Daemons, as in manager.read_all: nothing waits for a dead disk.
    threads = [threading.Thread(target=fill, args=(i, row), daemon=True) for i, row in enumerate(projects) if row]
    limit = time.monotonic() + BUDGET
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0, limit - time.monotonic()))
    return list(found)


def has_ticket(issues):
    """Whether one of a project's open `issues` is the ticket for its golden page."""
    return any(" ".join(issue["title"].split()).casefold() in PAGE_TICKETS for issue in issues)


def text(row, path):
    """The whole text behind an item of the project in the folder `path`: the change with the places that prove it. A
    private one has no text here, and a pattern none of its private lines."""
    if row["kind"] == "golden":
        return f"{row['title']} is {row['what']}.\n`harness-golden check` in the project prints every place."
    n = int(state_id(row).split(":")[1])
    if row["kind"] == "finding":
        finding = golden_findings.show(_paths(path)[0], n)
        if finding["private"]:
            return f"It is private: `harness-golden show {n}` in the project prints it."
        return "\n".join([f"Change: {finding['change']}", "", "Proof:",
                          *(f"  {place['at']}: {place['quote']}" for place in finding["proof"])])
    file = _paths(path)[1]
    if bugs.is_private(bugs.show(file, n)):
        return f"It is private: `harness-bugs show {n}` in the project prints it."
    pattern = bugs.show(file, n, public=True)
    lines = [f"Change: {pattern['change'] or 'none given'}",
             *(f"Also at: {place['at']} | {place['why']}" for place in pattern["places"])]
    if "other_places" in pattern:
        lines.append(f"{bugs.counted(pattern['other_places'], 'other place')} not shown, because it has private lines")
    lines += ["", *(bugs.render(entry) for entry in pattern["lines"])]
    if pattern["private"]:
        lines.append(f"{bugs.counted(pattern['private'], 'private line')} not shown")
    return "\n".join(lines)
