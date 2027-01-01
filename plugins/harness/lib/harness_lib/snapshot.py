"""The filtered Git snapshot harness-gpt gives another provider: which committed blobs of a revision may leave
this machine, copied into a folder, with an inventory of what was supplied (revision, blob ids, modes, sizes,
inclusion reasons, bounds and omission counts by category) and a local-only list of each omitted path. Path
categories are decided from the tree entry alone, so a private or sensitive blob is never read. Git filters
are never executed and symlinks are never followed. Explicit private attachments are read through a separate bounded
path in the same bundle. See docs/design.md (OpenAI consultations).

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""
from __future__ import annotations

from collections import Counter, deque
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from urllib.parse import unquote

from harness_lib import drivers
from harness_lib.backups import SETTING, SHA_RE, secret, sensitive_patterns
from harness_lib.cli import Problem
from harness_lib.secret_patterns import COMPILED
from harness_lib.settings import glob_match, patterns as parse_patterns, setting_from, settings_env
from harness_lib.text import parse_iso, write_text

FILE_LIMIT = 2 * 1024 * 1024
TREE_LIMIT = 128 * 1024 * 1024
BRIEF_LIMIT = 64000
BOUNDS = {"file_bytes": FILE_LIMIT, "tree_bytes": TREE_LIMIT, "brief_chars": BRIEF_LIMIT}
# Omission categories in the order they are decided, the first match winning; the first four need no blob read.
CATEGORIES = ("private_path", "sensitive_pattern", "not_regular", "unsupported_type", "oversize", "undecodable",
              "secret_content")
DIAGNOSTICS = "harness-gpt"    # the local-only folder in the git common dir: omitted-<revision>.json
REGULAR = ("100644", "100755")
PROTECTED = {"backups", "credentials", "secrets", ".ssh", ".aws", ".codex", ".agents", ".claude", ".git"}
PRIVATE = {"data", "node_modules", "vendor", ".venv"}
ATTACH_ROOTS = "HARNESS_GPT_ATTACH_ROOTS"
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


def git(repo, *args, **options):
    """git's output in `repo`, as bytes; `options` (`input`) go to subprocess."""
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    return subprocess.check_output(["git", "-C", str(repo), *args], env=env, stderr=subprocess.DEVNULL, timeout=60,
                                   **options)


def common_dir(repo):
    """The repository's git common dir, resolved (the main checkout's .git for a linked worktree too)."""
    return (Path(repo) / os.fsdecode(git(repo, "rev-parse", "--git-common-dir")).strip()).resolve()


def has_secret(text):
    return any(pattern.search(text) for _, pattern in COMPILED)


def protected_path(path):
    """Paths kept local even when named explicitly as attachments."""
    name = path.as_posix()
    return (secret(name) or any(part.lower() in PROTECTED for part in path.parts)
            or any(ord(c) < 32 for c in name) or PRIVATE_NAME.search(path.stem.lower())
            or path.name.lower() in {".envrc", "kubeconfig"})


def path_category(name, patterns):
    """private_path or sensitive_pattern when the path alone keeps its blob local, else None."""
    path = Path(name)
    if protected_path(path) or any(part.lower() in PRIVATE for part in path.parts):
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


def tree(repo, sha):
    """(path, mode, type, object id, size) of each entry in `sha`'s whole tree, in tree order, as git prints them."""
    for entry in git(repo, "ls-tree", "-rlz", sha).split(b"\0"):
        if entry:
            meta, raw = entry.split(b"\t", 1)
            yield (os.fsdecode(raw), *(field.decode() for field in meta.split()))


def collect(repo, sha, folder, patterns, wanted=None, unavailable=None):
    """Copy `sha`'s eligible blobs (only the paths in `wanted`, when given) into `folder` at their paths. Returns
    the supplied files in tree order, each {path, mode, oid, size, reason}, and the omitted (path, category)
    pairs. ValueError when the eligible blobs together exceed TREE_LIMIT. Discovery can collect unavailable blobs
    in a set instead of failing the snapshot."""
    files, omitted, total = [], [], 0
    for name, mode, kind, oid, size in tree(repo, sha):
        if wanted is not None and name not in wanted:
            continue
        category, why = classify(name, mode, kind, 0 if size == "BAD" and unavailable is not None else size, patterns)
        if category is None:
            if size == "BAD" and unavailable is not None:
                unavailable.add(name)
                continue
            total += int(size)
            if total > TREE_LIMIT:
                raise ValueError("eligible source exceeds the snapshot size limit")
            try:
                content = git(repo, "cat-file", "blob", oid)
            except subprocess.CalledProcessError:
                if unavailable is None:
                    raise
                unavailable.add(name)
                continue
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


