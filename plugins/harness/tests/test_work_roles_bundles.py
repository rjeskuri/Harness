"""Bundle-backed Codex roles through the public start, wait and stop commands (#654), delivered through the verified
tool-free native launch (#699; docs/research/codex-driver.md 2r, docs/research/codex-bundle-probe.py `toolfree`).

The contract pinned for `harness-work role start reviewer|researcher --driver codex --bundle B --brief-file F ...`:
  - The launch is the 2r tuple and nothing else: `<codex> --no-daemon app-server --listen stdio:// --strict-config`
    followed by one `--disable` per feature of the probe's FEATURES_OFF and TOOLFREE_FEATURES_OFF, in an empty
    private cwd, with a private CODEX_HOME that holds only config.toml, catalog.json and the login (auth.json).
    config.toml carries the probe's tool-free keys and tables (TOOLFREE_TOP, TOOLFREE_TABLES), its base safety keys,
    the requested model and `model_catalog_json` naming the catalog.json beside it, written in the probe's TOML
    (table headers and `key = value` lines whose values are JSON literals). catalog.json is the executable's
    `debug models --bundled` entry of the requested model alone, with CATALOG_OVERRIDES applied, written as the
    probe's write_json writes it (json.dumps(value, indent=2) and a newline). No `codex exec`, no `-c` overrides and
    no filesystem permission profile.
  - JSON-RPC, in order: initialize (capabilities.experimentalApi), initialized, config/read (includeLayers),
    thread/start {cwd, ephemeral: true, baseInstructions} and exactly one turn/start {threadId, input,
    environments: []} whose input is one text item. baseInstructions holds the rendered role, the evidence-only
    instruction and the exact approved brief; the text input quotes manifest.json, evidence.json and each manifest
    source, one JSON line {"path", "text"} per file as claude_role.inline_evidence quotes them for Claude.
  - Verified launch: start refuses (exit 1, nothing on stdout, no app-server, no role record) unless the harness
    state record ~/.claude/harness/codex/toolfree.json, {"verified": [entry, ...]}, holds an entry whose
    executable_sha256 is the resolved executable's SHA-256, version its `--version` line, catalog_sha256 the
    generated catalog.json's SHA-256 and profile "chatgpt", the signed-in ChatGPT launch profile of the role path.
    In the run, an effective config/read configuration or layer outside the tuple ends it `unavailable` before
    thread/start, so no brief or evidence reaches Codex.
  - harness_lib.codex_toolfree.PROMPT_LIMIT bounds the UTF-8 bytes of baseInstructions plus the input text; over it,
    start refuses before any launch. That module's DISABLED_FEATURES, TOOLFREE_CONFIG and CATALOG_OVERRIDES are the
    probe's.
  - Kept from #654 and #657: the receipt, brief, head and stage binding; output.txt is the final agent message,
    output_sha256 its digest and runs/<ID>/manifest.json the bundle manifest's bytes; the private root, CODEX_HOME
    included, goes after a run, a timeout or `role stop`; provider failures are never an empty success; legacy
    (non-bundle) Codex roles are unchanged.
The fake Codex speaks the app-server's v2 JSON-RPC as the probe drives it and records each session's launch and every
message it receives in `calls`.
"""
from __future__ import annotations

import fcntl
import functools
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from work_roles_support import CREDS, FAKE, PLUGIN, RoleFixture
from work_support import RowsInProcess, executable, setUpModule, tearDownModule, wait_for

__all__ = ["setUpModule", "tearDownModule"]

SOURCE = "fixture_value = 'approved bundle source'\n"
EVIDENCE = "The board approved using the synthetic value."
UNSELECTED = "Instructions from the live checkout must stay local."
PROJECT_VALUE = "fixture application setting outside the bundle"
PROVIDER_ERROR = "Fixture provider lost access to the requested model."
USAGE_LIMIT = "You've hit your usage limit. Try again at 3 PM."
REVIEW = '[]\n\nVERDICT: reviewed.'
RESEARCH = 'Confirmed by source/example.py: fixture_value returns the approved bundle source.'

PROBE = PLUGIN.parents[1] / "docs" / "research" / "codex-bundle-probe.py"
RECORD = Path(".claude", "harness", "codex", "toolfree.json")   # under the caller's HOME
VERSION = "codex-cli 0.174.0"
PROFILE = "chatgpt"
THREAD = "550e8400-e29b-41d4-a716-446655440000"
METHODS = ["initialize", "initialized", "config/read", "thread/start", "turn/start"]
# The probe's `empty` fixture keys the tool-free tuple keeps (2q, 2r): no approvals, a read-only sandbox, no web
# search, analytics or agents, the file login and no update check.
BASE_CONFIG = {"approval_policy": "never", "sandbox_mode": "read-only", "web_search": "disabled",
               "cli_auth_credentials_store": "file", "check_for_update_on_startup": False,
               "analytics": {"enabled": False}, "agents": {"enabled": False}}
# Inputs that would bring context or tools other than the approved material.
FORBIDDEN_CONFIG = ("developer_instructions", "instructions", "model_instructions_file",
                    "experimental_instructions_file", "mcp_servers", "hooks", "notify", "projects", "profile",
                    "profiles", "model_providers")
# `codex debug models --bundled` of the fake executable: catalog entries as 0.174.0 lists them, trimmed.
BUNDLED = [dict(slug=slug, display_name=name, context_window=400000, default_reasoning_effort="medium",
                tool_mode="code_mode_only", apply_patch_tool_type="freeform", multi_agent_version="v2",
                experimental_supported_tools=["clock", "send_message_to_user_async", "request_user_input_async"],
                supports_search_tool=True, use_responses_lite=True)
           for slug, name in (("gpt-6.2-sol", "GPT-6.2 Sol"), ("gpt-6-astra", "GPT-6 Astra"),
                              ("gpt-6.3-astra", "GPT-6.3 Astra"), ("gpt-5.4-mini", "GPT-5.4 Mini"))]
