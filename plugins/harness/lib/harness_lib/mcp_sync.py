"""Canonical cross-CLI MCP connector manifest and renderer for Claude, Codex, and Gemini (#757).

Reads ~/.claude/harness/mcp.json (mode 0600, never committed to git) and renders its servers into:
- Claude Code: $CLAUDE_CONFIG_DIR/.claude.json (default ~/.claude.json) top-level `mcpServers`
- Codex: $CODEX_HOME/config.toml (default ~/.codex/config.toml) marked block
- Antigravity / Gemini: ~/.gemini/config/mcp_config.json `mcpServers`

Existing unrelated settings and servers are preserved, changed files get dated backups, and
status/sync outputs never emit secret env or header values.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from harness_lib.cli import Problem
from harness_lib.text import harness_home, home

CODEX_BEGIN = "# BEGIN Harness MCP servers"
CODEX_END = "# END Harness MCP servers"
CODEX_BLOCK = re.compile(
    r"^" + re.escape(CODEX_BEGIN) + r"\r?\n.*?^" + re.escape(CODEX_END) + r"(?=\r?\n|\Z)",
    re.MULTILINE | re.DOTALL,
)
BARE_TOML_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
VALID_SERVER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def default_manifest_path() -> Path:
    return Path(harness_home("mcp.json"))


def claude_config_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    if base:
        return Path(base).expanduser() / ".claude.json"
    return Path(home(".claude.json"))


def codex_config_path() -> Path:
    base = os.environ.get("CODEX_HOME")
    if base:
        return Path(base).expanduser() / "config.toml"
    return Path(home(".codex", "config.toml"))


def gemini_config_path() -> Path:
    return Path(home(".gemini", "config", "mcp_config.json"))


def _toml_key(name: str) -> str:
    return name if BARE_TOML_KEY.fullmatch(name) else json.dumps(name, ensure_ascii=False)


def _str_dict(value, label: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise Problem(f"{label} must be an object mapping strings to strings")
    return dict(value)


def load_manifest(path: Path) -> dict[str, dict]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise Problem(f"MCP manifest not found at {path}; run `harness-mcp init` first") from None
    except OSError as exc:
        raise Problem(f"failed to read MCP manifest {path}: {exc.strerror or exc}") from None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise Problem(f"invalid JSON in MCP manifest {path}: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("servers"), dict):
        raise Problem(f"MCP manifest {path} must be a JSON object with a `servers` object")
    normalized: dict[str, dict] = {}
    for name, spec in data["servers"].items():
        if not isinstance(name, str) or not VALID_SERVER_NAME.fullmatch(name):
            raise Problem(f"invalid MCP server name {name!r} in {path}")
        if not isinstance(spec, dict):
            raise Problem(f"MCP server {name!r} must be a JSON object")
        transport = spec.get("transport")
        if transport is None:
            transport = "http" if "url" in spec else "stdio"
        if transport not in ("stdio", "http"):
            raise Problem(f"MCP server {name!r} has unsupported transport {transport!r} (expected stdio or http)")
        if transport == "stdio":
            cmd = spec.get("command")
            args = spec.get("args", [])
            if not isinstance(cmd, str) or not cmd.strip():
                raise Problem(f"stdio MCP server {name!r} requires a non-empty `command` string")
            if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
                raise Problem(f"stdio MCP server {name!r} `args` must be a list of strings")
            normalized[name] = {
                "transport": "stdio",
                "command": cmd,
                "args": list(args),
                "env": _str_dict(spec.get("env"), f"servers.{name}.env"),
            }
        else:
            url = spec.get("url")
            if not isinstance(url, str) or not url.strip():
                raise Problem(f"http MCP server {name!r} requires a non-empty `url` string")
            bearer = spec.get("bearer_token_env_var")
            if bearer is not None and (not isinstance(bearer, str) or not bearer.strip()):
                raise Problem(f"http MCP server {name!r} `bearer_token_env_var` must be a non-empty string")
            entry = {
                "transport": "http",
                "url": url,
                "headers": _str_dict(spec.get("headers"), f"servers.{name}.headers"),
            }
            if bearer:
                entry["bearer_token_env_var"] = bearer
            normalized[name] = entry
    return normalized


def _claude_server_entry(spec: dict) -> dict:
    if spec["transport"] == "stdio":
        entry: dict = {"command": spec["command"]}
        if spec["args"]:
            entry["args"] = list(spec["args"])
        if spec["env"]:
            entry["env"] = dict(spec["env"])
        return entry
    entry = {"type": "http", "url": spec["url"]}
    if spec["headers"]:
        entry["headers"] = dict(spec["headers"])
    return entry


def _gemini_server_entry(spec: dict) -> dict:
    if spec["transport"] == "stdio":
        entry: dict = {"command": spec["command"]}
        if spec["args"]:
            entry["args"] = list(spec["args"])
        if spec["env"]:
            entry["env"] = dict(spec["env"])
        return entry
    entry = {"url": spec["url"]}
    if spec["headers"]:
        entry["headers"] = dict(spec["headers"])
    return entry


def _codex_block(servers: dict[str, dict]) -> str:
    lines = [CODEX_BEGIN]
    for name in sorted(servers):
        spec = servers[name]
        key = _toml_key(name)
        lines.append(f"[mcp_servers.{key}]")
        if spec["transport"] == "stdio":
            lines.append(f"command = {json.dumps(spec['command'], ensure_ascii=False)}")
            if spec["args"]:
                lines.append(f"args = {json.dumps(spec['args'], ensure_ascii=False)}")
            if spec["env"]:
                lines.append(f"[mcp_servers.{key}.env]")
                for env_k in sorted(spec["env"]):
                    lines.append(f"{_toml_key(env_k)} = {json.dumps(spec['env'][env_k], ensure_ascii=False)}")
        else:
            lines.append(f"url = {json.dumps(spec['url'], ensure_ascii=False)}")
            if spec.get("bearer_token_env_var"):
                lines.append(
                    f"bearer_token_env_var = {json.dumps(spec['bearer_token_env_var'], ensure_ascii=False)}"
                )
            if spec["headers"]:
                lines.append(f"[mcp_servers.{key}.http_headers]")
                for hdr_k in sorted(spec["headers"]):
                    lines.append(f"{_toml_key(hdr_k)} = {json.dumps(spec['headers'][hdr_k], ensure_ascii=False)}")
        lines.append("")
    lines.append(CODEX_END)
    return "\n".join(lines) + "\n"


def _read_json_object(path: Path, *, allow_empty: bool = False) -> tuple[bool, dict]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, {}
    except OSError as exc:
        raise Problem(f"failed to read {path}: {exc.strerror or exc}") from None
    if allow_empty and not raw.strip():
        return True, {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise Problem(f"cannot parse JSON in {path}: {exc}") from None
    if not isinstance(data, dict):
        raise Problem(f"expected a JSON object in {path}")
    return True, data


def _backup_and_write(path: Path, content: str, *, existed: bool, mode: int = 0o600) -> str | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup_name = None
    if existed:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup = path.with_name(f"{path.name}.bak-{stamp}")
        fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as dst, path.open("rb") as src:
            shutil.copyfileobj(src, dst)
        backup_name = backup.name
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return backup_name


def _plan_json_target(path: Path, servers: dict[str, dict], renderer, *, allow_empty: bool = False):
    existed, data = _read_json_object(path, allow_empty=allow_empty)
    existing_servers = data.get("mcpServers")
    if existing_servers is None:
        existing_servers = {}
    elif not isinstance(existing_servers, dict):
        raise Problem(f"`mcpServers` in {path} is not a JSON object")
    updated = dict(data)
    merged = dict(existing_servers)
    missing, drifted = [], []
    for name in sorted(servers):
        want = renderer(servers[name])
        if name not in existing_servers:
            missing.append(name)
        elif existing_servers[name] != want:
            drifted.append(name)
        merged[name] = want
    updated["mcpServers"] = merged
    before_text = path.read_text(encoding="utf-8") if existed else None
    after_text = json.dumps(updated, indent=2, ensure_ascii=False) + "\n"
    changed = bool(missing or drifted) or not existed
    return {
        "path": str(path),
        "existed": existed,
        "changed": changed,
        "in_sync": existed and not missing and not drifted,
        "missing": missing,
        "drifted": drifted,
        "content": after_text if changed else before_text,
    }


def _plan_codex_target(path: Path, servers: dict[str, dict]):
    try:
        before = path.read_text(encoding="utf-8")
        existed = True
    except FileNotFoundError:
        before = ""
        existed = False
    except OSError as exc:
        raise Problem(f"failed to read {path}: {exc.strerror or exc}") from None
    block = _codex_block(servers)
    has_begin = CODEX_BEGIN in before
    has_end = CODEX_END in before
    if has_begin != has_end or before.count(CODEX_BEGIN) > 1 or before.count(CODEX_END) > 1:
        raise Problem(f"ambiguous Harness MCP block markers in {path}")
    match = CODEX_BLOCK.search(before)
    if match:
        after = before[: match.start()] + block.rstrip("\n") + before[match.end() :]
        if not after.endswith("\n"):
            after += "\n"
        current_block = match.group(0) + "\n"
        in_sync = current_block == block
    else:
        sep = "\n" if before and not before.endswith("\n") else ""
        pad = "\n" if before.strip() else ""
        after = before + sep + pad + block
        in_sync = False
    missing = []
    for name in sorted(servers):
        header = f"[mcp_servers.{_toml_key(name)}]"
        if header not in before:
            missing.append(name)
    drifted = [] if in_sync else [name for name in sorted(servers) if name not in missing]
    return {
        "path": str(path),
        "existed": existed,
        "changed": (not existed) or (after != before),
        "in_sync": existed and in_sync,
        "missing": missing,
        "drifted": drifted,
        "content": after,
    }


def init_manifest(template_path: Path, manifest_path: Path | None = None) -> dict:
    target = manifest_path or default_manifest_path()
    if target.exists():
        return {"status": "exists", "path": str(target)}
    try:
        raw = template_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise Problem(f"failed to read MCP template {template_path}: {exc.strerror or exc}") from None
    _backup_and_write(target, raw, existed=False, mode=0o600)
    return {"status": "created", "path": str(target)}


def _plans(manifest_path: Path | None = None) -> tuple[Path, dict[str, dict], dict[str, dict]]:
    path = manifest_path or default_manifest_path()
    servers = load_manifest(path)
    plans = {
        "claude": _plan_json_target(claude_config_path(), servers, _claude_server_entry),
        "codex": _plan_codex_target(codex_config_path(), servers),
        "gemini": _plan_json_target(gemini_config_path(), servers, _gemini_server_entry, allow_empty=True),
    }
    return path, servers, plans


def status(manifest_path: Path | None = None) -> dict:
    path, servers, plans = _plans(manifest_path)
    targets = {
        cli: {
            "path": plan["path"],
            "in_sync": plan["in_sync"],
            "missing": plan["missing"],
            "drifted": plan["drifted"],
        }
        for cli, plan in plans.items()
    }
    return {
        "manifest": str(path),
        "servers": sorted(servers),
        "in_sync": all(item["in_sync"] for item in targets.values()),
        "targets": targets,
    }


def sync(manifest_path: Path | None = None, *, dry_run: bool = False) -> dict:
    path, servers, plans = _plans(manifest_path)
    results = {}
    for cli, plan in plans.items():
        if not plan["changed"]:
            results[cli] = {"path": plan["path"], "status": "unchanged", "backup": None}
            continue
        if dry_run:
            results[cli] = {
                "path": plan["path"],
                "status": "would-update" if plan["existed"] else "would-create",
                "backup": None,
            }
            continue
        target_path = Path(plan["path"])
        backup = _backup_and_write(target_path, plan["content"], existed=plan["existed"], mode=0o600)
        results[cli] = {
            "path": plan["path"],
            "status": "updated" if plan["existed"] else "created",
            "backup": backup,
        }
    return {
        "manifest": str(path),
        "servers": sorted(servers),
        "dry_run": dry_run,
        "targets": results,
    }
