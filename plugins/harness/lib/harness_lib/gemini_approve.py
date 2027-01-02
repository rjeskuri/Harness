"""What saves the owner a prompt in agy (#993). gemini_pretool.py loads this only for a call that may need it:
`approvable`, whether a command may leave the sandbox unasked, and `temporary`, whether all it removes is temporary.

An approval skips the owner, a missing one costs a prompt. So both say yes only to what they read for sure, and no to
any form they do not know; an error is a no as well (gemini_pretool.py). See docs/design.md (Gemini driver). The two
guards that read commands for it lie in hooks/, which is on sys.path in that hook alone.
"""

from __future__ import annotations

import functools
import os
import re
import shutil

import backup_gate as gate
import branch_guard as guard
from harness_lib import perms_sync, prompt_log
from harness_lib.paths import canonical_path
from harness_lib.shellwalk import KEYWORDS

# Text the walker leaves out or may read otherwise than a shell: backquotes, arithmetic, ${...} beyond a plain default or
# cut, a heredoc's end word with a $.
UNREADABLE = re.compile(r"`|\$\(\(|\$\[|\$\{(?!\w+(?:\}|:-|[%#]))|(?:^|[\s;&|!{(])\(\(|<<-?\s*\$", re.M)
UNKNOWN = re.compile(r"[$`*?[]|\{[^{}]*(?:,|\.\.)[^{}]*\}")  # a word the shell may turn into others
EXPANDED = {"cmd_subst", "var_expand", "brace_expand", "unclosed_quote"}
# What may stand before a command beside keywords and assignments: wrappers by their bare name, a time limit.
WRAPPER = re.compile(r"command|builtin|exec|nohup|nice|timeout|env|caffeinate|noglob|nocorrect|-[dimsuvV]+"
                     r"|\d+(?:\.\d+)?[smhd]?")
ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)\+?=(.*)", re.S)
# Names of variables that may choose what a program runs or loads. One that begins like a tool, a language or a shell
# belongs to it, one that ends in a word for a program, its options or where it looks says so itself, and a few do
# neither. Three of Python's are in daily use and start nothing.
CHOOSER = re.compile(
    r"(?!PYTHON(?:PATH|UNBUFFERED|DONTWRITEBYTECODE)$)(?:"
    r"(?:BASH|ZSH|DYLD|LESS|PY|NODE|NPM|MAKE|CMAKE|CARGO|RUST|PERL|RUBY|JAVA|DOCKER|KUBE|CLOUDSDK|AZURE|CLAUDE|CODEX"
    r"|GEMINI|HARNESS|HOMEBREW|ELECTRON)\w*"
    r"|(?:LD|GIT|GH|GITHUB|SSH|SUDO|RSYNC|UV|PIP|YARN|PNPM|BUN|DENO|NVM|ASDF|MISE|CONDA|COMPOSE|TF|AWS|GOOGLE|XDG|AGY"
    r"|CMUX|ANTHROPIC|OPENAI)_\w*"
    r"|\w*(?:PATH|HOME|SHELL|PAGER|EDITOR|BROWSER|COMMAND|CMD|EXEC|BIN|PROGRAM|WRAPPER|LAUNCHER|ASKPASS|RSH|ENV|INIT"
    r"|STARTUP|CONF|CONFIG|OPT|OPTION|ARG|FLAG|LIB|PRELOAD|PLUGIN|MODULE|HOOK|PROXY|PWD)S?"
    r"|\w*(?:CONFIG_|PYTHON)\w*|\w+(?<!S)RC|IFS|PS\d|PROMPT\w*|VISUAL|ZDOTDIR|ARGV0?|CC|CXX)", re.I)
BRACELESS = re.compile(r"\$[=~^+#]*([A-Za-z_]\w*|\d)")  # $X, or zsh's $=X
# What the shell puts in place of a variable, whole: not ${X%a}, ${X}[2] or zsh's ${X}:t, which cut a part out of it, nor
# $_, the last word of the command before. The $ of bash's $"..." leaves nothing.
VARIABLE = re.compile(r"\$(?:\{(?!_\})\w+(?::-([^{}]*))?\}(?!\[|:[A-Za-z&])|[@*!?#$-]|(?=\w))")
# uv run or npx with a program that the shell only knows when it runs. An option before it may take the next word, but for
# --no-...; what follows -c is a text.
UNSEEN = re.compile(r"(?:^| )(?:run|npx)(?: --no-\S+| -(?!c |-no-)\S+(?: [^-\s]\S*)?)* [^-\s]*[$`*?[{]")
BUILTINS = {"cd", "pushd", "popd", "pwd", "true", "false", ":", "test", "[", "exit", "printf"}
SHELL_OPTION = re.compile(r"[-+](?=.)[efluvxn]*c?[efluvxn]*o?")
OPTION_NAMES = {"pipefail", "errexit", "nounset", "xtrace"}
SSH_OPTION = re.compile(r"(?:BatchMode|Connect(?:Timeout|ionAttempts)|StrictHostKeyChecking|UserKnownHostsFile|Port|User"
                        r"|ServerAlive(?:Interval|CountMax)|Identit(?:iesOnly|yFile)|LogLevel|RequestTTY)[=\s].*", re.I)
