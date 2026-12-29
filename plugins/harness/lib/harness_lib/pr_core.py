"""Core constants, git, repo, gh, tool, board, and findings helpers for harness-pr (#787)."""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import datetime as dt
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

from harness_lib.paths import adopt_old_state, canonical_path, path_key, repo_key, same_entry
from harness_lib import cli as _cli, gh as _gh, repo as _repo, text as _text
from harness_lib.cli import Parser, Problem, run_main
from harness_lib.timeline import remember as remember_milestone
from harness_lib.secret_patterns import COMPILED
from harness_lib.notify import notify
from harness_lib.routing import CODEX_REVIEWER
from harness_lib.gh import describe, gh_run, gh as lib_gh, gh_json as lib_gh_json


_PR_HOST: contextvars.ContextVar = contextvars.ContextVar("_PR_HOST", default=None)


def bind_host(fn, host_fn):
    """Wrap `fn` so calls through the thin `bin/harness-pr` shim resolve live host bindings."""
    def wrapped(*args, **kwargs):
        token = _PR_HOST.set(host_fn())
        try:
            return fn(*args, **kwargs)
        finally:
            _PR_HOST.reset(token)
    wrapped.__name__ = getattr(fn, "__name__", "wrapped")
    return wrapped


def _host_fn(name, fallback):
    host = _PR_HOST.get()
    if host is not None and name in host:
        return host[name]
    return fallback


def emit(*args, **kwargs):
    return _host_fn("emit", _cli.emit)(*args, **kwargs)


def table(*args, **kwargs):
    return _host_fn("table", _cli.table)(*args, **kwargs)


def warn(prog, message):
    host = _PR_HOST.get()
    if host is not None and "warn_pr" in host and prog == "harness-pr":
        return host["warn_pr"](message)
    return _cli.warn(prog, message)


def as_list(*args, **kwargs):
    return _host_fn("as_list", _text.as_list)(*args, **kwargs)


def first_line(*args, **kwargs):
    return _host_fn("first_line", _text.first_line)(*args, **kwargs)


def harness_home(*args, **kwargs):
    return _host_fn("harness_home", _text.harness_home)(*args, **kwargs)


def home(*args, **kwargs):
    return _host_fn("home", _text.home)(*args, **kwargs)


def last_line(*args, **kwargs):
    return _host_fn("last_line", _text.last_line)(*args, **kwargs)


def now_iso(*args, **kwargs):
    return _host_fn("now_iso", _text.now_iso)(*args, **kwargs)


def one_line(*args, **kwargs):
    return _host_fn("one_line", _text.one_line)(*args, **kwargs)


def parse_iso(*args, **kwargs):
    return _host_fn("parse_iso", _text.parse_iso)(*args, **kwargs)


def read_json(*args, **kwargs):
    return _host_fn("read_json", _text.read_json)(*args, **kwargs)


def read_text(*args, **kwargs):
    return _host_fn("read_text", _text.read_text)(*args, **kwargs)


def write_json(*args, **kwargs):
    return _host_fn("write_json", _text.write_json)(*args, **kwargs)


def write_text(*args, **kwargs):
    return _host_fn("write_text", _text.write_text)(*args, **kwargs)


def worktree_entries(*args, **kwargs):
    return _host_fn("worktree_entries", _repo.worktree_entries)(*args, **kwargs)


def here_dir():
    return Path(_host_fn("here", lambda: HERE)())


from harness_lib.issues import Issues, Rest
from harness_lib.repo import RepoError, repo_facts
from harness_lib.canary import SMOKE, run_canary
from harness_lib.dismissals import (apply as apply_dismissals, github_snapshots, read as read_dismissals,
                                    resolve as resolve_dismissals, review_comments as lib_review_comments,
                                    review_findings as lib_review_findings)
from harness_lib.autoland import (CONVERSATION, behind_main, check_entries as lib_check_entries,
                                  evaluate, fetch_origin, gate_settings, gather_facts, overall, review_counts)
