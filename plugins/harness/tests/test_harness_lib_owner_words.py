"""Tests for harness_lib/owner_words.py: what the owner typed into a Claude Code session, whichever of the two forms
Claude Code wrote it in, and the marks that tell the harness's own comments from his.

Run: python3 -m unittest discover -s plugins/harness/tests -p test_harness_lib_owner_words.py -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from harness_lib import autoland, owner_comments, owner_words, pr_core  # noqa: E402


def waiting(text, kind="human", uuid="u-1", at="2026-12-30T18:00:00.000Z") -> dict:
    """A message that reached a waiting session."""
    return {"type": "user", "uuid": uuid, "timestamp": at, "origin": {"kind": kind},
            "message": {"role": "user", "content": text}}


def working(text, kind="human", uuid="u-2", at="2026-12-30T18:01:00.000Z") -> dict:
    """A message that reached a session at work."""
    return {"type": "attachment", "uuid": uuid, "timestamp": at,
            "attachment": {"type": "queued_command", "prompt": text, "commandMode": "prompt", "origin": {"kind": kind}}}


class TypedMessagesTests(unittest.TestCase):
    def read(self, *lines) -> list:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "session.jsonl"
            path.write_text("".join(f"{line if isinstance(line, str) else json.dumps(line)}\n" for line in lines),
                            encoding="utf-8")
            return list(owner_words.typed_messages(str(path)))

    def test_both_forms_in_order_with_id_and_time(self):
        found = self.read(waiting("1. yes"), working([{"type": "text", "text": "stop"}, {"type": "image"}]),
                          waiting([{"type": "text", "text": "go"}, {"type": "text", "text": "on"}], uuid="u-3"))
        self.assertEqual(found, [
            {"text": "1. yes", "id": "u-1", "at": "2026-12-30T18:00:00.000Z"},
            {"text": "stop", "id": "u-2", "at": "2026-12-30T18:01:00.000Z"},
            {"text": "go\non", "id": "u-3", "at": "2026-12-30T18:00:00.000Z"}])

    def test_what_others_sent_is_not_his(self):
        quoting = {"type": "assistant", "message": {"role": "assistant", "content": 'origin {"kind": "human"}'}}
        other = {"type": "attachment", "attachment": {"type": "file", "origin": {"kind": "human"}, "prompt": "x"}}
        found = self.read(waiting("done", "task-notification"), working("done", "task-notification"),
                          waiting("yes", "peer"), working("yes", "peer"), quoting, other, '{"origin": {"kind": "human"',
                          '["human"]', waiting("mine"))
        self.assertEqual([message["text"] for message in found], ["mine"])

    def test_a_missing_transcript_is_an_error(self):
        with self.assertRaises(OSError):
            list(owner_words.typed_messages("/nowhere/session.jsonl"))


class MarksTests(unittest.TestCase):
    def test_the_marks_are_the_ones_the_harness_writes(self):
        self.assertEqual(set(owner_words.MARKS), {owner_comments.MARKER, autoland.REVIEW_MARKER, pr_core.MARKER})


if __name__ == "__main__":
    unittest.main()
