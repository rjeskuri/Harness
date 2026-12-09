"""Epic contract & sibling ruling propagation for downstream ticket briefs (`#788`).

Collects `Ruling:` lines from closed/merged sibling tickets under the same parent epic
(`reviews/<sibling>/rulings.json`, sibling ticket caches, and optional PR notes) alongside
epic-level contract pins (`## Contract` in the epic body and `docs/contracts/epic-<E>.md`),
rendering a bounded Markdown section injected into `test-author`, `coder`, and `reviewer`
briefs so multi-ticket epics stay aligned without drifting.

Standard library only; Python 3.9+ compatible; stateless module-level design.
"""
from __future__ import annotations

import os
from pathlib import Path
import re

from harness_lib.text import read_json

RULING_LINE_RE = re.compile(r"^\s*(?:[-*+]\s*)?(?:>\s*)?(Ruling\s*:\s*.+?)\s*$", re.IGNORECASE)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
DEFAULT_MAX_CHARS = 6000


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    suffix = "\n...[truncated]\n"
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)] + suffix


def extract_rulings_from_text(text: str) -> list[str]:
    """Extract normalized, deduplicated `Ruling: ...` lines from Markdown or plain text."""
    if not isinstance(text, str) or not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        match = RULING_LINE_RE.match(line)
        if not match:
            continue
        raw = match.group(1).strip()
        # Normalize canonical prefix capitalization while preserving body.
        _, _, rest = raw.partition(":")
        normalized = "Ruling: " + rest.strip()
        key = normalized.casefold()
        if rest.strip() and key not in seen:
            seen.add(key)
            out.append(normalized)
    return out


def extract_contract_section(epic_body: str) -> str:
    """Return the `## Contract` (or `## Contracts`) section body from an epic's Markdown."""
    if not isinstance(epic_body, str) or not epic_body:
        return ""
    lines = epic_body.splitlines()
    collecting = False
    level = 2
    collected: list[str] = []
    for line in lines:
        match = HEADING_RE.match(line)
        if match:
            cur_level = len(match.group(1))
            title = match.group(2).strip().casefold()
            if collecting:
                if cur_level <= level:
                    break
            elif title in ("contract", "contracts"):
                collecting = True
                level = cur_level
                continue
        if collecting:
            collected.append(line)
    return "\n".join(collected).strip()


def _parent_epic_number(cache: dict) -> int | None:
    if not isinstance(cache, dict):
        return None
    parent = cache.get("parent")
    if isinstance(parent, dict) and isinstance(parent.get("number"), int):
        return parent["number"]
    if isinstance(parent, int):
        return parent
    return None


def _rulings_from_json_file(path: Path) -> list[str]:
    data = read_json(path) if path.is_file() else None
    if not isinstance(data, list):
        return []
    out: list[str] = []
    for item in data:
        if isinstance(item, str):
            out.extend(extract_rulings_from_text(item))
        elif isinstance(item, dict):
            text = item.get("text") or item.get("ruling") or item.get("body")
            if isinstance(text, str):
                out.extend(extract_rulings_from_text(text))
    return out


def collect_epic_context(
    repo_root: str | Path,
    state_dir: str | Path,
    ticket: int,
    *,
    epic_number: int | None = None,
    epic_body: str = "",
    sibling_notes: dict[int, str] | None = None,
) -> dict:
    """Collect epic contract pins and upstream sibling `Ruling:` entries for `ticket`."""
    repo = Path(repo_root)
    state = Path(state_dir)
    tickets_dir = state / "tickets"

    resolved_epic = epic_number
    if resolved_epic is None:
        own_cache = read_json(tickets_dir / f"{ticket}.json") if tickets_dir.is_dir() else None
        resolved_epic = _parent_epic_number(own_cache)

    if resolved_epic is None:
        return {
            "epic": None,
            "epic_contract_section": "",
            "contract_file_path": None,
            "contract_file_text": "",
            "sibling_rulings": [],
        }

    contract_section = extract_contract_section(epic_body)
    contract_rel = f"docs/contracts/epic-{resolved_epic}.md"
    contract_file = repo / contract_rel
    contract_file_text = ""
    contract_file_path = None
    if contract_file.is_file():
        try:
            contract_file_text = contract_file.read_text(encoding="utf-8", errors="replace").strip()
            contract_file_path = contract_rel
        except OSError:
            contract_file_text = ""

    # Discover sibling tickets under the same parent epic.
    siblings: list[tuple[int, dict]] = []
    if tickets_dir.is_dir():
        for entry in sorted(tickets_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_file() or not entry.name.endswith(".json") or entry.name.endswith(".loop.json"):
                continue
            stem = entry.name[:-5]
            if not stem.isdigit():
                continue
            num = int(stem)
            if num == ticket:
                continue
            cache = read_json(entry)
            if _parent_epic_number(cache) == resolved_epic:
                siblings.append((num, cache))
    siblings.sort(key=lambda pair: pair[0])

    # Include any explicitly supplied sibling_notes tickets as well.
    seen_nums = {num for num, _ in siblings}
    for num in sorted((sibling_notes or {}).keys()):
        if num != ticket and num not in seen_nums:
            siblings.append((num, {}))
    siblings.sort(key=lambda pair: pair[0])

    sibling_rulings: list[dict] = []
    seen_keys: set[str] = set()

    def _add(sib: int, lines: list[str]) -> None:
        for line in lines:
            key = line.casefold()
            if key not in seen_keys:
                seen_keys.add(key)
                sibling_rulings.append({"ticket": sib, "text": line})

    for sib, cache in siblings:
        # 1. Persisted review rulings file (reviews/<sib>/rulings.json)
        _add(sib, _rulings_from_json_file(state / "reviews" / str(sib) / "rulings.json"))
        # 2. Cached comments on the sibling ticket
        comments = cache.get("comments") if isinstance(cache, dict) else None
        if isinstance(comments, list):
            for comment in comments:
                body = comment.get("body") if isinstance(comment, dict) else None
                if isinstance(body, str):
                    _add(sib, extract_rulings_from_text(body))
        # 3. Explicitly passed sibling PR notes
        if sibling_notes and isinstance(sibling_notes.get(sib), str):
            _add(sib, extract_rulings_from_text(sibling_notes[sib]))

    return {
        "epic": resolved_epic,
        "epic_contract_section": contract_section,
        "contract_file_path": contract_file_path,
        "contract_file_text": contract_file_text,
        "sibling_rulings": sibling_rulings,
    }


def render_epic_context(bundle: dict, *, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """Render collected epic contracts and sibling rulings as bounded Markdown for a role brief."""
    if not isinstance(bundle, dict) or bundle.get("epic") is None:
        return ""
    epic = bundle["epic"]
    section = (bundle.get("epic_contract_section") or "").strip()
    file_text = (bundle.get("contract_file_text") or "").strip()
    file_path = bundle.get("contract_file_path") or f"docs/contracts/epic-{epic}.md"
    rulings = bundle.get("sibling_rulings") or []
    if not (section or file_text or rulings):
        return ""

    parts = [f"## Epic #{epic} contract & sibling rulings"]
    if section:
        parts.append(f"### Epic contract\n{_truncate(section, max(400, max_chars // 3))}")
    if file_text:
        parts.append(f"### Contract file ({file_path})\n{_truncate(file_text, max(400, max_chars // 3))}")
    if rulings:
        lines = [f"- #{r['ticket']}: {r['text']}" for r in rulings if isinstance(r, dict) and r.get("text")]
        if lines:
            parts.append("### Sibling rulings\n" + "\n".join(lines))

    return _truncate("\n\n".join(parts), max_chars)
