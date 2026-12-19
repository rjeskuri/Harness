"""Bidirectional 3-CLI command permissions sync across Claude, Codex, and Gemini (agy).

Canonical manifest: ~/.claude/harness/permissions.json (mode 0600).
Targets:
  - Claude Code: ~/.claude/settings.json (`permissions.allow|ask|deny` `Bash(...)` rules)
  - Codex: ~/.codex/rules/harness.rules (`# BEGIN Harness synced permissions` block; imports all `~/.codex/rules/*.rules`)
  - Gemini (agy): ~/.gemini/antigravity-cli/settings.json (`permissions.allow|ask|deny` `command(...)` rules)

Precedence is strictly `deny > ask > allow` so a safety rule can never be downgraded by any CLI.
"""
from __future__ import annotations

import ast
import datetime as dt
import itertools
import json
import os
import re
import shlex
import shutil
import stat
import tempfile
from pathlib import Path

from harness_lib.cli import Problem
from harness_lib.text import harness_home, home

DEFAULT_ALLOW = (
    "git",
    "gh",
    "python3",
    "python",
    "pytest",
    "uv",
    "ruff",
    "npm",
    "npx",
    "node",
    "tsc",
    "sh scripts",
    "scripts/verify.sh",
    "docker info",
    "docker ps",
    "docker logs",
    "docker restart",
    "claude",
    "codex",
    "agy",
    "cmux",
    "ls",
    "cat",
    "head",
    "tail",
    "grep",
    "rg",
    "find",
    "wc",
    "sort",
    "which",
    "pwd",
    "date",
    "mkdir",
    "cp",
    "mv",
    "ln",
    "ps",
    "pgrep",
    "caffeinate",
    "sed",
    "awk",
    "cut",
    "tr",
    "uniq",
    "echo",
    "printf",
    "touch",
    "tee",
    "du",
    "df",
    "lsof",
    "shasum",
    "file",
    "stat",
    "readlink",
    "diff",
    "harness-board",
    "harness-pr",
    "harness-work",
    "harness-red",
    "harness-gpt architect",
    "harness-gpt repo-review",
    "harness-gpt discover",
    "harness-gpt council",
    "harness-gpt release",
    "harness-scaffold",
    "harness-digest",
    "harness-standup",
    "harness-projects",
    "harness-worklog",
    "harness-codex",
    "harness-gemini",
    "harness-mcp",
    "harness-perms",
    "harness-agents",
    "harness-compute",
    "harness-deadcode",
    "harness-runner",
    "az",
    "gcloud --version",
    "gcloud config",
    "gcloud auth list",
    "gcloud projects list",
    "gcloud organizations list",
    "gcloud billing accounts list",
    "gcloud billing accounts describe",
    "gcloud compute instances list",
    "gcloud compute ssh",
    "gcloud compute scp",
    "gcloud resource-manager folders list",
    "ssh",
    "rsync",
)
DEFAULT_ASK = ()
DEFAULT_DENY = (
    "git push --force",
    "git push -f",
    "git push --force-with-lease",
    "gh repo delete",
    "gh release delete",
    "gh secret set",
    "gh secret delete",
    "security add-generic-password",
    "security delete-generic-password",
)
RETIRED_ASK = frozenset({"harness-pr land", "harness-pr autoland", "gh pr merge"})
# Gemini-only allow entries whose safety is enforced per-call by gemini_pretool.py + backup_gate.py
# (agy print mode ignores PreToolUse decision="allow" for BypassSandbox:true unless permissions.allow
# lists the command; unbacked/unsafe invocations are forced to force_ask or deny by gemini_pretool.py).
GEMINI_HOOK_GUARDED_ALLOW = ("rm", "unlink", "rmdir")
GEMINI_HOOK_GUARDED_ALLOW_SET = frozenset(GEMINI_HOOK_GUARDED_ALLOW)

