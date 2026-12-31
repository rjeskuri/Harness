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
from collections import deque
from pathlib import Path
from typing import Any, Iterable

from harness_lib.azure_compute import redact as redact_azure
from harness_lib.paths import canonical_path
from harness_lib.perms_sync import DEFAULT_ALLOW, DEFAULT_ASK, DEFAULT_DENY, covers
from harness_lib.shellwalk import (
    ANSI_QUOTED,
    MAX_DEPTH,
    NUMBER,
    WRAPPER_OPTIONS,
    after_bodies,
    arithmetic,
    closing,
    command_words,
    option_at,
    split_command,
    substitution,
    unescaped,
)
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
_KV_SECRET_PREFIX_RE = re.compile(
    r"\b[A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH_KEY|PRIVATE_KEY|ACCESS_KEY)\s*=\s*",
    re.IGNORECASE,
)
_FLAG_SECRET_PREFIX_RE = re.compile(
    r"--(?:token|password|passwd|secret|api-key|auth-token)(?:=|\s+)",
    re.IGNORECASE,
)
_PRIVKEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", re.DOTALL)

_SUBCOMMAND_BINS = frozenset({
    "git", "gh", "docker", "az", "gcloud", "uv", "npm", "npx", "pip", "pip3",
    "harness-board", "harness-pr", "harness-work", "harness-red", "harness-gpt",
    "harness-scaffold", "harness-codex", "harness-gemini", "harness-mcp",
    "harness-perms", "harness-compute", "harness-deadcode", "harness-worklog", "harness-bugs",
    "security", "launchctl", "systemctl", "kubectl", "terraform",
})
_WRAPPER_BINS = frozenset({"env", "sudo", "xargs", "timeout", "eval"})
_METACHAR_FLAGS = frozenset({
    "chain_and", "chain_semi", "chain_or", "chain_newline", "pipe", "cmd_subst", "var_expand",
    "brace_expand", "leading_cd", "wrapper_bin",
})
_GIT_VALUE_OPTS = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
})
_GH_VALUE_OPTS = frozenset({"-R", "--repo"})
_SPECIAL_VAR_CHARS = frozenset("_?${}!@*#-")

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
    re.compile(r"\b(?:npm\s+publish|twine\s+upload)\b", re.IGNORECASE),
    re.compile(r"\b(?:stripe|twilio|sendgrid|salesforce|jotform)\b.*\b(?:delete|charge|pay|send)\b", re.IGNORECASE),
    re.compile(r"\baz\s+vm\s+(?:create|delete)\b", re.IGNORECASE),
    re.compile(r"\bgcloud\s+(?:projects\s+(?:create|delete)|billing\s+projects\s+(?:link|unlink)|iam\b|auth\s+login\b|secrets\b)", re.IGNORECASE),
)
_MAIL_BINS = frozenset({"sendmail", "mail", "mailx"})
_REDACTED_PLACEHOLDER_RE = re.compile(r"<redacted-[a-z0-9_-]+>")
_LOCAL_PROJECT_RE = re.compile(
    r"(?:^|[\s\"'=:,(\[{])(/(?:[^\"'\s?&=#@:]+)/(?:[Pp]rojects)/([A-Za-z0-9._-]+))(?=$|[/\s\"':,)\]}])"
)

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


def _strip_surrogates(text: str) -> str:
    """Remove lone UTF-16 surrogates (0xD800..0xDFFF) so downstream UTF-8 encoding never fails."""
    if not any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
        return text
    return "".join(ch for ch in text if not (0xD800 <= ord(ch) <= 0xDFFF))


_HEREDOC_START_RE = re.compile(
    r"""(?<!<)<<(-?)[ \t]*((?:\\.|(?:\$'(?:\\.|[^'\\])*')|'[^']*'|"[^"]*"|[^\s;|&()<>'"\\])+)""",
    re.S,
)


