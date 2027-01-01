"""One shared list of command permissions for Claude, Codex, and Gemini (agy).

Canonical manifest: ~/.claude/harness/permissions.json (mode 0600). It decides what is allowed: allows come from
`DEFAULT_ALLOW` and the manifest only, asks and denies from the manifest and all three tools. An allow the owner wrote
into one tool stays there and is never copied; `allow` and `forget` add and remove a shared one.
A rule for every tool is plain words with the tool's own wildcard (`Entry.rule`). Any other command entry stays in its
own file as written, and only the plain form of a rule stands in for it (`Entry.plain`).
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
from typing import NamedTuple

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
    "harness-bugs",
    "harness-golden",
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
    "harness-perms report",
    "harness-perms status",
    "harness-perms sync",
    "harness-agents",
    "harness-compute",
    "harness-deadcode",
    "harness-manager list",
    "harness-manager show",
    "harness-runner",
    "az",
    "gcloud --version",
    "gcloud config",
    "gcloud auth list",
    "gcloud projects list",
    "gcloud organizations list",
    "gcloud billing accounts list",
    "gcloud billing accounts describe",
    "gcloud billing projects list",
    "gcloud billing projects describe",
    "gcloud compute instances list",
    "gcloud compute instances describe",
    "gcloud compute instances get-serial-port-output",
    "gcloud compute images list",
    "gcloud compute firewall-rules list",
    "gcloud compute firewall-rules describe",
    "gcloud compute ssh",
    "gcloud compute scp",
    "gcloud storage ls",
    "gcloud storage buckets list",
    "gcloud resource-manager folders list",
    "ssh",
    "rsync",
)
# `harness-perms allow` widens all three tools, so the owner is always asked first. The second rule is the same command
# by its path inside the Harness checkout.
DEFAULT_ASK = (
    "harness-perms allow",
    "plugins/harness/bin/harness-perms allow",
)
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
# Rules the harness no longer gives: `sync` takes them out again. Each list covers its own kind only, so an ask or deny
# with the words of a retired allow stays.
RETIRED_ALLOW = frozenset({
    "harness-perms",
    "harness-manager",
})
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
BUCKETS = ("allow", "ask", "deny")
# Per tool, the name around a command entry and the endings of a prefix rule (Gemini's ` *` is the form before #771).
FORMS = {"claude": ("Bash", (" *", ":*")), "gemini": ("command", (" *", ""))}
ONE_TOOL_FORM_RE = re.compile(r"\s*(?:Bash|command)\(")
# A word every tool reads alike: no star, no absolute path, and no blank, quote, backslash, shell operator or
# parenthesis inside it.
PLAIN_WORD_RE = re.compile(r"(?!/)[^\s*'\"\\\0&|;<>()`]+")


class Entry(NamedTuple):
    """One command entry of a tool's own file."""

    tool: str
    bucket: str
    text: str  # as its owner wrote it; for Codex, the words of the pattern
    path: Path
    rule: str | None  # its words as a prefix rule for every tool, or None: only this tool can hold the entry
    start: str  # what every command it matches starts with, see `_start`
    exact: bool  # it matches its own words alone, with nothing after them
    plain: bool  # its text is the plain form of `rule`, so it stands in for that rule

    @property
    def retired(self) -> bool:
        """The harness's own copy of a rule it no longer gives, which `sync` takes out."""
        return self.plain and self.rule in {"allow": RETIRED_ALLOW, "ask": RETIRED_ASK}.get(self.bucket, ())

    def allows(self, rule: str) -> bool:
        return self.start.strip() == rule if self.exact else _falls_under(rule, self.start)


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


def _join_words(words) -> str | None:
    """`words` as one rule that every tool can hold, or None."""
    return " ".join(words) if words and all(PLAIN_WORD_RE.fullmatch(word) for word in words) else None


def _parse_rule(text: str) -> str | None:
    """The words of `text` as one rule, quotes and repeated blanks resolved, or None when no rule says the same."""
    if re.search(r"[\r\n]", text.strip()):
        return None
    try:
        return _join_words(shlex.split(text))
    except ValueError:
        return None


def _start(text: str) -> str:
    """The text before the first wildcard, without quotes and repeated blanks."""
    literal = re.split(r":?\*", text, maxsplit=1)[0]
    return re.sub(r"\s+", " ", re.sub(r"[\"'\\]", "", literal)).lstrip()


def _falls_under(rule: str, start: str) -> bool:
    return f"{rule} ".startswith(start)


def covers(rule: str, prefix: str) -> bool:
    """Whether the prefix rule `rule` covers `prefix`, by whole words: `make` covers `make check`, never `makefile`."""
    return _falls_under(prefix, f"{rule} ")


