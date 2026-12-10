#!/usr/bin/env python3
"""Translate Codex PreToolUse calls into the existing Claude guards' input."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sys
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
_LIB = str(HOOKS.parent / "lib")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)
try:
    from harness_lib.hookio import deny, hook_cwd, read_input, run_fail_open
    from harness_lib.prompt_log import record_prompt_safe
    from harness_lib.roles import bound_role
except Exception as exc:
    sys.stderr.write(
        f"codex_pretool.py: cannot load harness_lib from {_LIB}: {' '.join(str(exc).split())}\n"
    )
    sys.exit(0)

ROLES = {"coder", "test-author", "test-breaker", "reviewer", "planner", "researcher"}
HEADER = re.compile(r"\*\*\* (Add|Delete|Update) File: (.+)")
MOVE = "*** Move to: "
EOF = "*** End of File"
HEREDOC = re.compile(
    r"""<<(?P<tabs>-?)[ \t]*(?P<delimiter>'[^']+'|"[^"$`\\]+"|\\\w+|[\w.-]+)\s*$"""
)
BASH_GUARDS = (
    "readonly_bash.py",
    "branch_guard.py",
    "tests_first.py",
    "backup_gate.py",
    "land_owner.py",
)
FILE_GUARDS = ("branch_guard.py", "tests_first.py")


class InvalidPatch(ValueError):
    """The adapter could not identify all paths in the patch."""


def validate_update(body: list[str]) -> None:
    """Each @@ chunk must contain lines. An EOF marker ends its chunk."""
    has_lines = False
    ended = False
    for index, line in enumerate(body):
        if line == "@@" or line.startswith("@@ "):
            if index and not has_lines:
                raise InvalidPatch("empty update chunk")
            has_lines = ended = False
        elif line == EOF and has_lines and not ended:
            ended = True
        elif not ended and (not line or line.startswith((" ", "+", "-"))):
            has_lines = True
        else:
            raise InvalidPatch("invalid update body")
    if not has_lines:
        raise InvalidPatch("empty update chunk")


def patch_files(text: str, cwd: str):
    """Validate the entire envelope and emit the source and destination of each move."""
    lines = text.strip().replace("\r\n", "\n").split("\n")
    if len(lines) < 3 or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        raise InvalidPatch("expected a nonempty Begin Patch / End Patch envelope")
    end = len(lines) - 1
    i = 1
    while i < end:
        match = HEADER.fullmatch(lines[i].rstrip())
        if not match:
            raise InvalidPatch(
                "expected an Add, Update or Delete file header with a path"
            )
        operation, path = match.groups()
        paths = [path]
        i += 1
        if operation == "Update" and i < end and lines[i].startswith(MOVE):
            paths.append(lines[i][len(MOVE) :].rstrip())
            i += 1
        start = i
        while i < end and not HEADER.fullmatch(lines[i].rstrip()):
            i += 1
        body = lines[start:i]
        if operation == "Update":
            validate_update(body)
        elif operation == "Add" and any(not line.startswith("+") for line in body):
            raise InvalidPatch("invalid add body")
        elif operation == "Delete" and body:
            raise InvalidPatch("unexpected delete body")
        for path in paths:
            if not path.strip() or "\0" in path:
                raise InvalidPatch("invalid path")
            # Resolve directory components in filesystem order (including symlinks
            # followed by ..) while preserving the final entry for the guard.
            try:
                path.encode("utf-8")
                parent, name = os.path.split(os.path.join(cwd, path))
                absolute = os.path.join(os.path.realpath(parent), name)
            except (OSError, ValueError) as exc:
                raise InvalidPatch("cannot resolve patch path") from exc
            yield "Write" if operation == "Add" else "Edit", absolute


class CodexDenied(ValueError):
    """The tool call requires a Codex-specific denial."""


def path_spellings(path):
    """Keep the directory entry and its referent when a protected path is a symlink."""
    from tests_first import folded

    entry = Path(path)
    return {Path(folded(path)), Path(folded(entry.parent)) / entry.name.casefold()}