def harmless(name):
    """Whether the path `name` may itself stand in a prompt."""
    return name.isprintable() and not has_secret(name)


def texts(repo, sha, patterns, wanted):
    """`collect` of the paths in `wanted`, as ({path: text}, the omitted pairs)."""
    with tempfile.TemporaryDirectory(prefix="harness-files-") as root:
        files, omitted = collect(repo, sha, Path(root), patterns, set(wanted))
        return {row["path"]: (Path(root) / row["path"]).read_bytes().decode("utf-8") for row in files}, omitted


def ages(repo, sha):
    """{path: how many paths were changed later} for every path in the history of `sha`."""
    age = {}
    for raw in git(repo, "log", "--format=", "--name-only", "--no-renames", "--no-show-signature", "-z", sha,
                   "--").split(b"\0"):
        age.setdefault(os.fsdecode(raw), len(age))
    return age


def choose(repo, sha, patterns, limit, named=(), order=None, cost=None):
    """Files of `sha` for a prompt, whole ones of at most `limit` bytes together, each as `collect` lets it out:
    ({path: text}, the paths of those that did not fit, how many were kept back). First those in `named`, then the
    others in the folders of the named ones, each time the last changed first; when that is no file at all, the last
    changed of the whole project. With `order`, a list of paths, those files and no others, in that order. What did not
    fit and what was kept back is of the same files. `cost(path, text)` is what a file takes of the limit, by default
    its size. A file that does not fit leaves its room to the next."""
    sizes, kept = {}, set()
    for name, mode, kind, _oid, size in tree(repo, sha):
        if harmless(name) and classify(name, mode, kind, size, patterns)[0] is None:
            sizes[name] = int(size)
        else:
            kept.add(name)
    if order is None:
        folders = {os.path.dirname(name) for name in (*sizes, *kept) if name in named}
        near = [name for name in sizes if os.path.dirname(name) in folders]
        if near:
            kept = {name for name in kept if os.path.dirname(name) in folders}
        age = ages(repo, sha)
        order = sorted(near or sizes, key=lambda name: (name not in named, age.get(name, len(age))))
    else:
        kept.intersection_update(order)
    waiting = deque(name for name in order if name in sizes)
    if cost:      # known before a file is read: its size and what an empty one takes
        sizes = {name: sizes[name] + cost(name, "") for name in waiting}
    chosen, room, unfit = {}, limit, []
    while waiting:
        batch, left = [], room      # what fits even when `collect` lets all of it out
        while waiting and sizes[waiting[0]] <= left:
            batch.append(waiting.popleft())
            left -= sizes[batch[-1]]
        if not batch:
            unfit.append(waiting.popleft())
            continue
        found, omitted = texts(repo, sha, patterns, batch)
        for name in batch:
            if name in found:
                size = cost(name, found[name]) if cost else sizes[name]
                if size > room:
                    unfit.append(name)
                else:
                    chosen[name] = found[name]
                    room -= size
        kept.update(name for name, _category in omitted)
    return chosen, unfit, len(kept)


def inventory(revision, files, omitted):
    """What a consultation was given: the revision, each supplied blob, the bounds and omission counts only."""
    counts = dict.fromkeys(CATEGORIES, 0)
    for _, category in omitted:
        counts[category] += 1
    return {"revision": revision, "files": files, "bounds": dict(BOUNDS), "omitted": counts}