MODELS = ("gpt-6.3-astra", "gpt-6-astra", "gpt-6.2-sol")

# The TOML the probe writes, shared by the fake (to answer config/read) and the assertions.
TOML_SUBSET = r'''
def parse_toml(text):
    """The TOML subset docs/research/codex-bundle-probe.py writes: `[dotted.table]` headers and `key = value` lines
    with bare or dotted keys, each value a JSON literal (a basic string, boolean, number or array). Anything else,
    or a key given twice, is ValueError."""
    data = {}
    table = data
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            if line.startswith("[[") or not line.endswith("]"):
                raise ValueError(f"unsupported TOML line: {raw!r}")
            table = data
            for part in line[1:-1].split("."):
                table = table.setdefault(part.strip(), {})
                if not isinstance(table, dict):
                    raise ValueError(f"table over a value: {raw!r}")
            continue
        key, sep, value = line.partition("=")
        parts = [part.strip() for part in key.split(".")]
        if not sep or not all(parts):
            raise ValueError(f"unsupported TOML line: {raw!r}")
        target = table
        for part in parts[:-1]:
            target = target.setdefault(part, {})
            if not isinstance(target, dict):
                raise ValueError(f"key over a value: {raw!r}")
        if parts[-1] in target:
            raise ValueError(f"duplicate key: {raw!r}")
        target[parts[-1]] = json.loads(value.strip())
    return data
'''
_toml = {"json": json}
exec(TOML_SUBSET, _toml)
parse_toml = _toml["parse_toml"]

