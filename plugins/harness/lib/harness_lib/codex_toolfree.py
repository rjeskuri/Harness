"""The verified tool-free Codex launch for bundle reviewer and researcher runs (#699).

docs/research/codex-driver.md 2r verified one launch tuple (docs/research/codex-bundle-probe.py `toolfree`): the native
app-server on stdio with strict config and the probe's features disabled, a private CODEX_HOME holding only
config.toml, catalog.json and the login, an empty private cwd, and one ephemeral thread whose baseInstructions carry
the approved brief and whose one turn carries the rest. Start refuses unless the harness state record
~/.claude/harness/codex/toolfree.json verifies this executable, version, generated catalog and profile, and the run
refuses an effective configuration outside the tuple before any brief or evidence is sent.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from harness_lib import codex
from harness_lib.cli import Problem
from harness_lib.snapshot import FILE_LIMIT
from harness_lib.text import harness_home, parse_iso, write_json, write_text

# The probe's FEATURES_OFF and TOOLFREE_FEATURES_OFF, one `--disable` each.
DISABLED_FEATURES = ("apps", "plugins", "remote_plugin", "hooks", "code_mode", "memories",
                     "shell_tool", "shell_snapshot", "unified_exec", "unified_exec_tty",
                     "multi_agent", "multi_agent_v2", "view_image", "image_generation",
                     "browser_use", "computer_use", "skill_mcp_dependency_install",
                     "enable_request_compression",
                     "code_mode_only", "context_management", "current_time_reminder", "deferred_executor",
                     "enable_fanout", "goals", "request_permissions_tool", "standalone_web_search",
                     "token_budget", "tool_suggest")
# Built-in Codex 0.174.0 non-tool default flags reported by config/read alongside DISABLED_FEATURES=False (#739).
DEFAULT_NON_TOOL_FEATURES = frozenset({
    "network_proxy",
    "api_key_cyber_access_programs",
    "api_key_model_discovery",
    "auth_elicitation",
    "mcp_connection_sharing",
    "mcp_lazy_stdio_startup",
    "mcp_shared_repl_cwd",
    "mentions_v2",
})
DEFAULT_VERIFY_MODELS = ("gpt-6.3-astra", "gpt-6-astra", "gpt-6.2-sol", "gpt-6.2-astra")
NATIVE_VENDOR_PATHS = (
    ("codex-darwin-arm64", "aarch64-apple-darwin"),
    ("codex-darwin-x64", "x86_64-apple-darwin"),
    ("codex-linux-x64", "x86_64-unknown-linux-musl"),
    ("codex-linux-arm64", "aarch64-unknown-linux-musl"),
)
# The probe's TOOLFREE_TOP and TOOLFREE_TABLES.
TOOLFREE_CONFIG = {"include_permissions_instructions": False, "include_environment_context": False,
                   "include_apps_instructions": False, "include_collaboration_mode_instructions": False,
                   "tools": {"experimental_request_user_input": {"enabled": False}, "update_plan": {"enabled": False}},
                   "skills": {"include_instructions": False}}
# The bundled catalog entry keeps everything but these (the probe's CATALOG_OVERRIDES).
CATALOG_OVERRIDES = {"tool_mode": None, "apply_patch_tool_type": None, "multi_agent_version": None,
                     "experimental_supported_tools": [], "supports_search_tool": False, "use_responses_lite": False}
# The probe's base keys, with the signed-in transport's built-in provider in place of its synthetic one.
BASE_CONFIG = {"model_provider": "openai", "approval_policy": "never", "sandbox_mode": "read-only",
               "web_search": "disabled", "cli_auth_credentials_store": "file", "check_for_update_on_startup": False,
               "analytics": {"enabled": False}, "agents": {"enabled": False}}
PROFILE = "chatgpt"            # the role path's signed-in ChatGPT launch, the only profile a record entry may verify
# UTF-8 bytes of baseInstructions plus the turn's text: room for the council's 800,000-byte Codex input with its
# role, instruction and quoting, and about 260,000 to 350,000 tokens of a 400,000-token context window.
PROMPT_LIMIT = 1024 * 1024
# Effective settings that would bring instructions, tools or another provider; each must be unset or empty.
FORBIDDEN = ("developer_instructions", "instructions", "model_instructions_file", "experimental_instructions_file",
             "mcp_servers", "hooks", "notify", "projects", "profile", "profiles", "model_providers")
ITEMS = ("userMessage", "agentMessage", "reasoning")   # the only thread items a tool-free turn may report
PATH = "/usr/bin:/bin"         # the probe's child PATH
LINE_LIMIT = 4 * FILE_LIMIT
REFUSED = "Codex bundle roles start only on the verified tool-free launch"
ISOLATION = "cannot verify Codex tool-free isolation"


def record_path():
    return Path(harness_home("codex", "toolfree.json"))


def sha256_file(path):
    found = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            found.update(chunk)
    return found.hexdigest()


def environment(root):
    """The probe's child environment over the run's private root: nothing of the caller's."""
    return dict(HOME=str(root / "home"), CODEX_HOME=str(root / "codex-home"), TMPDIR=str(root / "tmp"), PATH=PATH)


