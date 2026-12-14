"""Host-side readiness inspection for read-only Gemini planning (#744).

Reads only local host state and `agy --version` (credential-scrubbed, stdin closed, no inference,
no writes to account or checkout trust). Consumed by `plugins/harness/bin/harness-gemini` and
validated by `harness_lib.providers.gemini_observation`.
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
from pathlib import Path

from harness_lib import providers
from harness_lib.paths import canonical_path, repo_key
from harness_lib.text import first_line, harness_home, home

DEFAULT_READER_MODEL = "gemini-4-carbon-high"
READER_MODE = "plan"
DEFAULT_WRITER_MODEL = "gemini-4-neon-high"
DEFAULT_WRITER_MODE = "accept-edits"
PURPOSES = providers.PURPOSES
HOST_CONFIG_FILES = (
    "antigravity-cli/settings.json",
    "config/config.json",
    "config/hooks.json",
    "config/mcp_config.json",
)
BOUNDARY_FILES = (
    "lib/harness_lib/gemini_readiness.py",
    "lib/harness_lib/gemini_role.py",
)
OPTIONAL_BOUNDARY_FILES = (
    "hooks/gemini_pretool.py",
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _valid_token(value) -> bool:
    return isinstance(value, str) and bool(value) and value.isprintable() and value == value.strip()


def _regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except OSError:
        return False


def checkout_trust(checkout_canon: str, gemini_root: Path):
    """True when `checkout_canon` matches or sits under a trustedWorkspace in agy settings,
    False when settings exist without trusting it (or settings are absent), None when unreadable
    or malformed."""
    settings_path = gemini_root / "antigravity-cli" / "settings.json"
    try:
        raw = settings_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    workspaces = data.get("trustedWorkspaces")
    if workspaces is None:
        return False
    if not isinstance(workspaces, list) or not all(isinstance(item, str) for item in workspaces):
        return None
    target = Path(checkout_canon)
    for entry in workspaces:
        if not entry or not os.path.isabs(entry):
            continue
        try:
            trusted_dir = Path(canonical_path(entry))
        except OSError:
            continue
        if target == trusted_dir or target.is_relative_to(trusted_dir):
            return True
    return False


def host_selection(purpose: str, harness_root: Path):
    """(model, mode, problem) from ~/.claude/harness/gemini/config.json.
    Writers default to accept-edits and refuse plan mode (#755)."""
    default_model = DEFAULT_WRITER_MODEL if purpose == "writer" else DEFAULT_READER_MODEL
    default_mode = DEFAULT_WRITER_MODE if purpose == "writer" else READER_MODE
    config_path = harness_root / "gemini" / "config.json"
    try:
        raw = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default_model, default_mode, None
    except OSError:
        return None, None, "host_config"
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None, None, "host_config"
    if not isinstance(data, dict):
        return None, None, "host_config"
    entry = data.get(purpose)
    if entry is None:
        return default_model, default_mode, None
    if not isinstance(entry, dict):
        return None, None, "host_config"
    model = entry.get("model", default_model)
    mode = entry.get("mode", default_mode)
    if not _valid_token(model) or not _valid_token(mode):
        return None, None, "host_config"
    if purpose == "writer" and mode.casefold() == READER_MODE:
        return None, None, "writer_plan_mode"
    return model, mode, None


def adapters_equivalent(registered_path: Path, expected_path: Path) -> bool:
    """True when `registered_path` resolves to `expected_path`, or both are regular files with the
    same hook filename and byte-for-byte identical SHA-256 (e.g. active-plugin snapshot vs source checkout, #812)."""
    try:
        reg = registered_path.resolve()
        exp = expected_path.resolve()
    except OSError:
        return False
    if reg == exp:
        return True
    if reg.name != exp.name or not (_regular_file(reg) and _regular_file(exp)):
        return False
    try:
        return sha256_file(reg) == sha256_file(exp)
    except OSError:
        return False


def hooks_installed(plugin_root: Path, gemini_dir: Path) -> bool:
    """Whether <gemini_dir>/config/hooks.json registers this checkout's gemini_pretool.py under 'harness'."""
    hooks_path = gemini_dir / "config" / "hooks.json"
    adapter = (plugin_root / "hooks" / "gemini_pretool.py").resolve()
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(data, dict):
        return False
    harness = data.get("harness")
    if not isinstance(harness, dict) or harness.get("enabled") is False:
        return False
    groups = harness.get("PreToolUse")
    if not isinstance(groups, list):
        return False
    for group in groups:
        if not isinstance(group, dict) or group.get("matcher", "") not in ("", "*"):
            continue
        hooks = group.get("hooks")
        if not isinstance(hooks, list):
            continue
        for hook in hooks:
            if not isinstance(hook, dict) or hook.get("type", "command") != "command":
                continue
            cmd = hook.get("command")
            if not isinstance(cmd, str):
                continue
            try:
                argv = shlex.split(cmd)
            except ValueError:
                continue
            candidates = [argv[0]] if argv else []
            if len(argv) >= 2 and Path(argv[0]).name.startswith("python"):
                candidates.append(argv[1])
            for cand in candidates:
                if adapters_equivalent(Path(cand), adapter):
                    return True
    return False


def canary_verified(plugin_root: Path, version: str | None, harness_root: Path) -> bool:
    """Whether ~/.claude/harness/gemini/canary.json passed for `version` and this checkout's gemini_pretool.py."""
    if not version:
        return False
    adapter = plugin_root / "hooks" / "gemini_pretool.py"
    if not _regular_file(adapter):
        return False
    try:
        digest = sha256_file(adapter)
        stamp = json.loads((harness_root / "gemini" / "canary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return (
        isinstance(stamp, dict)
        and stamp.get("ok") is True
        and stamp.get("agy_version") == version
        and stamp.get("adapter_sha256") == digest
    )


def _hash_tree(root: Path, *, prefix: str = "", allow_symlinks: bool = True) -> dict[str, str] | None:
    """{posix_relpath: sha256} for every file under `root`, or None on unreadable/non-file error."""
    found: dict[str, str] = {}
    if not root.exists() and not root.is_symlink():
        return found
    if not allow_symlinks and root.is_symlink():
        return None
    if not root.is_dir():
        return None
    try:
        entries = sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix())
    except OSError:
        return None
    for item in entries:
        if not allow_symlinks and item.is_symlink():
            return None
        try:
            st = item.stat()
        except OSError:
            return None
        if stat.S_ISDIR(st.st_mode):
            continue
        if not stat.S_ISREG(st.st_mode):
            return None
        rel = prefix + item.relative_to(root).as_posix()
        try:
            found[rel] = sha256_file(item)
        except OSError:
            return None
    return found


def config_digest(checkout_canon: str, gemini_root: Path) -> str | None:
    """Canonical SHA-256 over host ~/.gemini config files and any repo-local .gemini files."""
    host_map: dict[str, str | None] = {}
    for rel in HOST_CONFIG_FILES:
        path = gemini_root / rel
        if not path.exists() and not path.is_symlink():
            host_map[rel] = None
            continue
        if not _regular_file(path):
            return None
        try:
            host_map[rel] = sha256_file(path)
        except OSError:
            return None
    projects = _hash_tree(gemini_root / "config" / "projects", prefix="config/projects/")
    if projects is None:
        return None
    host_map.update(projects)
    repo_map = _hash_tree(Path(checkout_canon) / ".gemini", allow_symlinks=False)
    if repo_map is None:
        return None
    payload = json.dumps({"host": host_map, "repo": repo_map}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def boundary_digest(plugin_root: Path) -> str | None:
    """Canonical SHA-256 over the installed Harness Gemini security-boundary contract files."""
    files: dict[str, str] = {}
    for rel in BOUNDARY_FILES:
        path = plugin_root / rel
        if not _regular_file(path):
            return None
        try:
            files[rel] = sha256_file(path)
        except OSError:
            return None
    for rel in OPTIONAL_BOUNDARY_FILES:
        path = plugin_root / rel
        if path.exists():
            if not _regular_file(path):
                return None
            try:
                files[rel] = sha256_file(path)
            except OSError:
                return None
    payload = json.dumps(files, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def resolve_executable():
    """(resolved_path, sha256, version, missing_key) for `HARNESS_AGY` or `agy` on PATH."""
    found = shutil.which(providers.agy_exe())
    if not found:
        return None, None, None, "executable"
    try:
        resolved = Path(found).resolve(strict=True)
    except OSError:
        return None, None, None, "executable"
    if not _regular_file(resolved):
        return None, None, None, "executable"
    try:
        digest = sha256_file(resolved)
    except OSError:
        return str(resolved), None, None, "executable_sha256"
    code, out, _ = providers._probe([str(resolved), "--version"])
    ver = first_line(out) if code == 0 else ""
    if code != 0 or not _valid_token(ver):
        return str(resolved), digest, None, "version"
    return str(resolved), digest, ver, None


def _sanitize_checks(checks):
    if not isinstance(checks, dict):
        return None
    cleaned = {}
    for key, value in checks.items():
        if not isinstance(key, str):
            continue
        if isinstance(value, dict):
            ok = value.get("ok")
            if ok in (True, False, None):
                cleaned[key] = {"ok": ok}
            else:
                cleaned[key] = {"ok": "malformed"}
        else:
            cleaned[key] = "malformed"
    return cleaned


def load_evidence(checkout_canon: str, purpose: str, harness_root: Path, *,
                  plugin_root: Path | None = None, gemini_dir: Path | None = None, version: str | None = None):
    """(evidence_or_None, missing_items) from ~/.claude/harness/repos/<key>/gemini/<purpose>.json.
    Writers additionally require installed gemini_pretool.py hooks and a passing current canary (#755)."""
    if purpose == "writer":
        if plugin_root is None or gemini_dir is None or not hooks_installed(plugin_root, gemini_dir):
            return None, ["writer_hooks_not_installed"]
        if not canary_verified(plugin_root, version, harness_root):
            return None, ["writer_canary_unverified"]
    path = harness_root / "repos" / repo_key(checkout_canon) / "gemini" / f"{purpose}.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, ["saved_observations"]
    except OSError:
        return {}, ["saved_observations_unreadable"]
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}, ["saved_observations_malformed"]
    if not isinstance(data, dict):
        return {}, ["saved_observations_malformed"]
    if data.get("purpose") != purpose:
        return {}, ["saved_observations_purpose_mismatch"]
    saved_repo = data.get("repo")
    if not isinstance(saved_repo, str) or not saved_repo or canonical_path(saved_repo) != checkout_canon:
        return {}, ["saved_observations_repo_mismatch"]
    checks = _sanitize_checks(data.get("checks"))
    required_checks = providers.GEMINI_WRITER_CHECKS if purpose == "writer" else providers.GEMINI_READER_CHECKS
    missing = []
    if not isinstance(checks, dict):
        missing.append("checks")
    else:
        for name in required_checks:
            entry = checks.get(name)
            if not (isinstance(entry, dict) and entry.get("ok") is True):
                missing.append(f"check:{name}")
    evidence = {
        "verified_at": data.get("verified_at"),
        "tuple": data.get("tuple"),
        "checks": checks,
    }
    return evidence, missing


def check(checkout: str, purpose: str, *, plugin_root: Path, gemini_root: Path | None = None,
          harness_root: Path | None = None) -> dict:
    """Build the sanitized readiness payload consumed by `providers.gemini_observation`."""
    checkout_canon = canonical_path(checkout)
    gemini_dir = gemini_root if gemini_root is not None else Path(home(".gemini"))
    harness_dir = harness_root if harness_root is not None else Path(harness_home())
    missing: list[str] = []

    trusted = checkout_trust(checkout_canon, gemini_dir)
    if trusted is False:
        missing.append("checkout_trust")
    elif trusted is None:
        missing.append("checkout_trust_unreadable")

    exe, exe_sha, version, exe_missing = resolve_executable()
    if exe_missing:
        missing.append(exe_missing)

    model, mode, sel_missing = host_selection(purpose, harness_dir)
    if sel_missing:
        missing.append(sel_missing)

    cfg_sha = config_digest(checkout_canon, gemini_dir)
    if cfg_sha is None:
        missing.append("config_sha256")

    bnd_sha = boundary_digest(plugin_root)
    if bnd_sha is None:
        missing.append("boundary_sha256")

    current = None
    if all(item is not None for item in (exe, exe_sha, version, model, mode, cfg_sha, bnd_sha)):
        current = {
            "executable": exe,
            "executable_sha256": exe_sha,
            "version": version,
            "model": model,
            "mode": mode,
            "config_sha256": cfg_sha,
            "boundary_sha256": bnd_sha,
        }

    evidence, ev_missing = load_evidence(
        checkout_canon,
        purpose,
        harness_dir,
        plugin_root=plugin_root,
        gemini_dir=gemini_dir,
        version=version,
    )
    missing.extend(ev_missing)

    return {
        "purpose": purpose,
        "repo": checkout_canon,
        "trusted": trusted,
        "current": current,
        "evidence": evidence,
        "missing": missing,
    }