def _read_entry(tool: str, bucket: str, text: object, path: Path) -> Entry | None:
    """An entry of Claude's or Gemini's file, or None when it is not about a command."""
    name, endings = FORMS[tool]
    match = re.fullmatch(rf"{name}(?:\((.*)\))?", text.strip(), re.DOTALL) if isinstance(text, str) else None
    if not match:
        return None
    inner = match.group(1) or "*"  # the bare name means every command
    ending = next((end for end in endings if inner.endswith(end)), None)
    words = inner if ending is None else inner[: len(inner) - len(ending)]
    exact = ending is None and "*" not in inner
    rule = _parse_rule(words)
    plain = rule is not None and ending is not None and text == f"{name}({rule}{ending})"
    return Entry(tool, bucket, text, path, rule, _start(words if exact else f"{words} "), exact, plain)


def _format_claude(pattern: str) -> str:
    tokens = pattern.split(" ")
    if len(tokens) == 1:
        return f"Bash({tokens[0]}:*)"
    return f"Bash({pattern} *)"


def _format_gemini(pattern: str) -> str:
    return f"command({pattern})"


def _format_codex_rule(pattern: str, decision: str) -> str:
    literal = json.dumps(pattern.split(" "), ensure_ascii=False).replace("#", r"\u0023")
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


def _parse_codex_rules_text(text: str, path: Path) -> list[Entry]:
    found: list[Entry] = []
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
            if not combo or not all(isinstance(tok, str) for tok in combo):
                continue
            start = _start(" ".join(combo) + " ")
            found.append(Entry("codex", bucket, shlex.join(combo), path, _join_words(combo), start, False, False))
    return found


def _codex_entries() -> list[Entry]:
    """The rules of every Codex rules file, without the allows of the synced block, which are the harness's own."""
    found: list[Entry] = []
    rules_dir = codex_rules_dir()
    for path in sorted(rules_dir.glob("*.rules")) if rules_dir.is_dir() else ():
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as err:
            raise Problem(f"failed to read Codex rules ({path}): {err}") from None
        own = SYNC_BLOCK_RE.sub("", text) if path == codex_rules_path() else text
        found.extend(e for e in _parse_codex_rules_text(own, path) if e.bucket == "allow")
        found.extend(e for e in _parse_codex_rules_text(text, path) if e.bucket != "allow")
    return found


def _tool_entries() -> list[Entry]:
    """Every command entry in the three tools' own files."""
    found = _codex_entries()
    for tool, path, label in (
        ("claude", claude_settings_path(), "Claude settings"),
        ("gemini", gemini_settings_path(), "Gemini settings"),
    ):
        data, _ = _read_json_obj(path, label)
        perms = data.get("permissions")
        if perms is None:
            continue
        if not isinstance(perms, dict):
            raise Problem(f"{label} ({path}): permissions must be a JSON object")
        for bucket in BUCKETS:
            entries = perms.get(bucket)
            if entries is None:
                continue
            if not isinstance(entries, list):
                raise Problem(f"{label} ({path}): permissions.{bucket} must be a list")
            found.extend(e for text in entries if (e := _read_entry(tool, bucket, text, path)))
    return found


def _by_tool(entries: list[Entry]) -> dict[str, list[str]]:
    """The entries as the output names them, per tool; a Codex rule with its file."""
    named: dict[str, list[str]] = {"claude": [], "codex": [], "gemini": []}
    for e in entries:
        named[e.tool].append(f"{e.text} ({e.path.name})" if e.tool == "codex" else e.text)
    return named


def _load_manifest(path: Path) -> dict[str, list[str]]:
    """The rules of the shared list; any other entry stops the command, or the next write would lose it."""
    data, _ = _read_json_obj(path, "permissions manifest")
    out: dict[str, list[str]] = {bucket: [] for bucket in BUCKETS}
    unreadable = []
    for bucket in BUCKETS:
        raw = data.get(bucket, [])
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            raise Problem(f"permissions manifest ({path}): {bucket} must be a list of strings")
        for text in raw:
            rule = _parse_rule(re.sub(r"[ :]\*$", "", text))
            if rule is None:
                unreadable.append(f"{bucket} `{text}`")
            else:
                out[bucket].append(rule)
    if unreadable:
        raise Problem(
            f"permissions manifest ({path}): not a command prefix of plain words: {', '.join(unreadable)}; "
            "correct or remove it there, nothing was changed"
        )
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
    allow -= RETIRED_ALLOW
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
            read = _read_entry("claude", bucket, entry, path)
            if read is None or not read.plain:
                kept.append(entry)  # it stays as written and never stands in for a rule
                continue
            norm = read.rule
            if read.retired or (bucket == "allow" and (norm in deny_set or norm in ask_set or norm == forget)):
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
            read = _read_entry("gemini", bucket, entry, path)
            if read is None or not read.plain:
                kept.append(entry)  # it stays as written and never stands in for a rule
                continue
            norm = read.rule
            if read.retired or (bucket == "allow" and (norm in deny_set or norm in ask_set or norm == forget)):
                continue
            if bucket == "ask" and norm in deny_set:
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
    entries = _tool_entries()
    return merge_rules(
        _load_manifest(manifest_path()) if manifest is None else manifest,
        {bucket: [e.rule for e in entries if e.bucket == bucket and e.rule] for bucket in ("ask", "deny")},
    )