PUSH_WORD = re.compile(r"-[unqv]+|--(?:set-upstream|tags|dry-run|quiet|verbose|progress)|[^-+:$`*?[{][^$`*?[{]*")
# Words of allowed programs that make them start a program or delete, or may do so (a variable among find's, a
# substitution among rsync's).
ACTS = {
    "find": re.compile(r"-(?:exec|ok|delete|fprint|fls)|.*\$", re.S),
    "rsync": re.compile(r"-[^-]*e|--(?:rs|de|rem)|\$\("),
    "git": re.compile(r"--(?:exe|ext-|upl|rece|conf|open)|-[xO]|(?:config|run|foreach)$"),
    "gcloud": re.compile(r"--(?:ssh|scp)-flag|--$"),
    "gh": re.compile(r".*delete", re.I | re.S),
    "az": re.compile(r".*delete", re.I | re.S),
}
# A word the shell may turn into several, options too: a substitution or a brace list begins it or ends an option's name.
SEVERAL = re.compile(r"(?:-[^=\s]*)?(?:\$\(|\{)")
# The worst these can be for git: what backup_gate.git_form takes for destroying, and "$", a word nobody knows.
WORST = ["drop", "$", "--hard", "--force", "--delete"]
ROOT_OR_REMOVER = {"sudo", "doas", "su"} | gate.REMOVERS
FOREIGN = ("claude-", "cc-daemon-")  # folders in /tmp that belong to another tool's running session
MAX_ENTRIES = 20_000  # a bigger folder is not searched for repositories, so it is not surely temporary


def program(word: str) -> str:
    return os.path.basename(word).lstrip("!=").casefold()  # zsh reads =sudo as the path of sudo


# ---------- what the owner is asked about, wherever it stands ----------


def nested(parts, outer: str = "", depth: int = 0):
    """`parts`, and those of each word that may be a command line itself (of zsh -c, ssh, --command=) and each heredoc."""
    if depth > guard.MAX_DEPTH:
        raise ValueError("a command nested too deep to read")
    for part in parts:
        yield part
        words = {w for word in part.words for w in (word, word.partition("=")[2]) if re.search(r"\s", w)}
        for text in [*part.heredocs, *(words - {outer})]:
            yield from nested(guard.split_command(text), text, depth + 1)


def command_lines(parts):
    """Every list of words in `parts` that may run as a command, on this Mac or another: each part from each of its words
    on, so what sudo, docker exec, uv or a second ssh starts is found without knowing their options. xargs adds words
    unseen."""
    for part in nested(parts):
        words = [*part.words, "$"] if any(program(w) == "xargs" for w in part.words) else part.words
        for k in range(len(words)):
            yield words[k:]


def readings(args, depth: int = 3):
    """The words, `depth` at most, that may name the subcommand in `args`: the word after an option is read both as the
    option's value and as a word of its own."""
    k = 0
    while k < len(args) and args[k].startswith("-"):
        k += 1
        if k < len(args) and not args[k].startswith("-") and "=" not in args[k - 1]:
            yield from readings(args[k + 1 :], depth)
    if k == len(args) or not depth:
        yield ()
        return
    for rest in readings(args[k + 1 :], depth - 1):
        yield (args[k], *rest)


def falls_under(rule, name, read, args) -> bool:
    """Whether the ask or deny `rule` may match: its subcommand is `read`, a word unknown before expansion standing for
    any, and its options are somewhere in `args`."""
    if program(rule[0]) != name:
        return False
    wanted = [word for word in rule[1:] if not word.startswith("-")]
    for word, want in zip(read, wanted):
        if UNKNOWN.search(word):
            return True
        if word != want:
            return False
    return len(read) >= len(wanted) and all(a in args for a in rule[1:] if a.startswith("-"))


