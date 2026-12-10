"""Read effective Codex configuration without creating a project trust entry."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shlex

from harness_lib.cli import Problem
from harness_lib.repo import main_checkout

GUARD_DIRS = ("hooks", "lib/harness_lib")   # the folders of a plugin the guard loads from


async def _read(binary, cwd, env, flags, shell_only):
    child = await asyncio.create_subprocess_exec(
        binary, "--no-daemon", "--disable", "apps", "--disable", "plugins", *flags,
        "app-server", "--listen", "stdio://", cwd=cwd, env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=8 * 1024 * 1024)

    async def request(method, params, ident=None):
        msg = {"method": method, "params": params}
        if ident is not None:
            msg["id"] = ident
        child.stdin.write(json.dumps(msg).encode() + b"\n")
        await child.stdin.drain()
        while ident is not None:
            line = await child.stdout.readline()
            if not line:
                raise Problem("Codex configuration service stopped")
            response = json.loads(line)
            if isinstance(response, dict) and response.get("id") == ident:
                result = response.get("result")
                if not isinstance(result, dict):
                    raise Problem("Codex configuration request failed")
                return result

    try:
        await request("initialize", {"clientInfo": {"name": "harness", "version": "1"},
                                     "capabilities": {"experimentalApi": True}}, 1)
        await request("initialized", {})
        config = await request("config/read", {"cwd": str(cwd), "includeLayers": True}, 2)
        if not isinstance(config.get("layers"), list) or not isinstance(config.get("config"), dict):
            raise Problem("cannot read Codex configuration layers")
        if shell_only:
            return config, None
        hooks = await request("hooks/list", {"cwds": [str(cwd)]}, 3)
        return config, hooks
    finally:
        if child.returncode is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
        await child.communicate()


def read_config(binary, cwd, env, *, flags=(), shell_only=False):
    try:
        return asyncio.run(asyncio.wait_for(_read(binary, cwd, env, flags, shell_only), timeout=10))
    except (OSError, ValueError, asyncio.TimeoutError) as err:
        raise Problem("cannot read effective Codex configuration") from err


def trusts_clone(config, main, cwd, hooks_file):
    """Only the owner's persisted base-user layer can establish main-clone trust."""
    user_file = hooks_file.with_name("config.toml").resolve()
    for layer in config.get("layers") or []:
        source = layer["name"]
        if (source.get("type") == "user" and not source.get("profile") and not layer.get("disabledReason")
                and Path(source["file"]).resolve() == user_file):
            projects = layer["config"].get("projects", {})
            for directory in (cwd, *cwd.parents):
                if projects.get(str(directory), {}).get("trust_level") == "untrusted":
                    return False
                if directory == Path(main):
                    break
            entry = projects.get(str(main), {})
            return isinstance(entry, dict) and entry.get("trust_level") == "trusted"
    return False


_GUARD_IGNORED_DIRS = frozenset({"__pycache__", ".ruff_cache", ".pytest_cache", ".mypy_cache"})


def _guard_files(plugin):
    """Every file under GUARD_DIRS by its path inside `plugin`, tool and bytecode caches aside."""
    files = ((path.relative_to(plugin), path) for folder in GUARD_DIRS for path in (plugin / folder).rglob("*"))
    return {
        name.as_posix(): path
        for name, path in files
        if not any(part in _GUARD_IGNORED_DIRS for part in name.parts)
        and name.name != ".DS_Store"
        and not name.name.endswith((".pyc", ".pyo"))
        and (path.is_symlink() or not path.is_dir())
    }


def _same_bytes(one, other):
    try:
        return one.read_bytes() == other.read_bytes()
    except OSError:
        return False


def main_adapter(plugin):
    """(command, differs) for the adapter in the main checkout of `plugin`'s own repository, which counts for a
    linked worktree's plugin (#600): the command that registers it, and the first file under GUARD_DIRS that is not
    byte for byte the same on disk in both plugins (an added or a missing file differs), None when the guards match.
    (None, None) for the main checkout's own plugin and outside a repository."""
    main = main_checkout(plugin)
    other = Path(main, "plugins", "harness") if main else None
    if other is None or other == plugin:
        return None, None
    ours, theirs = _guard_files(plugin), _guard_files(other)
    differs = next((name for name in sorted(set(ours) | set(theirs))
                    if name not in ours or name not in theirs or not _same_bytes(ours[name], theirs[name])), None)
    return shlex.join(["python3", str(other / "hooks" / "codex_pretool.py")]), differs


def registered(hooks, cwd, path, command):
    """Confirm the user registration itself is enabled and trusted in this launch context."""
    for row in hooks.get("data") or []:
        if row.get("cwd") != str(cwd) or row.get("errors"):
            continue
        for hook in row.get("hooks") or []:
            if (hook.get("source") == "user" and hook.get("sourcePath") == str(path.resolve())
                    and hook.get("command") == command and hook.get("enabled") is True
                    and hook.get("trustStatus") == "trusted" and hook.get("handlerType") == "command"
                    and hook.get("eventName") == "preToolUse" and hook.get("async") is False
                    and hook.get("matcher") in (None, "", "*") and hook.get("timeoutSec") == 40):
                return True
    return False


def mcp_flags(config):
    """Named tables merge in Codex. Disable every effective server individually."""
    servers = config["config"].get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise Problem("cannot identify configured MCP servers")
    flags = []
    for name in servers:
        if not name or not all(ch.isascii() and (ch.isalnum() or ch in "_-") for ch in name):
            raise Problem("unsupported MCP server name in Codex configuration")
        flags.extend(["-c", f"mcp_servers.{name}.enabled=false"])
    return flags
