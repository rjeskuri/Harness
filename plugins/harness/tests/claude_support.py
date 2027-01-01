"""The scripted native `claude` of the subscription print sessions (harness_lib/claude_role.py), for the bundle roles
(test_work_roles_claude.py, gpt_support.py), `harness-bugs group` (test_bugs_group.py), `harness-bugs check`
(test_bugs_ask.py) and both after the scheduled digest (test_digest.py).

`install` writes the executable into a folder, `provide` says in that folder's native.json what it does, and
`invocations` reads native.calls, one row for each call or frame it got.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

MODEL = "claude-opus-5-5"
SESSION = "550e8400-e29b-41d4-a716-446655440655"
STOCK_AGENTS = ("claude", "Explore", "general-purpose", "Plan")
STOCK_PLUGINS = ("cc-plugin-agents-md@builtin", "cc-plugin-privacy@builtin",
                 "cc-plugin-plugin-authoring@builtin", "cc-plugin-verbs@builtin",
                 "cc-plugin-flag-gate@builtin", "cc-plugin-flag@builtin")
VERSION = "2.1.339"                 # the Claude Code release verified live for #733
UPDATE = "2.1.340"                  # an auto-update past the shipped pin, admitted only by a passing check (#737)
CALLER_USER = "role-fixture-user"   # the caller's USER, which the macOS CLI needs to find its keychain login
# The print process's initialize account as 2.1.339 reports a subscription login: the plan's display name, no
# tokenSource and no apiKeySource (while `auth status` reports the class, "max").
ACCOUNT = {"email": "fixture@example.invalid", "organization": "Fixture Organization",
           "subscriptionType": "Claude Ultra", "apiProvider": "firstParty"}

# This executable only implements subscription status and print mode. It neither opens a connection nor
# executes a tool, hook or MCP server. Its receipts capture the actual child process boundary. It imitates the
# observed 2.1.339 (#733): the subscription login is visible only with USER in its environment, the initialize
# account names the plan, and the query turn re-emits the init (fresh uuid and written_at) before thinking events,
# a thinking-only assistant message, the text message and a rate-limit event.
CLAUDE = r'''
import fcntl, json, os, signal, sys
from pathlib import Path

root = Path(__file__).resolve().parent
fixture = json.loads((root / "native.json").read_text())
args = sys.argv[1:]
unsafe = fixture["unsafe"]
session = fixture["session_id"]
version = fixture["version"]
login = "USER" in os.environ    # without USER the macOS CLI cannot find its keychain login
cwd = str(Path.cwd())
tools = {"tools": ["Read", "Bash"], "agent-tool": ["Agent"], "task-tool": ["Task"]}.get(unsafe, [])
private_servers = [{"name": "fixture-private", "status": "connected", "source": "user"}]
servers = private_servers if unsafe == "mcp" else []
settings = {"apiKeyHelper": "/never/run/fixture-key-helper"} if unsafe == "settings" else {}


def option(flag):
    for index, arg in enumerate(args):
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
        if arg == flag and index + 1 < len(args):
            return args[index + 1]


def config(flag):
    value = option(flag)
    if value is None:
        return {}
    if value.startswith("{"):
        return json.loads(value)
    path = Path(value).resolve()
    return json.loads(path.read_bytes()) if path.is_relative_to(root) and path.is_file() else value


def record(stdin, **extra):
    with (root / "native.calls").open("a", encoding="utf-8") as out:
        print(json.dumps(dict(pid=os.getpid(), args=args, stdin=stdin, cwd=cwd, env=dict(os.environ), **extra),
                         ensure_ascii=False), file=out)


def emit(event):
    print(json.dumps(event), flush=True)


if args == ["--version"]:
    record("")
    print(f"{version} (Claude Code)")
    sys.exit(0)
if args[:2] == ["auth", "status"]:
    record("")
    account = {"loggedIn": True, "authMethod": "claude.ai" if login else "oauth_token", "apiProvider": "firstParty",
               "apiKeySource": None}
    if login and unsafe != "subscription-status":
        account["subscriptionType"] = "max"
    emit(account)
    sys.exit(0)
if not ({"-p", "--print"} & set(args)) or option("--output-format") != "stream-json":
    record("")
    sys.exit("expected native print with stream-json output")

cli_config = {"settings": config("--settings"), "mcp_config": config("--mcp-config")}
agents = fixture["stock_agents"] if fixture["stock"] else []
plugins = []
if fixture["stock"]:
    # Observable 2.1.339 behavior before and after disabling each bundled plugin.
    enabled = cli_config["settings"].get("enabledPlugins", {})
    plugins = [{"name": key.split("@")[0], "source": key, "path": "builtin"}
               for key in fixture["stock_plugins"] if enabled.get(key) is not False]
    if option("--tools") != "":
        tools = ["Agent", "Read"]
if unsafe == "agent":
    agents = [*fixture["stock_agents"][:-1], "fixture-custom"]
if unsafe == "plugin":
    plugins.append({"name": "fixture-custom", "source": "fixture-custom@fixture",
                    "path": "/never/load/fixture-plugin"})
init = dict(type="system", subtype="init", cwd=cwd, tools=tools, mcp_servers=servers, claude_code_version=version,
            uuid="550e8400-e29b-41d4-a716-446655440101", written_at="2026-12-08T09:15:00.101Z",
            permissionMode="dontAsk", apiKeySource="apiKeyHelper" if settings else "none", fast_mode_state="off",
            slash_commands=[], agents=agents, skills=[], plugins=plugins, output_style="default")
for key in ("model", "effort", "session_id"):
    if fixture[key] is not None:
        init[key] = fixture[key]


def report_inventory():
    emit(init)
    record("", inventory=init)


inventory_reported = False
if option("--input-format") == "stream-json":
    for line in sys.stdin:
        msg = json.loads(line)
        if msg["type"] == "user":
            blocks = msg["message"]["content"]
            prompt = blocks if isinstance(blocks, str) else "\n".join(b["text"] for b in blocks if b["type"] == "text")
            query = msg.get("shouldQuery", True)
            record(prompt, query=query, **cli_config)
            if query:
                break
            if not inventory_reported:
                report_inventory()
                inventory_reported = True
                result = dict(type="result", subtype="success", is_error=False,
                              uuid="550e8400-e29b-41d4-a716-446655440102", num_turns=0,
                              duration_api_ms=1 if unsafe == "local-result" else 0, stop_reason=None, result="")
                if session is not None:
                    result["session_id"] = session
                emit(result)
            continue
        if msg["type"] != "control_request":
            continue
        request = msg["request"]["subtype"]
        record(line, control=request)
        if request == "initialize" and fixture.get("rewrite"):
            # The auto-updater replaces the executable during the print session with this number (#856).
            rows = (root / "native.calls").read_text(encoding="utf-8").splitlines()
            if [json.loads(row).get("control") for row in rows].count("initialize") == fixture["rewrite"]:
                with open(__file__, "a", encoding="utf-8") as own:
                    own.write("# updated in place\n")
        account = fixture["account"] if login else {"apiProvider": "firstParty"}
        flag_settings = cli_config["settings"]
        response = {
            "initialize": {"commands": [], "models": [], "account": account, "claude_code_version": version,
                           "current_permission_mode": "dontAsk",
                           "agents": [{"name": name, "description": "Stock agent."}
                                      for name in (fixture["stock_agents"] if fixture["stock"] else [])]},
            "get_settings": {"effective": {**flag_settings, **settings},
                             "sources": [{"source": "flagSettings"}] if flag_settings else [],
                             "applied": {"model": fixture["model"], "effort": fixture["effort"],
                                         "apiProvider": "firstParty"}},
            "mcp_status": {"mcpServers": private_servers if unsafe == "late-mcp" and inventory_reported else servers},
        }.get(request, {})
        emit({"type": "control_response", "response": {
            "request_id": msg["request_id"], "subtype": "success", "response": response}})
    else:
        sys.exit(0)
else:
    prompt = sys.stdin.read()
    record(prompt, query=True, **cli_config)

if not inventory_reported:
    report_inventory()
else:
    # The query turn's own init: the verified one with a fresh uuid and written_at, or changed by `reinit`.
    emit({**init, "uuid": "550e8400-e29b-41d4-a716-446655440103", "written_at": "2026-12-08T09:15:02.207Z",
          **fixture["reinit"]})
marks = fixture["payload"]
found = next((mark for mark in marks if mark in prompt or any(mark in arg for arg in args)), None)
payload = found is not None
reply = (marks[found] if isinstance(marks, dict) else fixture["reply"]) if payload else "Ready."
mode = fixture["mode"] if payload else "ok"
if isinstance(mode, dict):
    mode = mode.get(found, "ok")
if payload and fixture.get("during"):
    # What happens elsewhere while Claude works: a command that has to end before the answer comes.
    import subprocess
    subprocess.run(fixture["during"]["args"], env=fixture["during"]["env"], stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, check=True, timeout=20)
identity = {"session_id": session} if session is not None else {}
for _ in range(2):
    emit(dict(type="system", subtype="thinking_tokens", estimated_tokens=48, **identity))
thinking = {"role": "assistant", "content": [{"type": "thinking", "thinking": "Weighing the quoted evidence.",
                                              "signature": "fixture-signature"}]}
assistant = {"role": "assistant", "content": [{"type": "text", "text": reply}]}
if fixture["model"] is not None:
    thinking["model"] = assistant["model"] = fixture["model"]
emit(dict(type="assistant", message=thinking, **identity))
emit(dict(type="assistant", message=assistant, **identity))
if mode == "hang":
    with (root / "native.lease").open("w") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        (root / "native.ready").touch()
        signal.alarm(fixture["hang"])
        signal.pause()
if mode == "partial":
    sys.exit(0)
emit(dict(type="rate_limit_event", rate_limit_info={"status": "allowed"}, **identity))
if mode == "native-error":
    emit(dict(type="result", subtype="error_during_execution", is_error=True,
              errors=["fixture native execution error"], **identity))
else:
    if mode == "wrong-session":
        identity = {"session_id": "550e8400-e29b-41d4-a716-446655440999"}
    emit(dict(type="result", subtype="success", is_error=False, num_turns=1, stop_reason="end_turn",
              result=" \n" if mode == "blank" else reply, **identity))
sys.exit(17 if mode == "nonzero" else 0)
'''


def install(root):
    """The executable's path, once it is written into the folder `root`."""
    path = Path(root, "claude-native")
    path.write_text(f"#!{sys.executable} -IS\n" + CLAUDE, encoding="utf-8")
    os.chmod(path, 0o755)
    return str(path)


