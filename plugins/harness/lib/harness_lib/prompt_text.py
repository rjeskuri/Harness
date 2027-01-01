"""How a project's texts stand in a prompt for Claude: for `harness-bugs check` and `harness-golden review` (#960).

Files and documents pass the filter of snapshot.py and are numbered here. Every other text passes `clean` or `place`.
See docs/design.md (harness_lib).
"""
from __future__ import annotations

import re

from harness_lib import bugs
from harness_lib.snapshot import PATH_TOKEN, path_category

HIDDEN = "[private path]"
# A secret's pattern ends with the first line of a private key, and the key itself stands below that.
KEY_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)


def clean(text, private):
    """`text` as it may be sent: on one line, with no secret-shaped value and no path that is kept back, be it for its
    name or for one of the patterns `private`."""
    def shown(match):
        name = match[0].strip("/").rstrip(".")
        return HIDDEN if ("/" in name or "." in name) and path_category(name, private) else match[0]
    return PATH_TOKEN.sub(shown, bugs.writable(KEY_BLOCK.sub("[secret]", text)))


def file_of(at):
    """The path in a place, without its line numbers."""
    return re.sub(r":[0-9][0-9,-]*$", "", at)


def place(at, private):
    """The place `at` as it may be sent; judged whole first, because a path may hold spaces."""
    return HIDDEN if path_category(file_of(at), private) else clean(at, private)


def numbered(text):
    """The lines of a file, each after its number and a `|`. So whatever a file holds, no line of it can pass for a line
    of the prompt's frame, which starts with `=== `."""
    lines = text.split("\n")
    if not lines[-1]:
        lines.pop()
    return [f"{number}|{' '.join(line.splitlines())}" for number, line in enumerate(lines, 1)]
