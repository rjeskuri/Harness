#!/usr/bin/env python3
"""Translate Antigravity (agy) PreToolUse calls into the shared Harness guards (#750)."""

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
if str(HOOKS) not in sys.path:
    sys.path.insert(0, str(HOOKS))
try:
    from harness_lib.hookio import emit, hook_cwd, read_input, run_fail_open
    from harness_lib.prompt_log import record_prompt_safe
    from harness_lib.roles import bound_role
    from harness_lib.text import harness_home
except Exception as exc:  # noqa: BLE001
    sys.stderr.write(
        f"gemini_pretool.py: cannot load harness_lib from {_LIB}: {' '.join(str(exc).split())}\n"
    )
    sys.exit(0)

READONLY_ROLES = {"reviewer", "planner", "researcher"}
WRITER_ROLES = {"coder", "test-author", "test-breaker"}
ROLES = READONLY_ROLES | WRITER_ROLES
BASH_GUARDS = (
    "readonly_bash.py",
    "branch_guard.py",
    "tests_first.py",
    "backup_gate.py",
    "land_owner.py",
)
FILE_GUARDS = ("branch_guard.py", "tests_first.py")

SHELL_TOOLS = {"run_command"}
WRITE_TOOLS = {"write_file", "write_to_file"}
EDIT_TOOLS = {"edit_file", "replace_file_content", "multi_replace_file_content"}
FILE_TOOLS = WRITE_TOOLS | EDIT_TOOLS
WEB_TOOLS = {"search_web", "read_url_content", "fetch_url", "web_search"}
ORCHESTRATION_TOOLS = {
    "invoke_subagent",
    "define_subagent",
    "manage_subagents",
    "swarm",
    "run_workflow",
    "schedule",
    "send_message",
    "generate_image",
}
SAFE_AGY_PROBES = (
    ["--help"],
    ["--version"],
    ["usage", "--json"],
    ["models"],
    ["mcp", "list"],
    ["plugin", "list", "--json"],
)
WRITER_FORBIDDEN_GIT = {"commit", "push", "merge", "rebase", "cherry-pick", "tag"}
REMOVER_CMDS = {"rm", "unlink", "rmdir"}
SHELL_BUILTINS = {"cd", "pushd", "popd", "pwd", "true", "false", ":", "export", "unset", "local", "set", "builtin", "command"}
GEMINI_CMD_RULE_RE = re.compile(r"^command\((.+)\)$")
FAILED = ("failed", "")  # judge()'s answer for a guard that broke, where None is one with nothing to say


class GeminiDenied(ValueError):
    """The tool call requires a Gemini-specific denial."""


def agy_deny(reason: str) -> None:
    emit({"decision": "deny", "reason": reason})


def agy_ask(reason: str) -> None:
    emit({"decision": "ask", "reason": reason})


def agy_force_ask(reason: str) -> None:
    emit({"decision": "force_ask", "reason": reason})


def agy_allow(reason: str) -> None:
    emit({"decision": "allow", "reason": reason})


def agy_auto_approve(reason: str) -> None:
    """Runs the call without agy's own prompt, where `allow` only hands it on to agy's permission rules (#993)."""
    emit({"decision": "auto_approve", "reason": reason})


def path_spellings(path) -> set[Path]:
    """Keep both the directory entry and its resolved referent (handling symlinks/case)."""
    from tests_first import folded

    entry = Path(path)
    return {Path(folded(path)), Path(folded(entry.parent)) / entry.name.casefold()}


def protected_paths() -> tuple[set[Path], set[Path]]:
    gemini_dir = Path.home() / ".gemini"
    files: set[Path] = set()
    for rel in (
        "config/hooks.json",
        "config/config.json",
        "config/mcp_config.json",
        "config/GEMINI.md",
        "antigravity-cli/settings.json",
    ):
        files.update(path_spellings(gemini_dir / rel))
    trees: set[Path] = set()
    skills_root = gemini_dir / "config" / "skills"
    if skills_root.is_dir():
        for marker in skills_root.glob("*/.harness-generated"):
            if marker.is_file():
                trees.update(path_spellings(marker.parent))
    return files, trees


def _matches_any(path: str, files: set[Path], trees: set[Path]) -> bool:
    for target in path_spellings(path):
        if (
            target in files
            or target in trees
            or trees.intersection(target.parents)
            or any(target in entry.parents for entry in files | trees)
        ):
            return True
    return False


