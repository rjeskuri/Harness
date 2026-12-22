"""Unified 3-CLI agent fleet snapshot and Claude-styled renderer for `harness-agents`."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from harness_lib.text import age_text, harness_home, parse_iso, read_json

ACTIVE_STATES = frozenset({"working", "running", "starting", "busy", "active"})
WAITING_STATES = frozenset({"waiting", "blocked", "idle", "needs-input"})
ENDED_STATES = frozenset({"done", "ok", "early", "failed", "error", "stopped", "usage-limit", "unknown", "timed-out"})

STATE_ORDER = {
    "waiting": 0,
    "blocked": 0,
    "needs-input": 0,
    "working": 1,
    "running": 1,
    "starting": 1,
    "busy": 1,
    "active": 1,
    "idle": 2,
}

# ANSI palette (omitted when color=False)
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
CLAUDE_COLOR = "\033[38;5;209m"   # terracotta/coral
CODEX_COLOR = "\033[38;5;78m"     # emerald/mint
GEMINI_COLOR = "\033[38;5;75m"    # sky blue
AMBER = "\033[38;5;214m"
GREEN = "\033[38;5;114m"
RED = "\033[38;5;203m"

CLI_COLORS = {"claude": CLAUDE_COLOR, "codex": CODEX_COLOR, "gemini": GEMINI_COLOR}

# The program names behind the two CLIs: `agy` is a script that execs `antigravity`.
PROGRAMS = {"codex": "codex", "agy": "gemini", "antigravity": "gemini"}

# How a codex or agy command line reads up to its first plain word: the options that take the next word as their value,
# the option whose value is a session's first prompt, then the flags and subcommands of a call that answers and ends.
# Anything else is a session someone has open.
VALUE_OPTIONS = {
    "codex": frozenset("-c --config --enable --disable -m --model -p --profile -C --cd -s --sandbox -a "
                       "--ask-for-approval --add-dir -i --image --local-provider --remote "
                       "--remote-auth-token-env".split()),
    "gemini": frozenset("--add-dir --agent --conversation -r --resume --effort --log-file --mode --model --project "
                        "--settings".split()),
}
SESSION_FLAGS = {"codex": frozenset(), "gemini": frozenset("--prompt-interactive -i".split())}
ENDING_FLAGS = {
    "codex": frozenset("--version -V --help -h".split()),
    # The last four only mean something in print mode.
    "gemini": frozenset("--version --help -h --print -p --prompt --input-format --output-format --json-schema "
                        "--print-timeout".split()),
}
ENDING_COMMANDS = {
    "codex": frozenset("app app-server archive completion debug delete doctor e exec exec-server features help login "
                       "logout mcp mcp-server plugin queue remote-control review sandbox unarchive update".split()),
    "gemini": frozenset("acp agent agents changelog conversations help install mcp mic-serve models plugin plugins "
                        "remote-control update usage".split()),
}

# Three 3-line mascots aligned across the top banner (Claude · Codex · Gemini).
MASCOTS = (
    ("claude", "Claude", (" ▐▛███▜▌ ", "▝▜█████▛▘", "  ▘▘ ▝▝  ")),
    ("codex", "Codex", ("  ╭─◈─╮  ", "  │ ❯_│  ", "  ╰─◈─╯  ")),
    ("gemini", "Gemini", ("    ✦    ", "  ✦ ◈ ✦  ", "    ✦    ")),
)


def _pid_alive(pid) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _repo_label(path: str | None) -> str:
    if not isinstance(path, str) or not path.strip():
        return "-"
    clean = path.rstrip("/")
    # If path is a Harness worktree (<repo>/.claude/worktrees/t-N-slug), report <repo>.
    parts = Path(clean).parts
    if ".claude" in parts:
        idx = parts.index(".claude")
        if idx >= 1:
            return parts[idx - 1]
    return os.path.basename(clean) or clean


def _age_label(stamp: str | int | float | None, now_ts: float) -> str:
    """The age of an ISO stamp, or of the epoch milliseconds `claude agents --json` prints."""
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        return age_text(stamp / 1000, now_ts)
    parsed = parse_iso(stamp)
    if parsed is None:
        return "-"
    return age_text(parsed.timestamp(), now_ts)


def _claude_sessions(timeout: float = 4.0) -> list[dict]:
    exe = os.environ.get("HARNESS_CLAUDE") or shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
    if not exe or not os.path.exists(exe):
        return []
    try:
        done = subprocess.run(
            [exe, "agents", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if done.returncode != 0:
        return []
    try:
        data = json.loads(done.stdout)
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _open_session(cli: str, args: str) -> bool:
    """Whether a codex or agy command line is a session someone has open, not a call that answers and ends. Only the
    options before the first plain word and that word itself count: an option's value (cmux starts every Codex with
    `-c mcp_servers...`) and the words of a prompt say nothing. `ps` drops the quoting, so a value is read on until its
    double quotes close, and a prompt that starts with a subcommand's name reads as that subcommand."""
    words = iter(args.split()[1:])
    for word in words:
        flag = word.partition("=")[0]
        if flag in ENDING_FLAGS[cli]:
            return False
        if flag in SESSION_FLAGS[cli]:
            return True
        if word in VALUE_OPTIONS[cli]:
            quotes = 0
            for part in words:
                quotes += part.count('"')
                if quotes % 2 == 0:
                    break
        elif not word.startswith("-"):
            return word not in ENDING_COMMANDS[cli]
    return True