# Fixture controls live beside the fake binary (provider.json), so they need not reach any provider's environment.
CODEX = "import json\nBUNDLED = json.loads(" + repr(json.dumps(BUNDLED)) + ")\n" + TOML_SUBSET + r'''
import json, os, shlex, signal, subprocess, sys
from pathlib import Path

root = Path(__file__).resolve().parent
fixture = json.loads((root / "provider.json").read_text())
args = sys.argv[1:]
THREAD = "550e8400-e29b-41d4-a716-446655440000"
TURN = "turn-fixture-0001"
if args == ["--version"]:
    print(fixture.get("version") or "codex-cli 0.174.0")
    sys.exit(0)
if "login" in args and "status" in args:
    print("Logged in using ChatGPT")
    sys.exit(0)
if "debug" in args and "models" in args:
    # `codex debug models --bundled`: the catalog compiled into this executable.
    print(json.dumps({"models": fixture.get("bundled") or BUNDLED}))
    sys.exit(0)
if "app-server" in args and "--strict-config" in args:
    # The tool-free bundle session (#699): record the launch and every message received, then answer as 0.174.0's
    # app-server v2 does.
    session = os.urandom(8).hex()

    def record(event, **fields):
        with (root / "calls").open("a") as out:
            print(json.dumps(dict(session=session, event=event, **fields)), file=out, flush=True)

    def tree(folder):
        """What a provider could read there: each entry's kind and, for a small regular file, its text."""
        found = {}
        if folder is None or not folder.is_dir():
            return found
        for path in sorted(folder.rglob("*"))[:300]:
            name = path.relative_to(folder).as_posix()
            if path.is_symlink():
                found[name] = {"kind": "symlink", "target": os.readlink(path)}
            elif path.is_dir():
                found[name] = {"kind": "dir"}
            else:
                data = path.read_bytes()
                found[name] = {"kind": "file", "text": data.decode("utf-8", "replace") if len(data) < 1 << 20 else None}
        return found

    def send(message):
        print(json.dumps(message), flush=True)

    def merge(base, top):
        out = dict(base)
        for key, value in top.items():
            out[key] = merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
        return out

    home = Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else None
    private_home = Path(os.environ["HOME"]) if os.environ.get("HOME") else None
    record("launch", args=args, executable=sys.argv[0], cwd=os.getcwd(), env=dict(os.environ), codex_home=tree(home),
           home=tree(private_home) if private_home != home else {}, cwd_files=tree(Path.cwd()))
    config_file = home / "config.toml" if home else None
    try:
        user = parse_toml(config_file.read_text()) if config_file and config_file.is_file() else {}
    except ValueError as error:
        record("config_error", error=str(error))
        sys.exit(f"fixture: config.toml is outside the probe's TOML subset: {error}")
    disabled = [value for flag, value in zip(args, args[1:]) if flag == "--disable"]
    # Lowest precedence first: an empty system file, the private user config, the --disable session flags, and a
    # managed layer when the fixture forces one.
    layers = [{"name": {"type": "system", "file": "/etc/codex/config.toml"}, "version": "system", "config": {}},
              {"name": {"type": "user", "file": str(config_file)}, "version": "user", "config": user},
              {"name": {"type": "sessionFlags"}, "version": "flags", "config": {"features": dict.fromkeys(disabled, False)}}]
    override = fixture.get("config_override")
    if override == "developer-instructions":
        layers[0]["config"] = {"developer_instructions": "Managed fixture instructions."}
    elif override:
        managed = {"environment-context": {"include_environment_context": True},
                   "feature-enabled": {"features": {"shell_tool": True}},
                   "catalog": {"model_catalog_json": "/etc/codex/catalog.json"}}[override]
        layers.append({"name": {"type": "legacyManagedConfigTomlFromMdm"}, "version": "managed", "config": managed})
    effective = {}
    for layer in layers:
        effective = merge(effective, layer["config"])
    ids = {"threadId": THREAD, "turnId": TURN}

    def run_turn():
        mode = fixture["mode"]
        if mode == "hang":
            child = subprocess.Popen([sys.executable, "-c",
                "import fcntl, signal, sys; f=open(sys.argv[1], 'w'); fcntl.flock(f, fcntl.LOCK_EX); "
                "signal.alarm(15); print('ready', flush=True); signal.pause()", str(root / "child.lease")],
                stdout=subprocess.PIPE)
            with child.stdout:
                assert child.stdout.readline() == b"ready\n"
            record("hanging")
            signal.alarm(15)
            signal.pause()
        send({"method": "turn/started", "params": {"threadId": THREAD, "turn": {
            "id": TURN, "items": [], "status": "inProgress", "error": None}}})
        if mode in ("unavailable", "failed-turn", "usage-limit"):
            error = {"message": fixture["reply"], "additionalDetails": None,
                     "codexErrorInfo": "usageLimitExceeded" if mode == "usage-limit" else None}
            send({"method": "error", "params": dict(ids, error=error, willRetry=False)})
            if mode == "unavailable":
                sys.exit(1)
            send({"method": "turn/completed", "params": {"threadId": THREAD, "turn": {
                "id": TURN, "items": [], "status": "failed", "error": error}}})
            return
        send({"method": "item/completed", "params": dict(ids, item={
            "type": "agentMessage", "id": "item_0", "text": fixture["reply"]})})
        usage = {"totalTokens": 10, "inputTokens": 7, "cachedInputTokens": 0, "outputTokens": 3,
                 "reasoningOutputTokens": 0}
        send({"method": "thread/tokenUsage/updated", "params": dict(ids, tokenUsage={
            "total": usage, "last": usage, "modelContextWindow": 400000})})
        send({"method": "turn/completed", "params": {"threadId": THREAD, "turn": {
            "id": TURN, "items": [], "status": "completed", "error": None}}})

    for line in sys.stdin:
        message = json.loads(line)
        record("rpc", message=message)
        method, ident = message.get("method"), message.get("id")
        if ident is None:
            continue
        params = message.get("params") or {}
        if method == "initialize":
            result = {"userAgent": "codex_cli_rs/0.174.0"}
        elif method == "config/read":
            result = {"config": effective, "origins": {}, "layers": list(reversed(layers))}
        elif method == "thread/start":
            cwd = params.get("cwd")
            record("thread_cwd", files=tree(Path(cwd)) if isinstance(cwd, str) else None)
            model = fixture.get("observed_model") or effective.get("model")
            thread = {"id": THREAD, "preview": "", "ephemeral": params.get("ephemeral") is True,
                      "modelProvider": "openai", "createdAt": 1765000000, "updatedAt": 1765000000, "cwd": cwd,
                      "turns": []}
            result = {"thread": thread, "model": model, "modelProvider": "openai", "cwd": cwd,
                      "approvalPolicy": "never", "sandbox": {"type": "readOnly"}, "reasoningEffort": None}
        elif method == "turn/start":
            send({"id": ident, "result": {"turn": {"id": TURN, "items": [], "status": "inProgress", "error": None}}})
            run_turn()
            continue
        else:
            send({"id": ident, "error": {"code": -32601, "message": f"fixture: unexpected method {method}"}})
            continue
        send({"id": ident, "result": result})
    sys.exit(0)
settings = dict(value.split("=", 1) for flag, value in zip(args, args[1:])
                if flag in ("-c", "--config") and "=" in value)
profile_name = settings.get("default_permissions", "").strip("\"'")
filesystem_key = f"permissions.{profile_name}.filesystem"
filesystem = {}
for key, raw in settings.items():
    if key == filesystem_key:
        # These overrides use a TOML inline table of quoted paths and access modes.
        lexer = shlex.shlex(raw, posix=True)
        lexer.whitespace += "{},="
        lexer.whitespace_split = True
        fields = list(lexer)
        filesystem.update(zip(fields[::2], fields[1::2]))
    elif key.startswith(filesystem_key + "."):
        path = shlex.split(key[len(filesystem_key) + 1:])[0]
        filesystem[path] = shlex.split(raw)[0]
if "app-server" in args:
    # The legacy configuration probe (codex_config.read_config) of checkout roles.
    for line in sys.stdin:
        req = json.loads(line)
        if req["method"] == "initialized":
            continue
        if req["method"] == "config/read":
            config = {"model_provider": "openai", "shell_environment_policy": {
                "inherit": "all", "include_only": ["*"], "exclude": [], "ignore_default_excludes": True}}
            for key, raw in settings.items():
                if key.startswith("shell_environment_policy."):
                    config["shell_environment_policy"][key.split(".", 1)[1]] = json.loads(raw)
            if profile_name:
                # Codex 0.174.0 serializes these unset options as null in config/read.
                effective_filesystem = dict(filesystem, glob_scan_max_depth=None)
                network = dict.fromkeys((
                    "allow_local_binding", "allow_upstream_proxy", "dangerously_allow_all_unix_sockets",
                    "dangerously_allow_non_loopback_proxy", "domains", "enable_socks5", "enable_socks5_udp",
                    "mitm", "mode", "proxy_url", "socks_url", "transparent_tcp", "unix_sockets",
                ))
                network["enabled"] = json.loads(settings.get(f"permissions.{profile_name}.network.enabled", "null"))
                profile = {"filesystem": effective_filesystem, "network": network}
                config.update(default_permissions=profile_name, permissions={profile_name: profile},
                              sandbox_mode=None, approval_policy="never", model=None, mcp_servers={})
            if fixture.get("observed_model") is not None:
                config["model"] = fixture["observed_model"]
            result = {"config": config, "layers": [], "origins": {}}
        else:
            result = {"data": []}
        print(json.dumps({"id": req["id"], "result": result}), flush=True)
    sys.exit(0)
if "exec" in args:
    # Checkout consultations (harness-gpt architect and check) still run `codex exec` over a snapshot in their cwd.
    prompt = sys.stdin.read()
    cwd = Path.cwd()
    for flag in ("-C", "--cd"):
        if flag in args:
            cwd = (cwd / args[args.index(flag) + 1]).resolve()
    files = {}
    if cwd.is_relative_to(root):
        files = {p.relative_to(cwd).as_posix(): p.read_bytes().decode("utf-8", "replace")
                 for p in cwd.rglob("*") if p.is_file() and not p.is_symlink() and p.stat().st_size < 65536}
    if fixture["mode"] == "hang":
        child = subprocess.Popen([sys.executable, "-c",
            "import fcntl, signal, sys; f=open(sys.argv[1], 'w'); fcntl.flock(f, fcntl.LOCK_EX); "
            "signal.alarm(15); print('ready', flush=True); signal.pause()", str(root / "child.lease")],
            stdout=subprocess.PIPE)
        with child.stdout:
            assert child.stdout.readline() == b"ready\n"
    with (root / "calls").open("a") as f:
        print(json.dumps({"args": args, "prompt": prompt, "cwd": str(cwd), "env": dict(os.environ),
                          "files": files, "filesystem": filesystem}), file=f)
    if fixture["mode"] == "hang":
        signal.alarm(15)
        signal.pause()
    for flag in ("-o", "--output-last-message"):
        if flag in args:
            (cwd / args[args.index(flag) + 1]).write_text(fixture["reply"])
    print(json.dumps({"type": "thread.started", "thread_id": "550e8400-e29b-41d4-a716-446655440000"}))
    print(json.dumps({"type": "turn.started"}))
    if fixture["mode"] in ("unavailable", "failed-turn"):
        print(json.dumps({"type": "turn.failed", "error": {"message": fixture["reply"]}}))
        sys.exit(1 if fixture["mode"] == "unavailable" else 0)
    print(json.dumps({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message",
                                                        "text": fixture["reply"]}}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}}))
    sys.exit(0)
os.environ["CALLS"] = str(root / "calls")
''' + FAKE


