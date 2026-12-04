#!/usr/bin/env python3
"""Translate Codex SessionStart and PostToolUse events into the Claude hooks' input (#573).

Run with no arguments; reads one Codex hook event on stdin and dispatches on hook_event_name.

- SessionStart: runs session_brief.py with a Claude-shaped SessionStart event and no CLAUDE_ENV_FILE (Codex has
  none, so the brief writes no export), and answers with its brief as
  hookSpecificOutput.additionalContext, the only field passed back (Codex parses SessionStart JSON strictly).
- PostToolUse for a shell (Bash) or apply_patch call: runs after_edit.py with a Claude-shaped Bash event, or one
  Write/Edit event per patch path (codex_pretool.patch_files, resolved against cwd plus tool_input.workdir). The
  secret findings go back as exit 2 with the findings on stderr, which Codex hands the model as feedback.

Fails open: any error of its own exits 0 with one stderr line. See docs/design.md (Codex events adapter).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
_LIB = str(HOOKS.parent / "lib")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)
if str(HOOKS) not in sys.path:
    sys.path.insert(0, str(HOOKS))
try:
    from harness_lib.hookio import emit, hook_cwd, read_input, run_fail_open
except Exception as exc:
    sys.stderr.write(f"codex_events.py: cannot load harness_lib from {_LIB}: {' '.join(str(exc).split())}\n")
    sys.exit(0)

BRIEF_SECONDS = 20  # session_brief.py's Claude timeout
SCAN_SECONDS = 50   # all after_edit.py runs of one event, inside the registered 60-second timeout
BASE_KEYS = ("session_id", "transcript_path", "permission_mode")


def child_env() -> dict:
    env = dict(os.environ)
    env.pop("CLAUDE_ENV_FILE", None)
    return env


def run_hook(name: str, event: dict, timeout: float):
    return subprocess.run(
        [sys.executable, str(HOOKS / name)], input=json.dumps(event), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout, env=child_env(),
    )


def session_start(data: dict) -> None:
    event = {k: data[k] for k in (*BASE_KEYS, "source", "model") if k in data}
    event.update(cwd=hook_cwd(data), hook_event_name="SessionStart")
    reply = json.loads(run_hook("session_brief.py", event, BRIEF_SECONDS).stdout or "{}")
    specific = reply.get("hookSpecificOutput") if isinstance(reply, dict) else None
    context = specific.get("additionalContext") if isinstance(specific, dict) else None
    if isinstance(context, str) and context:
        emit({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}})


def edit_events(data: dict) -> list:
    """The Claude-shaped PostToolUse events for a Codex shell or apply_patch call, or [] for any other tool."""
    tool = data.get("tool_name")
    inputs = data.get("tool_input")
    command = inputs.get("command") if isinstance(inputs, dict) else None
    if tool not in ("Bash", "apply_patch") or not isinstance(command, str):
        return []
    workdir = inputs.get("workdir")
    cwd = os.path.realpath(os.path.join(hook_cwd(data), workdir if isinstance(workdir, str) else ""))
    base = {k: data[k] for k in BASE_KEYS if k in data}
    base.update(cwd=cwd, hook_event_name="PostToolUse")
    if tool == "Bash":
        return [dict(base, tool_name="Bash", tool_input={"command": command})]
    from codex_pretool import InvalidPatch, patch_files

    try:
        paths = list(dict.fromkeys(patch_files(command, cwd)))
    except InvalidPatch:
        return []  # Codex refuses a malformed patch, so it changed nothing
    return [dict(base, tool_name=kind, tool_input={"file_path": path}) for kind, path in paths]


def post_tool_use(data: dict) -> int:
    deadline = time.monotonic() + SCAN_SECONDS
    findings = []
    for event in edit_events(data):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:
            result = run_hook("after_edit.py", event, left)
        except subprocess.TimeoutExpired:
            break
        if result.returncode == 2 and result.stderr.strip():
            findings.append(result.stderr.rstrip("\n"))
    if not findings:
        return 0
    sys.stderr.write("\n".join(findings) + "\n")
    sys.stderr.flush()
    return 2


def main() -> int:
    data = read_input()
    name = data.get("hook_event_name")
    if name == "SessionStart":
        session_start(data)
        return 0
    if name == "PostToolUse":
        return post_tool_use(data)
    return 0


if __name__ == "__main__":
    sys.exit(run_fail_open("codex_events.py", main))
