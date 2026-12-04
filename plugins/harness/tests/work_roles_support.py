"""Shared subprocess fixtures for Codex role tests."""
import json
import os
from pathlib import Path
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
Path(args[args.index("-o")+1]).write_text("" if mode == "empty" else "review")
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
