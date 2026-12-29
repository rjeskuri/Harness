"""Cross-CLI approval prompt telemetry and diagnosis (#810, #850).

Appends redacted permission/approval prompt events from Claude, Codex, and Gemini (agy)
to `~/.claude/harness/prompts/events.jsonl`, provides a lightweight transcript scanner
for CLI-native sandbox/auto-mode prompts, and reports how often a person was asked, by project
and command. Guard refusals are only totalled, and nothing here proposes allowing a command.

Standard library only; Python 3.9+ compatible.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shlex
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Iterable

from harness_lib.azure_compute import redact as redact_azure
from harness_lib.perms_sync import DEFAULT_ALLOW, DEFAULT_DENY
from harness_lib.text import harness_home, now_iso, parse_iso

MAX_LOG_BYTES = 2 * 1024 * 1024  # 2 MiB rotation threshold
MAX_CMD_CHARS = 500
MAX_REASON_CHARS = 300

_TOKEN_RE = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9_-]{12,}"
    r"|gh[pousr]_[A-Za-z0-9_]{10,}"
    r"|github_pat_[A-Za-z0-9_]{12,}"
    r"|AIza[A-Za-z0-9_-]{16,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r")"
)
_BEARER_RE = re.compile(r"(\bBearer\s+)[^\s'\"\\]+", re.IGNORECASE)
_URL_CRED_RE = re.compile(r"(https?://[^/\s:@'\"\\]+:)([^/\s@'\"\\]+)(@)", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"(\b[A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH_KEY|PRIVATE_KEY|ACCESS_KEY)\s*=\s*)"
    r"(?:'[^']*'|\"[^\"]*\"|[^\s;]+)",
    re.IGNORECASE,
)
_FLAG_SECRET_RE = re.compile(
    r"(--(?:token|password|passwd|secret|api-key|auth-token)(?:=|\s+))(?:'[^']*'|\"[^\"]*\"|\S+)",
    re.IGNORECASE,
)
_PRIVKEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")

_SUBCOMMAND_BINS = frozenset({
    "git", "gh", "docker", "az", "gcloud", "uv", "npm", "npx", "pip", "pip3",
    "harness-board", "harness-pr", "harness-work", "harness-red", "harness-gpt",
    "harness-scaffold", "harness-codex", "harness-gemini", "harness-mcp",
    "harness-perms", "harness-compute", "harness-deadcode", "harness-worklog",
    "security", "launchctl", "systemctl", "kubectl", "terraform",
})
_WRAPPER_BINS = frozenset({"env", "sudo", "xargs", "timeout", "eval"})
_METACHAR_FLAGS = frozenset({
    "chain_and", "chain_semi", "chain_or", "pipe", "cmd_subst", "var_expand",
    "brace_expand", "leading_cd", "wrapper_bin",
})

# Patterns corresponding to the 3 ask-first boundaries (never recommended for auto-allow):
# 1) deleting backups or history, 2) money or outside messages, 3) credentials/secrets/auth.
_ASK_FIRST_PATTERNS = (
    re.compile(r"\bgit\s+push\b.*(?:\s--force\b|\s-f\b|\s--force-with-lease\b)", re.IGNORECASE),
    re.compile(r"\bgit\s+(?:filter-repo|filter-branch)\b", re.IGNORECASE),
    re.compile(r"\bgh\s+(?:repo|release)\s+delete\b", re.IGNORECASE),
    re.compile(r"\bgh\s+(?:secret|auth)\b", re.IGNORECASE),
    re.compile(r"\bsecurity\s+(?:add|delete|find)-generic-password\b", re.IGNORECASE),
    re.compile(r"\bharness-work\s+backup\b.*\b(?:delete|rm|prune|clear)\b", re.IGNORECASE),
    re.compile(r"\brm\b.*(?:harness/backups|harness-backups)", re.IGNORECASE),
    re.compile(r"\b(?:ssh-keygen|az\s+keyvault|az\s+login|aws\s+iam|op\s+signin)\b", re.IGNORECASE),
    re.compile(r"\b(?:sendmail|mailx?|npm\s+publish|twine\s+upload)\b", re.IGNORECASE),
    re.compile(r"\b(?:stripe|twilio|sendgrid|salesforce|jotform)\b.*\b(?:delete|charge|pay|send)\b", re.IGNORECASE),
    re.compile(r"\baz\s+vm\s+(?:create|delete)\b", re.IGNORECASE),
    re.compile(r"\bgcloud\s+(?:projects\s+(?:create|delete)|billing\s+projects\s+(?:link|unlink)|iam\b|auth\s+login\b|secrets\b)", re.IGNORECASE),
)

_ALLOW_PREFIXES = tuple(sorted(DEFAULT_ALLOW, key=len, reverse=True))
_DENY_PREFIXES = tuple(sorted(DEFAULT_DENY, key=len, reverse=True))
_SHELL_TOOLS = frozenset({"bash", "run_command", "exec_command", "shell", "command"})
_CANARY_PATH_MARKERS = ("/harness-gemini-canary-", "/harness-codex-canary-")
_CANARY_FIXTURE_REPOS = frozenset({"fixture", "worktree"})
# `harness-codex check` rows logged before it turned the log off: its scratch folder is the repo, or
# (the live turn, in the checkout that is checked) holds the marker file the command writes.
_SELF_TEST_REPO_RE = re.compile(r"harness-codex-(?:canary-)?[a-z0-9_]{8}")
_SELF_TEST_MARKER_RE = re.compile(r"/harness-codex-[a-z0-9_]{8}/(?:shell|patch)-check\.txt\b")


def log_path(path: str | os.PathLike[str] | None = None) -> Path:
    """Path to the append-only redacted prompt telemetry JSONL file."""
    if path is not None:
        return Path(path)
    return Path(harness_home("prompts", "events.jsonl"))


def redact_text(text: Any, *, max_chars: int | None = None) -> str:
    """Scrub secrets, tokens, URL passwords, UUIDs, and IPv4 addresses before persistence."""
    cleaned = str(text or "")
    cleaned = _PRIVKEY_RE.sub("<redacted-key>", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1<redacted-secret>", cleaned)
    cleaned = _FLAG_SECRET_RE.sub(r"\1<redacted-secret>", cleaned)
    cleaned = _URL_CRED_RE.sub(r"\1<redacted-secret>\3", cleaned)
    cleaned = _BEARER_RE.sub(r"\1<redacted-secret>", cleaned)
    cleaned = _TOKEN_RE.sub("<redacted-secret>", cleaned)
    cleaned = redact_azure(cleaned)
    cleaned = " ".join(cleaned.split())
    if max_chars is not None and len(cleaned) > max_chars:
        return cleaned[: max_chars - 1] + "…"
    return cleaned


def _extract_primary_segment(command: str) -> str:
    """Pick the primary non-cd segment of a chained shell command for prefix classification."""
    segments = [s.strip() for s in re.split(r"(?:&&|\|\||;|\n)", command) if s.strip()]
    for seg in segments:
        first = seg.split(None, 1)[0] if seg.split() else ""
        if first != "cd":
            return seg
    return segments[0] if segments else ""


def analyze_command(command: str) -> tuple[str, list[str]]:
    """Return `(normalized_prefix, sorted_shape_flags)` for a shell command string."""
    cmd = str(command or "").strip()
    if not cmd:
        return "", []

    flags: set[str] = set()
    if "&&" in cmd:
        flags.add("chain_and")
    if "||" in cmd:
        flags.add("chain_or")
    if ";" in cmd:
        flags.add("chain_semi")
    if re.search(r"(?<!\|)\|(?!\|)", cmd):
        flags.add("pipe")
    if "$(" in cmd or "`" in cmd:
        flags.add("cmd_subst")
    if re.search(r"\$[A-Za-z_{]", cmd):
        flags.add("var_expand")
    if re.search(r"\{[^{}\s,]+,[^{}\s]+\}", cmd):
        flags.add("brace_expand")
    if re.match(r"^\s*cd\s+", cmd):
        flags.add("leading_cd")

    primary = _extract_primary_segment(cmd)
    if "|" in primary:
        primary = primary.split("|", 1)[0].strip()

    try:
        tokens = shlex.split(primary)
    except ValueError:
        tokens = primary.split()

    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    while idx < len(tokens) and os.path.basename(tokens[idx]) in _WRAPPER_BINS:
        flags.add("wrapper_bin")
        idx += 1
        while idx < len(tokens) and (tokens[idx].startswith("-") or _ENV_ASSIGN_RE.match(tokens[idx])):
            idx += 1

    if idx >= len(tokens):
        return "", sorted(flags)

    bin_token = tokens[idx]
    binary = os.path.basename(bin_token)
    if "/" in bin_token and not bin_token.startswith(("scripts/", "./scripts/")):
        flags.add("abs_bin_path")

    # Detect SSH / remote Linux VM commands.
    if binary in ("ssh", "scp") or (binary == "rsync" and any(":" in t for t in tokens[idx + 1 :])):
        flags.add("ssh_vm")
    elif binary == "az" and len(tokens) > idx + 1 and tokens[idx + 1] == "vm":
        flags.add("ssh_vm")

    # Detect references to paths outside a standard relative workspace.
    if any(
        t.startswith(("~/", "/Users/", "/home/", "/etc/", "/var/", "/opt/"))
        for t in tokens[idx + 1 :]
    ):
        flags.add("outside_workspace")

    # Build normalized prefix (binary + optional subcommand).
    sub = ""
    if binary in _SUBCOMMAND_BINS:
        for tok in tokens[idx + 1 :]:
            if tok.startswith("-"):
                continue
            if re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", tok):
                sub = tok
            break
    elif binary == "sh" and len(tokens) > idx + 1 and tokens[idx + 1].startswith("scripts/"):
        sub = "scripts"

    prefix = f"{binary} {sub}".strip() if sub else binary
    return prefix, sorted(flags)


def is_ask_first(command: str, prefix: str = "") -> bool:
    """True iff the command falls under one of the 3 owner-only ask-first safety boundaries."""
    text = f"{command} {prefix}".strip()
    if not text:
        return False
    for deny_rule in _DENY_PREFIXES:
        if prefix == deny_rule or prefix.startswith(deny_rule + " "):
            return True
    return any(pat.search(text) for pat in _ASK_FIRST_PATTERNS)


def _prefix_in_default_allow(prefix: str) -> bool:
    if not prefix:
        return False
    base = prefix.split()[0]
    for rule in _ALLOW_PREFIXES:
        if prefix == rule or prefix.startswith(rule + " ") or base == rule:
            return True
    return False


def _user_allow_prefixes() -> tuple[str, ...]:
    """Optional synced allow prefixes from ~/.claude/harness/permissions.json."""
    try:
        data = json.loads(Path(harness_home("permissions.json")).read_text(encoding="utf-8"))
        allow = data.get("allow") if isinstance(data, dict) else None
        if isinstance(allow, list):
            return tuple(sorted({str(x).strip() for x in allow if isinstance(x, str) and x.strip()}, key=len, reverse=True))
    except (OSError, ValueError):
        pass
    return ()


def is_auto_allowed(command: str) -> bool:
    """True when `command` is a clean, non-ask-first, non-SSH, non-chained command whose prefix is already
    auto-allowed (in DEFAULT_ALLOW or synced permissions.json)."""
    prefix, flags = analyze_command(command)
    if not prefix or is_ask_first(command, prefix):
        return False
    if set(flags) & (_METACHAR_FLAGS | {"ssh_vm", "abs_bin_path"}):
        return False
    if _prefix_in_default_allow(prefix):
        return True
    base = prefix.split()[0]
    for rule in _user_allow_prefixes():
        if prefix == rule or prefix.startswith(rule + " ") or base == rule:
            return True
    return False


def _logging_disabled(cwd: str = "") -> bool:
    flag = os.environ.get("HARNESS_PROMPT_LOG", "").strip().lower()
    if flag in ("0", "false", "off"):
        return True
    norm_cwd = str(cwd or "").replace("\\", "/")
    return any(marker in norm_cwd for marker in _CANARY_PATH_MARKERS)


def _is_guard_refusal(ev: dict[str, Any]) -> bool:
    """True when a guard refused the call and nobody was asked. The Codex adapter turns "ask" into a denial."""
    source = ev.get("source")
    return source == "pretool_deny" or (source == "pretool_ask" and ev.get("cli") == "codex")


def _is_noisy_event(ev: dict[str, Any]) -> bool:
    repo = str(ev.get("repo") or "")
    source = str(ev.get("source") or "")
    if _is_guard_refusal(ev) and (
        _SELF_TEST_REPO_RE.fullmatch(repo) or _SELF_TEST_MARKER_RE.search(str(ev.get("redacted_command") or ""))
    ):
        return True
    if repo in _CANARY_FIXTURE_REPOS and source in ("pretool_deny", "pretool_ask"):
        return True
    if source == "sandbox_bypass" and is_auto_allowed(str(ev.get("redacted_command") or "")):
        return True
    return False


def _repo_name(repo: str, cwd: str) -> str:
    if repo:
        return repo
    if cwd:
        try:
            p = Path(cwd).resolve()
            # Walk up out of .claude/worktrees/<slug> to name the parent repository cleanly.
            parts = p.parts
            if ".claude" in parts:
                idx = parts.index(".claude")
                if idx > 0:
                    return parts[idx - 1]
            return p.name
        except OSError:
            return Path(cwd).name
    return "unknown"


def _rotate_if_needed(target: Path) -> None:
    try:
        if target.is_file() and target.stat().st_size >= MAX_LOG_BYTES:
            backup = target.with_name(target.name + ".1")
            os.replace(target, backup)
    except OSError:
        pass


def record_prompt(
    cli: str,
    *,
    repo: str = "",
    cwd: str = "",
    session_id: str = "",
    source: str = "pretool_ask",
    tool: str = "Bash",
    command: str = "",
    reason: str = "",
    ts: str | None = None,
    path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Redact and append one approval-prompt event to `events.jsonl`."""
    if _logging_disabled(cwd):
        return {}
    if source == "sandbox_bypass" and is_auto_allowed(command):
        return {}
    prefix, shape_flags = analyze_command(command)
    ask_first = is_ask_first(command, prefix)
    redacted_cmd = redact_text(command, max_chars=MAX_CMD_CHARS)
    redacted_reason = redact_text(reason, max_chars=MAX_REASON_CHARS)
    entry: dict[str, Any] = {
        "ts": ts or now_iso(),
        "cli": str(cli or "unknown").lower(),
        "repo": _repo_name(repo, cwd),
        "session_id": str(session_id or ""),
        "source": str(source or "pretool_ask"),
        "tool": str(tool or "Bash"),
        "prefix": prefix,
        "shape_flags": shape_flags,
        "ask_first": ask_first,
        "redacted_command": redacted_cmd,
        "reason": redacted_reason,
    }
    target = log_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass
    _rotate_if_needed(target)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    existed = target.exists()
    with target.open("a", encoding="utf-8") as fh:
        fh.write(line)
    if not existed:
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    return entry