def _render_manifest(canonical: dict[str, list[str]]) -> bytes:
    data, _ = _read_json_obj(manifest_path(), "permissions manifest")
    return (json.dumps({"version": 1, **data, **canonical}, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def init_manifest() -> dict:
    canonical = compute_canonical()
    mpath = manifest_path()
    raw = _render_manifest(canonical)
    existed = mpath.exists()
    changed = not existed or mpath.read_bytes() != raw
    if changed:
        _write_atomic(mpath, raw, mode=0o600, backup=True)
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
    entries = _tool_entries()
    unshared = [
        e
        for e in entries
        if e.bucket == "allow"
        and e.rule not in canonical["allow"]
        and not e.retired
        and not (e.tool == "gemini" and e.rule in GEMINI_HOOK_GUARDED_ALLOW_SET)
    ]
    return {
        "in_sync": in_sync,
        "manifest": str(manifest_path()),
        "counts": {k: len(canonical[k]) for k in ("allow", "ask", "deny")},
        "targets": targets,
        "unshared_allow": _by_tool(unshared),
        "one_tool_only": {
            bucket: _by_tool([e for e in entries if e.bucket == bucket and e.rule is None]) for bucket in ("ask", "deny")
        },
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
        _write_atomic(mpath, mpayload, mode=0o600, backup=True)
    for path, data in ((c_path, c_bytes), (x_path, x_bytes), (g_path, g_bytes)):
        if data is not None:
            _write_atomic(path, data, backup=True)
    if m_changed and forget is not None:
        _write_atomic(mpath, mpayload, mode=0o600, backup=True)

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
    if ONE_TOOL_FORM_RE.match(raw):
        raise Problem(f"`{raw}` is one tool's entry: give the command prefix alone, such as `make lint`")
    rule = _parse_rule(raw)
    if rule is None:
        raise Problem(
            f"`{raw}` is not a command prefix: give the whole words of one command, no wildcard, absolute path, "
            "shell operator, parenthesis or word that needs quotes"
        )
    return rule


def _refuse_ask_or_deny(rule: str, canonical: dict[str, list[str]], command: str) -> None:
    for bucket in ("deny", "ask"):
        for strict in canonical[bucket]:
            if rule == strict or (command == "allow" and covers(strict, rule)):
                raise Problem(f"`{rule}` falls under the {bucket} rule `{strict}`, which {command} never changes")


def allow(raw: str) -> dict:
    """Add a prefix to the shared list and sync it to the three tools."""
    rule = _command_prefix(raw)
    if rule in RETIRED_ALLOW:
        raise Problem(f"`{rule}` is a retired rule of the harness (RETIRED_ALLOW): every sync takes it out again")
    manifest = _load_manifest(manifest_path())
    canonical = compute_canonical(manifest)
    _refuse_ask_or_deny(rule, canonical, "allow")
    for e in _tool_entries():
        if e.bucket != "allow" and e.rule is None and (_falls_under(rule, e.start) or covers(rule, e.start)):
            raise Problem(
                f"`{rule}` may cover commands of the {e.bucket} entry `{e.text}` in {e.path}, "
                "which the other tools cannot hold; nothing was changed"
            )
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
    guarded = [r for r in GEMINI_HOOK_GUARDED_ALLOW if r not in canonical["ask"] and r not in canonical["deny"]]
    # A plain entry of a shared rule, or of a guarded remover in Gemini, is the harness's own copy: that rule names it.
    copies = {"claude": canonical["allow"], "gemini": [*canonical["allow"], *guarded]}
    own = [
        e
        for e in _tool_entries()
        if e.bucket == "allow" and e.allows(rule) and not (e.plain and e.rule in copies[e.tool])
    ]
    wider = [r for r in canonical["allow"] if covers(r, rule)]
    result["still_allowed"] = {
        "shared": [r for r in wider if r not in DEFAULT_ALLOW],
        "default": [r for r in wider if r in DEFAULT_ALLOW],
        **_by_tool(own),
    }
    result["gemini_hook_guarded"] = [r for r in guarded if covers(r, rule)]
    return result
