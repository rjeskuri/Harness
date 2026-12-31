#!/usr/bin/env python3
"""PreToolUse hook (matcher: Bash; #452, epic #439; #845, epic #832): a session's own merge is held to the land rule
(lib/harness_lib/merge_rule.py, by which `harness-pr land` refuses), and only the owner's own `/harness:land P` lands a
pull request that waits for the owner.

`harness-pr land --loop` leaves such a PR to the owner (#451, #843), but --loop is a flag the caller sets itself, and
any session may run `harness-pr land P` (`Bash(harness-pr:*)` is allowed) or `gh pr merge P`. So this hook walks the
command with branch_guard.py's walker (each simple command in the directory it runs in, after cd and pushd, and inside sh -c,
eval, a heredoc a shell reads and substitutions) and judges each part whose command word lands a pull request:
  - `harness-pr land P`, its options anywhere, in the project --repo or --worktree names;
  - a plain merge: `gh pr merge [P | URL | branch]`, none naming the current branch's PR in the part's directory, and
    `gh api ... pulls/P/merge` with the method PUT (any other method merges nothing).

A PR waits for the owner when `manual-land` is on it or on a ticket it closes (gh's closingIssuesReferences carries no
labels, so `gh issue view N --json labels` reads each), or when it touches an owner path (merge_rule.owner_waits). It
gets through (no decision) only when the event has no agent_id (the main session, not a subagent) and the newest
message the owner typed (harness_lib/owner_words.py: one typed while Claude works counts too) is the /harness:land
command whose <command-args> start with P (the first whitespace-separated word, read as harness-pr reads P, so `570` is
not 57); else it is denied, the reason naming `/harness:land P`.

That question is all `harness-pr land P` is asked: the tool checks the rest itself. A plain merge gets the whole rule,
whoever asked for it: no check at the head failed or still running (autoland.overall), then merge_rule.judge. The facts
are those of the checkout the part runs in; a merge that names another repository is denied, and so is a part whose PR,
repository or directory only the shell knows (`$PR`, `$(...)`, what xargs adds). Any other PR gets no decision.
The hook reads the head before the command runs and gh merges the one it finds then, so a plain merge after a part that
moves a head (moves_head: a push, an update-branch, a catch-up) is denied: it belongs in a command of its own.

`harness-work finish N --pr P` (#635; `--repo PATH` reads labels in that project) readies PR P and runs
`harness-pr land P --loop`. Bound roles and native subagents are refused before label checks, as they are for role
management, dispatch, stop (#842) and provider launches. The main Claude, Codex and Gemini sessions can finish a PR that
waits for the owner at ready. Unreadable labels deny finish. A direct land or merge of such a PR from `codex-main` or
`gemini-main` is denied regardless of transcript.

A part that starts a session (`claude` with --bg, --background, -p or --print) whose prompt starts with /harness:land is
denied, on any PR and in any session: dispatch only ever sends /harness:work N. Any of its arguments counts as the
prompt, and so does what a heredoc, a here-string or the command piped into it puts on its stdin.

A part that types into a terminal pane (`cmux send`, send-key, send-panel, send-key-panel, paste, paste-buffer, `cmux vm
terminal send`, `cmux rpc` with a call that does the same or answers another session's question, or a command for a new
pane with a line below its `claude`) is denied in every session: the text is stored in that pane's session as the owner's
own. `cmux agent message` reaches another agent instead. So is a `claude`
part that gives a prompt to a chat that exists already (--resume, --continue, --from-pr, --teleport, --cloud with a
session), unless --fork-session makes a copy of it. What a cmux command is told to run in a pane (`--command TEXT`), and
what `claude --exec TEXT` runs as a job, is judged like a command of the session's own, in the pane's directory; there
any `claude` whose prompt starts with /harness:land counts as started, with or without --bg.

A gh part that writes a comment or a review (`gh issue comment`, `gh pr comment`, `gh pr review` with a body, a close
with --comment, `gh api` on those paths, a GraphQL mutation) is denied in every session unless its text holds one of the
harness's marks: without one it counts as the owner's own words (owner_comments.py), since every session posts under his
login. `harness-board comment` adds the mark. A text the hook cannot read counts as unmarked; a repository of another
owner is left alone.

A part whose command word is anything else (git commit -m "...", echo, gh pr create --body "...") lands nothing,
whatever its text holds. The walker runs for text naming a relevant tool; gh, git and merge_rule.py only for a landing
part.

What cannot be read (gh, git or the transcript, or no time left of BUDGET, one deadline for all parts of the command)
is a denial that says to retry, never a yes. So is any other error while a plain merge is judged. Every other error
fails open, as in the other hooks: one stderr line and no decision. A deny is hookio's PreToolUse deny, exit 0; letting
a call through is no decision, never allow or ask, so the permission rules still apply. See docs/design.md (Hooks).
Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from collections import deque
from typing import NamedTuple

_LIB = os.path.normpath(os.path.join(os.path.dirname(os.path.realpath(__file__)), os.pardir, "lib"))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)
try:
    from harness_lib import owner_words, roles
    from harness_lib.cli import Problem
    from harness_lib.gh import gh_json, repo_slug
    from harness_lib.hookio import deny, hook_cwd, read_input, run_fail_open
except Exception as exc:  # fail open, like the __main__ wrapper below: one line, exit 0
    sys.stderr.write(f"land_owner.py: cannot load harness_lib from {_LIB}: {' '.join(str(exc).split())}\n")
    sys.exit(0)

MANUAL_LAND = "manual-land"
LAND_COMMAND = "/harness:land"
CODEX_MAIN = "codex-main"  # codex_pretool.py's agent_id for the main Codex session (a role is codex-<role>)
GEMINI_MAIN = "gemini-main"  # gemini_pretool.py's agent_id for the main Gemini session (a role is gemini-<role>)
MAIN_AGENTS = {CODEX_MAIN: "Codex", GEMINI_MAIN: "Gemini"}
LANDING_WORD = re.compile(r"(?<![\w-])(?:harness-pr|harness-work|gh|claude|codex|agy|gemini|cmux)(?![\w-])")
FINISH_VALUES = {"--pr", "--repo"}  # harness-work finish's options that take a value
BUDGET = 25.0  # seconds for every gh and git call of all parts together; hooks.json gives the hook 30
GH_TIMEOUT = 10.0
PR_FIELDS = "number,state,labels,closingIssuesReferences"
RULE_FIELDS = f"{PR_FIELDS},headRefName,headRefOid,statusCheckRollup"  # and what merge_rule.gather_facts reads
LAND_VALUES = {"--repo", "--worktree", "--rounds", "--timeout"}  # harness-pr land's options that take a value
MERGE_VALUES = set("-b --body -F --body-file -t --subject -A --author-email --match-head-commit -R --repo".split())
API_VALUES = set(
    "-X --method -f --raw-field -F --field -H --header --input -q --jq -t --template --cache -p --preview "
    "--hostname".split()
)
LAUNCH_FLAGS = {"--bg", "--background", "-p", "--print"}
RESUMES = {"-r", "--resume", "-c", "--continue", "--from-pr", "--teleport"}  # claude's ways into a chat that exists
INPUT = re.compile(r"<(?!\(|\s*/dev/null\b)")  # what gives some part of a command a stdin, beside a pipe
HEREDOC_TEXT = re.compile(r"(--[\w-]+=)?\$\((.*)\)$", re.S)  # an argument that may be a "$(cat <<EOF ...)"
DIFF_LAYOUTS = {"split", "unified"}  # cmux diff's --layout modes, not JSON workspace layouts
CLAUDE_LISTS = set(  # claude's options that take every word up to the next option
    "--add-dir --allowedTools --allowed-tools --betas --channels --dangerously-load-development-channels "
    "--disallowedTools --disallowed-tools --file --mcp-config --tools".split()
)
CLAUDE_MAYBE = set(  # that take the next word unless it is an option
    "-r --resume --from-pr --teleport --cloud --remote --remote-control --rc -w --worktree -d --debug "
    "--prompt-suggestions".split()
)
CLAUDE_VALUES = CLAUDE_LISTS | CLAUDE_MAYBE | set(  # and those that take one word; every other option takes none
    "--advisor --agent --agents --append-subagent-system-prompt --append-subagent-system-prompt-file "
    "--append-system-prompt --append-system-prompt-file --autocompact --correlation-id --debug-file --effort "
    "--environment --exec --fallback-model --input-format --json-schema --max-budget-usd --max-turns --metadata "
    "--model -n --name --output-format --permission-mode --permission-prompt-tool --permission-prompts --plugin-dir "
    "--plugin-url --ref --remote-control-session-name-prefix --session-id --setting-sources --settings "
    "--system-prompt --system-prompt-file --system-prompt-snapshot --teammate-mode".split()
)
CMUX_VALUES = {"--id-format", "--password", "--socket", "--window", "--workspace", "--surface", "--command"}
TYPING = {"send", "send-key", "send-panel", "send-key-panel", "paste", "paste-buffer"}  # what types into a pane
TYPING_CALL = re.compile(  # and which rpc calls do, or answer what another session asks the owner
    r"(?:^|\.)(?:send_text|send_key|input|paste|prompt_submit|terminal_write)$"
    r"|^mobile\.chat\.send$|^feed\.\w+\.reply$"
)
ENDS_IN_A_COMMAND = {"respawn-pane": 1, "pipe-pane": 1, "set-hook": 2}  # and how many words stand before it
COMMAND_KEYS = {"command", "initial_command"}  # what cmux's JSON calls a command for a pane
PR_NUMBER = re.compile(r"#?(\d+)$")  # harness-pr's P: 57 or #57
BODY_VALUES = {"-b", "--body", "-F", "--body-file", "--attach", "-R", "--repo"}  # what takes a value where gh has --body
STATE_VALUES = {"-c", "--comment", "-r", "--reason", "--duplicate-of", "-R", "--repo"}  # and where it has --comment
COMMENTS = {
    ("issue", "comment"): BODY_VALUES,
    ("pr", "comment"): BODY_VALUES,
    ("pr", "review"): BODY_VALUES,
    ("issue", "close"): STATE_VALUES,
    ("pr", "close"): STATE_VALUES,
    ("issue", "reopen"): STATE_VALUES,
    ("pr", "reopen"): STATE_VALUES,
}
COMMENT_PATH = re.compile(  # what names the repository, then the comments or reviews of an issue or a pull request
    r"(?:(.*)/)?(?:issues|pulls)/(?:comments/[^/?#]+|[^/]+/(?:comments|reviews)(?:/[^?#]*)?)/?(?:[?#].*)?$", re.S
)
COMMENT_MUTATION = re.compile(r"\b(?:add|update|submit)\w*(?:Comment|Review)\w*")
ITEM_URL = re.compile(r"https?://([^/]+/[^/]+/[^/]+)/(?:pull|issues)/\d+", re.I)
BODY_LIMIT = 1_000_000  # characters read of a comment's file
PR_URL = re.compile(r"https?://([^/]+/[^/]+/[^/]+)/pull/(\d+)", re.I)  # HOST/OWNER/REPO and the number
MERGE_PATH = re.compile(r"(?:(.*)/)?pulls/(.+)/merge/?(?:[?#].*)?$", re.S)  # what names the repository, the number
UPDATE_PATH = re.compile(r"(?:^|/)pulls/[^/]+/update-branch/?(?:[?#].*)?$", re.S)
API_ROOT = re.compile(r"(?:https?://api\.github\.com)?/*(?:repos/)?", re.I)
OWN_REPO = {"", "{owner}/{repo}", ":owner/:repo"}  # gh api fills these from the checkout
SHELL_ONLY = re.compile(r"[$`]")
COMMAND_NAME = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.S)
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
BY_HAND = "The owner can merge it from their own terminal, where no hook runs."  # how each denial of a land ends
LAUNCH_REASON = (
    "A session started with a /harness:land prompt would land a pull request without the owner: only the owner's "
    "own /harness:land P, typed in the main session, lands a manual-land PR, and dispatch launches /harness:work N "
    f"only. Leave the PR in review for the owner. {BY_HAND}"
)

TYPING_REASON = (
    "A session does not type into a terminal pane or answer what another session asks: that would count as the owner's "
    "own words, and only the owner gives those. To reach an agent in another pane use `cmux agent message <workspace or "
    'surface> "<text>"`; to start a program in a new pane use `cmux new-split right --command "<command>"`, with no '
    "further line behind a `claude`."
)

RESUME_REASON = (
    "A session does not send a prompt to another chat: it would be stored there as the owner's own words, and only the "
    'owner types those. To reach an agent that runs use `cmux agent message <workspace or surface> "<text>"`; for new '
    "work start a session of its own; to ask a copy of that chat add `--fork-session`. If this command brings no prompt: "
    "a pipe before it or a `<` anywhere counts as one, so run it on its own, and write an option's value with a `=`."
)

JSON_REASON = (
    "This hook cannot read the JSON that this cmux command passes on, and with it what a pane would run (it comes from a "
    "variable, a file or another program, or is no JSON). Write it in the command itself."
)

NO_TIME_REASON = (
    "There was no time left to judge what this command has a pane or a job run, so it is refused. Retry it on its own."
)

COMMENT_REASON = (
    "A comment without the harness's mark counts as the owner's own words, and only the owner writes those. Post it with "
    "`harness-board comment <number> --body-file <file>` (a pull request's number works too; `--repo <its checkout>` for "
    "another project), which adds the mark; a reply inside a review thread ends with the line `<!-- harness -->`. A text "
    "or a GraphQL query that this hook cannot read (a variable, a pipe, a missing file) counts as one without it: write "
    "it out in the command."
)


class Unread(Problem):
    """gh, git or the transcript could not be read, so the land cannot be judged."""


class Handed(NamedTuple):
    """What judges a command that this one only hands on: to a cmux pane, or to claude as a background job."""

    cwd: str | None
    deadline: float
    moved: str  # the part before it that moves a pull request's head, "" for none
    subrole: bool  # whether a role or a subagent hands it on


class Land(NamedTuple):
    """A part that lands a pull request."""

    tool: str  # "gh" (a plain merge), "harness-pr" or "harness-work" (finish)
    selector: str | None  # its number, a branch, "" for the current branch's PR, None when only the shell knows it
    repo: str | None = None  # the repository gh is told, None for the checkout's own
    path: str | None = None  # the checkout harness-pr or harness-work is told, None for the part's directory


def branch_guard():
    """branch_guard.py from this directory: its walker and argument helpers."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import branch_guard as guard

    return guard


