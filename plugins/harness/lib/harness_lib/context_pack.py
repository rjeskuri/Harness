"""Deterministic AST context pre-packer for ticket stages (#783).

Builds a bounded (<15k-token) markdown bundle once per ticket head holding:
- AST signatures, docstrings, constants, and line ranges of target files referenced in the ticket
- Discovered sibling `*_support.py` test fixture signatures imported by referenced test files
- Matching markdown heading sections sliced from `docs/design.md` (never the whole 1,076-line doc)

Standard library only; works with Python 3.9+. Stateless across calls.
"""
from __future__ import annotations

import ast
import os
import re
from pathlib import Path

from harness_lib.text import write_text

DEFAULT_MAX_CHARS = 48000       # ~12k tokens (<15k token budget)
DEFAULT_DESIGN_CHARS = 8000
DEFAULT_FILE_CHARS = 5000

_PATH_RE = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)")
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{2,}")
_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")
_HEADING_RE = re.compile(r"^(#{2,3})\s+(.*?)\s*#*\s*$")
_STOP_WORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "only",
    "each", "must", "pass", "test", "tests", "file", "files", "line", "lines",
    "true", "false", "none", "json", "exit", "code", "request", "outline",
    "definition", "done", "context", "update", "add", "keep", "stay", "green",
    "plugins", "harness", "lib", "harness_lib", "bin", "docs", "scripts",
})


def _clean_rel(root: str, raw: str) -> str | None:
    cand = raw.strip().strip("`'\"()[]{}.,:;").lstrip("./")
    if not cand or ".." in cand.split("/"):
        return None
    full = os.path.normpath(os.path.join(root, cand))
    real_root = os.path.realpath(root)
    real_full = os.path.realpath(full)
    if not (real_full == real_root or real_full.startswith(real_root + os.sep)):
        return None
    if os.path.isfile(real_full):
        return os.path.relpath(real_full, real_root).replace(os.sep, "/")
    return None


def _is_python_source(path: str) -> bool:
    if path.endswith(".py"):
        return True
    try:
        with open(path, "rb") as fh:
            head = fh.readline(128)
        return head.startswith(b"#!") and b"python" in head
    except OSError:
        return False


def _discover_support_imports(root: str, target_paths: list[str]) -> list[str]:
    """Find `*_support.py` fixture files imported by any target test file."""
    found: set[str] = set()
    for rel in target_paths:
        full = os.path.join(root, rel)
        if not os.path.isfile(full) or not _is_python_source(full):
            continue
        try:
            tree = ast.parse(Path(full).read_text(encoding="utf-8", errors="replace"), filename=rel)
        except SyntaxError:
            continue
        parent_dir = os.path.dirname(full)
        mod_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mod_names.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                mod_names.add(node.module.split(".")[0])
        for mod in sorted(mod_names):
            if not mod.endswith("_support"):
                continue
            cand = os.path.join(parent_dir, mod + ".py")
            if os.path.isfile(cand):
                s_rel = os.path.relpath(os.path.realpath(cand), os.path.realpath(root)).replace(os.sep, "/")
                if s_rel not in target_paths:
                    found.add(s_rel)
    return sorted(found)


def extract_targets(repo_root: str, ticket_text: str) -> tuple[list[str], list[str]]:
    """Return (sorted target repo-relative paths, sorted discovered *_support.py paths)."""
    root = os.path.realpath(repo_root)
    targets: set[str] = set()
    for m in _PATH_RE.finditer(ticket_text or ""):
        rel = _clean_rel(root, m.group(1))
        if rel and rel != "docs/design.md":
            targets.add(rel)
    ordered = sorted(targets)
    support_files = _discover_support_imports(root, ordered)
    return ordered, support_files


def _format_args(args: ast.arguments) -> str:
    parts: list[str] = []
    pos = list(args.posonlyargs) + list(args.args)
    defaults = [None] * (len(pos) - len(args.defaults)) + list(args.defaults)
    for idx, (arg, default) in enumerate(zip(pos, defaults)):
        item = arg.arg
        if arg.annotation is not None:
            try:
                item += f": {ast.unparse(arg.annotation)}"
            except Exception:
                pass
        if default is not None:
            item += "=..."
        parts.append(item)
        if args.posonlyargs and idx == len(args.posonlyargs) - 1:
            parts.append("/")
    if args.vararg is not None:
        parts.append("*" + args.vararg.arg)
    elif args.kwonlyargs:
        parts.append("*")
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        item = arg.arg
        if arg.annotation is not None:
            try:
                item += f": {ast.unparse(arg.annotation)}"
            except Exception:
                pass
        if default is not None:
            item += "=..."
        parts.append(item)
    if args.kwarg is not None:
        parts.append("**" + args.kwarg.arg)
    return ", ".join(parts)


