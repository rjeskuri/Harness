#!/usr/bin/env python3
"""PreToolUse hook (matcher: Bash): keeps the planner, reviewer and researcher agents read-only,
and the commands of harness-manager that change something in the manager chat (#916).

Plugin subagents ignore the `hooks` frontmatter field, so this guard ships in the plugin's
hooks/hooks.json and runs before every Bash call. What it refuses depends on the hook input's
`agent_type`, which is absent in the main session (a name also counts without harness:, for
copies of the agents outside the plugin):
  - harness:manager without an `agent_id`, the manager chat: everything but one plain command,
    harness-manager or harness-board show, ready, board or answers (harness_lib.shellwalk,
    parse_plain_manager_command);
  - every other session and subagent: a harness-manager command other than list, show, open,
    watch and the bare tool, also behind a wrapper, a child shell, find -exec, python or the
    run or exec of a package tool. A manager subagent is held to the manager chat's rule too;
  - harness:planner, harness:reviewer and harness:researcher, the guarded agents: also a
    command that changes something, as below.
Every other command of the main session and of the other agents passes through untouched.

For a guarded agent it splits the command into simple commands (on &&, ||, ;, |, &,
newlines and parentheses, and inside $(...), backticks, sh -c strings and find -exec) and
refuses the call when one of them would change files, git state, packages or processes:
  - an output redirection (>, >>, &>) to anything but /dev/null or a scratch path (below);
  - mkdir, unless every operand is a scratch path and -p, before them, is its only option;
  - rm, rmdir, unlink, mv, cp, tee, touch, chmod, chown, chgrp, ln, truncate, dd, kill,
    pkill or killall, in the scratch folder too; sed -i or perl -i; find -delete;
  - git, except diff, log, show, status, blame, ls-files, rev-parse, describe, cat-file,
    grep, shortlog, ls-tree, merge-base, rev-list, show-ref, for-each-ref, diff-tree,
    range-diff, version and help, and the listing forms of branch, tag, remote, config,
    worktree and stash (list, show); --output is refused everywhere;
  - install, add, remove, uninstall, update, upgrade, sync, lock, venv, link or publish
    with pip, uv, npm, pnpm, yarn, bun, brew, cargo, poetry, gem, conda or pipx, and
    python -m pip install;
  - python -c, or a python program read from a heredoc, that calls open() with a w, a, x
    or + mode or a pathlib, os or shutil function that writes, moves or deletes;
  - make with no target, or a target other than check, test or lint;
  - harness-work finish (#635), which readies and lands a pull request.
Leading VAR=value assignments and wrappers such as env, xargs, nohup and timeout are
looked through; a heredoc body is data unless a shell or python reads it as its program.
Everything else runs, test runners included. The splitting is harness_lib.shellwalk's, the
walker branch_guard.py uses too; its marker parts around a subshell or a substitution have
no words and no targets, so they refuse nothing and the commands inside them are judged.

A scratch path (#853) is a literal absolute path that resolves, links followed, to a place
below /tmp/claude-<uid> (/private/tmp/claude-<uid> on a Mac), the temporary folder Claude
Code gives its sessions, and outside every git repository. A relative path, a `..`, a
variable, a wildcard, a brace, a substitution, a leading ~ and any other character a shell
may expand are refused, and so are an existing file with more than one hard link and a path
whose check fails. What xargs or find -exec runs may not use one, because they add to or
rewrite the words the command shows.

Only a command in plain syntax may write to a scratch path, because that permission rests on
the operands and targets the walker reads. Plain syntax is:
  - words, with '...', "..." and \\x in them, that do not start with a brace ({} alone may),
    [[ or name[; $x and ${x};
  - $(...) that holds only |, $x, '...', "..." with no \\, ` or other $ in it, and words of
    letters, digits and _./:,=@%^~+*?- without the word case;
  - ;, &&, ||, |, &, newlines, comments, and a backslash after a blank that continues the line;
  - (...) and { ...; } where a command starts: first, or after one of those operators, ( or {;
  - >, >>, >|, <, <<< and <<WORD, right after a blank, an operator or a single digit; &> and
    &>>, right after a blank or an operator; N>&M and >&M;
  - a here-document's WORD: only letters, digits and _, quoted or not; its body: anything when
    WORD is quoted, else text with $x and ${x} but no other substitution and no backslash.
With anything else in the command, such as <(...), $((...)), [[ or a carriage return, the
write is refused and the reason quotes the place. A script that the command hands to a shell
is read the same way, on its own.

A refusal prints {"hookSpecificOutput": {"hookEventName": "PreToolUse",
"permissionDecision": "deny", "permissionDecisionReason": "..."}} and exits 0; Claude
sees the reason, which names the part and the rule. This guards against mistakes; it is
not a sandbox, and a test or a script can still write files.

Fails open: any error of its own exits 0, which allows the call; a lib it cannot load says
so on stderr in one line first.
Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import os
import re
import sys

_LIB = os.path.normpath(os.path.join(os.path.dirname(os.path.realpath(__file__)), os.pardir, "lib"))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)
try:
    from harness_lib.shellwalk import (
        ASSIGNMENT,
        GIT_VALUE_OPTIONS,
        MANAGER_PUBLIC_SUBS,
        MAX_DEPTH,
        NUMBER,
        PYTHON,
        SED_IN_PLACE,
        SHELLS,
        Part,
        closing,
        command_words,
        is_manager_agent,
        is_manager_chat,
        option_at,
        parse_plain_manager_command,
        split_command,
        stdin_program,
    )
    from harness_lib.hookio import deny, read_input, run_fail_open
    from harness_lib.programs import WRAPPER_VALUES
except Exception as exc:  # fail open, like the __main__ wrapper below: one line, exit 0
    sys.stderr.write(f"readonly_bash.py: cannot load harness_lib from {_LIB}: {' '.join(str(exc).split())}\n")
    sys.exit(0)

GUARDED = {
    "harness:planner",
    "harness:reviewer",
    "harness:researcher",
    "planner",
    "reviewer",
    "researcher",
}
MAX_SHOWN = 160

WRITERS = set(
    "rm rmdir unlink mv cp tee touch chmod chown chgrp ln truncate dd".split()
)
KILLERS = {"kill", "pkill", "killall"}

# An absolute path of characters no shell expands: anything else may name another place.
LITERAL_PATH = re.compile(r"/[\w /.,:@%+=-]*")
SCRATCH_RULE = (
    "mkdir -p and output redirections may only name a literal absolute path in the session's "
    "temporary folder (/tmp/claude-<uid>/...), outside any git repository and not a file with "
    "several hard links."
)
# In words, not symbols, so that only the place it quotes shows a piece of the command's syntax.
PLAIN_RULE = (
    "In a command that writes there, put a blank before each redirection, quote a here-document's "
    "delimiter, put only words, quotes, plain variables and pipes inside a command substitution, "
    "and use no process substitution, arithmetic expansion or double brackets"
)
# xargs and find -exec add operands to their command and may rewrite a script's text.
HIDDEN_WORDS = "What xargs or find -exec runs may not, as the command does not show all its words"

# Plain syntax (see the header), token by token. A word ends where DELIMITED says, so nothing
# is glued to it that a shell may read as a part of it.
DELIMITED = r"(?=[\s;|&)])"
VARIABLE = r"\$\{\w+\}|\$(?![({\[])"  # or a $ that is only a $
INNER = r"""(?:(?!\bcase\b)[\w \t./:,=@%^~+*?|-]|\$\w|'[^']*'|"(?:[^"\\`$]|\$\w)*")*"""  # in $(...)
QUOTED = rf"""(?:[^"\\`$]|\\.|{VARIABLE}|\$\({INNER}\))*"""  # in "..."
PIECE = (
    r"""(?:[^\s\x00-\x1f\x7f'"\\$`<>|&;()]|\\.|'[^']*'"""
    rf"""|"{QUOTED}"|(?!\$['"])(?:{VARIABLE})|\$\({INNER}\))"""
)
TOKENS = {
    "blank": r"[ \t]+(?:\\\n[ \t]*)*",
    "comment": r"#.*",
    "newline": r"\n",
    "heredoc": rf"""[0-9]?<<[ \t]*(?P<delimiter>'\w+'|"\w+"|\\?\w+){DELIMITED}""",
    "duplicate": rf"[0-9]?>&[0-9]{DELIMITED}",
    "redirection": r"[0-9]?(?:<<<|>>|>\||[<>](?![<>&(]))|&>>?",
    "operator": r"(?:&&|\|\||[;|&])(?![;|&!])",
    "open": r"\((?!\()",
    "close": r"\)",
    "brace": rf"[{{}}]{DELIMITED}",
    # not one that starts with a brace, [[ or a[, nor the 2 of 2&>: some shell reads more in them
    "word": rf"(?:(?![{{}}]|\[\[|[A-Za-z_]\w*\[|[0-9]&>){PIECE}+|\{{\}}){DELIMITED}",
}
TOKEN = re.compile("|".join(f"(?P<{kind}>{pattern})" for kind, pattern in TOKENS.items()))
WORD_SO_FAR = re.compile(rf"""{PIECE}*(?:"{QUOTED})?(?:\$\({INNER})?""")  # only to name a place
BODY = re.compile(rf"(?:[^\\`$]|{VARIABLE})*")  # of a here-document, the delimiter not quoted

