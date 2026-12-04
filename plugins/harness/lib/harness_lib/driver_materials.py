"""Render Codex role and skill material from canonical plugin Markdown."""

from __future__ import annotations

import hashlib
import json
import re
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


class MaterialError(ValueError):
    """A source or binding cannot be rendered."""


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


def _bindings(root, kind, name):
    folder = Path("codex/bindings")
    specific = _path(root, folder / f"{kind}-{name}.md")
    common = _path(root, folder / "common.md")
    paths = [specific, common] if specific.exists() else [common]
    return "\n\n".join(
        path.read_text(encoding="utf-8").rstrip("\r\n") for path in paths
    )


def _source(root, relative):
    path = _path(root, relative)
    meta, body = read_source(path)
    source = f"<!-- generated from {relative} {source_digest(path)} -->"
    return meta, body, source


def render_role(plugin_root, role):
    if not re.fullmatch(r"[\w-]+", role):
        raise MaterialError(f"invalid role: {role}")
    root = Path(plugin_root).resolve()
    _, body, source = _source(root, f"agents/{role}.md")
    return f"{source}\n\n{_bindings(root, 'role', role)}\n\n{body}"


def instructions_source(plugin_root):
    """The owner's instructions the Codex AGENTS.md block renders: user/CLAUDE.md in the plugin's checkout."""
    return Path(plugin_root).resolve().parents[1] / "user" / "CLAUDE.md"


def render_instructions(plugin_root):
    """The body of the AGENTS.md block: the source digest, the common binding, then user/CLAUDE.md."""
    root = Path(plugin_root).resolve()
    path = instructions_source(root)
    binding = _path(root, "codex/bindings/common.md").read_text(encoding="utf-8").rstrip("\r\n")
    text = path.read_bytes().decode("utf-8").rstrip("\r\n")
    source = (f"<!-- generated from user/CLAUDE.md {source_digest(path)} by harness-codex install; "
              "edits inside this block are replaced -->")
    return f"{source}\n\n{binding}\n\n{text}"


def render_skill(plugin_root, name):
    if name not in SUPPORTED_SKILLS:
        raise MaterialError(f"unsupported Codex skill: {name}")
    root = Path(plugin_root).resolve()
    relative = f"skills/{name}/SKILL.md"
    meta, body, source = _source(root, relative)
    for key in ("name", "description"):
        if not isinstance(meta.get(key), str):
            raise MaterialError(f"{relative}: expected a scalar {key}")
    title = re.search(r"^# [^\r\n]+", body, re.MULTILINE)
    if not title:
        raise MaterialError(f"{relative}: expected a title")
    binding = _bindings(root, "skill", name)
    body = body[: title.end()] + "\n\n" + binding + body[title.end() :]
    body = re.sub(
        r"`(harness-[\w-]+(?: [\w-]+)*) \$ARGUMENTS`",
        rf"`\1` with the arguments supplied after `${name}` in the user's message",
        body,
    )
    body = body.replace("$ARGUMENTS", f"the text after ${name} in the user's message")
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
