"""Command-line policy for Harness-launched Codex processes."""
from __future__ import annotations


import datetime as dt
import json
import os
import re
import subprocess

from harness_lib.cli import Problem
from harness_lib.settings import setting_from, settings_env
from harness_lib.text import parse_iso


def exec_prefix(executable="codex"):
    """Global CLI flags go before exec. Each caller supplies the permissions for its role. The root `-a` never reaches
    exec, and codex-cli 0.174.0 exec no longer defaults to never itself, so the policy also goes in as a session flag
    (research 2n)."""
    return [executable, "--no-daemon", "-a", "never", "exec", "-c", 'approval_policy="never"']


def codex_exe():
    return os.environ.get("HARNESS_CODEX") or "codex"


CREDENTIALS = {"OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY",
               "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "HARNESS_API_KEY_CMD",
               "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
               "OPENAI_BASE_URL", "OPENAI_API_BASE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
               "AWS_SESSION_TOKEN", "API_KEY", "TOKEN", "PASSWORD", "PASSWD", "PRIVATE_KEY", "CLIENT_SECRET"}

HOST_CONTROLS = {"HOME", "PATH", "SHELL", "BASH_ENV", "ENV", "ZDOTDIR", "CDPATH", "IFS",
            "TMPDIR", "TMP", "TEMP", "SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE",
            "RUST_LOG", "RUST_LOG_STYLE", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
HOST_CONTROLS.update({
    "HARNESS_ALLOW_MAIN", "HARNESS_API_KEY_CMD", "HARNESS_BACKUP", "HARNESS_BACKUP_CAP_MB",
    "HARNESS_CLAUDE", "HARNESS_CODEX", "HARNESS_CODEX_DATA", "HARNESS_DRIVER", "HARNESS_GH",
    "HARNESS_LAUNCHCTL", "HARNESS_MANUAL_PATHS", "HARNESS_READONLY_ALLOW", "HARNESS_ROLE",
    "HARNESS_SECRET_SCAN", "HARNESS_SENSITIVE_PATHS", "HARNESS_SESSION_PROJECT", "HARNESS_SOURCE_EXEMPT",
    "HARNESS_TEST_PATTERNS", "HARNESS_TICKET", "HARNESS_TOOLS", "HARNESS_GPT_OMIT_PRIVATE",
    "SHELLOPTS", "BASHOPTS", "PS4", "PROMPT_COMMAND", "SSH_AUTH_SOCK", "SSH_ASKPASS",
})
HOST_PREFIXES = ("DYLD_", "LD_", "PYTHON", "GIT_", "CODEX_", "OPENAI_", "ANTHROPIC_", "BASH_",
            "CLAUDE_", "XDG_", "NODE_", "PERL", "RUBY", "ZSH")


def credential_name(key):
    key = key.upper()
    return key in CREDENTIALS or key.endswith(("_API_KEY", "_TOKEN", "_PASSWORD", "_PASSWD",
                                               "_CLIENT_SECRET", "_PRIVATE_KEY", "_SECRET_ACCESS_KEY"))


def host_control(key):
    return key.upper() in HOST_CONTROLS or key.upper().startswith(HOST_PREFIXES)


def codex_env(base):
    return {k: v for k, v in base.items() if not credential_name(k)}


def role_settings_env(base, machine, worktree):
    """Overlay role settings in Claude's order while preserving host execution controls."""
    settings = settings_env(machine, ("settings.json",))
    settings.update(settings_env(worktree))
    env = dict(base)
    for key in settings:
        if key != "CLAUDE_VERIFY_CMD" and host_control(key):
            continue
        value = setting_from(key, settings)
        if value is not None and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) and "\0" not in value:
            env[key] = value
    return codex_env(env)


def check_shell_environment(config, env):
    policy = config["config"].get("shell_environment_policy") or {}
    # set is merged key by key even when the CLI requests an empty table.
    overrides = policy.get("set") or {}
    if (policy.get("inherit") != "all" or policy.get("ignore_default_excludes") is not True
            or policy.get("include_only") != ["*"] or policy.get("exclude") or policy.get("filters")
            or policy.get("experimental_use_profile") or not isinstance(overrides, dict)
            or any(credential_name(key) or host_control(key) or (key in env and env[key] != value)
                   for key, value in overrides.items())):
        raise Problem("effective Codex shell environment policy must preserve the scrubbed role environment")


def check_writer_sandbox(config):
    """The effective sandbox of a writer launch: workspace-write, network off, no extra writable roots."""
    effective = config["config"]
    mode = effective.get("sandbox_mode")
    if mode != "workspace-write":
        raise Problem(f"effective Codex writer sandbox must be workspace-write, not {mode or 'unset'}")
    table = effective.get("sandbox_workspace_write")
    if not isinstance(table, dict):
        raise Problem("cannot read the effective Codex workspace-write sandbox settings")
    if table.get("network_access") not in (None, False):
        raise Problem("effective Codex writer sandbox must keep network access off")
    if table.get("writable_roots"):
        raise Problem("effective Codex writer sandbox must not add writable roots")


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