GIT_READERS = set(
    "diff log show status blame ls-files rev-parse describe cat-file grep shortlog "
    "ls-tree merge-base rev-list show-ref for-each-ref diff-tree range-diff version "
    "help".split()
)
BRANCH_WRITES = set(
    "-d -D --delete -m -M --move -c -C --copy -f --force -u --set-upstream-to "
    "--unset-upstream --edit-description -t --track --no-track --create-reflog".split()
)
TAG_WRITES = set(
    "-d --delete -a --annotate -s --sign -f --force -m --message -F --file -u "
    "--local-user".split()
)
CONFIG_READS = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"}

PACKAGE_TOOLS = set(
    "pip pip3 uv npm pnpm yarn bun brew cargo poetry gem conda pipx".split()
)
PACKAGE_WRITES = set(
    "install reinstall i add remove rm uninstall un update upgrade sync lock venv ci "
    "link unlink publish".split()
)
# Groups whose next word is the verb: uv pip install, uv tool install, uv self update.
PACKAGE_GROUPS = {"pip", "tool", "python", "self"}

MAKE_TARGETS = {"check", "test", "lint"}
MAKE_VALUE_OPTIONS = set(
    "-C -f -I -o -W --directory --file --makefile --include-dir --old-file "
    "--new-file --what-if --assume-old --assume-new".split()
)
MAKE_COUNT_OPTIONS = {"-j", "-l", "--jobs", "--load-average"}