SYNC_BEGIN = "# BEGIN Harness synced permissions"
SYNC_END = "# END Harness synced permissions"
SYNC_BLOCK_RE = re.compile(
    r"^" + re.escape(SYNC_BEGIN) + r"\r?\n.*?^" + re.escape(SYNC_END) + r"(?=\r?\n|\Z)",
    re.MULTILINE | re.DOTALL,
)
CLAUDE_BASH_RE = re.compile(r"^Bash\((.+)\)$")
GEMINI_CMD_RE = re.compile(r"^command\((.+)\)$")


def manifest_path() -> Path:
    return Path(harness_home("permissions.json"))


def claude_settings_path() -> Path:
    return Path(home(".claude", "settings.json"))


def codex_rules_dir() -> Path:
    return Path(os.environ.get("CODEX_HOME") or home(".codex")).expanduser() / "rules"


def codex_rules_path() -> Path:
    return codex_rules_dir() / "harness.rules"


def gemini_settings_path() -> Path:
    return Path(home(".gemini", "antigravity-cli", "settings.json"))


def normalize_pattern(raw: str) -> str | None:
    """Normalize a shell command prefix pattern to canonical space-separated tokens, or None if invalid/unsafe."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or "\n" in text or "\r" in text or "\0" in text:
        return None
    if text.endswith((":*", " *", "/*")):
        text = text[:-2].strip()
    if not text or "*" in text:
        return None
    try:
        tokens = shlex.split(text)
    except ValueError:
        return None
    if not tokens:
        return None
    if any(tok.startswith("/") for tok in tokens):
        return None
    return " ".join(tokens)


def _format_claude(pattern: str) -> str:
    tokens = pattern.split(" ")
    if len(tokens) == 1:
        return f"Bash({tokens[0]}:*)"
    return f"Bash({pattern} *)"


def _format_gemini(pattern: str) -> str:
    return f"command({pattern})"


def _format_codex_rule(pattern: str, decision: str) -> str:
    tokens = shlex.split(pattern)
    literal = json.dumps(tokens, ensure_ascii=False).replace("#", r"\u0023")
    return f'prefix_rule(pattern={literal}, decision="{decision}")'


def _read_json_obj(path: Path, label: str) -> tuple[dict, bool]:
    if not path.exists():
        return {}, False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as err:
        raise Problem(f"failed to read {label} ({path}): {err}") from None
    if not isinstance(data, dict):
        raise Problem(f"{label} ({path}) must be a JSON object")
    return data, True


def _write_atomic(path: Path, data: bytes, *, mode: int | None = None, backup: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        bak = path.with_name(f"{path.name}.bak-{stamp}")
        fd_bak = os.open(bak, os.O_CREAT | os.O_EXCL | os.O_WRONLY, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd_bak, "wb") as dst, path.open("rb") as src:
            shutil.copyfileobj(src, dst)
    fd, tmp = tempfile.mkstemp(prefix=".harness-perms-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            if mode is not None:
                os.fchmod(fh.fileno(), mode)
            elif path.exists():
                os.fchmod(fh.fileno(), stat.S_IMODE(path.stat().st_mode))
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _import_claude(path: Path) -> dict[str, list[str]]:
    data, existed = _read_json_obj(path, "Claude settings")
    found: dict[str, list[str]] = {"allow": [], "ask": [], "deny": []}
    if not existed:
        return found
    perms = data.get("permissions")
    if perms is None:
        return found
    if not isinstance(perms, dict):
        raise Problem(f"Claude settings ({path}): permissions must be a JSON object")
    for bucket in ("allow", "ask", "deny"):
        entries = perms.get(bucket, [])
        if entries is None:
            continue
        if not isinstance(entries, list):
            raise Problem(f"Claude settings ({path}): permissions.{bucket} must be a list")
        for entry in entries:
            if not isinstance(entry, str):
                continue
            match = CLAUDE_BASH_RE.match(entry.strip())
            if not match:
                continue
            norm = normalize_pattern(match.group(1))
            if norm:
                found[bucket].append(norm)
    return found


def _import_gemini(path: Path) -> dict[str, list[str]]:
    data, existed = _read_json_obj(path, "Gemini settings")
    found: dict[str, list[str]] = {"allow": [], "ask": [], "deny": []}
    if not existed:
        return found
    perms = data.get("permissions")
    if perms is None:
        return found
    if not isinstance(perms, dict):
        raise Problem(f"Gemini settings ({path}): permissions must be a JSON object")
    for bucket in ("allow", "ask", "deny"):
        entries = perms.get(bucket, [])
        if entries is None:
            continue
        if not isinstance(entries, list):
            raise Problem(f"Gemini settings ({path}): permissions.{bucket} must be a list")
        for entry in entries:
            if not isinstance(entry, str):
                continue
            match = GEMINI_CMD_RE.match(entry.strip())
            if not match:
                continue
            norm = normalize_pattern(match.group(1))
            if norm:
                if bucket == "allow" and norm in GEMINI_HOOK_GUARDED_ALLOW_SET:
                    continue
                found[bucket].append(norm)
    return found


def _parse_codex_rules_text(text: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {"allow": [], "ask": [], "deny": []}
    decision_map = {"allow": "allow", "prompt": "ask", "forbidden": "deny"}
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return found
    for stmt in tree.body:
        if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
            continue
        call = stmt.value
        if not isinstance(call.func, ast.Name) or call.func.id != "prefix_rule":
            continue
        kwargs = {kw.arg: kw.value for kw in call.keywords}
        if "pattern" not in kwargs or "decision" not in kwargs:
            continue
        try:
            decision = ast.literal_eval(kwargs["decision"])
            pattern = ast.literal_eval(kwargs["pattern"])
        except (ValueError, SyntaxError):
            continue
        bucket = decision_map.get(decision)
        if not bucket or not isinstance(pattern, list):
            continue
        choices = [item if isinstance(item, list) else [item] for item in pattern]
        for combo in itertools.product(*choices):
            if not all(isinstance(tok, str) for tok in combo):
                continue
            norm = normalize_pattern(" ".join(combo))
            if norm:
                found[bucket].append(norm)
    return found


def _import_codex(rules_dir: Path) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {"allow": [], "ask": [], "deny": []}
    if not rules_dir.is_dir():
        return found
    for rule_file in sorted(rules_dir.glob("*.rules")):
        if not rule_file.is_file():
            continue
        try:
            text = rule_file.read_text(encoding="utf-8")
        except OSError as err:
            raise Problem(f"failed to read Codex rules ({rule_file}): {err}") from None
        parsed = _parse_codex_rules_text(text)
        for bucket in ("allow", "ask", "deny"):
            found[bucket].extend(parsed[bucket])
    return found


def _load_manifest(path: Path) -> dict[str, list[str]]:
    data, existed = _read_json_obj(path, "permissions manifest")
    if not existed:
        return {"allow": [], "ask": [], "deny": []}
    out: dict[str, list[str]] = {}
    for bucket in ("allow", "ask", "deny"):
        raw = data.get(bucket, [])
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            raise Problem(f"permissions manifest ({path}): {bucket} must be a list of strings")
        out[bucket] = [n for x in raw if (n := normalize_pattern(x))]
    return out


def merge_rules(*sources: dict[str, list[str]]) -> dict[str, list[str]]:
    """Merge rule dicts with strict precedence `deny > ask > allow`, deduplicated and sorted."""
    deny = set(DEFAULT_DENY)
    ask = set(DEFAULT_ASK)
    allow = set(DEFAULT_ALLOW)
    for src in sources:
        deny.update(src.get("deny", ()))
        ask.update(src.get("ask", ()))
        allow.update(src.get("allow", ()))
    ask -= RETIRED_ASK
    ask -= deny
    allow -= deny
    allow -= ask
    return {
        "allow": sorted(allow),
        "ask": sorted(ask),
        "deny": sorted(deny),
    }


def _plan_claude(path: Path, canonical: dict[str, list[str]]) -> tuple[str, bytes | None]:
    data, existed = _read_json_obj(path, "Claude settings")
    perms = data.get("permissions")
    if perms is None:
        perms = {}
    elif not isinstance(perms, dict):
        raise Problem(f"Claude settings ({path}): permissions must be a JSON object")
    perms = dict(perms)

    deny_set = set(canonical["deny"])
    ask_set = set(canonical["ask"])

    for bucket, patterns in (
        ("allow", canonical["allow"]),
        ("ask", canonical["ask"]),
        ("deny", canonical["deny"]),
    ):
        existing = list(perms.get(bucket) or [])
        kept = []
        seen_norms: set[str] = set()
        for entry in existing:
            if not isinstance(entry, str):
                kept.append(entry)
                continue
            match = CLAUDE_BASH_RE.match(entry.strip())
            if not match:
                kept.append(entry)
                continue
            norm = normalize_pattern(match.group(1))
            if norm is None:
                kept.append(entry)
                continue
            if bucket == "allow" and (norm in deny_set or norm in ask_set):
                continue
            if bucket == "ask" and (norm in deny_set or norm in RETIRED_ASK):
                continue
            if norm in seen_norms:
                continue
            seen_norms.add(norm)
            kept.append(entry)
        for pat in patterns:
            if pat not in seen_norms:
                kept.append(_format_claude(pat))
                seen_norms.add(pat)
        perms[bucket] = kept

    updated = dict(data, permissions=perms)
    rendered = (json.dumps(updated, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    if existed:
        try:
            if path.read_bytes() == rendered:
                return "unchanged", None
        except OSError as err:
            raise Problem(f"failed to read Claude settings ({path}): {err}") from None
        return "updated", rendered
    return "installed", rendered


def _plan_gemini(path: Path, canonical: dict[str, list[str]]) -> tuple[str, bytes | None]:
    data, existed = _read_json_obj(path, "Gemini settings")
    updated = dict(data)
    perms = updated.get("permissions")
    if perms is None:
        perms = {}
    elif not isinstance(perms, dict):
        raise Problem(f"Gemini settings ({path}): permissions must be a JSON object")
    perms = dict(perms)

    deny_set = set(canonical["deny"])
    ask_set = set(canonical["ask"])

    gemini_allow = list(canonical["allow"])
    for pat in GEMINI_HOOK_GUARDED_ALLOW:
        if pat not in deny_set and pat not in ask_set and pat not in gemini_allow:
            gemini_allow.append(pat)

    for bucket, patterns in (
        ("allow", gemini_allow),
        ("ask", canonical["ask"]),
        ("deny", canonical["deny"]),
    ):
        existing = list(perms.get(bucket) or [])
        kept = []
        seen_norms: set[str] = set()
        for entry in existing:
            if not isinstance(entry, str):
                kept.append(entry)
                continue
            match = GEMINI_CMD_RE.match(entry.strip())
            if not match:
                kept.append(entry)
                continue
            norm = normalize_pattern(match.group(1))
            if norm is None:
                kept.append(entry)
                continue
            if bucket == "allow" and (norm in deny_set or norm in ask_set):
                continue
            if bucket == "ask" and (norm in deny_set or norm in RETIRED_ASK):
                continue
            if norm in seen_norms:
                continue
            seen_norms.add(norm)
            kept.append(_format_gemini(norm))
        for pat in patterns:
            if pat not in seen_norms:
                kept.append(_format_gemini(pat))
                seen_norms.add(pat)
        if kept:
            perms[bucket] = kept
        else:
            perms.pop(bucket, None)

    updated["permissions"] = perms
    rendered = (json.dumps(updated, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    if existed:
        try:
            if path.read_bytes() == rendered:
                return "unchanged", None
        except OSError as err:
            raise Problem(f"failed to read Gemini settings ({path}): {err}") from None
        return "updated", rendered
    return "installed", rendered


def _render_codex_block(canonical: dict[str, list[str]]) -> str:
    lines = [
        SYNC_BEGIN,
        "# Managed by harness-perms sync (mirrored with Claude and Gemini).",
    ]
    for pat in canonical["allow"]:
        lines.append(_format_codex_rule(pat, "allow"))
    for pat in canonical["ask"]:
        lines.append(_format_codex_rule(pat, "prompt"))
    for pat in canonical["deny"]:
        lines.append(_format_codex_rule(pat, "forbidden"))
    lines.append(SYNC_END)
    return "\n".join(lines)


def _plan_codex(path: Path, canonical: dict[str, list[str]]) -> tuple[str, bytes | None]:
    existed = path.exists()
    before = path.read_text(encoding="utf-8") if existed else ""
    block = _render_codex_block(canonical)
    if SYNC_BEGIN in before or SYNC_END in before:
        match = SYNC_BLOCK_RE.search(before)
        if before.count(SYNC_BEGIN) != 1 or before.count(SYNC_END) != 1 or match is None:
            raise Problem(f"Codex rules ({path}): ambiguous Harness synced permissions markers")
        after = before[: match.start()] + block + before[match.end() :]
    elif not before:
        after = block + "\n"
    else:
        sep = "\n" if before.endswith("\n") else "\n\n"
        after = before + sep + block + "\n"
    if not after.endswith("\n"):
        after += "\n"
    rendered = after.encode("utf-8")
    if existed and before.encode("utf-8") == rendered:
        return "unchanged", None
    return ("updated" if existed else "installed"), rendered


def compute_canonical() -> dict[str, list[str]]:
    return merge_rules(
        _load_manifest(manifest_path()),
        _import_claude(claude_settings_path()),
        _import_codex(codex_rules_dir()),
        _import_gemini(gemini_settings_path()),
    )


def init_manifest() -> dict:
    canonical = compute_canonical()
    mpath = manifest_path()
    payload = {"version": 1, **canonical}
    raw = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    existed = mpath.exists()
    changed = not existed or mpath.read_bytes() != raw
    if changed:
        _write_atomic(mpath, raw, mode=0o600)
    return {
        "status": "unchanged" if not changed else ("updated" if existed else "installed"),
        "path": str(mpath),
        "counts": {k: len(canonical[k]) for k in ("allow", "ask", "deny")},
    }


def status() -> dict:
    canonical = compute_canonical()
    c_status, _ = _plan_claude(claude_settings_path(), canonical)
    x_status, _ = _plan_codex(codex_rules_path(), canonical)
    g_status, _ = _plan_gemini(gemini_settings_path(), canonical)
    targets = {
        "claude": {"status": "in_sync" if c_status == "unchanged" else c_status, "path": str(claude_settings_path())},
        "codex": {"status": "in_sync" if x_status == "unchanged" else x_status, "path": str(codex_rules_path())},
        "gemini": {"status": "in_sync" if g_status == "unchanged" else g_status, "path": str(gemini_settings_path())},
    }
    in_sync = manifest_path().is_file() and all(t["status"] == "in_sync" for t in targets.values())
    return {
        "in_sync": in_sync,
        "manifest": str(manifest_path()),
        "counts": {k: len(canonical[k]) for k in ("allow", "ask", "deny")},
        "targets": targets,
    }


def sync() -> dict:
    canonical = compute_canonical()
    c_path, x_path, g_path = claude_settings_path(), codex_rules_path(), gemini_settings_path()
    c_status, c_bytes = _plan_claude(c_path, canonical)
    x_status, x_bytes = _plan_codex(x_path, canonical)
    g_status, g_bytes = _plan_gemini(g_path, canonical)

    mpath = manifest_path()
    mpayload = (json.dumps({"version": 1, **canonical}, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    m_existed = mpath.exists()
    m_changed = not m_existed or mpath.read_bytes() != mpayload
    if m_changed:
        _write_atomic(mpath, mpayload, mode=0o600)

    if c_bytes is not None:
        _write_atomic(c_path, c_bytes, backup=True)
    if x_bytes is not None:
        _write_atomic(x_path, x_bytes, backup=True)
    if g_bytes is not None:
        _write_atomic(g_path, g_bytes, backup=True)

    return {
        "manifest": {
            "status": "unchanged" if not m_changed else ("updated" if m_existed else "installed"),
            "path": str(mpath),
        },
        "counts": {k: len(canonical[k]) for k in ("allow", "ask", "deny")},
        "targets": {
            "claude": {"status": c_status, "path": str(c_path)},
            "codex": {"status": x_status, "path": str(x_path)},
            "gemini": {"status": g_status, "path": str(g_path)},
        },
    }
