"""The shell walker the two Bash guards, branch_guard.py and readonly_bash.py, split commands
with: `split_command` cuts a command into simple commands (on ;, &&, ||, |, & and newlines,
with marker parts around (...) subshells, and the commands inside $(...), backticks and
<(...) last, each between its own markers), `command_words` finds the command's name behind
assignments, keywords and wrappers, and `stdin_program` says whether a shell or python reads
its program from stdin. See docs/design.md (lib).

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import os
import re

MAX_DEPTH = 8  # how deep substitutions and child shells are followed

SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
WRAPPERS = set(
    "env command builtin exec nohup nice timeout time caffeinate noglob nocorrect xargs".split()
)
WRAPPER_OPTIONS = {  # their options that take the next word
    "env": {"-u", "--unset", "-C", "--chdir", "-P"},
    "exec": {"-a"},
    "nice": {"-n", "--adjustment"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "time": {"-o", "--output", "-f", "--format"},
    "caffeinate": {"-t", "-w"},
    "xargs": set(
        "-a --arg-file -d --delimiter -E -I -J -L -n --max-args -P --max-procs -R -S -s --max-chars".split()
    ),
}
KEYWORDS = set("! { } if then elif else fi do done while until time".split())
GIT_VALUE_OPTIONS = set("-C -c --git-dir --work-tree --namespace --config-env".split())

ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
NUMBER = re.compile(r"\d+(\.\d+)?[smhd]?$")
PYTHON = re.compile(r"python[0-9.]*$")
SED_IN_PLACE = re.compile(r"-[nrsuzE]*i|--in-place(=|$)")
HEREDOC_START = re.compile(r"""<<(-?)[ \t]*((?:\\.|'[^']*'|"[^"]*"|[^\s;|&()<>'"\\])+)""", re.S)
ANSI_QUOTED = re.compile(r"\$'((?:[^'\\]|\\.)*)'?", re.S)  # $'...'
ANSI_ESCAPE = re.compile(
    r"\\(?:x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})|([0-7]{1,3})|(.))", re.S
)
ANSI_LETTERS = dict(zip("nrtabeEfv", "\n\r\t\a\b\x1b\x1b\f\v"))
REDIRECT = re.compile(r"&>>|&>|>>|>\||>&|>|<<<|<<-|<<|<>|<&|<")
REDIRECTS = {
    "&>>": "out",
    "&>": "out",
    ">>": "out",
    ">|": "out",
    ">": "out",
    ">&": "dup",
    "<<<": "in",
    "<<-": "heredoc-",
    "<<": "heredoc",
    "<>": "out",
    "<&": "in",
    "<": "in",
}


class Part:
    """One simple command: its words without quotes, where its output goes, the words its
    input redirections name (`inputs`: after <, <& and <<<), the bodies of its heredocs,
    its text as written and the operator after it (;, &&, ||, |, &, or "" at a newline
    or the end). A marker part, with no words, opens ("(") or closes
    (")") a subshell. `lead` is the operators written between it and the last part
    before it that holds anything, joined, a newline adding none: "" first in the
    command or on a new line, "&&" after `true &&` and a newline, "(" first in a
    subshell, ")&&" after a subshell and &&. A part split_command leaves out (an
    arithmetic command, one that only redirects input) holds something; blanks, a
    comment or a line continuation alone do not."""

    def __init__(self, marker: str = "") -> None:
        self.words: list[str] = []
        self.targets: list[str] = []
        self.inputs: list[str] = []
        self.heredocs: list[str] = []
        self.text = ""
        self.sep = ""
        self.lead = ""
        self.marker = marker
        self.end = -1  # where it ends in the command, -1 inside a substitution