def protected_paths():
    config = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    files = set()
    for name in ("hooks.json", "config.toml", "requirements.toml"):
        files.update(path_spellings(config / name))
    trees = path_spellings("/etc/codex")
    for marker in (Path.home() / ".agents/skills").glob("*/.harness-generated"):
        if marker.is_file():
            trees.update(path_spellings(marker.parent))
    return files, trees


def check_write(path, protected):
    if path is None:
        return
    files, trees = protected
    for target in path_spellings(path):
        if (target in files or target in trees or trees.intersection(target.parents)
                or any(target in entry.parents for entry in files | trees)):
            raise CodexDenied(f"Refused write to {path}: Codex guard configuration and Harness-generated skills are protected.")


def check_shell_parts(command: str, cwd: str, role, protected):
    """Reject Codex-restricted shell parts and yield paths from inline patches."""
    import branch_guard
    from land_owner import landing, role_refusal

    state = {"cwd": cwd}
    unknown_dir = False
    for part, name, args in branch_guard.walk(state, command):
        if role:
            why = role_refusal(branch_guard, name, args)
            if why:
                raise CodexDenied(why)
            if landing(branch_guard, name, args):
                raise CodexDenied(f"Codex role {role} cannot land or merge pull requests.")
        if name == "codex" and args not in (["--help"], ["--version"], ["login", "status"]):
            raise CodexDenied("A Codex session cannot start another Codex process with these arguments.")
        for _, path, _, _ in branch_guard.writes(part, name, args, state["cwd"]):
            check_write(path, protected)
        if name == "git":
            where, sub, rest = branch_guard.git_split(args, state["cwd"])
            for word in branch_guard.git_paths(sub, rest, where):
                check_write(branch_guard.absolute(word, where), protected)
        if name == "harness-codex" and args[:1] == ["probe"]:
            raise CodexDenied("Harness guard hooks are active.")
        if name in ("cd", "pushd", "popd"):
            # The shared walker removes quotes and expands directory variables.
            # Never treat its guess for a dynamic directory as a patch's target.
            if (
                name == "popd"
                or len(args) != 1
                or args[0].startswith("-")
                or re.search(r"[~$`*?\[{}]", args[0])
            ):
                unknown_dir = True
        if name not in ("apply_patch", "applypatch"):
            continue
        sources = args + part.heredocs
        if len(sources) != 1 or part.inputs or state["cwd"] is None or unknown_dir:
            raise InvalidPatch(
                "expected one literal patch and a known working directory"
            )
        patch = sources[0]
        if part.heredocs:
            redir = HEREDOC.search(part.text)
            if redir is None:
                raise InvalidPatch("cannot determine the patch heredoc delimiter")
            if redir["tabs"]:
                patch = "\n".join(line.lstrip("\t") for line in patch.split("\n"))
            literal = redir["delimiter"].startswith(("'", '"', "\\"))
        else:
            literal = part.text.endswith(shlex.quote(patch))
        if not literal and any(c in patch for c in ("$", "`", "\\")):
            raise InvalidPatch("shell expansion prevents reading the literal patch")
        yield from patch_files(patch, state["cwd"])


def guard_events(data: dict, role: str | None):
    tool = data["tool_name"]
    if tool == "collaborationspawn_agent":
        raise CodexDenied("Native agent spawning is disabled. Harness runs launcher-bound roles.")
    if tool not in ("Bash", "apply_patch"):
        return [], []
    inputs = data.get("tool_input")
    command = inputs.get("command") if isinstance(inputs, dict) else None
    if not isinstance(command, str):
        if tool == "apply_patch":
            raise InvalidPatch("expected patch text in tool_input.command")
        raise ValueError("expected a Bash command in tool_input.command")
    cwd = os.path.realpath(os.path.join(hook_cwd(data), inputs.get("workdir") or ""))
    base = {
        k: data[k]
        for k in ("session_id", "transcript_path", "permission_mode")
        if k in data
    }
    base.update(cwd=cwd, hook_event_name="PreToolUse", agent_id=f"codex-{role or 'main'}")
    if role:
        base["agent_type"] = "harness:" + role
    protected = protected_paths()
    bash = []
    if tool == "Bash":
        bash.append(dict(base, tool_name="Bash", tool_input={"command": command}))
        paths = check_shell_parts(command, cwd, role, protected)
    else:
        paths = patch_files(command, cwd)
    files = []
    for kind, path in dict.fromkeys(paths):
        check_write(path, protected)
        files.append(dict(base, tool_name=kind, tool_input={"file_path": path}))
    return bash, files