def launch_argv(executable):
    argv = [str(executable), "--no-daemon", "app-server", "--listen", "stdio://", "--strict-config"]
    for feature in DISABLED_FEATURES:
        argv += ["--disable", feature]
    return argv


def settings(model, catalog):
    """config.toml's settings: the base keys, the requested model, the catalog beside it and the tool-free keys."""
    return {"model": model, **BASE_CONFIG, "model_catalog_json": str(catalog), **TOOLFREE_CONFIG}


def toml(table, path=()):
    """The probe's TOML lines: a table's `key = value` lines (JSON literals), then its subtables under dotted
    headers."""
    lines = []
    scalars = [(key, value) for key, value in table.items() if not isinstance(value, dict)]
    if scalars and path:
        lines.append("\n[" + ".".join(path) + "]")
    lines += [f"{key} = {json.dumps(value)}" for key, value in scalars]
    for key, value in table.items():
        if isinstance(value, dict):
            lines += toml(value, path + (key,))
    return lines


def request(base, evidence):
    """The run's stdin: baseInstructions and the one turn input, or Problem when together over PROMPT_LIMIT."""
    size = len(base.encode("utf-8")) + len(evidence.encode("utf-8"))
    if size > PROMPT_LIMIT:
        raise Problem(f"the Codex bundle prompt is {size} bytes, over the tool-free launch's {PROMPT_LIMIT}-byte "
                      "ceiling (codex_toolfree.PROMPT_LIMIT); nothing started. Discover a smaller bundle")
    return json.dumps({"baseInstructions": base, "input": evidence})


def _unwrap_npm_codex(path):
    """If `path` is npm's `@openai/codex/bin/codex.js`, return its sibling native vendor binary when present."""
    if path.name != "codex.js":
        return path
    pkg_root = path.parent.parent
    for pkg, triple in NATIVE_VENDOR_PATHS:
        cand = pkg_root / "node_modules" / "@openai" / pkg / "vendor" / triple / "bin" / "codex"
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    return path


def resolve_native(binary):
    """Resolve `binary` to the native Codex executable, unwrapping cmux CLI shims and npm's `codex.js` wrapper so
    tool-free launches verify and execute the native binary under a minimal PATH."""
    executable = Path(binary).resolve(strict=True)
    if ".cmuxterm/cmux-cli-shims/" in executable.as_posix():
        for folder in os.environ.get("PATH", "").split(os.pathsep):
            if not folder or ".cmuxterm/cmux-cli-shims" in folder:
                continue
            cand = Path(folder) / "codex"
            if cand.is_file() and os.access(cand, os.X_OK):
                try:
                    resolved = cand.resolve(strict=True)
                except OSError:
                    continue
                if ".cmuxterm/cmux-cli-shims/" not in resolved.as_posix():
                    executable = resolved
                    break
    return _unwrap_npm_codex(executable)


