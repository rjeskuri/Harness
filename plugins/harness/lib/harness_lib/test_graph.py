"""AST import and tool-reference graph for impacted test discovery (#789).

Builds a lightweight reverse dependency graph across a repository's Python modules, extensionless
Python scripts (`plugins/harness/bin/*`), hooks, templates, and test support helpers so modifying
any file resolves both direct unit tests and transitive black-box CLI/hook tests in milliseconds.

Standard library only; Python 3.9+ compatible.
"""
from __future__ import annotations

import ast
import fnmatch
import os
import warnings
from collections import deque
from functools import lru_cache

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
RUNNABLE_PATTERNS = ("test_*.py", "*_test.py")


def is_runnable_test(rel_path: str) -> bool:
    base = rel_path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(base, pat) for pat in RUNNABLE_PATTERNS)


def _is_python_script(full_path: str, rel_path: str) -> bool:
    if rel_path.endswith(".py"):
        return True
    if "." in rel_path.rsplit("/", 1)[-1]:
        return False
    try:
        with open(full_path, "rb") as fh:
            first = fh.readline(128)
    except OSError:
        return False
    return first.startswith(b"#!") and b"python" in first


def _collect_python_files(root: str) -> list[str]:
    found = []
    root = os.path.abspath(root)
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir == ".":
            rel_dir = ""
        # Skip nested linked worktrees (.claude/worktrees) and caches.
        dirnames[:] = [
            d for d in sorted(dirnames)
            if d not in SKIP_DIRS and not (rel_dir == ".claude" and d == "worktrees")
        ]
        for fname in sorted(filenames):
            rel = f"{rel_dir}/{fname}".lstrip("/") if rel_dir else fname
            full = os.path.join(dirpath, fname)
            if os.path.isfile(full) and _is_python_script(full, rel):
                found.append(rel)
    return found


def _module_index(py_files: list[str]) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Return (dotted_module_name -> rel_path, target_token -> [rel_path]).

    `target_token` indexes executable/hook/template basenames (e.g. `harness-gpt`, `gemini_pretool.py`,
    `deploy_guard.py`) so string-literal path references inside test fixtures link to the invoked script.
    """
    mod_to_path: dict[str, str] = {}
    token_to_paths: dict[str, list[str]] = {}
    file_set = set(py_files)

    for rel in py_files:
        base = rel.rsplit("/", 1)[-1]
        if not rel.endswith(".py") or "/hooks/" in f"/{rel}" or "/templates/" in f"/{rel}" or "/scripts/" in f"/{rel}":
            token_to_paths.setdefault(base, []).append(rel)

        if not rel.endswith(".py"):
            continue
        stem = rel[:-3]
        parts = stem.split("/")
        # Register package-qualified dotted suffixes anchored at package boundaries (or bare test/support stem).
        if parts[-1] == "__init__":
            pkg_parts = parts[:-1]
            if pkg_parts:
                mod_to_path.setdefault(".".join(pkg_parts), rel)
                mod_to_path.setdefault(pkg_parts[-1], rel)
            continue

        # Walk outward while parent directories have __init__.py
        k = len(parts) - 1
        while k > 0 and ("/".join(parts[:k]) + "/__init__.py") in file_set:
            k -= 1
        dotted = ".".join(parts[k:])
        mod_to_path.setdefault(dotted, rel)
        # Bare module stem inside tests/ or scripts/ (unittest puts tests/ on sys.path)
        if "tests" in parts or len(parts) == 1:
            mod_to_path.setdefault(parts[-1], rel)

    return mod_to_path, token_to_paths


def _dependencies_of(root: str, rel: str, mod_to_path: dict[str, str], token_to_paths: dict[str, list[str]]) -> set[str]:
    full = os.path.join(root, rel)
    try:
        with open(full, encoding="utf-8", errors="replace") as fh:
            src = fh.read()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(src, rel)
    except (OSError, SyntaxError, ValueError):
        return set()

    deps: set[str] = set()
    rel_dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
    in_tests = "/tests/" in f"/{rel}" or rel.startswith("tests/")

    def _add_mod(name: str | None) -> None:
        if not name:
            return
        cur = name
        while cur:
            target = mod_to_path.get(cur)
            if target and target != rel:
                deps.add(target)
                return
            cur = cur.rsplit(".", 1)[0] if "." in cur else ""

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _add_mod(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base_mod = node.module or ""
            if node.level and rel_dir:
                anc = rel_dir.split("/")
                up = max(0, len(anc) - (node.level - 1))
                prefix_dir = "/".join(anc[:up])
                for alias in node.names:
                    cand = f"{prefix_dir}/{base_mod.replace('.', '/')}/{alias.name}.py".replace("//", "/").lstrip("/")
                    if cand in mod_to_path.values():
                        deps.add(cand)
            _add_mod(base_mod)
            for alias in node.names:
                if base_mod:
                    _add_mod(f"{base_mod}.{alias.name}")
                else:
                    _add_mod(alias.name)
        elif in_tests and isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value.strip()
            if not val or len(val) > 200 or "\n" in val:
                continue
            # Match exact basename or path suffix ending in /<token>
            leaf = val.rsplit("/", 1)[-1]
            if leaf in token_to_paths:
                for target in token_to_paths[leaf]:
                    if target != rel:
                        deps.add(target)

    return deps


@lru_cache(maxsize=8)
def _cached_reverse_graph(abs_root: str, file_count: int, max_mtime: int) -> dict[str, set[str]]:
    py_files = _collect_python_files(abs_root)
    mod_to_path, token_to_paths = _module_index(py_files)
    reverse: dict[str, set[str]] = {rel: set() for rel in py_files}
    for rel in py_files:
        for dep in _dependencies_of(abs_root, rel, mod_to_path, token_to_paths):
            reverse.setdefault(dep, set()).add(rel)
    return reverse


def build_reverse_graph(root: str) -> dict[str, set[str]]:
    """Map each repo-relative Python/script file to the set of files that directly import or invoke it."""
    abs_root = os.path.abspath(root)
    py_files = _collect_python_files(abs_root)
    max_mtime = 0
    for rel in py_files:
        try:
            mt = os.stat(os.path.join(abs_root, rel)).st_mtime_ns
            if mt > max_mtime:
                max_mtime = mt
        except OSError:
            pass
    return _cached_reverse_graph(abs_root, len(py_files), max_mtime)


def impacted_tests(root: str, changed_paths: list[str]) -> list[str]:
    """Return sorted repo-relative runnable test files transitively impacted by `changed_paths`."""
    norm_changed = [p.strip().lstrip("./") for p in changed_paths if p and p.strip()]
    if not norm_changed:
        return []
    reverse = build_reverse_graph(root)
    visited: set[str] = set()
    queue: deque[str] = deque()
    for p in norm_changed:
        if p not in visited:
            visited.add(p)
            queue.append(p)
        # Convention fallback: foo/bar.py -> any test_bar.py in the repository
        stem = p.rsplit("/", 1)[-1]
        if stem.endswith(".py"):
            stem = stem[:-3]
        stem_norm = stem.replace("-", "_")
        for candidate in reverse:
            cbase = candidate.rsplit("/", 1)[-1]
            if cbase in (f"test_{stem_norm}.py", f"{stem_norm}_test.py") and candidate not in visited:
                visited.add(candidate)
                queue.append(candidate)

    while queue:
        cur = queue.popleft()
        for dependent in reverse.get(cur, ()):
            if dependent not in visited:
                visited.add(dependent)
                queue.append(dependent)

    return sorted(
        p for p in visited
        if is_runnable_test(p) and os.path.isfile(os.path.join(root, p))
    )