def owner_asked(command: str, strict) -> bool:
    """Whether anything in `command` is for the owner to approve: an ask or deny rule, or prompt_log's ask-first check."""
    asks = functools.lru_cache(maxsize=None)(prompt_log.is_ask_first)
    if asks(command):
        return True
    for words in command_lines(guard.split_command(command)):
        name, args = program(words[0]), words[1:]
        if asks(name) or asks(" ".join(words)):
            return True
        if name == "git":
            _, sub, rest = guard.git_split(args, None)
            if sub == "push" and not all(PUSH_WORD.fullmatch(word) for word in rest):
                return True  # a force push has many spellings, so an option or refspec not known here counts as one
            args = [sub, *rest]
        args = args[:8]  # a subcommand stands early, and this bounds the readings
        for read in readings(args):
            # The worst an unknown word can be: every ask-first pattern with a verb knows this one.
            plain = ["delete" if UNKNOWN.search(word) else word for word in read]
            if plain != args[: len(plain)] and asks(" ".join([name, *plain])):
                return True
            if any(falls_under(rule, name, read, words) for rule in strict):
                return True
    return False


# ---------- what a variable may carry ----------


def completes(word: str) -> bool:
    """Whether a variable in `word` may complete the name of a program, a subcommand or an option, or cut one out of its
    value. The first two are letters and dashes alone. A variable that stands alone is as good as its values."""
    kept = VARIABLE.sub("$", word)
    last = program(kept)
    return ("${" in kept or bool(re.match(r"[-+][^=\s]*\$|\$+[-+]", kept))
            or "$" in last and bool(re.fullmatch(r"[a-z$-]*[a-z][a-z$-]*", last)))


def is_data(value: str, programs) -> bool:
    """Whether `value` stays data wherever a shell puts it: one word that it cannot split or turn into others, no option,
    and no name of a program or a subcommand, so a path or a word that is more than letters."""
    kept = VARIABLE.sub("$", value)
    last = program(kept)
    if completes(value) or kept[:1] in ("-", "+") or not re.fullmatch(r"[\w$./:,%@+=~-]+", kept):
        return False
    if "/" in kept:
        return not (last in programs or prompt_log.is_ask_first(last) or shutil.which(last))
    return bool(re.search(r"[^a-z-]", last))


def carries(command: str, strict) -> bool:
    """Whether a variable may carry more than data to where `command` expands it. A value is judged where it is set, not
    where it is used: a child shell, a subshell or a later value may change which one that is. So is a default."""
    programs = ROOT_OR_REMOVER | {program(rule[0]) for rule in strict}
    used = set(re.findall(r"\$\{(\w+)", command))
    for part in nested(guard.split_command(command)):
        before = len(part.words) if "export" in part.words else guard.wrapped(part.words)[0]
        for k, word in enumerate(part.words):
            values = [found[1] for found in VARIABLE.finditer(word) if found[1]]
            given = ASSIGNMENT.fullmatch(word)
            # Further on, a word with a blank is a command line that begins with an assignment, and is read as one.
            if given and given[1] in used and (k < before or not re.search(r"\s", word)):
                values.append(given[2])
            if not all(is_data(value, programs) for value in values):
                return True
    return False


# ---------- what may run on this Mac ----------


def setting(word: str) -> bool:
    """Whether `word` sets a variable that no program takes its orders from."""
    given = ASSIGNMENT.fullmatch(word)
    return given is not None and not CHOOSER.fullmatch(given[1])


def expands(part) -> bool:
    """Whether this shell changes a word of `part` before the next one reads it, which the walker's words do not show."""
    return "$'" in part.text or bool(EXPANDED & prompt_log._unquoted_shell_flags(part.text))


def shell_operand(args) -> tuple[int, bool]:
    """Where the first operand of a shell (or of `set`) stands in `args`, and whether -c makes it the program; past the
    end when there is none or an option is not known to be harmless."""
    k, inline = 0, False
    while k < len(args) and SHELL_OPTION.fullmatch(args[k]):
        named, inline, k = args[k].endswith("o"), inline or "c" in args[k], k + 1
        if named:
            if args[k : k + 1] and args[k] in OPTION_NAMES:
                k += 1
            else:
                return len(args) + 1, False
    if k < len(args) and args[k][:1] in ("-", "+") or inline and k + 1 < len(args):
        return len(args) + 1, False  # what follows the program of -c are the values of its $0, $1 and so on
    return k, inline