def check_write(path: str | None, protected: tuple[set[Path], set[Path]]) -> None:
    if path is None:
        return
    files, trees = protected
    if _matches_any(path, files, trees):
        raise GeminiDenied(
            f"Refused write to {path}: Gemini guard configuration and Harness-generated skills are protected."
        )


def check_writer_boundary(path: str | None, cwd: str) -> None:
    if path is None:
        return
    if os.path.realpath(path) == "/dev/null":
        return
    from tests_first import folded

    target = Path(folded(path))
    worktree = Path(folded(cwd))
    state_root = Path(folded(harness_home()))
    if target == state_root or state_root in target.parents:
        raise GeminiDenied(f"Refused write to {path}: Harness state directory is protected from writer roles.")
    if ".git" in target.parts:
        raise GeminiDenied(f"Refused write to {path}: Git metadata is protected from writer roles.")
    if target != worktree and worktree not in target.parents:
        raise GeminiDenied(f"Refused write to {path}: writer roles may only write inside their worktree.")


def opted_in_mcp_servers() -> set[str]:
    raw = os.environ.get("HARNESS_DISPATCH_MCP", "")
    return {item.strip().lower() for item in re.split(r"[,\s]+", raw) if item.strip()}


def mcp_server_name(tool_name: str, tool_args: dict) -> str | None:
    """Return the MCP server name if `tool_name` is an MCP/connector tool, else None."""
    if tool_name == "call_mcp_tool":
        for key in ("ServerName", "server_name", "server"):
            val = tool_args.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
        return ""
    if tool_name.startswith("mcp__"):
        parts = tool_name.split("__")
        return parts[1].lower() if len(parts) >= 3 and parts[1] else ""
    if tool_name.startswith("mcp_"):
        rest = tool_name[4:]
        return rest.split("_", 1)[0].lower() if rest else ""
    if "__" in tool_name:
        return tool_name.split("__", 1)[0].lower()
    return None


def _resolve_file_path(tool_args: dict, cwd: str) -> str:
    raw = None
    for key in ("Path", "TargetFile", "file_path", "path"):
        val = tool_args.get(key)
        if isinstance(val, str) and val.strip():
            raw = val
            break
    if not raw or "\0" in raw:
        raise GeminiDenied("Refused file edit: missing or invalid target path.")
    joined = os.path.join(cwd, os.path.expanduser(raw))
    parent, name = os.path.split(joined)
    return os.path.join(os.path.realpath(parent), name)


def _is_safe_readonly_agy_print(args: list[str]) -> bool:
    """Allow main-session read-only `agy --print ... --mode plan` consultations (e.g. Carbon or Neon xhigh)
    while still denying writable spawns, missing --mode plan, or --dangerously-skip-permissions."""
    if not args or "--dangerously-skip-permissions" in args:
        return False
    has_print = any(a in ("-p", "--print", "--prompt") or a.startswith(("--print=", "--prompt=")) for a in args)
    if not has_print:
        return False
    modes: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--mode":
            if i + 1 >= len(args):
                return False
            modes.append(args[i + 1].strip().lower())
            i += 2
            continue
        if tok.startswith("--mode="):
            modes.append(tok.split("=", 1)[1].strip().lower())
        i += 1
    return bool(modes) and all(m == "plan" for m in modes)


def check_shell_parts(
    command: str, cwd: str, role: str | None, protected: tuple[set[Path], set[Path]]
) -> tuple[bool, list[tuple[str, list[str]]]]:
    import branch_guard
    from land_owner import landing, role_refusal

    state = {"cwd": cwd}
    has_remover = False
    walked_parts: list[tuple[str, list[str]]] = []
    for part, name, args in branch_guard.walk(state, command):
        if name:
            walked_parts.append((name, list(args)))
        if name in REMOVER_CMDS:
            has_remover = True
        if role:
            why = role_refusal(branch_guard, name, args)
            if why:
                raise GeminiDenied(why)
            if landing(branch_guard, name, args):
                raise GeminiDenied(f"Gemini role {role} cannot land or merge pull requests.")
        if name == "agy" and args not in SAFE_AGY_PROBES and not (role is None and _is_safe_readonly_agy_print(args)):
            raise GeminiDenied("An agy session cannot start another agy process with these arguments.")
        if name == "harness-gemini" and args[:1] == ["probe"]:
            raise GeminiDenied("Harness guard hooks are active.")
        for _, path, _, _ in branch_guard.writes(part, name, args, state["cwd"]):
            check_write(path, protected)
            if role in WRITER_ROLES:
                check_writer_boundary(path, cwd)
        if name == "git":
            where, sub, rest = branch_guard.git_split(args, state["cwd"])
            if role in WRITER_ROLES and sub in WRITER_FORBIDDEN_GIT:
                raise GeminiDenied(
                    f"Gemini writer roles cannot run `git {sub}`; Harness commits externally after role wait."
                )
            for word in branch_guard.git_paths(sub, rest, where):
                abs_path = branch_guard.absolute(word, where)
                check_write(abs_path, protected)
                if role in WRITER_ROLES:
                    check_writer_boundary(abs_path, cwd)
    return has_remover, walked_parts


