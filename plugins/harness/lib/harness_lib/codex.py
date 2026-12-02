"""Command-line policy for Harness-launched Codex processes."""
from __future__ import annotations


import json
import os
import re
import subprocess

from harness_lib.cli import Problem


def exec_prefix(executable="codex"):
    """Global CLI flags go before exec. Each caller supplies the permissions for its role."""
    return [executable, "--no-daemon", "-a", "never", "exec"]


def codex_exe():
    return os.environ.get("HARNESS_CODEX") or "codex"


def codex_env(base):
    credentials = {"OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY",
                   "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "HARNESS_API_KEY_CMD",
                   "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                   "OPENAI_BASE_URL", "OPENAI_API_BASE"}
    return {k: v for k, v in base.items() if k not in credentials}


# These extensions can run host commands independently of the model's shell sandbox.
EXTENSIONS_OFF = ["--disable", "hooks", "--disable", "apps", "--disable", "plugins"]


# Select the built-in provider, its ChatGPT login and the pinned CLI's ChatGPT endpoints.
CHATGPT = ["-c", 'model_provider="openai"', "-c", 'forced_login_method="chatgpt"',
           "-c", 'openai_base_url="https://chatgpt.com/backend-api/codex"',
           "-c", 'chatgpt_base_url="https://chatgpt.com/backend-api/"']


def mcp_disables(cwd, env):
    """Discover the CLI's effective server names in the target checkout, before launching a turn."""
    probe = subprocess.run([codex_exe(), "--no-daemon", *EXTENSIONS_OFF, *CHATGPT, "mcp", "list", "--json"], cwd=cwd, env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    if probe.returncode:
        raise Problem("cannot list configured Codex MCP servers: " + probe.stderr.strip())
    servers = json.loads(probe.stdout)
    if not isinstance(servers, list):
        raise Problem("cannot read configured Codex MCP servers")
    args = []
    for server in servers:
        name = server["name"]
        if not re.fullmatch(r"[\w-]+", name):
            raise Problem(f"unsupported MCP server name: {name!r}")
        args.extend(["-c", f"mcp_servers.{name}.enabled=false"])
    return args


def exec_argv(model, effort, sandbox, cwd, output, extra=()):
    if sandbox != "read-only":
        raise Problem("only read-only Codex roles are supported")
    args = ["-C", str(cwd), "-m", model, "-c", "model_reasoning_effort=" + json.dumps(effort),
            "-s", sandbox, "-c", 'web_search="disabled"', "-c", "agents.enabled=false", *CHATGPT, *EXTENSIONS_OFF]
    for feature in ("multi_agent", "multi_agent_v2", "unified_exec", "unified_exec_tty"):
        args.extend(["--disable", feature])
    return exec_prefix(codex_exe()) + ["--json", *args, *extra, "--ignore-rules", "-o", str(output), "-"]


def read_events(log):
    """Mixed stdout/stderr JSONL. Only provider error events can signal a usage limit."""
    result = dict(thread_id=None, final=None, usage_limit=False, reset=None, error=None)
    with open(log, encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "thread.started":
                result["thread_id"] = event.get("thread_id")
            item = event.get("item")
            if kind == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
                result["final"] = item.get("text")
            detail = event if kind == "error" else event.get("error") if kind == "turn.failed" else None
            message = detail.get("message") if isinstance(detail, dict) else None
            if isinstance(message, str):
                if re.search(r"you['’]ve hit your .*usage limit|usage limit for", message, re.I):
                    result.update(usage_limit=True, error=message)
                    reset = re.search(r"try again (?:at|on|in) (.+?)[.!]?$", message, re.I)
                    result["reset"] = reset.group(1) if reset else None
                elif not result["usage_limit"]:
                    result["error"] = message
    return result
