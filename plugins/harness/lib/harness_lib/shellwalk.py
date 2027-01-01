"""The shell walker the two Bash guards, branch_guard.py and readonly_bash.py, split commands
with: `split_command` cuts a command into simple commands (on ;, &&, ||, |, & and newlines,
with marker parts around (...) subshells, and the commands inside $(...), backticks and
<(...) last, each between its own markers), `command_words` finds the command's name behind
assignments, keywords and wrappers, and `stdin_program` says whether a shell or python reads
its program from stdin. See docs/design.md (lib).

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import copy
import os
import re
import shlex

MAX_DEPTH = 8  # how deep substitutions and child shells are followed

MANAGER_AGENTS = {"harness:manager", "manager"}
MANAGER_BOARD_READS = {"show", "ready", "board", "answers"}
MANAGER_PUBLIC_SUBS = {"list", "show", "open", "watch"}

SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
WRAPPERS = set(
    "env command builtin exec nohup nice timeout time caffeinate noglob nocorrect coproc xargs".split()
)
WRAPPER_OPTIONS = {  # their options that take the next word
    "env": {"-u", "--unset", "-C", "--chdir", "-P", "-S", "--split-string"},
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
# A $ or $+ that zsh 5.9 leaves as it is, by what follows, bare or in double quotes; any other may expand.
LITERAL_DOLLAR = re.compile(r"""\$\+?(?=[ \t\n,./:%'"\]});<>&|\\]|\Z)""")
DOLLAR_NAME = re.compile(r"\$(?:[=~^+#]*\w+|.?)", re.S)  # $name, $1 or $=name, else $ and a character: $?
HEREDOC_START = re.compile(r"""(?<!<)<<(-?)[ \t]*((?:\\.|'[^']*'|"[^"]*"|[^\s;|&()<>'"\\])+)""", re.S)
HASH_IN_PATTERN = re.compile(r"(?<=\()#[^\s'\"]*\)")  # (#i), (#) or (#|x), no comment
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


def after_bodies(text: str, j: int, ends: list[re.Pattern]) -> tuple[int, bool]:
    """Index after the heredoc bodies that begin behind the newline at text[j], and whether each has its end; the shell
    runs no text where one has none, so from that one on they are read like the rest, without further heredocs."""
    for end in ends:
        found = end.search(text, j + 1)
        if not found:
            return j, False
        j = found.end()
    return j, True


def closing(text: str, i: int, shell: int = 0) -> int:
    """Index of the ")" that closes the "(" at text[i], or of the "}" for the "{" of a ${...}, or len(text); quotes
    skipped. With `shell` the text is a command's: comments and heredocs are skipped too, and what stands in a ${...},
    or in a substitution within that or within double quotes, that many deep."""
    braces, depth, quote, j = text[i] == "{", 0, "", i
    comments = heredocs = shell and not braces
    bodies: list[re.Pattern] = []  # the end of each heredoc whose body follows this line
    while j < len(text):
        ch = text[j]
        if quote:
            if ch == "\\" and quote != "'":
                j += 1
            elif ch == quote[-1]:
                quote = ""
            elif shell and quote == '"' and text.startswith("$$", j):
                j += 1
            elif shell and quote == '"' and text.startswith("$(", j):
                j = closing(text, j + 1, 0 if text.startswith("$((", j) and arithmetic(text, j + 1) else shell - 1)
        elif ch == "\\":
            j += 1
        elif text.startswith("$$", j):
            j += 1
        elif text.startswith("$'", j):
            quote = "$'"
            j += 1
        elif ch in "'\"":
            quote = ch
        elif shell and text.startswith("${", j) or braces and text.startswith("$(", j):
            j = closing(text, j + 1, 0 if text.startswith("$((", j) and arithmetic(text, j + 1) else max(shell - 1, 0))
        elif comments and text.startswith(("$((", "(("), j) and j > i and arithmetic(text, j + (ch == "$")):
            j = closing(text, j + (ch == "$"))
        elif (
            comments and ch == "#" and text[j - 1] in " \t\n;|&(" and text[j - 2 : j - 1] != "\\"
            and not HASH_IN_PATTERN.match(text, j)
        ):
            j = text.find("\n", j)
            if j < 0:
                break
            continue
        elif heredocs and (heredoc := HEREDOC_START.match(text, j)):
            end = re.escape(re.sub(r"\\(.)|['\"]", r"\1", heredoc.group(2)))
            bodies.append(re.compile(("^\t*" if heredoc.group(1) else "^") + end + r"(?=\)|$)", re.M))
            j = heredoc.end() - 1
        elif ch == "\n" and bodies:
            j, heredocs = after_bodies(text, j, bodies)
            bodies = []
            continue
        elif j == i or ch == "(" and not braces:
            depth += 1
        elif ch == ("}" if braces else ")"):
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return len(text)


def arithmetic(text: str, i: int) -> bool:
    """Whether the brackets of the ((...)) at text[i] close together; else it holds commands, as ((a); b) does."""
    k = closing(text, i + 1)
    return k == len(text) or text[k + 1 : k + 2] == ")"


def substitution(text: str, i: int, nested: list[str]) -> int:
    """Keeps the command inside the $(...) or `...` at text[i]; returns the index after it.
    Arithmetic, $((...)), holds no command."""
    if text.startswith("$((", i) and arithmetic(text, i + 1):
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
    """The text of the $'...' that ANSI_QUOTED found, its escapes read as zsh reads them, their bytes as UTF-8. With an
    escape or a character that is not read here it stays as written behind its "$", which a guard cannot know."""

    def character(escape: re.Match) -> str:
        byte, short, long, octal, letter = escape.groups()
        code = ord(letter) if letter else int(octal, 8) if octal else int(byte or short or long, 16)
        if not code or letter in ("x", "u", "U", "c", "C", "M"):  # NUL (\x alone too) ends an argument
            raise ValueError
        if letter:
            return ANSI_LETTERS.get(letter, letter)
        return chr(code if short or long or code < 0x80 else 0xDC00 + code)  # a byte as surrogateescape has it

    try:
        text = ANSI_ESCAPE.sub(character, quoted.group(1))
        return text.encode("utf-8", "surrogateescape").decode("utf-8", "surrogateescape")
    except (ValueError, OverflowError):
        return "$" + quoted.group(1)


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
    braces = 0  # the ${ that are open: a blank or an operator in them is the word's own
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
        if braces and c in " \t\r\n;|&()<>}":
            braces -= c == "}"
            word = (word or "") + c
            i += 1
        elif command.startswith("$$", i):
            word = (word or "") + "$$"
            i += 2
        elif command.startswith("${", i):
            braces += 1
            word = (word or "") + "${"
            i += 2
        elif c in " \t\r":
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
        elif c == "#" and word is None and not HASH_IN_PATTERN.match(command, i):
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
                elif command.startswith("$$", j):
                    buf.append("$$")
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
        elif command.startswith("((", i) and word is None and arithmetic(command, i):  # no command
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


def split_env_value(value: str) -> list[str]:
    """Words inside an `env -S`/`--split-string` value, falling back to plain whitespace on broken quotes."""
    try:
        return shlex.split(value)
    except ValueError:
        return value.split()


def unwrap(words: list[str]) -> tuple[list[str], list[str], int]:
    """(words from the command's name on, `env -C` folders, wrapper prefix length in `words`).
    `env -S`/`--split-string` splits its string in place (up to MAX_DEPTH times) so every consumer sees the command."""
    cur = [(w, idx) for idx, w in enumerate(words)]
    k, folders, splits = 0, [], 0
    while k < len(cur):
        w, _ = cur[k]
        name = os.path.basename(w)
        if ASSIGNMENT.match(w) or (w in KEYWORDS and w not in WRAPPERS):  # time is both, and may take options
            k += 1
        elif name in WRAPPERS:
            valued, moves = WRAPPER_OPTIONS.get(name, set()), []
            k += 1
            while k < len(cur):
                w, _ = cur[k]
                if w.startswith("-"):
                    option, value, next_k = option_at([x for x, _ in cur], k, valued)
                    if name == "env" and option in ("-S", "--split-string") and splits < MAX_DEPTH:
                        splits += 1
                        after = cur[min(next_k, len(cur)) - 1][1] + 1
                        cur[k:next_k] = [(part, after) for part in split_env_value(value)]
                        continue
                    moves += [value] if option in ("-C", "--chdir") else []
                    k = next_k
                elif ASSIGNMENT.match(w) or NUMBER.match(w):
                    k += 1
                else:
                    break
            folders += moves[-1:]
        else:
            break
    prefix = cur[k][1] if k < len(cur) else len(words)
    return (prefix, folders), [w for w, _ in cur[k:]], [w for w, _ in cur[:k]]


def wrapped(words: list[str]) -> tuple[int, list[str]]:
    """Where the command's name stands in `words` (the wrapper prefix length), behind assignments, keywords and
    wrappers, and the folders that each `env -C` before it moves the command to, one after the other."""
    return unwrap(words)[0]


def command_words(words: list[str]) -> list[str]:
    """`words` from the command's name on: assignments, keywords and wrappers (including `env -S`) skipped."""
    return unwrap(words)[1]


def redirected(part: Part, path) -> Part:
    """A copy of `part` whose output goes to path(target) for each of its targets."""
    copied = copy.copy(part)
    copied.targets = [path(target) for target in part.targets]
    return copied


def stdin_program(args: list[str]) -> bool:
    """True when a shell or python given `args` reads its program from stdin."""
    for a in args:
        if a == "-":
            return True
        if not a.startswith("-") or a.startswith(("-c", "-m")):
            return False
    return True


def is_manager_agent(agent_type: object) -> bool:
    """True when `agent_type` names the manager agent (plugin-qualified or bare)."""
    return isinstance(agent_type, str) and agent_type in MANAGER_AGENTS


def is_manager_chat(data: dict) -> bool:
    """True for the interactive manager chat (`agent_type` is manager with no `agent_id`)."""
    agent_id = data.get("agent_id")
    has_id = isinstance(agent_id, str) and bool(agent_id.strip())
    return is_manager_agent(data.get("agent_type")) and not has_id


def dollar_refusal(text: str, i: int) -> str | None:
    """Why the `$` at text[i], unescaped and outside single quotes, is refused, naming what zsh would expand; None for
    one that LITERAL_DOLLAR knows zsh leaves as it is."""
    if LITERAL_DOLLAR.match(text, i):
        return None
    if text.startswith("$[", i):
        return f"arithmetic expansion {text[i : i + 40]!r} is not allowed"
    if text.startswith(("$(", "${"), i):
        kind = "command substitution" if text[i + 1] == "(" else "expansion"
        if text.startswith("$((", i):
            kind = "arithmetic expansion"
        return f"{kind} {text[i : closing(text, i + 1, MAX_DEPTH) + 1][:60]!r} is not allowed"
    return f"expansion {DOLLAR_NAME.match(text, i).group()[:60]!r} is not allowed outside single quotes"


def parse_plain_manager_command(command: str) -> tuple[list[str] | None, str | None]:
    """Strict quote-aware parser for one plain command allowed in the manager chat:
    `harness-manager` with any words, or `harness-board` whose first argument is one of
    `show`, `ready`, `board`, `answers`. Allows literal shell punctuation, backticks and `$`
    inside single quotes (and escaped backticks and `$` inside double quotes), and rejects
    any second command, pipe, subshell, brace group/expansion, redirection, substitution,
    other `$` that zsh may expand, leading assignment, wrapper/keyword, or disallowed
    binary/subcommand.

    Returns `(words, None)` when allowed, else `(None, reason)` naming the rejected part.
    """
    text = command.strip(" \t")
    if not text:
        return None, "empty command is not allowed"
    words: list[str] = []
    buf: list[str] | None = None
    i, n = 0, len(text)

    def flush() -> None:
        nonlocal buf
        if buf is not None:
            words.append("".join(buf))
            buf = None

    while i < n:
        c = text[i]
        if c in " \t":
            flush()
            i += 1
        elif c == "\r":
            return None, "carriage return is not allowed"
        elif c == "\n":
            rest = text[i + 1 :].strip()[:60]
            if rest:
                return None, f"newline / second command {rest!r} is not allowed"
            return None, "newline is not allowed"
        elif c == "#" and buf is None:
            return None, f"comment {text[i : i + 40]!r} is not allowed"
        elif c == "'":
            if buf is None:
                buf = []
            j = text.find("'", i + 1)
            if j < 0:
                return None, "unclosed single quote is not allowed"
            buf.append(text[i + 1 : j])
            i = j + 1
        elif text.startswith("$'", i):
            if buf is None:
                buf = []
            j = i + 2
            while j < n and text[j] != "'":
                if text[j] == "\\":
                    if j + 1 >= n:
                        return None, "unclosed $'...' quote is not allowed"
                    j += 2
                else:
                    j += 1
            if j >= n:
                return None, "unclosed $'...' quote is not allowed"
            buf.append(unescaped(ANSI_QUOTED.match(text, i)))
            i = j + 1
        elif c == '"':
            if buf is None:
                buf = []
            j = i + 1
            while j < n and text[j] != '"':
                if text[j] == "\\":
                    if j + 1 >= n:
                        return None, "unclosed double quote is not allowed"
                    nxt = text[j + 1]
                    if nxt == "\n":
                        return None, "line continuation is not allowed"
                    buf.append(nxt if nxt in '"\\$`' else text[j : j + 2])
                    j += 2
                elif text[j] == "`":
                    end = text.find("`", j + 1)
                    snippet = text[j : (end + 1 if end >= 0 else n)][:60]
                    return None, f"command substitution {snippet!r} is not allowed"
                elif text[j] == "$" and (why := dollar_refusal(text, j)):
                    return None, why
                else:
                    buf.append(text[j])
                    j += 1
            if j >= n:
                return None, "unclosed double quote is not allowed"
            i = j + 1
        elif c == "\\":
            if i + 1 >= n:
                return None, "trailing backslash is not allowed"
            if text[i + 1] == "\n":
                return None, "line continuation is not allowed"
            if buf is None:
                buf = []
            buf.append(text[i + 1])
            i += 2
        elif c == "`":
            end = text.find("`", i + 1)
            snippet = text[i : (end + 1 if end >= 0 else n)][:60]
            return None, f"command substitution {snippet!r} is not allowed"
        elif c == "$" and (why := dollar_refusal(text, i)):
            return None, why
        elif c in "<>" and text.startswith("(", i + 1):
            end = closing(text, i + 1, MAX_DEPTH)
            snippet = text[i : min(end + 1, n)][:60]
            return None, f"process substitution {snippet!r} is not allowed"
        elif c in "<>" or text.startswith("&>", i):
            op = REDIRECT.match(text, i).group(0)
            fd_prefix = "".join(buf) if buf is not None and "".join(buf).isdigit() and c != "&" else ""
            after = text[i + len(op) :].lstrip(" \t")
            target_tok = after.split()[0][:40] if after.split() else ""
            if op in ("<<", "<<-"):
                return None, f"heredoc redirection {fd_prefix}{op}{target_tok} is not allowed"
            if op in (">&", "<&"):
                return None, f"redirection {fd_prefix}{op}{target_tok} is not allowed"
            shown = f"{fd_prefix}{op} {target_tok}".rstrip()
            return None, f"redirection {shown} is not allowed"
        elif text.startswith(("&&", "||"), i):
            op = text[i : i + 2]
            rest = text[i + 2 :].strip()[:60]
            return None, f"second command after {op} ({rest!r}) is not allowed"
        elif c == ";":
            rest = text[i + 1 :].strip()[:60]
            return None, f"second command after ; ({rest!r}) is not allowed"
        elif c == "&":
            rest = text[i + 1 :].strip()[:60]
            detail = f" ({rest!r})" if rest else ""
            return None, f"background / second command operator &{detail} is not allowed"
        elif c == "|":
            rest = text[i + 1 :].strip()[:60]
            return None, f"pipe | to {rest!r} is not allowed"
        elif c in "()":
            return None, f"subshell operator {c!r} is not allowed"
        elif c in "{}":
            return None, f"brace group / expansion {c!r} is not allowed"
        else:
            if buf is None:
                buf = []
            buf.append(c)
            i += 1
    flush()
    if not words:
        return None, "empty command is not allowed"
    first = words[0]
    if ASSIGNMENT.match(first):
        return None, f"leading assignment {first!r} is not allowed"
    if first in WRAPPERS or os.path.basename(first) in WRAPPERS:
        return None, f"wrapper {first!r} is not allowed"
    if first in KEYWORDS:
        return None, f"shell keyword {first!r} is not allowed"
    if first == "harness-manager":
        return words, None
    if first == "harness-board":
        if len(words) < 2:
            return None, "harness-board requires one of: show, ready, board, answers"
        if words[1] not in MANAGER_BOARD_READS:
            return (
                None,
                f"harness-board {words[1]} is not allowed; only show, ready, board and answers are allowed",
            )
        return words, None
    return None, f"command {first!r} is not allowed"