# ---------- which parts land a pull request ----------


def parsed(
    args: list[str], values: set, lists: frozenset | set = frozenset(), maybe: frozenset | set = frozenset()
) -> tuple[list[str], list[tuple[str, str]]]:
    """(the words, [(option, its value or "")]) of `args` as gh, argparse and claude read them: an option in `values`
    takes what follows its `=` or the rest of its own word (-Rx, also behind short flags, -sdRx), else the next word;
    one in `maybe` only a word that is no option, one in `lists` also those after it up to the next option."""
    words, options, rest = [], [], deque(args)
    while rest:
        word = rest.popleft()
        if word == "--":
            return words + list(rest), options
        if word == "-" or not word.startswith("-"):
            words.append(word)
            continue
        if word.startswith("--"):
            option, given, value = word.partition("=")
        else:
            at = next((k for k in range(1, len(word)) if "-" + word[k] in values), len(word) - 1)
            options += [("-" + letter, "") for letter in word[1:at]]
            option, given = "-" + word[at], word[at + 1 :]
            value = given[1:] if given.startswith("=") else given
        if option in values and not given and rest and not (option in maybe and rest[0].startswith("-")):
            value = rest.popleft()
            while option in lists and rest and not rest[0].startswith("-"):
                rest.popleft()
        options.append((option, value))
    return words, options