from harness_lib.owner_comments import answer_rounds, fetch as fetch_owner_comments
from harness_lib.reviews import (add_rulings, add_ticket, dismissed as round_dismissed, finding_key, finding_pattern,
                                 latest_round, load_rounds, load_rulings, load_tickets, reviews_dir, save_round,
                                 text_sha256)
from harness_lib.drivers import FAMILIES, PREFER_INDEPENDENT, REVIEW_CHOICES, resolve_choice, resolve_driver
from harness_lib.independence import UNAVAILABLE as NO_INDEPENDENT, builder_families, gap as independence_gap
from harness_lib.roles import OUTPUT_LIMIT, load_role
from harness_lib.snapshot import CATALOG_LIMIT, digest, json_bytes, read_regular
from harness_lib.gpt import gpt_status, sol_check_off, SOL_CHECK_OFF, UNAVAILABLE
from harness_lib.settings import setting, settings_env

HERE = Path(__file__).resolve().parent.parent.parent / "bin"
TEMPLATES = Path(__file__).resolve().parent.parent.parent / "templates"
BOARD_WARNING = "harness-board: warning:"
TICKET_BRANCH = re.compile(r"^t/(\d+)-")
MARKER = "<!-- harness-review -->"
REVIEW_COUNT = re.compile(r"^Harness review \([^)]*\): (\d+) findings?\b")       # a review's summary line: the total only
LANDED = "Landed in"
RESOLUTION = "**Resolution**"
HIGH_RISK = "High risk: review the data and live-system paths before merging."
NO_RISK = "None noted."
SEVERITIES = ("high", "medium", "low")
SEVERITY_ALIASES = {"critical": "high", "blocker": "high", "major": "medium", "minor": "low", "nit": "low",
                    "info": "low"}
RUN_URL = re.compile(r"/actions/runs/(\d+)")
PR_URL = re.compile(r"https?://\S+/pull/(\d+)")
HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
HEADING = re.compile(r"^##\s+(.*?)\s*#*\s*$")
FENCE = re.compile(r"^\s{0,3}(```|~~~)")
RED_LINE = re.compile(r"^red run\b", re.I)
VERIFY_LABEL = re.compile(r"^(?:#{1,6}\s*)?verify:?\s*$", re.I)
RED_TAIL_LINES = 15
VERIFY_TAIL_LINES = 20
RUN_LOG_LINES = 60
DIRTY_SHOWN = 20             # files named in a dirty-tree refusal
POLL_SECONDS = 20.0          # checks --wait
NO_CHECKS_POLLS = 6          # 120 s at 20 s: no checks registered by then means none will be
MERGEABLE_RETRIES = 2
MERGEABLE_SLEEP = 3.0        # seconds, at most the poll interval
GH_TIMEOUT = 60
PUSH_TIMEOUT = 180
TOOL_TIMEOUT = 180
DEFAULT_CHECKED = "the diff against the ticket's definition of done"
DEFAULT_MODEL = "opus"       # findings' reviewer without --model
VENDORS = {"claude": "anthropic", "codex": "openai", "gemini": "google"}   # a primary reviewer family's provider
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
ABSENT_AT_HEAD = "not present at the pinned commit"   # snapshot.discover's reason for a path its head lacks
LAND_FIELDS = ("isDraft,mergeable,headRefName,headRefOid,closingIssuesReferences,statusCheckRollup,title,url,state,"
               "labels")