def closing(text: str, i: int, shell: int = 0) -> int:
    """Index of the ")" that closes the "(" at text[i], or len(text); quotes skipped. With `shell` the text is a
    command's: comments and heredocs are skipped too, and what stands in a substitution within double quotes, that
    many deep."""
    depth, quote, j = 0, "", i
    bodies: list[re.Pattern] = []  # the end of each heredoc whose body follows this line
    while j < len(text):
        ch = text[j]
        if quote:
            if ch == "\\" and quote != "'":
                j += 1
            elif ch == quote[-1]:
                quote = ""
            elif shell and quote == '"' and text.startswith("$(", j):
                j = closing(text, j + 1, 0 if text.startswith("$((", j) else shell - 1)
        elif ch == "\\":
            j += 1
        elif text.startswith("$'", j):
            quote = "$'"
            j += 1
        elif ch in "'\"":
            quote = ch
        elif shell and text.startswith(("$((", "(("), j) and j > i:  # arithmetic, where << is a shift
            j = closing(text, j + (ch == "$"))
        elif shell and ch == "#" and text[j - 1] in " \t\n;|&(":
            j = text.find("\n", j)
            if j < 0:
                break
            continue
        elif shell and text.startswith("<<<", j):
            j += 2
        elif shell and (heredoc := HEREDOC_START.match(text, j)):
            end = re.escape(re.sub(r"\\(.)|['\"]", r"\1", heredoc.group(2)))
            bodies.append(re.compile(("^\t*" if heredoc.group(1) else "^") + end + r"(?=\)|$)", re.M))
            j = heredoc.end() - 1
        elif ch == "\n" and bodies:
            for body in bodies:
                found = body.search(text, j + 1)
                j = found.end() if found else j
            bodies = []
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return len(text)


def substitution(text: str, i: int, nested: list[str]) -> int:
    """Keeps the command inside the $(...) or `...` at text[i]; returns the index after it.
    Arithmetic, $((...)), holds no command."""
    if text.startswith("$((", i):
        return closing(text, i + 1) + 1
    if text[i] == "`":
        j = text.find("`", i + 1)
        j = len(text) if j < 0 else j
        nested.append(text[i + 1 : j])
        return j + 1
    j = closing(text, i + 1, MAX_DEPTH)
    nested.append(text[i + 2 : j])
    return j + 1


def unescaped(quoted: re.Match) -> str:
    """What stands in the $'...' that ANSI_QUOTED found, its escapes read as zsh reads them."""

    def character(escape: re.Match) -> str:
        *hexadecimal, octal, other = escape.groups()
        digits = next(filter(None, hexadecimal), None)
        if not digits and not octal:
            return ANSI_LETTERS.get(other, other)
        code = int(digits, 16) if digits else int(octal, 8)
        return chr(code) if code <= 0x10FFFF else ""

    return ANSI_ESCAPE.sub(character, quoted.group(1)).partition("\0")[0]


