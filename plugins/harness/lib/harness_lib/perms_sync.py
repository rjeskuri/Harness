"""One shared list of command permissions for Claude, Codex, and Gemini (agy).

Canonical manifest: ~/.claude/harness/permissions.json (mode 0600). It decides what is allowed: allows come from
`DEFAULT_ALLOW` and the manifest only, asks and denies from the manifest and all three tools. An allow the owner wrote
into one tool stays there and is never copied; `allow` and `forget` add and remove a shared one.
Targets:
  - Claude Code: ~/.claude/settings.json (`permissions.allow|ask|deny` `Bash(...)` rules)
  - Codex: ~/.codex/rules/harness.rules (`# BEGIN Harness synced permissions` block; asks and denies are read from all `~/.codex/rules/*.rules`)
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


def _is_claude_prefix(inner: str) -> bool:
    """Whether the text inside `Bash(...)` is a prefix rule; `x y` is exact and `x/*` is a path glob, both narrower."""
    return inner.strip().endswith((":*", " *"))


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


def _read_codex_rules(rules_dir: Path) -> list[tuple[str, str]]:
    """Name and text of every Codex rules file."""
    files = []
    for rule_file in sorted(rules_dir.glob("*.rules")) if rules_dir.is_dir() else ():
        if not rule_file.is_file():
            continue
        try:
            files.append((rule_file.name, rule_file.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError) as err:
            raise Problem(f"failed to read Codex rules ({rule_file}): {err}") from None
    return files


def _import_codex(rules_dir: Path) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {"allow": [], "ask": [], "deny": []}
    for _, text in _read_codex_rules(rules_dir):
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


def _plan_claude(
    path: Path, canonical: dict[str, list[str]], forget: str | None = None
) -> tuple[str, bytes | None]:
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
            if not _is_claude_prefix(match.group(1)):
                kept.append(entry)  # narrower than the prefix rule, so it never stands in for it
                continue
            if bucket == "allow" and norm == forget:
                continue
            if bucket == "ask" and norm in RETIRED_ASK:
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


def _plan_gemini(
    path: Path, canonical: dict[str, list[str]], forget: str | None = None
) -> tuple[str, bytes | None]:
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
            if bucket == "allow" and (norm in deny_set or norm in ask_set or norm == forget):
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


def compute_canonical(manifest: dict[str, list[str]] | None = None) -> dict[str, list[str]]:
    """The shared rules: allows from the defaults and the manifest only, asks and denies from every tool as well."""
    tools = (
        _import_claude(claude_settings_path()),
        _import_codex(codex_rules_dir()),
        _import_gemini(gemini_settings_path()),
    )
    return merge_rules(
        _load_manifest(manifest_path()) if manifest is None else manifest,
        *({"ask": found["ask"], "deny": found["deny"]} for found in tools),
    )


def _own_allows(shared: list[str]) -> dict[str, list[dict[str, str]]]:
    """Per tool, the command allows that are not in the shared list: `entry` as the tool spells it, `rule` its prefix."""
    own: dict[str, list[dict[str, str]]] = {"claude": [], "codex": [], "gemini": []}
    for tool, path, label, pattern in (
        ("claude", claude_settings_path(), "Claude settings", CLAUDE_BASH_RE),
        ("gemini", gemini_settings_path(), "Gemini settings", GEMINI_CMD_RE),
    ):
        data, _ = _read_json_obj(path, label)
        for entry in (data.get("permissions") or {}).get("allow") or []:
            match = pattern.match(entry.strip()) if isinstance(entry, str) else None
            if not match:
                continue
            rule = normalize_pattern(match.group(1)) or ""
            if rule in shared or (tool == "gemini" and rule in GEMINI_HOOK_GUARDED_ALLOW_SET):
                continue
            own[tool].append({"entry": entry, "rule": rule})
    for name, text in _read_codex_rules(codex_rules_dir()):
        if name == codex_rules_path().name:
            text = SYNC_BLOCK_RE.sub("", text)
        for rule in _parse_codex_rules_text(text)["allow"]:
            if rule not in shared:
                own["codex"].append({"entry": f"{rule} ({name})", "rule": rule})
    return own


def _render_manifest(canonical: dict[str, list[str]]) -> bytes:
    return (json.dumps({"version": 1, **canonical}, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def init_manifest() -> dict:
    canonical = compute_canonical()
    mpath = manifest_path()
    raw = _render_manifest(canonical)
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
    own = _own_allows(canonical["allow"])
    return {
        "in_sync": in_sync,
        "manifest": str(manifest_path()),
        "counts": {k: len(canonical[k]) for k in ("allow", "ask", "deny")},
        "targets": targets,
        "unshared_allow": {tool: [row["entry"] for row in rows] for tool, rows in own.items()},
    }


def _apply(canonical: dict[str, list[str]], forget: str | None = None) -> dict:
    """Plan the manifest and the three files, then write them; a file that cannot be planned stops every write."""
    c_path, x_path, g_path = claude_settings_path(), codex_rules_path(), gemini_settings_path()
    c_status, c_bytes = _plan_claude(c_path, canonical, forget)
    x_status, x_bytes = _plan_codex(x_path, canonical)
    g_status, g_bytes = _plan_gemini(g_path, canonical, forget)

    mpath = manifest_path()
    mpayload = _render_manifest(canonical)
    m_existed = mpath.exists()
    m_changed = not m_existed or mpath.read_bytes() != mpayload
    # A forget writes the manifest last: if a write fails before it, the rule is still shared and forget can run again.
    if m_changed and forget is None:
        _write_atomic(mpath, mpayload, mode=0o600)
    for path, data in ((c_path, c_bytes), (x_path, x_bytes), (g_path, g_bytes)):
        if data is not None:
            _write_atomic(path, data, backup=True)
    if m_changed and forget is not None:
        _write_atomic(mpath, mpayload, mode=0o600)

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


def sync() -> dict:
    return _apply(compute_canonical())


def _command_prefix(raw: str) -> str:
    """The prefix named on the command line, or a Problem: a guess here could share more than the owner typed."""
    text = raw.strip()
    if CLAUDE_BASH_RE.match(text) or GEMINI_CMD_RE.match(text):
        raise Problem(f"`{raw}` is one tool's entry: give the command prefix alone, such as `make lint`")
    rule = None if text.endswith("/*") else normalize_pattern(text)
    if rule is None:
        raise Problem(f"`{raw}` is not a command prefix: give whole words, no wildcard or absolute path")
    return rule


def _refuse_ask_or_deny(rule: str, canonical: dict[str, list[str]], command: str) -> None:
    for bucket in ("deny", "ask"):
        for strict in canonical[bucket]:
            if rule == strict or (command == "allow" and rule.startswith(strict + " ")):
                raise Problem(f"`{rule}` falls under the {bucket} rule `{strict}`, which {command} never changes")


def allow(raw: str) -> dict:
    """Add a prefix to the shared list and sync it to the three tools."""
    rule = _command_prefix(raw)
    manifest = _load_manifest(manifest_path())
    canonical = compute_canonical(manifest)
    _refuse_ask_or_deny(rule, canonical, "allow")
    already = rule in canonical["allow"]
    manifest["allow"].append(rule)
    return {"rule": rule, "already_shared": already, **_apply(compute_canonical(manifest))}


def forget(raw: str) -> dict:
    """Remove a shared prefix from the manifest and the three files; the owner's own entries stay and are named."""
    rule = _command_prefix(raw)
    if rule in DEFAULT_ALLOW:
        raise Problem(f"`{rule}` is a default rule of the harness (DEFAULT_ALLOW): every sync writes it back")
    manifest = _load_manifest(manifest_path())
    canonical = compute_canonical(manifest)
    _refuse_ask_or_deny(rule, canonical, "forget")
    shared = rule in manifest["allow"]
    result: dict = {"rule": rule, "forgotten": shared}
    if shared:
        manifest["allow"] = [r for r in manifest["allow"] if r != rule]
        canonical = compute_canonical(manifest)
        result.update(_apply(canonical, forget=rule))
    held = _own_allows(canonical["allow"])
    result["still_allowed"] = {tool: [r["entry"] for r in rows if r["rule"] == rule] for tool, rows in held.items()}
    result["gemini_hook_guarded"] = rule in GEMINI_HOOK_GUARDED_ALLOW_SET
    return result