def _gemini_allow_rules() -> list[tuple[str, list[str]]] | None:
    """Return parsed (raw, tokens) `command(...)` rules from agy's settings.json, or None if unavailable."""
    settings_path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    if not settings_path.is_file():
        return None
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    perms = data.get("permissions") if isinstance(data, dict) else None
    allow = perms.get("allow") if isinstance(perms, dict) else None
    if not isinstance(allow, list):
        return None
    rules: list[tuple[str, list[str]]] = []
    for entry in allow:
        if not isinstance(entry, str):
            continue
        match = GEMINI_CMD_RULE_RE.match(entry.strip())
        if not match:
            continue
        raw = match.group(1).strip()
        if not raw:
            continue
        trimmed = raw[:-2].strip() if raw.endswith((":*", " *", "/*")) else raw
        try:
            tokens = shlex.split(trimmed)
        except ValueError:
            tokens = trimmed.split()
        if tokens:
            rules.append((raw, tokens))
    return rules


def _command_in_allowlist(
    command: str, parts: list[tuple[str, list[str]]], rules: list[tuple[str, list[str]]]
) -> bool:
    """True when `command` (or every non-builtin part of it) matches an agy `command(...)` allow rule."""
    stripped = command.strip()
    if any(raw == stripped for raw, _ in rules):
        return True
    non_builtins = [(name, args) for name, args in parts if name and name not in SHELL_BUILTINS]
    if not non_builtins:
        return True
    for name, args in non_builtins:
        tokens = [name, *args]
        if not any(len(tokens) >= len(rule_tokens) and tokens[: len(rule_tokens)] == rule_tokens for _, rule_tokens in rules):
            return False
    return True


def guard_events(data: dict, role: str | None) -> tuple[list, list, dict]:
    tool_call = data.get("toolCall")
    if not isinstance(tool_call, dict) or not isinstance(tool_call.get("name"), str):
        raise TypeError("expected an agy PreToolUse event with toolCall.name")
    tool = tool_call["name"]
    tool_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    shell_info: dict = {"has_remover": False, "parts": [], "command": "", "cwd": ""}

    # Role-scoped tool isolation before touching the shared guard core.
    if role in READONLY_ROLES:
        if tool in FILE_TOOLS or tool in SHELL_TOOLS:
            raise GeminiDenied(f"Read-only Gemini {role} role cannot use {tool}.")
        if tool in WEB_TOOLS:
            raise GeminiDenied(f"Read-only Gemini {role} role cannot use web egress tool {tool}.")
        if tool in ORCHESTRATION_TOOLS:
            raise GeminiDenied(f"Read-only Gemini {role} role cannot use {tool}.")
        if mcp_server_name(tool, tool_args) is not None:
            raise GeminiDenied(f"Read-only Gemini {role} role cannot use MCP/connector tool {tool}.")
        return [], [], shell_info

    if role in WRITER_ROLES:
        if tool in ORCHESTRATION_TOOLS:
            raise GeminiDenied(f"Gemini writer role {role} cannot spawn nested agents or schedules ({tool}).")
        server = mcp_server_name(tool, tool_args)
        if server is not None:
            allowed_servers = opted_in_mcp_servers()
            if not server or server not in allowed_servers:
                raise GeminiDenied(
                    f"Gemini writer role {role} cannot use MCP/connector tool {tool} "
                    "(not opted in via HARNESS_DISPATCH_MCP)."
                )

    cwd = os.path.realpath(hook_cwd(data))
    base = {
        "session_id": data.get("conversationId") or "",
        "transcript_path": data.get("transcriptPath") or "",
        "cwd": cwd,
        "hook_event_name": "PreToolUse",
        "agent_id": f"gemini-{role or 'main'}",
    }
    if role:
        base["agent_type"] = "harness:" + role

    protected = protected_paths()
    bash: list[dict] = []
    files: list[dict] = []

    if tool in SHELL_TOOLS:
        command = tool_args.get("CommandLine")
        if not isinstance(command, str):
            command = tool_args.get("command")
        if not isinstance(command, str):
            raise ValueError("expected run_command CommandLine string")
        sub_cwd = tool_args.get("Cwd") or tool_args.get("workdir")
        effective_cwd = os.path.realpath(os.path.join(cwd, sub_cwd)) if isinstance(sub_cwd, str) and sub_cwd else cwd
        event_base = dict(base, cwd=effective_cwd)
        has_remover, walked_parts = check_shell_parts(command, effective_cwd, role, protected)
        shell_info = {"has_remover": has_remover, "parts": walked_parts, "command": command, "cwd": effective_cwd}
        bash.append(dict(event_base, tool_name="Bash", tool_input={"command": command}))
    elif tool in FILE_TOOLS:
        target = _resolve_file_path(tool_args, cwd)
        check_write(target, protected)
        if role in WRITER_ROLES:
            check_writer_boundary(target, cwd)
        claude_tool = "Write" if tool in WRITE_TOOLS else "Edit"
        files.append(dict(base, tool_name=claude_tool, tool_input={"file_path": target}))

    return bash, files, shell_info