# The writers' sandbox. config/read does not report `-s`, so the same settings go in as `-c` session flags, which it
# does report: what the writer check reads is what launches. Network off, no root beyond the worktree.
WORKSPACE_WRITE = ["-s", "workspace-write", "-c", 'sandbox_mode="workspace-write"',
                   "-c", "sandbox_workspace_write.network_access=false",
                   "-c", "sandbox_workspace_write.writable_roots=[]"]


def role_flags(model, effort, sandbox, cwd, extra=(), *, guard_probe=False):
    if sandbox == "full":
        access = ["--dangerously-bypass-approvals-and-sandbox"]
    elif sandbox == "workspace-write":
        access = WORKSPACE_WRITE
    elif sandbox == "read-only":
        access = ["-s", sandbox]
    else:
        raise Problem(f"unsupported Codex role sandbox: {sandbox}")
    guarded = sandbox != "read-only" or guard_probe
    extensions = ["--disable", "apps", "--disable", "plugins"] if guarded else EXTENSIONS_OFF
    args = ["-C", str(cwd), "-m", model, "-c", "model_reasoning_effort=" + json.dumps(effort),
            *access, "-c", 'web_search="disabled"', "-c", "agents.enabled=false", *CHATGPT, *extensions,
            "-c", 'shell_environment_policy.inherit="all"', "-c", "shell_environment_policy.exclude=[]",
            "-c", 'shell_environment_policy.include_only=["*"]', "-c", "shell_environment_policy.set={}",
            "-c", "shell_environment_policy.ignore_default_excludes=true"]
    if guarded:
        args.extend(["-c", 'project_doc_fallback_filenames=["CLAUDE.md"]'])
    for feature in ("multi_agent", "multi_agent_v2", "unified_exec", "unified_exec_tty"):
        args.extend(["--disable", feature])
    return args + list(extra)


def exec_argv(model, effort, sandbox, cwd, output, extra=()):
    prefix = [codex_exe(), "--no-daemon", "exec"] if sandbox == "full" else exec_prefix(codex_exe())
    return prefix + ["--json", *role_flags(model, effort, sandbox, cwd, extra), "--ignore-rules", "-o", str(output), "-"]


def check_role_shell(flags, cwd, env):
    """A full-access launch (the orchestrator, #567) has no sandbox behind its guard hooks: its shell must be one-shot,
    without write_stdin, which the hooks do not see."""
    probe = subprocess.run([codex_exe(), "--no-daemon", *flags, "debug", "prompt-input", "PROBE"],
                           cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    if probe.returncode:
        raise Problem("cannot verify Codex role tools: " + probe.stderr.strip())
    rows = json.loads(probe.stdout)
    tools = [tool for row in rows if row.get("type") == "additional_tools" for tool in row["tools"]]
    one_shot, interactive = False, False
    while tools:
        tool = tools.pop()
        kind, name = tool.get("type"), tool.get("name")
        if kind == "namespace":
            tools.extend(tool["tools"])
        elif name == "write_stdin":
            interactive = True
        elif name == "exec_command":
            properties = tool.get("parameters", {}).get("properties", {})
            one_shot |= "timeout_ms" in properties
            interactive |= "timeout_ms" not in properties
            interactive |= bool({"yield_time_ms", "tty", "session_id"}.intersection(properties))
        elif kind == "custom" and name == "exec":
            description = tool.get("description", "")
            interactive |= bool(re.search(r"\bwrite_stdin\s*\(", description))
            shell = re.search(r"declare const tools:\s*\{\s*exec_command\(args:\s*\{(.*?)\}\):"
                              r"\s*Promise<(.*?)>;\s*\};", description, re.S)
            if shell:
                one_shot |= bool(re.search(r"\btimeout_ms\??:", shell[1]))
                interactive |= bool(re.search(r"\b(?:yield_time_ms|tty|session_id)\??:", shell[0]))
    if not one_shot or interactive:
        raise Problem("a full-access Codex launch requires a one-shot shell without write_stdin; "
                      "set [features] unified_exec = false in managed requirements.toml "
                      "and use a model profile that supports one-shot shell commands")


def read_events(log):
    """Mixed stdout/stderr JSONL. Only provider error events can signal a usage limit. `completed`: the last turn
    event was turn.completed."""
    result = dict(thread_id=None, final=None, usage_limit=False, reset=None, error=None, completed=False)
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
            if kind in ("turn.completed", "turn.failed"):
                result["completed"] = kind == "turn.completed"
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


def usage_reset(text, ended):
    """Resolve the pinned CLI's local retry time in the timezone of its process."""
    precise = parse_iso(text)
    if precise is not None:
        return precise
    local = ended.astimezone()
    if text:
        normalized = re.sub(r"(\d)(?:st|nd|rd|th),", r"\1,", text)
        for fmt in ("%b %d, %Y %I:%M %p", "%I:%M %p", "%I %p"):
            try:
                when = dt.datetime.strptime(normalized, fmt)
            except ValueError:
                continue
            if fmt.startswith("%I"):
                when = dt.datetime.combine(local.date(), when.time())
            return when.astimezone(dt.timezone.utc)
    return ended + dt.timedelta(hours=5)
