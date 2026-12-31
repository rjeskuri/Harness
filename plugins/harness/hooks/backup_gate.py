#!/usr/bin/env python3
"""PreToolUse hook (matcher: Bash): back up, then allow, rm and git's destructive forms in the project.

A command whose parts run rm, unlink or rmdir (branch_guard.py's walker: each part in the
directory it runs in) gets what they remove snapshotted with harness_lib/backups.py's create,
then allow, so a removal that can be undone runs without a prompt. What cannot be backed up
gets ask (over the size cap) or no decision at all, which leaves it to Claude Code's own rules.

Git (#328), in the repository git runs in (branch_guard's git_split after the walker's cd): reset
--hard or --merge keeps HEAD as `head` and git stash create's commit (tracked and staged
changes; none on a clean tree) as `changes`; checkout of paths, checkout -f, switch -f or
--discard-changes, restore of the worktree and git rm (not --cached) keep `changes`; branch -D,
-d or --delete keeps each branch's tip as `branch/<name>`; stash drop [stash@{n} | n] and stash
clear keep each dropped entry as `stash/<n>` (its index before the command). Each is the ref
refs/harness-backup/<id>/<what>[/<name>], in the same snapshot as the copies. clean (not -n, -i
or -ff) copies what `git clean -n` lists with its options and pathspecs, a glob word read both
as written and as expanded, through the file rules below. Nothing for the whole command: a
repository other than the main checkout or its worktrees, a word with $, a backtick, a brace
expansion or a leading ~, --git-dir, --work-tree, -c core.*, a GIT_ assignment, a branch main or
master or one that is not a plain existing branch (@{-1}, a missing one), another stash spelling,
a reset after a branch switch in the same worktree, a reset, forced switch or path form whose
target (the commit or tree-ish named; HEAD for a reset or forced switch naming none) would
overwrite an untracked or ignored path (at, under or over a path it tracks), a clean after a
move to another tree or a form that rewrites a tracked .gitignore in the same worktree, or after
an rm of a .gitignore, or a failed git call. status, log, diff, show, rev-parse, stash list and a
branch listing are harmless.

No decision and no snapshot: plan mode; HARNESS_BACKUP=off (the environment first, then `env`
in the main checkout's .claude/settings.json and settings.local.json); a command branch_guard
refuses (its own decision, bash_refusal; unlink and rmdir count as rm of the same word from the
same directory); an unknown target: a word with $, a backtick, a brace expansion, **, ^, #, an
inner ~, a leading =, a bracket form fnmatch reads otherwise ([^, [[:), a word running on into
a parenthesis, xargs, an unknown directory (below), a glob matching nothing; a target outside
the session's project (the main checkout of CLAUDE_PROJECT_DIR, else of the event's cwd, and its
worktrees: the working tree git names from the target's folder must be one of them); /, $HOME
or a folder holding it, the main checkout, a worktree, any repository root or a folder holding a
project root, a .git directory or anything in one, and anything under .claude/, .githooks/ or
.github/ relative to its own working tree.

The directory is the walker's after a cd or pushd only when that cd surely runs, in this shell,
before what follows, and lands where the walker says: first in the command or its subshell, or
right after ;, & or a newline (an arithmetic command or a part that only redirects input is a
command too, so a cd after its && or || may not run), followed by ;, &&, a newline or the end of
its subshell, outside if, loops, case and { }; the command word cd or pushd itself, not a path
(the executable runs in a child process), behind no keyword, assignment or wrapper but builtin
(zsh's command runs the executable as well); cd's options at most -L and -P, pushd's none; one
operand, a word with nothing the shell expands but a leading ~ or ~/; CDPATH unset or not
consulted; an existing folder it may enter, its logical and physical paths the same, that no
removal in the command removes (nor a folder above it). Otherwise, and after popd, the
directory is unknown until the subshell or child shell holding the cd ends. Also unknown: a
removal inside a loop, one whose directory is not an existing folder, and every removal when
the command holds both a command or process substitution (the walker runs those last) and a
cd, pushd or popd.

Each existing target, by its path relative to its own working tree: secret-shaped (.env,
.env.*, *.pem, *.key, credentials/ and under) or sensitive (a HARNESS_SENSITIVE_PATHS match, or
a folder holding one) is copied; else a path with a component named node_modules, .venv, venv,
dist, build, __pycache__, .pytest_cache, .mypy_cache, .ruff_cache or .tox is rebuildable, with
only the secret-shaped paths inside it copied; everything else is copied. Inside a copied
folder each folder with such a name is judged on its own: holding a sensitive match, it is
copied (its own named folders judged in turn); holding secret-shaped paths, only they are kept;
otherwise it is left out of the copy and of the size. A folder target (not itself secret-shaped
or sensitive) holding only what is left out is build output itself: nothing to copy.

The size (the regular files' st_size the copy keeps, links not followed) over
HARNESS_BACKUP_CAP_MB (default 200, MB being 10^6 bytes; the environment, then the settings as
for HARNESS_BACKUP) gets ask and no snapshot. Otherwise one snapshot of what is copied, then
allow when every other part is harmless (cd, pushd, popd, pwd, true, :, ls, echo, printf, test,
[, the read-only git parts or a bare shell keyword, and no part redirects but to /dev/null or a
descriptor; a push never is), the reason
naming the snapshot id, also as additionalContext since an allow's reason never reaches the
model; with any other part the snapshot stays and there is no decision. Nothing to copy
(rebuildable or missing): allow on the same rule, no snapshot.

One deadline, 25 s from the start (hooks.json gives 30): out of time, a partial snapshot is
removed and there is no decision. Fails open: an error of its own (the lib missing, a store
that cannot be written) is one stderr line, exit 0, no decision.
Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import fnmatch
import itertools
import math
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import time
import unicodedata

_LIB = os.path.normpath(os.path.join(os.path.dirname(os.path.realpath(__file__)), os.pardir, "lib"))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)
try:
    from harness_lib import backups
    from harness_lib.backups import secret
    from harness_lib.hookio import emit, hook_cwd, read_input, run_fail_open
    from harness_lib.paths import canonical_path
    from harness_lib.repo import main_checkout, worktree_entries
    from harness_lib.settings import claude_project_dir, glob_match, setting, settings_env
    from harness_lib.shellwalk import KEYWORDS, WRAPPER_OPTIONS, WRAPPERS, option_at
except Exception as exc:  # fail open, like the __main__ wrapper below: one line, exit 0
    sys.stderr.write(f"backup_gate.py: cannot load harness_lib from {_LIB}: {' '.join(str(exc).split())}\n")
    sys.exit(0)

BUDGET = 25.0  # seconds from the start; hooks.json gives the hook 30
DEADLINE = time.monotonic() + BUDGET
GIT_TIMEOUT = 5
DEFAULT_CAP_MB = 200
MB = 1_000_000
REMOVERS = {"rm", "unlink", "rmdir"}
HARMLESS = {"cd", "pushd", "popd", "pwd", "true", ":", "ls", "echo", "printf", "test", "["}
REBUILDABLE = frozenset(
    "node_modules .venv venv dist build __pycache__ .pytest_cache .mypy_cache .ruff_cache .tox".split()
)
GUARDED = {".claude", ".githooks", ".github"}
OPENERS = {"if", "while", "until", "for", "select", "case", "{"}
CLOSERS = {"fi", "done", "esac", "}"}
LOOPS = {"while", "until", "for", "select"}
RESERVED = KEYWORDS | OPENERS | CLOSERS
RM_WORD = re.compile(r"\b(?:rm|unlink|rmdir|git)\b")
READERS = {"status", "log", "diff", "show", "rev-parse"}
LISTING = re.compile(r"-[arvl]+\Z|--(?:all|remotes|verbose|list|show-current|ignore-case|no-color|no-column)\Z"
                     r"|--(?:color|column|sort|format|abbrev)=")
GIT_UNREAD = re.compile(r"[$`]|\{[^{}]*(?:,|\.\.)[^{}]*\}|\A~")
GIT_ELSEWHERE = re.compile(r"(?:--git-dir|--work-tree|--namespace|--config-env|--bare)(?:=|\Z)")
STASH_ENTRY = re.compile(r"stash@\{(\d+)\}\Z|(\d+)\Z")
SWITCH_VALUE_OPTIONS = {"-c", "-C", "--create", "--force-create", "--orphan"}
GLOB = re.compile(r"[*?[]")
UNREAD = re.compile(r"[$`^#]|\*\*|\[\^|\[\[[:=.]|(?<=.)~(?=.)|\A=|\{[^{}]*(?:,|\.\.)[^{}]*\}")
SUBSTITUTION = re.compile(r"\$\(|`|[<>]\(")
QUIET = re.compile(r"/dev/(?:null|stdout|stderr|fd/\d+)\Z")


class OutOfTime(Exception):
    """The deadline passed: create removes its partial snapshot, and there is no decision."""


def out_of_time(_signum, _frame):
    raise OutOfTime(f"out of time after {BUDGET:g} s; no backup taken, no decision")


def branch_guard():
    """branch_guard.py from this directory: its walker and its own Bash decision."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import branch_guard as guard

    return guard


