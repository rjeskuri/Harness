"""Versioned atomic `~/.claude/harness/active-plugin` snapshot publisher (`#786`).

Copies `plugins/harness` into `~/.claude/harness/releases/<release_id>/`, writes a manifest,
atomically swaps `~/.claude/harness/active-plugin` via temporary sibling symlink + `os.replace`,
and prunes old releases beyond `KEEP_RELEASES`. Sibling repositories referencing `active-plugin`
stay insulated from `Harness` branch checkouts and in-flight edits until `main` lands or
`scripts/install.sh` runs.

Standard library only; Python 3.9+ compatible; stateless module-level design.
"""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
import secrets
import shutil

from harness_lib.text import harness_home, write_json

KEEP_RELEASES = 5
IGNORE_PATTERNS = ("__pycache__", "*.pyc", "*.pyo", "tests")


def _now_stamp() -> str:
    return os.environ.get("HARNESS_NOW") or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_id(commit_sha: str | None) -> str:
    short = "".join(ch for ch in (commit_sha or "local")[:12] if ch.isalnum() or ch in ("-", "_")) or "local"
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{short}-{secrets.token_hex(4)}"


def publish_snapshot(
    checkout_root: str | Path,
    *,
    harness_root: str | Path | None = None,
    commit_sha: str | None = None,
    keep: int = KEEP_RELEASES,
) -> dict:
    """Publish an immutable snapshot of `<checkout_root>/plugins/harness` and swap `active-plugin` atomically."""
    checkout = Path(checkout_root).resolve()
    source_plugin = checkout / "plugins" / "harness"
    if not source_plugin.is_dir():
        raise FileNotFoundError(f"plugin source directory not found: {source_plugin}")

    root = Path(harness_root).resolve() if harness_root is not None else Path(harness_home()).resolve()
    releases_dir = root / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)

    release_id = _safe_id(commit_sha)
    release_dir = releases_dir / release_id
    shutil.copytree(
        source_plugin,
        release_dir,
        symlinks=False,
        ignore=shutil.ignore_patterns(*IGNORE_PATTERNS),
    )
    user_claude = checkout / "user" / "CLAUDE.md"
    if user_claude.is_file():
        dst_user = release_dir / "user"
        dst_user.mkdir(parents=True, exist_ok=True)
        shutil.copy2(user_claude, dst_user / "CLAUDE.md")
    write_json(
        release_dir / "manifest.json",
        {
            "release_id": release_id,
            "source": str(checkout),
            "commit_sha": commit_sha,
            "published_at": _now_stamp(),
        },
        prefix=".manifest-",
    )

    active_link = root / "active-plugin"
    tmp_link = root / f".active-plugin-{secrets.token_hex(6)}"
    try:
        os.symlink(str(release_dir), str(tmp_link))
        os.replace(str(tmp_link), str(active_link))
    except BaseException:
        if tmp_link.is_symlink() or tmp_link.exists():
            try:
                tmp_link.unlink()
            except OSError:
                pass
        raise

    # Prune old releases beyond `keep`, never deleting the active target.
    active_resolved = release_dir.resolve()
    existing = sorted(
        (p for p in releases_dir.iterdir() if p.is_dir()),
        key=lambda p: p.name,
        reverse=True,
    )
    for stale in existing[max(1, keep):]:
        if stale.resolve() == active_resolved:
            continue
        shutil.rmtree(stale, ignore_errors=True)

    return {
        "release_id": release_id,
        "release_dir": str(release_dir),
        "active_link": str(active_link),
        "commit_sha": commit_sha,
    }


def resolve_active_plugin(fallback_root: str | Path, *, harness_root: str | Path | None = None) -> Path:
    """Return resolved `~/.claude/harness/active-plugin` when present, else `fallback_root`."""
    root = Path(harness_root) if harness_root is not None else Path(harness_home())
    active = root / "active-plugin"
    try:
        if active.is_dir():
            return active.resolve()
    except OSError:
        pass
    return Path(fallback_root).resolve()


def stable_plugin(fallback_root: str | Path, relative: str | Path, *, harness_root: str | Path | None = None) -> Path:
    """The plugin root to write into a lasting registration of the file `relative` (#833).

    The `active-plugin` link itself, not resolved, when it leads to that file, else `fallback_root`. The link
    names the current release after every publish; the dated folder behind it is pruned a few releases later.
    """
    root = Path(harness_root) if harness_root is not None else Path(harness_home())
    link = root / "active-plugin"
    return link if os.path.isfile(link / relative) else Path(fallback_root)


def in_dated_release(path: str | Path, *, harness_root: str | Path | None = None) -> bool:
    """Whether `path`, as spelled, goes through `<harness home>/releases/`, whose folders publishing prunes.

    Compares each parent folder by identity, so another spelling of the home still counts, while a path through
    `active-plugin` (which only resolves into `releases/`) and an unrelated folder named `releases` do not.
    """
    root = Path(harness_root) if harness_root is not None else Path(harness_home())
    for folder in Path(path).parents:
        try:
            if os.path.samefile(folder, root / "releases"):
                return True
        except OSError:
            continue
    return False


def link_local_bin(source_bin: str | Path, *, local_bin: str | Path | None = None) -> dict:
    """Atomically symlink executable `harness-*` tools from `source_bin` into `~/.local/bin` (#779).

    Never overwrites a non-symlink file in `local_bin`.
    """
    src_dir = Path(source_bin)
    dst_dir = Path(local_bin) if local_bin is not None else (Path(os.path.expanduser("~")) / ".local" / "bin")
    dst_dir.mkdir(parents=True, exist_ok=True)
    linked, unchanged, skipped = [], [], []
    if not src_dir.is_dir():
        return {"dir": str(dst_dir), "linked": linked, "unchanged": unchanged, "skipped": skipped}
    for item in sorted(src_dir.iterdir(), key=lambda p: p.name):
        if not item.name.startswith("harness-") or not item.is_file() or not os.access(item, os.X_OK):
            continue
        target = str(item)
        dst = dst_dir / item.name
        if dst.exists() and not dst.is_symlink():
            skipped.append(item.name)
            continue
        if dst.is_symlink():
            try:
                if os.readlink(dst) == target:
                    unchanged.append(item.name)
                    continue
            except OSError:
                pass
        tmp = dst_dir / f".{item.name}-{secrets.token_hex(4)}"
        try:
            os.symlink(target, str(tmp))
            os.replace(str(tmp), str(dst))
            linked.append(item.name)
        except BaseException:
            if tmp.is_symlink() or tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise
    return {"dir": str(dst_dir), "linked": linked, "unchanged": unchanged, "skipped": skipped}
