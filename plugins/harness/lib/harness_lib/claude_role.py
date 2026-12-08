"""Tool-free Claude subscription print sessions for approved bundle roles."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

from harness_lib import snapshot
from harness_lib.cli import Problem
from harness_lib.text import write_text

# The local shouldQuery:false exchange and control response schemas are CLI internals.
VERSION = "2.1.339"
SETTINGS = {"disableAllHooks": True, "disableClaudeAiConnectors": True, "fastMode": False,
            "enabledPlugins": dict.fromkeys(("cc-plugin-easel@builtin", "cc-plugin-agents-md@builtin",
                                             "cc-plugin-privacy@builtin", "cc-plugin-plugin-authoring@builtin",
                                             "cc-plugin-verbs@builtin"), False)}
STOCK_AGENTS = ("claude", "Explore", "general-purpose", "Plan")
ISOLATION = "cannot verify Claude bundle isolation"


def cmux_shim(path):
    return ("cmux-cli-shims" in path.parts or path.name == "cmux-claude-wrapper"
            or path.parent.parts[-4:] == ("cmux.app", "Contents", "Resources", "bin"))


def executable():
    """Resolve the native CLI on the caller's PATH before replacing its environment."""
    override = os.environ.get("HARNESS_CLAUDE")
    if override is not None:
        if found := shutil.which(override):
            return str(Path(found).resolve(strict=True))
    else:
        for directory in os.get_exec_path():
            if found := shutil.which("claude", path=directory or os.curdir):
                path = Path(found).absolute()
                resolved = path.resolve(strict=True)
                if not (cmux_shim(path) or cmux_shim(resolved)):
                    return str(resolved)
    raise Problem("Claude Code executable not found; set HARNESS_CLAUDE to the native path")


def inline_evidence(cwd):
    manifest = snapshot.read_regular(cwd / "manifest.json", snapshot.CATALOG_LIMIT)
    evidence = snapshot.read_regular(cwd / "evidence.json", snapshot.CATALOG_LIMIT)
    files = [("manifest.json", manifest), ("evidence.json", evidence)]
    for row in json.loads(manifest)["files"]:
        name = "source/" + row["path"]
        files.append((name, snapshot.read_regular(cwd / name, row["size"])))
    return "\n\nApproved bundle files follow as quoted evidence.\n" + "\n".join(
        json.dumps({"path": name, "text": data.decode("utf-8")}, ensure_ascii=False) for name, data in files)


def send(stream, frame):
    stream.write(json.dumps(frame) + "\n")
    stream.flush()


def send_user(stream, prompt, *, query):
    send(stream, dict(type="user", shouldQuery=query, isSynthetic=not query, session_id="", parent_tool_use_id=None,
                      message={"role": "user", "content": prompt}))


def events(stream):
    limit = 4 * snapshot.FILE_LIMIT
    while line := stream.readline(limit + 1):
        event = json.loads(line) if line.endswith("\n") and len(line) <= limit else None
        if not isinstance(event, dict):
            raise Problem("malformed Claude stream event")
        yield event


def control(proc, observed, subtype):
    request_id = str(uuid.uuid4())
    send(proc.stdin, dict(type="control_request", request_id=request_id, request={"subtype": subtype}))
    for event in observed:
        if event.get("type") == "control_response":
            response = event.get("response")
            if (isinstance(response, dict) and response.get("request_id") == request_id
                    and response.get("subtype") == "success" and isinstance(response.get("response"), dict)):
                return response["response"]
            break
        if event.get("type") != "system" or event.get("subtype") == "init":
            break
    raise Problem(f"{ISOLATION}: no valid {subtype} response")


def stock_agent_inventory(agents):
    # With custom settings and plugins off and no Agent/Task tool, these names are metadata only.
    return isinstance(agents, list) and (not agents or (
        len(agents) == len(STOCK_AGENTS) and all(agents.count(name) == 1 for name in STOCK_AGENTS)))


def check_initialize(proc, observed):
    init = control(proc, observed, "initialize")
    if init.get("claude_code_version") not in (None, VERSION):
        raise Problem(f"{ISOLATION}: print process reported a different CLI version")
    agents = init.get("agents")
    if (init.get("commands") != [] or not isinstance(agents, list)
            or any(not isinstance(agent, dict) for agent in agents)
            or not stock_agent_inventory([agent.get("name") for agent in agents])):
        raise Problem(f"{ISOLATION}: unexpected initialization commands or agents")
    # 2.1.339 names the plan ("Claude Ultra") with no tokenSource (#733); `auth status` proved the class already.
    account = init.get("account")
    plan = account.get("subscriptionType") if isinstance(account, dict) else None
    if (not isinstance(account, dict) or account.get("auth_conflict") or init.get("auth_conflict")
            or account.get("apiKeySource") not in (None, "none")
            or account.get("apiProvider") not in (None, "firstParty")
            or account.get("tokenSource") not in (None, "claude.ai")
            or (plan is not None and not identity(plan))
            or init.get("current_permission_mode") not in (None, "dontAsk") or init.get("workspace_trust_recorded")
            or not (account.get("tokenSource") == "claude.ai" or identity(plan))):
        raise Problem(f"{ISOLATION}: print process did not establish subscription authentication")