def last(options: list[tuple[str, str]], *names: str) -> str | None:
    """The value of the last of `options` called one of `names`: the one gh and argparse keep."""
    return next((value for option, value in reversed(options) if option in names), None)


def asks_for_help(options: list[tuple[str, str]]) -> bool:
    return ("--help", "") in options or ("-h", "") in options


def landing(guard, name: str, args: list[str]) -> Land | None:
    """The land a part makes with `harness-pr land`, `gh pr merge` or a PUT to pulls/P/merge, else None. A number it
    cannot read is a Land too: codex_pretool.py and gemini_pretool.py refuse a role every Land."""
    if name == "harness-pr":
        words, options = parsed(args, LAND_VALUES)
        if words[:1] != ["land"] or len(words) < 2:
            return None
        number = PR_NUMBER.match(words[1]) if len(words) == 2 else None
        return Land(name, number.group(1) if number else None, path=last(options, "--repo", "--worktree"))
    if name != "gh":
        return None
    # gh takes an option in front of its command, so `api` or `pr` may be an option's value: both readings are tried
    words, options = parsed(args, API_VALUES)
    merge = next(filter(None, map(MERGE_PATH.match, words[1:])), None) if words[:1] == ["api"] else None
    if merge and (last(options, "-X", "--method") or "").upper() == "PUT" and not asks_for_help(options):
        number, repo = PR_NUMBER.match(merge.group(2)), API_ROOT.sub("", merge.group(1) or "", count=1)
        host = last(options, "--hostname") or "github.com"
        repo = f"{host}/{repo}" if host.lower() != "github.com" else None if repo in OWN_REPO else repo
        return Land(name, number.group(1) if number else None, repo)
    words, options = parsed(args, MERGE_VALUES)
    if words[:2] != ["pr", "merge"] or asks_for_help(options):
        return None
    selector, repo = "".join(words[2:3]), last(options, "-R", "--repo")
    number, url = PR_NUMBER.match(selector), PR_URL.match(selector)
    if len(words) > 3 or SHELL_ONLY.search(selector):
        selector = None
    elif url:
        repo, selector = url.groups()
    elif number:
        selector = number.group(1)
    return Land(name, selector, repo)


