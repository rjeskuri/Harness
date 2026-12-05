"""The filtered Git snapshot harness-gpt gives another provider: which committed blobs of a revision may leave
this machine, copied into a folder, with an inventory of what was supplied (revision, blob ids, modes, sizes,
inclusion reasons, bounds and omission counts by category) and a local-only list of each omitted path. Path
categories are decided from the tree entry alone, so a private or sensitive blob is never read. Git filters,
worktree files and symlinks are never executed, read or followed. See docs/design.md (OpenAI consultations).

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess

from harness_lib.backups import secret
from harness_lib.secret_patterns import COMPILED
from harness_lib.settings import glob_match
from harness_lib.text import write_text

FILE_LIMIT = 2 * 1024 * 1024
TREE_LIMIT = 128 * 1024 * 1024
BRIEF_LIMIT = 64000
BOUNDS = {"file_bytes": FILE_LIMIT, "tree_bytes": TREE_LIMIT, "brief_chars": BRIEF_LIMIT}
# Omission categories in the order they are decided, the first match winning; the first four need no blob read.
CATEGORIES = ("private_path", "sensitive_pattern", "not_regular", "unsupported_type", "oversize", "undecodable",
              "secret_content")
DIAGNOSTICS = "harness-gpt"    # the local-only folder in the git common dir: omitted-<revision>.json
REGULAR = ("100644", "100755")
PRIVATE = {"data", "backups", "credentials", "secrets", ".ssh", ".aws", ".codex", ".agents", ".claude",
           ".git", "node_modules", "vendor", ".venv"}
# Ignore credential documents before asking Git for their contents.
PRIVATE_NAME = re.compile(
    r"(?:^|[-_.])(?:credentials?|secrets?|service[-_]?account|api[-_]?keys?|access[-_]?tokens?|"
    r"private[-_]?keys?)(?=$|[-_.])"
)
EXTENSIONS = set("py js ts tsx jsx mjs cjs rb go rs c h cpp hpp cs java kt kts swift scala php sh bash zsh "
                 "sql md rst yaml yml toml css scss html vue svelte lua dart ex exs tf proto gradle xml".split())
NAMES = {"Makefile", "Dockerfile", "CMakeLists.txt", "package.json", "tsconfig.json", "settings.snippet.json",
         ".gitignore", ".gitattributes", ".worktreeinclude", "package-lock.json", "Cargo.lock", "uv.lock",
         "poetry.lock", "yarn.lock"}


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL, timeout=60)


def common_dir(repo):
    """The repository's git common dir, resolved (the main checkout's .git for a linked worktree too)."""
    return (Path(repo) / os.fsdecode(git(repo, "rev-parse", "--git-common-dir")).strip()).resolve()


def has_secret(text):
    return any(pattern.search(text) for _, pattern in COMPILED)


def path_category(name, patterns):
    """private_path or sensitive_pattern when the path alone keeps its blob local, else None."""
    path = Path(name)
    parts = {p.lower() for p in path.parts}
    if (secret(name) or parts & PRIVATE or any(ord(c) < 32 for c in name)
            or PRIVATE_NAME.search(path.stem.lower()) or path.name.lower() in {".envrc", "kubeconfig"}):
        return "private_path"
    if any(glob_match(pattern, parent.as_posix()) for pattern in patterns for parent in (path, *path.parents)):
        return "sensitive_pattern"
    return None


def reason(name):
    """Why a path's blob is source: its suffix (extension), a known file name (name), or an extensionless file
    under bin/ or .githooks/ (script); None for an unsupported type."""
    path = Path(name)
    if path.suffix.lower()[1:] in EXTENSIONS:
        return "extension"
    if path.name in NAMES or name == "plugins/harness/templates/settings.json":
        return "name"
    if ("bin" in path.parts[:-1] or ".githooks" in path.parts[:-1]) and not path.suffix:
        return "script"
    return None


def classify(name, mode, kind, size, patterns):
    """(None, reason) for a tree entry whose blob may be read, else (category, None), from the entry alone."""
    category = path_category(name, patterns)
    if category:
        return category, None
    if kind != "blob" or mode not in REGULAR:
        return "not_regular", None
    why = reason(name)
    if why is None:
        return "unsupported_type", None
    if int(size) > FILE_LIMIT:
        return "oversize", None
    return None, why


def content_category(content):
    """undecodable (not UTF-8, or holding NUL) or secret_content for a blob that stays local, else None."""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return "undecodable"
    if "\0" in text:
        return "undecodable"
    return "secret_content" if has_secret(text) else None


def collect(repo, sha, folder, patterns, wanted=None):
    """Copy `sha`'s eligible blobs (only the paths in `wanted`, when given) into `folder` at their paths. Returns
    the supplied files in tree order, each {path, mode, oid, size, reason}, and the omitted (path, category)
    pairs. ValueError when the eligible blobs together exceed TREE_LIMIT."""
    files, omitted, total = [], [], 0
    for entry in git(repo, "ls-tree", "-rlz", sha).split(b"\0"):
        if not entry:
            continue
        meta, raw = entry.split(b"\t", 1)
        mode, kind, oid, size = (field.decode() for field in meta.split())
        name = os.fsdecode(raw)
        if wanted is not None and name not in wanted:
            continue
        category, why = classify(name, mode, kind, size, patterns)
        if category is None:
            total += int(size)
            if total > TREE_LIMIT:
                raise ValueError("eligible source exceeds the snapshot size limit")
            content = git(repo, "cat-file", "blob", oid)
            category = content_category(content)
        if category:
            omitted.append((name, category))
            continue
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        files.append({"path": name, "mode": mode, "oid": oid, "size": len(content), "reason": why})
    return files, omitted


def snapshot(repo, sha, folder, patterns, wanted=None):
    """`collect` as {path: mode} of the copied files and the number omitted."""
    files, omitted = collect(repo, sha, folder, patterns, wanted)
    return {f["path"]: f["mode"] for f in files}, len(omitted)


def inventory(revision, files, omitted):
    """What a consultation was given: the revision, each supplied blob, the bounds and omission counts only."""
    counts = dict.fromkeys(CATEGORIES, 0)
    for _, category in omitted:
        counts[category] += 1
    return {"revision": revision, "files": files, "bounds": dict(BOUNDS), "omitted": counts}


def supply(repo, revision, folder, patterns):
    """`revision`'s filtered source into folder/source/, its inventory into folder/inventory.json, and the omitted
    paths into <git common dir>/harness-gpt/omitted-<revision>.json, which never leaves this machine. Returns
    {path: mode} of the supplied files and the number omitted."""
    files, omitted = collect(repo, revision, folder / "source", patterns)
    detail = {"revision": revision, "omitted": [{"path": name, "category": category} for name, category in omitted]}
    write_text(str(common_dir(repo) / DIAGNOSTICS / f"omitted-{revision}.json"), json.dumps(detail, indent=2) + "\n",
               prefix=".omitted-")
    (folder / "inventory.json").write_text(json.dumps(inventory(revision, files, omitted), indent=2) + "\n")
    return {f["path"]: f["mode"] for f in files}, len(omitted)