def check_settings(proc, observed, subscription):
    report = control(proc, observed, "get_settings")
    effective, sources, applied = (report.get(key) for key in ("effective", "sources", "applied"))
    expected = json.dumps(SETTINGS, sort_keys=True)
    if (json.dumps(effective, sort_keys=True) != expected or not isinstance(sources, list) or len(sources) != 1
            or not isinstance(sources[0], dict) or sources[0].get("source") != "flagSettings"
            or json.dumps(sources[0].get("settings", effective), sort_keys=True) != expected
            or not isinstance(applied, dict) or applied.get("apiProvider") != "firstParty"
            or applied.get("permissionMode") not in (None, "dontAsk")
            or report.get("errors") or report.get("served_settings_retrying")
            or report.get("served_settings_state") in ("pending", "stale_cache")
            or (subscription in ("team", "enterprise") and report.get("served_settings_state") != "ok")):
        raise Problem(f"{ISOLATION}: unexpected effective settings")
    return applied


def check_mcp(proc, observed):
    mcp = control(proc, observed, "mcp_status")
    if mcp.get("mcpServers") != [] or mcp.get("connectorsPending"):
        raise Problem(f"{ISOLATION}: MCP servers present or unknown")


def check_init(event, cwd):
    if (event.get("claude_code_version") != VERSION or event.get("cwd") != cwd
            or event.get("tools") != [] or event.get("mcp_servers") != [] or event.get("mcp_server_errors")
            or event.get("plugins") != [] or event.get("skills") != [] or event.get("model_invocable_skills")
            or event.get("slash_commands") != [] or event.get("terminal_slash_commands")
            or not stock_agent_inventory(event.get("agents")) or event.get("additional_directories")
            or event.get("apiKeySource") != "none" or event.get("permissionMode") != "dontAsk"
            or event.get("fast_mode_state") not in (None, "off")):
        raise Problem(f"{ISOLATION}: unsafe or incomplete tool inventory")


def identity(value):
    return value if isinstance(value, str) and value.strip() else None


def check_model(requested, observed):
    if "fable" in (identity(observed) or "").lower() and "fable" not in requested.lower():
        raise Problem("Claude selected Fable without an explicit request or review setting")


def check_local_result(observed, init):
    # The native SDK gives its init event a UUID and emits a terminal result even for shouldQuery:false.
    # Read it before asking for the continuation check so an asynchronous control reply cannot race it.
    for event in observed:
        kind = event.get("type")
        if kind == "result":
            if (event.get("subtype") == "success" and event.get("is_error") is False
                    and type(event.get("duration_api_ms")) is int and event["duration_api_ms"] == 0
                    and type(event.get("num_turns")) is int and event["num_turns"] == 0 and event.get("stop_reason") is None
                    and event.get("result") == "" and event.get("session_id") == init.get("session_id")):
                return
            break
        if kind != "system" or event.get("subtype") != "informational" or event.get("prevent_continuation"):
            break
    raise Problem(f"{ISOLATION}: no successful zero-inference result for the local check")


def check_inventory(proc, observed, record):
    check_mcp(proc, observed)
    send_user(proc.stdin, "Harness local configuration check.", query=False)
    init = next(observed, None)
    if not init or init.get("type") != "system" or init.get("subtype") != "init":
        raise Problem(f"{ISOLATION}: local check did not emit a tool inventory")
    check_local_result(observed, init)
    check_init(init, record["cwd"])
    check_model(record["model"], init.get("model"))
    # A reply after initialization confirms the same process still accepts frames.
    check_mcp(proc, observed)
    return init


def same_init(event, init):
    # 2.1.339 re-emits the verified init on the query turn with a fresh uuid and written_at (#733).
    fresh = ("uuid", "written_at")
    return {k: v for k, v in event.items() if k not in fresh} == {k: v for k, v in init.items() if k not in fresh}


