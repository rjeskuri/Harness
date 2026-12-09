#!/usr/bin/env python3
"""Translate Antigravity (agy) SessionStart, PostToolUse, and Stop events into Harness hooks (#750).

- SessionStart: runs session_brief.py and emits agy's `injectSteps` systemMessage.
- PostToolUse: runs after_edit.py on shell or file-write calls; if secrets are found, emits
  `overwriteResult` with the warning so the agent sees the finding immediately.
- Stop: runs verify_on_stop.py; translates a Claude `block` decision into agy's `continue`.
"""

from __future__ import annotations

import json
import os
import signal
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
except Exception as exc:  # noqa: BLE001
    sys.stderr.write(
        f"gemini_events.py: cannot load harness_lib from {_LIB}: {' '.join(str(exc).split())}\n"
    )
    sys.exit(0)

BRIEF_SECONDS = 20
SCAN_SECONDS = 50
STOP_SECONDS = 120
SHELL_TOOLS = {"run_command"}
WRITE_TOOLS = {"write_file", "write_to_file"}
EDIT_TOOLS = {"edit_file", "replace_file_content", "multi_replace_file_content"}
FILE_TOOLS = WRITE_TOOLS | EDIT_TOOLS


def child_env() -> dict:
    env = dict(os.environ)
    env.pop("CLAUDE_ENV_FILE", None)
    return env


def run_hook(name: str, event: dict, timeout: float, *, extra_env: dict | None = None):
    env = child_env()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen(
        [sys.executable, str(HOOKS / name)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
        env=env,
    )
    try:
        stdout, stderr = proc.communicate(json.dumps(event), timeout=timeout)
    except subprocess.TimeoutExpired:
        # Send SIGTERM first so verify_on_stop.py can terminate its own child process group cleanly.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.communicate()
        raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


def session_start(data: dict) -> None:
    event = {
        "session_id": data.get("conversationId") or "",
        "transcript_path": data.get("transcriptPath") or "",
        "cwd": hook_cwd(data),
        "hook_event_name": "SessionStart",
        "source": "startup",
    }
    if isinstance(data.get("modelName"), str):
        event["model"] = data["modelName"]
    reply = json.loads(run_hook("session_brief.py", event, BRIEF_SECONDS).stdout or "{}")
    specific = reply.get("hookSpecificOutput") if isinstance(reply, dict) else None
    context = specific.get("additionalContext") if isinstance(specific, dict) else None
    if isinstance(context, str) and context.strip():
        emit({"injectSteps": [{"systemMessage": {"systemMessage": context}}]})
    else:
        emit({})


def edit_events(data: dict) -> list[dict]:
    tool_call = data.get("toolCall")
    if not isinstance(tool_call, dict):
        return []
    tool = tool_call.get("name")
    tool_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    cwd = os.path.realpath(hook_cwd(data))
    base = {
        "session_id": data.get("conversationId") or "",
        "transcript_path": data.get("transcriptPath") or "",
        "cwd": cwd,
        "hook_event_name": "PostToolUse",
    }
    if tool in SHELL_TOOLS:
        command = tool_args.get("CommandLine")
        if not isinstance(command, str):
            command = tool_args.get("command")
        if not isinstance(command, str):
            return []
        sub_cwd = tool_args.get("Cwd") or tool_args.get("workdir")
        effective_cwd = os.path.realpath(os.path.join(cwd, sub_cwd)) if isinstance(sub_cwd, str) and sub_cwd else cwd
        return [dict(base, cwd=effective_cwd, tool_name="Bash", tool_input={"command": command})]
    if tool in FILE_TOOLS:
        raw = None
        for key in ("Path", "TargetFile", "file_path", "path"):
            val = tool_args.get(key)
            if isinstance(val, str) and val.strip():
                raw = val
                break
        if not raw or "\0" in raw:
            return []
        parent, name = os.path.split(os.path.join(cwd, os.path.expanduser(raw)))
        abs_path = os.path.join(os.path.realpath(parent), name)
        claude_tool = "Write" if tool in WRITE_TOOLS else "Edit"
        return [dict(base, tool_name=claude_tool, tool_input={"file_path": abs_path}, tool_response={"filePath": abs_path})]
    return []


def post_tool_use(data: dict) -> None:
    deadline = time.monotonic() + SCAN_SECONDS
    findings: list[str] = []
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
    if findings:
        emit({"overwriteResult": "[Harness secret scan warning]\n" + "\n".join(findings)})
    else:
        emit({})


def stop_event(data: dict) -> None:
    event = {
        "session_id": data.get("conversationId") or "",
        "transcript_path": data.get("transcriptPath") or "",
        "cwd": hook_cwd(data),
        "hook_event_name": "Stop",
        "stop_hook_active": bool(data.get("continuationActive")),
    }
    try:
        # Bound verify_on_stop below STOP_SECONDS so it cleans up its own child process group before we time out.
        result = run_hook(
            "verify_on_stop.py",
            event,
            STOP_SECONDS,
            extra_env={"CLAUDE_VERIFY_TIMEOUT": str(max(10, STOP_SECONDS - 10))},
        )
    except subprocess.TimeoutExpired:
        emit({})
        return
    try:
        reply = json.loads(result.stdout or "{}")
    except ValueError:
        reply = {}
    if isinstance(reply, dict) and reply.get("decision") == "block":
        reason = reply.get("reason") or "Verification failed."
        emit({"decision": "continue", "reason": reason})
    else:
        emit({})


def main() -> int:
    data = read_input()
    name = data.get("hookEventName") or data.get("hook_event_name")
    if name == "SessionStart":
        session_start(data)
    elif name == "PostToolUse":
        post_tool_use(data)
    elif name == "Stop":
        stop_event(data)
    else:
        emit({})
    return 0


if __name__ == "__main__":
    sys.exit(run_fail_open("gemini_events.py", main))