def record_prompt_safe(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
    """Fail-open wrapper around `record_prompt` for hooks."""
    try:
        return record_prompt(*args, **kwargs)
    except Exception:
        return None


def _last_cmd_file(cwd: str, session_id: str) -> Path:
    key_src = os.path.normcase(os.path.realpath(cwd or os.getcwd())).encode("utf-8", "surrogateescape")
    repo_hash = hashlib.sha1(key_src).hexdigest()[:12]
    safe_sess = re.sub(r"[^A-Za-z0-9._-]", "_", str(session_id or "nosession"))
    tmp_root = os.environ.get("TMPDIR") or tempfile.gettempdir()
    return Path(tmp_root) / "claude-harness" / repo_hash / f"last-cmd-{safe_sess}.json"


def remember_last_command(cwd: str, session_id: str, command: str, tool: str = "Bash") -> None:
    """Remember a session's latest redacted command in `$TMPDIR/claude-harness/` for Notification correlation."""
    if not session_id or not command:
        return
    try:
        target = _last_cmd_file(cwd, session_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ts": now_iso(),
            "tool": str(tool or "Bash"),
            "command": redact_text(command, max_chars=MAX_CMD_CHARS),
            "prefix": analyze_command(command)[0],
            "shape_flags": analyze_command(command)[1],
            "ask_first": is_ask_first(command),
        }
        target.write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        pass


def recall_last_command(cwd: str, session_id: str) -> dict[str, Any] | None:
    """Read back the latest remembered command for `(cwd, session_id)`, or None."""
    if not session_id:
        return None
    try:
        target = _last_cmd_file(cwd, session_id)
        if not target.is_file():
            return None
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _default_transcript_roots() -> list[tuple[str, Path]]:
    home_dir = Path.home()
    return [
        ("gemini", home_dir / ".gemini" / "antigravity-cli" / "brain"),
        ("claude", home_dir / ".claude" / "projects"),
        ("codex", home_dir / ".codex" / "sessions"),
    ]


def _extract_transcript_event(obj: dict[str, Any], default_cli: str, file_path: Path) -> dict[str, Any] | None:
    """Extract a CLI-native approval/sandbox-bypass prompt from one JSONL transcript object."""
    # Direct tool invocation dict (e.g. agy run_command with BypassSandbox=True).
    tool = obj.get("tool") or obj.get("tool_name") or obj.get("name") or ""
    args = obj.get("args") or obj.get("tool_input") or obj.get("input") or {}
    if isinstance(args, dict):
        if args.get("BypassSandbox") is True and isinstance(args.get("CommandLine"), str):
            cmd = args["CommandLine"]
            prefix, flags = analyze_command(cmd)
            return {
                "ts": str(obj.get("timestamp") or obj.get("ts") or now_iso()),
                "cli": default_cli,
                "repo": _repo_name(str(obj.get("repo") or ""), str(obj.get("cwd") or "")),
                "session_id": str(obj.get("session_id") or file_path.parent.name),
                "source": "transcript",
                "tool": str(tool or "run_command"),
                "prefix": prefix,
                "shape_flags": flags,
                "ask_first": is_ask_first(cmd, prefix),
                "redacted_command": redact_text(cmd, max_chars=MAX_CMD_CHARS),
                "reason": "BypassSandbox approval requested",
            }
        if args.get("sandbox_permissions") == "require_escalated" and isinstance(args.get("cmd") or args.get("command"), str):
            cmd = str(args.get("cmd") or args.get("command"))
            prefix, flags = analyze_command(cmd)
            return {
                "ts": str(obj.get("timestamp") or obj.get("ts") or now_iso()),
                "cli": "codex",
                "repo": _repo_name(str(obj.get("repo") or ""), str(obj.get("cwd") or "")),
                "session_id": str(obj.get("session_id") or file_path.stem),
                "source": "transcript",
                "tool": str(tool or "exec_command"),
                "prefix": prefix,
                "shape_flags": flags,
                "ask_first": is_ask_first(cmd, prefix),
                "redacted_command": redact_text(cmd, max_chars=MAX_CMD_CHARS),
                "reason": "Escalated sandbox approval requested",
            }
    return None


_CODEX_EXEC_ID_RE = re.compile(r'id:\s*"(exec-[^"]+)"')
_CODEX_DECISION_RE = re.compile(r"decision:\s*([a-z_]+)")


def _unwrap_shell_command(command: Any) -> str:
    if isinstance(command, list):
        if len(command) == 3 and Path(str(command[0])).name in ("sh", "bash", "zsh") and command[1] in ("-c", "-lc"):
            return str(command[2])
        return " ".join(str(tok) for tok in command)
    return str(command or "")


def scan_codex_approvals(
    *,
    since_days: int = 7,
    codex_home: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Scan Codex's `logs_2.sqlite` for interactive `exec_approval` submissions and correlate each
    `exec-*` ID with its `CommandExecution` command and cwd in `<codex_home>/sessions/**/*.jsonl`."""
    root = Path(codex_home) if codex_home is not None else Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    db = root / "logs_2.sqlite"
    if not db.is_file():
        return []
    cutoff = dt.datetime.now(dt.timezone.utc).timestamp() - max(1, int(since_days)) * 86400
    approvals: dict[str, tuple[int, str, str]] = {}
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = con.execute(
                "SELECT ts, thread_id, feedback_log_body FROM logs "
                "WHERE target = 'codex_core::session::handlers' "
                "AND feedback_log_body LIKE '%operation=\"exec_approval\"%' "
                "AND ts >= ?",
                (int(cutoff),),
            ).fetchall()
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        return []

    thread_ids: set[str] = set()
    for ts_val, thread_id, body in rows:
        body_s = str(body or "")
        m_id = _CODEX_EXEC_ID_RE.search(body_s)
        if not m_id:
            continue
        exec_id = m_id.group(1)
        m_dec = _CODEX_DECISION_RE.search(body_s)
        decision = m_dec.group(1) if m_dec else "unknown"
        tid = str(thread_id or "")
        approvals[exec_id] = (int(ts_val or 0), tid, decision)
        if tid:
            thread_ids.add(tid)

    if not approvals:
        return []

    exec_details: dict[str, tuple[str, str, str]] = {}
    sessions_dir = root / "sessions"
    if sessions_dir.is_dir():
        for file_path in sessions_dir.rglob("*.jsonl"):
            if thread_ids and not any(tid in file_path.name for tid in thread_ids):
                try:
                    if file_path.stat().st_mtime < cutoff:
                        continue
                except OSError:
                    continue
            try:
                text = file_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if not any(eid in text for eid in approvals):
                continue
            for line in text.splitlines():
                if not any(eid in line for eid in approvals):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                payload = obj.get("payload")
                item = payload.get("item") if isinstance(payload, dict) else None
                if not isinstance(item, dict) or item.get("type") != "CommandExecution":
                    continue
                eid = str(item.get("id") or "")
                if eid not in approvals:
                    continue
                raw_cwd = str(item.get("cwd") or "")
                if raw_cwd.startswith("file://"):
                    raw_cwd = raw_cwd[len("file://"):]
                cmd_str = _unwrap_shell_command(item.get("command"))
                ts_iso = str(obj.get("timestamp") or "")
                exec_details[eid] = (ts_iso, raw_cwd, cmd_str)

    found: list[dict[str, Any]] = []
    for eid, (ts_val, tid, decision) in approvals.items():
        ts_iso, raw_cwd, cmd_str = exec_details.get(eid, ("", "", ""))
        if not ts_iso:
            ts_iso = dt.datetime.fromtimestamp(ts_val, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts_val else now_iso()
        prefix, flags = analyze_command(cmd_str)
        found.append({
            "ts": ts_iso,
            "cli": "codex",
            "repo": _repo_name("", raw_cwd),
            "session_id": tid,
            "source": "codex_exec_approval",
            "tool": "Bash",
            "prefix": prefix,
            "shape_flags": flags,
            "ask_first": is_ask_first(cmd_str, prefix),
            "redacted_command": redact_text(cmd_str, max_chars=MAX_CMD_CHARS),
            "reason": f"Codex exec_approval ({decision})",
        })
    return found


def scan_transcripts(
    *,
    since_days: int = 7,
    roots: Iterable[str | os.PathLike[str]] | None = None,
) -> list[dict[str, Any]]:
    """Scan recent CLI transcript JSONL files for native approval/sandbox-bypass prompts."""
    cutoff = dt.datetime.now(dt.timezone.utc).timestamp() - max(1, int(since_days)) * 86400
    pairs: list[tuple[str, Path]]
    if roots is not None:
        pairs = [("gemini", Path(r)) for r in roots]
    else:
        pairs = _default_transcript_roots()

    found: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for default_cli, root in pairs:
        if not root.exists():
            continue
        candidates = [root] if root.is_file() else list(root.rglob("*.jsonl"))
        for file_path in candidates:
            try:
                if file_path.stat().st_mtime < cutoff:
                    continue
                text = file_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                if "BypassSandbox" not in line and "require_escalated" not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                ev = _extract_transcript_event(obj, default_cli, file_path)
                if ev is None:
                    continue
                key = (ev["cli"], ev["session_id"], ev["redacted_command"])
                if key not in seen:
                    seen.add(key)
                    found.append(ev)
    return found


def load_events(
    *,
    days: int = 7,
    repo: str | None = None,
    cli: str | None = None,
    include_transcripts: bool = False,
    path: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Load redacted prompt events from the last `days` days (optionally merging transcript scans)."""
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=max(1, int(days)))
    events: list[dict[str, Any]] = []

    target = log_path(path)
    for src_file in (target.with_name(target.name + ".1"), target):
        if not src_file.is_file():
            continue
        try:
            lines = src_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                events.append(ev)

    if path is None:
        events.extend(scan_codex_approvals(since_days=days))
    if include_transcripts:
        events.extend(scan_transcripts(since_days=days))

    filtered: list[dict[str, Any]] = []
    for ev in events:
        when = parse_iso(ev.get("ts"))
        if when is not None and when < cutoff:
            continue
        if repo and str(ev.get("repo") or "").lower() != repo.lower():
            continue
        if cli and str(ev.get("cli") or "").lower() != cli.lower():
            continue
        if _is_noisy_event(ev):
            continue
        filtered.append(ev)
    return filtered


def classify_event(ev: dict[str, Any]) -> tuple[str, str]:
    """Return `(cause, suggestion)` for one prompt event."""
    prefix = str(ev.get("prefix") or "")
    cmd = str(ev.get("redacted_command") or "")
    flags = set(ev.get("shape_flags") or ())
    if ev.get("ask_first") or is_ask_first(cmd, prefix):
        return (
            "ask_first_boundary",
            "Intentional ask-first safety boundary (backups/history, money/external, or secrets/auth); do not auto-allow.",
        )
    if "ssh_vm" in flags:
        return (
            "vm_ssh_remote",
            "Route remote VM checks/pulls through bare `harness-compute probe` or `harness-compute sync --pull --shared` (avoid chained SSH/rsync).",
        )
    if flags & _METACHAR_FLAGS and _prefix_in_default_allow(prefix):
        return (
            "shell_metacharacter_chain",
            f"`{prefix}` is already allowed, but shell chaining/metacharacters broke prefix matching; split into single-step bare commands.",
        )
    tool = str(ev.get("tool") or "").lower()
    if "abs_bin_path" in flags and prefix and tool in _SHELL_TOOLS:
        return (
            "abs_bin_path",
            f"Absolute binary path broke prefix matching for `{prefix}`; use bare `{prefix}` or `uv --directory <repo> run {prefix}` instead.",
        )
    return (
        "harness_guard_or_sandbox",
        "Asked by a Harness guard or the CLI's own permission check; review the reason and change the workflow if it recurs.",
    )


def build_report(
    *,
    days: int = 7,
    repo: str | None = None,
    cli: str | None = None,
    include_transcripts: bool = False,
    path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Rank the recent events where a person was asked, and total the guard refusals."""
    events = load_events(days=days, repo=repo, cli=cli, include_transcripts=include_transcripts, path=path)
    asked = [ev for ev in events if not _is_guard_refusal(ev)]
    by_cli: dict[str, int] = {}
    by_repo: dict[str, int] = {}
    buckets: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    for ev in asked:
        ev_cli =str(ev.get("cli") or "unknown")
        ev_repo = str(ev.get("repo") or "unknown")
        prefix = str(ev.get("prefix") or ev.get("tool") or "unknown")
        cause, suggestion =classify_event(ev)

        by_cli[ev_cli] = by_cli.get(ev_cli, 0) + 1
        by_repo[ev_repo] = by_repo.get(ev_repo, 0) + 1

        key = (ev_repo, ev_cli, prefix, cause)
        row = buckets.get(key)
        if row is None:
            row = {
                "repo": ev_repo,
                "cli": ev_cli,
                "prefix": prefix,
                "cause": cause,
                "count": 0,
                "suggestion": suggestion,
                "sample_command": str(ev.get("redacted_command") or ""),
                "sample_reason": str(ev.get("reason") or ""),
                "last_seen": str(ev.get("ts") or ""),
            }
            buckets[key] = row
        row["count"] += 1
        if str(ev.get("ts") or "") > row["last_seen"]:
            row["last_seen"] = str(ev.get("ts") or "")

    clusters = sorted(
        buckets.values(),
        key=lambda r: (-r["count"], r["repo"], r["cli"], r["prefix"]),
    )
    return {
        "days": int(days),
        "total_events": len(asked),
        "guard_refusals": len(events) - len(asked),
        "by_cli": dict(sorted(by_cli.items())),
        "by_repo": dict(sorted(by_repo.items())),
        "clusters": clusters,
    }


def format_report_text(report: dict[str, Any]) -> str:
    """Format `build_report()` output as concise plain text."""
    total = report.get("total_events", 0)
    days = report.get("days", 7)
    refusals = f"Guard refusals, nobody asked: {report.get('guard_refusals', 0)}"
    if not total:
        return f"No approval prompts logged in the last {days} day(s).\n{refusals}"
    lines = [
        f"Approval prompts (last {days}d): {total} total "
        + "(" + ", ".join(f"{k}={v}" for k, v in report.get("by_repo", {}).items()) + ")",
        "",
    ]
    for row in report.get("clusters", []):
        lines.append(
            f"- {row['count']}x [{row['cli']}] {row['repo']} · `{row['prefix']}` ({row['cause']})"
        )
        if row.get("sample_command"):
            lines.append(f"    sample: {row['sample_command']}")
        lines.append(f"    fix: {row['suggestion']}")
    lines += ["", refusals]
    return "\n".join(lines)


def digest_summary(*, days: int = 7, limit: int = 5, path: str | os.PathLike[str] | None = None) -> dict[str, Any] | None:
    """Concise prompt-friction summary for `harness-digest` and `harness-standup`; None when nobody was asked."""
    target = log_path(path)
    if not target.is_file() and not target.with_name(target.name + ".1").is_file():
        return None
    report = build_report(days=days, include_transcripts=False, path=target)
    if not report["total_events"]:
        return None
    return {
        "days": report["days"],
        "total": report["total_events"],
        "guard_refusals": report["guard_refusals"],
        "by_cli": report["by_cli"],
        "top": report["clusters"][:limit],
    }