def finishing(guard, name: str, args: list[str]) -> Land | None:
    """The land of `harness-work finish N --pr P` (#635), which readies PR P and runs `harness-pr land P --loop` in a
    process no hook sees; else None."""
    if name != "harness-work" or guard.plain_args(args, FINISH_VALUES)[:1] != ["finish"]:
        return None
    number = PR_NUMBER.match(guard.option_value(args, ("--pr",)) or "")
    return Land(name, number.group(1), path=guard.option_value(args, ("--repo",))) if number else None


def moves_head(guard, name: str, args: list[str]) -> bool:
    """Whether a part gives a pull request a new head: a git push, whatever it pushes; `gh pr update-branch` or a PUT to
    pulls/P/update-branch; `harness-pr open`; `harness-pr land --catch-up`."""
    if name == "git":
        return guard.git_split(args, None)[1] == "push"
    if name == "harness-pr":
        words, options = parsed(args, LAND_VALUES)
        return words[:1] == ["open"] or (words[:1] == ["land"] and ("--catch-up", "") in options)
    if name != "gh":
        return False
    words, options = parsed(args, API_VALUES)
    if words[:1] == ["api"] and (last(options, "-X", "--method") or "").upper() == "PUT":
        if any(map(UPDATE_PATH.search, words[1:])):
            return True
    return parsed(args, MERGE_VALUES)[0][:2] == ["pr", "update-branch"]


def role_refusal(guard, name, args):
    if name == "harness-work":
        words = guard.plain_args(args, FINISH_VALUES)
        if words and words[0] in ("role", "dispatch", "stop", "finish"):
            why = f"Only the main session may run harness-work {words[0]}."
            return f"{why} {BY_HAND}" if words[0] == "finish" else why
    if name in ("claude", "codex", "agy", "gemini"):
        return f"A subrole cannot launch another provider through {name}."
    return None


def starts_land(text: str) -> bool:
    return text.split()[:1] == [LAND_COMMAND]


def stdin(part, before, before_args: list[str] = ()) -> list[str]:
    """What the command shows of a part's stdin: its heredocs and here-strings, and the words and heredocs of the
    command piped into it."""
    piped = list(before_args) + before.heredocs if before is not None and before.sep == "|" else []
    return part.heredocs + part.inputs + piped


def land_launch(args: list[str], part, before, before_args: list[str] = (), in_pane: bool = False) -> bool:
    """Whether a `claude` part starts a session (one of LAUNCH_FLAGS, or any that runs in a pane) whose prompt starts
    with /harness:land: one of its arguments, its heredocs or here-strings, or the words of the command piped into it."""
    if not in_pane and not LAUNCH_FLAGS.intersection(args):
        return False
    return any(starts_land(text) for text in args + stdin(part, before, before_args))


def prompts_a_chat(args: list[str], fed: bool) -> bool:
    """Whether a `claude` part gives a prompt to a chat that exists already, and not to a copy of it: a word that is no
    option's value, or what it reads on its stdin: always with `-p`, else when `fed`, that is when the command pipes
    into this part or a group around it, or holds an INPUT anywhere."""
    words, options = parsed(args, CLAUDE_VALUES, CLAUDE_LISTS, CLAUDE_MAYBE)
    names = {option for option, _ in options}
    printed = {"-p", "--print"} & names
    resumed = RESUMES & names or (printed and {"--cloud", "--remote"} & names)  # with -p only for a session that exists
    if not resumed or "--fork-session" in names or words[:1] in (["remote-control"], ["rc"]):
        return False
    return bool(words or printed or fed)


