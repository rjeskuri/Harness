"""Shared subprocess fixtures for Codex role tests."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

from work_support import CopiedProject, WorkTest, HERE, executable, write

PLUGIN = Path(HERE).parent
CREDS = ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
         "HARNESS_API_KEY_CMD", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
FAKE = """
import json, os, subprocess, sys, time
from pathlib import Path
args = sys.argv[1:]
if "app-server" in args:
    for line in sys.stdin:
        request = json.loads(line)
        if request["method"] == "initialized":
            continue
        if request["method"] == "initialize":
            result = {}
        elif request["method"] == "config/read":
            policy = {"inherit": "all", "include_only": ["*"], "exclude": [], "ignore_default_excludes": True}
            result = {"config": {"shell_environment_policy": policy}, "layers": []}
        else:
            sys.exit("unexpected RPC")
        print(json.dumps({"id": request["id"], "result": result}), flush=True)
    sys.exit(0)
if "debug" in args:
    Path(os.environ["CALLS"]).with_suffix(".probe").touch()
    tools = [{"type":"function", "name":"exec_command", "parameters":{"properties":{"yield_time_ms":{}}}},
             {"type":"function", "name":"write_stdin"}]
    print(json.dumps([{"type":"additional_tools", "tools":tools}]))
    sys.exit(0)
if "mcp" in args:
    if not all(x in args for x in ("hooks", "apps", "plugins")):
        sys.exit("MCP discovery must disable extensions")
    if os.environ.get("MCP_GATE"):
        gate = Path(os.environ["MCP_GATE"])
        gate.with_suffix(".waiting").touch()
        for _ in range(500):
            if gate.exists():
                break
            time.sleep(0.02)
        else:
            sys.exit("discovery gate timed out")
    if os.environ.get("MCP_CHANGE") == "commit":
        subprocess.run(["git","-c","commit.gpgsign=false","commit","-q","--allow-empty","-m","moved"], check=True)
    elif os.environ.get("MCP_CHANGE") == "dirty":
        Path("changed-during-discovery").touch()
    print(json.dumps([{"name":"probe","enabled":True}]))
    sys.exit(0)
mode = os.environ.get("MODE", "ok")
if mode in ("sleep", "orphan"):
    lease = Path(os.environ["CALLS"]).with_suffix(".child")
    r, w = os.pipe()
    child = subprocess.Popen([sys.executable, "-c",
        "import fcntl, os, sys, time; f=open(sys.argv[1], 'w'); fcntl.flock(f, fcntl.LOCK_EX); "
        "os.write(int(sys.argv[2]), b'1'); time.sleep(90)", str(lease), str(w)], pass_fds=(w,))
    os.close(w)
    assert os.read(r, 1) == b'1'
    os.close(r)
with open(os.environ["CALLS"], "a") as f:
    print(json.dumps([args, sys.stdin.read(), os.getcwd(), dict(os.environ),
                      child.pid if mode == "sleep" else None]), file=f)
if mode == "sleep":
    time.sleep(90)
Path(args[args.index("-o")+1]).write_text("" if mode == "empty" else os.environ.get("FINAL", "review"))
if mode == "quota":
    print(json.dumps({"type":"turn.failed","error":{"message":"You’ve hit your usage limit. " + os.environ.get("QUOTA_RETRY", "Try again at 3 PM.")}}))