def verified_rows():
    path = record_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Problem(f"{REFUSED}, and {path} records none. Run `harness-codex verify-toolfree` to verify the "
                      "signed-in tool-free launch for this executable") from None
    except (OSError, ValueError) as err:
        raise Problem(f"{REFUSED}: cannot read the verified-launch record {path}: {err}") from None
    rows = data.get("verified") if isinstance(data, dict) else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def cli(argv, env, cwd):
    what = "codex " + " ".join(argv[1:])
    try:
        done = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=60)
    except (OSError, subprocess.SubprocessError) as err:
        raise Problem(f"{REFUSED}: `{what}` did not run: {err}") from None
    if done.returncode:
        raise Problem(f"{REFUSED}: `{what}` exited {done.returncode}")
    return done.stdout


def prepare(root, cwd, binary, model):
    """At start, before anything launches: the run's private home, Codex home and TMPDIR under `root`, the catalog
    generated from the executable's bundled entry for `model`, and the verified-launch record's entry for this
    executable, version, catalog and profile; then config.toml and the login. Returns the launch facts the run
    rechecks, or Problem with nothing launched."""
    try:
        executable = resolve_native(binary)
    except OSError:
        raise Problem(f"{REFUSED}: Codex executable {binary} not found") from None
    launch = {"executable_sha256": sha256_file(executable), "profile": PROFILE}
    rows = [row for row in verified_rows() if all(row.get(key) == value for key, value in launch.items())]
    if not rows:
        raise Problem(f"{REFUSED}: {record_path()} verifies no {PROFILE} launch of {executable} "
                      f"(sha256 {launch['executable_sha256']})")
    env = environment(root)
    home = root / "codex-home"
    for name in ("home", "codex-home", "tmp"):
        (root / name).mkdir(mode=0o700)
    launch["version"] = cli([str(executable), "--version"], env, cwd).strip()
    # Before config.toml exists, as the probe generates it.
    try:
        bundled = json.loads(cli([str(executable), "debug", "models", "--bundled"], env, cwd))["models"]
        entries = [entry for entry in bundled if isinstance(entry, dict) and entry.get("slug") == model]
    except (ValueError, TypeError, KeyError):
        raise Problem(f"{REFUSED}: cannot read the executable's bundled model catalog") from None
    if len(entries) != 1:
        raise Problem(f"{REFUSED}: the executable's bundled catalog has no single {model} entry")
    catalog = (json.dumps({"models": [dict(entries[0], **CATALOG_OVERRIDES)]}, indent=2) + "\n").encode("utf-8")
    launch["catalog_sha256"] = hashlib.sha256(catalog).hexdigest()
    if not any(all(row.get(key) == value for key, value in launch.items()) for row in rows):
        raise Problem(f"{REFUSED}: {record_path()} verifies no {PROFILE} launch of {executable} as "
                      f"{launch['version']} with the {model} catalog (sha256 {launch['catalog_sha256']})")
    (home / "catalog.json").write_bytes(catalog)
    (home / "config.toml").write_text("\n".join(toml(settings(model, home / "catalog.json"))) + "\n",
                                      encoding="utf-8")
    # The native file-backed ChatGPT login, linked as the earlier bundle launch did.
    native = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser().resolve()
    (home / "auth.json").symlink_to(native / "auth.json")
    return dict(launch, executable=str(executable))


def matches(effective, wanted):
    if isinstance(wanted, dict):
        return isinstance(effective, dict) and all(matches(effective.get(key), value) for key, value in wanted.items())
    return type(effective) is type(wanted) and effective == wanted


def same_file(value, path):
    return isinstance(value, str) and os.path.realpath(value) == os.path.realpath(path)


def layer_allowed(layer, user_file):
    """2q's layers: an empty system layer, this run's config.toml and the --disable session flags."""
    name = layer.get("name") if isinstance(layer, dict) else None
    kind = name.get("type") if isinstance(name, dict) else None
    if kind == "system":
        return layer.get("config") in (None, {})
    if kind == "user":
        return same_file(name.get("file"), user_file)
    return kind == "sessionFlags"


