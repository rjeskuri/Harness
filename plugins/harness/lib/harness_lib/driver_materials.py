"""Render and install Codex material from the Harness checkout, and render Gemini writer roles (#662)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import tempfile
import textwrap
from pathlib import Path

SUPPORTED_SKILLS = (
    "handoff",
    "invoice",
    "land",
    "learn",
    "new-project",
    "plan",
    "repo-review",
    "standup",
    "work",
    "worklog",
)
RULES_PATH = Path("rules/harness.rules")
RULES_BEGIN, RULES_END = b"# BEGIN Harness terminal rules", b"# END Harness terminal rules"
RULES_BLOCK = re.compile(rb"^" + RULES_BEGIN + rb"\r?\n.*?^" + RULES_END + rb"(?=\r?\n|\Z)", re.M | re.S)
TERMINAL_TOOLS = ("harness-board", "harness-pr", "harness-work", "harness-red", "harness-gpt")


class MaterialError(ValueError):
    """Codex material cannot be rendered or safely installed."""


def _rules_block(path, data):
    if RULES_BEGIN not in data and RULES_END not in data:
        return None
    match = RULES_BLOCK.search(data)
    if data.count(RULES_BEGIN) != 1 or data.count(RULES_END) != 1 or match is None:
        raise MaterialError(f"{path}: ambiguous Harness rule markers; existing rules preserved")
    return match


def plan_rules(source, target):
    """Existing rules (None if missing) and desired bytes, changing only the owned block."""
    policy = source.read_bytes()
    block = _rules_block(source, policy)
    if block is None or block.start() != 0 or policy[block.end():] not in (b"", b"\n", b"\r\n"):
        raise MaterialError(f"{source}: expected one Harness terminal rules block")
    bin_dir = (source.parents[2] / "plugins/harness/bin").resolve()
    patterns = ([[str(bin_dir / tool) for tool in TERMINAL_TOOLS]],
                [["harness-codex", str(bin_dir / "harness-codex")], ["probe", "check"]])
    newline = b"\r\n" if policy.startswith(RULES_BEGIN + b"\r\n") else b"\n"
    generated = []
    for pattern in patterns:
        # Keep literal marker text out of generated strings even if the checkout name contains it.
        literal = json.dumps(pattern, ensure_ascii=False).replace("#", r"\u0023")
        generated.append(f'prefix_rule(pattern={literal}, decision="allow")'.encode("utf-8"))
    end = block.end() - len(RULES_END)
    managed = policy[:end] + newline.join([*generated, RULES_END])
    policy = managed + policy[block.end():]
    try:
        before = target.read_bytes()
    except FileNotFoundError:
        return None, policy
    old = _rules_block(target, before)
    if old is not None:
        return before, before[:old.start()] + managed + before[old.end():]
    separator = b"\n" if before and not before.endswith(b"\n") else b""
    return before, before + separator + policy


def replace_file(path, data, *, prefix):
    """Replace a file atomically, keeping its mode if it already exists."""
    fd, tmp = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            if path.exists():
                os.fchmod(fh.fileno(), stat.S_IMODE(path.stat().st_mode))
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def install_rules(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    # Both installers take this lock, including on first install when there is no file to lock.
    directory = os.open(target.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        before, after = plan_rules(source, target)
        if before == after:
            return "unchanged"
        if target.is_symlink():
            raise MaterialError(f"{target}: managed by a symlink; merge {source} at its source")
        replace_file(target, after, prefix=".harness-rules-")
        return "installed" if before is None else "updated"
    finally:
        os.close(directory)


def _scalar(value, path, number):
    if value.startswith(('"', "'")):
        if len(value) >= 2 and value[-1] == value[0]:
            if value.startswith("'"):
                return value[1:-1].replace("''", "'")
            try:
                return json.loads(value)
            except ValueError:
                pass
    elif value and value[0] not in "|>[{&*!":
        return value
    raise MaterialError(f"{path}:{number}: expected a scalar value")


def read_source(path):
    path = Path(path)
    lines = path.read_bytes().decode("utf-8").splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        raise MaterialError(f"{path}:1: expected opening ---")
    meta = {}
    pending = None
    for number, raw in enumerate(lines[1:], 2):
        line = raw.rstrip("\r\n")
        if pending is not None:
            if line.startswith("  - "):
                meta[pending].append(_scalar(line[4:].strip(), path, number))
                continue
            if not meta[pending]:
                raise MaterialError(
                    f"{path}:{number}: expected a list item for {pending}"
                )
            pending = None
        if line == "---":
            return meta, "".join(lines[number:])
        match = re.fullmatch(r"([A-Za-z][\w-]*):(?:[ \t]+(.*))?", line)
        if not match or match[1] in meta:
            raise MaterialError(f"{path}:{number}: expected a unique key and value")
        key, value = match.groups()
        if value and value.strip():
            meta[key] = _scalar(value.strip(), path, number)
        else:
            pending = key
            meta[key] = []
    raise MaterialError(f"{path}:{len(lines) + 1}: expected closing ---")


def source_digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]


def _path(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise MaterialError(f"{relative} leaves the plugin root")
    return path


BINDING_PROVIDERS = ("codex", "gemini")   # each one's bindings live in <plugin>/<provider>/bindings/


def _bindings(root, kind, name, provider="codex", common_name="common.md"):
    if provider not in BINDING_PROVIDERS:
        raise MaterialError(f"no bindings for provider: {provider}")
    folder = Path(provider) / "bindings"
    specific = _path(root, folder / f"{kind}-{name}.md")
    common = _path(root, folder / common_name)
    paths = [specific, common] if specific.exists() else [common]
    return "\n\n".join(
        path.read_text(encoding="utf-8").rstrip("\r\n") for path in paths
    )


def _source(root, relative):
    path = _path(root, relative)
    meta, body = read_source(path)
    source = f"<!-- generated from {relative} {source_digest(path)} -->"
    return meta, body, source


def render_role(plugin_root, role, provider="codex"):
    """The canonical agents/<role>.md body behind `provider`'s bindings: Codex's by default, Gemini's for a Gemini
    writer (#662)."""
    if not re.fullmatch(r"[\w-]+", role):
        raise MaterialError(f"invalid role: {role}")
    root = Path(plugin_root).resolve()
    _, body, source = _source(root, f"agents/{role}.md")
    return f"{source}\n\n{_bindings(root, 'role', role, provider)}\n\n{body}"


def instructions_source(plugin_root):
    """The owner's instructions the AGENTS.md / GEMINI.md block renders: user/CLAUDE.md in the plugin's checkout
    or bundled inside an active-plugin snapshot (#812)."""
    root = Path(plugin_root).resolve()
    bundled = root / "user" / "CLAUDE.md"
    if bundled.is_file():
        return bundled
    checkout_path = root.parents[1] / "user" / "CLAUDE.md"
    if checkout_path.is_file():
        return checkout_path
    manifest = root / "manifest.json"
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            src = data.get("source") if isinstance(data, dict) else None
            if isinstance(src, str) and src:
                candidate = Path(src) / "user" / "CLAUDE.md"
                if candidate.is_file():
                    return candidate
        except (OSError, ValueError):
            pass
    return checkout_path


def render_instructions(plugin_root, provider="codex"):
    """The body of the AGENTS.md / GEMINI.md block: the source digest, the provider binding, then user/CLAUDE.md."""
    if provider not in BINDING_PROVIDERS:
        raise MaterialError(f"no bindings for provider: {provider}")
    root = Path(plugin_root).resolve()
    path = instructions_source(root)
    binding_rel = "codex/bindings/common.md" if provider == "codex" else "gemini/bindings/host.md"
    installer = "harness-codex" if provider == "codex" else "harness-gemini"
    binding = _path(root, binding_rel).read_text(encoding="utf-8").rstrip("\r\n")
    text = path.read_bytes().decode("utf-8").rstrip("\r\n")
    source = (f"<!-- generated from user/CLAUDE.md {source_digest(path)} by {installer} install; "
              "edits inside this block are replaced -->")
    return f"{source}\n\n{binding}\n\n{text}"


def render_skill(plugin_root, name, provider="codex"):
    if provider not in BINDING_PROVIDERS:
        raise MaterialError(f"no bindings for provider: {provider}")
    if name not in SUPPORTED_SKILLS:
        raise MaterialError(f"unsupported {provider} skill: {name}")
    root = Path(plugin_root).resolve()
    relative = f"skills/{name}/SKILL.md"
    meta, body, source = _source(root, relative)
    for key in ("name", "description"):
        if not isinstance(meta.get(key), str):
            raise MaterialError(f"{relative}: expected a scalar {key}")
    title = re.search(r"^# [^\r\n]+", body, re.MULTILINE)
    if not title:
        raise MaterialError(f"{relative}: expected a title")
    common_name = "common.md" if provider == "codex" else "host.md"
    binding = _bindings(root, "skill", name, provider, common_name=common_name)
    body = body[: title.end()] + "\n\n" + binding + body[title.end() :]
    if name == "work":
        probe_tool = "harness-codex" if provider == "codex" else "harness-gemini"
        if provider == "codex":
            examples = "\n".join(shlex.join([str(root / "bin" / tool), verb]) for tool, verb in (
                (probe_tool, "probe"), ("harness-board", "ready"),
            ))
            driver_hint = (
                "For interactive use, the owner selects the Codex driver before starting the session, for example "
                "with `HARNESS_DRIVER=codex codex` in their terminal or through project or machine settings.\n\n"
                "Use standalone shell commands throughout this skill, including the initial probe. Set the shell tool's "
                "`workdir` to select the target checkout. Keep environment assignments, exports, pipes, redirects, "
                "and shell wrappers out of these calls. Use bare names for `git` and `gh`, and for Harness tools when "
                "PATH points to the selected main installation. For a candidate installation or when PATH is missing, "
                "different, or uncertain, use the selected absolute executable paths. The probe and ready calls then look like this.\n\n"
            )
            tail = "\n\nUse that same absolute bin directory for the other Harness commands in this skill."
        else:
            examples = "\n".join(shlex.join([tool, verb]) for tool, verb in (
                (probe_tool, "probe"), ("harness-board", "ready"),
            ))
            driver_hint = (
                "In an interactive Antigravity (`agy`) session, Harness auto-detects the active CLI when `HARNESS_DRIVER` "
                "is unset; override with `HARNESS_DRIVER=gemini` if needed.\n\n"
                "Use standalone `run_command` calls throughout this skill, including the initial probe. Always use bare "
                "names for `git`, `gh`, and `harness-*` tools (`PATH` already resolves the active Harness installation; "
                "never use absolute `~/.claude/harness/releases/.../bin/harness-*` paths, which miss `permissions.allow` "
                "and cancel headless print sessions on `BypassSandbox: true`):\n\n"
            )
            tail = ""
        body = body.replace(
            "!`harness-board ready 2>/dev/null | head -20`",
            "!`harness-board ready`\n\n"
            + driver_hint
            + textwrap.indent(examples, "    ", lambda _: True)
            + tail,
            1,
        )
        body = body.replace(" (a `cd <main checkout> &&` in front is the one addition allowed)", "", 1)
    invocation = f"${name}" if provider == "codex" else f"harness-{name}"
    body = re.sub(
        r"`(harness-[\w-]+(?: [\w-]+)*) \$ARGUMENTS`",
        rf"`\1` with the arguments supplied after `{invocation}` in the user's message",
        body,
    )
    body = body.replace("$ARGUMENTS", f"the text after {invocation} in the user's message")
    body = re.sub(
        r"^!`([^\r\n]+)`(?=\r?$)",
        r"Run `\1` first and read its output.",
        body,
        flags=re.MULTILINE,
    )
    header = "\n".join(
        f"{key}: {json.dumps(meta[key], ensure_ascii=False)}"
        for key in ("name", "description")
    )
    return f"---\n{header}\n---\n{source}\n\n{body}"
