"""What the tests of a run of `harness-golden review` share (test_golden_review.py for one project, ticket #962, and
test_golden_nightly.py for all of them, ticket #963): the scripted `claude` and `gh`, which every run of the tool gets
here, and what an answer and a project's settings look like. Not collected.

A module that uses ReviewTest imports setUpModule and tearDownModule with it. The scripted Claude is one for the module,
so `answers`, or `provide`, says what it does from then on and forgets its calls so far.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gitrepo_support  # noqa: E402
import golden_support  # noqa: E402
from claude_support import CALLER_USER, install, provide  # noqa: E402
from golden_support import ENTRY, GoldenTest, tearDownModule  # noqa: E402,F401

APP, SETTINGS = "src/app.py", ".claude/settings.json"
ON_PAGE = (f"{ENTRY}:3", "The parts are in")      # a place in the entry page of the template
NOTHING = {"findings": [], "known": []}      # a good answer
OFF = {"HARNESS_GOLDEN_REVIEW": "off"}

_FAKE = {}


def setUpModule():
    golden_support.setUpModule()
    _FAKE["root"] = golden_support._ROOT["path"]
    _FAKE["claude"] = install(_FAKE["root"])
    _FAKE["gh"] = os.path.join(_FAKE["root"], "gh")
    with open(_FAKE["gh"], "w", encoding="utf-8") as fh:
        fh.write(f'#!/bin/sh\nexec "{sys.executable}" "{os.path.join(HERE, "fakegh.py")}" "$@"\n')
    os.chmod(_FAKE["gh"], 0o755)
    gitrepo_support.register_inproc_fakegh(_FAKE["gh"])


def settings(**env):
    return json.dumps({"env": env})


def finding(title, *proof, kind="contradiction"):
    return {"kind": kind, "title": title, "change": "Say it in one place.", "private": False,
            "proof": [{"at": at, "quote": quote} for at, quote in proof]}


class ReviewTest(GoldenTest):
    """harness-golden with the scripted programs; gh answers from gh.json in the test's folder."""

    def fakes(self):
        """The environment that names them: without these the tool would look for the real ones on PATH."""
        return {"HARNESS_CLAUDE": _FAKE["claude"], "HARNESS_GH": _FAKE["gh"],
                "FAKEGH_SCENARIO": os.path.join(self.tmp, "gh.json"),
                "USER": CALLER_USER, "ANTHROPIC_API_KEY": "synthetic-key"}

    def run_tool(self, *args, cwd=None, **extra):
        return super().run_tool(*args, cwd=cwd, **{**self.fakes(), **extra})

    def answers(self, answer, **how):
        """What Claude answers from now on, a text as it is and anything else as JSON; its calls are forgotten."""
        provide(_FAKE["root"], [""], reply=answer if isinstance(answer, str) else json.dumps(answer), **how)

    def leftovers(self):
        """The processes that a run left, {pid: command}: each command has the scripted Claude's path in it."""
        p = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, check=True,
                           timeout=20)
        rows = (line.split(None, 1) for line in p.stdout.splitlines() if _FAKE["claude"] in line)
        return {int(pid): command for pid, command in rows}

    def stop_leftovers(self):
        for pid in self.leftovers():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