def spelled_out(guard, word: str) -> str:
    """`word` as its program gets it when all of it, or of an option's value, is a "$(cat <<EOF ...)": that heredoc."""
    found = HEREDOC_TEXT.match(word)
    parts = guard.split_command(found.group(2)) if found and "<<" in word else []
    if len(parts) != 1 or parts[0].words not in (["cat"], ["cat", "-"]) or len(parts[0].heredocs) != 1:
        return word
    return (found.group(1) or "") + parts[0].heredocs[0]


def read_object(text: str, found: list) -> bool:
    """Whether `text` is a JSON object; its (key, value) pairs, those of the objects inside it too, go to `found`."""
    try:
        return json.loads(text, object_pairs_hook=lambda pairs: found.extend(pairs) or {}) == {}
    except (ValueError, RecursionError):
        return False


def cmux_json(guard, args: list[str], part, before, before_args: list[str] = ()) -> list[tuple[str, object]] | None:
    """Each (key, value) in the JSON a `cmux` part passes on: a `--layout` (not `cmux diff`'s split/unified mode),
    the words of an rpc call, and for its `-` what the command shows of its stdin. None when one of them cannot be
    read here."""
    words = guard.plain_args(args, CMUX_VALUES)
    layout = guard.option_value(args, ("--layout",))
    if words[:1] == ["diff"] and layout in DIFF_LAYOUTS:
        layout = None
    texts = [layout, *(words[2:] if words[:1] == ["rpc"] else [])]
    found: list = []
    for text in filter(None, texts):
        read = [read_object(shown, found) for shown in (stdin(part, before, before_args) if text == "-" else [text])]
        if not any(read):
            return None
    return found


def types_into_a_pane(guard, args: list[str], told: list[tuple[str, object]]) -> bool:
    """Whether a `cmux` part puts text or keys into a terminal pane; `told` is its cmux_json."""
    if "--help" in (args[: args.index("--")] if "--" in args else args):
        return False
    words = guard.plain_args(args, CMUX_VALUES)
    if words[:1] == ["rpc"]:
        return bool(TYPING_CALL.search("".join(words[1:2]))) or any(key == "initial_input" for key, _ in told)
    if words[:1] in (["vm"], ["cloud"]):
        return words[1:3] in (["terminal", "send"], ["terminal", "write"])
    return words[:1] != [] and words[0] in TYPING


def runs_a_chat(guard, parts, depth: int = 0) -> bool:
    """Whether any top-level part in `parts`, or a child shell it starts, runs an interactive `claude`."""
    if depth > guard.MAX_DEPTH:
        return False
    for part in parts:
        words = guard.command_words(part.words)
        name, args = (os.path.basename(words[0]), words[1:]) if words else ("", [])
        if name == "claude" and not LAUNCH_FLAGS.intersection(args):
            return True
        script = guard.shell_script(name, args, guard.Part())
        if script is not None and runs_a_chat(guard, [p for p in guard.split_command(script) if p.end >= 0], depth + 1):
            return True
    return False


def types_into_a_chat(guard, text: str) -> bool:
    """Whether a terminal that `text` is typed into passes a line of it on to a chat: one below a `claude` without
    LAUNCH_FLAGS, which another shell may run, a comment too."""
    last_break = text.rstrip().rfind("\n")
    above = [part for part in guard.split_command(text) if 0 <= part.end <= last_break]
    return runs_a_chat(guard, above)


def last_words(args: list[str], skip: int) -> list[str]:
    """The words of a `cmux` part behind its first `skip` plain ones, options included, without cmux's own options."""
    found, words = [], iter(args)
    for word in words:
        if word in CMUX_VALUES:
            next(words, None)
        elif found or not (skip or word.startswith("-")):
            found.append(word)
        elif not word.startswith("-"):
            skip -= 1
    return found


def pane_commands(guard, args: list[str], told: list[tuple[str, object]]) -> list[str]:
    """The shell commands a `cmux` part has a pane run: `--command` or `--shell TEXT`; the last words of the commands in
    ENDS_IN_A_COMMAND, which cmux joins with blanks; the words behind the `--` of `cmux surface` and claude with those
    of `cmux claude-teams`, which it passes on one by one; the COMMAND_KEYS of `told`, its cmux_json."""
    name = "".join(guard.plain_args(args, CMUX_VALUES)[:1])
    if name == "claude-teams":
        return [shlex.join(["claude", *args[args.index(name) + 1 :]])]
    found = [guard.option_value(args, ("--command",)), guard.option_value(args, ("--shell",))]
    found += [value for key, value in told if key in COMMAND_KEYS]
    if name in ENDS_IN_A_COMMAND:
        found.append(" ".join(last_words(args, ENDS_IN_A_COMMAND[name])))
    if name == "surface" and "--" in args:
        found.append(args[args.index("--") + 1 :])
    lists = [each for each in found if isinstance(each, list) and all(isinstance(word, str) for word in each)]
    return [each for each in found if each and isinstance(each, str)] + [
        each[0] if len(each) == 1 else shlex.join(each) for each in lists if each
    ]


# ---------- comments ----------