def split_command(command: str, depth: int = 0) -> list[Part]:
    """The simple commands in `command`, with marker parts around subshells; those inside
    substitutions come last, each in its own subshell."""
    parts: list[Part] = []
    nested: list[str] = []
    heredocs: list[tuple[str, bool, Part]] = []
    part, start = Part(), 0
    word: str | None = None
    redirect = ""  # what the next word is: "out", "dup", "in", "heredoc" or "heredoc-"
    lead = ""  # the operators since the last part that holds anything (Part.lead)
    i, n = 0, len(command)

    def end_word() -> None:
        nonlocal word, redirect
        if word is None:
            return
        if redirect == "out" or (
            redirect == "dup" and not (word.isdigit() or word == "-")
        ):
            part.targets.append(word)
        elif redirect.startswith("heredoc"):
            heredocs.append((word, redirect == "heredoc-", part))
        elif redirect == "in":
            part.inputs.append(word)
        elif not redirect:
            part.words.append(word)
        word, redirect = None, ""

    def end_part(end: int, op: str = "") -> None:
        nonlocal part, start, redirect, lead
        end_word()
        if redirect in ("out", "dup"):
            part.targets.append("")  # a redirection with no target
        redirect = ""
        raw = command[start:end]
        part.text = raw.strip()
        part.sep = op
        part.lead = lead
        part.end = end
        if part.words or part.targets:
            parts.append(part)
        # blanks, a comment, line continuations; from the raw text, as a strip
        # would cut the newline of a trailing continuation (#357)
        bare = raw.replace("\\\n", "").strip()[:1] in ("", "#")
        lead = op if part.words or part.targets or not bare else lead + op
        part, start = Part(), end + max(len(op), 1)

    while i < n:
        c = command[i]
        if c in " \t\r":
            end_word()
            i += 1
        elif c == "\n":
            end_part(i)
            i += 1
            for delimiter, tabs, owner in heredocs:  # their bodies follow this line
                body = []
                while i < n:
                    j = command.find("\n", i)
                    j = n if j < 0 else j
                    line, i = command[i:j], j + 1
                    if (line.lstrip("\t") if tabs else line) == delimiter:
                        break
                    body.append(line)
                owner.heredocs.append("\n".join(body))
            heredocs.clear()
            start = i
        elif c == "#" and word is None:
            j = command.find("\n", i)
            i = n if j < 0 else j
        elif c == "\\":
            if command[i + 1 : i + 2] != "\n":
                word = (word or "") + command[i + 1 : i + 2]
            i += 2
        elif command.startswith("$'", i):
            quoted = ANSI_QUOTED.match(command, i)
            word = (word or "") + unescaped(quoted)
            i += len(quoted.group(0))
        elif c == "'":
            j = command.find("'", i + 1)
            j = n if j < 0 else j
            word = (word or "") + command[i + 1 : j]
            i = j + 1
        elif c == '"':
            j, buf = i + 1, []
            while j < n and command[j] != '"':
                if command[j] == "\\" and j + 1 < n:
                    if command[j + 1] in '"\\$`':
                        buf.append(command[j + 1])
                    elif command[j + 1] != "\n":
                        buf.append(command[j : j + 2])
                    j += 2
                elif command[j] == "`" or command.startswith("$(", j):
                    k = substitution(command, j, nested)
                    buf.append(command[j:k])
                    j = k
                else:
                    buf.append(command[j])
                    j += 1
            word = (word or "") + "".join(buf)
            i = j + 1
        elif c == "`" or command.startswith("$(", i):
            k = substitution(command, i, nested)
            word = (word or "") + command[i:k]
            i = k
        elif command.startswith("((", i) and word is None:  # arithmetic, no command
            i = closing(command, i) + 1
        elif c in "<>" and command.startswith("(", i + 1):  # process substitution
            end_word()
            k = closing(command, i + 1, MAX_DEPTH)
            nested.append(command[i + 2 : k])
            i = k + 1
        elif c in "<>" or command.startswith("&>", i):
            if word is not None and word.isdigit() and c != "&":
                word = None  # a file descriptor number, as in 2>
            end_word()
            op = REDIRECT.match(command, i).group(0)
            redirect = REDIRECTS[op]
            i += len(op)
        elif c in ";|&()":
            op = command[i : i + 2] if command.startswith(("&&", "||"), i) else c
            end_part(i, op)
            i += len(op)
            if c in "()":
                parts.append(Part(marker=c))
        else:
            word = (word or "") + c
            i += 1
    end_part(n)
    if depth < MAX_DEPTH:
        for inner in nested:
            parts.append(Part(marker="("))
            for each in split_command(inner, depth + 1):
                each.end = -1
                parts.append(each)
            parts.append(Part(marker=")"))
    return parts


def option_at(words: list[str], k: int, valued: set) -> tuple[str, str, int]:
    """The name and the value of the wrapper's option at words[k], and where the next word stands. Of short ones in one
    word (-0I) it is the first in `valued`, whose value is the rest of the word or else the next one."""
    word = words[k]
    if word.startswith("--"):
        name, glued, value = word.partition("=")
    else:
        at = next((j for j in range(1, len(word)) if "-" + word[j] in valued), len(word))
        name, glued, value = "-" + word[at : at + 1], word[at + 1 :], word[at + 1 :]
    if name in valued and not glued:
        return name, "".join(words[k + 1 : k + 2]), k + 2
    return name, value, k + 1


def wrapped(words: list[str]) -> tuple[int, list[str]]:
    """Where the command's name stands in `words`, behind assignments, keywords and wrappers, and the folders that each
    `env -C` before it moves the command to, one after the other."""
    k, folders = 0, []
    while k < len(words):
        w, name = words[k], os.path.basename(words[k])
        if ASSIGNMENT.match(w) or (w in KEYWORDS and w not in WRAPPERS):  # time is both, and may take options
            k += 1
        elif name in WRAPPERS:
            valued, moves = WRAPPER_OPTIONS.get(name, set()), []
            k += 1
            while k < len(words):
                if words[k].startswith("-"):
                    option, value, k = option_at(words, k, valued)
                    moves += [value] if option in ("-C", "--chdir") else []
                elif ASSIGNMENT.match(words[k]) or NUMBER.match(words[k]):
                    k += 1
                else:
                    break
            folders += moves[-1:]
        else:
            break
    return k, folders


def command_words(words: list[str]) -> list[str]:
    """`words` from the command's name on: assignments, keywords and wrappers skipped."""
    return words[wrapped(words)[0] :]


def stdin_program(args: list[str]) -> bool:
    """True when a shell or python given `args` reads its program from stdin."""
    for a in args:
        if a == "-":
            return True
        if not a.startswith("-") or a.startswith(("-c", "-m")):
            return False
    return True