sys.exit(1 if mode in ("quota", "error") else 0)
"""


class RoleFixture(CopiedProject, WorkTest):
    def setUp(self):
        super().setUp()
        self.brief = write(os.path.join(self.tmp, "brief"), "inspect this change\n")
        self.calls = Path(self.tmp, "calls")
        self.fake = executable(os.path.join(self.tmp, "codex"), f"#!{sys.executable} -IS\n" + FAKE)
        self.linked = os.path.join(self.tmp, "linked")
        self.git(self.repo, "worktree", "add", "-qb", "linked", self.linked)
        write(self.cache_path(), json.dumps({"worktree": self.linked}))
        self.environment = self.env(HARNESS_CODEX=self.fake, CALLS=str(self.calls),
                                    **dict.fromkeys(CREDS, "secret"))

    def start(self, role="planner", *args):
        return self.ok_json("role", "start", role, "--json", "--brief-file", self.brief,
                            *args, env=self.environment)

    def wait(self, run, code=0, seconds=5):
        p = self.work("role", "wait", run["id"], "--json", "--timeout", str(seconds), env=self.environment)
        self.assertEqual(p.returncode, code, p.stderr + p.stdout)
        return json.loads(p.stdout)


# The writers' fake Codex: an app-server for the readiness RPCs, then FAKE. config/read reports the sandbox as
# codex-cli 0.174.0 does: a `-c sandbox_...` session flag shows in the effective config, `-s` does not, and
# SANDBOX (JSON) stands for a layer above the session flags that has the last word. An exec writes EDITS (JSON,
# path -> text) under its cwd before FAKE writes FINAL as the final message.
WRITER_FAKE = """
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
mode = os.environ.get("SHELL_MODE", "one-shot")
if "app-server" in args:
    cwd = os.getcwd()
    config_home = Path(os.environ["CODEX_HOME"])
    for line in sys.stdin:
        req = json.loads(line)
        method = req["method"]
        if method == "initialized":
            continue
        if method == "initialize":
            result = {}
        elif method == "config/read":
            projects = {} if mode == "no-trust" else {os.environ["MAIN"]: {"trust_level": "trusted"}}
            policy = {"inherit": "all", "exclude": [], "include_only": ["*"], "ignore_default_excludes": True,
                      "set": {"GH_TOKEN": "injected"} if mode == "unsafe-policy" else {}}
            defaults = {"writable_roots": [], "network_access": False, "exclude_tmpdir_env_var": False,
                        "exclude_slash_tmp": False}
            config = {"mcp_servers": {"probe": {}}, "shell_environment_policy": policy,
                      "sandbox_mode": None, "sandbox_workspace_write": None}
            for flag, value in zip(args, args[1:]):
                key, _, raw = value.partition("=")
                if flag != "-c" or not key.startswith("sandbox_"):
                    continue
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = raw
                if key == "sandbox_mode":
                    config["sandbox_mode"] = parsed
                elif key.startswith("sandbox_workspace_write."):
                    table = config["sandbox_workspace_write"] = config["sandbox_workspace_write"] or dict(defaults)
                    table[key.split(".", 1)[1]] = parsed
            forced = json.loads(os.environ.get("SANDBOX") or "{}")
            if "sandbox_mode" in forced:
                config["sandbox_mode"] = forced["sandbox_mode"]
            if "sandbox_workspace_write" in forced:
                config["sandbox_workspace_write"] = dict(config["sandbox_workspace_write"] or defaults,
                                                         **forced["sandbox_workspace_write"])
            result = {"config": config, "layers": [{"name": {
                "type": "user", "file": str(config_home / "config.toml")}, "config": {"projects": projects}}]}
        elif method == "hooks/list":
            hook = {"source": "user", "sourcePath": str(config_home / "hooks.json"),
                    "command": os.environ["ENTRY"], "enabled": mode != "disabled-hook", "trustStatus": "trusted",
                    "handlerType": "command", "eventName": "preToolUse", "async": False, "timeoutSec": 40}
            result = {"data": [{"cwd": cwd, "hooks": [hook]}]}
        elif method == "configRequirements/read":
            assert req.get("params") is None
            result = {"requirements": None if mode == "unmanaged" else
                      {"featureRequirements": {"unified_exec": False}}}
        else:
            sys.exit(3)
        print(json.dumps({"id": req["id"], "result": result}), flush=True)
    sys.exit(0)
if "debug" in args and mode != "interactive":
    props = {"timeout_ms": {}}
    tools = [] if mode == "absent" else [{"type": "function", "name": "exec_command",
                                          "parameters": {"properties": props}}]
    Path(os.environ["CHECKED"] + ".tools").write_text(json.dumps(args))
    print(json.dumps([{"type": "additional_tools", "tools": tools}]))
    sys.exit(0)
