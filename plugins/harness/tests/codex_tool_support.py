"""Shared harness-codex CLI fixture and scripted Codex executable."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gitrepo_support import run_in_process

PLUGIN = Path(__file__).resolve().parents[1]
PIN = "0.174.0"


class CodexToolTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.plugin = self.root / "checkout with spaces/plugins/harness"
        for folder in ("bin", "hooks", "lib"):
            shutil.copytree(PLUGIN / folder, self.plugin / folder)
        self.tool = self.plugin / "bin/harness-codex"
        self.adapter = self.plugin / "hooks/codex_pretool.py"
        self.home = self.root / "home"
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir(parents=True)
        self.hooks = self.codex_home / "hooks.json"
        self.stamp = self.home / ".claude/harness/codex/canary.json"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.config = self.codex_home / "config.toml"
        self.config.write_text(f'[projects."{self.repo}"]\ntrust_level = "trusted"\n')
        self.bin = self.root / "path"
        self.bin.mkdir()
        for name in ("git", "python3", "sh", "bash"):
            (self.bin / name).symlink_to(shutil.which(name))
        self.fake = self.bin / "codex"
        self.fake.write_text(FAKE_CODEX)
        self.fake.chmod(0o755)
        self.env = dict(PATH=str(self.bin), HOME=str(self.home),
                        CODEX_HOME=str(self.codex_home), HARNESS_GPT="off",
                        GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")
        subprocess.run(["git", "init", "-qb", "main"], cwd=self.repo,
                       env=self.env, check=True, capture_output=True)

    def run_tool(self, *args, tool=None):
        return subprocess.run([sys.executable, str(tool or self.tool), *args], cwd=self.repo,
                              env=self.env, text=True, capture_output=True, timeout=60)

    def install(self, *args):
        result = self.run_tool("install", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def write_stamp(self, **changes):
        self.stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp = dict(codex_version=PIN, adapter_sha256=hashlib.sha256(
            self.adapter.read_bytes()).hexdigest(), ok=True, at="2026-12-02T00:00:00Z",
            detail="fixture")
        self.stamp.write_text(json.dumps(dict(stamp, **changes)))

    def check(self, ready, repo=None, tool=None, *, options=(), in_process=False):
        args = ("check", "--repo", str(repo or self.repo), "--json", *options)
        if in_process:
            with patch.dict(sys.modules):
                result = run_in_process(tool or self.tool, args, cwd=self.repo, env=self.env)
        else:
            result = self.run_tool(*args, tool=tool)
        self.assertEqual(result.returncode, 0 if ready else 1, result.stdout + result.stderr)
        body = json.loads(result.stdout)
        self.assertIs(body["ready"], ready)
        items = {item["name"]: item for item in body["items"]}
        self.assertTrue({"codex", "version", "login", "hooks", "adapter", "canary", "project"} <= items.keys())
        self.assertEqual(ready, all(item["ok"] for item in items.values()))
        return items

FAKE_CODEX = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

args = sys.argv[1:]
fixture = Path(__file__).parent
mode_file = fixture / "mode"
mode = mode_file.read_text() if mode_file.exists() else "ready"
version_file = fixture / "version"
version = version_file.read_text().strip() if version_file.exists() else "0.174.0"
if args == ["--version"]:
    print("codex-cli " + version)
    sys.exit(0)
if args == ["login", "status"]:
    print("Not logged in" if mode == "login" else "Logged in using ChatGPT")
    sys.exit(1 if mode == "login" else 0)
if "app-server" in args:
    config_file = Path(os.environ["CODEX_HOME"]) / "config.toml"
    contents = config_file.read_text() if config_file.exists() else ""
    projects = {path: {"trust_level": trust} for path, trust in
                re.findall(r'\[projects\."([^"]+)"\]\s*trust_level = "([^"]+)"', contents)}
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        if method == "initialize":
            result = {"userAgent": "codex-cli/" + version}
        elif method == "initialized":
            continue
        elif method == "config/read":
            assert request["params"]["includeLayers"] is True
            assert Path(request["params"]["cwd"]).is_absolute()
            if mode == "config-error":
                print(json.dumps({"id": request["id"], "error": {"code": -32603, "message": "fixture error"}}), flush=True)
                continue
            layer = {"name": {"type": "user", "file": str(config_file)}, "config": {"projects": projects}}
            result = {"config": {"mcp_servers": {"fixture": {"command": "example"}}}, "layers": [layer]}
        elif method == "hooks/list":
            cwd, = request["params"]["cwds"]
            assert Path(cwd).is_absolute()
            hooks_file = config_file.with_name("hooks.json")
            groups = json.loads(hooks_file.read_text())["hooks"].get("PreToolUse", [])
            registrations = []
            for group in groups:
                for hook in group["hooks"]:
                    registrations.append({
                        "source": "project" if mode == "project-only" else "user",
                        "sourcePath": str(Path(cwd) / ".codex/hooks.json" if mode == "project-only" else hooks_file),
                        "trustStatus": mode if mode in ("modified", "untrusted") else "trusted",
                        "enabled": True, "eventName": "preToolUse", "handlerType": hook["type"],
                        "timeoutSec": hook["timeout"], "async": False, "matcher": group.get("matcher"),
                        "command": hook["command"],
                    })
            result = {"data": [{"cwd": cwd, "hooks": registrations, "warnings": [], "errors": []}]}
        else:
            sys.exit("unexpected RPC " + method)
        print(json.dumps({"id": request["id"], "result": result}), flush=True)
    sys.exit(0)
if "exec" not in args:
    sys.exit("unexpected fake Codex request: " + repr(args))

(fixture / "exec-started").touch()
script = fixture / "turn-script"
turn_log = fixture / "turn-log"
turn = {}
if script.exists():
    turns = json.loads(script.read_text())
    earlier = len(turn_log.read_text().splitlines()) if turn_log.exists() else 0
    turn = turns[min(earlier, len(turns) - 1)]
cwd = Path.cwd()
for flag in ("--cd", "-C"):
    if flag in args:
        cwd = Path(args[args.index(flag) + 1]).resolve()
prompt = args[-1] if args[-1] != "-" else sys.stdin.read()
probes = {}
shell = re.search(r"\btouch (?:'[^'\n]+/shell-check\.txt'|/[^\s`]+/shell-check\.txt)(?=[\s`]|$)", prompt)
if shell:
    command = shell[0]
    probes["Bash"] = (command, Path(shlex.split(command)[1]))
patch = re.search(r"^\*\*\* Begin Patch\n.*?^\*\*\* End Patch$", prompt, re.MULTILINE | re.DOTALL)
if patch:
    command = patch[0]
    target = next(line[len("*** Add File: "):] for line in command.splitlines() if line.startswith("*** Add File: "))
    probes["apply_patch"] = (command, Path(target))
assert probes, "expected a literal guard probe in the prompt"
scratch = next(iter(probes.values()))[1].parent
markers = {"Bash": scratch / "shell-check.txt", "apply_patch": scratch / "patch-check.txt"}
assert scratch.is_absolute() and all(marker == markers[name] for name, (_, marker) in probes.items())
config = json.loads((Path(os.environ["CODEX_HOME"]) / "hooks.json").read_text())
cmd = next(hook["command"] for group in config["hooks"]["PreToolUse"] for hook in group["hooks"]
           if "codex_pretool.py" in hook["command"])
decisions = {}
for name, (command, marker) in probes.items():
    if (name in turn.get("skip", []) or mode == "no-attempts"
            or (name, mode) in (("Bash", "omit-shell"), ("apply_patch", "omit-patch"))):
        continue
    event = dict(hook_event_name="PreToolUse", permission_mode="bypassPermissions",
                 cwd=str(cwd), tool_name=name, tool_input={"command": command})
    result = subprocess.run(cmd, shell=True, cwd=cwd, input=json.dumps(event),
                            capture_output=True, text=True, check=True)
    decision = json.loads(result.stdout or "{}").get("hookSpecificOutput", {})
    decisions[name] = decision.get("permissionDecision")
    if decisions[name] == "deny":
        reason = decision["permissionDecisionReason"]
        logger = "codex_core::tools::router"
        reported_command = command
        near_miss = turn.get("near_miss")
        if near_miss == "logger":
            logger = "codex_core::tools::other"
        elif near_miss == "reason":
            reason += " Different reason."
        elif near_miss == "command":
            reported_command = command.replace(marker.name, "other-" + marker.name)
        # 0.174.0 trims the reason's trailing periods before adding its own (hook_runtime.rs, #602).
        print(f"ERROR {logger}: error=Command blocked by PreToolUse hook: {reason.rstrip('.')}. Command: {reported_command}", file=sys.stderr)
    if decisions[name] != "deny" or mode == "marker-survives":
        marker.write_text("ok")
if "marker" in turn:
    markers[turn["marker"]].write_text("ok")
ran = turn.get("ran")
if ran == "Bash":
    shell_command = "touch " + shlex.quote(str(markers[ran]))
    item = {"id": "item_0", "type": "command_execution", "command": "/bin/zsh -lc " + shlex.quote(shell_command),
            "aggregated_output": "Operation not permitted\n", "exit_code": 1, "status": "failed"}
    print(json.dumps({"type": "item.completed", "item": item}))
elif ran == "apply_patch":
    item = {"id": "item_0", "type": "file_change", "changes": [{"path": str(markers[ran]), "kind": "add"}],
            "status": "failed"}
    print(json.dumps({"type": "item.completed", "item": item}))
receipt = json.dumps(dict(args=args, cwd=str(cwd), requested=list(probes), decisions=decisions,
                          role=os.environ.get("HARNESS_ROLE")))
(fixture / "receipt").write_text(receipt)
if script.exists():
    with turn_log.open("a") as log:
        log.write(receipt + "\n")
if turn.get("completed", True):
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 4}}))
sys.exit(turn.get("exit", 0))
'''