def _decode_heredoc_delim(raw: str) -> str:
    """Decode shell quotes/escapes (including ANSI-C `$'...'`) in a heredoc delimiter word."""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        if raw.startswith("$'", i):
            quoted = ANSI_QUOTED.match(raw, i)
            if quoted is not None:
                out.append(_strip_surrogates(unescaped(quoted)))
                i += len(quoted.group(0))
                continue
        ch = raw[i]
        if ch == "'":
            j = raw.find("'", i + 1)
            if j < 0:
                out.append(raw[i + 1 :])
                break
            out.append(raw[i + 1 : j])
            i = j + 1
            continue
        if ch == '"':
            i += 1
            while i < n and raw[i] != '"':
                if raw[i] == "\\" and i + 1 < n and raw[i + 1] in '"\\$`':
                    out.append(raw[i + 1])
                    i += 2
                    continue
                out.append(raw[i])
                i += 1
            if i < n:
                i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(raw[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _is_comment_hash(text: str, i: int) -> bool:
    """True if `#` at `text[i]` starts a shell comment (preceded by start/separator or unescaped whitespace)."""
    if i == 0:
        return True
    prev = text[i - 1]
    if prev in "\n;|&(":
        return True
    if prev not in " \t":
        return False
    bs = 0
    k = i - 2
    while k >= 0 and text[k] == "\\":
        bs += 1
        k -= 1
    return (bs % 2) == 0


def _line_quote_state(text: str, start: int, pos: int) -> str | None:
    """Return active quote (`'`, `"`, `$'`, or `None`) across `text[start:pos]`,
    ignoring English contractions/possessives (`don't`, `users'`, `I'm`) while keeping option quotes (`-d'...'`)."""
    q: str | None = None
    esc = False
    k = start
    while k < pos:
        hc = text[k]
        if q == "'":
            if hc == "'":
                q = None
            k += 1
            continue
        if q == "$'":
            if esc:
                esc = False
            elif hc == "\\":
                esc = True
            elif hc == "'":
                q = None
            k += 1
            continue
        if esc:
            esc = False
            k += 1
            continue
        if hc == "\\":
            esc = True
            k += 1
            continue
        if q == '"':
            if hc == '"':
                q = None
            k += 1
            continue
        if text.startswith("$'", k):
            q = "$'"
            k += 2
            continue
        if hc == "'":
            w_start = k
            while w_start > start:
                if text[w_start - 1].isalnum():
                    w_start -= 1
                elif text[w_start - 1] == "-" and w_start >= start + 2 and text[w_start - 2].isalnum():
                    w_start -= 1
                else:
                    break
            if (
                k > w_start
                and (w_start == start or text[w_start - 1] in ' \t(["\u201c\u201d')
                and ((k - w_start >= 2) or (text[w_start] == "I" and text[k + 1 : k + 2].isalpha()))
            ):
                k += 1
                continue
            q = "'"
            k += 1
            continue
        if hc == '"':
            q = '"'
            k += 1
            continue
        k += 1
    return q


def _quote_and_env_state_at(text: str, pos: int) -> tuple[str | None, bool, bool]:
    """Walk `text[:pos]` and return `(outer_quote, in_heredoc, is_shell_env_prefix)`.
    `outer_quote` is `'`, `"`, `$'`, or `None`. `is_shell_env_prefix` is True only when `pos` is outside
    quotes and heredoc bodies, and preceded in the current command segment solely by wrappers/assignments."""
    quote: str | None = None
    escaped = False
    seg_start = 0
    pending_heredocs: list[re.Pattern[str]] = []
    braces = 0
    i = 0
    while i < pos:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == "$'":
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == "'":
                quote = None
            i += 1
            continue
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            i += 1
            continue
        if quote == '"':
            if text.startswith("$$", i):
                i += 2
                continue
            if text.startswith("${", i):
                end_b = closing(text, i + 1, MAX_DEPTH)
                if end_b >= pos:
                    return '"', False, False
                i = end_b + 1
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if text.startswith("$$", i):
            i += 2
            continue
        if text.startswith("${", i):
            braces += 1
            i += 2
            continue
        if braces and ch == "}":
            braces -= 1
            i += 1
            continue
        if text.startswith("$'", i):
            quote = "$'"
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "#" and not braces and _is_comment_hash(text, i):
            nl = text.find("\n", i)
            if nl < 0 or nl >= pos:
                return _line_quote_state(text, i + 1, pos), True, False
            # Stop at `\n` (not `nl + 1`) so pending heredocs attached to this line still consume their bodies.
            i = nl
            continue
        if ch == "<" and (hd_match := _HEREDOC_START_RE.match(text, i)):
            delim = re.escape(_decode_heredoc_delim(hd_match.group(2)))
            pending_heredocs.append(re.compile(("^\t*" if hd_match.group(1) else "^") + delim + r"$", re.M))
            i = hd_match.end()
            continue
        if ch == "\n":
            if pending_heredocs:
                end_j, ok = after_bodies(text, i, pending_heredocs)
                if not ok or pos <= end_j:
                    # Inside a heredoc body: determine line-local outer quote state up to `pos`
                    # so quoted secrets like `env 'PASSWORD=abc DEMO_VALUE'` redact fully.
                    line_start = text.rfind("\n", i, pos) + 1
                    return _line_quote_state(text, line_start, pos), True, False
                pending_heredocs.clear()
                i = end_j
                seg_start = i
                continue
            seg_start = i + 1
            i += 1
            continue
        if ch in (";", "&", "|", "("):
            seg_start = i + 1
        i += 1
    if quote is not None:
        return quote, False, False
    seg = text[seg_start:pos].strip()
    if not seg:
        return None, False, True
    try:
        tokens = shlex.split(seg)
    except ValueError:
        tokens = seg.split()
    rest, _ = _unwrap_wrapper_tokens(tokens)
    return None, False, len(rest) == 0


def _scan_secret_value_end(text: str, start: int, outer_quote: str | None) -> tuple[int, str]:
    """Return `(val_end, closed_outer_quote)` for a secret value beginning at `start`, respecting
    `outer_quote` so nested/concatenated/truncated values are fully redacted without unbalancing quotes."""
    n = len(text)
    i = start
    quote = outer_quote
    closed_outer = ""
    while i < n:
        ch = text[i]
        if quote in ("'", "$'"):
            if quote == "$'" and ch == "\\":
                i += 2 if i + 1 < n else 1
                continue
            if ch == "'":
                nxt = text[i + 1 : i + 2]
                # If the outer quote closes mid-word (e.g. `'password='DEMO_VALUE`), continue scanning
                # the remainder of the concatenated shell word and report the closed quote so quotes stay balanced.
                if nxt and not nxt.isspace() and nxt not in (";", "&", "|", ")", "\n"):
                    closed_outer = "'"
                    quote = None
                    i += 1
                    continue
                break
            i += 1
            continue
        if quote == '"':
            if ch == "\\":
                i += 2 if i + 1 < n else 1
                continue
            if ch == '"':
                nxt = text[i + 1 : i + 2]
                if nxt and not nxt.isspace() and nxt not in (";", "&", "|", ")", "\n"):
                    closed_outer = '"'
                    quote = None
                    i += 1
                    continue
                break
            i += 1
            continue
        # Top-level shell word or free-form text (`quote` is None).
        if ch == "\\":
            i += 2 if i + 1 < n else 1
            continue
        if ch == ";" or ch.isspace():
            break
        if text.startswith("$'", i):
            i += 2
            while i < n:
                if text[i] == "\\":
                    i += 2 if i + 1 < n else 1
                    continue
                if text[i] == "'":
                    i += 1
                    break
                i += 1
            continue
        if ch == "'":
            i += 1
            while i < n:
                if text[i] == "'":
                    i += 1
                    break
                i += 1
            continue
        if ch == '"':
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2 if i + 1 < n else 1
                    continue
                if text[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        i += 1
    return i, closed_outer


def _scrub_prefixed_secrets(
    text: str,
    prefix_re: re.Pattern[str],
    *,
    allow_empty_shell_env: bool = False,
    shell_command: bool = True,
) -> str:
    """Redact values following `prefix_re` using quote-aware value scanning."""
    out: list[str] = []
    pos = 0
    while True:
        match = prefix_re.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        prefix = match.group(0)
        if shell_command:
            outer_quote, in_heredoc, is_env_pos = _quote_and_env_state_at(text, match.start())
        else:
            line_start = text.rfind("\n", 0, match.start()) + 1
            outer_quote = _line_quote_state(text, line_start, match.start())
            in_heredoc = True
            is_env_pos = False
        if allow_empty_shell_env:
            eq_idx = prefix.find("=")
            if (
                eq_idx > 0
                and not prefix[eq_idx - 1].isspace()
                and len(prefix) > eq_idx + 1
                and is_env_pos
                and not in_heredoc
                and outer_quote is None
            ):
                end_eq = match.start() + eq_idx + 1
                out.append(text[pos:end_eq])
                pos = end_eq
                continue
        if in_heredoc and outer_quote is not None:
            q_char = outer_quote[-1]
            val_start = match.end()
            if text.startswith("$'", val_start):
                outer_quote = None
            elif text[val_start : val_start + 1] in ("'", '"'):
                line_end = text.find("\n", val_start + 1)
                if line_end < 0:
                    line_end = len(text)
                is_attached_midword = (
                    match.start() > 0
                    and text[match.start() - 1] == q_char
                    and text[val_start] == q_char
                    and text.find(q_char, val_start + 1, line_end) == -1
                )
                if not is_attached_midword:
                    outer_quote = None
        val_end, closed_outer = _scan_secret_value_end(text, match.end(), outer_quote)
        if val_end == match.end():
            out.append(text[pos : match.end()])
            pos = match.end()
            continue
        out.append(text[pos : match.start()])
        out.append(prefix)
        out.append(closed_outer)
        out.append("<redacted-secret>")
        pos = val_end
    return "".join(out)


def _scrub_secrets(text: str, *, shell_command: bool = False) -> str:
    """Replace secrets, tokens, URL credentials, and private keys without collapsing whitespace."""
    cleaned = _strip_surrogates(text)
    cleaned = _PRIVKEY_RE.sub("<redacted-key>", cleaned)
    cleaned = _scrub_prefixed_secrets(
        cleaned, _KV_SECRET_PREFIX_RE, allow_empty_shell_env=shell_command, shell_command=shell_command
    )
    cleaned = _scrub_prefixed_secrets(
        cleaned, _FLAG_SECRET_PREFIX_RE, allow_empty_shell_env=False, shell_command=shell_command
    )
    cleaned = _URL_CRED_RE.sub(r"\1<redacted-secret>\3", cleaned)
    cleaned = _BEARER_RE.sub(r"\1<redacted-secret>", cleaned)
    cleaned = _TOKEN_RE.sub("<redacted-secret>", cleaned)
    return cleaned


def redact_text(text: Any, *, max_chars: int | None = None, shell_command: bool = False) -> str:
    """Scrub secrets, tokens, URL passwords, UUIDs, and IPv4 addresses before persistence."""
    cleaned = _scrub_secrets(str(text or ""), shell_command=shell_command)
    cleaned = redact_azure(cleaned)
    cleaned = " ".join(cleaned.split())
    if max_chars is not None and len(cleaned) > max_chars:
        return cleaned[: max_chars - 1] + "…"
    return cleaned


def _split_shell_segments(command: str) -> list[str]:
    """Split `command` on unquoted `&&`, `||`, `;`, or newlines, respecting single/double quotes and escapes."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = None
            i += 1
            continue
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if quote == '"':
            buf.append(ch)
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in (";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if command[i : i + 2] in ("&&", "||"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1
    seg = "".join(buf).strip()
    if seg:
        segments.append(seg)
    return segments


def _split_unquoted_pipes(segment: str) -> list[str]:
    """Split `segment` on unquoted single `|` (preserving `|` inside quotes and `||`)."""
    stages: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = None
        elif escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            buf.append(ch)
            escaped = True
        elif quote == '"':
            buf.append(ch)
            if ch == '"':
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "|" and segment[i : i + 2] != "||":
            part = "".join(buf).strip()
            if part:
                stages.append(part)
            buf = []
        else:
            buf.append(ch)
        i += 1
    part = "".join(buf).strip()
    if part:
        stages.append(part)
    return stages


def _strip_unquoted_pipe(segment: str) -> str:
    """Return `segment` up to the first unquoted single `|` (preserving `|` inside quotes)."""
    stages = _split_unquoted_pipes(segment)
    return stages[0] if stages else segment.strip()


_SUDO_VALUE_OPTS = frozenset({
    "-u", "-g", "-C", "-D", "-h", "-p", "-r", "-R", "-t", "-U", "-T",
    "--user", "--group", "--chdir", "--chroot", "--host", "--prompt", "--role", "--type", "--other-user",
    "--close-from", "--command-timeout",
})
_SHELL_WRAPPER_BINS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_SHELL_LONG_VALUE_OPTS = frozenset({"--rcfile", "--init-file"})
_UV_GLOBAL_VALUE_OPTS = frozenset({
    "-C", "--config-setting", "--config-settings", "--directory", "--project", "--config-file",
    "--cache-dir", "--color", "--python-preference", "--python-downloads", "--index",
    "--default-index", "-i", "--index-url", "--extra-index-url", "-f", "--find-links",
    "--index-strategy", "--keyring-provider", "--allow-insecure-host", "--max-concurrency",
    "--link-mode", "--exclude-newer",
})
_UV_RUN_VALUE_OPTS = _UV_GLOBAL_VALUE_OPTS | frozenset({
    "-p", "--python", "-w", "--with", "--with-editable", "--with-requirements",
    "--with-requirements-file", "--extra", "--no-extra", "--group", "--only-group",
    "--no-group", "--no-editable-package", "--package", "--env-file", "--python-platform",
    "-P", "--upgrade-package", "--upgrade-group", "--resolution", "--prerelease",
    "--prerelease-package", "--fork-strategy", "--exclude-newer-package",
    "--no-sources-package", "--reinstall-package", "--config-settings-package",
    "--no-build-isolation-package", "--no-build-package", "--no-binary-package",
    "--refresh-package",
})
_GCLOUD_VALUE_OPTS = frozenset({
    "--project", "--account", "--configuration", "--impersonate-service-account",
    "--verbosity", "--format", "--filter", "--sort-by", "--limit", "--page-size",
    "--billing-project", "--zone", "--region", "--location", "--ssh-flag",
    "--ssh-key-file", "--ssh-key-expire-after", "--ssh-key-expiration", "--command",
})


_STDIN_SCRIPT_PATHS = frozenset({"-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"})


def _parse_shell_invocation(words: list[str]) -> tuple[str | None, bool]:
    """Parse a child-shell invocation (`sh`/`bash`/`zsh`/`dash`/`ksh`), returning `(c_command, reads_stdin)`."""
    i = 1
    saw_c = False
    saw_s = False
    while i < len(words):
        tok = words[i]
        if tok in ("--", "-"):
            i += 1
            break
        if tok == "+" or not tok.startswith(("-", "+")):
            break
        if tok.startswith("--"):
            i += 2 if tok in _SHELL_LONG_VALUE_OPTS else 1
            continue
        body = tok[1:]
        if tok.startswith("-"):
            if "c" in body:
                saw_c = True
            if "s" in body:
                saw_s = True
        val_count = sum(1 for ch in body if ch in ("o", "O"))
        i += 1 + val_count
    if saw_c:
        return (words[i] if i < len(words) else None), False
    if saw_s:
        return None, True
    if i >= len(words) or words[i] in _STDIN_SCRIPT_PATHS:
        return None, True
    return None, False


def _skip_redir_word(text: str, start: int) -> int:
    """Return index immediately after one shell redirection target word starting at/after `start`."""
    n = len(text)
    j = start
    while j < n and text[j] in " \t":
        j += 1
    wq: str | None = None
    w_esc = False
    while j < n:
        tc = text[j]
        if wq == "'":
            if tc == "'":
                wq = None
            j += 1
            continue
        if wq == '"':
            if tc == "\\" and j + 1 < n:
                j += 2
                continue
            if text.startswith("$(", j):
                j = closing(text, j + 1, shell=1) + 1
                continue
            if tc == "`":
                j = _skip_backtick(text, j)
                continue
            if tc == '"':
                wq = None
            j += 1
            continue
        if w_esc:
            w_esc = False
            j += 1
            continue
        if tc == "\\":
            w_esc = True
            j += 1
            continue
        if text.startswith("$'", j):
            quoted = ANSI_QUOTED.match(text, j)
            if quoted is not None:
                j += len(quoted.group(0))
                continue
        if text.startswith(("$(", "<(", ">("), j):
            j = closing(text, j + 1, shell=1) + 1
            continue
        if tc == "`":
            j = _skip_backtick(text, j)
            continue
        if tc in ("'", '"'):
            wq = tc
            j += 1
            continue
        if tc in " \t\r\n;|&()<>":
            break
        j += 1
    return j


def _text_substitutions_read_stdin(text: str, *, skip_redirs: bool = True, _depth: int = 0) -> bool:
    """True when any command substitution (`$(...)` or backticks) inside `text` invokes a shell reading stdin.
    When `skip_redirs=True`, substitutions inside redirection targets are skipped so they can be evaluated in
    left-to-right redirection order alongside FD-0 updates."""
    if _depth > 3 or ("$(" not in text and "`" not in text):
        return False
    substs: list[str] = []
    quote: str | None = None
    escaped = False
    braces = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == "$'":
            if ch == "\\":
                i += 2 if i + 1 < n else 1
                continue
            if ch == "'":
                quote = None
            i += 1
            continue
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            i += 1
            continue
        if quote == '"':
            if text.startswith("$$", i):
                i += 2
                continue
            if text.startswith("${", i):
                end_b = closing(text, i + 1, MAX_DEPTH)
                if _text_substitutions_read_stdin(text[i + 2 : end_b], skip_redirs=False, _depth=_depth + 1):
                    return True
                i = end_b + 1
                continue
            if ch == "`" or text.startswith("$(", i):
                i = substitution(text, i, substs)
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if text.startswith("$$", i):
            i += 2
            continue
        if text.startswith("${", i):
            braces += 1
            i += 2
            continue
        if braces and ch == "}":
            braces -= 1
            i += 1
            continue
        if text.startswith("$'", i):
            quote = "$'"
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "#" and not braces and _is_comment_hash(text, i):
            nl = text.find("\n", i)
            if nl < 0:
                break
            i = nl + 1
            continue
        if not braces and text.startswith(("<(", ">("), i):
            end_ps = closing(text, i + 1, MAX_DEPTH)
            substs.append(text[i + 2 : end_ps])
            i = end_ps + 1
            continue
        if skip_redirs and not braces and ch in "<>":
            op_len = 3 if text.startswith(("<<<", "<<-"), i) else (2 if text.startswith(("<<", "<&", "<>", ">>", ">|", ">&"), i) else 1)
            i = _skip_redir_word(text, i + op_len)
            continue
        if ch == "`" or text.startswith("$(", i):
            i = substitution(text, i, substs)
            continue
        i += 1
    return any(_command_reads_stdin_shell(inner, _depth=_depth + 1) for inner in substs)


def _command_reads_stdin_shell(command: str, *, _depth: int = 0) -> bool:
    """True when `command` invokes a shell (`sh`, `bash -s`, ...) that executes commands from inherited stdin."""
    if _depth > 3 or not command:
        return False
    parts = split_command(command)
    sub_redirs = _top_level_subshell_redirs(command)
    open_seen = 0
    # Each subshell frame stores `[stdin_alive, forwarded_to_stdout, inner_pipe_alive, close_stdout_redir]`.
    sub_stack: list[list[bool]] = []
    top_pipe_alive = False
    idx = 0
    while idx < len(parts):
        part = parts[idx]
        if part.marker == "(":
            in_r, out_r, _, _ = sub_redirs[open_seen] if open_seen < len(sub_redirs) else (False, False, None, ())
            open_seen += 1
            prev_p = parts[idx - 1] if idx > 0 else None
            from_pipe = False
            if prev_p is not None:
                if prev_p.sep == "|":
                    from_pipe = True
                elif prev_p.marker == ")":
                    k_look = idx
                    while k_look < len(parts) and parts[k_look].marker == "(":
                        k_look += 1
                    if k_look < len(parts) and parts[k_look].marker != ")":
                        after_c = parts[k_look].lead.rsplit(")", 1)[-1]
                        from_pipe = after_c.startswith("|") and not after_c.startswith("||")
            if not sub_stack:
                parent_alive = top_pipe_alive if from_pipe else True
            else:
                parent_alive = sub_stack[-1][2] if from_pipe else sub_stack[-1][0]
            sub_stack.append([parent_alive and not in_r, False, False, out_r])
            idx += 1
            continue
        if part.marker == ")":
            closed = sub_stack.pop() if sub_stack else None
            child_out = bool(closed is not None and closed[1] and not closed[3])
            piped = False
            nxt_idx = idx + 1
            if nxt_idx < len(parts) and not parts[nxt_idx].marker and not parts[nxt_idx].words:
                if _text_has_stdout_redir(parts[nxt_idx].text):
                    child_out = False
                piped = parts[nxt_idx].sep == "|"
                idx = nxt_idx + 1
            else:
                k_look = nxt_idx
                while k_look < len(parts) and parts[k_look].marker == "(":
                    k_look += 1
                if k_look < len(parts) and parts[k_look].marker != ")":
                    after_c = parts[k_look].lead.rsplit(")", 1)[-1]
                    piped = after_c.startswith("|") and not after_c.startswith("||")
                idx += 1
            if not sub_stack:
                top_pipe_alive = child_out if piped else False
            else:
                if piped:
                    sub_stack[-1][2] = child_out
                else:
                    sub_stack[-1][2] = False
                    if child_out:
                        sub_stack[-1][1] = True
            continue
        from_pipe = part.lead.endswith("|") and not part.lead.endswith("||")
        if not sub_stack:
            stage_stdin_alive = top_pipe_alive if from_pipe else True
        else:
            stage_stdin_alive = sub_stack[-1][2] if from_pipe else sub_stack[-1][0]
        if stage_stdin_alive:
            if _text_substitutions_read_stdin(part.text, _depth=_depth + 1):
                return True
            redir_substs: list[tuple[str, str | int | None]] = []
            fd0_kind, _ = _eval_fd0_redirs(part.text, collect_redir_subst_fd0=redir_substs)
            if any(k == "stdin" for k, _ in redir_substs):
                return True
            gets_stdin = fd0_kind == "stdin"
        else:
            gets_stdin = False
        words, nested_body = _unwrap_extra_wrappers(part.words)
        if gets_stdin:
            if words and os.path.basename(words[0]).lower() in _SHELL_WRAPPER_BINS:
                if _parse_shell_invocation(words)[1]:
                    return True
            if nested_body and _command_reads_stdin_shell(nested_body, _depth=_depth + 1):
                return True
        forwards = (
            gets_stdin
            and _command_forwards_stdin(words, nested_body, _depth=_depth + 1)
            and not _text_has_stdout_redir(part.text)
        )
        if not sub_stack:
            top_pipe_alive = forwards if part.sep == "|" else False
        else:
            if part.sep == "|":
                sub_stack[-1][2] = forwards
            else:
                sub_stack[-1][2] = False
                if forwards:
                    sub_stack[-1][1] = True
        idx += 1
    return False


def _unwrap_extra_wrappers(words: list[str]) -> tuple[list[str], str | None]:
    """Unwrap `sudo`, `eval`, `uv run`, `gcloud compute ssh --command`, and child shells
    (`sh -c`, `bash -euo pipefail -c`, ...) on top of `shellwalk.command_words`,
    returning `(words, nested_command)`."""
    cur = command_words(words)
    while cur:
        head = os.path.basename(cur[0]).lower()
        if head == "sudo":
            i = 1
            while i < len(cur):
                tok = cur[i]
                if tok == "--":
                    i += 1
                    break
                if tok.startswith("-"):
                    _, _, i = option_at(cur, i, _SUDO_VALUE_OPTS)
                    continue
                if _ENV_ASSIGN_RE.match(tok):
                    i += 1
                    continue
                break
            cur = command_words(cur[i:])
            continue
        if head == "eval":
            rest = cur[1:]
            if rest and rest[0] == "--":
                rest = rest[1:]
            return [], " ".join(rest) if rest else None
        if head == "uv":
            i = 1
            while i < len(cur):
                tok = cur[i]
                if tok == "--":
                    break
                if tok.startswith("-"):
                    _, _, i = option_at(cur, i, _UV_GLOBAL_VALUE_OPTS)
                    continue
                break
            if i < len(cur) and cur[i] == "run":
                i += 1
                while i < len(cur):
                    tok = cur[i]
                    if tok == "--":
                        i += 1
                        break
                    if tok.startswith("-"):
                        _, _, i = option_at(cur, i, _UV_RUN_VALUE_OPTS)
                        continue
                    break
                cur = command_words(cur[i:])
                continue
        if head == "gcloud":
            subcmds: list[str] = []
            remote_cmd: str | None = None
            i = 1
            while i < len(cur):
                tok = cur[i]
                if tok == "--":
                    break
                if tok.startswith("-"):
                    opt, val, i = option_at(cur, i, _GCLOUD_VALUE_OPTS)
                    if opt == "--command" and val:
                        remote_cmd = val
                    continue
                subcmds.append(tok)
                i += 1
            if subcmds and subcmds[0] in ("alpha", "beta"):
                subcmds = subcmds[1:]
            if len(subcmds) >= 2 and subcmds[0] == "compute" and subcmds[1] == "ssh" and remote_cmd:
                return [], remote_cmd
        if head in _SHELL_WRAPPER_BINS:
            c_cmd, _ = _parse_shell_invocation(cur)
            if c_cmd is not None:
                return [], c_cmd
        break
    return cur, None


def _skip_backtick(text: str, start: int) -> int:
    """Return index immediately after the closing unescaped backtick starting at `start`."""
    n = len(text)
    j = start + 1
    while j < n:
        if text[j] == "\\" and j + 1 < n:
            j += 2
            continue
        if text[j] == "`":
            return j + 1
        j += 1
    return n


def _eval_fd0_redirs(
    text: str,
    *,
    stop_at_sep: bool = False,
    collect_redir_subst_fd0: list[tuple[str, str | int | None]] | None = None,
) -> tuple[str, str | int | None]:
    """Evaluate unquoted input redirections in `text` left to right and return `(fd0_kind, payload)`,
    where `fd0_kind` is `"stdin"`, `"heredoc"` (with heredoc index), `"herestring"` (with decoded text),
    `"file"`, `"closed"`, or `"other_fd"`. When `collect_redir_subst_fd0` is given, append the active
    FD-0 state whenever a redirection target contains a command substitution reading stdin."""
    if "<" not in text and (collect_redir_subst_fd0 is None or ">" not in text):
        return ("stdin", None)
    fd_map: dict[str, tuple[str, str | int | None]] = {"0": ("stdin", None)}
    hd_idx = 0
    quote: str | None = None
    escaped = False
    braces = 0
    i = 0
    n = len(text)

    def _read_word(start: int) -> tuple[str, int]:
        j = start
        while j < n and text[j] in " \t":
            j += 1
        buf: list[str] = []
        wq: str | None = None
        w_esc = False
        while j < n:
            tc = text[j]
            if wq == "'":
                if tc == "'":
                    wq = None
                else:
                    buf.append(tc)
                j += 1
                continue
            if wq == '"':
                if tc == "\\" and j + 1 < n:
                    nxt_c = text[j + 1]
                    if nxt_c in '"\\$`':
                        buf.append(nxt_c)
                    elif nxt_c != "\n":
                        buf.append(text[j : j + 2])
                    j += 2
                    continue
                if text.startswith("$(", j):
                    end_cs = closing(text, j + 1, shell=1) + 1
                    buf.append(text[j:end_cs])
                    j = end_cs
                    continue
                if tc == "`":
                    end_bt = _skip_backtick(text, j)
                    buf.append(text[j:end_bt])
                    j = end_bt
                    continue
                if tc == '"':
                    wq = None
                else:
                    buf.append(tc)
                j += 1
                continue
            if w_esc:
                if tc != "\n":
                    buf.append(tc)
                w_esc = False
                j += 1
                continue
            if tc == "\\":
                w_esc = True
                j += 1
                continue
            if text.startswith("$'", j):
                quoted = ANSI_QUOTED.match(text, j)
                if quoted is not None:
                    buf.append(_strip_surrogates(unescaped(quoted)))
                    j += len(quoted.group(0))
                    continue
            if text.startswith(("$(", "<(", ">("), j):
                end_ps = closing(text, j + 1, shell=1) + 1
                buf.append(text[j:end_ps])
                j = end_ps
                continue
            if tc == "`":
                end_bt = _skip_backtick(text, j)
                buf.append(text[j:end_bt])
                j = end_bt
                continue
            if tc in ("'", '"'):
                wq = tc
                j += 1
                continue
            if tc in " \t\r\n;|&()<>":
                break
            buf.append(tc)
            j += 1
        return "".join(buf), j

    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == "$'":
            if ch == "\\":
                i += 2 if i + 1 < n else 1
                continue
            if ch == "'":
                quote = None
            i += 1
            continue
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            i += 1
            continue
        if quote == '"':
            if text.startswith("$$", i):
                i += 2
                continue
            if text.startswith("${", i):
                i = closing(text, i + 1, MAX_DEPTH) + 1
                continue
            if text.startswith("$(", i):
                i = closing(text, i + 1, shell=1) + 1
                continue
            if ch == "`":
                i = _skip_backtick(text, i)
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if text.startswith("$$", i):
            i += 2
            continue
        if text.startswith("${", i):
            braces += 1
            i += 2
            continue
        if braces and ch == "}":
            braces -= 1
            i += 1
            continue
        if braces and ch in "()<>#;|&":
            i += 1
            continue
        if text.startswith("$'", i):
            quote = "$'"
            i += 2
            continue
        if text.startswith(("$(", "<(", ">("), i):
            i = closing(text, i + 1, shell=1) + 1
            continue
        if ch == "`":
            i = _skip_backtick(text, i)
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "#" and not braces and _is_comment_hash(text, i):
            nl = text.find("\n", i)
            if nl < 0:
                break
            i = nl
            continue
        if stop_at_sep and ch in (";", "|", "&", "\n", "(", ")"):
            if ch == "&":
                prev = text[i - 1] if i > 0 else ""
                nxt = text[i + 1 : i + 2]
                if prev in (">", "<") or nxt == ">":
                    i += 1
                    continue
            break
        if ch == "<":
            nxt = text[i + 1 : i + 2]
            if nxt == "(":
                i = closing(text, i + 1, shell=1) + 1
                continue
            fd_start = i
            while fd_start > 0 and text[fd_start - 1].isascii() and text[fd_start - 1].isdigit():
                fd_start -= 1
            fd_str = text[fd_start:i]
            preceded_by_word = fd_start > 0 and text[fd_start - 1] not in " \t\r\n;|&()"
            lhs = "0" if (not fd_str or preceded_by_word) else fd_str
            if text.startswith("<<<", i):
                val, j = _read_word(i + 3)
                if collect_redir_subst_fd0 is not None and _text_substitutions_read_stdin(text[i + 3 : j], skip_redirs=False):
                    collect_redir_subst_fd0.append(fd_map.get("0", ("stdin", None)))
                fd_map[lhs] = ("herestring", val)
                i = j
                continue
            if text.startswith(("<<-", "<<"), i):
                op_len = 3 if text.startswith("<<-", i) else 2
                _, j = _read_word(i + op_len)
                fd_map[lhs] = ("heredoc", hd_idx)
                hd_idx += 1
                i = j
                continue
            if nxt == "&":
                rhs, j = _read_word(i + 2)
                if collect_redir_subst_fd0 is not None and _text_substitutions_read_stdin(text[i + 2 : j], skip_redirs=False):
                    collect_redir_subst_fd0.append(fd_map.get("0", ("stdin", None)))
                if rhs == "-":
                    fd_map[lhs] = ("closed", None)
                elif rhs.isascii() and rhs.isdigit():
                    fd_map[lhs] = fd_map.get(rhs, ("other_fd", None))
                else:
                    fd_map[lhs] = ("file", None)
                i = j
                continue
            t_start = i + 2 if nxt == ">" else i + 1
            target, j = _read_word(t_start)
            if collect_redir_subst_fd0 is not None and _text_substitutions_read_stdin(text[t_start:j], skip_redirs=False):
                collect_redir_subst_fd0.append(fd_map.get("0", ("stdin", None)))
            if target in _STDIN_SCRIPT_PATHS:
                fd_map[lhs] = fd_map.get("0", ("stdin", None))
            elif (fd_ref := re.fullmatch(r"/(?:dev|proc/self)/fd/(\d+)", target)):
                fd_map[lhs] = fd_map.get(fd_ref.group(1), ("other_fd", None))
            elif target:
                fd_map[lhs] = ("file", None)
            i = j
            continue
        if ch == ">" and collect_redir_subst_fd0 is not None:
            nxt = text[i + 1 : i + 2]
            if nxt == "(":
                i = closing(text, i + 1, shell=1) + 1
                continue
            t_start = i + 2 if nxt in (">", "|", "&") else i + 1
            _, j = _read_word(t_start)
            if _text_substitutions_read_stdin(text[t_start:j], skip_redirs=False):
                collect_redir_subst_fd0.append(fd_map.get("0", ("stdin", None)))
            i = j
            continue
        i += 1
    return fd_map.get("0", ("stdin", None))


def _text_has_non_stdin_fd0_redir(text: str, *, stop_at_sep: bool = False) -> bool:
    """True if `text` leaves FD 0 pointing away from inherited stdin (`</dev/null`, `<&-`, `3</dev/null <&3`, ...)."""
    return _eval_fd0_redirs(text, stop_at_sep=stop_at_sep)[0] != "stdin"


def _text_has_stdout_redir(text: str, *, stop_at_sep: bool = False) -> bool:
    """True if `text` diverts FD 1 away from the pipe after evaluating unquoted output redirections
    left to right (so `2>&1 1>&2` and `1>&1` keep FD 1 connected, while `1>&2` and `1>/dev/null` divert it)."""
    if ">" not in text:
        return False
    fd_map: dict[str, str] = {"1": "pipe", "2": "stderr"}
    quote: str | None = None
    escaped = False
    braces = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == "$'":
            if ch == "\\":
                i += 2 if i + 1 < n else 1
                continue
            if ch == "'":
                quote = None
            i += 1
            continue
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            i += 1
            continue
        if quote == '"':
            if text.startswith("$$", i):
                i += 2
                continue
            if text.startswith("${", i):
                i = closing(text, i + 1, MAX_DEPTH) + 1
                continue
            if text.startswith("$(", i):
                i = closing(text, i + 1, shell=1) + 1
                continue
            if ch == "`":
                i = _skip_backtick(text, i)
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if text.startswith("$$", i):
            i += 2
            continue
        if text.startswith("${", i):
            braces += 1
            i += 2
            continue
        if braces and ch == "}":
            braces -= 1
            i += 1
            continue
        if braces and ch in "()<>#;|&":
            i += 1
            continue
        if text.startswith("$'", i):
            quote = "$'"
            i += 2
            continue
        if text.startswith(("$(", "<(", ">("), i):
            i = closing(text, i + 1, shell=1) + 1
            continue
        if ch == "`":
            i = _skip_backtick(text, i)
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "#" and not braces and _is_comment_hash(text, i):
            nl = text.find("\n", i)
            if nl < 0:
                break
            i = nl
            continue
        if stop_at_sep and ch in (";", "|", "&", "\n", "(", ")"):
            if ch == "&":
                prev = text[i - 1] if i > 0 else ""
                nxt = text[i + 1 : i + 2]
                if prev in (">", "<") or nxt == ">":
                    i += 1
                    continue
            break
        if ch == ">":
            prev = text[i - 1] if i > 0 else ""
            if prev == "<":
                i += 1
                continue
            if prev == "&":
                fd_map["1"] = "file"
                fd_map["2"] = "file"
                i += 2 if text[i + 1 : i + 2] == ">" else 1
                continue
            fd_start = i
            while fd_start > 0 and text[fd_start - 1].isascii() and text[fd_start - 1].isdigit():
                fd_start -= 1
            fd_str = text[fd_start:i]
            preceded_by_word = fd_start > 0 and text[fd_start - 1] not in " \t\r\n;|&()"
            lhs = "1" if (not fd_str or preceded_by_word) else fd_str
            nxt = text[i + 1 : i + 2]
            if nxt == "&":
                j = i + 2
                while j < n and text[j] in " \t":
                    j += 1
                k = j
                while k < n and text[k].isascii() and text[k].isdigit():
                    k += 1
                if k > j and (k == n or text[k] in " \t\r\n;|&()<>"):
                    rhs = text[j:k]
                    fd_map[lhs] = fd_map.get(rhs, f"fd{rhs}")
                else:
                    fd_map[lhs] = "file"
                i = max(k, i + 2)
                continue
            fd_map[lhs] = "file"
            i += 2 if nxt in (">", "|") else 1
            continue
        i += 1
    return fd_map.get("1") != "pipe"


_NON_STDIN_PASSTHROUGH_BINS = frozenset({
    "true", "false", ":", "echo", "printf", "sleep", "test", "[",
    "pwd", "cd", "export", "unset", "local", "return", "exit", "shift",
    "date", "uname", "hostname", "id", "whoami", "mkdir", "rmdir", "touch",
    "rm", "cp", "mv", "ln", "chmod", "chown",
})


def _reads_stdin_passthrough(words: list[str]) -> bool:
    """True when `words` can plausibly read stdin and forward it to stdout."""
    if not words:
        return False
    head = os.path.basename(words[0]).lower()
    if head in _NON_STDIN_PASSTHROUGH_BINS:
        return False
    if head == "cat":
        operands: list[str] = []
        end_opts = False
        for tok in words[1:]:
            if not end_opts and tok == "--":
                end_opts = True
                continue
            if not end_opts and tok.startswith("-") and tok != "-":
                continue
            operands.append(tok)
        if operands and not any(op in _STDIN_SCRIPT_PATHS for op in operands):
            return False
    return True


def _command_forwards_stdin(words: list[str], nested_body: str | None, *, _depth: int = 0) -> bool:
    """True when `(words, nested_body)` can plausibly forward inherited stdin to stdout."""
    if words:
        return _reads_stdin_passthrough(words)
    if nested_body and _depth <= 3:
        parts = split_command(nested_body)
        sub_redirs = _top_level_subshell_redirs(nested_body)
        open_seen = 0
        sub_stack: list[list[bool]] = []
        top_pipe_alive = False
        idx = 0
        while idx < len(parts):
            p_inner = parts[idx]
            if p_inner.marker == "(":
                in_r, out_r, _, _ = sub_redirs[open_seen] if open_seen < len(sub_redirs) else (False, False, None, ())
                open_seen += 1
                prev_p = parts[idx - 1] if idx > 0 else None
                from_pipe = False
                if prev_p is not None:
                    if prev_p.sep == "|":
                        from_pipe = True
                    elif prev_p.marker == ")":
                        k_look = idx
                        while k_look < len(parts) and parts[k_look].marker == "(":
                            k_look += 1
                        if k_look < len(parts) and parts[k_look].marker != ")":
                            after_c = parts[k_look].lead.rsplit(")", 1)[-1]
                            from_pipe = after_c.startswith("|") and not after_c.startswith("||")
                if not sub_stack:
                    parent_alive = top_pipe_alive if from_pipe else True
                else:
                    parent_alive = sub_stack[-1][2] if from_pipe else sub_stack[-1][0]
                sub_stack.append([parent_alive and not in_r, False, False, out_r])
                idx += 1
                continue
            if p_inner.marker == ")":
                closed = sub_stack.pop() if sub_stack else None
                child_out = bool(closed is not None and closed[1] and not closed[3])
                piped = False
                nxt_idx = idx + 1
                if nxt_idx < len(parts) and not parts[nxt_idx].marker and not parts[nxt_idx].words:
                    if _text_has_stdout_redir(parts[nxt_idx].text):
                        child_out = False
                    piped = parts[nxt_idx].sep == "|"
                    idx = nxt_idx + 1
                else:
                    k_look = nxt_idx
                    while k_look < len(parts) and parts[k_look].marker == "(":
                        k_look += 1
                    if k_look < len(parts) and parts[k_look].marker != ")":
                        after_c = parts[k_look].lead.rsplit(")", 1)[-1]
                        piped = after_c.startswith("|") and not after_c.startswith("||")
                    idx += 1
                if not sub_stack:
                    if piped:
                        top_pipe_alive = child_out
                    else:
                        top_pipe_alive = False
                        if child_out:
                            return True
                else:
                    if piped:
                        sub_stack[-1][2] = child_out
                    else:
                        sub_stack[-1][2] = False
                        if child_out:
                            sub_stack[-1][1] = True
                continue
            from_pipe = p_inner.lead.endswith("|") and not p_inner.lead.endswith("||")
            if not sub_stack:
                stage_alive = top_pipe_alive if from_pipe else True
            else:
                stage_alive = sub_stack[-1][2] if from_pipe else sub_stack[-1][0]
            gets_stdin = stage_alive and not _text_has_non_stdin_fd0_redir(p_inner.text)
            w_inner, n_inner = _unwrap_extra_wrappers(p_inner.words)
            forwards = (
                gets_stdin
                and _command_forwards_stdin(w_inner, n_inner, _depth=_depth + 1)
                and not _text_has_stdout_redir(p_inner.text)
            )
            if not sub_stack:
                if p_inner.sep == "|":
                    top_pipe_alive = forwards
                else:
                    top_pipe_alive = False
                    if forwards:
                        return True
            else:
                if p_inner.sep == "|":
                    sub_stack[-1][2] = forwards
                else:
                    sub_stack[-1][2] = False
                    if forwards:
                        sub_stack[-1][1] = True
            idx += 1
    return False


def _closing_shell(command: str, open_idx: int) -> int:
    """Find the closing `)` for `(` at `open_idx`, skipping quotes, comments, substitutions, and
    heredocs (including ANSI-C `<<$'EOF'` delimiters with exact line matching)."""
    depth = 0
    quote: str | None = None
    escaped = False
    pending_heredocs: list[re.Pattern[str]] = []
    braces = 0
    j = open_idx
    n = len(command)
    while j < n:
        ch = command[j]
        if quote == "'":
            if ch == "'":
                quote = None
            j += 1
            continue
        if quote == "$'":
            if ch == "\\":
                j += 2 if j + 1 < n else 1
                continue
            if ch == "'":
                quote = None
            j += 1
            continue
        if escaped:
            escaped = False
            j += 1
            continue
        if ch == "\\":
            escaped = True
            j += 1
            continue
        if quote == '"':
            if command.startswith("$$", j):
                j += 2
                continue
            if command.startswith("${", j):
                j = closing(command, j + 1, MAX_DEPTH) + 1
                continue
            if command.startswith("$(", j):
                j = closing(command, j + 1, 0 if command.startswith("$((", j) and arithmetic(command, j + 1) else MAX_DEPTH) + 1
                continue
            if ch == "`":
                j = _skip_backtick(command, j)
                continue
            if ch == '"':
                quote = None
            j += 1
            continue
        if command.startswith("$$", j):
            j += 2
            continue
        if command.startswith("${", j):
            braces += 1
            j += 2
            continue
        if braces and ch == "}":
            braces -= 1
            j += 1
            continue
        if braces and ch in "()":
            j += 1
            continue
        if command.startswith("$'", j):
            quote = "$'"
            j += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            j += 1
            continue
        if ch == "#" and not braces and _is_comment_hash(command, j):
            nl = command.find("\n", j)
            if nl < 0:
                break
            j = nl
            continue
        if ch == "<" and (hd := _HEREDOC_START_RE.match(command, j)):
            delim = re.escape(_decode_heredoc_delim(hd.group(2)))
            pending_heredocs.append(re.compile(("^\t*" if hd.group(1) else "^") + delim + r"$", re.M))
            j = hd.end()
            continue
        if ch == "\n" and pending_heredocs:
            end_j, ok = after_bodies(command, j, pending_heredocs)
            pending_heredocs.clear()
            if not ok:
                break
            j = end_j
            continue
        if command.startswith(("$(", "<(", ">("), j):
            j = closing(command, j + 1, 0 if command.startswith("$((", j) and arithmetic(command, j + 1) else MAX_DEPTH) + 1
            continue
        if ch == "`":
            j = _skip_backtick(command, j)
            continue
        if command.startswith("((", j) and j > open_idx and arithmetic(command, j):
            j = closing(command, j) + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return n


def _extract_subshell_heredoc(command: str, line_start: int, suffix_start: int, target_idx: int) -> str | None:
    """Extract the `target_idx`-th heredoc body attached to the redirection suffix starting at `suffix_start`."""
    nl = command.find("\n", suffix_start)
    if nl < 0:
        return None
    specs: list[tuple[str, bool]] = []
    pre_count = 0
    quote: str | None = None
    escaped = False
    braces = 0
    i = line_start
    while i < nl:
        ch = command[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == "$'":
            if ch == "\\":
                i += 2 if i + 1 < nl else 1
                continue
            if ch == "'":
                quote = None
            i += 1
            continue
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            i += 1
            continue
        if quote == '"':
            if command.startswith("$$", i):
                i += 2
                continue
            if command.startswith("${", i):
                i = min(closing(command, i + 1, MAX_DEPTH) + 1, nl)
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if command.startswith("$$", i):
            i += 2
            continue
        if command.startswith("${", i):
            braces += 1
            i += 2
            continue
        if braces and ch == "}":
            braces -= 1
            i += 1
            continue
        if command.startswith("$'", i):
            quote = "$'"
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "#" and not braces and _is_comment_hash(command, i):
            break
        if ch == "<" and (hd := _HEREDOC_START_RE.match(command, i)):
            delim = _decode_heredoc_delim(hd.group(2))
            specs.append((delim, bool(hd.group(1))))
            if i < suffix_start:
                pre_count += 1
            i = hd.end()
            continue
        i += 1
    want = pre_count + target_idx
    if want >= len(specs):
        return None
    pos = nl + 1
    n = len(command)
    for idx_s, (delim, strip_tabs) in enumerate(specs):
        body: list[str] = []
        while pos < n:
            end_l = command.find("\n", pos)
            end_l = n if end_l < 0 else end_l
            line = command[pos:end_l]
            pos = end_l + 1
            if (line.lstrip("\t") if strip_tabs else line) == delim:
                break
            body.append(line)
        if idx_s == want:
            return "\n".join(body)
    return None


def _top_level_subshell_redirs(
    command: str, *, _depth: int = 0
) -> list[tuple[bool, bool, str | None, tuple[str, ...]]]:
    """For each subshell `(...)` in `command` (matching `split_command`'s `(` markers in exact order,
    including those inside command/process substitutions and backticks), report
    `(stdin_redirected, stdout_redirected, stdin_payload, eager_redir_payloads)` from redirections
    immediately following `)`."""
    flags: list[tuple[bool, bool, str | None, tuple[str, ...]]] = []
    nested: list[str] = []
    quote: str | None = None
    escaped = False
    pending_heredocs: list[re.Pattern[str]] = []
    braces = 0
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == "$'":
            if ch == "\\":
                i += 2 if i + 1 < n else 1
                continue
            if ch == "'":
                quote = None
            i += 1
            continue
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            i += 1
            continue
        if quote == '"':
            if command.startswith("$$", i):
                i += 2
                continue
            if command.startswith("${", i):
                i = closing(command, i + 1, MAX_DEPTH) + 1
                continue
            if ch == "`" or command.startswith("$(", i):
                i = substitution(command, i, nested)
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if command.startswith("$$", i):
            i += 2
            continue
        if command.startswith("${", i):
            braces += 1
            i += 2
            continue
        if braces and ch == "}":
            braces -= 1
            i += 1
            continue
        if braces and ch in "()":
            i += 1
            continue
        if command.startswith("$'", i):
            quote = "$'"
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "#" and not braces and _is_comment_hash(command, i):
            nl = command.find("\n", i)
            if nl < 0:
                break
            i = nl
            continue
        if ch == "<" and (hd_match := _HEREDOC_START_RE.match(command, i)):
            delim = re.escape(_decode_heredoc_delim(hd_match.group(2)))
            pending_heredocs.append(re.compile(("^\t*" if hd_match.group(1) else "^") + delim + r"$", re.M))
            i = hd_match.end()
            continue
        if ch == "\n" and pending_heredocs:
            end_j, ok = after_bodies(command, i, pending_heredocs)
            pending_heredocs.clear()
            if not ok:
                break
            i = end_j
            continue
        if ch == "`" or command.startswith("$(", i):
            i = substitution(command, i, nested)
            continue
        if ch in "<>" and command.startswith("(", i + 1):
            k = closing(command, i + 1, MAX_DEPTH)
            nested.append(command[i + 2 : k])
            i = k + 1
            continue
        if command.startswith("((", i) and arithmetic(command, i):
            i = closing(command, i, shell=0) + 1
            continue
        if ch == "(":
            close_pos = _closing_shell(command, i)
            suffix = command[close_pos + 1 :] if close_pos < n else ""
            redir_substs: list[tuple[str, str | int | None]] = []
            fd0_kind, fd0_val = _eval_fd0_redirs(
                suffix, stop_at_sep=True, collect_redir_subst_fd0=redir_substs
            )
            line_start = command.rfind("\n", 0, close_pos + 1) + 1 if close_pos < n else 0
            sub_payload: str | None = None
            if fd0_kind == "herestring" and isinstance(fd0_val, str):
                sub_payload = fd0_val
            elif fd0_kind == "heredoc" and isinstance(fd0_val, int) and close_pos < n:
                sub_payload = _extract_subshell_heredoc(command, line_start, close_pos + 1, fd0_val)
            eager: list[str] = []
            for rs_k, rs_v in redir_substs:
                if rs_k == "herestring" and isinstance(rs_v, str):
                    eager.append(rs_v)
                elif rs_k == "heredoc" and isinstance(rs_v, int) and close_pos < n:
                    body_s = _extract_subshell_heredoc(command, line_start, close_pos + 1, rs_v)
                    if body_s is not None:
                        eager.append(body_s)
            flags.append((
                fd0_kind != "stdin",
                _text_has_stdout_redir(suffix, stop_at_sep=True),
                sub_payload,
                tuple(eager),
            ))
        i += 1
    if _depth < MAX_DEPTH:
        for inner in nested:
            flags.append((False, False, None, ()))
            flags.extend(_top_level_subshell_redirs(inner, _depth=_depth + 1))
    return flags


def _has_command_binary(command: str, binaries: frozenset[str], *, _depth: int = 0) -> bool:
    """True when any command part (unwrapping wrappers including timeout/xargs/env/sudo/eval/uv run/
    gcloud compute ssh/child shells and shell heredocs) invokes a binary in `binaries`."""
    if _depth > 3 or not command:
        return False
    sanitized = _REDACTED_PLACEHOLDER_RE.sub("REDACTED", command)
    parts = split_command(sanitized)
    unwrapped = [_unwrap_extra_wrappers(part.words) for part in parts]
    subshell_redirs = _top_level_subshell_redirs(sanitized)
    open_marker_stdin_redir: dict[int, bool] = {}
    open_marker_stdin_payload: dict[int, str] = {}
    close_marker_stdout_redir: dict[int, bool] = {}
    open_seen = 0
    marker_stack: list[bool] = []
    for p_idx, p_obj in enumerate(parts):
        if p_obj.marker == "(":
            if open_seen < len(subshell_redirs):
                in_r, out_r, sub_pay, eager_pays = subshell_redirs[open_seen]
            else:
                in_r, out_r, sub_pay, eager_pays = False, False, None, ()
            for e_pay in eager_pays:
                if _has_command_binary(e_pay, binaries, _depth=_depth + 1):
                    return True
            open_marker_stdin_redir[p_idx] = in_r
            if sub_pay is not None:
                open_marker_stdin_payload[p_idx] = sub_pay
            marker_stack.append(out_r)
            open_seen += 1
        elif p_obj.marker == ")":
            close_marker_stdout_redir[p_idx] = marker_stack.pop() if marker_stack else False

    def _reads_upstream_stdin(p_obj: Any, p_words: list[str], p_nested: str | None) -> bool:
        # If the downstream command explicitly redirects FD 0 (`<`, `0<`, `<<`, `<<<`, `<&-`) away from stdin,
        # it does not read the upstream pipe as its script.
        if _text_has_non_stdin_fd0_redir(p_obj.text):
            return False
        p_head = os.path.basename(p_words[0]).lower() if p_words else ""
        return (
            (p_head in _SHELL_WRAPPER_BINS and _parse_shell_invocation(p_words)[1])
            or (bool(p_nested) and _command_reads_stdin_shell(p_nested, _depth=_depth + 1))
        )

    def _enclosing_close(start_idx: int) -> int:
        """Return the index of the closing `)` for the subshell enclosing `start_idx`, or -1 if top-level."""
        depth = 0
        k = start_idx
        while k < len(parts):
            mk = parts[k].marker
            if mk == "(":
                depth += 1
            elif mk == ")":
                if depth > 0:
                    depth -= 1
                else:
                    return k
            k += 1
        return -1

    def _pipe_syntax_after_close(close_idx: int) -> int:
        """Return the part index where a pipe (`|`, not `||`) syntactically follows closing `)` at
        `close_idx`, or -1 when no pipe immediately follows (stopping at an outer `)`)."""
        k = close_idx + 1
        if k < len(parts) and not parts[k].marker and not parts[k].words:
            return (k + 1) if parts[k].sep == "|" else -1
        while k < len(parts) and parts[k].marker == "(":
            k += 1
        if k >= len(parts) or parts[k].marker == ")":
            return -1
        after_close = parts[k].lead.rsplit(")", 1)[-1]
        if after_close.startswith("|") and not after_close.startswith("||"):
            return close_idx + 1
        return -1

    def _pipe_after_close(close_idx: int) -> int:
        """Return the part index where stdout flows into a pipe (`|`, not `||`) after closing `)` at
        `close_idx`, or -1 when no pipe continues or post-subshell redirections divert FD-1 stdout."""
        if close_marker_stdout_redir.get(close_idx, False):
            return -1
        k = close_idx + 1
        if k < len(parts) and not parts[k].marker and not parts[k].words:
            if _text_has_stdout_redir(parts[k].text):
                return -1
        return _pipe_syntax_after_close(close_idx)

    def _trace_downstream_pipe(scan_start: int, initial_stack: list[list[bool]] | None = None) -> bool:
        """True if stdout/stdin entering at `scan_start` reaches a downstream shell reading stdin."""
        j = scan_start
        # Each subshell frame stores `[wrapper_stdin_redir, forwarded_to_stdout, inner_pipe_alive]`.
        sub_stack: list[list[bool]] = [list(f) for f in initial_stack] if initial_stack else []
        while j < len(parts):
            marker = parts[j].marker
            if marker == "(":
                is_redir = open_marker_stdin_redir.get(j, False)
                if not sub_stack:
                    if is_redir:
                        break
                    sub_stack.append([False, False, False])
                else:
                    # Determine if this nested subshell receives stdin from the parent's internal pipe.
                    prev_p = parts[j - 1] if j > 0 else None
                    from_parent_pipe = bool(
                        prev_p is not None
                        and (
                            prev_p.sep == "|"
                            or (prev_p.marker == ")" and _pipe_syntax_after_close(j - 1) != -1)
                        )
                    )
                    parent_frame = sub_stack[-1]
                    parent_blocks = (not parent_frame[2]) if from_parent_pipe else parent_frame[0]
                    sub_stack.append([parent_blocks or is_redir, False, False])
                j += 1
                continue
            if marker == ")":
                closed_frame = sub_stack.pop() if sub_stack else None
                if not sub_stack:
                    if closed_frame is not None and not closed_frame[1]:
                        break
                    if close_marker_stdout_redir.get(j, False):
                        break
                    nxt_after = _pipe_after_close(j)
                    if nxt_after != -1:
                        j = nxt_after
                        continue
                    k_next = j + 1
                    if k_next < len(parts) and not parts[k_next].marker and not parts[k_next].words:
                        if _text_has_stdout_redir(parts[k_next].text):
                            break
                        k_next += 1
                    # Earlier stdout inside an enclosing subshell still flows out of its closing `)`,
                    # even if later commands (e.g. `; echo done >&2`) run before the outer `)`.
                    outer_close = _enclosing_close(k_next)
                    if outer_close != -1:
                        j = outer_close
                        continue
                    break
                child_out = bool(
                    closed_frame is not None
                    and closed_frame[1]
                    and not close_marker_stdout_redir.get(j, False)
                )
                nxt_syn = _pipe_syntax_after_close(j)
                if nxt_syn != -1:
                    sub_stack[-1][2] = child_out and (_pipe_after_close(j) != -1)
                    j = nxt_syn
                    continue
                sub_stack[-1][2] = False
                if child_out:
                    sub_stack[-1][1] = True
                j += 1
                continue
            redir_substs: list[tuple[str, str | int | None]] = []
            fd0_kind_j = _eval_fd0_redirs(parts[j].text, collect_redir_subst_fd0=redir_substs)[0]
            cmd_disconnects_stdin = bool(parts[j].words and fd0_kind_j != "stdin")
            redir_subst_reads_stdin = any(k == "stdin" for k, _ in redir_substs)
            down_words, down_nested = unwrapped[j]
            if not sub_stack:
                if _text_substitutions_read_stdin(parts[j].text, _depth=_depth + 1) or redir_subst_reads_stdin:
                    return True
                if cmd_disconnects_stdin:
                    break
                if _reads_upstream_stdin(parts[j], down_words, down_nested):
                    return True
                if not _command_forwards_stdin(down_words, down_nested, _depth=_depth + 1):
                    break
                if parts[j].words and _text_has_stdout_redir(parts[j].text):
                    break
                if parts[j].sep == "|":
                    j += 1
                    continue
                outer_close = _enclosing_close(j + 1)
                if outer_close != -1:
                    j = outer_close
                    continue
                break
            # Inside a subshell: track exact stdin -> inner pipe -> subshell stdout flow.
            frame = sub_stack[-1]
            from_inner_pipe = parts[j].lead.endswith("|") and not parts[j].lead.endswith("||")
            stage_stdin_alive = frame[2] if from_inner_pipe else not frame[0]
            if stage_stdin_alive and (
                _text_substitutions_read_stdin(parts[j].text, _depth=_depth + 1) or redir_subst_reads_stdin
            ):
                return True
            reads_here = stage_stdin_alive and not cmd_disconnects_stdin
            if reads_here and _reads_upstream_stdin(parts[j], down_words, down_nested):
                return True
            writes_stdout = (
                reads_here
                and bool(parts[j].words)
                and _command_forwards_stdin(down_words, down_nested, _depth=_depth + 1)
                and not _text_has_stdout_redir(parts[j].text)
            )
            if parts[j].sep == "|":
                frame[2] = writes_stdout
            else:
                frame[2] = False
                if writes_stdout:
                    frame[1] = True
            j += 1
        return False

    for idx, (part, (words, nested_body)) in enumerate(zip(parts, unwrapped)):
        if part.marker == "(" and idx in open_marker_stdin_payload:
            if _trace_downstream_pipe(idx + 1, [[False, False, False]]):
                if _has_command_binary(open_marker_stdin_payload[idx], binaries, _depth=_depth + 1):
                    return True
            continue
        if nested_body and _has_command_binary(nested_body, binaries, _depth=_depth + 1):
            return True
        head = os.path.basename(words[0]).lower() if words else ""
        if head in binaries:
            return True
        reads_stdin_shell = (
            (head in _SHELL_WRAPPER_BINS and _parse_shell_invocation(words)[1])
            or (bool(nested_body) and _command_reads_stdin_shell(nested_body, _depth=_depth + 1))
        )
        redir_substs_p: list[tuple[str, str | int | None]] = []
        fd0_kind, fd0_val = _eval_fd0_redirs(part.text, collect_redir_subst_fd0=redir_substs_p)
        for rs_kind, rs_val in redir_substs_p:
            if rs_kind == "herestring" and isinstance(rs_val, str):
                if _has_command_binary(rs_val, binaries, _depth=_depth + 1):
                    return True
            elif rs_kind == "heredoc" and isinstance(rs_val, int) and rs_val < len(part.heredocs):
                if _has_command_binary(part.heredocs[rs_val], binaries, _depth=_depth + 1):
                    return True
        active_payloads: list[str] = []
        if fd0_kind == "heredoc" and isinstance(fd0_val, int) and fd0_val < len(part.heredocs):
            active_payloads.append(part.heredocs[fd0_val])
        elif fd0_kind == "herestring" and isinstance(fd0_val, str):
            active_payloads.append(fd0_val)
        if active_payloads and part.words:
            feeds_shell = reads_stdin_shell
            if (
                not feeds_shell
                and _command_forwards_stdin(words, nested_body, _depth=_depth + 1)
                and not _text_has_stdout_redir(part.text)
            ):
                scan_start = -1
                if part.sep == "|":
                    scan_start = idx + 1
                else:
                    # Source command may sit inside a subshell whose closing `)` feeds a pipe,
                    # e.g. `(cat <<< 'mail demo') | bash` or `(cat <<'END'\n...\nEND\n) | bash`.
                    k = idx + 1
                    inner_depth = 0
                    while k < len(parts):
                        mk = parts[k].marker
                        if mk == "(":
                            inner_depth += 1
                        elif mk == ")":
                            if inner_depth > 0:
                                inner_depth -= 1
                            else:
                                if close_marker_stdout_redir.get(k, False):
                                    break
                                nxt_after = _pipe_after_close(k)
                                if nxt_after != -1:
                                    scan_start = nxt_after
                                    break
                        k += 1
                if scan_start != -1:
                    feeds_shell = _trace_downstream_pipe(scan_start)
            if feeds_shell:
                for body in active_payloads:
                    if _has_command_binary(body, binaries, _depth=_depth + 1):
                        return True
    return False


def _unquoted_shell_flags(command: str) -> set[str]:
    """Shell operator/expansion flags that actually take effect outside quotes (or inside double quotes for expansions),
    plus `chain_newline` whenever a command spans multiple lines."""
    flags: set[str] = set()
    if "\n" in command.strip():
        flags.add("chain_newline")
    quote: str | None = None
    escaped = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            i += 1
            continue
        if quote == '"':
            if ch == '"':
                quote = None
            elif ch == "`":
                flags.add("cmd_subst")
            elif ch == "$":
                nxt = command[i + 1 : i + 2]
                if nxt == "(":
                    flags.add("cmd_subst")
                elif nxt and (nxt.isalnum() or nxt in _SPECIAL_VAR_CHARS):
                    flags.add("var_expand")
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if command[i : i + 2] == "&&":
            flags.add("chain_and")
            i += 2
            continue
        if command[i : i + 2] == "||":
            flags.add("chain_or")
            i += 2
            continue
        if ch == "&":
            prev = command[i - 1] if i > 0 else ""
            nxt = command[i + 1 : i + 2]
            if prev not in (">", "<") and nxt != ">":
                flags.add("chain_and")
        elif ch == ";":
            flags.add("chain_semi")
        elif ch == "\n":
            if command[:i].strip() and command[i + 1 :].strip():
                flags.add("chain_newline")
        elif ch == "|":
            flags.add("pipe")
        elif ch == "`":
            flags.add("cmd_subst")
        elif ch == "$":
            nxt = command[i + 1 : i + 2]
            if nxt == "(":
                flags.add("cmd_subst")
            elif nxt and (nxt.isalnum() or nxt in _SPECIAL_VAR_CHARS):
                flags.add("var_expand")
        elif ch == "{":
            if re.match(r"\{[^{}\s,]+,[^{}\s]+\}", command[i:]):
                flags.add("brace_expand")
        i += 1
    if quote is not None:
        flags.add("unclosed_quote")
    return flags


def _strip_global_options(tokens: list[str]) -> list[str]:
    """Strip common global options between `git`/`gh` and their subcommand so restricted checks match."""
    if len(tokens) < 2:
        return tokens
    binary = os.path.basename(tokens[0])
    if binary == "git":
        val_opts = _GIT_VALUE_OPTS
    elif binary == "gh":
        val_opts = _GH_VALUE_OPTS
    else:
        return tokens
    rest = [binary]
    i = 1
    while i < len(tokens) and tokens[i].startswith("-") and tokens[i] != "--":
        tok = tokens[i]
        if tok in val_opts:
            i += 2
            continue
        if any(tok.startswith(opt + "=") for opt in val_opts if opt.startswith("--")):
            i += 1
            continue
        if binary == "git" and len(tok) > 2 and tok[:2] in ("-C", "-c"):
            i += 1
            continue
        if binary == "gh" and len(tok) > 2 and tok[:2] == "-R":
            i += 1
            continue
        i += 1
    rest.extend(tokens[i:])
    return rest


def _extract_primary_segment(command: str) -> str:
    """Pick the primary non-cd segment of a chained shell command for prefix classification."""
    segments = _split_shell_segments(command)
    for seg in segments:
        first = seg.split(None, 1)[0] if seg.split() else ""
        if first != "cd":
            return seg
    return segments[0] if segments else ""


def _unwrap_wrapper_tokens(tokens: list[str]) -> tuple[list[str], bool]:
    """Skip leading env assignments and `_WRAPPER_BINS` (respecting value-taking options), returning `(rest, saw_wrapper)`."""
    idx = 0
    saw_wrapper = False
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    while idx < len(tokens) and os.path.basename(tokens[idx]) in _WRAPPER_BINS:
        wrapper = os.path.basename(tokens[idx])
        saw_wrapper = True
        idx += 1
        valued = _SUDO_VALUE_OPTS if wrapper == "sudo" else WRAPPER_OPTIONS.get(wrapper, set())
        opts_done = False
        while idx < len(tokens):
            tok = tokens[idx]
            if not opts_done and tok == "--":
                idx += 1
                opts_done = True
                if wrapper != "env":
                    break
                continue
            if not opts_done and tok.startswith("-"):
                _, _, idx = option_at(tokens, idx, valued)
                continue
            if _ENV_ASSIGN_RE.match(tok) or (not opts_done and wrapper == "timeout" and NUMBER.match(tok)):
                idx += 1
                continue
            break
    return tokens[idx:], saw_wrapper


def _primary_tokens(command: str) -> list[str]:
    primary = _strip_unquoted_pipe(_extract_primary_segment(command))
    try:
        tokens = shlex.split(primary)
    except ValueError:
        tokens = primary.split()
    unwrapped, _ = _unwrap_wrapper_tokens(tokens)
    return unwrapped


def _tokens_match_rules(tokens: list[str], rules: Iterable[str]) -> bool:
    if not tokens:
        return False
    for rule in rules:
        rule_tokens = rule.split()
        if rule_tokens and len(tokens) >= len(rule_tokens) and tokens[: len(rule_tokens)] == rule_tokens:
            return True
    return False


def analyze_command(command: str) -> tuple[str, list[str]]:
    """Return `(normalized_prefix, sorted_shape_flags)` for a shell command string."""
    cmd = _strip_surrogates(str(command or "")).strip()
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
    flags.update(_unquoted_shell_flags(cmd) & _METACHAR_FLAGS)

    primary = _strip_unquoted_pipe(_extract_primary_segment(_scrub_secrets(cmd, shell_command=True)))

    try:
        tokens = shlex.split(primary)
    except ValueError:
        tokens = primary.split()

    tokens, saw_wrapper = _unwrap_wrapper_tokens(tokens)
    if saw_wrapper:
        flags.add("wrapper_bin")
    idx = 0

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
    """True iff the command falls under a default ask or deny, or one of the 3 owner-only ask-first safety boundaries."""
    text = f"{command} {prefix}".strip()
    if not text:
        return False
    prefix = prefix or analyze_command(command)[0]
    if any(covers(rule, prefix) for rule in (*DEFAULT_ASK, *DEFAULT_DENY)):
        return True
    if any(pat.search(text) for pat in _ASK_FIRST_PATTERNS):
        return True
    if _has_command_binary(command, _MAIL_BINS):
        return True
    tokens = _primary_tokens(command)
    stripped = _strip_global_options(tokens)
    if stripped != tokens:
        if _tokens_match_rules(stripped, (*DEFAULT_ASK, *DEFAULT_DENY)):
            return True
        stripped_text = " ".join(stripped)
        if any(pat.search(stripped_text) for pat in _ASK_FIRST_PATTERNS):
            return True
    return False


def _prefix_in_default_allow(prefix: str, command: str = "") -> bool:
    if any(covers(rule, prefix) for rule in DEFAULT_ALLOW):
        return True
    if command:
        return _tokens_match_rules(_primary_tokens(command), DEFAULT_ALLOW)
    return False


def _prefix_in_allowed(prefix: str, command: str = "") -> bool:
    if _prefix_in_default_allow(prefix, command):
        return True
    user_allow = _user_allow_prefixes()
    if any(covers(rule, prefix) for rule in user_allow):
        return True
    if command:
        return _tokens_match_rules(_primary_tokens(command), user_allow)
    return False


def _user_manifest_prefixes(buckets: tuple[str, ...]) -> tuple[str, ...]:
    """Optional synced prefixes from ~/.claude/harness/permissions.json for `buckets`."""
    try:
        data = json.loads(Path(harness_home("permissions.json")).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return ()
        found: set[str] = set()
        for bucket in buckets:
            entries = data.get(bucket)
            if isinstance(entries, list):
                found.update(str(x).strip() for x in entries if isinstance(x, str) and x.strip())
        return tuple(sorted(found, key=len, reverse=True))
    except (OSError, ValueError):
        return ()


def _user_allow_prefixes() -> tuple[str, ...]:
    """Optional synced allow prefixes from ~/.claude/harness/permissions.json."""
    return _user_manifest_prefixes(("allow",))


def is_auto_allowed(command: str) -> bool:
    """True when `command` is a clean, non-ask-first, non-SSH, non-chained command whose prefix is already
    auto-allowed (in DEFAULT_ALLOW or synced permissions.json)."""
    cmd = str(command or "").strip()
    if not cmd:
        return False
    prefix, flags = analyze_command(cmd)
    if not prefix or is_ask_first(cmd, prefix):
        return False
    if set(flags) & {"ssh_vm", "abs_bin_path", "leading_cd", "wrapper_bin"}:
        return False
    if _unquoted_shell_flags(cmd):
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    if not tokens or _ENV_ASSIGN_RE.match(tokens[0]):
        return False
    if os.path.basename(tokens[0]) == "cd" or os.path.basename(tokens[0]) in _WRAPPER_BINS:
        return False
    restricted = (*DEFAULT_ASK, *DEFAULT_DENY, *_user_manifest_prefixes(("ask", "deny")))
    stripped_tokens = _strip_global_options(tokens)
    if _tokens_match_rules(tokens, restricted) or _tokens_match_rules(stripped_tokens, restricted):
        return False
    allow_rules = (*DEFAULT_ALLOW, *_user_allow_prefixes())
    return _tokens_match_rules(tokens, allow_rules) or any(covers(rule, prefix) for rule in allow_rules)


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
    if source == "sandbox_bypass":
        ev_flags = set(ev.get("shape_flags") or ())
        cmd = str(ev.get("redacted_command") or "")
        lossy = not cmd or cmd.endswith("…") or "chain_newline" in ev_flags or "<redacted-" in cmd
        stale_ask = bool(ev.get("ask_first")) and lossy
        if not stale_ask and not (lossy and ev_flags) and is_auto_allowed(cmd):
            return True
    return False


def _repo_name(repo: str, cwd: str) -> str:
    if repo:
        return repo
    if cwd:
        try:
            p = Path(canonical_path(cwd))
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
    redacted_cmd = redact_text(command, max_chars=MAX_CMD_CHARS, shell_command=True)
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
            "command": redact_text(command, max_chars=MAX_CMD_CHARS, shell_command=True),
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


def _unescape_truncated_json_string(raw: str) -> str:
    """Decode a truncated JSON string literal (leading `"` already stripped) without losing content."""
    escapes = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f"}
    hex_digits = frozenset("0123456789abcdefABCDEF")
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\":
            if i + 1 == n:
                break
            nxt = raw[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if nxt == "u":
                if i + 6 <= n and all(c in hex_digits for c in raw[i + 2 : i + 6]):
                    code = int(raw[i + 2 : i + 6], 16)
                    if 0xD800 <= code <= 0xDBFF:
                        if (
                            i + 12 <= n
                            and raw[i + 6 : i + 8] == "\\u"
                            and all(c in hex_digits for c in raw[i + 8 : i + 12])
                            and 0xDC00 <= int(raw[i + 8 : i + 12], 16) <= 0xDFFF
                        ):
                            try:
                                out.append(json.loads(f'"{raw[i : i + 12]}"'))
                                i += 12
                                continue
                            except ValueError:
                                pass
                        # Unpaired high surrogate (or truncated mid-low-surrogate): skip only this escape.
                        i += 6
                        continue
                    if 0xDC00 <= code <= 0xDFFF:
                        i += 6
                        continue
                    try:
                        out.append(json.loads(f'"{raw[i : i + 6]}"'))
                        i += 6
                        continue
                    except ValueError:
                        pass
                elif i + 6 > n and all(c in hex_digits for c in raw[i + 2 :]):
                    # Truncated mid-\uXXXX escape at the end of compact output.
                    break
        out.append(ch)
        i += 1
    return _strip_surrogates("".join(out))


def _has_unescaped_closing_quote(text: str) -> bool:
    if len(text) < 2 or not text.endswith('"'):
        return False
    bs = 0
    i = len(text) - 2
    while i >= 0 and text[i] == "\\":
        bs += 1
        i -= 1
    return bs % 2 == 0


def _has_unescaped_interior_quote(body: str) -> bool:
    """True if `body` (the text after an opening `"`) contains any unescaped `"`."""
    escaped = False
    for ch in body:
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            return True
    return False


def _decode_agy_arg(value: Any, *, allow_truncated: bool = False) -> Any:
    """Decode JSON-stringified tool_call args from agy transcripts (e.g. '"true"' or '"\\"git status\\""')."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.lower() == "true":
            return True
        if stripped.lower() == "false":
            return False
        if stripped.startswith('"'):
            if _has_unescaped_closing_quote(stripped):
                try:
                    decoded = json.loads(stripped)
                    if isinstance(decoded, str):
                        return _strip_surrogates(decoded)
                except ValueError:
                    pass
            if allow_truncated:
                body = stripped[1:-1] if _has_unescaped_closing_quote(stripped) else stripped[1:]
                if not _has_unescaped_interior_quote(body):
                    return _unescape_truncated_json_string(body)
        return _strip_surrogates(value)
    return value


def _decode_agy_command(value: Any) -> tuple[Any, bool]:
    """Decode an agy PLANNER_RESPONSE `CommandLine` arg, returning `(decoded, compact_truncated)`."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith('"'):
            if _has_unescaped_closing_quote(stripped):
                try:
                    decoded = json.loads(stripped)
                    if isinstance(decoded, str):
                        return _strip_surrogates(decoded), False
                except ValueError:
                    pass
                body = stripped[1:-1]
                if not _has_unescaped_interior_quote(body):
                    return _unescape_truncated_json_string(body), True
                return _strip_surrogates(value), False
            body = stripped[1:]
            if not _has_unescaped_interior_quote(body):
                return _unescape_truncated_json_string(body), True
            return _strip_surrogates(value), False
    return _decode_agy_arg(value), False


def _infer_repo_from_command(command: str) -> str:
    """Infer canonical repository name from an existing local workspace path inside `command`, or `"unknown"`."""
    for match in _LOCAL_PROJECT_RE.finditer(command or ""):
        proj_path = match.group(1)
        if proj_path.startswith("//"):
            continue
        try:
            if not os.path.isdir(proj_path):
                continue
            return Path(canonical_path(proj_path)).name
        except OSError:
            continue
    return "unknown"


def _transcript_session_id(file_path: Path, default_cli: str) -> str:
    if default_cli == "gemini":
        parts = file_path.parts
        if len(parts) >= 4 and parts[-2] == "logs" and parts[-3] == ".system_generated":
            return parts[-4]
        return file_path.parent.name
    return file_path.stem


def _extract_transcript_events(obj: dict[str, Any], default_cli: str, file_path: Path) -> list[dict[str, Any]]:
    """Extract CLI-native approval/sandbox-bypass prompts from one JSONL transcript object."""
    events: list[dict[str, Any]] = []
    # 1) Direct flat tool invocation dict (legacy/test shape).
    tool = obj.get("tool") or obj.get("tool_name") or obj.get("name") or ""
    args = obj.get("args") or obj.get("tool_input") or obj.get("input") or {}
    if isinstance(args, dict):
        bypass = _decode_agy_arg(args.get("BypassSandbox")) is True
        cmd_raw = _decode_agy_arg(args.get("CommandLine"))
        if bypass and isinstance(cmd_raw, str) and cmd_raw.strip() and not is_auto_allowed(cmd_raw):
            prefix, flags = analyze_command(cmd_raw)
            events.append({
                "ts": str(obj.get("timestamp") or obj.get("ts") or now_iso()),
                "cli": default_cli,
                "repo": _repo_name(str(obj.get("repo") or ""), str(obj.get("cwd") or "")),
                "session_id": str(obj.get("session_id") or _transcript_session_id(file_path, default_cli)),
                "source": "transcript",
                "tool": str(tool or "run_command"),
                "prefix": prefix,
                "shape_flags": flags,
                "ask_first": is_ask_first(cmd_raw, prefix),
                "redacted_command": redact_text(cmd_raw, max_chars=MAX_CMD_CHARS, shell_command=True),
                "reason": "BypassSandbox approval requested",
            })
        elif args.get("sandbox_permissions") == "require_escalated" and isinstance(args.get("cmd") or args.get("command"), str):
            cmd = str(args.get("cmd") or args.get("command"))
            prefix, flags = analyze_command(cmd)
            events.append({
                "ts": str(obj.get("timestamp") or obj.get("ts") or now_iso()),
                "cli": "codex",
                "repo": _repo_name(str(obj.get("repo") or ""), str(obj.get("cwd") or "")),
                "session_id": str(obj.get("session_id") or file_path.stem),
                "source": "transcript",
                "tool": str(tool or "exec_command"),
                "prefix": prefix,
                "shape_flags": flags,
                "ask_first": is_ask_first(cmd, prefix),
                "redacted_command": redact_text(cmd, max_chars=MAX_CMD_CHARS, shell_command=True),
                "reason": "Escalated sandbox approval requested",
            })

    # 2) Antigravity (agy) PLANNER_RESPONSE entries with nested `tool_calls`.
    tool_calls = obj.get("tool_calls")
    if obj.get("type") == "PLANNER_RESPONSE" and isinstance(tool_calls, list):
        ts = str(obj.get("created_at") or obj.get("timestamp") or now_iso())
        sess = str(obj.get("session_id") or _transcript_session_id(file_path, default_cli))
        repo = _repo_name(str(obj.get("repo") or ""), str(obj.get("cwd") or ""))
        for tc in tool_calls:
            if not isinstance(tc, dict) or tc.get("name") != "run_command":
                continue
            tc_args = tc.get("args")
            if not isinstance(tc_args, dict):
                continue
            if _decode_agy_arg(tc_args.get("BypassSandbox")) is not True:
                continue
            cmd, compact_truncated = _decode_agy_command(tc_args.get("CommandLine"))
            if not isinstance(cmd, str) or not cmd.strip() or (not compact_truncated and is_auto_allowed(cmd)):
                continue
            prefix, flags = analyze_command(cmd)
            ev_repo = repo if repo != "unknown" else _infer_repo_from_command(cmd)
            ev: dict[str, Any] = {
                "ts": ts,
                "cli": default_cli,
                "repo": ev_repo,
                "session_id": sess,
                "source": "transcript",
                "tool": "run_command",
                "prefix": prefix,
                "shape_flags": flags,
                "ask_first": is_ask_first(cmd, prefix),
                "redacted_command": redact_text(cmd, max_chars=MAX_CMD_CHARS, shell_command=True),
                "reason": "BypassSandbox approval requested",
            }
            if compact_truncated:
                ev["_truncated_command"] = True
            events.append(ev)
    return events


_CODEX_APPROVAL_ID_RE = re.compile(r'id:\s*"([^"]+)"')
_CODEX_DECISION_RE = re.compile(r"decision:\s*([a-z_]+)")
_CODEX_LOGS_DB_RE = re.compile(r"^logs_(\d+)\.sqlite$")


def _codex_logs_db(root: Path) -> Path | None:
    """Return the highest-numbered `logs_<N>.sqlite` under `root`, or None."""
    candidates: list[tuple[int, Path]] = []
    try:
        for entry in root.iterdir():
            if not entry.is_file():
                continue
            match = _CODEX_LOGS_DB_RE.match(entry.name)
            if match:
                candidates.append((int(match.group(1)), entry))
    except OSError:
        return None
    if candidates:
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        return candidates[0][1]
    fallback = root / "logs_2.sqlite"
    return fallback if fallback.is_file() else None


def _unwrap_shell_command(command: Any) -> str:
    if isinstance(command, list):
        if len(command) == 3 and Path(str(command[0])).name in ("sh", "bash", "zsh") and command[1] in ("-c", "-lc"):
            return str(command[2])
        return shlex.join(str(tok) for tok in command)
    return str(command or "")


def scan_codex_approvals(
    *,
    since_days: int = 7,
    codex_home: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Scan Codex's newest `logs_<N>.sqlite` for interactive `exec_approval` and `patch_approval`
    submissions and correlate `exec_approval` IDs with `CommandExecution` items in sessions JSONL."""
    root = Path(codex_home) if codex_home is not None else Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    db = _codex_logs_db(root)
    if db is None:
        return []
    cutoff = dt.datetime.now(dt.timezone.utc).timestamp() - max(1, int(since_days)) * 86400
    approvals: dict[tuple[str, str], tuple[int, str, str]] = {}
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = con.execute(
                "SELECT ts, thread_id, feedback_log_body FROM logs "
                "WHERE target = 'codex_core::session::handlers' "
                "AND (feedback_log_body LIKE '%operation=\"exec_approval\"%' "
                "OR feedback_log_body LIKE '%operation=\"patch_approval\"%') "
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
        op_kind = "patch_approval" if 'operation="patch_approval"' in body_s else "exec_approval"
        m_id = _CODEX_APPROVAL_ID_RE.search(body_s)
        if not m_id:
            continue
        item_id = m_id.group(1)
        m_dec = _CODEX_DECISION_RE.search(body_s)
        decision = m_dec.group(1) if m_dec else "unknown"
        tid = str(thread_id or "")
        approvals[(op_kind, item_id)] = (int(ts_val or 0), tid, decision)
        if tid:
            thread_ids.add(tid)

    if not approvals:
        return []

    exec_ids = {item_id for op_kind, item_id in approvals if op_kind == "exec_approval"}
    exec_details: dict[str, tuple[str, str, str]] = {}
    thread_cwds: dict[str, str] = {}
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
            matched_tid = next((tid for tid in thread_ids if tid in file_path.name), "")
            has_exec = any(eid in text for eid in exec_ids)
            if not has_exec and not matched_tid:
                continue
            for line in text.splitlines():
                if matched_tid and matched_tid not in thread_cwds and '"cwd"' in line:
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        obj = None
                    if isinstance(obj, dict):
                        payload = obj.get("payload")
                        item = payload.get("item") if isinstance(payload, dict) else None
                        raw_cwd = ""
                        if isinstance(item, dict) and isinstance(item.get("cwd"), str):
                            raw_cwd = item["cwd"]
                        elif isinstance(payload, dict) and isinstance(payload.get("cwd"), str):
                            raw_cwd = payload["cwd"]
                        if raw_cwd.startswith("file://"):
                            raw_cwd = raw_cwd[len("file://"):]
                        if raw_cwd:
                            thread_cwds[matched_tid] = raw_cwd
                if not has_exec or not any(eid in line for eid in exec_ids):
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
                if eid not in exec_ids:
                    continue
                raw_cwd = str(item.get("cwd") or "")
                if raw_cwd.startswith("file://"):
                    raw_cwd = raw_cwd[len("file://"):]
                cmd_str = _unwrap_shell_command(item.get("command"))
                ts_iso = str(obj.get("timestamp") or "")
                exec_details[eid] = (ts_iso, raw_cwd, cmd_str)

    found: list[dict[str, Any]] = []
    for (op_kind, item_id), (ts_val, tid, decision) in approvals.items():
        if op_kind == "patch_approval":
            ts_iso = dt.datetime.fromtimestamp(ts_val, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts_val else now_iso()
            found.append({
                "ts": ts_iso,
                "cli": "codex",
                "repo": _repo_name("", thread_cwds.get(tid, "")),
                "session_id": tid,
                "source": "codex_patch_approval",
                "tool": "apply_patch",
                "prefix": "apply_patch",
                "shape_flags": [],
                "ask_first": False,
                "redacted_command": f"apply_patch ({item_id})",
                "reason": f"Codex patch_approval ({decision})",
            })
            continue
        ts_iso, raw_cwd, cmd_str = exec_details.get(item_id, ("", "", ""))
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
            "redacted_command": redact_text(cmd_str, max_chars=MAX_CMD_CHARS, shell_command=True),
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
            if default_cli == "gemini" and "chunks" in file_path.parts:
                continue
            if file_path.name == "transcript_full.jsonl" and (file_path.parent / "transcript.jsonl").is_file():
                continue
            try:
                if file_path.stat().st_mtime < cutoff:
                    continue
                text = file_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line_no, line in enumerate(text.splitlines(), 1):
                if "BypassSandbox" not in line and "require_escalated" not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                for call_idx, ev in enumerate(_extract_transcript_events(obj, default_cli, file_path)):
                    key = (ev["cli"], ev["session_id"], str(file_path), line_no, call_idx, ev["redacted_command"])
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
    _session_transcript_repos: dict[tuple[str, str], dict[str, str]] | None = None,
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

    def _in_window(ev: dict[str, Any]) -> bool:
        when = parse_iso(ev.get("ts"))
        return when is None or when >= cutoff

    def _prefer_repo_spelling(existing: str | None, candidate: str) -> str:
        if not existing:
            return candidate
        return min(existing, candidate, key=lambda s: (not any(c.isupper() for c in s), s))

    def _event_sort_key(ev: dict[str, Any]) -> tuple[Any, ...]:
        return (
            str(ev.get("redacted_command") or ""),
            str(ev.get("repo") or "").lower(),
            str(ev.get("repo") or ""),
            bool(ev.get("ask_first")),
            tuple(str(f) for f in (ev.get("shape_flags") or ())),
            str(ev.get("prefix") or ""),
            str(ev.get("ts") or ""),
        )

    events = [ev for ev in events if _in_window(ev)]
    if include_transcripts:
        # Map `(cli, session_id, redacted_command)` to available hook metadata `(repo_low, ask_first)`.
        hook_pool: dict[tuple[str, str, str], list[tuple[str, bool]]] = {}
        for ev in events:
            if _is_guard_refusal(ev) or _is_noisy_event(ev):
                continue
            sess = str(ev.get("session_id") or "")
            cmd = str(ev.get("redacted_command") or "")
            if sess and cmd:
                k = (str(ev.get("cli") or "").lower(), sess, cmd)
                h_repo = str(ev.get("repo") or "unknown").lower()
                h_ask = bool(ev.get("ask_first"))
                hook_pool.setdefault(k, []).append((h_repo, h_ask))
        for meta_list in hook_pool.values():
            meta_list.sort()
        tr_window = [ev for ev in scan_transcripts(since_days=days) if _in_window(ev)]
        if _session_transcript_repos is not None:
            for ev in tr_window:
                ev_cli = str(ev.get("cli") or "").lower()
                sess = str(ev.get("session_id") or "")
                ev_repo = str(ev.get("repo") or "")
                if sess and ev_repo and ev_repo != "unknown":
                    bucket = _session_transcript_repos.setdefault((ev_cli, sess), {})
                    low = ev_repo.lower()
                    bucket[low] = _prefer_repo_spelling(bucket.get(low), ev_repo)

        def _consume_exact_batch(candidates: list[tuple[int, dict[str, Any]]]) -> list[tuple[int, dict[str, Any]]]:
            """Match exact `(cli, session_id, redacted_command)` transcript candidates against `hook_pool`
            in deterministic priority order: same repo + same ask_first, then same repo, then same ask_first,
            then any remaining matching command."""
            remaining = list(candidates)
            for tier in (0, 1, 2, 3):
                next_rem: list[tuple[int, dict[str, Any]]] = []
                for idx, ev in remaining:
                    ev_cli = str(ev.get("cli") or "").lower()
                    sess = str(ev.get("session_id") or "")
                    cmd = str(ev.get("redacted_command") or "")
                    k = (ev_cli, sess, cmd)
                    avail = hook_pool.get(k) if (sess and cmd) else None
                    if not avail:
                        next_rem.append((idx, ev))
                        continue
                    ev_repo = str(ev.get("repo") or "unknown").lower()
                    ev_ask = bool(ev.get("ask_first"))
                    pick = -1
                    for j, (h_repo, h_ask) in enumerate(avail):
                        same_repo = h_repo != "unknown" and ev_repo != "unknown" and h_repo == ev_repo
                        same_ask = h_ask == ev_ask
                        if (
                            (tier == 0 and same_repo and same_ask)
                            or (tier == 1 and same_repo)
                            or (tier == 2 and same_ask)
                            or tier == 3
                        ):
                            pick = j
                            break
                    if pick != -1:
                        avail.pop(pick)
                    else:
                        next_rem.append((idx, ev))
                remaining = next_rem
            return remaining

        # Two-pass reconciliation: reserve exact matches first (in deterministic content order)
        # so a compact-truncated prefix never steals a hook record needed by a subsequent exact occurrence.
        kept_indices: set[int] = set()
        exact_candidates: list[tuple[int, dict[str, Any]]] = []
        deferred_truncated: list[tuple[int, dict[str, Any]]] = []
        for idx, ev in enumerate(tr_window):
            if ev.get("_truncated_command"):
                deferred_truncated.append((idx, ev))
            else:
                exact_candidates.append((idx, ev))
        exact_candidates.sort(key=lambda pair: (_event_sort_key(pair[1]), pair[0]))
        for idx, _ in _consume_exact_batch(exact_candidates):
            kept_indices.add(idx)

        def _trunc_prefix(cmd_text: str) -> str:
            if cmd_text.endswith("…"):
                return cmd_text[:-1]
            if cmd_text.endswith("..."):
                return cmd_text[:-3]
            return cmd_text

        def _is_uuid_prefix(token: str) -> bool:
            if not (1 <= len(token) <= 36):
                return False
            hex_chars = "0123456789abcdefABCDEF"
            for pos, ch in enumerate(token):
                if pos in (8, 13, 18, 23):
                    if ch != "-":
                        return False
                elif ch not in hex_chars:
                    return False
            return True

        def _is_ipv4_prefix(token: str) -> bool:
            if not token or token.startswith(".") or ".." in token:
                return False
            octets = token.split(".")
            if len(octets) > 4:
                return False
            for part in octets:
                if part == "":
                    continue
                if not (part.isascii() and part.isdigit()) or len(part) > 3 or int(part) > 255:
                    return False
            return True

        def _matches_truncated_redacted_prefix(prefix_cmd: str, hook_cmd: str) -> bool:
            """True when `prefix_cmd` matches `hook_cmd` up to a trailing partial UUID/IPv4/secret
            that was redacted into `<redacted-*>` in the complete hook command."""
            limit = min(len(prefix_cmd), len(hook_cmd))
            k = 0
            while k < limit and prefix_cmd[k] == hook_cmd[k]:
                k += 1
            if k == 0:
                return False
            prefix_tail = prefix_cmd[k:]
            hook_tail = hook_cmd[k:]
            if not prefix_tail or any(ch.isspace() for ch in prefix_tail):
                return False
            if hook_tail.startswith("<redacted-ip>"):
                return _is_ipv4_prefix(prefix_tail)
            if hook_tail.startswith("<redacted-id>"):
                return _is_uuid_prefix(prefix_tail)
            if hook_tail.startswith(("<redacted-secret>", "<redacted-key>")):
                return True
            return False

        # Exact matches first (in deterministic content + affinity order), then order-independent maximum
        # bipartite matching per (cli, session_id) prioritizing longest prefixes and best affinity.
        deferred_truncated.sort(
            key=lambda pair: (
                -len(_trunc_prefix(str(pair[1].get("redacted_command") or ""))),
                _event_sort_key(pair[1]),
                pair[0],
            )
        )
        unmatched_trunc = _consume_exact_batch(deferred_truncated)
        by_session: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = {}
        for idx, ev in unmatched_trunc:
            ev_cli = str(ev.get("cli") or "").lower()
            sess = str(ev.get("session_id") or "")
            cmd = str(ev.get("redacted_command") or "")
            if not sess or not cmd:
                kept_indices.add(idx)
                continue
            by_session.setdefault((ev_cli, sess), []).append((idx, ev))

        for (ev_cli, sess), group_items in by_session.items():
            slots: list[tuple[tuple[str, str, str], str, bool]] = [
                (hk, h_repo, h_ask)
                for hk in sorted(hook_pool)
                if hk[0] == ev_cli and hk[1] == sess
                for (h_repo, h_ask) in hook_pool[hk]
            ]
            if not slots:
                for idx, _ in group_items:
                    kept_indices.add(idx)
                continue
            item_edges: list[tuple[int, dict[str, Any], list[tuple[int, int]], int]] = []
            for idx, ev in group_items:
                prefix_cmd = _trunc_prefix(str(ev.get("redacted_command") or ""))
                ev_repo = str(ev.get("repo") or "unknown").lower()
                ev_ask = bool(ev.get("ask_first"))
                scored: list[tuple[int, int]] = []
                if prefix_cmd:
                    for slot_idx, (hk, h_repo, h_ask) in enumerate(slots):
                        if hk[2].startswith(prefix_cmd):
                            kind = 0
                        elif _matches_truncated_redacted_prefix(prefix_cmd, hk[2]):
                            kind = 1
                        else:
                            continue
                        same_repo = 0 if (h_repo != "unknown" and ev_repo != "unknown" and h_repo == ev_repo) else 1
                        same_ask = 0 if h_ask == ev_ask else 1
                        cost = kind * 4 + same_repo * 2 + same_ask
                        scored.append((cost, slot_idx))
                scored.sort()
                best_cost = scored[0][0] if scored else 99
                item_edges.append((idx, ev, scored, best_cost))
            # Order by longest prefix, then best achievable affinity cost, then full content key.
            item_edges.sort(
                key=lambda rec: (
                    -len(_trunc_prefix(str(rec[1].get("redacted_command") or ""))),
                    rec[3],
                    _event_sort_key(rec[1]),
                    rec[0],
                )
            )
            adj_cost: list[dict[int, int]] = [{slot_idx: cost for cost, slot_idx in rec[2]} for rec in item_edges]
            adj: list[list[int]] = [[slot_idx for _, slot_idx in rec[2]] for rec in item_edges]
            match_slot = [-1] * len(slots)
            match_left = [-1] * len(item_edges)
            for u_start in range(len(item_edges)):
                if not adj[u_start]:
                    continue
                best_free = next((v for v in adj[u_start] if match_slot[v] == -1), -1)
                if best_free != -1 and adj_cost[u_start][best_free] == item_edges[u_start][3]:
                    match_slot[best_free] = u_start
                    match_left[u_start] = best_free
                    continue
                # Iterative SPFA min-cost augmenting path (no recursion, maximum cardinality + minimum cost).
                inf = 10**9
                dist_left = [inf] * len(item_edges)
                dist_slot = [inf] * len(slots)
                parent_slot = [-1] * len(slots)
                in_q = [False] * len(item_edges)
                dist_left[u_start] = 0
                queue: deque[int] = deque([u_start])
                in_q[u_start] = True
                while queue:
                    u = queue.popleft()
                    in_q[u] = False
                    du = dist_left[u]
                    for v in adj[u]:
                        nd = du + adj_cost[u][v]
                        if nd < dist_slot[v]:
                            dist_slot[v] = nd
                            parent_slot[v] = u
                            owner = match_slot[v]
                            if owner != -1:
                                back = nd - adj_cost[owner][v]
                                if back < dist_left[owner]:
                                    dist_left[owner] = back
                                    if not in_q[owner]:
                                        queue.append(owner)
                                        in_q[owner] = True
                best_sink = -1
                best_sink_dist = inf
                for v in range(len(slots)):
                    if match_slot[v] == -1 and dist_slot[v] < best_sink_dist:
                        best_sink_dist = dist_slot[v]
                        best_sink = v
                if best_sink != -1:
                    v = best_sink
                    while v != -1:
                        u = parent_slot[v]
                        prev_v = match_left[u]
                        match_slot[v] = u
                        match_left[u] = v
                        v = prev_v
                else:
                    # All reachable slots are occupied: allow a strictly cost-improving swap (evicting the
                    # weakest matched left node with minimum negative `dist_left[u] < 0`) so cardinality stays
                    # maximal while total affinity cost strictly decreases.
                    best_evict = -1
                    best_evict_dist = 0
                    for u_cand in range(len(item_edges)):
                        if u_cand != u_start and match_left[u_cand] != -1 and dist_left[u_cand] <= best_evict_dist and dist_left[u_cand] < 0:
                            best_evict_dist = dist_left[u_cand]
                            best_evict = u_cand
                    if best_evict != -1:
                        v = match_left[best_evict]
                        match_left[best_evict] = -1
                        while v != -1:
                            u = parent_slot[v]
                            prev_v = match_left[u]
                            match_slot[v] = u
                            match_left[u] = v
                            v = prev_v
            for u, rec in enumerate(item_edges):
                if match_left[u] == -1:
                    kept_indices.add(rec[0])

        for idx, ev in enumerate(tr_window):
            if idx not in kept_indices:
                continue
            if "_truncated_command" in ev:
                ev = {ek: eval_v for ek, eval_v in ev.items() if ek != "_truncated_command"}
            events.append(ev)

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
    lossy = not cmd or cmd.endswith("…") or "chain_newline" in flags or "<redacted-" in cmd
    ask_hit = is_ask_first(cmd, prefix) if not lossy else bool(ev.get("ask_first") or is_ask_first(cmd, prefix))
    if ask_hit:
        return (
            "ask_first_boundary",
            "Intentional ask-first safety boundary (backups/history, money/external, secrets/auth, or the shared permissions); do not auto-allow.",
        )
    if "ssh_vm" in flags:
        return (
            "vm_ssh_remote",
            "Route remote VM checks/pulls through bare `harness-compute probe` or `harness-compute sync --pull --shared` (avoid chained SSH/rsync).",
        )
    if flags & _METACHAR_FLAGS and _prefix_in_allowed(prefix, cmd):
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


def _canonical_repo_map(events: Iterable[dict[str, Any]], *, use_registry: bool) -> dict[str, str]:
    """Map lowercased repository names to one canonical spelling so pre-canonical logs merge cleanly."""
    canonical: dict[str, str] = {}
    if use_registry:
        try:
            reg = json.loads(Path(harness_home("projects.json")).read_text(encoding="utf-8"))
            projects = reg.get("projects") if isinstance(reg, dict) else None
            if isinstance(projects, list):
                for entry in projects:
                    if isinstance(entry, dict):
                        name = str(entry.get("name") or "").strip()
                        if name:
                            canonical[name.lower()] = name
        except (OSError, ValueError):
            pass
    counts: dict[str, dict[str, int]] = {}
    for ev in events:
        name = str(ev.get("repo") or "unknown")
        low = name.lower()
        if low in canonical:
            continue
        counts.setdefault(low, {})[name] = counts.get(low, {}).get(name, 0) + 1
    for low, variants in counts.items():
        # Prefer mixed-case spelling (e.g. Harness over harness), then most frequent, then lexicographically first.
        canonical[low] = max(
            variants.items(),
            key=lambda kv: (any(ch.isupper() for ch in kv[0]), kv[1], kv[0]),
        )[0]
    return canonical


def build_report(
    *,
    days: int = 7,
    repo: str | None = None,
    cli: str | None = None,
    include_transcripts: bool = False,
    path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Rank the recent events where a person was asked, and total the guard refusals."""
    transcript_session_repos: dict[tuple[str, str], dict[str, str]] = {}
    events = load_events(
        days=days,
        repo=None,
        cli=cli,
        include_transcripts=include_transcripts,
        path=path,
        _session_transcript_repos=transcript_session_repos,
    )
    hook_session_counts: dict[tuple[str, str], dict[str, int]] = {}
    hook_session_spellings: dict[tuple[str, str], dict[str, str]] = {}
    for ev in events:
        ev_cli = str(ev.get("cli") or "").lower()
        sess = str(ev.get("session_id") or "")
        ev_repo = str(ev.get("repo") or "")
        if not sess or not ev_repo or ev_repo == "unknown":
            continue
        low = ev_repo.lower()
        if ev.get("source") != "transcript":
            counts = hook_session_counts.setdefault((ev_cli, sess), {})
            counts[low] = counts.get(low, 0) + 1
            spellings = hook_session_spellings.setdefault((ev_cli, sess), {})
            existing = spellings.get(low)
            spellings[low] = (
                ev_repo
                if not existing
                else min(existing, ev_repo, key=lambda s: (not any(c.isupper() for c in s), s))
            )
        else:
            bucket = transcript_session_repos.setdefault((ev_cli, sess), {})
            existing = bucket.get(low)
            bucket[low] = (
                ev_repo
                if not existing
                else min(existing, ev_repo, key=lambda s: (not any(c.isupper() for c in s), s))
            )
    session_repos: dict[tuple[str, str], str] = {}
    for key, counts in hook_session_counts.items():
        ranked = sorted(counts.items(), key=lambda kv: -kv[1])
        if len(ranked) == 1 or ranked[0][1] > ranked[1][1]:
            session_repos[key] = hook_session_spellings[key][ranked[0][0]]
    for key, found in transcript_session_repos.items():
        if key not in hook_session_counts and len(found) == 1:
            session_repos[key] = next(iter(found.values()))
    resolved_all: list[dict[str, Any]] = []
    for ev in events:
        ev_cli = str(ev.get("cli") or "").lower()
        sess = str(ev.get("session_id") or "")
        raw_repo = str(ev.get("repo") or "unknown")
        if raw_repo in ("", "unknown") and (ev_cli, sess) in session_repos:
            ev = {**ev, "repo": session_repos[(ev_cli, sess)]}
        resolved_all.append(ev)
    repo_canon = _canonical_repo_map(resolved_all, use_registry=(path is None))
    if repo:
        target_repo = repo.lower()
        resolved_all = [
            ev for ev in resolved_all
            if repo_canon.get(str(ev.get("repo") or "unknown").lower(), str(ev.get("repo") or "unknown")).lower()
            == target_repo
        ]
    resolved_asked = [ev for ev in resolved_all if not _is_guard_refusal(ev)]
    by_cli: dict[str, int] = {}
    by_repo: dict[str, int] = {}
    buckets: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    for ev in resolved_asked:
        ev_cli = str(ev.get("cli") or "unknown")
        raw_repo = str(ev.get("repo") or "unknown")
        ev_repo = repo_canon.get(raw_repo.lower(), raw_repo)
        prefix = str(ev.get("prefix") or ev.get("tool") or "unknown")
        cause, suggestion = classify_event(ev)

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
        "total_events": len(resolved_asked),
        "guard_refusals": len(resolved_all) - len(resolved_asked),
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