def json_bodies(text: str | None) -> list[str | None]:
    """Every non-empty string under a `body` key in a JSON object payload; `[text]` when unreadable or none."""
    if not text:
        return [text]
    found: list = []
    if not read_object(text, found):
        return [text]
    bodies = [value for key, value in found if key == "body" and isinstance(value, str) and value.strip()]
    return bodies or [text]


def comment(args: list[str], read) -> tuple[str | None, list[str | None], bool] | None:
    """(the repository a `gh` part is told, the texts it posts, whether every text needs a mark) when it writes a
    comment or a review, else None. The repository is None for the checkout's own. read(path) gives a file's text,
    "-" being the part's stdin; None is a text that cannot be known. A GraphQL query like that counts as writing one
    when the call passes a `body` too, or its whole request as such a text."""
    for name, values in COMMENTS.items():
        words, options = parsed(args, values)
        if tuple(words[:2]) != name:
            continue
        if asks_for_help(options):
            return None
        said = ("-b", "--body") if values is BODY_VALUES else ("-c", "--comment")
        texts = [value for option, value in options if option in said]
        if values is BODY_VALUES:
            texts += [read(value) for option, value in options if option in ("-F", "--body-file")]
            texts += [None for option, _ in options if option in ("-e", "--editor")]
            if not texts and any(option == "--attach" for option, _ in options):
                texts.append(None)
        url = next(filter(None, map(ITEM_URL.match, words[2:])), None)
        return (url.group(1) if url else last(options, "-R", "--repo"), texts, True) if texts else None
    words, options = parsed(args, API_VALUES)
    if words[:1] != ["api"] or asks_for_help(options):
        return None
    fields = []
    for option, value in options:
        key, _, given = value.partition("=")
        if option == "--input":
            fields.append(("", read(value)))  # the whole request
        elif option in ("-F", "--field") and given.startswith("@"):
            fields.append((key, read(given[1:])))
        elif option in ("-f", "--raw-field", "-F", "--field"):
            fields.append((key, given))
    texts = [text for _, text in fields]
    if words[1:2] == ["graphql"]:
        queries = [text for key, text in fields if key in ("", "query")]
        hidden = any(not query or SHELL_ONLY.match(query.strip()) for query in queries)
        writes = any(COMMENT_MUTATION.search(query) for query in queries if query)
        if not writes and not (hidden and any(key in ("", "body") for key, _ in fields)):
            return None
        return "{the ids in the query}", texts, False
    path = next(filter(None, map(COMMENT_PATH.match, words[1:])), None)
    method = (last(options, "-X", "--method") or ("POST" if fields else "GET")).upper()
    if path is None or method not in ("POST", "PATCH", "PUT"):
        return None
    bodies: list[str | None] = []
    for key, text in fields:
        if key == "":
            bodies.extend(json_bodies(text))
        elif key == "body" or key.endswith("[body]"):
            bodies.append(text)
    return API_ROOT.sub("", path.group(1) or "", count=1), bodies or texts, bool(bodies)


def repo_owner(name: str) -> str | None:
    """The owner in [HOST/]OWNER/REPO or in a URL, in lower case; None when that is not what `name` holds, or only the
    shell or GitHub knows it (`$REPO`, `${REPO:-o/proj}`, `{owner}/proj`, `repositories/7`)."""
    parts = (repo_slug(name) or name).lower().split("/")
    if len(parts) not in (2, 3) or parts[0] == "repositories" or ":" in parts[-2]:
        return None
    if re.search(r"[$`{]", name.rpartition("/")[0]):
        return None
    return parts[-2] or None


def someone_elses(guard, named: str | None, here: str | None, start: str, deadline: float) -> bool:
    """Whether a comment goes to a repository whose owner has none of the registered projects (with none registered, or
    none that has an origin: not the checkout's own). `named` is the repository gh is told; without one it takes the
    checkout `here`. False when that cannot be told, a git that fails or is slow included."""

    def at(place: str | None) -> str | None:
        if not place or not os.path.isdir(place):
            return None
        if time.monotonic() > deadline:
            raise Unread("no time left for git")
        origin = guard.git(place, "remote", "get-url", "origin")
        slug = repo_slug(origin.stdout) if origin.returncode == 0 else None
        return repo_owner(slug) if slug else None

    try:
        from harness_lib.registry import load_registry

        told = at(here) if not named or named in OWN_REPO else repo_owner(named)
        if told is None:
            return False
        own = {at(project.path) for project in load_registry()} - {None} or {at(here) or at(start)} - {None}
    except Exception:  # what cannot be told must neither pass the comment nor stop the look at the parts after it
        return False
    return bool(own) and told not in own


# ---------- the pull request and its labels ----------


def gh_object(args: list[str], cwd: str, deadline: float) -> dict:
    left = deadline - time.monotonic()
    if left <= 0:
        raise Unread(f"no time left for gh {' '.join(args[:3])}")
    try:
        data = gh_json(args, cwd, timeout=min(GH_TIMEOUT, left))
    except Problem as err:
        raise Unread(str(err)) from None
    if not isinstance(data, dict):
        raise Unread(f"gh {' '.join(args[:3])} printed no object")
    return data


def labelled(data: dict) -> bool:
    labels = data.get("labels")
    if not isinstance(labels, list):
        raise Unread("gh printed no list of labels")
    return any(isinstance(x, dict) and x.get("name") == MANUAL_LAND for x in labels)