def git(cwd, *args, names=False):
    """git's stripped stdout (with `names`, the NUL-separated names it lists), or None when it fails or does not
    answer in time."""
    try:
        done = subprocess.run(["git", "-C", cwd, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="surrogateescape", timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return [name for name in done.stdout.split("\0") if name] if names else done.stdout.strip()


# ---------- the command ----------


def unsafe_wrapper(wrappers) -> bool:
    """Whether `wrappers` holds `env -S`/`--split-string` (which makes a command of its own) or `time -o`/`--output`
    (which writes a file)."""
    active, k = "", 0
    while k < len(wrappers):
        word, base = wrappers[k], os.path.basename(wrappers[k])
        if base in ("env", "time"):
            active, k = base, k + 1
        elif word.startswith("-") and active in ("env", "time"):
            option, _, k = option_at(wrappers, k, WRAPPER_OPTIONS[active])
            if active == "env" and option in ("-S", "--split-string") or active == "time" and option in ("-o", "--output"):
                return True
        else:
            if base in WRAPPERS:
                active = ""
            k += 1
    return False


def steps(guard, command, cwd, moves):
    """(part, name, args, its directory or None, run by xargs) for each simple command, in the walker's order. After
    a cd or pushd the walker's directory is kept only where `landing` gives it (each such folder goes into `moves`);
    otherwise, and after popd, it is unknown until the subshell or child shell holding the cd ends. A removal or a git
    part inside a loop is unknown too: a later pass may run it elsewhere. So is what runs behind `env -C`, `env -S`
    or `time -o`."""
    state = {"cwd": cwd, "repos": {}}
    opened = []  # the compound commands open around this part
    for part, name, args in guard.walk(state, command):
        for word in itertools.takewhile(lambda w: w in RESERVED, part.words):
            if word in OPENERS:
                opened.append(word)
            elif word in CLOSERS and opened:
                opened.pop()
        moved = guard.wrapped(part.words)[1]
        wrappers = part.words[: max(len(part.words) - len(args) - 1, 0)]
        unsafe = unsafe_wrapper(wrappers)
        here = None if moved or unsafe or name in REMOVERS | {"git"} and LOOPS.intersection(opened) else state["cwd"]
        yield part, name, args, here, any(os.path.basename(w) == "xargs" for w in wrappers)
        if moved or (unsafe or name == "env") and guard.shell_script(name, args, part) is not None:
            state["cwd"] = None  # for a child shell of this part; the walker then puts it back
        elif name in ("cd", "pushd", "popd"):
            folder = landing(part, name, args, here, opened, wrappers)
            if folder is None:
                state["cwd"] = None  # the walker's cd_target(None, ...) keeps it None
            else:
                moves.append(folder)


def landing(part, name, args, here, opened, wrappers):
    """The folder a cd or pushd surely leaves this shell in, the walker's own; None unless it runs whenever what
    follows it does (first in the command or its subshell, or right after ;, & or a newline, as the splitter's
    Part.lead has it, so an arithmetic command or a bare redirect before && or || counts; then ;, &&, a newline or
    the subshell's end; outside every if, loop, case and { }; the command word cd or pushd itself, not a path, behind
    no keyword, assignment or wrapper but builtin) and cannot fail or land elsewhere (cd's options at most -L and -P,
    pushd's none; one operand, a plain word, ~ or ~/... alone expanded; CDPATH unset or not used; an existing folder
    it may enter, as the logical and the physical path name it)."""
    first = part.lead in ("", ";", "&") or part.lead.endswith("(")
    surely = not opened and first and part.sep in ("", ";", "&&", ")")
    spelled = part.words[len(wrappers)]  # the command word as written: /usr/bin/cd runs in a child process
    if here is None or name == "popd" or not surely or spelled != name or any(w != "builtin" for w in wrappers):
        return None
    k = 0
    while k < len(args) and args[k].startswith("-") and args[k] != "-":
        k += 1
        if args[k - 1] == "--":
            break
        if name == "pushd" or args[k - 1] not in ("-L", "-P"):
            return None
    rest = args[k:] or (["~"] if name == "cd" else [])
    if len(rest) != 1:
        return None
    word = rest[0]
    if not word or word[0] in "+-" or UNREAD.search(word) or GLOB.search(word):
        return None  # +N and -N name the directory stack in zsh
    if word.startswith("~"):
        if word != "~" and not word.startswith("~/"):
            return None  # ~+, ~-, ~0, ~user and zsh's named directories
        word = os.path.expanduser(word)
    if os.environ.get("CDPATH") and not word.startswith("/") and word.split("/")[0] not in (".", ".."):
        return None
    path = os.path.normpath(os.path.join(here, word))
    if not (os.path.isdir(path) and os.access(path, os.X_OK)):
        return None
    return path if os.path.realpath(path) == os.path.realpath(os.path.join(here, word)) else None


def lineage(folder):
    """(st_dev, st_ino) of `folder` and of each folder above it, as spelled (a link on the way counted itself) and
    resolved: a removal of any of them makes a cd into `folder` fail."""
    found = set()
    for path in (folder, os.path.realpath(folder)):
        while True:
            try:
                st = os.lstat(path)
                found.add((st.st_dev, st.st_ino))
            except OSError:
                pass
            if os.path.dirname(path) == path:
                break
            path = os.path.dirname(path)
    return found


def operands(name, args):
    """The words `name args` removes: those after its options (from the first operand on, every word, as BSD's
    getopt reads them; one that names nothing is nothing to copy), and for rmdir -p each word's parents too."""
    words, parents = [], False
    for k, a in enumerate(args):
        if a == "--":
            words = args[k + 1 :]
            break
        if not a.startswith("-") or a == "-":
            words = args[k:]
            break
        parents = parents or a == "--parents" or (not a.startswith("--") and "p" in a[1:])
    if name == "rmdir" and parents:
        for word in list(words):
            bits = word.rstrip("/").split("/")
            words += [up for up in ("/".join(bits[:i]) for i in range(len(bits) - 1, 0, -1)) if up]
    return words


def expand(word, here):
    """The existing paths the glob `word` matches from `here`, hidden names included (a superset of what any
    shell's options make of it), each with the word's trailing / kept."""
    found = [os.sep] if word.startswith("/") else [here]
    for comp in word.split("/"):
        if comp in ("", "."):
            continue
        if not GLOB.search(comp):
            found = [os.path.join(folder, comp) for folder in found]
            continue
        matched = []
        for folder in found:
            try:
                names = sorted(os.listdir(folder))
            except OSError:
                continue
            matched += [os.path.join(folder, n) for n in names if fnmatch.fnmatchcase(n, comp)]
        found = matched
    tail = "/" if word.endswith("/") else ""
    return [path + tail for path in found if os.path.lexists(path)]


def named_paths(word, here):
    """The absolute paths an operand names from `here`; [] for an empty word, None when they cannot be known."""
    if not word:
        return []
    if UNREAD.search(word):
        return None
    if word.startswith("~"):
        word = os.path.expanduser(word)
    path = os.path.join(here, word)
    if not GLOB.search(word):
        return [path]
    found = expand(word, here)
    if os.path.lexists(path.rstrip("/") or os.sep) and path not in found:  # a quoted name spelled like a glob
        found.append(path)
    return found or None


def harmless(guard, part, name, args, form):
    """A part whose only effect is to move or to print: one of HARMLESS (or a removal, a git part with a form, or a
    bare keyword such as fi) redirecting to nothing but /dev/null or a descriptor, and behind no `env -S` or `time -o`."""
    if not all(QUIET.match(target) for target in part.targets):
        return False
    wrappers = part.words[: max(len(part.words) - len(args) - 1, 0)]
    if unsafe_wrapper(wrappers):
        return False
    if name:
        return name in HARMLESS or name in REMOVERS or form is not None
    return all(word in KEYWORDS for word in part.words)


# ---------- git ----------


def git_form(guard, args, here):
    """(form, where, sub, rest) of a git part, as branch_guard's git_split reads it: form "read" for a read-only part
    (status, log, diff, show, rev-parse, stash list, a branch listing; none writing --output), "reset", "paths",
    "branch", "drop", "clear" or "clean" for one whose loss can be kept, None for any other."""
    where, sub, rest = guard.git_split(args, here)
    action = guard.stash_action(rest) if sub == "stash" else None
    forced = "--force" in rest or guard.short_flag(rest, "f")
    deletes = sub == "branch" and ("--delete" in rest or guard.short_flag(rest, "d") or guard.short_flag(rest, "D"))
    listing = sub == "branch" and not deletes and all(LISTING.match(a) for a in rest if a.startswith("-")) and (
        not guard.plain_args(rest) or "--list" in rest or guard.short_flag(rest, "l"))
    form = None
    if sub in READERS or action == "list" or listing:
        form = None if any(a.startswith("--output") for a in rest) else "read"
    elif sub == "reset" and ("--hard" in rest or "--merge" in rest):
        form = "reset"
    elif (sub in ("checkout", "restore", "rm") and guard.git_paths(sub, rest, where) or sub == "checkout" and forced
          or sub == "switch" and (forced or "--discard-changes" in rest)):
        form = "paths"
    elif deletes and not ("--remotes" in rest or guard.short_flag(rest, "r")):
        form = "branch"
    elif action in ("drop", "clear"):
        form = action
    elif sub == "clean" and not guard.dry_run(rest) and "--interactive" not in rest and not guard.short_flag(rest, "i"):
        form = "clean"
    return form, where, sub, rest


def clean_args(rest):
    """git clean's options and pathspecs for its dry run: `rest` without -f, -i and -q (long forms too); None when -f
    is given twice, which removes nested repositories as well."""
    out, forces, k = [], 0, 0
    while k < len(rest):
        a, k = rest[k], k + 1
        if a == "--":
            out += rest[k - 1 :]
            break
        if a in ("--force", "--interactive", "--quiet"):
            forces += a == "--force"
        elif a in ("-e", "--exclude"):
            out += rest[k - 1 : k + 1]
            k += 1
        elif a.startswith("-") and not a.startswith("--") and len(a) > 1:
            letters, value = a[1:], ""
            if "e" in letters:  # -e's value is the rest of the word, or the next word
                letters, value = letters[: letters.index("e")], letters[letters.index("e") :]
            forces += letters.count("f")
            letters = "".join(c for c in letters if c not in "fiq")
            if letters or value:
                out.append("-" + letters + value)
            if value == "e":
                out += rest[k : k + 1]
                k += 1
        else:
            out.append(a)
    return None if forces > 1 else out


def clean_listing(rest, where, here):
    """The absolute paths `git clean <rest>` in `where` removes, as its dry run lists them with the same options and
    pathspecs, a word with a glob character read both as written and as the shell expands it from `here`; None when
    they cannot be known (a dry run that fails, a name git quotes)."""
    words = clean_args(rest)
    if words is None:
        return None
    expanded = []
    for w in words:
        found = expand(w, here) if GLOB.search(w) and not w.startswith("-") else []
        expanded += [m if os.path.isabs(w) else os.path.relpath(m, here) for m in found] or [w]
    listed = set()
    for variant in [words] + ([expanded] if expanded != words else []):
        try:
            done = subprocess.run(["git", "-C", where, "-c", "core.quotePath=false", "clean", "-n", *variant],
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                                  errors="surrogateescape", timeout=GIT_TIMEOUT, env=dict(os.environ, LC_ALL="C"))
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        for line in done.stdout.splitlines():
            name = line[len("Would remove ") :] if line.startswith("Would remove ") else None
            if name is not None and name.startswith('"'):
                return None  # a name git quotes: not read back here
            if name:
                listed.add(os.path.normpath(os.path.join(where, name)))
    return sorted(listed)


def restore_source(rest):
    """The tree-ish git restore takes the files from (-s, --source or a prefix of it down to --so, the last one
    given); with none, HEAD when it restores the index too (-S, --staged or a prefix of it down to --st, unless a
    later --no-staged), else None for the index."""
    found, staged, k = None, False, 0
    while k < len(rest) and rest[k] != "--":
        a, k = rest[k], k + 1
        option, eq, value = a.partition("=")
        if len(option) >= 4 and "--source".startswith(option):
            found = value if eq else rest[k] if k < len(rest) else None
            k += 0 if eq else 1
        elif len(a) >= 4 and "--staged".startswith(a) or len(a) >= 7 and "--no-staged".startswith(a):
            staged = not a.startswith("--no")
        elif a.startswith("-") and not a.startswith("--"):
            letters, s, value = a[1:].partition("s")  # -s takes the rest of the word, or the next word
            staged = staged or "S" in letters
            if s:
                found = value or (rest[k] if k < len(rest) else None)
                k += 0 if value else 1
    return found if found is not None or not staged else "HEAD"


def git_target(guard, sub, rest, where):
    """The commit or tree-ish a reset, a forced checkout or switch, or a checkout or restore of paths takes the
    worktree's files from, as written: HEAD for a reset, checkout -f or switch naming none and for restore --staged
    naming none; None for git rm and for the other path forms naming none, which take the index."""
    if sub == "restore":
        return restore_source(rest)
    if sub == "checkout" and "--" in rest:
        named = guard.plain_args(rest[: rest.index("--")], guard.CHECKOUT_VALUE_OPTIONS)
        return named[0] if named else None
    if sub == "checkout":
        named = guard.plain_args(rest, guard.CHECKOUT_VALUE_OPTIONS)
        if len(named) == 1 and guard.checkout_paths(rest, where):
            return None  # a lone existing path, from the index
        if len(named) > 1 and git(where, "rev-parse", "--verify", "-q", named[0] + "^{tree}") is None:
            return None  # no tree-ish first: git reads every word as a path, from the index
    elif sub in ("reset", "switch"):
        named = guard.plain_args(rest, SWITCH_VALUE_OPTIONS if sub == "switch" else ())
    else:
        return None
    return named[0] if named else "HEAD"


def fold(name):
    """`name` as a case-insensitive disk compares it (macOS's), Unicode form included: a name git lists in another
    case or form is the same entry there."""
    return unicodedata.normalize("NFC", name).casefold()


def in_the_way(top, name):
    """Whether something on disk stands where git writes the tracked path `name` of `top`: anything at `name`
    itself, or a file or link where it needs a folder."""
    path, bits = top, name.split("/")
    for k, bit in enumerate(bits):
        path = os.path.join(path, bit)
        if not os.path.lexists(path):
            return False
        if k == len(bits) - 1 or os.path.islink(path) or not os.path.isdir(path):
            return True
    return False


def overwrites(top, target):
    """Whether taking `top`'s files from the tree-ish `target` overwrites an untracked or ignored path, which git
    stash create never holds: one the target tracks, one under a path it tracks as a file (a folder's file where it
    has a file), or a file or link where it tracks a folder (a wholly untracked folder only when a path it writes
    there is already on disk). None when git cannot tell."""
    names = git(top, "ls-tree", "-r", "-z", "--name-only", "--full-tree", target, names=True)
    # without --exclude-standard, ignored paths count as others; a folder with nothing tracked comes as `dir/`
    others = git(top, "ls-files", "-z", "--others", "--directory", "--no-empty-directory", names=True)
    if names is None or others is None:
        return None
    folded = [(fold(name), name) for name in names]
    tracked, folders = {f for f, _name in folded}, set()
    for f in tracked:
        while "/" in f:
            f = f.rsplit("/", 1)[0]
            if f in folders:
                break
            folders.add(f)
    for other in others:
        path = fold(other.rstrip("/"))
        bits = path.split("/")
        if any("/".join(bits[:k]) in tracked for k in range(1, len(bits) + 1)):
            return True
        if path in folders and (not other.endswith("/") or any(
                in_the_way(top, name) for f, name in folded if f.startswith(path + "/"))):
            return True
    return False


def rewrites_ignore(guard, sub, rest, where, target):
    """Whether the reset or path form `sub rest`, run in `where`, writes or deletes a tracked .gitignore (root,
    nested, deleted from disk or only staged) that differs on disk from what it writes there: `git diff` of its
    source (`target`; None, the index) against the worktree, the whole tree for a reset or a branch switch, else
    within its pathspec; for git rm, any tracked .gitignore within it. None when git cannot tell."""
    if sub == "rm":
        names = git(where, "ls-files", "-z", "--", *guard.git_paths(sub, rest, where), names=True)
    else:
        if sub in ("reset", "switch") or sub == "checkout" and not guard.checkout_paths(rest, where):
            spec = []
        elif sub == "checkout" and target is None and "--" not in rest:
            spec = guard.plain_args(rest, guard.CHECKOUT_VALUE_OPTIONS)  # every word a path, as git_target reads it
        else:
            spec = guard.git_paths(sub, rest, where)  # a word too many (restore's -Ws X) only widens it
        names = git(where, "diff", "--name-only", "-z", "--no-renames", "--no-relative", "--no-color",
                    *([target] if target else []), "--", *spec, names=True)
    if names is None:
        return None
    return any(name.rsplit("/", 1)[-1] == ".gitignore" for name in names)


def git_keeps(guard, kept, forms, roots):
    """({(what, name): {what, name, sha, worktree}} of the refs the destroying git parts `kept` need, [the paths their
    git clean removes]); None when any of them cannot be kept: an unknown directory or word ($, a backtick, a brace
    expansion, a leading ~), git pointed elsewhere (--git-dir, --work-tree, -c core.*, a GIT_ assignment), a repository
    that is not the main checkout or one of its worktrees, main or master deleted, a branch name that is not a plain
    existing branch (@{-1}, a missing one), a stash named otherwise than stash@{n} or n, a reset after a branch
    switch in the same worktree, an untracked or ignored path the target of a reset, checkout or switch overwrites
    (`overwrites`), a clean after files are taken from another tree, or after a part that puts back or takes away a
    .gitignore (`rewrites_ignore`), in the same worktree (its dry run reads the ignore rules that replaces), two
    different shas for one ref, or a git call that fails. Each is judged against
    the state before the command: HEAD and git stash create once per working tree, the stash list once, each drop
    taking its entry out of it."""
    keeps, clean, stack, cache, switched, moved, hits = {}, [], None, {}, set(), set(), {}
    cleaning = any(forms[id(step[0])][0] == "clean" for step in kept)

    def once(top, *args):
        if (top, args) not in cache:
            cache[top, args] = git(top, *args)
        return cache[top, args]

    def keep(what, name, sha, top):
        entry = {"what": what, "name": name, "sha": sha, "worktree": top}
        return sha is None or keeps.setdefault((what, name), entry)["sha"] == sha

    for part, _name, args, here, xargs in kept:
        form, where, sub, rest = forms[id(part)]
        wrappers = part.words[: max(len(part.words) - len(args) - 1, 0)]
        if here is None or xargs or part.sep == "(" or where is None or not os.path.isdir(where):
            return None
        if any(GIT_UNREAD.search(a) or GIT_ELSEWHERE.match(a) for a in args) or any(
                a == "-c" and args[k + 1 : k + 2] and args[k + 1].lower().startswith("core.") for k, a in enumerate(args)
        ) or any(w.startswith("GIT_") and "=" in w for w in wrappers):
            return None
        top = git(where, "rev-parse", "--show-toplevel")
        top = canonical_path(top) if top else None
        if top not in roots:
            return None
        if form == "reset" and top in switched:
            return None  # HEAD before the command is not the HEAD this reset moves
        target = git_target(guard, sub, rest, where) if form in ("reset", "paths") else None
        if target is not None:
            if (top, target) not in hits:
                hits[top, target] = overwrites(top, target)
            if hits[top, target] is not False:
                return None  # git stash create holds no untracked or ignored file
            tree = once(top, "rev-parse", "--verify", "-q", target + "^{tree}")
            if tree is None:
                return None
            if tree != once(top, "rev-parse", "--verify", "-q", "HEAD^{tree}"):
                moved.add(top)
        if form in ("reset", "paths") and cleaning and top not in moved and (
                rewrites_ignore(guard, sub, rest, where, target) is not False):
            moved.add(top)  # it puts back or takes away a .gitignore a later clean's dry run reads as it is now
        if form == "reset" and not keep("head", None, once(top, "rev-parse", "--verify", "-q", "HEAD^{commit}"), top):
            return None
        if form in ("reset", "paths"):
            changes = once(top, "stash", "create")  # writes no ref and changes nothing
            if changes is None or not keep("changes", None, changes or None, top):
                return None
        if form == "paths" and sub in ("checkout", "switch") and not guard.checkout_paths(rest, where) and (
                guard.plain_args(rest, guard.CHECKOUT_VALUE_OPTIONS)):
            switched.add(top)
        if form == "branch":
            for name in guard.plain_args(rest):
                if name in guard.PROTECTED or GLOB.search(name):
                    return None
                # git deletes the branch @{-1} names, which refs/heads/@{-1} is not: a plain existing branch only
                tip = git(top, "show-ref", "--verify", "--hash", "refs/heads/" + name)
                if tip is None or not keep("branch", name, tip, top):
                    return None
        if form in ("drop", "clear"):
            if stack is None:
                shas = git(top, "stash", "list", "--format=%H")
                if shas is None:
                    return None
                stack = list(enumerate(shas.split()))
            given = guard.plain_args(rest[1:])
            entry = STASH_ENTRY.match(given[0]) if len(given) == 1 else None
            if form == "drop" and (len(given) > 1 or given and entry is None):
                return None
            n = int(entry.group(1) or entry.group(2)) if entry else 0
            dropped, stack = (stack, []) if form == "clear" else (stack[n : n + 1], stack[:n] + stack[n + 1 :])
            for k, sha in dropped:
                if not keep("stash", str(k), sha, top):
                    return None
        if form == "clean":
            if top in moved:
                return None  # its dry run reads the ignore rules before the move, not after it
            listed = clean_listing(rest, where, here)
            if listed is None:
                return None
            clean += listed
    return keeps, clean


# ---------- where a target is ----------


def disk_name(folder, name):
    """`name` as `folder` lists it: another case or Unicode form of it names the same entry on a case-insensitive
    disk."""
    try:
        names = os.listdir(folder)
        if name in names:
            return name
        st = os.lstat(os.path.join(folder, name))
    except OSError:
        return name
    fold = unicodedata.normalize("NFC", name).casefold()
    for other in names:
        if unicodedata.normalize("NFC", other).casefold() != fold:
            continue
        try:
            found = os.lstat(os.path.join(folder, other))
        except OSError:
            continue
        if (found.st_dev, found.st_ino) == (st.st_dev, st.st_ino):
            return other
    return name


def locate(path):
    """The entry the absolute `path` names, never followed itself: its folder resolved (links, ..) and each
    component spelled as on disk. None for a symlink given with a trailing /, which rm would reach through."""
    trailing = path.endswith("/")
    path = path.rstrip("/") or os.sep
    name = os.path.basename(path)
    if name in ("", ".", ".."):
        return canonical_path(path)
    folder = canonical_path(os.path.dirname(path))
    loc = os.path.join(folder, disk_name(folder, name))
    return None if trailing and os.path.islink(loc) else loc


def project_roots(main):
    """The main checkout and every worktree of it, canonical."""
    roots = {main}
    for entry in worktree_entries(main, lambda *args: git(*args) or ""):
        if os.path.isdir(entry.path):
            roots.add(canonical_path(entry.path))
    return roots


def own_top(loc, tops):
    """The working tree holding `loc`, as git names it from the nearest existing folder above; None outside one."""
    probe = os.path.dirname(loc)
    while not os.path.isdir(probe):
        probe = os.path.dirname(probe)
    if probe not in tops:
        top = git(probe, "rev-parse", "--show-toplevel")
        tops[probe] = canonical_path(top) if top else None
    return tops[probe]


def place(loc, roots, home, tops):
    """`loc` relative to its own working tree (/ separators) when that tree is one of `roots` and the hook may back
    it up; None otherwise."""
    if loc == os.sep or ".git" in loc.split(os.sep):
        return None
    if any(r == loc or r.startswith(loc + os.sep) for r in roots | {home}):
        return None  # the main checkout, a worktree, $HOME, or a folder holding one
    if os.path.isdir(loc) and not os.path.islink(loc) and os.path.lexists(os.path.join(loc, ".git")):
        return None  # the root of another repository
    top = own_top(loc, tops)
    if top not in roots:
        return None
    rel = os.path.relpath(loc, top).replace(os.sep, "/")
    if rel in (".", "..") or rel.startswith("../") or rel.split("/")[0] in GUARDED:
        return None
    return rel


# ---------- what to copy ----------


def sensitive(rel, pats):
    return any(glob_match(p, rel) for p in pats)


class Folder:
    """A folder in a target: the regular files' bytes directly in it (own) and under it (total), whether it holds a
    secret-shaped or a sensitive path, whether it is one itself (protected), and its folders by path."""

    __slots__ = ("path", "rel", "name", "own", "total", "secret", "sensitive", "protected", "folders")

    def __init__(self, path, rel):
        self.path, self.rel, self.name = path, rel, rel.rsplit("/", 1)[-1]
        self.own = self.total = 0
        self.secret = self.sensitive = self.protected = False
        self.folders = {}


def file_size(entry):
    return entry.stat(follow_symlinks=False).st_size if entry.is_file(follow_symlinks=False) else 0


def scan(path, rel, pats):
    node = Folder(path, rel)
    with os.scandir(path) as entries:
        for entry in entries:
            sub = rel + "/" + entry.name
            is_secret, is_sensitive = secret(sub), sensitive(sub, pats)
            if entry.is_dir(follow_symlinks=False):
                child = node.folders[entry.path] = scan(entry.path, sub, pats)
                child.protected = is_secret or is_sensitive
                node.total += child.total
                is_secret, is_sensitive = is_secret or child.secret, is_sensitive or child.sensitive
            else:
                size = file_size(entry)
                node.own += size
                node.total += size
            node.secret = node.secret or is_secret
            node.sensitive = node.sensitive or is_sensitive
    return node


def kept(node, leave):
    """The bytes a copy of the folder `node` keeps; what it leaves out of each named folder in it goes into
    `leave`: the folder whole, or all but its secret-shaped paths, or nothing when it holds a sensitive path."""
    total = node.own
    for child in node.folders.values():
        if child.name not in REBUILDABLE or child.protected or child.sensitive:
            total += kept(child, leave)
        elif child.secret:
            total += secrets(child, None, leave)
        else:
            leave.append(child.path)
    return total


def secrets(node, keep, leave):
    """The bytes of the secret-shaped paths in the folder `node`: each goes into `keep` (unless None), every other
    entry but the folders on the way to one into `leave` (unless None)."""
    total = 0
    with os.scandir(node.path) as entries:
        for entry in entries:
            child = node.folders.get(entry.path)
            if secret(node.rel + "/" + entry.name):
                total += child.total if child is not None else file_size(entry)
                if keep is not None:
                    keep.append(entry.path)
            elif child is not None and child.secret:
                total += secrets(child, keep, leave)
            elif leave is not None:
                leave.append(entry.path)
    return total


def judge(loc, rel, pats, items, leave):
    """The bytes copied of the target `loc`; what is copied goes into `items`, what is left out of it into `leave`."""
    try:
        st = os.lstat(loc)
    except (FileNotFoundError, NotADirectoryError):
        return 0
    protected = secret(rel) or sensitive(rel, pats)
    rebuildable = any(part in REBUILDABLE for part in rel.split("/"))
    if not stat.S_ISDIR(st.st_mode):
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)) or (rebuildable and not protected):
            return 0
        items.append(loc)
        return st.st_size if stat.S_ISREG(st.st_mode) else 0
    node = scan(loc, rel, pats)
    if protected or node.sensitive or not rebuildable:
        dropped = []
        size = kept(node, dropped)
        names = os.listdir(loc)
        if not protected and names and set(dropped) >= {os.path.join(loc, n) for n in names}:
            return 0  # it holds only what the copy leaves out: build output itself
        items.append(loc)
        leave += dropped
        return size
    return secrets(node, items, None) if node.secret else 0