def completed(observed, record, applied, init):
    result = final = model = None
    sessions = {identity(init.get("session_id"))}
    for event in observed:
        if session := identity(event.get("session_id")):
            sessions.add(session)
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            if not same_init(event, init):
                raise Problem("Claude returned a changed initialization event")
        elif kind == "assistant":
            if result is not None:
                raise Problem("Claude returned an assistant message outside its turn")
            message = event["message"]
            if event.get("error") or any("tool_use" in block["type"] for block in message["content"]):
                raise Problem("Claude emitted an error or tool call")
            final = "\n".join(block["text"] for block in message["content"] if block["type"] == "text")
            model = identity(message.get("model")) or model
        elif kind == "result":
            if final is None or result is not None:
                raise Problem("Claude returned a result outside its turn")
            result = event
    sessions.discard(None)
    answer = identity(result.get("result")) if result else None
    if (not answer or not final or len(sessions) > 1 or result.get("subtype") != "success"
            or result.get("is_error") is not False or result.get("stop_reason") != "end_turn"
            or answer.strip() != final.strip()):
        raise Problem("Claude produced no completed answer for the session")
    model = model or identity(init.get("model")) or identity(applied.get("model"))
    check_model(record["model"], model)
    done = dict(outcome="ok", answer=answer, observed_model=model, observed_session_id=next(iter(sessions), None),
                observed_effort=identity(init.get("effort")) or identity(applied.get("effort")))
    if isinstance(result.get("usage"), dict):
        done["usage"] = result["usage"]        # the result event's token counts, when Claude reports them (#663)
    return done


def exchange(argv, env, record, subscription):
    with subprocess.Popen(argv, cwd=record["cwd"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, encoding="utf-8") as proc:
        try:
            observed = events(proc.stdout)
            check_initialize(proc, observed)
            applied = check_settings(proc, observed, subscription)
            check_model(record["model"], applied.get("model"))
            init = check_inventory(proc, observed, record)
            send_user(proc.stdin, sys.stdin.read(), query=True)
            proc.stdin.close()
            result = completed(observed, record, applied, init)
            if proc.wait():
                raise Problem("Claude Code exited unsuccessfully")
            return result
        finally:
            if proc.poll() is None:
                proc.kill()


def run(record, binary):
    root = Path(record["cwd"]).parent
    env = dict(HOME=str(Path.home()), PATH=os.defpath, TMPDIR=str(root), CLAUDE_CODE_SAFE_MODE="1",
               CLAUDE_CODE_RESTRICTED="1", CLAUDE_CODE_SKIP_PROMPT_HISTORY="1",
               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", CLAUDE_CODE_DISABLE_FAST_MODE="1",
               ENABLE_CLAUDEAI_MCP_SERVERS="false")
    if "USER" in os.environ:
        env["USER"] = os.environ["USER"]    # the macOS CLI finds its keychain login by USER (#733)
    try:
        binary = str(Path(binary).resolve(strict=True))
        options = dict(cwd=record["cwd"], env=env, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8")
        version = subprocess.run([binary, "--version"], **options)
        if version.returncode or version.stdout.strip() != f"{VERSION} (Claude Code)":
            raise Problem(f"{ISOLATION}: expected Claude Code {VERSION}")
        auth = subprocess.run([binary, "auth", "status", "--json"], **options)
        account = json.loads(auth.stdout) if auth.returncode == 0 else {}
        subscription = account.get("subscriptionType")
        if (account.get("loggedIn") is not True or account.get("authMethod") != "claude.ai"
                or account.get("apiProvider") != "firstParty" or subscription not in ("pro", "max", "team", "enterprise")
                or account.get("apiKeySource") not in (None, "none")):
            raise Problem("Claude Code has no verified first-party subscription login")
        argv = [binary, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--safe-mode", "--restricted", "--setting-sources=", "--ignore-persisted-trust",
                "--tools", "", "--strict-mcp-config", '--mcp-config={"mcpServers":{}}', "--no-chrome",
                "--disable-slash-commands", "--no-session-persistence", "--permission-mode", "dontAsk",
                "--settings", json.dumps(SETTINGS), f"--model={record['model']}"]
        if record["effort"] is not None:
            argv += ["--effort", record["effort"]]
        print(json.dumps(exchange(argv, env, record, subscription)))
    except Problem as exc:
        print(json.dumps(dict(outcome="unavailable", error=str(exc))))
        return 1
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        print(json.dumps(dict(outcome="invalid", error="invalid Claude process or stream response")))
        return 1
    return 0


def role_result(record, exit_code):
    with open(record["log"], encoding="utf-8") as stream:
        try:
            result = json.load(stream)
        except ValueError:
            return dict(outcome="invalid", error="Claude adapter did not report a result")
    if exit_code or result.get("outcome") != "ok":
        return dict(outcome=result.get("outcome") if result.get("outcome") in ("invalid", "unavailable") else "invalid",
                    error=result.get("error") or "Claude adapter exited unsuccessfully")
    try:
        write_text(record["output"], result.pop("answer"), prefix=".claude-answer-")
    except (OSError, UnicodeError):
        return dict(outcome="invalid", error="cannot publish the completed Claude answer")
    return result