def guard_jobs(bash: list, files: list):
    entries = json.loads((HOOKS / "hooks.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    for matcher, names, events in (
        ("Bash", BASH_GUARDS, bash),
        ("Edit|Write|NotebookEdit", FILE_GUARDS, files),
    ):
        if not events:
            continue
        group = next(e for e in entries if e["matcher"] == matcher)
        timeouts = {os.path.basename(h["args"][0]): h["timeout"] for h in group["hooks"]}
        for name in names:
            for event in events:
                yield name, timeouts[name], event


async def judge(job) -> tuple[str, str] | None:
    name, timeout, event = job
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(HOOKS / name),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, errors = await asyncio.wait_for(proc.communicate(json.dumps(event).encode("utf-8")), timeout)
        # The guards fail open: one that broke exits 0 without an answer, but for a line on stderr.
        silent = FAILED if proc.returncode or errors.strip() else None
        if not output.strip():
            return silent
        reply = json.loads(output)
    except (OSError, asyncio.TimeoutError, ValueError, RecursionError):
        return FAILED
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
    decision = reply.get("hookSpecificOutput") if isinstance(reply, dict) else None
    if not isinstance(decision, dict):
        return silent
    kind = decision.get("permissionDecision")
    if kind not in ("deny", "ask", "allow"):
        return silent
    if kind == "allow" and name != "backup_gate.py":
        return silent
    path = event["tool_input"].get("file_path")
    where = f" ({path})" if path else ""
    reason = decision.get("permissionDecisionReason") or kind
    return kind, f"{name}{where}: {reason}"


def _log_gemini_decision(data: dict, decision: str, reason: str, *, source: str | None = None) -> None:
    tool_call = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or data.get("tool_name") or "run_command")
    tool_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    if not tool_args and isinstance(data.get("tool_input"), dict):
        tool_args = data["tool_input"]
    cmd = str(tool_args.get("CommandLine") or tool_args.get("command") or tool_args.get("Path") or "")
    session_id = str(data.get("conversationId") or data.get("session_id") or "")
    record_prompt_safe(
        "gemini",
        cwd=hook_cwd(data),
        session_id=session_id,
        source=source or ("pretool_ask" if decision == "ask" else "pretool_deny"),
        tool=tool_name,
        command=cmd,
        reason=reason,
    )


async def check_guards(jobs, role: str | None) -> tuple[tuple[str, str] | None, bool]:
    """What the guards decide together, None for nothing, and whether one of them failed to judge the call."""
    tasks = [asyncio.create_task(judge(job)) for job in jobs]
    verdicts = await asyncio.gather(*tasks)
    chosen = None
    allowed = None
    for verdict in verdicts:
        if verdict is None or verdict == FAILED:
            continue
        kind, reason = verdict
        if kind == "deny" or (kind == "ask" and role is not None):
            if kind == "ask":
                reason = f"Gemini role cannot ask for approval. {reason}"
            chosen = ("deny", reason)
            break
        if kind == "ask":
            if chosen is None:
                chosen = ("ask", reason)
        elif kind == "allow" and allowed is None:
            allowed = ("allow", reason)
    if chosen is None:
        chosen = allowed
    return chosen, FAILED in verdicts