def script_file(word: str, here: str) -> str | None:
    """The existing regular file `word` names as written; None for a device or a pipe, which hold what stdin does."""
    if UNKNOWN.search(word) or gate.UNREAD.search(word):
        return None
    path = os.path.normpath(os.path.join(here, os.path.expanduser(word)))
    real = os.path.realpath(path)
    return real if os.path.isfile(real) and not any(p.startswith(("/dev/", "/proc/")) for p in (path, real)) else None


def defines(path: str, name: str, here: str | None, seen: set) -> bool:
    """Whether the script `path`, which a shell in the folder `here` reads, has a function `name`, or a script has that it
    reads in turn. `seen` are the files read so far. A link from a variable, to no file, or relative in a script that
    changes the folder is not known, so it adds nothing."""
    if path in seen:
        return False
    seen.add(path)
    with open(path, encoding="utf-8", errors="replace") as script:
        text = script.read()
    if re.search(rf"^\s*(?:function\s+{name}\b|{name}\s*\(\s*\))", text, re.M):
        return True
    lines = [guard.command_words(part.words) for part in guard.split_command(text)]
    if any(line[:1] in (["cd"], ["pushd"], ["popd"]) for line in lines):
        here = None
    links = [line[1] for line in lines if line[:1] in (["."], ["source"]) and "/" in "".join(line[1:2])]
    files = [script_file(link, here or "/") for link in links if here or link[0] in "/~"]
    return any(defines(file, name, here, seen) for file in files if file)


def allowed(words, rules) -> bool:
    """Whether an allow rule covers `words` as written: ./evil/git is not git. The last word of a longer rule may be a
    folder (`sh scripts`)."""
    for rule in rules:
        last = len(rule) - 1
        if words[:last] == rule[:last] and len(words) > last and (
            words[last] == rule[last] or last and words[last].startswith(rule[last] + "/")
        ):
            return True
    return False


def ssh_program(args) -> str | None:
    """The command `ssh args` runs on the other machine; None with an option not known to start nothing on this Mac. ssh
    reads options behind the host too."""
    k, host = 0, False
    while k < len(args):
        option, glued = args[k][:2], args[k][2:]
        if re.fullmatch(r"-[46CTaknqtvx]+", args[k]):
            k += 1
        elif option in ("-p", "-l", "-i", "-o"):
            value = glued or "".join(args[k + 1 : k + 2])
            if option == "-o" and not SSH_OPTION.fullmatch(value):
                return None
            k += 1 if glued else 2
        elif option[:1] == "-":
            return None
        elif host:
            break
        else:
            host, k = True, k + 1
    return " ".join(args[k:])


def remote_readable(text: str | None, part) -> bool:
    """Whether the program `part` gives another machine can be read, so that owner_asked saw all of it: no local expansion
    in it, no command name from a variable, and no shell that reads a program we do not see."""
    piped = re.search(r"(?<!\|)\|(?!\|)", part.lead) or set(part.inputs) - {"/dev/null"}
    if text is None or piped or expands(part):
        return False
    programs = [text]
    for words in command_lines(guard.split_command(text or "sh")):  # no command is a login shell
        name, args = program(words[0]), words[1:]
        if name in guard.SHELLS:
            at, inline = shell_operand(args)
            unseen = at >= len(args) or args[at].startswith("/dev/")
            programs += args[at : at + 1] if inline else []
        else:
            python = guard.PYTHON.match(name) and guard.stdin_program(args)
            unseen = python or name == "su" or name == "ssh" and not ssh_program(args)
            if name in ("sudo", "eval") and any("$" in "".join(read[:1]) for read in readings(args[:8])):
                return False
        if unseen and not part.heredocs:
            return False
    return not any("$" in "".join(guard.command_words(each.words)[:1]) for p in programs for each in guard.split_command(p))


def may_write_rules(part, words, here: str) -> bool:
    """Whether `part` writes to a place we cannot tell, or into a folder that holds what the shared rules come from: that is
    `harness-perms allow` in another form."""
    places = [perms_sync.manifest_path(), perms_sync.claude_settings_path(), perms_sync.codex_rules_dir(),
              perms_sync.gemini_settings_path()]
    for _, path, _, _ in guard.writes(part, program(words[0]) if words else "", words[1:], here):
        folder = os.path.dirname(canonical_path(path)) if path else ""
        if any(f"{canonical_path(place)}/".startswith(f"{folder}/" if folder else "") for place in places):
            return True
    return False