def gated(land: Land, cwd: str, deadline: float) -> tuple[int, bool, dict]:
    """(the PR's number, whether `manual-land` is on it or on a ticket it closes, its view), read from gh in `cwd`;
    Unread when gh cannot tell."""
    selector, fields = land.selector, RULE_FIELDS if land.tool == "gh" else PR_FIELDS
    view = gh_object(["pr", "view", *([selector] if selector else []), "--json", fields], cwd, deadline)
    number = int(selector) if selector.isdigit() else view.get("number")
    if not isinstance(number, int):
        raise Unread(f"gh pr view {selector or '(the current branch)'} named no pull request")
    if labelled(view):
        return number, True, view
    refs = view.get("closingIssuesReferences")
    for ref in refs if isinstance(refs, list) else []:
        ticket = ref.get("number") if isinstance(ref, dict) else None
        if isinstance(ticket, int):
            if labelled(gh_object(["issue", "view", str(ticket), "--json", "labels"], cwd, deadline)):
                return number, True, view
    return number, False, view


# ---------- the owner's prompt ----------


def newest_human(path) -> str:
    """The text of the newest message the owner typed, "" when there is none; Unread when the transcript cannot be
    read."""
    if not isinstance(path, str) or not path:
        raise Unread("the event names no transcript")
    text = ""
    try:
        for message in owner_words.typed_messages(path):
            text = message["text"]
    except OSError as err:
        raise Unread(f"cannot read the transcript: {err.strerror or err}") from None
    return text


def lands(text: str, number: int) -> bool:
    """Whether `text` is the /harness:land command whose arguments start with PR `number`."""
    name, args = COMMAND_NAME.search(text), COMMAND_ARGS.search(text)
    if name is None or name.group(1) != LAND_COMMAND or args is None:
        return False
    first = args.group(1).split()[:1]
    given = PR_NUMBER.match(first[0]) if first else None
    return given is not None and int(given.group(1)) == number


# ---------- the decision ----------


def refused(number: int, waits: str, why: str) -> str:
    return (
        f"PR #{number} waits for the owner: {waits}. Only the owner's own /harness:land {number}, typed in the main "
        f"session, lands it, and {why}. Leave it ready in review and report that it waits for /harness:land {number}. "
        f"{BY_HAND}"
    )


def judged(land: Land, shown: str, here: str, deadline: float, not_the_owner) -> str | None:
    """Why `land`, the part `shown` that runs in `here`, is denied, or None. not_the_owner(P) says why this call is
    not the owner's own /harness:land P, "" when it is. Problem when what decides cannot be read."""
    if land.tool == "harness-work":  # finish leaves a PR that waits for the owner at ready
        gated(land, here, deadline)
        return None
    from harness_lib import autoland, merge_rule  # here, so that a failed import denies a plain merge

    top = autoland.git_call(here, "rev-parse", "--show-toplevel", deadline=deadline).stdout.strip()
    slug = gh_object(["repo", "view", "--json", "nameWithOwner"], top, deadline).get("nameWithOwner")
    if not isinstance(slug, str) or "/" not in slug:
        raise Unread("gh repo view did not name the repository")
    named = (repo_slug(land.repo or "") or land.repo or slug).lower()
    if named not in (slug.lower(), f"github.com/{slug.lower()}"):
        return (
            f"`{shown}` merges a pull request of {land.repo}, and here only those of {slug} can be judged. Run it "
            f"from that project's checkout. {BY_HAND}"
        )
    number, manual, view = gated(land, here, deadline)
    why = not_the_owner(number) if manual else ""
    if why:
        return refused(number, "it is manual-land", why)
    if land.tool == "gh":
        entries = autoland.check_entries(view.get("statusCheckRollup"))
        checks = autoland.overall(entries)
        if checks in ("failure", "pending"):
            bucket, said = ("fail", "failed") if checks == "failure" else ("pending", "are still running")
            names = ", ".join(e["name"] for e in entries if e["bucket"] == bucket)
            return f"PR #{number}: checks {said} at its head ({names}), so it may not be merged. {BY_HAND}"
        verdict, waits = merge_rule.judge(merge_rule.gather_facts(top, slug, number, view, deadline))
        if verdict == merge_rule.REFUSE:
            return f"PR #{number}: {waits}. A plain merge needs what harness-pr land needs. {BY_HAND}"
        waits = "" if verdict == merge_rule.ALLOW else waits
    elif manual or view.get("state") == "MERGED":  # the owner asked for it, or the land only finishes the cleanup
        return None
    else:
        waits = merge_rule.owner_waits(merge_rule.path_facts(top, slug, number, deadline))
    why = not_the_owner(number) if waits else ""
    return refused(number, waits, why) if why else None


