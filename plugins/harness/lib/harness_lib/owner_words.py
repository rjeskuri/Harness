"""What the owner typed into a Claude Code session, read from its transcript: the one reader for whoever has to know
his own words (hooks/land_owner.py), and the marks that tell his comments from the harness's.

Claude Code (2.1.358) writes a typed message in one of two forms. Typed while the session waits, it is an entry whose
top-level `origin` is {"kind": "human"}. Typed while Claude works, it is an entry of type `attachment` whose
`attachment` has type `queued_command`, an `origin` of its own and the text in `prompt`; it is never written again in
the first form. Both forms also carry what is not his, told apart by the origin alone: a background task's notice
(`task-notification`) and another agent's message (`peer`). The shapes are Claude Code's own and undocumented.

It reads and never writes. Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import json

# What the harness puts in every comment and review it posts, all of them under the owner's own login: a comment on a
# ticket or a pull request (owner_comments.MARKER), a review and its threads (autoland.REVIEW_MARKER).
MARKS = ("<!-- harness -->", "<!-- harness-review -->")


def message_text(content) -> str:
    """The text of a message's content: a string, or the text blocks of a list, one to a line."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def typed_messages(path):
    """Each message the owner typed, in the order the session got them: {"text", "id", "at"} (the entry's uuid and
    timestamp, None when it has none). A line that is not a JSON object (half-written, malformed) is skipped; OSError
    when the file cannot be read."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"human"' not in line:
                continue
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(entry, dict):
                continue
            queued = entry.get("attachment") if entry.get("type") == "attachment" else None
            if isinstance(queued, dict) and queued.get("type") == "queued_command":
                origin, content = queued.get("origin"), queued.get("prompt")
            else:
                message = entry.get("message")
                origin, content = entry.get("origin"), message.get("content") if isinstance(message, dict) else None
            if isinstance(origin, dict) and origin.get("kind") == "human":
                yield {"text": message_text(content), "id": entry.get("uuid"), "at": entry.get("timestamp")}