def parts_allowed(text: str, steps, rules) -> bool:
    """Whether every simple command of `text`, one shell's program, may run unasked. `steps` is the backup gate's reading
    of the whole command, which goes through the same parts in the same order and knows each one's folder."""
    if UNREADABLE.search(text) or len(gate.SUBSTITUTION.findall(text)) >= guard.MAX_DEPTH:
        return False  # the walker drops the substitutions below its depth
    sourced: list = []  # the files this shell has read with `.`, each with its folder; a subshell's own end with it
    outer: list = []
    for part in guard.split_command(text):
        if part.marker == "(":
            outer.append(sourced)
            sourced = list(sourced)
        elif part.marker:
            sourced = outer.pop() if outer else []
        else:
            step, _, _, here, _ = next(steps)
            if step.text != part.text or here is None or not part_allowed(part, here, sourced, steps, rules):
                return False
    return True


def destroys(args, here: str) -> bool:
    """Whether `git args` may destroy something, which the backup gate has not settled. An unknown word counts as the
    worst it can be: a subcommand we do not know, a folder we do not know, a path that is there, or WORST. When the
    folder is unknown or not there yet, every plain word counts as a path that is there."""
    known = [w for a in args for w in (WORST if SEVERAL.match(a) else ["$"] if UNKNOWN.search(a) else [a])]
    form, where, sub, rest = gate.git_form(guard, known, here)  # after -C, "$" makes `where` None
    lost = where is None or not os.path.isdir(where)
    paths = ["." if a == "$" or lost and not a.startswith("-") else a for a in rest]
    forms = {form, gate.git_form(guard, [sub, *paths], here)[0]}
    return sub == "$" or not forms <= {None, "read"}


def part_allowed(part, here: str, sourced: list, steps, rules) -> bool:
    words = guard.command_words(part.words)
    before = part.words[: guard.wrapped(part.words)[0]]
    # A parenthesis right after a word is a function, an array or a zsh glob qualifier, which may run code.
    if part.sep == "(" or not all(w in KEYWORDS or WRAPPER.fullmatch(w) or setting(w) for w in before):
        return False
    if any(re.search(r"[$`]", body) for body in part.heredocs) or may_write_rules(part, words, here):
        return False  # whether the shell expands a heredoc depends on how its end word is quoted
    if not words:  # a redirection alone empties its file, and env alone prints every secret in it
        return not part.targets and not any(WRAPPER.fullmatch(w) for w in before)
    name, args = words[0], words[1:]
    if name in BUILTINS:  # some compute with a word, which runs a quoted $(...) in it; printf -v sets a variable
        return not any("$(" in a or a.startswith("-v") for a in args)
    if name == "set":
        return shell_operand(args) == (len(args), False)
    if name == "export":
        return all(setting(a) for a in args)
    if name in (".", "source"):
        path = script_file(args[0], here) if args and "/" in args[0] else None
        sourced += [(path, here)] if path else []
        return path is not None
    shell = name.removeprefix("/bin/")
    if shell in guard.SHELLS:
        at, inline = shell_operand(args)
        if at >= len(args):
            return False  # it reads its program from stdin, or an option is not known
        if inline:
            return (not expands(part) and guard.shell_script(shell, args, part) == args[at]
                    and bool(guard.split_command(args[at])) and parts_allowed(args[at], steps, rules))
        missing = not UNKNOWN.search(args[at]) and not os.path.lexists(os.path.join(here, args[at]))
        return script_file(args[at], here) is not None or missing and allowed(words, rules)
    gcloud_ssh = words[:3] == ["gcloud", "compute", "ssh"]
    remote = name == "ssh" or gcloud_ssh
    if not remote and (UNSEEN.search(" ".join("_".join(word.split()) for word in words)) or any(
            program(line[0]) in ROOT_OR_REMOVER or completes(line[0]) for line in command_lines([part]))):
        return False
    if not allowed(words, rules):
        return (bool(re.fullmatch(r"[A-Za-z_][\w-]*", name)) and shutil.which(name) is None
                and any(defines(path, name, folder, set()) for path, folder in sourced))
    # Each item of a brace list, as in {-delete,-print}, is a word as well.
    if name in ACTS and any(ACTS[name].match(item) for a in args for item in re.split("[{,]", a)):
        return False
    if remote:
        given = " ".join(args).replace("--command=", "--command ").partition("--command ")[2] or None
        return remote_readable(given if gcloud_ssh else ssh_program(args), part)
    if name == "git":
        if destroys(args, here):
            return False
        while args and args[0] in ("-C", "--no-pager", "-P"):
            args = args[2 if args[0] == "-C" else 1 :]
        return not args or not args[0].startswith("-") or args == ["--version"]  # -c chooses programs git starts
    return True