def guard_jobs(bash: list, files: list):
    entries = json.loads((HOOKS / "hooks.json").read_text())["hooks"]["PreToolUse"]
    for matcher, names, events in (
        ("Bash", BASH_GUARDS, bash),
        ("Edit|Write|NotebookEdit", FILE_GUARDS, files),
    ):
        if not events:
            continue
        group = next(e for e in entries if e["matcher"] == matcher)
        timeouts = {
            os.path.basename(h["args"][0]): h["timeout"] for h in group["hooks"]
        }
        for name in names:
            for event in events:
                yield name, timeouts[name], event


async def judge(job) -> str | None:
    name, timeout, event = job
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(HOOKS / name),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        output, _ = await asyncio.wait_for(
            proc.communicate(json.dumps(event).encode()), timeout
        )
        reply = json.loads(output)
    except (OSError, asyncio.TimeoutError, ValueError, RecursionError):
        return None
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
    decision = reply.get("hookSpecificOutput") if isinstance(reply, dict) else None
    if not isinstance(decision, dict):
        return None
    kind = decision.get("permissionDecision")
    if kind not in ("deny", "ask"):
        return None
    path = event["tool_input"].get("file_path")
    where = f" ({path})" if path else ""
    reason = decision.get("permissionDecisionReason") or kind
    if kind == "ask":
        reason = f"Codex cannot ask for approval. {reason}"
    return f"{name}{where}: {reason}"


def _log_codex_decision(data: dict, reason: str) -> None:
    tool_name = str(data.get("tool_name") or "exec_command")
    tool_input = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    cmd = str(tool_input.get("cmd") or tool_input.get("command") or "")
    source = "pretool_ask" if "cannot ask for approval" in reason else "pretool_deny"
    record_prompt_safe(
        "codex",
        cwd=hook_cwd(data),
        session_id=str(data.get("session_id") or ""),
        source=source,
        tool=tool_name,
        command=cmd,
        reason=reason,
    )


async def check_guards(jobs, data: dict | None = None) -> None:
    # Start every decision together. Queuing later files behind the first guard
    # could consume their entire time budget before they had even been judged.
    tasks = [asyncio.create_task(judge(job)) for job in jobs]
    for task in tasks:
        reason = await task
        if reason:
            if data is not None:
                _log_codex_decision(data, reason)
            deny(reason)
            # Let every started guard finish its normal lifecycle. In particular,
            # backup_gate can be publishing its backup when another guard denies.
            break
    await asyncio.gather(*tasks)


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["--role"] and len(args) == 2:
        role = args[1]
    elif len(args) == 1 and args[0].startswith("--role="):
        role = args[0].partition("=")[2]
    elif not args:
        role = None
    else:
        raise ValueError("expected optional --role ROLE")
    role = bound_role(role)
    if role is not None and role not in ROLES:
        return deny(f"Unknown Harness role: {role!r}")
    data = read_input()
    if not isinstance(data.get("tool_name"), str):
        raise ValueError("expected a PreToolUse event with a tool_name")
    try:
        bash, files = guard_events(data, role)
    except CodexDenied as exc:
        _log_codex_decision(data, str(exc))
        return deny(str(exc))
    except InvalidPatch as exc:
        _log_codex_decision(data, f"Cannot judge apply_patch paths: {exc}")
        return deny(f"Cannot judge apply_patch paths: {exc}")
    if bash or files:
        asyncio.run(check_guards(guard_jobs(bash, files), data))


if __name__ == "__main__":
    sys.exit(run_fail_open("codex_pretool.py", main))
