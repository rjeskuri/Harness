"""What the tests of the golden page share (ticket #955): the installed template and its placeholders, read here
independently of the tool under test.
"""

from __future__ import annotations

import os
import re

TEMPLATE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "golden.md")
PARTS = 6  # goal, live now, how the parts fit, decisions in force, dead ends, where everything else is
COMMENT = re.compile(r"<!--.*?-->", re.S)  # a note to whoever edits the page, never a placeholder
PLACEHOLDER = re.compile(r"<[^<>\n]+>")


def without_comments(text):
    """`text` with its HTML comments blank, its line breaks kept."""
    return COMMENT.sub(lambda comment: re.sub(r"[^\n]", " ", comment.group()), text)


def placeholders(text):
    """(line, placeholder) of each `<...>` of `text` outside its comments."""
    return [(number, found) for number, line in enumerate(without_comments(text).split("\n"), 1)
            for found in PLACEHOLDER.findall(line)]