def _tools_match(config, layers, home, wanted_tools):
    """True when `config['tools']` matches `wanted_tools`, or when Codex 0.174.0's config/read summarizes top-level
    `tools` as `{'web_search': None}` while the private user config.toml layer carries `wanted_tools`."""
    if matches(config.get("tools"), wanted_tools):
        return True
    if config.get("tools") not in (None, {}, {"web_search": None}):
        return False
    user_file = home / "config.toml"
    for layer in layers:
        name = layer.get("name") if isinstance(layer, dict) else None
        if (isinstance(name, dict) and name.get("type") == "user"
                and same_file(name.get("file"), user_file)):
            layer_cfg = layer.get("config")
            if isinstance(layer_cfg, dict) and matches(layer_cfg.get("tools"), wanted_tools):
                return True
    return False


def check_config(reply, home, model):
    """Problem unless config/read's effective configuration and layers are the tuple's."""
    config = reply.get("config") if isinstance(reply, dict) else None
    layers = reply.get("layers") if isinstance(reply, dict) else None
    wanted = settings(model, home / "catalog.json")
    catalog = wanted.pop("model_catalog_json")
    wanted_tools = wanted.pop("tools")
    features = config.get("features") if isinstance(config, dict) else None
    if (not isinstance(config, dict) or not isinstance(layers, list) or not matches(config, wanted)
            or not _tools_match(config, layers, home, wanted_tools)
            or not same_file(config.get("model_catalog_json"), catalog)
            or any(config.get(key) not in (None, {}, [], "") for key in FORBIDDEN)
            or not isinstance(features, dict) or any(features.get(name) is not False for name in DISABLED_FEATURES)
            or any(value is not False and key not in DEFAULT_NON_TOOL_FEATURES for key, value in features.items())
            or not all(layer_allowed(layer, home / "config.toml") for layer in layers)):
        raise Problem(f"{ISOLATION}: the effective configuration is outside the verified tuple")


def limited(error):
    """Whether a Codex error is the usage-limit refusal."""
    if not isinstance(error, dict):
        return False
    info, message = error.get("codexErrorInfo"), error.get("message")
    return (info == "usageLimitExceeded" or (isinstance(info, dict) and "usageLimitExceeded" in info)
            or (isinstance(message, str) and codex.USAGE_LIMIT.search(message) is not None))


class Session:
    """One app-server's JSON-RPC over stdio, and what its notifications reported."""

    def __init__(self, proc, errors):
        self.proc, self.errors, self.ident = proc, errors, 0
        self.final = self.usage = self.error = None
        self.usage_limit = False
        self.completed = {}

    def send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def receive(self):
        """The next message, or None once the app-server closed its output."""
        line = self.proc.stdout.readline(LINE_LIMIT + 1)
        if not line:
            return None
        message = json.loads(line) if line.endswith("\n") and len(line) <= LINE_LIMIT else None
        if not isinstance(message, dict):
            raise ValueError("malformed app-server message")
        if "method" in message:
            self.observe(message)
        return message

    def ended(self, what):
        """Problem for an app-server that exited before `what`: its last error, else its last stderr line."""
        if self.error:
            return Problem(self.error)
        try:
            lines = [line for line in self.errors.read_text(errors="replace").splitlines() if line.strip()]
        except OSError:
            lines = []
        return Problem(f"Codex app-server exited before {what}" + (f": {lines[-1][:500]}" if lines else ""))

    def call(self, method, params):
        self.ident += 1
        self.send({"method": method, "id": self.ident, "params": params})
        while True:
            message = self.receive()
            if message is None:
                raise self.ended(f"answering {method}")
            if "method" not in message and message.get("id") == self.ident:
                if "error" in message:
                    raise Problem(f"Codex refused {method}: {(message['error'] or {}).get('message')}")
                return message["result"]

    def observe(self, message):
        method, params = message["method"], message.get("params") or {}
        if "id" in message:
            raise Problem(f"{ISOLATION}: Codex sent a {method} request in a tool-free session")
        if method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            if item.get("type") not in ITEMS:
                raise Problem(f"{ISOLATION}: Codex reported a {item.get('type')} item in a tool-free turn")
            if method == "item/completed" and item["type"] == "agentMessage":
                self.final = item.get("text")
        elif method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage")
            self.usage = usage.get("last") if isinstance(usage, dict) and isinstance(usage.get("last"), dict) else None
        elif method == "error":
            error = params.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                self.error = error["message"]
            self.usage_limit = self.usage_limit or limited(error)
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            self.completed[turn.get("id")] = turn

    def outcome(self, turn_id):
        while turn_id not in self.completed:
            if self.receive() is None:
                if self.usage_limit:
                    return dict(outcome="usage-limit", error=self.error)
                raise self.ended("the turn completed")
        turn = self.completed[turn_id]
        error = turn.get("error")
        message = error.get("message") if isinstance(error, dict) and isinstance(error.get("message"), str) else None
        if self.usage_limit or limited(error):
            return dict(outcome="usage-limit", error=message or self.error)
        if turn.get("status") != "completed":
            raise Problem(message or self.error or f"the Codex turn ended {turn.get('status')}")
        if not isinstance(self.final, str) or not self.final.strip():
            return dict(outcome="invalid", error="Codex produced no completed answer")
        return dict(outcome="ok", answer=self.final, usage=self.usage)