def refusal(data: dict, command: str, notes: list, handed: Handed | None = None) -> str | None:
    """The deny reason for `command`, or None; a land let through on an error adds its line to `notes`. `handed` is set
    when `command` is what a part of the session's own command has a pane or a job run."""
    guard = branch_guard()
    agent, agent_type = data.get("agent_id"), data.get("agent_type")
    own = handed is None
    if own:
        subrole = bool(agent_type or (agent and agent not in MAIN_AGENTS) or roles.bound_role())
        handed = Handed(hook_cwd(data), time.monotonic() + BUDGET, "", subrole)
    elif time.monotonic() > handed.deadline:
        return NO_TIME_REASON
    cwd, deadline, moved, subrole = handed  # moved: the first part that moves a head, as shown
    state = {"cwd": cwd}
    fed, may_post = bool(INPUT.search(command)), "gh" in command
    prompt, before, before_args = [], None, []  # prompt: the newest human entry's text, once read
    written = {}  # the files an earlier part writes: the text it gives them, None when only the shell knows it

    def not_the_owner(number: int) -> str:
        if subrole:
            return f"this call comes from a subagent ({agent_type or 'unnamed'})"
        if agent in MAIN_AGENTS:
            return f"this call comes from the main {MAIN_AGENTS[agent]} session, which may only finish it"
        if not prompt:
            prompt.append(newest_human(data.get("transcript_path")))
        return "" if lands(prompt[0], number) else f"the newest prompt the owner typed is not /harness:land {number}"

    for part, name, args in guard.walk(state, command):
        raw_args = args
        args = [spelled_out(guard, word) for word in args]
        fed = fed or "|" in part.lead.replace("||", "")
        if subrole:
            why = role_refusal(guard, name, args)
            if why:
                return why
        hands_on, here = [], state["cwd"]
        if args != raw_args and name in guard.SHELLS | {"eval"}:
            hands_on = [guard.shell_script(name, args, part) or ""]
        if name == "claude":
            if land_launch(args, part, before, before_args, in_pane=not own):
                return LAUNCH_REASON
            if prompts_a_chat(args, fed):
                return RESUME_REASON
            hands_on = [last(parsed(args, CLAUDE_VALUES, CLAUDE_LISTS, CLAUDE_MAYBE)[1], "--exec") or ""]
        if name == "cmux":
            told = cmux_json(guard, args, part, before, before_args)
            if types_into_a_pane(guard, args, told or []):
                return TYPING_REASON
            if told is None:
                return JSON_REASON
            folder = guard.option_value(args, ("--cwd", "--working-directory"))
            here = guard.absolute(folder, state["cwd"]) if folder else state["cwd"]
            hands_on = pane_commands(guard, args, told)
            if any(types_into_a_chat(guard, text) for text in hands_on):
                return TYPING_REASON
        for text in filter(None, hands_on):
            why = refusal(data, text, notes, Handed(here, deadline, moved, subrole))
            if why:
                return why
        front = part.words[: -len(args) - 1]  # the assignments and wrappers before the command word
        gh_repo = next((w[len("GH_REPO=") :] for w in front if w.startswith("GH_REPO=")), None)
        if name == "gh":

            def read(path: str, part=part, where=state["cwd"]) -> str | None:
                if path == "-":
                    return "\n".join(part.heredocs + part.inputs) or None
                path = guard.absolute(path, where)
                if path is None or path in written:
                    return written.get(path)
                try:
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        return fh.read(BODY_LIMIT)
                except OSError:
                    return None

            posted = comment(args, read)
            if posted:
                marks = [bool(text) and any(mark in text for mark in owner_words.MARKS) for text in posted[1]]
                if not (all(marks) if posted[2] else any(marks)):
                    named = gh_repo if not posted[0] or posted[0] in OWN_REPO else posted[0]
                    if not someone_elses(guard, named, state["cwd"], cwd, deadline):
                        return COMMENT_REASON
        if may_post:
            text = "\n".join(part.heredocs) if name in ("cat", "tee") else ""
            written.update((path, text or None) for _, path, _, _ in guard.writes(part, name, args, state["cwd"]) if path)
        before, before_args = part, args
        if any(os.path.basename(word) == "xargs" for word in front):
            args = [*args, "$(xargs)"]  # it adds words only the shell knows
        land = finishing(guard, name, args) or landing(guard, name, args)
        if moved and land is not None and land.tool == "gh":
            return (
                f"`{moved}` moves a pull request's head earlier in this command, so `{guard.shown(part.text)}` could "
                "merge a commit no check ran on. Run the merge on its own once the new head's checks have run. "
                f"{BY_HAND}"
            )
        if not moved and moves_head(guard, name, args):
            moved = guard.shown(part.text)
        if land is None:
            continue
        if land.tool == "gh" and not land.repo:
            land = land._replace(repo=gh_repo)
        shown = guard.shown(part.text)
        here = guard.absolute(land.path, state["cwd"]) if land.path else state["cwd"]
        if land.tool == "harness-work" and not (here and os.path.isdir(here)):
            here = cwd
        if land.selector is None or here is None or SHELL_ONLY.search(land.repo or ""):
            return (
                f"Only the shell knows which pull request, repository or directory `{shown}` means, so it is refused, "
                f"not judged. Retry it with the number and the names written out. {BY_HAND}"
            )
        try:
            why = judged(land, shown, here, deadline, not_the_owner)
        except Exception as err:
            unread = isinstance(err, Problem)
            said = f"`{shown}` cannot be judged ({err if unread else repr(err)})"
            if land.tool != "gh" and not unread:
                notes.append(f"{said}; it was let through")
                continue
            why = f"{said}, so it is refused. Retry it once gh and git answer. {BY_HAND}"
        if why:
            return why
    return None


def main() -> int:
    data = read_input()
    tool_input = data.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if data.get("tool_name") != "Bash" or not isinstance(command, str) or not LANDING_WORD.search(command):
        return 0
    notes: list = []
    reason = refusal(data, command, notes)
    if reason:
        deny(reason)
        return 0
    for note in notes:
        sys.stderr.write(f"land_owner.py: {note}\n")
    return 0


if __name__ == "__main__":
    # fail open: a broken hook must never trap the agent
    sys.exit(run_fail_open("land_owner.py", main))