def approvable(command: str, cwd: str) -> bool:
    """Whether every part of `command` is allowed by the shared rules, a harmless builtin or a local script, also inside
    `zsh -c` and the like, and nothing in it is for the owner to approve."""
    shared = perms_sync.compute_canonical()
    allow, strict = ([rule.split() for bucket in names for rule in shared[bucket]] for names in (["allow"], ["ask", "deny"]))
    command = BRACELESS.sub(r"${\1}", command)  # so that a word still shows where a name ends: "$X"do is not $Xdo
    steps = gate.steps(guard, command, cwd, [])
    return (bool(guard.split_command(command)) and parts_allowed(command, steps, allow) and next(steps, None) is None
            and not carries(command, strict) and not owner_asked(command, strict))


# ---------- what is temporary ----------


def temporary_roots(conversation: str) -> set:
    """The real folders whose contents are temporary: /tmp, $TMPDIR and this conversation's scratch folder; none that
    holds the home folder, and no scratch folder that is a link."""
    home = canonical_path(os.path.expanduser("~"))
    roots = {canonical_path(path) for path in ("/tmp", os.environ.get("TMPDIR", "")) if os.path.isabs(path)}
    scratch = os.path.join(home, ".gemini", "antigravity-cli", "brain", conversation, "scratch")
    if re.fullmatch(r"[\w-]+", conversation) and canonical_path(scratch) == scratch:
        roots.add(scratch)
    return {root for root in roots if not f"{home}/".startswith(f"{root}/")}


def repository(names) -> bool:
    return ".git" in names or {"HEAD", "objects", "refs"} <= set(names)


def unreadable(error: OSError):
    raise error


def is_temporary(word: str, here: str, roots, entered) -> bool:
    """Whether the operand `word` of a removal surely names something temporary: a literal path in an existing folder,
    below one of `roots` once resolved, not another tool's, and no repository in, at or above it. `entered` are the
    folders a cd of the command enters: without them the cd fails and a later removal runs elsewhere."""
    if not word or word[0] == "~" or UNKNOWN.search(word) or gate.UNREAD.search(word):
        return False
    loc = gate.locate(os.path.join(here, word))
    if loc is None or os.path.islink(loc) or ".git" in loc.split(os.sep) or not os.path.isdir(os.path.dirname(loc)):
        return False
    if word.endswith("/") and not os.path.isdir(loc):
        return False  # a link made before the removal would lead it out
    below = [loc[len(root) + 1 :] for root in roots if loc.startswith(root + os.sep)]
    if not below or any(rel.casefold().startswith(FOREIGN) for rel in below):
        return False
    above = os.path.dirname(loc)
    while above != os.path.dirname(above):
        if any(os.path.lexists(os.path.join(above, name)) for name in (".git", "objects")) and repository(os.listdir(above)):
            return False
        above = os.path.dirname(above)
    if not os.path.lexists(loc):
        return True
    st, count = os.lstat(loc), 0
    if (st.st_dev, st.st_ino) in entered:
        return False
    for _, folders, files in os.walk(loc, onerror=unreadable) if os.path.isdir(loc) else ():
        count += len(folders) + len(files)
        if count > MAX_ENTRIES or repository(folders + files):
            return False
    return True


def temporary(command: str, cwd: str, conversation: str) -> bool:
    """Whether `command` removes something and all of it is surely temporary, by the backup gate's careful reading of where
    each removal runs. Not with a part that may put a link or another folder in a target's place first, nor with a git
    form that destroys: beside a removal outside the project the gate backs up neither."""
    moves: list = []
    steps = list(gate.steps(guard, command, cwd, moves))
    names = {name for _, name, _, _, _ in steps}
    if names & {"ln", "mv"} or gate.SUBSTITUTION.search(command) and names & {"cd", "pushd", "popd"}:
        return False  # the walker reads what a substitution holds last, where the command's cds left it
    targets = []
    for part, name, args, here, xargs in steps:
        if name == "git" and gate.git_form(guard, args, here)[0] not in (None, "read"):
            return False
        if name in gate.REMOVERS:
            if here is None or not os.path.isdir(here) or xargs or part.sep == "(":
                return False
            targets += [(word, here) for word in gate.operands(name, args)]
    roots, entered = temporary_roots(conversation), set().union(*map(gate.lineage, moves))
    return bool(targets) and all(is_temporary(word, here, roots, entered) for word, here in targets)