PERL_IN_PLACE = re.compile(r"-[aclnpsw]*i")
OPEN_CALL = re.compile(r"\bopen\s*\(")
WRITE_MODE = re.compile(r"""(?:,|\bmode\s*=)\s*(["'])([rwxabt+]{1,4})\1""")
PY_WRITERS = re.compile(
    r"\.(write_text|write_bytes|unlink|rmdir|mkdir|touch|symlink_to)\s*\("
    r"|\b(os|shutil)\.(remove|unlink|rmdir|removedirs|rename|renames|replace|makedirs"
    r"|mkdir|truncate|chmod|chown|symlink|link|rmtree|move|copy|copy2|copyfile"
    r"|copytree)\s*\("
)


# ---------- the scratch folder ----------


class ScratchReason(str):
    """The reason for a refusal that a scratch path avoids; `detail` names what is not one."""

    detail = ""


def scratch_reason(reason: str, detail: str) -> ScratchReason:
    why = ScratchReason(reason)
    why.detail = detail
    return why


def exists(path: str) -> bool:
    """Whether `path` names an entry, a link counting as one; any error but absence raises."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def in_scratch(target: str) -> bool:
    """Whether `target` is a scratch path (see the header); False when a check fails."""
    # mkdir -p a/../b also makes a, so a `..` is refused even where it stays inside.
    if not LITERAL_PATH.fullmatch(target) or ".." in target.split("/"):
        return False
    try:
        root = os.path.join(os.path.realpath("/tmp"), f"claude-{os.getuid()}")
        place = os.path.realpath(target)
        if place == root or os.path.commonpath((place, root)) != root:
            return False
        if exists(place) and not os.path.isdir(place) and os.lstat(place).st_nlink > 1:
            return False  # its other name may be anywhere
        while True:  # a repository, or a bare one, at the place or above it
            if exists(os.path.join(place, ".git")) or all(
                exists(os.path.join(place, name)) for name in ("HEAD", "objects", "refs")
            ):
                return False
            if place == os.path.dirname(place):
                return True
            place = os.path.dirname(place)
    except Exception:  # not checked, so refused: run_fail_open would allow the command
        return False


def mkdir_refusal(args: list[str], void: str) -> str | None:
    operands = args[1:] if args[:1] == ["-p"] else args
    detail = void or ("" if operands else "mkdir names no folder")
    for a in operands:
        if detail:
            break
        if a.startswith("-"):
            detail = f"mkdir may only have the option -p, before the folders, not {a}"
        elif not in_scratch(a):
            detail = f"Not such a path: {a or 'an empty name'}"
    return scratch_reason("mkdir changes files", detail) if detail else None


# ---------- plain syntax ----------


def not_plain(command: str) -> str:
    """The first place where `command` is not in plain syntax (see the header), as a few
    characters of its text, or ""."""
    text, at = command + "\n", 0
    starts = True  # whether a command starts here
    waiting = False  # whether a redirection still needs its word
    opened = 0  # the subshells it is in
    delimiters: list[str] = []  # of the here-documents whose bodies follow this line
    while at < len(text):
        token = TOKEN.match(text, at)
        if not token:
            odd = WORD_SO_FAR.match(text, at).end()
            return text[max(at, odd - 10) : odd + 20]
        kind = token.lastgroup
        if kind not in ("blank", "comment"):
            if (
                (waiting and kind != "word")
                or (kind in ("open", "brace") and not starts)
                or (kind == "close" and not opened)
            ):
                return text[at : at + 20]
            waiting = kind == "redirection"
            starts = kind in ("operator", "newline", "open") or token.group() == "{"
            opened += (kind == "open") - (kind == "close")
        at = token.end()
        if kind == "heredoc":
            delimiters.append(token["delimiter"])
        elif kind == "newline":
            for written in delimiters:
                delimiter = written.strip("'\"\\")
                end = text.find(f"\n{delimiter}\n", at - 1)
                if end < 0:
                    return f"<<{written}"  # its body has no end
                if written == delimiter:
                    # up to the newline before the delimiter; for an empty body that is `at` itself
                    odd = BODY.match(text, at, end + 1).end()
                    if odd < end:
                        return text[odd : odd + 20]
                at = end + len(delimiter) + 2
            delimiters = []
    return ""


# ---------- judging one simple command ----------


def git_lists(sub: str, rest: list[str]) -> bool:
    """The listing forms of git subcommands that can also write."""
    options = {a.split("=", 1)[0] for a in rest if a.startswith("-")}
    plain = [a for a in rest if not a.startswith("-")]
    if sub == "branch":
        listing = "--list" in options or "-l" in options or not plain
        return listing and not options & BRANCH_WRITES
    if sub == "tag":
        listing = "--list" in options or "-l" in options or not rest
        return listing and not options & TAG_WRITES
    if sub == "stash":
        return plain[:1] in (["list"], ["show"])
    if sub == "remote":
        return not plain or plain[0] in ("show", "get-url")
    if sub == "config":
        return bool(options & CONFIG_READS)
    if sub == "worktree":
        return plain[:1] == ["list"]
    return False


def git_refusal(args: list[str]) -> str | None:
    k = 0
    while k < len(args) and args[k].startswith("-"):
        k += 2 if args[k] in GIT_VALUE_OPTIONS else 1
    if k >= len(args):
        return None
    sub, rest = args[k], args[k + 1 :]
    if any(a == "--output" or a.startswith("--output=") for a in rest):
        return f"git {sub} --output writes a file"
    if sub in GIT_READERS or git_lists(sub, rest):
        return None
    return f"git {sub} can change files or git state"


def package_refusal(name: str, args: list[str], depth: int, void: str) -> str | None:
    plain = [a for a in args if not a.startswith("-")]
    if plain[:1] in (["run"], ["exec"]):  # uv run pytest: judge the command it runs
        rest = args[args.index(plain[0]) + 1 :]
        while rest and rest[0].startswith("-"):
            rest = rest[1:]
        words = command_words(rest)
        return words_refusal(words, depth + 1, void) if words else None
    verbs = plain[1:2] if plain[:1] and plain[0] in PACKAGE_GROUPS else plain[:1]
    if verbs and verbs[0] in PACKAGE_WRITES:
        return f"{name} {' '.join(plain[: plain.index(verbs[0]) + 1])} changes packages"
    return None


def code_refusal(code: str) -> str | None:
    """Why a python program writes files, or None."""
    for m in OPEN_CALL.finditer(code):
        call = code[m.end() - 1 : closing(code, m.end() - 1) + 1]
        for mode in WRITE_MODE.finditer(call):
            if set(mode.group(2)) & set("wax+"):
                return "python opens a file for writing"
    if PY_WRITERS.search(code):
        return "python writes, moves or deletes files"
    return None


def python_refusal(args: list[str]) -> str | None:
    for k, a in enumerate(args):
        if a == "-c":
            return code_refusal(args[k + 1]) if k + 1 < len(args) else None
        if a.startswith("-c"):
            return code_refusal(a[2:])
        if a == "-m":
            module, verb = args[k + 1 : k + 2], args[k + 2 : k + 3]
            if module == ["pip"] and verb and verb[0] in PACKAGE_WRITES:
                return f"python -m pip {verb[0]} changes packages"
            return None
        if not a.startswith("-"):
            return None  # a script: what it does is up to the script
    return None


def make_refusal(args: list[str]) -> str | None:
    targets, k = [], 0
    while k < len(args):
        a = args[k]
        k += 1
        if a in MAKE_VALUE_OPTIONS:
            k += 1
        elif a in MAKE_COUNT_OPTIONS:
            if k < len(args) and NUMBER.match(args[k]):
                k += 1
        elif not (a.startswith("-") or ASSIGNMENT.match(a)):
            targets.append(a)
    if not targets:
        return "make without a target runs the default build"
    other = [t for t in targets if t not in MAKE_TARGETS]
    return f"make {other[0]} is not check, test or lint" if other else None


def find_refusal(args: list[str], depth: int) -> str | None:
    for k, a in enumerate(args):
        if a in ("-delete", "-fprint", "-fprint0", "-fprintf", "-fls"):
            return f"find {a} deletes or writes files"
        if a in ("-exec", "-execdir", "-ok", "-okdir"):
            sub = []
            for b in args[k + 1 :]:
                if b in (";", "+"):
                    break
                sub.append(b)
            words = command_words(sub)
            why = words_refusal(words, depth + 1, HIDDEN_WORDS) if words else None
            if why:
                return why
    return None


def words_refusal(words: list[str], depth: int, void: str) -> str | None:
    """Why the command `words` (name first) would change something, or None. `void`: why it
    may not write to scratch paths, or ""."""
    name, args = os.path.basename(words[0]), words[1:]
    if name == "mkdir":
        return mkdir_refusal(args, void)
    if name in WRITERS:
        return f"{name} changes files"
    if name in KILLERS:
        return f"{name} stops processes"
    if name == "sed" and any(SED_IN_PLACE.match(a) for a in args):
        return "sed -i edits files in place"
    if name == "perl" and any(PERL_IN_PLACE.match(a) for a in args):
        return "perl -i edits files in place"
    if name == "find":
        return find_refusal(args, depth)
    if name == "git":
        return git_refusal(args)
    if name in PACKAGE_TOOLS:
        return package_refusal(name, args, depth, void)
    if PYTHON.match(name):
        return python_refusal(args)
    if name == "make":
        return make_refusal(args)
    if name == "harness-work" and [a for a in args if not a.startswith("-")][:1] == ["finish"]:
        return "harness-work finish readies and lands a pull request"
    if name in SHELLS or name == "eval":
        if name == "eval":
            script: str | None = " ".join(args)
        else:
            flags = [
                k
                for k, a in enumerate(args)
                if a.startswith("-") and not a.startswith("--") and "c" in a[1:]
            ]
            script = args[flags[0] + 1] if flags and flags[0] + 1 < len(args) else None
        found = refusal(script, depth + 1, void) if script is not None else None
        return found[1] if found else None
    return None


def part_refusal(part: Part, depth: int, void: str = "") -> str | None:
    """Why `part` would change something, or None: for a marker part (no words, no
    targets) always None. `void`: why it may not write to scratch paths, or ""."""
    for target in part.targets:
        if target != "/dev/null" and (void or not in_scratch(target)):
            return scratch_reason(
                f"it writes to {target or 'a file'} through a redirection",
                void or f"Not such a path: {target or 'an empty name'}",
            )
    words = command_words(part.words)
    if not words:
        return None
    if any(os.path.basename(w) == "xargs" for w in part.words):
        void = void or HIDDEN_WORDS
    why = words_refusal(words, depth, void)
    name, args = os.path.basename(words[0]), words[1:]
    for body in part.heredocs:
        if why or not stdin_program(args):
            break
        if name in SHELLS:
            found = refusal(body, depth + 1, void)
            why = found[1] if found else None
        elif PYTHON.match(name):
            why = code_refusal(body)
    return why


def refusal(command: str, depth: int = 0, void: str = "") -> tuple[str, str] | None:
    """The first simple command in `command` that would change something, and why.
    `void`: why its commands may not write to scratch paths, or ""."""
    if depth > MAX_DEPTH:
        return None
    odd = "" if void else not_plain(command)
    if odd:
        void = (
            f"The command must also be in plain syntax throughout, which it is not at {odd!r}. "
            f"{PLAIN_RULE}"
        )
    for part in split_command(command):
        why = part_refusal(part, depth, void)
        if why:
            return part.text, why
    return None


# ---------- manager guard ----------


PYTHON_VALUE_OPTIONS = {"-c", "-m", "-W", "-X", "--check-hash-based-pycs"}


def _after_options(args: list[str], valued: set[str]) -> list[str]:
    """`args` from the first word on that is no option and no value of an option in `valued`; [] behind a -c or -m in
    `valued` (python's): what follows its value are the arguments of that code or module."""
    k = 0
    while k < len(args) and args[k].startswith("-") and args[k] != "-":
        option, _, k = option_at(args, k, valued)
        if option in ("-c", "-m"):
            return []
    return args[k:]


def _manager_words_refusal(words: list[str], depth: int, *, via_xargs: bool = False) -> str | None:
    """Why `words` invokes a mutating `harness-manager` command in a non-manager session, or None."""
    name, args = os.path.basename(words[0]), words[1:]
    if PYTHON.match(name):
        script = _after_options(args, PYTHON_VALUE_OPTIONS)
        if not script or os.path.basename(script[0]) != "harness-manager":
            return None  # another program, whose arguments may name the tool
        name, args = "harness-manager", script[1:]
    if name == "harness-manager":
        if not args:
            if via_xargs:
                return (
                    "harness-manager behind xargs may run mutating subcommands, which may only run "
                    "in the manager chat or the owner's own terminal"
                )
            return None  # bare `harness-manager` (alias for open) is judged by the tool itself
        if args[0] not in MANAGER_PUBLIC_SUBS:
            return (
                f"harness-manager {args[0]} may only run in the manager chat or the owner's own terminal"
            )
        return None
    if name == "find":
        for k, a in enumerate(args):
            if a in ("-exec", "-execdir", "-ok", "-okdir"):
                sub = []
                for b in args[k + 1 :]:
                    if b in (";", "+"):
                        break
                    sub.append(b)
                sub_words = command_words(sub)
                why = _manager_words_refusal(sub_words, depth + 1) if sub_words else None
                if why:
                    return why
        return None
    if name in PACKAGE_TOOLS:
        valued = WRAPPER_VALUES.get(name, set())
        rest = _after_options(args, valued)
        if rest[:1] in (["run"], ["exec"]):
            sub_words = command_words(_after_options(rest[1:], valued))
            return _manager_words_refusal(sub_words, depth + 1, via_xargs=via_xargs) if sub_words else None
        return None
    if name in SHELLS or name == "eval":
        if name == "eval":
            script: str | None = " ".join(args)
        else:
            flags = [
                k
                for k, a in enumerate(args)
                if a.startswith("-") and not a.startswith("--") and "c" in a[1:]
            ]
            script = args[flags[0] + 1] if flags and flags[0] + 1 < len(args) else None
        found = manager_mutation_refusal(script, depth + 1) if script is not None else None
        return found[1] if found else None
    return None


def manager_mutation_refusal(command: str, depth: int = 0) -> tuple[str, str] | None:
    """First simple command in `command` that runs a mutating `harness-manager` subcommand."""
    if depth > MAX_DEPTH:
        return None
    for part in split_command(command):
        words = command_words(part.words)
        if not words:
            continue
        via_xargs = any(os.path.basename(w) == "xargs" for w in part.words)
        why = _manager_words_refusal(words, depth, via_xargs=via_xargs)
        if why:
            return part.text, why
        name, args = os.path.basename(words[0]), words[1:]
        if name in SHELLS and stdin_program(args):
            for body in part.heredocs:
                found = manager_mutation_refusal(body, depth + 1)
                if found:
                    return part.text, found[1]
    return None


# ---------- main ----------


def main() -> int:
    data = read_input()
    if data.get("tool_name") != "Bash":
        return 0
    tool_input = data.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return 0

    agent = data.get("agent_type")
    if is_manager_chat(data):
        _, why = parse_plain_manager_command(command)
        if why is None:
            return 0
        shown = command.strip()
        if len(shown) > MAX_SHOWN:
            shown = shown[: MAX_SHOWN - 1] + "\u2026"
        deny(
            f'Refused "{shown}": {why}. The manager chat may only run one plain '
            "harness-manager command or harness-board show, ready, board or answers at a time."
        )
        return 0

    # Every non-manager session (Claude main, Codex, Gemini, and every subagent including a
    # manager subagent) is denied mutating harness-manager commands.
    mutating = manager_mutation_refusal(command)
    if mutating is not None:
        text, why = mutating
        if len(text) > MAX_SHOWN:
            text = text[: MAX_SHOWN - 1] + "\u2026"
        deny(
            f'Refused "{text}": {why}. Only harness-manager list, show, open and watch '
            "are allowed outside the manager chat and the owner's own terminal."
        )
        return 0

    # A manager subagent (agent_type manager with a non-empty agent_id) stays restricted to
    # one plain allowed command rather than falling through as an unguarded session.
    if is_manager_agent(agent):
        _, why = parse_plain_manager_command(command)
        if why is None:
            return 0
        shown = command.strip()
        if len(shown) > MAX_SHOWN:
            shown = shown[: MAX_SHOWN - 1] + "\u2026"
        deny(
            f'Refused "{shown}": {why}. A manager subagent may only run one plain '
            "reading harness-manager command or harness-board show, ready, board or answers."
        )
        return 0

    if not isinstance(agent, str) or agent not in GUARDED:
        return 0  # the main session, or an agent that may write
    found = refusal(command)
    if found is None:
        return 0
    text, why = found
    if len(text) > MAX_SHOWN:
        text = text[: MAX_SHOWN - 1] + "\u2026"
    role = agent.split(":")[-1]
    rule = f"{SCRATCH_RULE} {why.detail}. " if isinstance(why, ScratchReason) else ""
    reason = (
        f'Refused "{text}": {why}. {rule}The {role} only reads, searches, diffs and runs '
        "tests, so a hook refuses Bash commands that would change files or git state; "
        "describe the change instead of making it."
    )
    deny(reason)
    return 0


if __name__ == "__main__":
    # fail open: a broken guard must never trap the agent
    sys.exit(run_fail_open("readonly_bash.py", main))