def _first_docline(node: ast.AST) -> str:
    doc = ast.get_docstring(node) or ""
    for line in doc.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:120]
    return ""


def summarize_python_file(full_path: str, *, max_chars: int = DEFAULT_FILE_CHARS) -> str:
    """Summarize a Python source file's constants, classes, methods, functions and line ranges via AST."""
    try:
        text = Path(full_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if not _is_python_source(full_path):
        snippet = text[: max(200, min(max_chars, 2000))].rstrip()
        if len(text) > len(snippet):
            snippet += "\n[... truncated ...]"
        return snippet
    try:
        tree = ast.parse(text, filename=full_path)
    except SyntaxError:
        snippet = text[: max(200, min(max_chars, 2000))].rstrip()
        if len(text) > len(snippet):
            snippet += "\n[... truncated ...]"
        return snippet

    lines: list[str] = []
    mod_doc = _first_docline(tree)
    if mod_doc:
        lines.append(f'"""{mod_doc}"""')

    consts: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id.isupper() and not tgt.id.startswith("_"):
                    consts.append(tgt.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id.isupper() and not node.target.id.startswith("_"):
                consts.append(node.target.id)
    if consts:
        lines.append("CONSTANTS: " + ", ".join(consts[:24]))

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            sig = f"{prefix} {node.name}({_format_args(node.args)})"
            if node.returns is not None:
                try:
                    sig += f" -> {ast.unparse(node.returns)}"
                except Exception:
                    pass
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            doc = _first_docline(node)
            suffix = f"  # L{node.lineno}-L{end_ln}" + (f": {doc}" if doc else "")
            lines.append(sig + suffix)
        elif isinstance(node, ast.ClassDef):
            bases = []
            for b in node.bases:
                try:
                    bases.append(ast.unparse(b))
                except Exception:
                    pass
            base_str = f"({', '.join(bases)})" if bases else ""
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            doc = _first_docline(node)
            lines.append(f"class {node.name}{base_str}:  # L{node.lineno}-L{end_ln}" + (f": {doc}" if doc else ""))
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    prefix = "async def" if isinstance(child, ast.AsyncFunctionDef) else "def"
                    msig = f"  {prefix} {child.name}({_format_args(child.args)})"
                    c_end = getattr(child, "end_lineno", child.lineno) or child.lineno
                    lines.append(f"{msig}  # L{child.lineno}-L{c_end}")

    rendered = "\n".join(lines)
    if len(rendered) > max_chars:
        rendered = rendered[: max(0, max_chars - 24)].rstrip() + "\n[... truncated ...]"
    return rendered


def _keywords(ticket_text: str, target_paths: list[str]) -> set[str]:
    kws: set[str] = set()
    for p in target_paths:
        base = os.path.basename(p)
        stem = base[:-3] if base.endswith(".py") else base
        kws.add(base.lower())
        kws.add(stem.lower())
        for tok in _WORD_RE.findall(stem.lower()):
            if tok not in _STOP_WORDS:
                kws.add(tok)
    for tok in _WORD_RE.findall((ticket_text or "").lower()):
        if tok not in _STOP_WORDS:
            kws.add(tok)
    return kws


def slice_design_doc(
    repo_root: str,
    ticket_text: str,
    target_paths: list[str],
    *,
    max_chars: int = DEFAULT_DESIGN_CHARS,
) -> list[dict]:
    """Slice only matching `##`/`###` sections from `docs/design.md` up to `max_chars`."""
    design_path = os.path.join(repo_root, "docs", "design.md")
    if not os.path.isfile(design_path):
        return []
    try:
        raw_lines = Path(design_path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    sections: list[dict] = []
    in_fence = False
    cur_heading: str | None = None
    cur_start = 1
    cur_buf: list[str] = []
    for idx, line in enumerate(raw_lines, 1):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
        m = None if in_fence else _HEADING_RE.match(line)
        if m:
            if cur_heading is not None:
                sections.append({
                    "heading": cur_heading,
                    "start_line": cur_start,
                    "end_line": idx - 1,
                    "text": "\n".join(cur_buf).strip(),
                })
            cur_heading = m.group(2).strip()
            cur_start = idx
            cur_buf = [line]
        elif cur_heading is not None:
            cur_buf.append(line)
    if cur_heading is not None:
        sections.append({
            "heading": cur_heading,
            "start_line": cur_start,
            "end_line": len(raw_lines),
            "text": "\n".join(cur_buf).strip(),
        })

    kws = _keywords(ticket_text, target_paths)
    if not kws:
        return []

    scored: list[tuple[int, int, dict]] = []
    for sec in sections:
        h_low = sec["heading"].lower()
        t_low = sec["text"].lower()
        score = 0
        for kw in kws:
            if kw in h_low:
                score += 6
            elif kw in t_low:
                score += 1
        if score > 0:
            scored.append((score, -sec["start_line"], sec))

    scored.sort(key=lambda item: (-item[0], item[2]["start_line"]))
    chosen: list[dict] = []
    used = 0
    for _score, _neg, sec in scored:
        if used >= max_chars:
            break
        remaining = max_chars - used
        body = sec["text"]
        if len(body) > remaining:
            if remaining < 200:
                break
            body = body[: remaining - 24].rstrip() + "\n[... truncated ...]"
        chosen.append({
            "heading": sec["heading"],
            "start_line": sec["start_line"],
            "end_line": sec["end_line"],
            "text": body,
        })
        used += len(body)
    return chosen


def build_context_pack(
    repo_root: str,
    ticket_text: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    design_max_chars: int = DEFAULT_DESIGN_CHARS,
) -> dict:
    """Build a deterministic, bounded context pack for `ticket_text` inside `repo_root`."""
    root = os.path.realpath(repo_root)
    targets, support_files = extract_targets(root, ticket_text)
    all_files = list(targets) + [s for s in support_files if s not in targets]
    per_file_cap = max(800, min(DEFAULT_FILE_CHARS, max_chars // max(1, len(all_files) + 2)))
    signatures: dict[str, str] = {}
    for rel in all_files:
        signatures[rel] = summarize_python_file(os.path.join(root, rel), max_chars=per_file_cap)

    design_sections = slice_design_doc(
        root,
        ticket_text,
        targets,
        max_chars=min(design_max_chars, max(400, max_chars // 3)),
    )

    parts: list[str] = ["# Pre-Packed Ticket Context"]
    if targets:
        parts.append("## Target Signatures")
        for rel in targets:
            parts.append(f"### `{rel}`\n```\n{signatures[rel]}\n```")
    if support_files:
        parts.append("## Test Fixture Signatures (`*_support.py`)")
        for rel in support_files:
            parts.append(f"### `{rel}`\n```\n{signatures[rel]}\n```")
    if design_sections:
        parts.append("## Relevant `docs/design.md` Sections")
        for sec in design_sections:
            parts.append(
                f"### {sec['heading']} (`docs/design.md:L{sec['start_line']}-L{sec['end_line']}`)\n"
                f"{sec['text']}"
            )

    markdown = "\n\n".join(parts).strip() + "\n"
    truncated = any("[... truncated ...]" in v for v in signatures.values()) or any(
        "[... truncated ...]" in s["text"] for s in design_sections
    )
    if len(markdown) > max_chars:
        marker = "\n[... context pack truncated ...]\n"
        markdown = markdown[: max(0, max_chars - len(marker))].rstrip() + marker
        truncated = True
    char_count = len(markdown)
    return {
        "targets": targets,
        "support_files": support_files,
        "design_sections": design_sections,
        "signatures": signatures,
        "markdown": markdown,
        "char_count": char_count,
        "est_tokens": char_count // 4,
        "truncated": truncated,
    }


def write_context_pack(
    repo_root: str,
    ticket_text: str,
    out_path: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    design_max_chars: int = DEFAULT_DESIGN_CHARS,
) -> dict:
    """Build and atomically persist the markdown context pack to `out_path`."""
    pack = build_context_pack(
        repo_root,
        ticket_text,
        max_chars=max_chars,
        design_max_chars=design_max_chars,
    )
    write_text(out_path, pack["markdown"], prefix=".ctxpack-")
    return pack