# ---------- the answer ----------


def cap_mb(file_env):
    value = setting("HARNESS_BACKUP_CAP_MB", file_env)
    try:
        cap = float(value) if value is not None else DEFAULT_CAP_MB
    except ValueError:
        return DEFAULT_CAP_MB
    return cap if math.isfinite(cap) and cap >= 0 else DEFAULT_CAP_MB


def size_text(count):
    """Bytes in decimal units, as harness-work backup list shows them: 512 B, 3.4 kB, 1.2 MB."""
    if count < 1000:
        return f"{count} B"
    for unit in ("kB", "MB", "GB", "TB"):
        count /= 1000
        if count < 999.95 or unit == "TB":
            return f"{count:.1f} {unit}"
    return ""


def answer(kind, reason):
    out = {"hookEventName": "PreToolUse", "permissionDecision": kind, "permissionDecisionReason": reason}
    if kind == "allow":
        out["additionalContext"] = reason  # an allow's reason goes to the debug log only
    return {"hookSpecificOutput": out}


def decide(data, command):
    """The hook's answer to the Bash `command`, or None for no decision."""
    cwd = hook_cwd(data)
    if not os.path.isdir(cwd):
        return None
    main = main_checkout(claude_project_dir() or cwd, timeout=GIT_TIMEOUT)
    if main is None:
        return None
    file_env = settings_env(main)
    switch = setting("HARNESS_BACKUP", file_env)
    if switch is not None and switch.lower() == "off":
        return None
    guard = branch_guard()
    moves = []
    parts = list(steps(guard, command, cwd, moves))
    forms = {id(step[0]): git_form(guard, step[2], step[3]) for step in parts if step[1] == "git"}
    paths, removals = [], [step for step in parts if step[1] in REMOVERS]
    kept = [step for step in parts if forms.get(id(step[0]), (None,))[0] not in (None, "read")]
    if not removals and not kept:
        return None
    if SUBSTITUTION.search(command) and any(step[1] in ("cd", "pushd", "popd") for step in parts):
        return None  # the walker runs what a substitution holds after the whole command, where its cds left it
    cleans = [k for k, step in enumerate(parts) if forms.get(id(step[0]), (None,))[0] == "clean"]
    for part, name, args, here, xargs in removals:
        # ( after the words: a zsh glob qualifier or an extglob
        if here is None or not os.path.isdir(here) or xargs or part.sep == "(":
            return None
        words = operands(name, args)
        at = next(k for k, step in enumerate(parts) if step[0] is part)
        for word in words:
            found = named_paths(word, here)
            if found is None:
                return None
            paths += found
            if any(k > at for k in cleans) and any(os.path.basename(p.rstrip("/")).lower() == ".gitignore"
                                                   for p in found):
                return None  # a later git clean's dry run reads the ignore rules this takes away
        # unlink and rmdir count as rm: where branch_guard refuses rm of the word, they get nothing either
        if name != "rm" and any(guard.bash_refusal("rm -- " + shlex.quote(w), here) for w in words if w):
            return None
    if guard.bash_refusal(command, cwd):
        return None
    roots, home, tops, places = project_roots(main), canonical_path(os.path.expanduser("~")), {}, {}
    found = git_keeps(guard, kept, forms, roots) if kept else ({}, [])
    if found is None:
        return None
    keeps, cleaned = found
    for path in paths + cleaned:  # what git clean removes is judged as a removal's targets are
        loc = locate(path)
        rel = place(loc, roots, home, tops) if loc is not None else None
        if rel is None:
            return None
        places[loc] = rel
    entered = set().union(*map(lineage, moves))
    for loc in places:  # removing a folder a cd enters, or one above it, makes that cd fail
        try:
            st = os.lstat(loc)
        except OSError:
            continue
        if (st.st_dev, st.st_ino) in entered:
            return None
    folders = [loc for loc in places if os.path.isdir(loc) and not os.path.islink(loc)]
    pats, items, leave, total = backups.sensitive_patterns(main), [], [], 0
    for loc, rel in places.items():
        if not any(loc.startswith(folder + os.sep) for folder in folders):  # else judged with its folder
            total += judge(loc, rel, pats, items, leave)
    sid = None
    if items or keeps:
        cap = cap_mb(file_env)
        if total > cap * MB:
            return answer("ask", f"Not backed up: what this removes holds {size_text(total)} ({total:,} bytes) to "
                                 f"copy, over the {cap:g} MB backup cap (HARNESS_BACKUP_CAP_MB); approve it only if "
                                 "it need not be undone.")
        session = data.get("session_id")
        manifest = backups.create(items, main=main, cwd=cwd, command=command, leave_out=leave,
                                  session=session if isinstance(session, str) else None, refs=list(keeps.values()))
        sid, count, refs = manifest["id"], len(manifest["items"]), len(manifest["refs"])
    if not all(harmless(guard, part, name, args, forms.get(id(part), (None,))[0]) for part, name, args, _h, _x in parts):
        return None
    if sid is None:
        return answer("allow", "Nothing to back up: what this destroys is build output, not there, or committed.")
    held = [f"{count} path{'' if count == 1 else 's'}"] if count or not refs else []
    held += [f"{refs} git ref{'' if refs == 1 else 's'}"] if refs else []
    return answer("allow", f"Backed up {' and '.join(held)} as {sid}; harness-work backup restore {sid} undoes it"
                           + (" (a ref comes back as a branch or a stash entry, never into a working tree)." if refs
                              else "."))


def main() -> int:
    data = read_input()
    tool_input = data.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if data.get("tool_name") != "Bash" or not isinstance(command, str) or not RM_WORD.search(command):
        return 0
    if data.get("permission_mode") == "plan":
        return 0
    timer = hasattr(signal, "setitimer")
    if timer:
        signal.signal(signal.SIGALRM, out_of_time)
        signal.setitimer(signal.ITIMER_REAL, max(DEADLINE - time.monotonic(), 0.01))
    try:
        found = decide(data, command)
    finally:
        if timer:
            signal.setitimer(signal.ITIMER_REAL, 0)
    if found:
        emit(found)
    return 0


if __name__ == "__main__":
    # fail open: a broken hook must never trap the agent
    sys.exit(run_fail_open("backup_gate.py", main))
