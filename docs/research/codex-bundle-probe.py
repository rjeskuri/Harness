"""Run the #698 macOS recording fixture with synthetic inputs only, or re-inspect a saved capture offline.

`toolfree` is the verified tool-free launch tuple (#701, docs/research/codex-driver.md 2r); `empty`, `seeded` and
`inherited` are the #698 cases (2q). `classify DIR` reads a capture directory back without launching anything.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import threading


NATIVE = Path("/opt/homebrew/lib/node_modules/@openai/codex/node_modules/"
              "@openai/codex-darwin-arm64/vendor/aarch64-apple-darwin/bin/codex")
SHA256 = "5a636cfee64f3f39399a37ba9808fdeb737c6d90c5534dfa90deab7b8b9126c7"
VERSION = "codex-cli 0.174.0"
MODEL = "gpt-6.2-sol"
KEY = "harness-698-synthetic-key"
PROMPT = "HARNESS_698_PROMPT. Reply with one word."
BRIEF = "HARNESS_701_BRIEF. Answer using only the user message."
# Each case's approved Responses input, in order: one (role, texts) per message.
APPROVED = {"toolfree": [("developer", [BRIEF]), ("user", [PROMPT])], "empty": [("user", [PROMPT])],
            "seeded": [("user", [PROMPT])], "inherited": [("user", [PROMPT])]}
MARKERS = ("HARNESS_698_WORKSPACE_DOC", "HARNESS_698_HOME_DOC", "HARNESS_698_SKILL",
           "HARNESS_698_CONFIG", "HARNESS_698_HOOK", "harness_698_mcp")
FEATURES_OFF = ("apps", "plugins", "remote_plugin", "hooks", "code_mode", "memories",
                "shell_tool", "shell_snapshot", "unified_exec", "unified_exec_tty",
                "multi_agent", "multi_agent_v2", "view_image", "image_generation",
                "browser_use", "computer_use", "skill_mcp_dependency_install",
                "enable_request_compression")
# `toolfree` only, on top of FEATURES_OFF: the rest of the features Codex 0.174.0 disables for its own read-only
# temporary structured thread.
TOOLFREE_FEATURES_OFF = ("code_mode_only", "context_management", "current_time_reminder", "deferred_executor",
                         "enable_fanout", "goals", "request_permissions_tool", "standalone_web_search",
                         "token_budget", "tool_suggest")
TOOLFREE_TOP = """include_permissions_instructions = false
include_environment_context = false
include_apps_instructions = false
include_collaboration_mode_instructions = false
"""
TOOLFREE_TABLES = """
[tools.experimental_request_user_input]
enabled = false

[tools.update_plan]
enabled = false

[skills]
include_instructions = false
"""
# The bundled catalog's MODEL entry keeps everything but these: no code mode, patch, multi-agent, experimental or
# search tools, and the full request rather than the lite one.
CATALOG_OVERRIDES = {"tool_mode": None, "apply_patch_tool_type": None, "multi_agent_version": None,
                     "experimental_supported_tools": [], "supports_search_tool": False, "use_responses_lite": False}


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def read_json(path, lines=False):
    """The JSON value at path (a list of values for JSON Lines); a missing or malformed file is inconclusive."""
    try:
        text = path.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()] if lines else json.loads(text)
    except (OSError, ValueError) as error:
        raise SystemExit(f"inconclusive: cannot read {path.name}: {error}")


def setup(root, port, case, outer):
    """The disposable directories, child environment and Codex home for case; returns cwd, env and launch facts."""
    home, codex, work, tmp = (root / name for name in ("home", "codex-home", "workspace", "tmp"))
    for directory in (home, codex, work, tmp):
        directory.mkdir()
    env = {"HOME": str(home), "CODEX_HOME": str(codex), "TMPDIR": str(tmp),
           "PATH": "/usr/bin:/bin", "HARNESS_698_MODEL_KEY": KEY}
    version = subprocess.check_output([*outer, "--version"], cwd=work, env=env, text=True).strip()
    if version != VERSION:
        raise SystemExit(f"expected {VERSION}, saw {version}")
    launch = {"case": case, "version": version}
    config = f"""model = "{MODEL}"
model_provider = "harness_recording"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
cli_auth_credentials_store = "file"
check_for_update_on_startup = false
"""
    tables = f"""
[analytics]
enabled = false

[agents]
enabled = false