TICKET_FIELDS = "state,labels,comments"   # what land reads of each ticket the PR closes
MANUAL_LAND = "manual-land"               # the owner lands it, with /harness:land (#451)
OWNER_LANDS = 9                           # land --loop's exit on a manual-land PR
RULING_LINE = re.compile(r"^[ \t]*(?:- )?(Ruling:.*\S)[ \t]*$", re.M)
OUTSIDE_NOTE = "(outside the files this ticket changed)"
TITLE_SENTENCE = 60          # an out-of-scope ticket's title: at most this much of the finding's first sentence
AWAIT_FIELDS = "number,title,isDraft,createdAt,url,headRefName,closingIssuesReferences,statusCheckRollup"
SHA_TEXT = re.compile(r"[0-9a-fA-F]{7,40}")
INCIDENT = "incident"
PARKED = "**Parked**"                    # the first line of the comment `harness-board park` posts
DEFAULT_REASON = "no reason given"
EVIDENCE_TAIL_LINES = 40
SMOKE_TIMEOUT = 300.0        # seconds it may take (HARNESS_SMOKE_TIMEOUT)
CATCH_UP_ROUNDS = 3          # land --catch-up: merges of main at most
CATCH_UP_TIMEOUT = 420.0     # land --catch-up: seconds for all its check waits, one call under the Bash tool's 600 s
LEARN_DAYS = 7               # learn: the window without --since or a recorded run
BRIEF_LIMIT = 64000          # characters of brief harness-gpt reads (its run refuses more)
GPT_POLICY = 2               # the gpt receipt's policy: a receipt recorded under another is checked again (#519;
                             # 2: Sol's findings are unrated candidates for Opus's triage, #534)
OMIT_PRIVATE = "HARNESS_GPT_OMIT_PRIVATE"    # 1 or true: no ticket Context section and no owner answers for Sol