if "exec" in args:
    for rel, text in json.loads(os.environ.get("EDITS") or "{}").items():
        Path(rel).parent.mkdir(parents=True, exist_ok=True)
        Path(rel).write_text(text)
""" + FAKE


class WriterFixture(CopiedProject, WorkTest):
    """A ticket worktree on t/12-role, a fixture plugin whose harness-codex check answers REPLY, and WRITER_FAKE."""

    def setUp(self):
        super().setUp()
        self.linked = str(Path(self.tmp) / "linked")
        self.git(self.repo, "worktree", "add", "-qb", "t/12-role", self.linked)
        write(self.cache_path(), json.dumps({"worktree": self.linked, "branch": "t/12-role"}))
        self.brief = write(str(Path(self.tmp) / "brief"), "inspect change\n")
        self.calls = Path(self.tmp) / "calls"
        self.receipt = Path(self.tmp) / "checked"
        self.reply = Path(self.tmp) / "reply.json"
        self.reply.write_text(json.dumps({"ready": True, "items": [{"name": "hooks", "ok": True, "detail": "ok"}]}))
        fixture = Path(self.tmp) / "plugin"
        (fixture / "bin").mkdir(parents=True)
        for folder in ("agents", "codex"):
            shutil.copytree(PLUGIN / folder, fixture / folder)
        for folder in ("lib", "shim", "hooks"):
            (fixture / folder).symlink_to(PLUGIN / folder)
        self.tool = fixture / "bin/harness-work"
        for name in ("harness-work", "harness-red"):
            shutil.copy2(PLUGIN / "bin" / name, fixture / "bin" / name)
        executable(str(fixture / "bin/harness-codex"), f"#!{sys.executable} -IS\n" + """
import json, os, sys, subprocess
from pathlib import Path
if os.environ.get('SWITCH_BRANCH'):
    subprocess.run(['git','-C',os.environ['SWITCH_BRANCH'],'switch','-qc','t/12-other'], check=True)
Path(os.environ['CHECKED']).write_text(json.dumps(sys.argv[1:]))
reply = Path(os.environ['REPLY']).read_text()
print(reply)
sys.exit(0 if json.loads(reply).get('ready') else 1)
""")
        fake = executable(str(Path(self.tmp) / "codex"), f"#!{sys.executable} -IS\n" + WRITER_FAKE)
        self.environment = self.env(HARNESS_CODEX=fake, CALLS=str(self.calls),
                                    REPLY=str(self.reply), CHECKED=str(self.receipt),
                                    MAIN=self.repo, CODEX_HOME=str(Path(self.home) / ".codex"),
                                    ENTRY=shlex.join(["python3", str((fixture / "hooks/codex_pretool.py").resolve())]))

    def invoke(self, *args):
        return subprocess.run([sys.executable, str(self.tool), "role", *args], cwd=self.repo,
                              env=self.environment, capture_output=True, text=True, timeout=60)

    def start(self, role, *extra):
        return self.invoke("start", role, "--ticket", "12", "--brief-file", self.brief, "--json", *extra)

    def run_role(self, role, *extra):
        start = self.start(role, *extra)
        self.assertEqual(start.returncode, 0, start.stderr)
        end = self.invoke("wait", json.loads(start.stdout)["id"], "--timeout", "10", "--json")
        self.assertEqual(end.returncode, 0, end.stdout + end.stderr)
        return json.loads(end.stdout), json.loads(self.calls.read_text().splitlines()[-1])

    def assert_no_launch(self):
        self.assertFalse(self.calls.exists())
        self.assertFalse(list((Path(self.cache_path()).parents[1] / "roles").glob("*.json")))

    def make_scratch(self):
        """The harness-red scratch of t/12-role: a detached worktree of its HEAD."""
        scratch = Path(self.cache_path()).parents[1] / "scratch/t-12-role"
        scratch.parent.mkdir(exist_ok=True)
        self.git(self.linked, "worktree", "add", "-q", "--detach", str(scratch), "HEAD")
        return scratch