def supply(repo, revision, folder, patterns, *, attachments=(), provider=None):
    """`revision`'s filtered source into folder/source/, its inventory into folder/inventory.json, and the omitted
    paths into <git common dir>/harness-gpt/omitted-<revision>.json. Explicit private attachments require provider
    consent and share the source byte budget. Returns {path: mode} of the supplied source and its omitted count."""
    common = common_dir(repo)
    if attachments:
        main = str(common.parent)
        roots = attachment_roots(main)
        if provider not in drivers.DATA_OPT_INS:
            raise ValueError("the provider does not support private attachments")
        refusal = drivers.data_refusal(main, provider, private=True)
        if refusal:
            raise ValueError(refusal)
    files, omitted = collect(repo, revision, folder / "source", patterns)
    listed = inventory(revision, files, omitted)
    if attachments:
        remaining = TREE_LIMIT - sum(row["size"] for row in files)
        listed["attachments"] = copy_attachments(Path(repo), folder, attachments, roots, remaining)
    detail = {"revision": revision, "omitted": [{"path": name, "category": category} for name, category in omitted]}
    write_text(str(common / DIAGNOSTICS / f"omitted-{revision}.json"), json.dumps(detail, indent=2) + "\n",
               prefix=".omitted-")
    (folder / "inventory.json").write_text(json.dumps(listed, indent=2) + "\n")
    return {f["path"]: f["mode"] for f in files}, len(omitted)


CATALOG_LIMIT = 4 * 1024 * 1024
BUNDLE_LIFETIME = timedelta(hours=1)
RELATIONS = {"code_design": ("code", "design"), "template_schema": ("template", "schema"),
             "generated_consumer": ("schema", "generated_consumer")}
ATTACHMENTS = {"board", "epic", "decision", "owner_comment", "owner_answer", "ticket_context"}
PRIVATE_FIELDS = {"body", "context", "ticket_context", "comments", "owner_comment", "owner_comments", "owner_answers"}
PATH_TOKEN = re.compile(r"[\w.%~/+-]+")


def read_regular(path, limit, dir_fd=None):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("expected a regular file")
        if info.st_size > limit:
            raise ValueError("file exceeds its byte limit")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("file exceeds its byte limit")
        return data


def attachment_roots(main):
    configured = setting_from(ATTACH_ROOTS, pinned_env(main, "HEAD")) or ""

    def expand(match):
        value = os.environ.get(match[1].strip("{}"))
        if not value:
            raise ValueError(f"{ATTACH_ROOTS} references an unset or empty environment variable")
        return value

    roots = []
    for name in parse_patterns(configured):
        root = Path(os.path.expanduser(re.sub(r"\$(\w+|\{[^}]*\})", expand, name)))
        if root.anchor != "/" or len(root.parts) < 2 or ".." in root.parts:
            raise ValueError(f"{ATTACH_ROOTS} must name absolute project directories without parent traversal")
        roots.append(root)
    if not roots:
        raise ValueError(f"no attachment roots configured in {ATTACH_ROOTS}")
    return roots