def exchange(executable, root, record, given):
    cwd = record["cwd"]
    home = root / "codex-home"
    with open(root / "stderr.log", "wb") as errors, subprocess.Popen(
            launch_argv(executable), cwd=cwd, env=environment(root), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errors, encoding="utf-8") as proc:
        rpc = Session(proc, root / "stderr.log")
        try:
            rpc.call("initialize", {"clientInfo": {"name": "harness", "version": "1"},
                                    "capabilities": {"experimentalApi": True}})
            rpc.send({"method": "initialized", "params": {}})
            check_config(rpc.call("config/read", {"cwd": cwd, "includeLayers": True}), home, record["model"])
            thread = rpc.call("thread/start", {"cwd": cwd, "ephemeral": True,
                                               "baseInstructions": given["baseInstructions"]})
            if thread.get("modelProvider") != "openai":
                raise Problem(f"{ISOLATION}: Codex started the thread on another provider")
            turn = {"threadId": thread["thread"]["id"], "input": [{"type": "text", "text": given["input"]}],
                    "environments": []}
            if record.get("effort"):
                turn["effort"] = record["effort"]
            result = rpc.outcome(rpc.call("turn/start", turn)["turn"]["id"])
            model = thread.get("model")
            if result["outcome"] == "ok":
                result["observed_model"] = model.strip() if isinstance(model, str) and model.strip() else None
            return result
        finally:
            try:
                proc.stdin.close()
                proc.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()


def run(record, binary):
    """The supervisor's adapter: recheck the executable and catalog start verified, then one tool-free turn. Prints
    the result as one JSON object; exit 0 only for `ok`."""
    try:
        given = json.loads(sys.stdin.read())
        root = Path(record["cwd"]).parent
        launch = record["toolfree_launch"]
        executable = Path(binary).resolve(strict=True)
        if (str(executable) != launch["executable"] or sha256_file(executable) != launch["executable_sha256"]
                or sha256_file(root / "codex-home" / "catalog.json") != launch["catalog_sha256"]):
            raise Problem(f"{REFUSED}: the executable or catalog changed since start")
        result = exchange(executable, root, record, given)
    except Problem as exc:
        result = dict(outcome="unavailable", error=str(exc))
    except OSError as exc:
        result = dict(outcome="unavailable", error=f"cannot run the Codex app-server: {exc}")
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        result = dict(outcome="invalid", error="invalid Codex app-server response")
    print(json.dumps(result))
    return 0 if result["outcome"] == "ok" else 1