def _os_session(pid) -> int | None:
    """The process number of the leader of `pid`'s OS session: the supervisor's, for a CLI the harness started."""
    try:
        return os.getsid(pid)
    except (OSError, TypeError, OverflowError):
        return None


def _interactive_cli_processes(tracked_pids: set[int]) -> list[dict]:
    """Detect interactive `codex` and `agy` CLI sessions via `ps` (optional, skips on error or HARNESS_AGENTS_NO_PS)."""
    if os.environ.get("HARNESS_AGENTS_NO_PS"):
        return []
    try:
        done = subprocess.run(
            ["ps", "-eo", "pid=,etime=,ucomm=,args="],   # macOS cuts `comm`, the whole path, to 16 characters here
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if done.returncode != 0:
        return []

    found: list[tuple[int, str, str]] = []
    for line in done.stdout.splitlines():
        match = re.match(r"^\s*(\d+)\s+(\S+)\s+(\S+)\s+(.*)$", line)
        if not match:
            continue
        pid = int(match.group(1))
        etime, name, args = match.group(2), match.group(3), match.group(4)
        if pid in tracked_pids or pid == os.getpid():
            continue
        cli = PROGRAMS.get(name)
        if cli is None or not _open_session(cli, args):
            continue
        found.append((pid, cli, etime))

    if not found:
        return []

    cwds: dict[int, str] = {}
    try:
        pid_csv = ",".join(str(pid) for pid, _, _ in found)
        lsof = subprocess.run(
            ["lsof", "-a", "-p", pid_csv, "-d", "cwd", "-Fn"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=3,
            check=False,
        )
        cur_pid = None
        for ln in lsof.stdout.splitlines():
            if ln.startswith("p") and ln[1:].isdigit():
                cur_pid = int(ln[1:])
            elif ln.startswith("n") and cur_pid is not None:
                cwds[cur_pid] = ln[1:]
    except (OSError, subprocess.SubprocessError):
        pass

    rows = []
    for pid, cli, etime in found:
        cwd = cwds.get(pid)
        rows.append({
            "id": f"pid:{pid}",
            "cli": cli,
            "kind": "interactive",
            "state": "active",
            "project": _repo_label(cwd),
            "ticket": None,
            "model": "-",
            "age": etime,
            "cwd": cwd,
            "pid": pid,
            "active": True,
        })
    return rows


def _active_budgets(now_dt: dt.datetime) -> list[dict]:
    data = read_json(harness_home("budgets.json"))
    if not isinstance(data, dict):
        return []
    holds = []
    for name in ("subscription", "codex", "gemini", "api"):
        entry = data.get(name)
        if not isinstance(entry, dict):
            continue
        until = parse_iso(entry.get("exhausted_until"))
        if until is not None and until > now_dt:
            holds.append({"budget": name, "until": until.strftime("%Y-%m-%dT%H:%M:%SZ")})
        elif name == "gemini" and entry.get("exhausted") is True and entry.get("exhausted_until") is None:
            holds.append({"budget": name, "until": "reset unknown"})
    return holds


def collect(*, include_all: bool = False, cli_filter: str | None = None) -> dict:
    """Collect unified agent rows across Claude, Codex, and Gemini."""
    now_dt = dt.datetime.now(dt.timezone.utc)
    now_ts = time.time()
    recent_window = 86400 if include_all else 3600

    agents: list[dict] = []
    tracked_pids: set[int] = set()
    by_bg_id: dict[str, dict] = {}

    # 1. Live Claude Code sessions (`claude agents --json`).
    for item in _claude_sessions():
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or "")
        # A session opened by hand has a `status` and a `sessionId`, no `state` and no `id`.
        state = str(item.get("state") or item.get("status") or "unknown").lower()
        is_active = state not in ENDED_STATES
        if not include_all and not is_active:
            continue
        row = {
            "id": sid or str(item.get("sessionId") or "")[:8] or "-",
            "cli": "claude",
            "kind": str(item.get("kind") or "session"),
            "state": state,
            "project": _repo_label(item.get("cwd")),
            "ticket": None,
            "title": item.get("name") or "",
            "model": item.get("model") or "-",
            "age": _age_label(item.get("startedAt") or item.get("started_at"), now_ts),
            "cwd": item.get("cwd"),
            "pid": item.get("pid"),
            "active": is_active,
        }
        agents.append(row)
        if sid:
            by_bg_id[sid] = row

    # 2. Harness dispatched workers (`~/.claude/harness/runs/*.json`).
    runs_dir = Path(harness_home("runs"))
    if runs_dir.is_dir():
        for path in sorted(runs_dir.glob("*.json")):
            if path.name.startswith(".") or path.name.endswith(".mcp.json"):
                continue
            rec = read_json(path)
            if not isinstance(rec, dict) or not rec.get("id"):
                continue
            driver = rec.get("driver")
            cli = driver if driver in ("codex", "gemini") else "claude"
            pid = rec.get("pid")
            ended = rec.get("ended_at")
            if isinstance(pid, int) and not isinstance(pid, bool) and not ended:
                tracked_pids.add(pid)   # an ended run's number may be another program's by now
            bg_id = str(rec.get("bg_id") or "")
            if bg_id and bg_id in by_bg_id:
                existing = by_bg_id[bg_id]
                existing["ticket"] = rec.get("ticket")
                existing["kind"] = "dispatch"
                if rec.get("repo"):
                    existing["project"] = _repo_label(rec.get("repo"))
                if rec.get("model"):
                    existing["model"] = rec["model"]
                if rec.get("started_at") and existing["age"] == "-":
                    existing["age"] = _age_label(rec["started_at"], now_ts)
                continue

            if ended:
                end_dt = parse_iso(ended)
                if not include_all and (end_dt is None or (now_ts - end_dt.timestamp()) > recent_window):
                    continue
                if not include_all:
                    continue
                state = str(rec.get("outcome") or "done")
                is_active = False
            else:
                if cli in ("codex", "gemini") or rec.get("venue") == "headless":
                    alive = _pid_alive(pid) if pid else False
                    state = "running" if alive else ("starting" if pid is None else "exited")
                    is_active = alive or pid is None
                else:
                    state = "running"
                    is_active = True
                if not include_all and not is_active:
                    continue

            agents.append({
                "id": bg_id or (f"pid:{pid}" if pid else str(rec["id"])[-12:]),
                "cli": cli,
                "kind": "dispatch",
                "state": state,
                "project": _repo_label(rec.get("repo") or rec.get("worktree")),
                "ticket": rec.get("ticket"),
                "title": "",
                "model": rec.get("model") or "-",
                "age": _age_label(rec.get("started_at"), now_ts),
                "cwd": rec.get("worktree") or rec.get("repo"),
                "pid": pid,
                "active": is_active,
            })

    # 3. Harness supervised role runs (`~/.claude/harness/repos/*/roles/*.json`).
    repos_dir = Path(harness_home("repos"))
    if repos_dir.is_dir():
        for path in sorted(repos_dir.glob("*/roles/[!.]*.json")):
            rec = read_json(path)
            if not isinstance(rec, dict) or not rec.get("id"):
                continue
            cli = rec.get("driver") if rec.get("driver") in ("claude", "codex", "gemini") else "codex"
            pid = rec.get("pid")
            ended = rec.get("ended_at")
            if isinstance(pid, int) and not isinstance(pid, bool) and not ended:
                tracked_pids.add(pid)   # an ended run's number may be another program's by now
            if ended:
                if not include_all:
                    continue
                end_dt = parse_iso(ended)
                if end_dt is None or (now_ts - end_dt.timestamp()) > recent_window:
                    continue
                state = str(rec.get("outcome") or "done")
                is_active = False
            else:
                alive = _pid_alive(pid)
                state = "running" if alive else "exited"
                is_active = alive
                if not include_all and not is_active:
                    continue
            agents.append({
                "id": f"pid:{pid}" if pid else str(rec["id"])[-12:],
                "cli": cli,
                "kind": f"role:{rec.get('role') or 'role'}",
                "state": state,
                "project": _repo_label(rec.get("worktree") or rec.get("cwd")),
                "ticket": rec.get("ticket"),
                "title": "",
                "model": rec.get("observed_model") or rec.get("model") or "-",
                "age": _age_label(rec.get("started_at"), now_ts),
                "cwd": rec.get("worktree") or rec.get("cwd"),
                "pid": pid,
                "active": is_active,
            })

    # `claude agents --json` lists a `claude -p` the harness started like a session opened by hand: its run or role row
    # above is the one to show.
    agents = [row for row in agents if row["kind"] != "interactive" or _os_session(row["pid"]) not in tracked_pids]

    # 4. Interactive `codex` and `agy` CLI panes.
    agents.extend(_interactive_cli_processes(tracked_pids))

    if cli_filter:
        agents = [row for row in agents if row["cli"] == cli_filter]

    agents.sort(key=lambda r: (STATE_ORDER.get(r["state"], 9), r["cli"], str(r["project"]), str(r["id"])))

    by_cli = {c: 0 for c in ("claude", "codex", "gemini")}
    active_count = waiting_count = recent_count = 0
    for row in agents:
        if row["cli"] in by_cli and row["active"]:
            by_cli[row["cli"]] += 1
        if row["state"] in WAITING_STATES:
            waiting_count += 1
        elif row["active"]:
            active_count += 1
        else:
            recent_count += 1

    return {
        "updated_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "counts": {
            "active": active_count,
            "waiting": waiting_count,
            "recent": recent_count,
            "by_cli": by_cli,
        },
        "budgets": _active_budgets(now_dt),
        "agents": agents,
    }