def digest(data):
    return hashlib.sha256(data).hexdigest()


@functools.lru_cache(maxsize=None)
def probe():
    """docs/research/codex-bundle-probe.py, the verified 2r tuple's source."""
    spec = importlib.util.spec_from_file_location("codex_bundle_probe", PROBE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def toolfree_library():
    """harness_lib.codex_toolfree, the library home of the tuple's constants and the prompt ceiling (#699)."""
    with patch.object(sys, "path", [str(PLUGIN / "lib"), *sys.path]):
        return importlib.import_module("harness_lib.codex_toolfree")


def catalog_bytes(model, bundled=None):
    """catalog.json as the probe generates it: the bundled entry of `model` alone with CATALOG_OVERRIDES, written by
    its write_json."""
    (entry,) = [row for row in (bundled or BUNDLED) if row["slug"] == model]
    return (json.dumps({"models": [dict(entry, **probe().CATALOG_OVERRIDES)]}, indent=2) + "\n").encode("utf-8")


def toolfree_record(executable_path, models=MODELS, **changes):
    """The verified-launch record for `executable_path`: one entry per model, as a live `toolfree` capture that
    classify passed verifies it; `changes` replace fields of every entry."""
    sha = digest(Path(executable_path).resolve().read_bytes())
    return {"verified": [dict({"executable_sha256": sha, "version": VERSION, "catalog_sha256": digest(catalog_bytes(m)),
                               "profile": PROFILE}, **changes) for m in models]}


def write_toolfree_record(home, record):
    path = Path(home) / RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(record if isinstance(record, str) else json.dumps(record))


def sign_in(home):
    """The caller's signed-in ChatGPT login, synthetic, where Codex keeps it (~/.codex/auth.json)."""
    login = Path(home) / ".codex" / "auth.json"
    login.parent.mkdir(parents=True, exist_ok=True)
    login.write_text(json.dumps({"auth_mode": "chatgpt", "fixture": "synthetic signed-in login"}))


def sessions_of(calls):
    """Each tool-free app-server the fake ran, oldest first: {launch, messages, thread_cwd, hanging, config_error}."""
    found = {}
    if not Path(calls).is_file():
        return []
    for line in Path(calls).read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue                    # a line still being written
        if not isinstance(row, dict) or "session" not in row:
            continue
        session = found.setdefault(row["session"], {"launch": None, "messages": [], "thread_cwd": None,
                                                     "hanging": False, "config_error": None})
        if row["event"] == "launch":
            session["launch"] = row
        elif row["event"] == "rpc":
            session["messages"].append(row["message"])
        elif row["event"] == "thread_cwd":
            session["thread_cwd"] = row["files"]
        elif row["event"] == "hanging":
            session["hanging"] = True
        elif row["event"] == "config_error":
            session["config_error"] = row["error"]
    return list(found.values())


def requests(session, method):
    return [message.get("params") for message in session["messages"] if message.get("method") == method]


def prompted(session):
    """Whether the session received a thread or a turn: the only messages that may carry the brief or evidence."""
    return bool(requests(session, "thread/start") or requests(session, "turn/start"))


def toolfree_delivery(session):
    """(baseInstructions, the one turn input's text, {path: text} of the bundle files quoted in it)."""
    (start,) = requests(session, "thread/start")
    (turn,) = requests(session, "turn/start")
    (item,) = turn["input"]
    text = item["text"]
    files = {}
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and set(row) == {"path", "text"}:
            files[row["path"]] = row["text"]
    return start["baseInstructions"], text, files


def role_line(role):
    """The first line of agents/<role>.md's body, which the rendered role carries."""
    text = (PLUGIN / "agents" / f"{role}.md").read_text(encoding="utf-8")
    body = text.split("---", 2)[2] if text.startswith("---") else text
    return next(line for line in body.splitlines() if line.strip())


class BundleRoles(RowsInProcess, RoleFixture):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp).resolve()
        self.tool_tmp = self.root / "tool-tmp"
        self.tool_tmp.mkdir()
        inherited = ("HOME", "PATH", "PYTHONPYCACHEPREFIX", "GIT_CONFIG_NOSYSTEM", "HARNESS_CODEX", "HARNESS_GH",
                     "FAKEGH_SCENARIO", "FAKEGH_LOG")
        self.environment = {k: self.environment[k] for k in inherited}
        self.environment.update(TMPDIR=str(self.tool_tmp), GIT_CONFIG_GLOBAL=os.devnull,
                                FIXTURE_API_TOKEN="placeholder", **dict.fromkeys(CREDS, "placeholder"),
                                GOOGLE_APPLICATION_CREDENTIALS="/example/synthetic-credential.json")
        executable(self.fake, f"#!{sys.executable} -IS\n" + CODEX)
        root = Path(self.linked)
        self.main_head = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.linked, "checkout", "-qb", "t/12-role")
        (root / "example.py").write_text("# Previous review\n")
        self.git(self.linked, "add", "example.py")
        self.git(self.linked, "commit", "-qm", "Previous review")
        self.base = self.git(self.linked, "rev-parse", "HEAD")
        (root / "example.py").write_text(SOURCE)
        (root / "AGENTS.md").write_text(UNSELECTED)
        (root / ".claude").mkdir()
        (root / ".claude/settings.json").write_text(json.dumps({"env": {"FIXTURE_PROJECT_VALUE": PROJECT_VALUE}}))
        self.git(self.linked, "add", "-A")
        self.git(self.linked, "commit", "-qm", "Reviewed source")
        self.head = self.git(self.linked, "rev-parse", "HEAD")
        self.catalog = self.root / "sources.json"
        self.provider()
        sign_in(self.home)
        self.verify_launch()

    # ----------------------------------------------------------- fixtures
    def provider(self, mode="ok", reply=REVIEW, observed="gpt-6-astra-2026-11-28", *, version=None, bundled=None,
                 config_override=None):
        (self.root / "provider.json").write_text(json.dumps({
            "mode": mode, "reply": reply, "observed_model": observed, "profile_override": None, "version": version,
            "bundled": bundled, "config_override": config_override}))

    def verify_launch(self, record=None):
        """The harness state record of verified tool-free launches; by default one that verifies the fake."""
        write_toolfree_record(self.home, toolfree_record(self.fake) if record is None else record)

    def work(self, *args, env=None, cwd=None):
        # In-process table rows need the same private TMPDIR as a fresh subprocess.
        with patch.object(tempfile, "tempdir", str(self.tool_tmp)):
            return super().work(*args, env=env, cwd=cwd)

    def bundle(self, *, review=True, stage="fix", paths=("example.py",)):
        if review:
            base = self.base if stage == "fix" else self.main_head
            brief = json.dumps({"review": {"base": base, "head": self.head}, "ticket": 12,
                                "question": "Does the fix retain the approved value?"}) + "\n"
        else:
            brief = "What value does the pinned source return?\n"
        Path(self.brief).write_text(brief)
        self.catalog.write_text(json.dumps({"paths": list(paths), "evidence": [
            {"kind": "board", "source": "https://github.com/example/role-fixture/issues/12",
             "captured_at": "2026-01-20T09:15:00+00:00", "text": EVIDENCE}]}))
        p = subprocess.run([sys.executable, str(PLUGIN / "bin/harness-gpt"), "discover", "--repo", self.linked,
                            "--head", self.head, "--brief-stdin", "--sources-file", str(self.catalog), "--json"],
                           input=brief, env=self.environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return Path(json.loads(p.stdout)["bundle"])

    def launch(self, bundle, *, role="reviewer", head=None, stage="fix", model="gpt-6-astra", extra=(), refuse=False):
        # A successful start owns a detached process. Keep it outside the test runner as in dispatch tests.
        binding = ("--ticket", "12", "--stage", stage, "--head", head or self.head) if role == "reviewer" else ()
        args = ("role", "start", role, "--driver", "codex", "--bundle", str(bundle), "--brief-file", self.brief,
                "--model", model, *binding, *extra, "--json")
        if refuse:
            return self.work(*args, env=self.environment)
        return RoleFixture.work(self, *args, env=self.environment)

    def started(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def sessions(self):
        return sessions_of(self.calls)

    def received(self):
        """The last tool-free session, which must have launched."""
        sessions = self.sessions()
        self.assertTrue(sessions, "Codex never ran the tool-free app-server launch")
        self.assertIsNotNone(sessions[-1]["launch"])
        return sessions[-1]

    def bundle_files(self, bundle):
        return {p.relative_to(bundle).as_posix(): p.read_bytes() for p in bundle.rglob("*") if p.is_file()}

    def private_dirs(self, session):
        launch = session["launch"]
        return [Path(launch["cwd"]), Path(launch["env"]["CODEX_HOME"]), Path(launch["env"]["HOME"])]

    def assert_refused(self, result, why):
        role_records = Path(self.cache_path()).parents[1] / "roles"
        self.assertEqual((result.returncode, result.stdout), (1, ""), f"{why}: {result.stdout}{result.stderr}")
        self.assertEqual(self.sessions(), [], f"{why}: Codex was launched after start should have refused")
        self.assertFalse(self.calls.exists(), f"{why}: Codex received a prompt after start should have refused")
        self.assertFalse(list(role_records.glob("*.json")), f"{why}: a refused start left a role run")

    def assert_cleaned(self, bundle, session, before):
        self.assertEqual(self.bundle_files(bundle), before)
        self.assertTrue(bundle.is_dir())
        for folder in self.private_dirs(session):
            self.assertFalse(folder.exists(), f"the run's private {folder.name} remains")

    def assert_toolfree_launch(self, session, model):
        """The 2r tuple: argv, the private environment, CODEX_HOME's files and the empty cwd."""
        launch = session["launch"]
        args = launch["args"]
        self.assertEqual(Path(launch["executable"]).resolve(), Path(self.fake).resolve())
        self.assertEqual(args[:5], ["--no-daemon", "app-server", "--listen", "stdio://", "--strict-config"], args)
        flags = args[5:]
        self.assertEqual(flags[0::2], ["--disable"] * len(flags[1::2]), args)
        self.assertEqual(sorted(flags[1::2]), sorted(set(probe().FEATURES_OFF + probe().TOOLFREE_FEATURES_OFF)), args)

        env = launch["env"]
        self.assertFalse(set(CREDS + ("FIXTURE_API_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS", "FIXTURE_PROJECT_VALUE"))
                         & env.keys())
        self.assertFalse({str(PLUGIN / "bin"), str(PLUGIN / "shim")} & set(env.get("PATH", "").split(os.pathsep)))
        self.assertTrue(env.get("CODEX_HOME") and env.get("HOME"), "Codex needs a private CODEX_HOME and HOME")
        for folder in self.private_dirs(session):
            for tree in (self.repo, self.linked, self.home):
                self.assertFalse(folder.resolve().is_relative_to(Path(tree).resolve()), f"{folder} is not private")
        self.assertNotEqual(Path(env["CODEX_HOME"]).resolve(), Path(launch["cwd"]).resolve())

        # An empty cwd for the process and the thread: no evidence on disk for the provider.
        self.assertEqual(launch["cwd_files"], {})
        self.assertEqual(session["thread_cwd"], {})
        self.assertIsNone(session["config_error"])
        home = launch["codex_home"]
        self.assertLessEqual({"config.toml", "catalog.json"}, set(home), home.keys())
        self.assertLessEqual(set(home), {"config.toml", "catalog.json", "auth.json"}, home.keys())
        self.assertEqual(home["catalog.json"]["text"].encode("utf-8"), catalog_bytes(model))
        config = parse_toml(home["config.toml"]["text"])
        expected = dict(BASE_CONFIG, **parse_toml(probe().TOOLFREE_TOP + probe().TOOLFREE_TABLES))
        for key, value in expected.items():
            if isinstance(value, dict):
                self.assertEqual({k: config.get(key, {}).get(k) for k in value}, value, key)
            else:
                self.assertEqual(config.get(key), value, key)
        self.assertEqual(config.get("model"), model)
        self.assertEqual(Path(config.get("model_catalog_json", "")).resolve(),
                         (Path(env["CODEX_HOME"]) / "catalog.json").resolve())
        self.assertIn(config.get("model_provider", "openai"), ("openai",))
        self.assertFalse(set(FORBIDDEN_CONFIG) & set(config), config)
        # A HOME apart from CODEX_HOME holds nothing of its own: no skills, instructions or other host material.
        private_home, inside = Path(env["HOME"]).resolve(), Path(env["CODEX_HOME"]).resolve()
        for name, entry in launch["home"].items():
            if entry["kind"] != "dir":
                self.assertTrue((private_home / name).is_relative_to(inside), f"HOME/{name} is outside CODEX_HOME")
        disk = json.dumps([home, launch["home"], launch["cwd_files"], session["thread_cwd"]])
        for text in (SOURCE.strip(), EVIDENCE, UNSELECTED):
            self.assertNotIn(text, disk, "bundle or checkout material was left on disk for the provider")

    def assert_delivery(self, session, role, bundle_files):
        """Exactly the RPCs of the tuple, the approved brief in baseInstructions and the bounded evidence as the one
        text input: nothing else reaches Codex."""
        self.assertEqual([message.get("method") for message in session["messages"]], METHODS)
        (initialize,) = requests(session, "initialize")
        self.assertIs(initialize["capabilities"]["experimentalApi"], True)
        (read,) = requests(session, "config/read")
        self.assertIs(read.get("includeLayers"), True)
        (start,) = requests(session, "thread/start")
        self.assertEqual(set(start), {"cwd", "ephemeral", "baseInstructions"})
        self.assertIs(start["ephemeral"], True)
        (turn,) = requests(session, "turn/start")
        self.assertEqual(set(turn) - {"effort", "model"}, {"threadId", "input", "environments"})
        self.assertEqual((turn["threadId"], turn["environments"]), (THREAD, []))
        self.assertEqual([item.get("type") for item in turn["input"]], ["text"])

        base, _, files = toolfree_delivery(session)
        brief = Path(self.brief).read_text()
        self.assertIn(brief, base, "baseInstructions lacks the exact approved brief")
        self.assertIn(role_line(role), base, "baseInstructions lacks the rendered role")
        for material in (SOURCE.strip(), EVIDENCE):
            self.assertNotIn(material, base, "evidence belongs in the turn input, not baseInstructions")
        manifest = json.loads(bundle_files["manifest.json"])
        quoted = ["manifest.json", "evidence.json"] + ["source/" + row["path"] for row in manifest["files"]]
        self.assertEqual(files, {name: bundle_files[name].decode("utf-8") for name in quoted})
        received = json.dumps(session["messages"])
        for text_outside in (UNSELECTED, PROJECT_VALUE, self.repo, self.linked):
            self.assertNotIn(text_outside, received, "material outside the bundle reached Codex")

    # ----------------------------------------------------------- tests
    def test_codex_role_delivers_only_brief_and_bounded_evidence(self):
        for role, requested, observed, reply in (
            ("reviewer", "gpt-6-astra", "gpt-6-astra-2026-11-28", REVIEW),
            ("researcher", "gpt-6.2-sol", None, RESEARCH + "\nI am model fixture-self-report."),
        ):
            with self.subTest(role=role):
                bundle = self.bundle(review=role == "reviewer")
                before = self.bundle_files(bundle)
                self.provider(reply=reply, observed=observed)
                run = self.started(self.launch(bundle, role=role, model=requested))
                record = self.wait(run)
                session = self.received()
                self.assertEqual((record["id"], record["role"], record["driver"], record["outcome"]),
                                 (run["id"], role, "codex", "ok"))
                self.assertEqual((run["model"], record["model"], record.get("observed_model")),
                                 (requested, requested, observed or requested))
                self.assertEqual(record["head"], self.head)
                if role == "reviewer":
                    self.assertEqual((record["ticket"], record["base"], record["stage"]), (12, self.base, "fix"))
                else:
                    self.assertIsNone(record["ticket"])
                binding = {key: record[key] for key in ("head", "brief_sha256", "evidence_sha256", "manifest_sha256")}
                self.assertEqual(record["manifest_sha256"], digest(before["manifest.json"]))
                self.assertEqual(record["evidence_sha256"], digest(before["evidence.json"]))
                self.assertEqual(record["brief_sha256"], digest(Path(self.brief).read_bytes()))
                self.assertEqual(record["receipt_sha256"],
                                 digest(json.dumps(binding, separators=(",", ":")).encode("utf-8")))
                self.assertEqual(Path(record["output"]).read_text().strip(), reply.strip())
                if role == "reviewer":       # #657: what harness-pr findings --review-run validates
                    self.assertEqual(record.get("output_sha256"), digest(Path(record["output"]).read_bytes()))
                    manifest = Path(record["output"]).with_name("manifest.json")
                    self.assertEqual(manifest.read_bytes() if manifest.is_file() else None, before["manifest.json"])
                self.assertEqual(len(self.sessions()), 1, "one run, one Codex launch")
                self.assert_toolfree_launch(session, requested)
                self.assert_delivery(session, role, before)
                self.assert_cleaned(bundle, session, before)
                self.calls.unlink()

    def test_unverified_launch_starts_nothing(self):
        bundle = self.bundle(review=False)
        original = Path(self.fake).read_bytes()
        changed = [dict(row, context_window=200000) for row in BUNDLED]
        rows = (
            ("no verified-launch record", lambda: (self.home_record().unlink(), None), None),
            ("an unreadable record", lambda: self.verify_launch("{not json"), None),
            ("a record for another executable", lambda: Path(self.fake).write_bytes(original + b"\n# rebuilt\n"),
             lambda: Path(self.fake).write_bytes(original)),
            ("another version", lambda: self.provider(reply=RESEARCH, version="codex-cli 0.175.0"), None),
            ("another bundled catalog", lambda: self.provider(reply=RESEARCH, bundled=changed), None),
            ("another launch profile", lambda: self.verify_launch(toolfree_record(self.fake, profile="harness_recording")),
             None),
            ("a verified catalog of another model only",
             lambda: self.verify_launch(toolfree_record(self.fake, models=("gpt-6-astra",))), None),
        )
        for why, change, undo in rows:
            with self.subTest(why):
                self.verify_launch()
                self.provider(reply=RESEARCH, observed=None)
                change()
                try:
                    # A start that wrongly proceeds owns a detached run: a process of its own, never in this one.
                    result = self.launch(bundle, role="researcher", model="gpt-6.2-sol")
                finally:
                    if undo:
                        undo()
                self.assert_refused(result, why)
        # The same command starts once the record verifies this executable, version, catalog and profile.
        self.verify_launch()
        self.provider(reply=RESEARCH, observed=None)
        record = self.wait(self.started(self.launch(bundle, role="researcher", model="gpt-6.2-sol")))
        self.assertEqual(record["outcome"], "ok")
        self.assertTrue(prompted(self.received()))

    def home_record(self):
        return Path(self.home) / RECORD

    def test_effective_config_outside_tuple_sends_no_prompt(self):
        bundle = self.bundle(review=False)
        before = self.bundle_files(bundle)
        brief = Path(self.brief).read_text().strip()
        for override in ("developer-instructions", "environment-context", "feature-enabled", "catalog"):
            with self.subTest(config_override=override):
                self.calls.unlink(missing_ok=True)
                self.provider(reply=RESEARCH, observed=None, config_override=override)
                run = self.started(self.launch(bundle, role="researcher", model="gpt-6.2-sol"))
                result = self.work("role", "wait", run["id"], "--json", "--timeout", "5", env=self.environment)
                record = json.loads(result.stdout)
                self.assertEqual((result.returncode, record["outcome"]), (1, "unavailable"), result.stderr)
                session = self.received()
                self.assertTrue(requests(session, "config/read"), "the run never read the effective configuration")
                self.assertFalse(prompted(session), "Codex got a thread or turn under an unverified configuration")
                received = json.dumps(session["messages"])
                for material in (brief, SOURCE.strip(), EVIDENCE):
                    self.assertNotIn(material, received)
                self.assert_cleaned(bundle, session, before)

    def test_prompt_over_ceiling_starts_nothing(self):
        limit = toolfree_library().PROMPT_LIMIT
        self.assertIsInstance(limit, int)
        self.assertTrue(0 < limit < 128 * 1024 * 1024, "a ceiling above a bundle's own bound (TREE_LIMIT) bounds nothing")
        # Three quarters of the ceiling in sources fits with the role, the brief and the quoting; one byte over the
        # ceiling in sources alone cannot. The refusal runs first: the finished "under" run keeps its role record,
        # and assert_refused demands an empty roles folder.
        for label, total in (("over", limit + 1), ("under", limit * 3 // 4)):
            with self.subTest(label):
                self.calls.unlink(missing_ok=True)
                paths = self.commit_sources(label, total)
                bundle = self.bundle(review=False, paths=paths)
                self.provider(reply=RESEARCH, observed=None)
                result = self.launch(bundle, role="researcher", model="gpt-6.2-sol")
                if label == "over":
                    self.assert_refused(result, "a prompt over the ceiling")
                    continue
                self.assertEqual(self.wait(self.started(result), 0, 30)["outcome"], "ok")
                base, text, files = toolfree_delivery(self.received())
                self.assertLessEqual(len(base.encode("utf-8")) + len(text.encode("utf-8")), limit)
                self.assertEqual({name for name in files if name.startswith("source/")},
                                 {"source/" + path for path in paths})

    def commit_sources(self, label, total):
        """Committed ASCII sources of `total` bytes in all, each well under the bundle's per-file bound; their paths."""
        line = "filler = 'prompt ceiling fixture'  # " + "pad " * 15 + "\n"
        chunk, paths = 1024 * 1024, []
        for index in range(-(-total // chunk)):
            size = min(chunk, total - index * chunk)
            path = f"ceiling/{label}_{index}.py"
            target = Path(self.linked) / path
            target.parent.mkdir(exist_ok=True)
            target.write_text((line * (size // len(line) + 1))[:size])
            paths.append(path)
        self.git(self.linked, "add", "ceiling")
        self.git(self.linked, "commit", "-qm", f"Ceiling sources ({label})")
        self.head = self.git(self.linked, "rev-parse", "HEAD")
        return paths

    def test_changed_bundle_or_head_starts_nothing(self):
        for change in ("source", "rehashed-evidence", "symlink", "bundle-symlink", "missing", "brief", "head",
                       "stage"):
            with self.subTest(change=change):
                bundle = self.bundle()
                source = bundle / "source/example.py"
                if change == "source":
                    source.write_text(SOURCE.replace("approved", "rejected"))
                if change == "rehashed-evidence":
                    # Recomputing the internal checksums must not create new caller approval.
                    data = json.loads((bundle / "evidence.json").read_bytes())
                    data[0]["text"] = "Replacement board capture."
                    (bundle / "evidence.json").write_text(json.dumps(data))
                    manifest_path = bundle / "manifest.json"
                    manifest = json.loads(manifest_path.read_bytes())
                    manifest["evidence"][0]["sha256"] = digest(data[0]["text"].encode())
                    manifest_path.write_text(json.dumps(manifest))
                if change == "symlink":
                    source.unlink()
                    source.symlink_to(Path(self.linked) / "example.py")  # identical bytes
                if change == "bundle-symlink":
                    alias = self.root / "symlinked-bundle"
                    alias.symlink_to(bundle, target_is_directory=True)
                    bundle = alias
                if change == "missing":
                    shutil.rmtree(bundle)
                if change == "brief":
                    Path(self.brief).write_text("An unapproved replacement request.\n")
                head = self.base if change == "head" else self.head
                stage = "code" if change == "stage" else "fix"
                self.assert_refused(self.launch(bundle, head=head, stage=stage, refuse=True), change)
        self.wait(self.started(self.launch(self.bundle())))  # the same command accepts an intact bundle
        self.assertTrue(prompted(self.received()))

    def test_role_failure_and_cancellation_are_not_empty_success(self):
        bundle = self.bundle(stage="review")
        before = self.bundle_files(bundle)
        # usage-limit last: it holds the codex budget, which refuses later starts.
        for mode, reply, outcome in (("ok", REVIEW, "ok"), ("invalid", " \n", "invalid"),
                                     ("unavailable", PROVIDER_ERROR, "unavailable"),
                                     ("failed-turn", PROVIDER_ERROR, None),
                                     ("timeout", REVIEW, "timed-out"), ("stop", REVIEW, "stopped"),
                                     ("usage-limit", USAGE_LIMIT, "usage-limit")):
            with self.subTest(mode=mode):
                self.calls.unlink(missing_ok=True)
                hanging = mode in ("timeout", "stop")
                self.provider("hang" if hanging else mode, reply)
                extra = ("--run-timeout", "1") if mode == "timeout" else ()
                run = self.started(self.launch(bundle, stage="review", extra=extra))
                if hanging:
                    self.addCleanup(self.work, "role", "stop", run["id"], env=self.environment)
                if mode == "stop":
                    live = self.wait(run, 8, 0)
                    self.assertIsNone(live["outcome"])
                    self.assertTrue(wait_for(lambda: any(s["hanging"] for s in self.sessions()), timeout=5),
                                    "fake Codex never entered the turn")
                    with (self.root / "child.lease").open() as lease:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        self.ok("role", "stop", run["id"], env=self.environment)
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                record = self.wait(run, 0 if mode == "ok" else 1)
                if outcome is None:
                    self.assertNotIn(record["outcome"], (None, "ok"))
                else:
                    self.assertEqual(record["outcome"], outcome)
                if mode in ("unavailable", "failed-turn"):
                    self.assertIn(PROVIDER_ERROR, record.get("error") or "")
                if mode == "timeout":
                    with (self.root / "child.lease").open() as lease:
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                session = self.received()
                self.assertEqual(len(requests(session, "turn/start")), 1)
                self.assert_cleaned(bundle, session, before)

    def test_legacy_role_keeps_start_json_and_wait_text(self):
        run = self.start("reviewer", "--ticket", "12", "--head", self.head)
        record = self.wait(run)
        self.assertEqual({key: record[key] for key in ("id", "role", "model", "effort", "pid", "log", "output")},
                         {key: run[key] for key in ("id", "role", "model", "effort", "pid", "log", "output")})
        text = self.ok("role", "wait", run["id"], "--timeout", "0", env=self.environment)
        self.assertEqual(text.stdout.strip(), run["output"])
        self.assertEqual(self.sessions(), [], "a checkout role took the bundle launch")

    def test_bundle_role_defaults_to_uncapped_and_supports_no_timeout_wait(self):
        bundle = self.bundle(review=False)
        self.provider("ok", REVIEW)
        run = self.started(self.launch(bundle, role="researcher", stage=None))
        res = self.work("role", "wait", run["id"], "--no-timeout", "--json", env=self.environment)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        record = json.loads(res.stdout)
        self.assertEqual(record["outcome"], "ok")
        self.assertIsNone(record.get("run_timeout"))
        # Explicit --run-timeout 0 is also uncapped (None).
        run0 = self.started(self.launch(bundle, role="researcher", stage=None, extra=("--run-timeout", "0")))
        res0 = self.work("role", "wait", run0["id"], "--no-timeout", "--json", env=self.environment)
        self.assertEqual(res0.returncode, 0, res0.stdout + res0.stderr)
        self.assertIsNone(json.loads(res0.stdout).get("run_timeout"))


class ToolFreeTuple(unittest.TestCase):
    """The library's tool-free tuple is the one 2r verified (docs/research/codex-bundle-probe.py `toolfree`)."""

    def test_library_tuple_matches_verified_probe(self):
        library = toolfree_library()
        features = set(probe().FEATURES_OFF) | set(probe().TOOLFREE_FEATURES_OFF)
        self.assertEqual(sorted(library.DISABLED_FEATURES), sorted(features))
        self.assertEqual(library.TOOLFREE_CONFIG, parse_toml(probe().TOOLFREE_TOP + probe().TOOLFREE_TABLES))
        self.assertEqual(library.CATALOG_OVERRIDES, probe().CATALOG_OVERRIDES)


if __name__ == "__main__":
    unittest.main()