def role_result(record, exit_code):
    """The finished run's fields from the adapter's result: a usage limit with its reset, a failure, or the answer
    published as output.txt."""
    try:
        with open(record["log"], encoding="utf-8") as stream:
            result = json.load(stream)
    except (OSError, ValueError):
        result = None
    if not isinstance(result, dict):
        return dict(outcome="invalid", error="Codex adapter did not report a result")
    outcome, error = result.get("outcome"), result.get("error")
    if outcome == "usage-limit":
        reset = codex.usage_reset(codex.retry_text(error), parse_iso(record["ended_at"])).isoformat()
        return dict(outcome="usage-limit", error=error, codex_reset=reset)
    if exit_code or outcome != "ok":
        return dict(outcome=outcome if outcome in ("invalid", "unavailable") else "invalid",
                    error=error or "Codex adapter exited unsuccessfully")
    try:
        write_text(record["output"], result["answer"], prefix=".codex-answer-")
    except (OSError, UnicodeError, KeyError, TypeError):
        return dict(outcome="invalid", error="cannot publish the completed Codex answer")
    return dict(outcome="ok", error=None, observed_model=result.get("observed_model"), usage=result.get("usage"))


def verify_models(binary, models, *, codex_home_dir=None):
    """Run a live signed-in tool-free app-server verification turn for each model in `models` using `exchange()`
    and merge passing entries into `~/.claude/harness/codex/toolfree.json` (#739). Fails closed without writing
    if any requested model fails `check_config`, advertises a tool, or returns a non-ok outcome."""
    try:
        executable = resolve_native(binary)
    except OSError:
        raise Problem(f"{REFUSED}: Codex executable {binary} not found") from None
    native_codex = Path(codex_home_dir or os.environ.get("CODEX_HOME") or "~/.codex").expanduser().resolve()
    auth_src = native_codex / "auth.json"
    if not auth_src.is_file():
        raise Problem(f"{REFUSED}: ChatGPT login file {auth_src} not found; sign in with `codex login` first")
    exe_sha = sha256_file(executable)
    verified_entries = []
    version = None
    for model in models:
        with tempfile.TemporaryDirectory(prefix="harness-codex-tf-") as td:
            root = Path(td).resolve()
            env = environment(root)
            for name in ("home", "codex-home", "tmp", "session"):
                (root / name).mkdir(mode=0o700)
            cwd = root / "session"
            ver = cli([str(executable), "--version"], env, cwd).strip()
            version = version or ver
            try:
                bundled = json.loads(cli([str(executable), "debug", "models", "--bundled"], env, cwd))["models"]
                entries = [entry for entry in bundled if isinstance(entry, dict) and entry.get("slug") == model]
            except (ValueError, TypeError, KeyError):
                raise Problem(f"{REFUSED}: cannot read the executable's bundled model catalog") from None
            if len(entries) != 1:
                raise Problem(f"{REFUSED}: the executable's bundled catalog has no single {model} entry")
            catalog = (json.dumps({"models": [dict(entries[0], **CATALOG_OVERRIDES)]}, indent=2) + "\n").encode("utf-8")
            cat_sha = hashlib.sha256(catalog).hexdigest()
            chome = root / "codex-home"
            (chome / "catalog.json").write_bytes(catalog)
            (chome / "config.toml").write_text("\n".join(toml(settings(model, chome / "catalog.json"))) + "\n",
                                               encoding="utf-8")
            (chome / "auth.json").symlink_to(auth_src)
            result = exchange(
                executable,
                root,
                {"cwd": str(cwd), "model": model, "effort": None},
                {"baseInstructions": "Harness tool-free verification probe. Answer with one word.",
                 "input": "Reply with the single word OK."},
            )
            if result.get("outcome") != "ok":
                raise Problem(f"{REFUSED}: live verification failed for {model}: {result.get('error') or result.get('outcome')}")
            verified_entries.append({
                "executable_sha256": exe_sha,
                "version": ver,
                "catalog_sha256": cat_sha,
                "profile": PROFILE,
            })

    path = record_path()
    existing = []
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("verified"), list):
                existing = [row for row in data["verified"] if isinstance(row, dict)]
        except (OSError, ValueError):
            existing = []
    merged = list(existing)
    for row in verified_entries:
        if row not in merged:
            merged.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(str(path), {"verified": merged}, prefix=".toolfree-")
    return {
        "ok": True,
        "executable": str(executable),
        "executable_sha256": exe_sha,
        "version": version,
        "models": list(models),
        "verified": verified_entries,
        "path": str(path),
    }