def _paint(text: str, code: str, color: bool) -> str:
    return f"{code}{text}{RESET}" if color else text


def _state_badge(state: str, color: bool) -> str:
    if state in WAITING_STATES:
        return _paint(f"◐ {state}", AMBER, color)
    if state in ACTIVE_STATES:
        return _paint(f"● {state}", GREEN, color)
    if state in ("ok", "done"):
        return _paint(f"✓ {state}", DIM, color)
    return _paint(f"✗ {state}", RED, color)


def render(snapshot: dict, *, color: bool = True, watch_interval: float | None = None) -> str:
    """Render the Claude-agents-styled dashboard with all 3 mascots across the top."""
    counts = snapshot["counts"]
    by_cli = counts["by_cli"]
    lines: list[str] = []

    # 3-mascot top banner (Claude · Codex · Gemini side by side)
    gap = "     "
    for row_idx in range(3):
        parts = [_paint(art[row_idx], CLI_COLORS[key], color) for key, _, art in MASCOTS]
        lines.append("  " + gap.join(parts))
    labels = [
        _paint(f"{label:^9}", BOLD + CLI_COLORS[key], color)
        for key, label, _ in MASCOTS
    ]
    lines.append("  " + gap.join(labels))
    lines.append("")

    n_active = counts["active"]
    n_waiting = counts["waiting"]
    n_recent = counts["recent"]
    summary = (
        f"  {_paint('Harness Agents', BOLD, color)}  ·  "
        f"{_paint(f'● {n_active} active', GREEN, color)}  "
        f"{_paint(f'◐ {n_waiting} waiting', AMBER, color)}  "
        f"{_paint(f'✓ {n_recent} recent', DIM, color)}   "
        f"[{_paint('claude', CLAUDE_COLOR, color)}:{by_cli['claude']} · "
        f"{_paint('codex', CODEX_COLOR, color)}:{by_cli['codex']} · "
        f"{_paint('gemini', GEMINI_COLOR, color)}:{by_cli['gemini']}]"
    )
    lines.append(summary)

    if snapshot["budgets"]:
        holds = ", ".join(f"{h['budget']} ({h['until']})" for h in snapshot["budgets"])
        lines.append("  " + _paint(f"⚠ budget holds: {holds}", AMBER, color))

    rule = "  " + "─" * 84
    lines.append(_paint(rule, DIM, color))

    agents = snapshot["agents"]
    if not agents:
        lines.append("  " + _paint("No active agents across Claude, Codex, or Gemini. (Use --all for recent runs.)", DIM, color))
    else:
        hdr = f"  {'STATE':<13} {'CLI':<8} {'KIND':<14} {'PROJECT / TICKET':<24} {'MODEL':<20} {'AGE':<7} {'ID'}"
        lines.append(_paint(hdr, BOLD + DIM, color))
        for row in agents:
            target = row["project"]
            if row.get("ticket") is not None:
                target = f"{target} #{row['ticket']}"
            if len(target) > 23:
                target = target[:22] + "…"
            model = str(row["model"] or "-")
            if len(model) > 19:
                model = model[:18] + "…"
            state_raw = f"● {row['state']}"
            pad_state = max(0, 13 - len(state_raw))
            cli_col = _paint(f"{row['cli']:<8}", CLI_COLORS.get(row["cli"], ""), color)
            lines.append(
                f"  {_state_badge(row['state'], color)}{' ' * pad_state} "
                f"{cli_col} {row['kind']:<14} {target:<24} {model:<20} {row['age']:<7} {row['id']}"
            )

    if watch_interval is not None:
        stamp = dt.datetime.now(dt.timezone.utc).astimezone().strftime("%H:%M:%S")
        lines.append("")
        lines.append("  " + _paint(f"Watching every {watch_interval:g}s · Ctrl+C to quit · updated {stamp}", DIM, color))
    return "\n".join(lines)