[model_providers.harness_recording]
name = "Harness recording fixture"
base_url = "http://127.0.0.1:{port}/v1"
env_key = "HARNESS_698_MODEL_KEY"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
"""
    if case == "toolfree":
        # Before config.toml exists, so strict config never sees a catalog path that is not there yet.
        bundled = json.loads(subprocess.check_output([*outer, "debug", "models", "--bundled"], cwd=work, env=env))
        entries = [entry for entry in bundled["models"] if entry.get("slug") == MODEL]
        if len(entries) != 1:
            raise SystemExit(f"expected one bundled {MODEL} catalog entry, saw {len(entries)}")
        catalog = codex / "catalog.json"
        write_json(catalog, {"models": [dict(entries[0], **CATALOG_OVERRIDES)]})
        launch["catalog_sha256"] = hashlib.sha256(catalog.read_bytes()).hexdigest()
        config += f"model_catalog_json = {json.dumps(str(catalog))}\n" + TOOLFREE_TOP
        tables = TOOLFREE_TABLES + tables
    elif case != "empty":
        workspace_doc, home_doc, skill, instruction, hook, mcp = MARKERS
        for path, marker in ((work / "AGENTS.md", workspace_doc), (codex / "AGENTS.md", home_doc)):
            path.write_text(marker + "\n", encoding="utf-8")
        skills = work / ".agents" / "skills" / "fixture"
        skills.mkdir(parents=True)
        (skills / "SKILL.md").write_text(f"---\nname: fixture\ndescription: {skill}\n---\n",
                                        encoding="utf-8")
        output = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": hook}}
        command = shlex.join(["/usr/bin/touch", str(root / "hook-ran")])
        command += " && " + shlex.join(["/usr/bin/printf", "%s\\n", json.dumps(output)])
        write_json(codex / "hooks.json", {
            "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]},
        })
        config = f'developer_instructions = "{instruction}"\n' + config
        tables += f'\n[mcp_servers.{mcp}]\nenabled = false\nurl = "http://127.0.0.1:{port}/mcp"\n'
    (codex / "config.toml").write_text(config + tables, encoding="utf-8")
    return work, env, launch


class Recorder(BaseHTTPRequestHandler):
    def record(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        index = len(self.server.exchanges)
        path = self.server.root / f"http-{index}.body"
        path.write_bytes(raw)
        headers = [(name, value) for name, value in self.headers.items()
                   if name.lower() in ("content-type", "content-encoding", "user-agent")
                   or name.lower().startswith("x-codex-")]
        exchange = {"method": self.command, "path": self.path, "body_file": path.name,
                    "fixture_bearer": self.headers.get("Authorization") == f"Bearer {KEY}",
                    "headers": headers}
        self.server.exchanges.append(exchange)
        write_json(self.server.root / "http.json", self.server.exchanges)
        if self.command != "POST" or self.path != "/v1/responses" or not exchange["fixture_bearer"]:
            self.send_error(400, "Expected synthetic Responses request")
            return
        message = {"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": "Recorded", "annotations": []}]}
        response = {"id": "resp_fixture", "object": "response", "model": MODEL, "status": "completed",
                    "output": [message], "usage": None}
        events = (("response.created", {"response": dict(response, status="in_progress", output=[])}),
                  ("response.output_item.done", {"item": message, "output_index": 0}),
                  ("response.completed", {"response": response}))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for sequence, (event, fields) in enumerate(events):
            payload = json.dumps(dict(fields, type=event, sequence_number=sequence))
            self.wfile.write(f"event: {event}\ndata: {payload}\n\n".encode())

    do_GET = do_POST = record


async def run_turn(root, argv, work, env, case):
    with (root / "stderr.log").open("wb") as stderr, (root / "rpc.jsonl").open("w") as log:
        child = await asyncio.create_subprocess_exec(
            *argv, cwd=work, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=stderr, limit=8 * 1024 * 1024,
        )

        async def receive():
            line = await child.stdout.readline()
            if not line:
                raise RuntimeError("app-server closed stdout. See stderr.log.")
            message = json.loads(line)
            print(json.dumps({"from": "server", **message}), file=log, flush=True)
            return message

        async def rpc(method, params, ident=None):
            message = {"method": method, "params": params}
            if ident is not None:
                message["id"] = ident
            print(json.dumps({"from": "client", **message}), file=log, flush=True)
            child.stdin.write((json.dumps(message) + "\n").encode())
            await child.stdin.drain()
            while ident is not None:
                reply = await receive()
                if reply.get("id") == ident and "method" not in reply:
                    if "error" in reply:
                        raise RuntimeError(f"{method}: {reply['error']}")
                    return reply["result"]

        async def exchange():
            await rpc("initialize", {"clientInfo": {"name": "harness-698", "version": "1"},
                                     "capabilities": {"experimentalApi": True}}, 1)
            await rpc("initialized", {})
            effective = await rpc("config/read", {"cwd": str(work), "includeLayers": True}, 2)
            config = effective["config"]
            if config["model_provider"] != "harness_recording" or config["model"] != MODEL:
                raise RuntimeError("effective model or provider changed")
            for name, layer in (config.get("mcp_servers") or {}).items():
                if name != MARKERS[-1] or layer.get("enabled") is not False:
                    raise RuntimeError("unexpected effective MCP configuration")
            start = {"cwd": str(work), "ephemeral": True}
            if case == "toolfree":
                start["baseInstructions"] = BRIEF
            thread = await rpc("thread/start", start, 3)
            if thread["modelProvider"] != "harness_recording" or thread["model"] != MODEL:
                raise RuntimeError("thread model or provider changed")
            params = {"threadId": thread["thread"]["id"], "input": [{"type": "text", "text": PROMPT}]}
            if case != "inherited":
                params["environments"] = []
            turn = await rpc("turn/start", params, 4)
            while True:
                event = await receive()
                if event.get("method") == "turn/completed":
                    result = event["params"]["turn"]
                    if result["id"] == turn["turn"]["id"]:
                        return result["status"]

        try:
            return await asyncio.wait_for(exchange(), timeout=40)
        finally:
            if child.returncode is None:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
            await child.communicate()


def tool_names(tools, location, prefix=""):
    if not isinstance(tools, list):
        raise SystemExit(f"inconclusive: expected a tool array at {location}")
    names = []
    for tool in tools:
        if not isinstance(tool, dict) or not tool.get("name") or not isinstance(tool["name"], str):
            raise SystemExit(f"inconclusive: unexpected tool descriptor at {location}")
        name = prefix + tool["name"]
        if tool.get("type") == "namespace":
            names.extend(tool_names(tool.get("tools"), location, prefix=f"{name}."))
        elif tool.get("type") in ("function", "custom") and "tools" not in tool:
            names.append(name)
        else:
            raise SystemExit(f"inconclusive: unexpected tool type at {location} for {name}")
    return names


def observe(root, case, status, exchanges):
    """Inspect one capture, live or saved: the tool envelopes, the input against the case's approved material, the
    side effects. The verdict passes only with no tool, no top-level instructions and exactly the approved input."""
    if case not in APPROVED:
        raise SystemExit(f"inconclusive: unknown case {case!r}")
    if status != "completed" or len(exchanges) != 1:
        raise SystemExit(f"inconclusive: turn={status}, HTTP exchanges={len(exchanges)}")
    exchange = exchanges[0]
    if (not isinstance(exchange, dict) or exchange.get("method") != "POST" or exchange.get("path") != "/v1/responses"
            or exchange.get("body_file") != "http-0.body" or exchange.get("fixture_bearer") is not True):
        raise SystemExit("inconclusive: expected one authenticated synthetic Responses POST")
    body = read_json(root / exchange["body_file"])
    if not isinstance(body, dict) or body.get("model") != MODEL or not isinstance(body.get("input"), list):
        raise SystemExit("inconclusive: model or Responses input envelope did not match")

    top = {"present": "tools" in body}
    names = []
    if top["present"]:
        top["tools"] = body["tools"]
        names = tool_names(top["tools"], "tools")
    inline, inputs, material = [], [], []
    prompt_seen = False
    for index, item in enumerate(body["input"]):
        location = f"input[{index}]"
        if not isinstance(item, dict):
            raise SystemExit(f"inconclusive: unexpected item at {location}")
        kind, role = item.get("type"), item.get("role")
        summary = {"type": kind, "role": role}
        if kind == "additional_tools" and role == "developer":
            tools = item.get("tools")
            names.extend(tool_names(tools, f"{location}.tools"))
            inline.append({"input_index": index, "tools": tools})
            material.append((kind, None))
        elif kind == "message" and role in ("developer", "user") and "tools" not in item:
            content = item.get("content")
            if not isinstance(content, list) or any(
                not isinstance(part, dict) or part.get("type") != "input_text"
                or not isinstance(part.get("text"), str) for part in content
            ):
                raise SystemExit(f"inconclusive: unexpected message content at {location}")
            texts = [part["text"] for part in content]
            summary["content"] = [
                {"first_line": text.partition("\n")[0], "characters": len(text),
                 "markers": [marker for marker in MARKERS if marker in text]} for text in texts
            ]
            prompt_seen = prompt_seen or (role == "user" and texts == [PROMPT])
            material.append((role, texts))
        else:
            raise SystemExit(f"inconclusive: unexpected item at {location}: type={kind!r}, role={role!r}")
        inputs.append(summary)
    if not prompt_seen:
        raise SystemExit("inconclusive: exact synthetic prompt missing as a user message")

    markers = [marker for marker in MARKERS if marker in json.dumps(body)]
    checks = {"no_tools": not top.get("tools") and not inline, "no_instructions": "instructions" not in body,
              "approved_input": material == APPROVED[case]}
    verdict = "passed" if all(checks.values()) else "failed"
    return {"case": case, "turn_status": status, "tool_free_verdict": verdict, "checks": checks,
            "tool_names": names, "top_level_tools": top, "inline_tools": inline, "input": inputs, "markers": markers,
            "request_fields": {key: value for key, value in body.items() if key not in ("tools", "input")},
            "http": exchange, "hook_ran": (root / "hook-ran").exists(),
            "auth_file_created": (root / "codex-home" / "auth.json").exists()}


def classify(root):
    """Re-inspect a saved capture directory: no launch, no native executable, no host checks."""
    launch = read_json(root / "launch.json")
    completed = [line for line in read_json(root / "rpc.jsonl", lines=True)
                 if isinstance(line, dict) and line.get("from") == "server" and line.get("method") == "turn/completed"]
    try:
        status = completed[-1]["params"]["turn"]["status"] if completed else None
    except (KeyError, TypeError):
        status = None
    exchanges = read_json(root / "http.json")
    if not isinstance(launch, dict) or not isinstance(exchanges, list):
        raise SystemExit("inconclusive: launch.json or http.json has an unexpected shape")
    return observe(root, launch.get("case"), status, exchanges)


def report(root, observation):
    write_json(root / "observation.json", observation)
    print(f"recorded: turn={observation['turn_status']}, tool-free={observation['tool_free_verdict']}, "
          f"tools={observation['tool_names']}, context markers={observation['markers']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for case in APPROVED:
        commands.add_parser(case, help=f"record one live {case} turn").add_argument(
            "--native", type=Path, default=NATIVE)
    commands.add_parser("classify", help="re-inspect a saved capture directory offline").add_argument(
        "directory", type=Path)
    args = parser.parse_args()
    if args.command == "classify":
        report(args.directory, classify(args.directory))
        return
    native = args.native.resolve(strict=True)
    with native.open("rb") as binary:
        if binary.read(4) != b"\xcf\xfa\xed\xfe":
            parser.error("expected a native Mach-O executable")
        binary.seek(0)
        digest = hashlib.sha256()
        for chunk in iter(lambda: binary.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != SHA256:
        parser.error("native executable does not match the recorded SHA-256")
    outside = [Path("/etc/codex"), Path("/Library/Application Support/Codex"),
               Path("/Library/Managed Preferences/com.openai.codex.plist")]
    outside.extend(parent / name for parent in (Path("/private/tmp"), Path("/private"), Path("/"))
                   for name in ("AGENTS.md", "AGENTS.override.md", ".agents", ".codex", ".git"))
    for path in outside:
        if os.path.lexists(path):
            parser.error(f"unexpected external Codex input at {path}")

    root = Path(tempfile.mkdtemp(prefix="harness-698-", dir="/private/tmp"))
    print(f"fixture: {root}", flush=True)
    with HTTPServer(("127.0.0.1", 0), Recorder) as recorder:
        recorder.root, recorder.exchanges = root, []
        port = recorder.server_port
        profile = ('(version 1) (allow default) (deny network*) '
                   f'(allow network-outbound (remote ip "localhost:{port}")) '
                   '(deny file-read* (subpath "/Users"))')
        outer = ["/usr/bin/sandbox-exec", "-p", profile, str(native)]
        work, env, launch = setup(root, port, args.command, outer)
        argv = [*outer, "--no-daemon", "app-server", "--listen", "stdio://", "--strict-config"]
        for feature in FEATURES_OFF + (TOOLFREE_FEATURES_OFF if args.command == "toolfree" else ()):
            argv.extend(("--disable", feature))
        write_json(root / "launch.json", dict(launch, sha256=digest.hexdigest(), argv=argv, cwd=str(work), env=env))
        threading.Thread(target=recorder.serve_forever, daemon=True).start()
        try:
            status = asyncio.run(run_turn(root, argv, work, env, args.command))
        finally:
            recorder.shutdown()
        report(root, observe(root, args.command, status, recorder.exchanges))


if __name__ == "__main__":
    main()
