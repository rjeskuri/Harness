"""The rules behind harness-golden: which files are a project's golden documents, which commits they have to keep up
with, and what in them no longer agrees with the tree. Everything is read from one commit and its history, nothing
from the working files. Contract: docs/contracts/bin-tools.md, harness-golden.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import bisect
import html
import os
import posixpath
import re
import subprocess
from typing import NamedTuple
from urllib.parse import unquote

from harness_lib.cli import Problem
from harness_lib.settings import DEFAULT_SOURCE_EXEMPT, DEFAULT_TEST_PATTERNS, glob_match, patterns, setting_from
from harness_lib.snapshot import common_dir, git, pinned_env

ENTRY = "docs/golden.md"
TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir, "templates", "golden.md")
SETTING = "HARNESS_GOLDEN_DOCS"
STALE = 10  # source commits since the last change to the set
MAIN_REFS = ("refs/remotes/origin/main", "refs/heads/main", "HEAD")
SYMLINK, SUBMODULE = "120000", "160000"
# A reason needs a word. A squash merge writes each commit's first line as a list item.
NO_DOCS = re.compile(r"^(?:\* )?Docs: none, because[ \t]([^\n]*\w[^\n]*)", re.M)

FENCE = re.compile(r"[\s>]*(?:(?:[-*+]|\d+[.)])\s+)?(`{3,}(?=[^`]*$)|~{3,})")
# A code span ends at a run of as many backticks and never crosses a blank line.
CODE = re.compile(r"(?<![`\\])(`+)(?!`)((?:(?!\n[ \t]*\n).)+?)(?<!`)\1(?!`)", re.S)
# The target of an inline link or image, in <> when it holds spaces, with an optional title; then a reference's.
LINK = re.compile(r"""\]\(\s*(?:<([^<>\n]*)>|((?:\\.|[^\s()\\]|\([^\s()]*\))+))"""
                  r"""(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*\)""")
DEFINITION = re.compile(r"""^ {0,3}\[(?!\^)[^\]\n]+\]:[ \t]*(?:<([^<>\n]*)>|(\S+))[ \t]*(?:["'(].*)?$""", re.M)
ELSEWHERE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:|//|#")
LINE_SUFFIX = re.compile(r":\d+(?:-\d+)?\Z")
COMMENT = re.compile(r"<!--.*?-->", re.S)
PLACEHOLDER = re.compile(r"<[^<>\n]+>")


# --------------------------------------------------------------- the rules
def document_globs(env):
    """The globs of the set of golden documents: the entry page, always, and HARNESS_GOLDEN_DOCS of `env`, a
    project's committed settings."""
    return [ENTRY, *patterns(setting_from(SETTING, env) or "")]


def is_document(path, env):
    """Is the repo-relative `path` one of the golden documents?"""
    return any(glob_match(glob, path) for glob in document_globs(env))


def is_source(path, env):
    """Is `path` neither a test nor exempt? Classified as tests_first.py does, by the patterns of `env` alone."""
    return not any(glob_match(glob, path)
                   for name, default in (("HARNESS_TEST_PATTERNS", DEFAULT_TEST_PATTERNS),
                                         ("HARNESS_SOURCE_EXEMPT", DEFAULT_SOURCE_EXEMPT))
                   for glob in patterns(setting_from(name, env) or default))


def needs_no_docs(message):
    """Does a commit message (or a pull request's text) have a line `Docs: none, because <reason>`?"""
    return bool(NO_DOCS.search(message))


def no_docs_reasons(message):
    """The reason in each such line of `message`, in order."""
    return [reason.strip() for reason in NO_DOCS.findall(message)]


class Commit(NamedTuple):
    """One commit. `paths` is every path it changes, a rename's old and new one; for a merge only the paths that
    differ from all its parents."""

    sha: str
    parents: list
    message: str
    paths: list


def is_source_commit(commit, env):
    """Must the golden documents keep up with `commit`? Not with a merge, one whose message says it needs no
    documents, or one that changes only tests and exempt files."""
    return (len(commit.parents) < 2 and not needs_no_docs(commit.message)
            and any(is_source(path, env) for path in commit.paths))


def commits_behind(commits, env):
    """How many source commits of `commits` (children before their parents) are newer than the last change to a
    golden document: those that are no ancestor of any commit that changes one."""
    documents = {path for path in {path for commit in commits for path in commit.paths} if is_document(path, env)}
    seen, count = set(), 0  # seen: the ancestors, found so far, of changes to a document
    for commit in commits:
        if commit.sha in seen or not documents.isdisjoint(commit.paths):
            seen.update(commit.parents)
        elif is_source_commit(commit, env):
            count += 1
    return count


# --------------------------------------------------------------- what a document names
def blank(text):
    """`text` with everything but its line breaks replaced by spaces, so offsets and lines stay."""
    return re.sub(r"[^\n]", " ", text)


def without_fences(text):
    """`text` with its fenced code blocks blank; one that is never closed runs to the end."""
    out, fence = [], None
    for line in text.split("\n"):
        if fence:
            mark = line.strip(" \t\r>")
            if len(mark) >= len(fence) and not mark.strip(fence[0]):
                fence = None
            line = blank(line)
        else:
            opening = FENCE.match(line)
            if opening:
                fence = opening.group(1)
                line = blank(line)
        out.append(line)
    return "\n".join(out)


def line_finder(text):
    """A function that gives the line number of an offset in `text`."""
    breaks = [match.start() for match in re.finditer("\n", text)]
    return lambda offset: bisect.bisect_left(breaks, offset) + 1


def links(text):
    """(line, target as written) of each link in `text` that is no web address and no place on the same page."""
    text = CODE.sub(lambda code: blank(code.group()), without_fences(text))
    line = line_finder(text)
    for match in sorted([*LINK.finditer(text), *DEFINITION.finditer(text)], key=lambda match: match.start()):
        group = 2 if match.group(1) is None else 1
        target = match.group(group).strip()
        if target and not ELSEWHERE.match(target):
            yield line(match.start(group)), target


def code_spans(text):
    """(line, content on one line) of each piece of `text` in backticks outside a fenced block."""
    text = without_fences(text)
    line = line_finder(text)
    for match in CODE.finditer(text):
        yield line(match.start(2)), " ".join(match.group(2).split())


def link_path(document, target):
    """The repo-relative path that a link `target` in `document` leads to; one that starts with / counts from the
    top of the repository, as on GitHub."""
    plain = html.unescape(re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", target))
    path = unquote(re.split(r"[?#]", plain, maxsplit=1)[0])
    if not path:
        return document
    folder = "" if path.startswith("/") else posixpath.dirname(document)
    return posixpath.normpath(posixpath.join(folder, path.lstrip("/")))


def folders(paths):
    """Every folder above `paths`."""
    found = set()
    for path in paths:
        path = posixpath.dirname(path)
        while path and path != "/" and path not in found:
            found.add(path)
            path = posixpath.dirname(path)
    return found


class Tree:
    """What a commit holds, and what its history ever held. `entries` is {path: (mode, object)}."""

    def __init__(self, entries, commits):
        self.paths = {".", *entries, *folders(entries)}
        self.opaque = {path for path, (mode, _) in entries.items() if mode in (SYMLINK, SUBMODULE)}
        self.old_files = {path for commit in commits for path in commit.paths}
        self.old_folders = folders(self.old_files)

    def has(self, path):
        """Is `path` a file or folder here, or below a symlink or a submodule, where this commit cannot tell?"""
        return path in self.paths or not self.opaque.isdisjoint(folders([path]))

    def lost(self, span):
        """Is `span`, a piece of text in backticks, a path from the top that was here once and is not any more?
        A folder counts only when it is written with a /, because a plain word is mostly no folder."""
        path = posixpath.normpath(LINE_SUFFIX.sub("", span))
        known = path in self.old_files or ("/" in span and path in self.old_folders)
        return known and not self.has(path)


def findings(document, text, tree):
    """(dead links, gone paths) of one document, each a list of {"at": "<document>:<line>", "target"}."""
    dead = [found for found in links(text) if not tree.has(link_path(document, found[1]))]
    gone = [found for found in code_spans(text) if tree.lost(found[1])]
    return tuple([{"at": f"{document}:{line}", "target": target} for line, target in dict.fromkeys(kind)]
                 for kind in (dead, gone))


def template_placeholders():
    """Each `<...>` outside the comments of the entry page's template, read from the installed plugin."""
    with open(TEMPLATE, encoding="utf-8") as fh:
        return PLACEHOLDER.findall(COMMENT.sub("", fh.read()))


def unfilled_places(text, asked):
    """A finding for each of `asked`, the template's placeholders, that a line of the entry page's `text` still holds
    outside an HTML comment."""
    lines = COMMENT.sub(lambda comment: blank(comment.group()), text).split("\n")
    return [{"at": f"{ENTRY}:{number}", "target": placeholder}
            for number, line in enumerate(lines, 1) for placeholder in asked if placeholder in line]


# --------------------------------------------------------------- reading git
def decode(raw):
    return raw.decode("utf-8", "replace")


def read_commits(repo, sha):
    """Every commit of the history of `sha`, children before their parents, from one git call, whose options keep
    the user's git configuration out of its output."""
    raw = git(repo, "-c", "log.showRoot=true", "log", "-z", "--topo-order", "--name-only", "-c", "--no-renames",
              "--no-relative", "--no-show-signature", "--no-color", "--encoding=UTF-8",
              "--format=%x01%H%x00%P%x00%B%x00", sha, "--")
    fields, commits, at = decode(raw).split("\0"), [], 0
    while at < len(fields):
        field = fields[at].lstrip("\n")
        if re.fullmatch(r"\x01[0-9a-f]{40,64}", field):
            commits.append(Commit(field[1:], fields[at + 1].split(), fields[at + 2], []))
            at += 2
        elif field:
            commits[-1].paths.append(field)
        at += 1
    return commits


def read_entries(repo, sha):
    """{path: (mode, object)} of every file, symlink and submodule in the tree of `sha`."""
    entries = {}
    for row in filter(None, decode(git(repo, "ls-tree", "-r", "-z", "--full-tree", sha)).split("\0")):
        facts, path = row.split("\t", 1)
        mode, _, oid = facts.split()
        entries[path] = (mode, oid)
    return entries


def read_blobs(repo, oids):
    """The text of each of `oids`, in order, from one git call."""
    raw = git(repo, "cat-file", "--batch", input="".join(f"{oid}\n" for oid in oids).encode())
    texts, at = [], 0
    for oid in oids:
        end = raw.index(b"\n", at)
        header = raw[at:end].split()
        if len(header) != 3:
            raise ValueError(f"object {oid} is not there")
        size = int(header[2])
        texts.append(decode(raw[end + 1:end + 1 + size]))
        at = end + size + 2
    return texts


def resolve(repo, refs):
    """The commit of the first of `refs` that exists."""
    for ref in refs:
        try:
            return decode(git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")).strip()
        except subprocess.CalledProcessError:
            continue
    raise Problem(f"no commit to read in {repo}")


def toplevel(path):
    """The top folder of the working tree that holds the folder `path`."""
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(path):
        raise Problem(f"not a directory: {path}")
    try:
        return os.fsdecode(git(path, "rev-parse", "--show-toplevel")).rstrip("\n")
    except subprocess.CalledProcessError:
        raise Problem(f"not a git repository: {path}") from None


def project_name(top):
    """The name of the main checkout's folder, for a linked worktree too."""
    common = common_dir(top)
    return common.parent.name if common.name == ".git" else os.path.basename(top)


def check(path, *, project=None, refs=("HEAD",)):
    """What `harness-golden check --json` prints of the project that holds the folder `path`, read at the first of
    `refs` that exists; `project` is its name (default: project_name). Problem when it cannot tell."""
    top = toplevel(path)
    try:
        sha = resolve(top, refs)
        env = pinned_env(top, sha)
        entries, commits = read_entries(top, sha), read_commits(top, sha)
        documents = sorted(name for name, (mode, _) in entries.items() if mode != SUBMODULE and is_document(name, env))
        texts = read_blobs(top, [entries[name][1] for name in documents])
        project = project or project_name(top)
        unfilled = (unfilled_places(texts[documents.index(ENTRY)], template_placeholders())
                    if ENTRY in documents else [])
    except (OSError, subprocess.SubprocessError, ValueError) as err:
        raise Problem(f"check failed in {top}: {err}") from None
    tree, dead, gone = Tree(entries, commits), [], []
    for name, text in zip(documents, texts):
        more_dead, more_gone = findings(name, text, tree)
        dead += more_dead
        gone += more_gone
    behind = commits_behind(commits, env) if documents else None
    missing, stale = ENTRY not in documents, behind is not None and behind >= STALE
    return {"project": project, "path": top, "sha": sha, "docs": documents, "missing": missing, "dead_links": dead,
            "gone_paths": gone, "commits_behind": behind, "stale": stale, "unfilled": unfilled,
            "ok": not (missing or stale or dead or gone or unfilled)}


def check_all(projects):
    """`check` of each registered project at its main branch, in order; one that cannot be read is {"project",
    "path", "skipped": the reason}."""
    done = []
    for project in projects:
        try:
            done.append(check(project.path, project=project.name, refs=MAIN_REFS))
        except Problem as err:
            done.append({"project": project.name, "path": project.path, "skipped": str(err)})
    return done