def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def tail(text, n):
    """The last n lines, trailing spaces and the blank lines around them dropped."""
    lines = [line.rstrip() for line in (text or "").splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    lines = lines[-n:]
    while lines and not lines[0]:
        lines.pop(0)
    return "\n".join(lines)


def fence_safe(text):
    """Text that cannot close the ``` fence it is shown in."""
    return text.replace("```", "'''")


def short_home(path):
    """~/... for a path under HOME, for messages."""
    root = home()
    return "~" + path[len(root):] if path.startswith(root + os.sep) else path


def poll_interval():
    raw = os.environ.get("HARNESS_POLL_SECONDS", "").strip()
    try:
        value = float(raw) if raw else POLL_SECONDS
    except ValueError:
        return POLL_SECONDS
    return value if value >= 0 else POLL_SECONDS       # also catches nan


def git(path, *args, timeout=60, env=None):
    try:
        return subprocess.run(["git", "-C", str(path)] + list(args), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=timeout, env=env)
    except FileNotFoundError:
        raise Problem("git not found on PATH") from None
    except subprocess.TimeoutExpired:
        raise Problem(f"git {args[0]} timed out in {path}") from None


def git_ok(path, *args, timeout=60, git_fn=None):
    done = (git_fn or git)(path, *args, timeout=timeout)
    if done.returncode != 0:
        raise Problem(f"git {' '.join(args[:2])} failed in {path}: "
                      f"{last_line(done.stderr) or f'exit {done.returncode}'}")
    return done.stdout


def current_branch(path):
    return git(path, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip() or None


def dirty_files(path):
    """Paths git status lists (modified, staged or untracked) in the working tree at `path`."""
    out = git_ok(path, "status", "--porcelain=v1", "--untracked-files=all")
    return [line[3:] for line in out.splitlines() if len(line) > 3]


def listing(paths):
    shown = ", ".join(paths[:DIRTY_SHOWN])
    return shown + (f" and {len(paths) - DIRTY_SHOWN} more" if len(paths) > DIRTY_SHOWN else "")


def nul_fields(text):
    return [field for field in text.split("\0") if field]


def tree_entries(path, rev, paths):
    """{path: (mode, oid)} for `paths` in the commit `rev`; a path the commit lacks is absent."""
    out = git_ok(path, "--literal-pathspecs", "ls-tree", "-r", "-z", "--full-tree", rev, "--", *paths)
    entries = {}
    for field in nul_fields(out):
        meta, _, name = field.partition("\t")
        mode, _, oid = meta.split(" ")
        entries[name] = (mode, oid)
    return entries


def fast_forward_blockers(path, target):
    """Before `git pull --ff-only` moves the checkout at `path` to `target`: (identical, blocking). `identical`
    are the dirty paths the fast-forward changes whose working-tree bytes equal `target`'s and whose index holds
    HEAD's or `target`'s version (an untracked path: absent from both index and HEAD); `blocking` the
    paths git would refuse to overwrite that are not identical: a tracked path whose index matches neither the
    landed version nor (with working-tree edits) HEAD, an untracked file in the way. A path whose index already
    holds the landed version is git's to keep, so it blocks nothing."""
    changed = set(nul_fields(git_ok(path, "diff", "--name-only", "-z", "--no-renames", "HEAD", target)))
    tracked, untracked = set(), set()
    fields = nul_fields(git_ok(path, "status", "--porcelain=v1", "-z", "--untracked-files=all"))
    while fields:
        field = fields.pop(0)
        code, name = field[:2], field[3:]
        (untracked if code == "??" else tracked).add(name)
        if code[0] in "RC" and fields:          # a staged rename or copy: its origin follows
            tracked.add(fields.pop(0))
    relevant = sorted((tracked | untracked) & changed)
    if not relevant:
        return [], []
    head, landed = tree_entries(path, "HEAD", relevant), tree_entries(path, target, relevant)
    index = {}
    for field in nul_fields(git_ok(path, "--literal-pathspecs", "ls-files", "-s", "-z", "--", *relevant)):
        meta, _, name = field.partition("\t")
        mode, oid, stage = meta.split(" ")
        index[name] = (mode, oid) if stage == "0" and name not in index else ("unmerged", "")
    files = [name for name in relevant
             if os.path.isfile(os.path.join(path, name)) and not os.path.islink(os.path.join(path, name))]
    hashed = dict(zip(files, git_ok(path, "hash-object", "--no-filters", "--", *files).split())) if files else {}
    identical, blocking = [], []
    for name in relevant:
        if (name in landed and landed[name][0].startswith("100") and hashed.get(name) == landed[name][1]
                and index.get(name) in (head.get(name), landed[name])):    # never drop a staged third version
            identical.append(name)
        elif name in untracked:
            blocking.append(name)
        elif index.get(name) == landed.get(name):
            continue                            # git keeps the index and the working tree's edit
        elif index.get(name) != head.get(name) or os.path.lexists(os.path.join(path, name)):
            blocking.append(name)
    return identical, blocking


class Repo:
    """The repository: its toplevel (`root`, maybe a linked worktree), its main working tree, the state key
    shared by both, and (on demand) OWNER/REPO."""

    def __init__(self, path):
        try:
            self.root, self.common_dir, self.main, self.key = repo_facts(path, git, first_line)
        except RepoError as exc:
            raise Problem(str(exc)) from None
        self.name = os.path.basename(self.main)
        self._slug = None

    def slug(self):
        """OWNER/REPO, from gh repo view (once)."""
        if self._slug is None:
            data = gh_json(["repo", "view", "--json", "nameWithOwner"], self.main)
            slug = data.get("nameWithOwner") if isinstance(data, dict) else None
            if not isinstance(slug, str) or "/" not in slug:
                raise Problem("gh repo view did not name the repository (nameWithOwner missing)")
            self._slug = slug
        return self._slug

    def state(self, *parts):
        return harness_home("repos", self.key, *parts)


def open_repo(path=None):
    """--worktree when given; else the cwd's repository; else CLAUDE_PROJECT_DIR's."""
    if path:
        return Repo(path)
    try:
        return Repo(os.getcwd())
    except (Problem, OSError):
        project = os.environ.get("CLAUDE_PROJECT_DIR")
        if project:
            return Repo(project)
        raise Problem("not in a git repository (run it from the project or its ticket worktree)") from None


def gh(args, cwd, stdin=None, timeout=GH_TIMEOUT):
    """gh's stdout (through this module's gh_run), or Problem naming the call and gh's first stderr line."""
    return _gh.gh(args, cwd, stdin, timeout, pick=_text.first_line, run=_gh.gh_run)


def gh_json(args, cwd):
    """gh's output decoded as JSON (through this module's gh); Problem when it is not JSON."""
    return _gh.gh_json(args, cwd, pick=_text.first_line, via=gh)


def issues(cwd):
    """A ticket's issue read and label edit through REST in `cwd` (harness_lib.issues, #447), worded as the gh issue
    command each replaces."""
    return Issues(Rest(cwd, pick=first_line, timeout=GH_TIMEOUT))


def sibling(name):
    """A sibling bin tool: on PATH, else next to this script."""
    found = shutil.which(name)
    if found:
        return found
    base = here_dir()
    here = base / name
    if here.is_file() and os.access(here, os.X_OK):
        return str(here)
    raise Problem(f"{name} not found on PATH or in {base}")


def tool(name, args, cwd, check=True, stdin=None, timeout=TOOL_TIMEOUT):
    """A sibling tool's CompletedProcess; `stdin` is the text it reads, else it gets none."""
    import harness_lib.cli as _cli
    cmd = [sibling(name)] + [str(a) for a in args]
    done = _cli._INPROC_SUBPROCESS(cmd, cwd, stdin, os.environ) if _cli._INPROC_SUBPROCESS is not None else None
    if done is None:
        feed = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
        try:
            done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout, **feed)
        except OSError as err:
            raise Problem(f"cannot run {name}: {err.strerror or err}") from None
        except subprocess.TimeoutExpired:
            raise Problem(f"{name} {args[0]} timed out after {timeout} s") from None
    if check and done.returncode != 0:
        why = one_line(done.stderr) or one_line(done.stdout) or f"exit {done.returncode}"
        raise Problem(f"{name} {' '.join(args[:2])} failed: {why}")
    return done


def board_run(repo, args, check=True, stdin=None):
    """harness-board on this repository; its CompletedProcess. Its `harness-board: warning:` stderr lines go to our
    stderr, in order; its other stderr stays hidden."""
    done = tool("harness-board", list(args) + ["--repo", repo.main], repo.main, check=check, stdin=stdin)
    for line in (done.stderr or "").splitlines():
        if line.startswith(BOARD_WARNING):
            sys.stderr.write(line + "\n")
    sys.stderr.flush()
    return done


def board(repo, *args):
    """harness-board on this repository; its stdout (see board_run)."""
    return board_run(repo, args).stdout


def pr_view(repo, number, fields, cwd=None):
    data = gh_json(["pr", "view", str(number), "--json", fields], cwd or repo.root)
    if not isinstance(data, dict):
        raise Problem(f"gh pr view {number} printed no pull request")
    return data


def closing_numbers(view):
    out = []
    for ref in as_list(view.get("closingIssuesReferences")):
        n = ref.get("number")
        if isinstance(n, int) and n not in out:
            out.append(n)
    return out


def manual_land(view, tickets, cwd):
    """Whether `manual-land` (#451) is on the PR (its view's labels) or on one of `tickets`, each one's labels read
    through REST (issues(), #447) until one has it. A failed read raises Problem naming the ticket."""
    def labelled(labels):
        return any(label.get("name") == MANUAL_LAND for label in as_list(labels))

    if labelled(view.get("labels")):
        return True
    for n in tickets:
        try:
            issue = issues(cwd).view(n, "labels")
        except Problem as err:
            raise Problem(f"ticket #{n}: {err}") from None
        if isinstance(issue, dict) and labelled(issue.get("labels")):
            return True
    return False


def normal_severity(value):
    sev = str(value or "").strip().lower()
    sev = SEVERITY_ALIASES.get(sev, sev)
    return sev if sev in SEVERITIES else "low"


def load_findings(path, *, require_array=False, text=None):
    """The reviewer's findings: a JSON list (or {"findings": [...]}, or one object per line), normalized to
    {"path", "line", "severity", "body"}, and "pattern" when it has one (finding_pattern). `text`, when given, is the
    file's content already read and checked."""
    text = read_text(path, "findings file") if text is None else text
    try:
        data = json.loads(text)
    except ValueError:
        data = None
        # A role must actually deliver an array before its verdict. An incidental
        # "[]" inside an error message is not a completed review.
        prefix, bracket, rest = text.partition("[")
        fence = prefix.strip().lower().removeprefix("findings:").strip()
        if bracket and (not require_array or fence in ("", "```", "```json")):
            try:
                data, _ = json.JSONDecoder().raw_decode(bracket + rest)
            except ValueError:
                data = None
        if data is None and not require_array:
            data = []
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    data.append(json.loads(line))
                except ValueError:
                    raise Problem(f"{path}: not JSON (a list of findings, or one finding per line)") from None
    if isinstance(data, dict):
        if require_array:
            data = data.get("findings")
        else:
            data = data.get("findings") if isinstance(data.get("findings"), list) else [data]
    if not isinstance(data, list):
        raise Problem(f"{path}: expected a JSON list of findings")
    findings = []
    for i, item in enumerate(data, 1):
        if not isinstance(item, dict):
            raise Problem(f"{path}: finding {i} is not an object")
        if require_array:
            rel = item.get("path")
            if (not isinstance(rel, str) or not Path(rel.strip()).parts or os.path.isabs(rel.strip())
                    or ".." in Path(rel.strip()).parts):
                raise Problem(f"{path}: finding {i} requires a repository-relative path")
            if (not isinstance(item.get("body"), str) or not item["body"].strip()
                    or str(item.get("severity", "")).strip().lower() not in (*SEVERITIES, *SEVERITY_ALIASES)):
                raise Problem(f"{path}: finding {i} is missing a review body or severity")
        line = item.get("line")
        try:
            line = int(line) if line is not None and not isinstance(line, bool) and str(line).strip() else None
        except (TypeError, ValueError):
            line = None
        path_text = str(item.get("path") or "").strip()
        pattern = finding_pattern(item)
        findings.append({"path": path_text[2:] if path_text.startswith("./") else path_text,
                         "line": line if line and line > 0 else None,
                         "severity": normal_severity(item.get("severity")),
                         "body": str(item.get("body") or "").strip(), **({"pattern": pattern} if pattern else {})})
    return findings


def role_findings(repo, args):
    """(primary, findings) of the completed reviewer run --review-run names, or Problem before anything is published.
    The run is this ticket's successful reviewer of --head: a bundle run of a supported family (#657, bundle_review),
    or the Codex checkout run of #566 (legacy, never independent evidence). `primary` records the family, its
    provider, the model the run observed (null when it reported none: a requested model is never the actual one),
    the requested model and effort, and `independent`: true only for a bundle run whose family is none of the
    executed builder families (builder_families). Any HARNESS_REVIEW_DRIVER (#652) requires that independence."""
    run_id = args.review_run
    record = load_role(repo.key, run_id)
    bundle = "receipt_sha256" in record
    driver = record.get("driver")
    if (record.get("id") != run_id or driver not in (FAMILIES if bundle else ("codex",))
            or record.get("role") != "reviewer" or type(record.get("ticket")) is not int
            or record["ticket"] != args.number or record.get("head") != args.head or record.get("outcome") != "ok"
            or type(record.get("exit")) is not int or record["exit"] != 0 or not record.get("ended_at")):
        raise Problem(f"{run_id} is not a successful reviewer run of a supported provider for this ticket and head")
    model, effort = record.get("model"), record.get("effort")
    output = Path(harness_home("runs", run_id, "output.txt"))
    if bundle:
        if not isinstance(model, str) or not model.strip() or not (effort is None or isinstance(effort, str)):
            raise Problem(f"{run_id} lacks its requested model or effort")
        text = bundle_review(repo, args.number, record)
    else:
        if model not in (CODEX_REVIEWER, "gpt-6-astra") or not isinstance(effort, str) or not effort.strip():
            raise Problem(f"{run_id} lacks the Astra primary review model or effort")
        if record.get("output") != str(output) or output.is_symlink() or not output.is_file():
            raise Problem(f"{run_id} has no recorded review output")
        text = None
    findings = load_findings(output, require_array=True, text=text)
    builders = builder_families(repo.key, args.number)
    independent = bool(bundle and builders and driver not in builders)
    review_choice, review_source, _ = resolve_choice(repo.main, "HARNESS_REVIEW_DRIVER", REVIEW_CHOICES)
    if review_source != "default" and review_choice != PREFER_INDEPENDENT and not independent:
        why = ("a checkout run without an output digest is never independent evidence" if not bundle
               else "no attempt names the provider that built this branch" if not builders
               else f"{driver} also built this branch")
        raise Problem(f"HARNESS_REVIEW_DRIVER requires a review independent of the builder's family: {why}; "
                      f"{run_id} is not published")
    observed = record.get("observed_model")
    primary = {"run": run_id, "driver": driver, "family": driver, "provider": VENDORS[driver],
               "model": observed.strip() if isinstance(observed, str) and observed.strip() else None,
               "requested_model": model, "effort": effort, "independent": independent}
    if bundle:
        primary.update(output_sha256=record["output_sha256"], receipt_sha256=record["receipt_sha256"])
    return primary, findings


def bundle_review(repo, number, record):
    """The review text of a bundle reviewer run (#657), once its evidence holds: the receipt recomputes from the
    record's head, brief, evidence and manifest digests; its base is the round's review base (the previous round's
    head, else the merge-base; or the merge-base for a full review); runs/<ID>/manifest.json hashes to manifest_sha256
    and names this head; runs/<ID>/output.txt is the recorded output and hashes to output_sha256; and the manifest's
    files hold every path `git diff <base> <head>` changes (a path the head deletes may instead be one the manifest
    lists missing as absent at the head). Problem otherwise: a stale, substituted or incomplete review."""
    run_id, head, base = record["id"], record["head"], record.get("base")
    digests = ("brief_sha256", "evidence_sha256", "manifest_sha256", "receipt_sha256", "output_sha256")
    if record.get("stage") not in ("review", "fix") or not all(
            isinstance(record.get(name), str) and SHA256_HEX.fullmatch(record[name]) for name in digests):
        raise Problem(f"{run_id} is not a completed bundle review: its stage or evidence digests are missing")
    binding = {"head": head, **{name: record[name] for name in digests[:3]}}
    if digest(json_bytes(binding)) != record["receipt_sha256"]:
        raise Problem(f"{run_id}'s receipt does not bind its head, brief, evidence and manifest")
    fork = merge_base(repo.root)
    rounds = load_rounds(repo.key, number)
    earlier = rounds[:-1] if rounds and rounds[-1].get("head") == head else rounds
    bases = {earlier[-1].get("head") if earlier else fork} | ({fork} if record["stage"] == "review" else set())
    if not isinstance(base, str) or base not in bases:
        raise Problem(f"{run_id} reviewed the changes since {str(base)[:7] or 'no base'}, not since this round's "
                      f"review base; review this head again")
    folder = Path(harness_home("runs", run_id))
    recorded = Path(str(record.get("output") or ""))
    if recorded.name != "output.txt" or os.path.realpath(recorded.parent) != os.path.realpath(folder):
        raise Problem(f"{run_id} records review output outside its own run folder")
    try:
        manifest_bytes = read_regular(folder / "manifest.json", CATALOG_LIMIT)
        output = read_regular(folder / "output.txt", OUTPUT_LIMIT)
    except (OSError, ValueError):
        raise Problem(f"{run_id} has no recorded review output and manifest") from None
    if digest(manifest_bytes) != record["manifest_sha256"]:
        raise Problem(f"{run_id}'s manifest copy is not the manifest its receipt binds")
    if digest(output) != record["output_sha256"]:
        raise Problem(f"{run_id}'s review output is not the output the run recorded")
    try:
        manifest = json.loads(manifest_bytes)
        seen = {row["path"] for row in manifest["files"]}
        absent = {row["source"] for row in manifest["missing"]
                  if row.get("kind") == "path" and row.get("reason") == ABSENT_AT_HEAD}
        text = output.decode("utf-8")
        if manifest["head"] != head:
            raise ValueError()
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Problem(f"{run_id}'s manifest copy or output is unreadable or of another head") from None
    status = nul_fields(git_ok(repo.root, "diff", "--name-status", "--no-renames", "-z", base, head))
    changed = list(zip(status[::2], status[1::2]))
    uncovered = [path for kind, path in changed if path not in seen and not (kind == "D" and path in absent)]
    if uncovered:
        raise Problem(f"{run_id}'s bundle lacks {plural(len(uncovered), 'changed path')} ("
                      f"{', '.join(uncovered[:5])}{', ...' if len(uncovered) > 5 else ''}); an incomplete review "
                      "authorizes nothing")
    return text


def severity_counts(findings):
    counts = {s: 0 for s in SEVERITIES}
    for f in findings:
        counts[f["severity"]] += 1
    return counts


def where(f):
    if f["path"] and f["line"]:
        return f"`{f['path']}:{f['line']}`"
    return f"`{f['path']}`" if f["path"] else "(no path)"


def indented(body):
    return "\n  ".join(body.splitlines()) if body else ""


def merge_base(path):
    """The merge-base of HEAD and origin/main, else of HEAD and main, in the worktree at `path`."""
    for target in ("origin/main", "main"):
        done = git(path, "merge-base", "HEAD", target)
        if done.returncode == 0 and done.stdout.strip():
            return done.stdout.strip()
    raise Problem(f"no merge-base of HEAD and origin/main or main in {path}")


def ticket_parent(repo, number):
    """The ticket's epic: `parent` in the ticket cache, else GitHub's sub-issue parent (404: none)."""
    data = read_json(repo.state("tickets", f"{number}.json"))
    parent = data.get("parent") if isinstance(data, dict) else None
    n = parent.get("number") if isinstance(parent, dict) else None
    if isinstance(n, int) and n > 0:
        return n
    call = ["api", f"repos/{repo.slug()}/issues/{number}/parent"]
    done = _gh.gh_run(call, repo.main)
    if done.returncode != 0:
        if re.search(r"\b404\b|Not Found", (done.stderr or "") + (done.stdout or "")):
            return None
        raise Problem(f"{describe(call)} failed: {first_line(done.stderr) or f'exit {done.returncode}'}")
    try:
        found = json.loads(done.stdout or "null")
    except ValueError:
        raise Problem(f"{describe(call)} printed something other than JSON") from None
    n = found.get("number") if isinstance(found, dict) else None
    return n if isinstance(n, int) and n > 0 else None


def second_level_heading(text):
    """The text of the first `## ` heading outside a code fence in `text`, else None."""
    fenced = False
    for line in (text or "").splitlines():
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced:
            m = HEADING.match(line)
            if m:
                return m.group(1).strip()
    return None


def without_section(body, name):
    """`body` minus the `## <name>` section (heading to the next `## ` heading, fences respected)."""
    kept, skipping, fenced = [], False, False
    for line in (body or "").splitlines():
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced:
            m = HEADING.match(line)
            if m:
                skipping = m.group(1).strip().rstrip(":").strip().lower() == name
        if not skipping:
            kept.append(line)
    return "\n".join(kept)


def body_sections(body):
    """{lower-cased `## ` heading: its text, surrounding blank lines dropped}; headings in code fences do not
    count."""
    sections, current, fenced = {}, None, False
    for line in (body or "").splitlines():
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced:
            m = HEADING.match(line)
            if m:
                current = m.group(1).strip().rstrip(":").strip().lower()
                sections.setdefault(current, [])
                continue
        if current is not None:
            sections[current].append(line.rstrip())
    return {k: "\n".join(v).strip("\n") for k, v in sections.items()}


def evidence(body):
    """(the red-run line, the verify result) from a PR body: the `Red run ...` line without its colon, and the
    last non-empty line of the fence that follows a `Verify:` label or a `## Verify` heading (blank lines may
    come between). None for what the body lacks."""
    red = verify = block = None
    fenced = label = False
    for line in (body or "").splitlines():
        text = line.strip()
        if FENCE.match(line):
            if block is not None:                  # the verify fence closes
                verify, block = last_line("\n".join(block)) or None, None
            elif label and not fenced:             # the verify fence opens
                block = []
            fenced, label = not fenced, False
        elif block is not None:
            block.append(line)
        elif not fenced and text:
            if red is None and RED_LINE.match(text):
                red = text.rstrip(":").strip()
            label = verify is None and bool(VERIFY_LABEL.match(text))
    return red, verify