def provide(root, payload, *, mode="ok", unsafe=None, reply="", model=MODEL, effort=None, session_id=SESSION,
            stock=True, version=VERSION, account=ACCOUNT, reinit=None, rewrite=None, during=None, hang=15):
    """What the executable in `root` does from now on; its calls so far are forgotten. A prompt with one of the
    `payload` texts gets `reply` in this `mode`, any other gets "Ready."; a `payload` {text: reply} gives the reply of
    its first text that the prompt has, and a `mode` {text: mode} the mode of that text, "ok" when it has none. `during`
    ({"args", "env"}) is a command it runs before that reply. In the mode "hang" the file native.ready says that it
    hangs, and it ends by itself after `hang` seconds."""
    Path(root, "native.json").write_text(json.dumps(dict(
        mode=mode, unsafe=unsafe, reply=reply, model=model, effort=effort, session_id=session_id, stock=stock,
        version=version, account=account, reinit=reinit or {}, rewrite=rewrite, during=during, hang=hang,
        stock_agents=STOCK_AGENTS, stock_plugins=STOCK_PLUGINS, payload=payload)), encoding="utf-8")
    for name in ("native.calls", "native.ready"):
        Path(root, name).unlink(missing_ok=True)


def invocations(root):
    calls = Path(root, "native.calls")
    return [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()] if calls.is_file() else []


def print_sessions(calls):
    """Whether each print process got a query, in the order they opened. The check of a start (#856) opens one that
    never does, so [False, True] is one check and then the session that gets the prompt."""
    queried = {call["pid"] for call in calls if call.get("query") is True}
    return [call["pid"] in queried for call in calls if call.get("control") == "initialize"]


def option(argv, flag):
    for index, arg in enumerate(argv):
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
        if arg == flag:
            return argv[index + 1]
    return None