def _spares_prompt(check: str, *args) -> bool:
    """The answer of gemini_approve.py's function `check`, loaded only for a call that needs it. A failure is a no, so
    the owner is asked as before."""
    try:
        from harness_lib import gemini_approve

        return getattr(gemini_approve, check)(*args) is True
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        sys.stderr.write(f"gemini_pretool.py: {check}: {' '.join(str(exc).split())}\n")
        return False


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
        agy_deny(f"Unknown Harness role: {role!r}")
        return
    data = read_input()
    try:
        bash, files, shell_info = guard_events(data, role)
    except GeminiDenied as exc:
        _log_gemini_decision(data, "deny", str(exc))
        agy_deny(str(exc))
        return
    verdict, failed = asyncio.run(check_guards(guard_jobs(bash, files), role)) if (bash or files) else (None, False)
    is_headless = (role is not None) or (os.environ.get("HARNESS_HEADLESS") == "1")
    tool_call = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
    tool_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    is_shell = tool_call.get("name") in SHELL_TOOLS
    bypass = tool_args.get("BypassSandbox") is True

    if verdict is not None and verdict[0] == "deny":
        _log_gemini_decision(data, "deny", verdict[1])
        agy_deny(verdict[1])
        return
    if verdict is not None and verdict[0] == "ask":
        if is_headless:
            reason = f"Headless Gemini print mode cannot prompt for approval. {verdict[1]}"
            _log_gemini_decision(data, "deny", reason)
            agy_deny(reason)
        else:
            _log_gemini_decision(data, "ask", verdict[1])
            agy_ask(verdict[1])
        return

    # Because permissions.allow includes command(rm|unlink|rmdir) for agy headless print mode, any
    # remover command that backup_gate.py did NOT back up and approve must be explicitly gated here. Where a person can
    # be asked, the removal of temporary files alone is left to agy (#993).
    command, cwd = shell_info["command"], shell_info["cwd"]
    if verdict is None and shell_info["has_remover"] and (
        is_headless or failed or not _spares_prompt("temporary", command, cwd, str(data.get("conversationId") or ""))
    ):
        if is_headless:
            reason = (
                "backup_gate.py: Refused unbacked rm/unlink/rmdir in headless/role session "
                "(target outside project, protected, over size cap, or dynamic)."
            )
            _log_gemini_decision(data, "deny", reason)
            agy_deny(reason)
        else:
            reason = (
                "backup_gate.py: Target was not backed up (outside project, protected, over size cap, "
                "or dynamic); confirm before removing."
            )
            _log_gemini_decision(data, "ask", reason)
            agy_force_ask(reason)
        return

    # In headless agy --print mode, an un-allowlisted BypassSandbox:true call triggers a soft-deny
    # that immediately cancels the entire cascade. Return a recoverable PreToolUse denial instead.
    if is_headless and is_shell and bypass:
        rules = _gemini_allow_rules()
        if rules is not None and not _command_in_allowlist(shell_info["command"], shell_info["parts"], rules):
            reason = (
                "Headless Gemini print mode cannot prompt for BypassSandbox on this command "
                "(not in permissions.allow); returning a recoverable denial instead of canceling the session. "
                "Run inside sandbox or use an allowlisted command."
            )
            _log_gemini_decision(data, "deny", reason)
            agy_deny(reason)
            return

    if verdict is not None and verdict[0] == "allow":
        agy_allow(verdict[1])
        return

    # This row counts as a person being asked, so a session where nobody can be asked writes none, nor does an approved
    # call. A guard that failed has not judged the call, so then nothing approves it.
    if is_shell and bypass and not is_headless:
        if not failed and not shell_info["has_remover"] and _spares_prompt("approvable", command, cwd):
            agy_auto_approve("gemini_pretool.py: the shared rules allow every part of this command.")
            return
        _log_gemini_decision(data, "ask", "BypassSandbox approval requested", source="sandbox_bypass")


if __name__ == "__main__":
    sys.exit(run_fail_open("gemini_pretool.py", main))