def read_attachment(path):
    """Open each directory relative to its pinned parent, then read and check the same file descriptor."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return read_regular(path.name, FILE_LIMIT, fd)
    except OSError as err:
        reason = "symlink or non-directory component" if err.errno in (errno.ELOOP, errno.ENOTDIR) else err.strerror
        raise ValueError(f"cannot read file ({reason})") from err
    finally:
        os.close(fd)


def copy_attachments(repo, folder, paths, roots, remaining):
    rows, seen = [], set()
    for index, name in enumerate(paths, 1):
        try:
            path = repo / Path(name).expanduser()
            if path.anchor != "/" or ".." in path.parts or not any(root in path.parents for root in roots):
                raise ValueError("path is outside the configured roots or uses parent traversal")
            if (not name or name.endswith(("/", "/.")) or protected_path(path)
                    or not path.name.isprintable() or has_secret(path.name)):
                raise ValueError("credential, protected or invalid file path")
            if path in seen:
                continue
            content = read_attachment(path)
            if len(content) > remaining:
                raise ValueError("source and attachments exceed the bundle byte limit")
            category = content_category(content)
            if category:
                raise ValueError("secret-shaped content" if category == "secret_content" else "expected UTF-8 text without NUL")
        except (ValueError, RuntimeError) as err:
            raise ValueError(f"--attach #{index}: {err}") from err
        target = Path("private") / str(index) / path.name
        (folder / target).parent.mkdir(parents=True)
        (folder / target).write_bytes(content)
        rows.append({"path": target.as_posix(), "private": True, "size": len(content), "sha256": digest(content)})
        seen.add(path)
        remaining -= len(content)
    return rows


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def digest(content):
    return hashlib.sha256(content).hexdigest()


def text_exclusion(text, patterns, omit_private):
    """Scan literal text and decoded JSON fields. Board captures may be serialized JSON."""
    pending = [text]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if omit_private and any(k.lower() in PRIVATE_FIELDS and v for k, v in value.items()):
                return "private_evidence"
            if any(has_secret(f'{k}="{v}"') for k, v in value.items() if isinstance(v, str)):
                return "secret_content"
            pending.extend(value)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str):
            decoded = unquote(value)
            category = content_category(decoded.encode("utf-8"))
            if category:
                return category
            if any(path_category(token.strip("/").rstrip("."), patterns) for token in PATH_TOKEN.findall(decoded)
                   if "/" in token or "." in token):
                return "private_reference"
            if value.lstrip().startswith(("{", "[")):
                try:
                    pending.append(json.loads(value))
                except json.JSONDecodeError:
                    pass
    return None


def bundle_store(create=False):
    root = Path(tempfile.gettempdir()).resolve() / f"harness-gpt-bundles-{os.getuid()}"
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid():
        raise ValueError("invalid bundle store")
    return root


def bundle_identity(info):
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("invalid bundle directory")
    return [info.st_dev, info.st_ino, getattr(info, "st_birthtime", None)]


def owned_bundle(bundle):
    folder = Path(bundle)
    if folder.parent != bundle_store() or not re.fullmatch(r"bundle-[a-z0-9_]{8}", folder.name):
        raise ValueError("expected an owned bundle")
    owner = folder.with_suffix(".owner")
    saved = json.loads(read_regular(owner, 4096))
    if isinstance(saved, list):  # Releases still work for bundles created before receipts were persisted.
        saved = {"identity": saved}
    if not isinstance(saved, dict) or bundle_identity(folder.lstat()) != saved.get("identity"):
        raise ValueError("bundle ownership mismatch")
    return folder, owner, saved


def release_bundle(bundle):
    folder, owner, _ = owned_bundle(bundle)
    shutil.rmtree(folder)
    owner.unlink()
    return {"released": True}


def validate_bundle(receipt, *, destination=None):
    """Validate against the receipt, optionally copying exactly the bytes that passed validation."""
    folder, _, saved = owned_bundle(receipt["bundle"])
    root = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if bundle_identity(os.fstat(root)) != saved["identity"]:
            raise ValueError("bundle directory changed")
        return _validate_bundle(receipt, root, destination)
    finally:
        os.close(root)


def validate_copy(folder, receipt):
    """Validate a private copy validate_bundle made (a council followup's pinned evidence, #665) against `receipt` as
    a bundle is checked: the same digests, the expiry, exactly the manifest's files and no links. No ownership record."""
    root = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return _validate_bundle(receipt, root, None)
    finally:
        os.close(root)


def _validate_bundle(receipt, root, destination):
    raw = read_regular("manifest.json", CATALOG_LIMIT, root)
    if digest(raw) != receipt["manifest_sha256"]:
        raise ValueError("bundle manifest changed")
    manifest = json.loads(raw)
    created, expires = (parse_iso(manifest[k]) for k in ("created_at", "expires_at"))
    if (manifest["head"] != receipt["head"] or not created <= datetime.now(timezone.utc) < expires
            or expires - created != BUNDLE_LIFETIME):
        raise ValueError("bundle revision or expiry mismatch")
    expected = {"manifest.json": (receipt["manifest_sha256"], CATALOG_LIMIT),
                "brief.txt": (receipt["brief_sha256"], BRIEF_LIMIT * 4),
                "evidence.json": (receipt["evidence_sha256"], CATALOG_LIMIT)}
    expected.update({"source/" + row["path"]: (row["sha256"], row["size"]) for row in manifest["files"]})
    allowed_dirs = {p for name in expected for p in Path(name).parents}
    for parent, dirs, names, fd in os.fwalk(".", dir_fd=root):
        relative = Path(parent)
        if any(relative / d not in allowed_dirs or not stat.S_ISDIR(os.stat(d, dir_fd=fd, follow_symlinks=False).st_mode)
               for d in dirs):
            raise ValueError("unexpected or linked bundle directory")
        for name in names:
            check = expected.pop((relative / name).as_posix(), None)
            if not check:
                raise ValueError("bundle content changed")
            data = read_regular(name, check[1], fd)
            if digest(data) != check[0]:
                raise ValueError("bundle content changed")
            if destination is not None:
                target = destination / relative / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    stream.write(data)
    if expected:
        raise ValueError("bundle content missing")
    return manifest


def copy_discovery(bundle, repo, destination):
    folder, _, saved = owned_bundle(bundle)
    if saved.get("repository") != str(common_dir(repo)) or "receipt" not in saved:
        raise ValueError("bundle requires a discovery receipt for this repository")
    receipt = saved["receipt"]
    validate_bundle(dict(receipt, bundle=str(folder)), destination=destination)
    return dict(receipt, receipt_sha256=digest(json_bytes(receipt)))


def read_approved_brief(path, expected_sha256):
    """Return the exact brief bytes checked against the discovery receipt."""
    path = Path(os.path.abspath(path))
    if sys.platform == "darwin" and path.parts[1:2] in (("tmp",), ("var",)):
        path = Path("/private") / path.relative_to("/")
    if path.parent.resolve() != path.parent:
        raise Problem("--brief-file must not use symlinked directories")
    brief = read_regular(path, BRIEF_LIMIT * 4)
    if digest(brief) != expected_sha256:
        raise Problem("--brief-file does not match the approved brief")
    return brief


def resolve_catalog(catalog, patterns, omit_private):
    """Filter catalog metadata before it can become an omission diagnostic or source selector."""
    fields = ("paths", "evidence", "required", "relationships")
    if not isinstance(catalog, dict) or set(catalog) - set(fields):
        raise ValueError("invalid source catalog")
    paths, evidence, required, relationships = (catalog.get(k, []) for k in fields)
    if any(not isinstance(catalog.get(k, []), list) for k in fields) or sum(map(len, catalog.values())) > 1024:
        raise ValueError("invalid catalog arrays or too many entries")
    excluded, missing, wanted, attachments, links = Counter(), [], set(), [], []

    def visible(value, path=False):
        if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 4096:
            return False
        if path and any(p in ("", ".", "..") for p in value.split("/")):
            return False
        return not (path_category(value, patterns) or text_exclusion(value, patterns, omit_private))

    for path in paths:
        if visible(path, path=True):
            wanted.add(path)
        else:
            excluded["path"] += 1
    for is_capture, row in [(True, row) for row in evidence] + [(False, row) for row in required]:
        if not isinstance(row, dict) or not all(visible(row.get(k)) for k in ("kind", "source")):
            excluded["metadata"] += 1
            continue
        kind, source = row["kind"], row["source"]
        if row.get("private") or (omit_private and (kind in {"owner_comment", "owner_answer", "ticket_context"}
                                                     or "#issuecomment-" in source.lower())):
            excluded["private_evidence"] += 1
        elif kind == "connector" or source.lower().startswith("mcp:"):
            missing.append({"kind": kind, "source": source, "reason": "connector unavailable in local discovery"})
        elif not is_capture and visible(row.get("reason")):
            missing.append({k: row[k] for k in ("kind", "source", "reason")})
        elif (kind in ATTACHMENTS and is_capture and visible(row.get("captured_at")) and parse_iso(row["captured_at"])
              and isinstance(row.get("text"), str) and len(row["text"].encode("utf-8")) <= FILE_LIMIT
              and not text_exclusion(row["text"], patterns, omit_private)):
            attachments.append({k: row[k] for k in ("kind", "source", "captured_at", "text")})
        else:
            excluded["evidence"] += 1
    for row in relationships:
        if not isinstance(row, dict) or not isinstance(row.get("kind"), str) or row["kind"] not in RELATIONS:
            excluded["relationship"] += 1
            continue
        if row.get("private"):
            excluded["private_evidence"] += 1
            continue
        links.append(dict(kind=row["kind"], **{k: row[k] if visible(row.get(k), path=True) else None
                                             for k in ("source", "target")}))
        wanted.update(links[-1][k] for k in ("source", "target") if links[-1][k] is not None)
    return wanted, attachments, links, missing, excluded


def pinned_env(repo, revision):
    """Load the bounded regular settings blob from the selected revision."""
    committed = git(repo, "ls-tree", "-l", revision, "--", ".claude/settings.json").split()
    if not committed:
        return {}
    if committed[0].decode() not in REGULAR or int(committed[3]) > FILE_LIMIT:
        raise ValueError("invalid pinned project settings")
    try:
        settings = json.loads(git(repo, "cat-file", "blob", committed[2].decode()))
    except (ValueError, RecursionError) as err:
        raise ValueError("invalid pinned project settings") from err
    env = settings.get("env", {}) if isinstance(settings, dict) else None
    if isinstance(env, dict):
        return env
    raise ValueError("invalid pinned project settings")


def discover(repo, head, brief, catalog_file):
    if not SHA_RE.fullmatch(head) or git(repo, "rev-parse", "--verify", f"{head}^{{commit}}").decode().strip() != head:
        raise ValueError("expected a full local commit SHA")
    main = str(common_dir(repo).parent)
    pinned = pinned_env(repo, head)
    patterns = sensitive_patterns(main) + parse_patterns(setting_from(SETTING, pinned) or "")
    privacy_setting = "HARNESS_GPT_OMIT_PRIVATE"
    omit_private = any((v or "").strip().lower() in ("1", "true") for v in (
        os.environ.get(privacy_setting), setting_from(privacy_setting, pinned),
        setting_from(privacy_setting, settings_env(main, ("settings.json",)))))
    if len(brief) > BRIEF_LIMIT or text_exclusion(brief, patterns, omit_private):
        raise ValueError("brief exceeds its bound or contains excluded text")
    catalog = json.loads(read_regular(catalog_file, CATALOG_LIMIT))
    wanted, evidence, links, missing, excluded = resolve_catalog(catalog, patterns, omit_private)
    folder = Path(tempfile.mkdtemp(prefix="bundle-", dir=bundle_store(create=True)))
    owner = folder.with_suffix(".owner")
    try:
        unavailable = set()
        files, omitted = collect(repo, head, folder / "source", patterns, wanted, unavailable)
        hidden = dict(omitted)
        excluded.update(hidden.values())
        by_path = {row["path"]: row for row in files}
        missing.extend({"kind": "path", "source": path, "reason": ("blob unavailable locally" if path in unavailable
                                                                    else "not present at the pinned commit")}
                       for path in sorted(wanted - by_path.keys() - hidden.keys()))
        for row in files:
            content = read_regular(folder / "source" / row["path"], row["size"])
            git_hash = hashlib.sha1 if len(head) == 40 else hashlib.sha256
            if git_hash(f"blob {len(content)}\0".encode() + content).hexdigest() != row["oid"]:
                raise ValueError("source does not match the pinned Git blob")
            row["sha256"] = digest(content)
        covered = {row["kind"] for row in evidence}
        for link in links:
            endpoints = link["endpoints"] = {}
            for key, category in zip(("source", "target"), RELATIONS[link["kind"]]):
                path = link[key]
                if path is None or path in hidden:
                    link[key] = None
                    endpoints[key] = {"reason": "source excluded"}
                elif path in by_path:
                    endpoints[key] = {k: by_path[path][k] for k in ("oid", "sha256")}
                    covered.add(category)
                else:
                    endpoints[key] = {"reason": "source unavailable in the pinned selection"}
        categories = {category for pair in RELATIONS.values() for category in pair} | {"board", "epic", "decision"}
        missing.extend({"kind": kind, "source": kind, "reason": "no source identified for this category"}
                       for kind in sorted(categories - covered - {row["kind"] for row in missing}))
        now = datetime.now(timezone.utc)
        manifest = dict(head=head, created_at=now.isoformat(), expires_at=(now + BUNDLE_LIFETIME).isoformat(),
                        bounds=BOUNDS, files=files, missing=missing, excluded=dict(excluded), relationships=links,
                        evidence=[dict(kind=e["kind"], source=e["source"], captured_at=e["captured_at"],
                                       sha256=digest(e["text"].encode("utf-8"))) for e in evidence])
        payload = {"brief": brief.encode("utf-8"), "evidence": json_bytes(evidence), "manifest": json_bytes(manifest)}
        if (any(len(payload[k]) > CATALOG_LIMIT for k in ("manifest", "evidence"))
                or sum(map(len, payload.values())) + sum(row["size"] for row in files) > TREE_LIMIT):
            raise ValueError("bundle exceeds its aggregate bound")
        binding = seal(folder, repo, head, payload)
        return dict(binding, bundle=str(folder), missing=missing, excluded=dict(excluded))
    except BaseException:
        shutil.rmtree(folder)
        owner.unlink(missing_ok=True)
        raise


def seal(folder, repo, head, payload):
    """Write a bundle's brief.txt, evidence.json and manifest.json from `payload` and its ownership record beside
    it, then validate the whole bundle. Returns the binding: head and the three digests."""
    for key, data in payload.items():
        (folder / ("brief.txt" if key == "brief" else key + ".json")).write_bytes(data)
    binding = dict(head=head, **{k + "_sha256": digest(data) for k, data in payload.items()})
    with folder.with_suffix(".owner").open("xb") as stream:
        stream.write(json_bytes(dict(identity=bundle_identity(folder.lstat()), repository=str(common_dir(repo)),
                                     receipt=binding)))
    validate_bundle(dict(binding, bundle=str(folder)))
    return binding


def council_bundle(bundle, repo, header, limit, round_brief=None):
    """The one common bundle of a council round (#663), derived once from the owned discovery `bundle`, which is
    only read: `header` then the approved brief, the evidence unchanged, and the manifest's source files kept in
    manifest order while brief, manifest, evidence and sources together stay within `limit` bytes. A file left out
    becomes a missing path of the manifest and its relationship ends lose their digests. Returns the receipt with
    `bundle` and the [(path, reason)] left out; ValueError when the brief and evidence alone exceed `limit`.
    `round_brief` (bytes), for a later round of the same council (#664), replaces brief.txt while the sources kept
    stay those `header` and the approved brief leave room for, so the manifest is round one's byte for byte."""
    store = bundle_store()
    with tempfile.TemporaryDirectory(prefix="council-", dir=store) as tmp:
        copy = Path(tmp)
        receipt = copy_discovery(bundle, repo, copy)
        manifest = json.loads((copy / "manifest.json").read_bytes())
        brief = header.encode("utf-8") + (copy / "brief.txt").read_bytes()
        evidence = (copy / "evidence.json").read_bytes()
        why = f"left out to fit the smallest participating council input limit ({limit} bytes)"

        def draft(kept):
            names = {row["path"] for row in kept}
            dropped = [row["path"] for row in manifest["files"] if row["path"] not in names]
            gone = set(dropped)
            links = [dict(link, endpoints={end: {"reason": why} if link.get(end) in gone else value
                                           for end, value in link["endpoints"].items()})
                     for link in manifest["relationships"]]
            data = json_bytes(dict(manifest, files=kept, relationships=links, missing=manifest["missing"] + [
                {"kind": "path", "source": path, "reason": why} for path in dropped]))
            return data, dropped, len(brief) + len(evidence) + len(data) + sum(row["size"] for row in kept)

        kept = []
        data, dropped, size = draft(kept)
        if size > limit:
            raise ValueError(f"the brief and evidence exceed the smallest participating input limit ({limit} bytes)")
        for row in manifest["files"]:
            if size + row["size"] > limit:
                continue
            trial = draft(kept + [row])
            if trial[2] <= limit:
                kept.append(row)
                data, dropped, size = trial
        folder = Path(tempfile.mkdtemp(prefix="bundle-", dir=store))
        try:
            for row in kept:
                target = folder / "source" / row["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((copy / "source" / row["path"]).read_bytes())
            binding = seal(folder, repo, receipt["head"], {"brief": brief if round_brief is None else round_brief,
                                                           "evidence": evidence, "manifest": data})
        except BaseException:
            shutil.rmtree(folder)
            folder.with_suffix(".owner").unlink(missing_ok=True)
            raise
    return dict(binding, bundle=str(folder)), [(path, why) for path in dropped]
