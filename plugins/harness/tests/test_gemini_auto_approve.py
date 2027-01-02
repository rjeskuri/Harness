"""Tests for the approvals of hooks/gemini_pretool.py (#993): agy does not ask for a command that leaves its sandbox
when every part of it is allowed by the shared rules, nor for the removal of temporary files.

Nothing in these tables is ever run: a test hands the hook agy's PreToolUse event and reads its answer, None when it
prints nothing (no decision, so agy's own rules and prompt follow). Any other expected answer than auto_approve is the
one the hook gave before #993, but for the removals of temporary files, which got force_ask.

Fixtures: HOME, $TMPDIR and the repository (branch topic, so branch_guard has no main to protect) lie in a folder that
is not below the real /tmp, or every "outside" path would be temporary on Linux. $TMPDIR is a link with a trailing
slash, as macOS spells it. The shared rules come from the files `perms_sync.compute_canonical` reads in that HOME. What
must lie in the real /tmp gets a folder of its own there, removed after the test.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gitrepo_support
from guards_support import HOOKS, GuardTestCase, setUpModule, tearDownModule  # noqa: F401

HOOK = HOOKS / "gemini_pretool.py"
REAL_TMP = os.path.realpath("/tmp")
OUTSIDE = tempfile.gettempdir()
if os.path.realpath(OUTSIDE).startswith(REAL_TMP):
    OUTSIDE = "/var/tmp"
CONVERSATION = "conv-993"

ALLOWED = "zsh -c 'git status && python3 x.py'"
SCRIPT = "#!/bin/sh\ndeploy_step() { echo \"$1\"; }\n"

# The ask-first and denied commands, which neither a wrapper nor the argument of ssh may carry past the owner. The second
# spelling of a pair is the same act with an option before the subcommand, or a force push written as a refspec.
FORCE_PUSHES = (
    "git push --force origin topic",
    "git -C src push -f origin topic",
    "git push origin +topic:topic",
)
ASK_FIRST = (
    "gh repo delete o/r --yes",
    "gh release delete v1 --yes",
    "gh -R o/r release delete v1 --yes",
    "gh secret set TOKEN --body x",
    "security add-generic-password -s svc -a me -w x",
    "harness-work backup prune",
    *FORCE_PUSHES,
    "harness-perms allow curl",
    "mail -s hi me@test.invalid",
)
# No shared rule names these, so no wrapper may carry them either. ssh may: test_wrapped_ssh_counts_as_plain_ssh.
UNLISTED_JOB = "launchctl bootout gui/501/com.test.job"
UNLISTED = ("sudo ls /root", UNLISTED_JOB)
WRAPPINGS = (
    ("bare", "{}"),
    ("zsh -c", "zsh -c '{}'"),
    ("bash -c", "bash -c '{}'"),
    ("after &&", "git status && {}"),
    ("nested", "zsh -c \"bash -c '{}'\""),
    ("ssh", 'ssh host "{}"'),
    ("ssh in zsh -c", "zsh -c 'ssh host \"{}\"'"),
)

# Names that change which program a command runs, or what it loads, each beside an allowed command that reads it. A new
# value for one of them runs unseen what nobody was asked about, however harmless the value looks.
CHOOSERS = (
    ("git status", "PATH path IFS HOME XDG_CONFIG_HOME LD_PRELOAD LD_LIBRARY_PATH DYLD_INSERT_LIBRARIES"
                   " DYLD_LIBRARY_PATH GIT_DIR GIT_EXEC_PATH GIT_CONFIG_GLOBAL GIT_CONFIG_COUNT"),
    ("git fetch", "GIT_SSH_COMMAND GIT_SSH GIT_ASKPASS GIT_PROXY_COMMAND"),
    ("git log -1", "GIT_PAGER PAGER LESSOPEN GIT_EXTERNAL_DIFF"),
    ("git commit", "GIT_EDITOR EDITOR VISUAL"),
    ("gh browse", "BROWSER GH_PAGER"),
    ("cd src", "CDPATH"),
    ("sh x.sh", "ENV"),
    ("bash -x x.sh", "BASH_ENV PS4"),
    ("zsh x.sh", "ZDOTDIR"),
    ("node x.js", "NODE_OPTIONS"),
    ("npm test", "npm_config_script_shell"),
    ("uv run pytest -q", "UV_PYTHON"),
    ("rsync -a a b", "RSYNC_RSH"),
    ("ssh host ls", "SSH_ASKPASS"),
    ("make lint", "MAKEFLAGS"),
    ("gcloud config list", "CLOUDSDK_PYTHON"),
    ("harness-red run", "HARNESS_TEST_CMD"),
)
ASSIGNED = (
    ("before a command", "zsh -c '{}=/tmp/x {}'"),
    ("alone", "zsh -c '{}=/tmp/x; {}'"),
    ("in export", "zsh -c 'export {}=/tmp/x; {}'"),
)

# Runs the hook with one function that raises from its call number `after` + 1 on, and leaves the file `fired` when it
# did. The guards the hook starts are processes of their own and stay whole.
FAULT = """
import os, runpy, sys
hook, name, after, fired = sys.argv[1:]
hooks = os.path.dirname(hook)
sys.path[:0] = [hooks, os.path.join(os.path.dirname(hooks), "lib")]
import branch_guard
from harness_lib import perms_sync, prompt_log
owner = {"walk": branch_guard, "compute_canonical": perms_sync, "is_ask_first": prompt_log}[name]
real, calls = getattr(owner, name), []
def broken(*args, **kwargs):
    calls.append(name)
    if len(calls) <= int(after):
        return real(*args, **kwargs)
    open(fired, "w").close()
    raise RuntimeError("fault")
setattr(owner, name, broken)
sys.argv = [hook]
runpy.run_path(hook, run_name="__main__")
"""


def nested_substitutions(command: str, levels: int) -> str:
    return "echo $(" * levels + command + ")" * levels


def nested_shells(command: str, levels: int) -> str:
    for _ in range(levels):
        command = 'zsh -c "' + command.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return command


class GeminiAutoApproveTest(GuardTestCase):
    def setUp(self) -> None:
        with mock.patch.object(tempfile, "tempdir", OUTSIDE):
            super().setUp()
        self.scratch_root = self.tmp / "tmp"
        self.tmpdir = self.tmp / "tmp-link"
        self.tmpdir.symlink_to(self.scratch_root)
        programs = self.tmp / "bin"
        programs.mkdir()
        (programs / "unlisted-tool").write_text("#!/bin/sh\n", encoding="utf-8")
        (programs / "unlisted-tool").chmod(0o755)
        self.env.update(TMPDIR=f"{self.tmpdir}/", PATH=f"{programs}{os.pathsep}{self.env['PATH']}")
        self.repo = self.make_repo(branch="topic")
        self.write(self.repo / "x.sh", SCRIPT)
        self.write(self.repo / "lib.sh", SCRIPT)
        self.manifest = self.home / ".claude" / "harness" / "permissions.json"
        self.claude = self.home / ".claude" / "settings.json"
        self.agy = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        self.write_rules()
        self.log = self.home / ".claude" / "harness" / "prompts" / "events.jsonl"

    def write_rules(self) -> None:
        """Shared rules beside the defaults: an allow, an ask and a deny of the manifest and an ask from Claude's own
        file. agy's own file allows one command that is shared with nobody."""
        self.write(self.manifest, json.dumps(
            {"version": 1, "allow": ["make lint"], "ask": ["docker restart"], "deny": ["gh workflow run"]}))
        self.write(self.claude, json.dumps({"permissions": {"ask": ["Bash(gcloud config set *)"]}}))
        self.write(self.agy, json.dumps({"permissions": {"allow": ["command(terraform plan)", "command(git)"]}}))

    def event(self, command: str, bypass, cwd) -> str:
        args = {"CommandLine": command}
        if bypass is not None:
            args["BypassSandbox"] = bypass
        return json.dumps({
            "hookEventName": "PreToolUse",
            "conversationId": CONVERSATION,
            "cwd": str(cwd or self.repo),
            "toolCall": {"id": "call_1", "name": "run_command", "args": args},
        })

    def read_answer(self, run):
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        return json.loads(run.stdout)["decision"] if run.stdout else None

    def decide(self, command: str, bypass=True, cwd=None, args=(), **env):
        """The hook's decision for `command`, None for no decision. A test's first call is a process of its own."""
        stdin, env = self.event(command, bypass, cwd), dict(self.env, **env)
        if self._ran_a_hook_process:
            with mock.patch.object(tempfile, "tempdir", None):  # read $TMPDIR again, as a new process would
                return self.read_answer(gitrepo_support.run_in_process(HOOK, args, stdin, self.tmp, env))
        self._ran_a_hook_process = True
        return self.read_answer(self.process([str(HOOK), *args], stdin, env))

    def process(self, argv, stdin: str, env: dict):
        return subprocess.run([sys.executable, *argv], input=stdin, capture_output=True, text=True, env=env,
                              cwd=str(self.tmp), timeout=60, check=False)

    def assertDecisions(self, expected, rows, **how) -> None:
        for name, command in rows:
            with self.subTest(name, command=command[:200]):
                self.assertEqual(self.decide(command, **how), expected)

    def logged(self) -> list:
        """The sources of the rows in the prompt log."""
        text = self.log.read_text(encoding="utf-8") if self.log.exists() else ""
        return [json.loads(line)["source"] for line in text.splitlines()]

    def folder_in_tmp(self, prefix: str = "harness-993-") -> Path:
        folder = Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))
        self.addCleanup(shutil.rmtree, folder, True)
        return folder

    # ---- approvals

    def test_allowed_parts_in_a_wrapper_are_approved(self):
        script = self.write(self.tmp / "jobs" / "x.sh", SCRIPT)
        self.assertDecisions("auto_approve", (
            ("a list in zsh -c", ALLOWED),
            ("a script by its path", f"zsh {script}"),
            ("a syntax check, then inline python", 'bash -n x.sh && python3 -c "print(1)"'),
            ("ssh in zsh -c", "zsh -c 'ssh host \"git status && ls -la\"'"),
            ("ssh with options, a pipe", "bash -c 'ssh -o BatchMode=yes me@host \"tail -n 50 /data/a.log | grep x\"'"),
            ("bash on a script with an argument", "bash ./x.sh --fast"),
            ("sh on a script", "sh x.sh"),
            ("a nested shell", "zsh -c \"bash -c 'git status; ls'\""),
            ("builtins and a known folder", "zsh -c 'set -e; cd src && git status'"),
            ("a rule of the manifest", "zsh -c 'make lint'"),
            ("a function of a file read before", "zsh -c '. ./lib.sh && deploy_step one'"),
        ))

    def test_a_function_of_a_file_that_a_read_file_reads_is_approved(self):
        for name, text in (
            ("outer.sh", ". ./lib.sh\n"),
            ("quoted.sh", 'source "./lib.sh"\n'),
            ("absolute.sh", f"# the names of Monday\n. {self.repo}/lib.sh 2027-01-08 > /dev/null\nG=/data\n"),
            ("deep.sh", ". ./outer.sh\n"),
            ("partly.sh", '. "$LIBS/env.sh"\n. ./gone.sh\n. ./lib.sh\n'),
            ("ring-a.sh", ". ./ring-b.sh\n"),
            ("ring-b.sh", ". ./ring-a.sh\nring_step() { :; }\n"),
            ("jobs/outer.sh", ". ./lib.sh\n"),
            ("jobs/reads-near.sh", ". ./near.sh\n"),
            ("jobs/near.sh", "near_step() { :; }\n"),
            ("variable.sh", '. "$LIBS/lib.sh"\n. $LIBS/lib.sh\n'),
            ("missing.sh", ". ./gone.sh\n"),
            ("comment.sh", "# . ./lib.sh\n"),
            ("piped.sh", ". ./pipe\n"),
            ("names.sh", ". ./more-names.sh\n"),
            ("more-names.sh", "harness-perms() { :; }\nunlisted-tool() { :; }\n"),
        ):
            self.write(self.repo / name, text)
        os.mkfifo(self.repo / "pipe")
        self.assertDecisions("auto_approve", (
            ("a file it reads", "zsh -c '. ./outer.sh; deploy_step one'"),
            ("source, and a quoted path", "zsh -c '. ./quoted.sh; deploy_step one'"),
            ("an absolute path with an argument", f"zsh -c '. {self.repo}/absolute.sh; deploy_step \"ls -la /data\"'"),
            ("three files", "bash -c 'source ./deep.sh && deploy_step one'"),
            ("beside links that cannot be read", "zsh -c '. ./partly.sh; deploy_step one'"),
            ("files that read each other", "zsh -c '. ./ring-a.sh; ring_step one'"),
            ("a path from the folder of the shell", "zsh -c '. jobs/outer.sh; deploy_step one'"),
            ("the same after a cd", "zsh -c 'cd jobs && . ./reads-near.sh && near_step one'"),
        ))
        self.assertDecisions(None, (
            ("a name that no file defines", "zsh -c '. ./deep.sh; other_step one'"),
            ("a path from the folder of the file", "zsh -c '. jobs/reads-near.sh; near_step one'"),
            ("a variable in the path", "zsh -c '. ./variable.sh; deploy_step one'"),
            ("a missing file", "zsh -c '. ./missing.sh; deploy_step one'"),
            ("a comment", "zsh -c '. ./comment.sh; deploy_step one'"),
            ("a program on PATH that a file defines too", "zsh -c '. ./names.sh; unlisted-tool one'"),
            ("an ask-first name that a file defines", "zsh -c '. ./names.sh; harness-perms allow curl'"),
            ("an ask-first command as arguments", "zsh -c '. ./outer.sh; deploy_step gh repo delete a/b --yes'"),
            ("the same as one argument", "zsh -c '. ./outer.sh; deploy_step \"gh repo delete a/b --yes\"'"),
            ("a name from a variable", "zsh -c '. ./outer.sh; $TOOL status'"),
            ("a name with a slash", "zsh -c '. ./outer.sh; ./evil/deploy_step one'"),
            ("a builtin", "zsh -c '. ./outer.sh; trap \"sudo ls\" EXIT'"),
        ))
        for name, command in (
            ("files that read each other without the name", "zsh -c '. ./ring-a.sh; other_step one'"),
            ("a pipe", "zsh -c '. ./piped.sh; deploy_step one'"),
        ):
            with self.subTest(name):  # in a process of its own, whose time limit ends a hang
                run = self.process([str(HOOK)], self.event(command, True, None), self.env)
                self.assertIsNone(self.read_answer(run))

    def test_a_plain_data_variable_is_approved(self):
        self.assertDecisions("auto_approve", (
            ("before a command", "HORSETRACK_DATA_DIR=/data uv run pytest -q"),
            ("alone in a wrapper", "zsh -c 'D=/data; ls -la $D'"),
            ("a path below it", "bash -c 'D=/data; ls -la \"$D/raw\"'"),
            ("in export", "zsh -c 'export HORSETRACK_DATA_DIR=/data; python3 x.py'"),
            ("two in one export", "zsh -c 'export HORSETRACK_DATA_DIR=/data OMP_NUM_THREADS=1; uv run pytest -q'"),
            ("alone in a list", "git status && H=/data && git -C src log -1"),
        ))

    def test_a_variable_that_chooses_a_program_is_not_approved(self):
        for command, names in CHOOSERS:
            with self.subTest("a plain name instead", command=command):
                self.assertEqual(self.decide(ASSIGNED[0][1].format("SEASON", command)), "auto_approve")
            for name in names.split():
                self.assertDecisions(None, [(where, form.format(name, command)) for where, form in ASSIGNED])
        self.assertDecisions(None, (
            ("behind a plain name", "D=/data PATH=/tmp/x git status"),
            ("behind a plain name in export", "zsh -c 'export D=/data PATH=/tmp/x; git status'"),
            ("through env", "env D=/data PATH=/tmp/x git status"),
            ("before the value it had", "zsh -c 'PATH=/tmp/x:$PATH git status'"),
        ))

    def test_a_value_that_becomes_more_than_data_is_not_approved(self):
        """A plain name carries a command, an option or a protected path past a check that judges names alone."""
        rules = self.claude
        self.assertDecisions(None, (
            ("a command name", "zsh -c 'X=sudo; $X ls'"),
            ("an ask-first word", "zsh -c 'X=delete; gh repo $X a/b'"),
            ("an ask-first word for ssh", "zsh -c 'X=delete; ssh host \"gh repo $X a/b\"'"),
            ("an ask-first program behind a runner", "zsh -c 'X=harness-perms; uv run $X allow curl'"),
            ("a program behind a runner", "zsh -c 'X=sudo; uv run $X ls'"),
            ("the same under a name that is always harmless", "zsh -c 'CI=sudo; uv run $CI ls'"),
            ("a command line that bash splits", "bash -c 'X=\"sudo ls\"; uv run $X'"),
            ("the end of a word", "zsh -c 'X=do; uv run su$X ls'"),
            ("the later of two values", "zsh -c 'X=ls; X=sudo; uv run $X /root'"),
            ("the value outside a subshell", "zsh -c 'X=sudo; (X=ls); uv run $X /root'"),
            ("a value that a child shell reads", "X=sudo zsh -c 'uv run $X ls'"),
            ("the same through export", "zsh -c 'export X=sudo; bash -c \"uv run \\$X ls\"'"),
            ("options of git that bash splits", "bash -c 'G=\"-c core.pager=x\"; git $G log'"),
            ("options of rsync that bash splits", "bash -c 'O=\"-e x\"; rsync $O a b'"),
            ("options of ssh that bash splits", "bash -c 'O=\"-o ProxyCommand=x\"; ssh $O host ls'"),
            ("options that zsh is told to split", "zsh -c 'O=\"-e x\"; rsync $=O a b'"),
            ("one option, which needs no split", "zsh -c 'O=--rsh=x; rsync $O a b'"),
            ("a substitution", "zsh -c 'D=$(sudo ls); ls $D'"),
            ("a substitution before a command", "D=\"$(sudo ls)\" python3 x.py"),
            ("a substitution in export", "zsh -c 'export D=$(sudo ls); python3 x.py'"),
            ("a rules file that cp replaces", f"zsh -c 'T={rules}; cp x.json $T'"),
            ("a rules file behind a redirection", f"zsh -c 'T={rules.parent}; echo x > \"$T/{rules.name}\"'"),
            ("a rules file as the later value", f"zsh -c 'T=/data/a.json; T={rules}; cp x.json $T'"),
        ))

    def test_git_that_destroys_in_a_folder_from_a_variable_is_not_approved(self):
        """Git works in the folder after -C: only.py and jobs/ are there, and not where the command starts."""
        other = self.make_repo("home/other", branch="topic")
        self.write(other / "only.py", "x = 1\n")
        self.write(other / "jobs" / "a.py", "x = 1\n")
        self.git(other, "add", "-A")
        self.git(other, "commit", "-q", "-m", "Add only.py and jobs")
        self.write(other / "only.py", "x = 2\n")
        self.write(other / "jobs" / "a.py", "x = 2\n")
        assigned = f"zsh -c 'H={other}; {{}}'"
        self.assertDecisions(None, (
            ("a file below $HOME", "git -C $HOME/other checkout only.py"),
            ("a file", assigned.format('git -C "$H" checkout only.py')),
            ("a folder", assigned.format("git -C $H checkout jobs")),
            ("a variable above the folder", f"zsh -c 'H={self.home}; git -C $H/other checkout only.py'"),
            ("a literal folder below the variable", "git -C $HOME -C other checkout only.py"),
            ("behind another option", assigned.format("git --no-pager -C $H checkout only.py")),
            ("the file from a variable too", assigned.format('F=only.py; git -C "$H" checkout "$F"')),
            ("the file alone from a variable", f"zsh -c 'F=only.py; git -C {other} checkout $F'"),
            ("a literal folder", f"git -C {other} checkout only.py"),
        ))
        # The hook's own environment holds another value for H than the one the command gives it.
        self.assertDecisions(None, (("a file, H set before", assigned.format("git -C $H checkout only.py")),),
                             H=str(self.repo))
        for expected, forms in (
            (None, ("checkout -- only.py", "restore only.py", "reset --hard", "clean -fd", "stash drop",
                    "branch -D old")),
            ("auto_approve", ("pull --ff-only", "status", "log -1", "diff", "checkout -b new")),
        ):
            for form in forms:
                self.assertDecisions(expected, (
                    ("below $HOME", f"git -C $HOME/other {form}"),
                    ("assigned", assigned.format(f'git -C "$H" {form}')),
                ))
        self.assertDecisions("auto_approve", (("a branch in a literal folder", f"git -C {other} checkout topic"),))

    def test_ask_first_and_denied_parts_are_never_approved(self):
        for wrapping, form in WRAPPINGS:
            for command in ASK_FIRST if "ssh" in wrapping else ASK_FIRST + UNLISTED:
                with self.subTest(wrapping, command=command):
                    # branch_guard refuses a force push wherever it can see one; ssh's argument is only text to it
                    expected = "deny" if command in FORCE_PUSHES and "ssh" not in wrapping else None
                    self.assertEqual(self.decide(form.format(command)), expected)
            if wrapping not in ("bare", "ssh"):  # agy's own rules pass an allowed command in these two
                with self.subTest(wrapping, control="an allowed command"):
                    self.assertEqual(self.decide(form.format("git log -1")), "auto_approve")
        self.assertDecisions(None, (
            ("an ask of the manifest over a default allow", "zsh -c 'docker restart web'"),
            ("a deny of the manifest below an allow", "zsh -c 'gh workflow run deploy.yml'"),
            ("the same with an option before it", "zsh -c 'gh -R o/r workflow run deploy.yml'"),
            ("an ask of Claude's own file", "zsh -c 'gcloud config set project p'"),
            ("an ask-first name after a file that could define it", "zsh -c '. ./lib.sh && harness-perms allow curl'"),
        ))
        self.assertDecisions("auto_approve", (
            ("beside the deny", "zsh -c 'gh workflow list'"),
            ("beside the ask", "zsh -c 'gcloud config list'"),
        ))

    def test_wrapped_ssh_counts_as_plain_ssh(self):
        """The other machine runs the argument of ssh, so only the ask-first and denied commands keep their prompt there.
        What this Mac runs beside ssh, or before ssh starts, is judged as everywhere else."""
        self.assertDecisions("auto_approve", (
            ("on no list", "zsh -c 'ssh host \"systemctl status x\"'"),
            ("remote sudo", "zsh -c 'ssh host \"sudo systemctl stop x\"'"),
            ("options, and words without quotes", "bash -c 'ssh -p 22 me@host sudo systemctl stop x'"),
            ("a remote list", "zsh -c 'ssh host \"cd /srv/app && sudo ls /root; systemctl status x\"'"),
            ("beside allowed local parts", "zsh -c 'git status && ssh host \"systemctl status x\" | tail -n 5'"),
            ("a substitution the other machine runs", f"zsh -c \"ssh host 'echo \\$({UNLISTED_JOB})'\""),
        ))
        self.assertDecisions(None, (
            ("a denied command", "zsh -c 'ssh host \"gh repo delete a/b\"'"),
            ("a denied command after options, without quotes", "zsh -c 'ssh -p 22 me@host gh -R a/b release delete v1'"),
            ("a denied command behind remote sudo", "zsh -c 'ssh host \"sudo gh -R a/b release delete v1\"'"),
            ("a denied command in a remote shell", "zsh -c 'ssh host \"sh -c \\\"gh -R a/b release delete v1\\\"\"'"),
            ("a mail after another remote command", "zsh -c 'ssh host \"systemctl status x; mail me@test.invalid\"'"),
            ("local sudo after ssh", "zsh -c 'ssh host \"systemctl status x\" && sudo ls /root'"),
            ("local sudo behind a pipe", "zsh -c 'ssh host \"cat /etc/hosts\" | sudo tee /etc/hosts'"),
            ("a local command before ssh", f"zsh -c '{UNLISTED_JOB}; ssh host \"systemctl status x\"'"),
            ("a local command after the wrapper", f"zsh -c 'ssh host \"systemctl status x\"' && {UNLISTED_JOB}"),
            ("a substitution this Mac runs", f"zsh -c 'ssh host \"echo $({UNLISTED_JOB})\"'"),
            ("the same in backquotes", f"zsh -c 'ssh host \"echo `{UNLISTED_JOB}`\"'"),
            ("a substitution the outer shell runs", f"zsh -c \"ssh host 'echo $({UNLISTED_JOB})'\""),
        ))

    def test_unknown_command_is_left_to_agy(self):
        self.assertDecisions(None, (
            ("on no list", "zsh -c 'launchctl list com.test.job'"),
            ("after an allowed part", "git status && curl https://test.invalid"),
            ("another subcommand than the rules name", "zsh -c 'docker rm web'"),
            ("a rule of agy's own file, shared with nobody", "zsh -c 'terraform plan'"),
            ("a function of no file", "zsh -c 'deploy_step one'"),
            ("a function before its file", "zsh -c 'deploy_step one; . ./lib.sh'"),
            ("a function of a file another shell read", "zsh -c '. ./lib.sh' && deploy_step one"),
            ("a program on PATH after a file", "zsh -c '. ./lib.sh && unlisted-tool one'"),
        ))
        self.assertDecisions("auto_approve", (("the subcommand the rules name", "zsh -c 'docker ps'"),))

    def test_a_command_that_cannot_be_read_is_not_approved(self):
        hidden = "launchctl bootout gui/501/com.test.job"
        self.assertDecisions(None, (
            ("an unknown folder", 'cd "$X" && git status'),
            ("an unknown folder in a wrapper", "zsh -c 'cd \"$X\" && git status'"),
            ("eval", "eval 'git status'"),
            ("eval in a wrapper", "zsh -c 'eval git status'"),
            ("a name from a variable", '"$TOOL" status'),
            ("a name from a variable in a wrapper", "zsh -c '$TOOL status'"),
            ("a name from a substitution", "$(which git) status"),
            ("a program from a variable", 'zsh -c "$JOB"'),
            ("a script from a variable", 'zsh "$FILE"'),
            ("a script from a glob", "zsh *.sh"),
            ("a script that is not there", "zsh missing.sh"),
            ("a sourced file from a variable", "zsh -c '. \"$FILE\" && git status'"),
            ("a shell that reads a pipe", "cat x.sh | zsh"),
            ("a shell that reads a file on stdin", "bash -s < x.sh"),
            ("a substitution in a heredoc", f"cat <<EOF\n$({hidden})\nEOF"),
            ("substitutions deeper than the walker goes", nested_substitutions(hidden, 10)),
            ("shells deeper than the walker goes", nested_shells(hidden, 10)),
        ))
        self.assertDecisions("auto_approve", (("a readable neighbour", nested_shells("git status", 2)),))

    def test_a_guard_decision_beats_the_approval(self):
        on_main = self.make_repo("on-main")
        self.write(self.repo / "notes.txt", "not committed\n")
        for name, command, expected, how in (
            ("branch_guard", "zsh -c 'git commit -m x'", "deny", {"cwd": on_main}),
            ("a nested agy", "zsh -c 'git status && agy --print hi'", "deny", {}),
            ("backup_gate over its cap", "zsh -c 'rm -f notes.txt'", "ask", {"HARNESS_BACKUP_CAP_MB": "0"}),
        ):
            with self.subTest(name):
                self.assertEqual(self.decide(command, **how), expected)

    # ---- sessions and calls the change leaves alone

    def test_headless_and_role_sessions_are_unchanged(self):
        temporary = f"rm -f {self.folder_in_tmp()}/a.log"
        for name, how in (
            ("headless", {"HARNESS_HEADLESS": "1"}),
            ("role from the environment", {"HARNESS_ROLE": "coder"}),
            ("role from the arguments", {"args": ("--role", "coder")}),
        ):
            for what, command, expected in (
                ("allowed by agy's own rules", "cd src && git status", None),
                ("a wrapper that no rule of agy names", ALLOWED, "deny"),
                ("a temporary removal", temporary, "deny"),
            ):
                with self.subTest(name, what=what):
                    self.assertEqual(self.decide(command, **how), expected)
        self.agy.unlink()
        with self.subTest("headless without agy's settings"):
            self.assertIsNone(self.decide(ALLOWED, HARNESS_HEADLESS="1"))
        self.assertNotIn("sandbox_bypass", self.logged())
        with self.subTest("the same wrapper where a person can be asked"):
            self.assertEqual(self.decide(ALLOWED), "auto_approve")

    def test_sandboxed_call_gets_no_decision(self):
        for bypass in (None, False):
            self.assertDecisions(None, (
                ("a wrapper", ALLOWED),
                ("a script", "zsh x.sh"),
                ("on no list", "zsh -c 'launchctl list com.test.job'"),
            ), bypass=bypass)
        self.assertEqual(self.logged(), [])

    # ---- removals

    def test_temporary_removals_do_not_ask(self):
        folder = self.folder_in_tmp()
        self.write(folder / "a.log", "x\n")
        self.write(folder / "out" / "b.log", "x\n")
        self.write(self.scratch_root / "c.log", "x\n")
        scratch = self.home / ".gemini" / "antigravity-cli" / "brain" / CONVERSATION / "scratch"
        self.write(scratch / "probe.py", "x = 1\n")
        for name, command in (
            ("a file under /tmp", f"rm -f {folder}/a.log"),
            ("the same by its real path", f"rm -f {os.path.realpath(folder)}/a.log"),
            ("a folder under /tmp", f"rm -rf {folder}/out"),
            ("a file that is gone already", f"rm -f {folder}/gone.log"),
            ("unlink", f"unlink {folder}/a.log"),
            ("a file under $TMPDIR, through its link", f"rm -f {self.tmpdir}/c.log"),
            ("the same by its real path", f"rm -f {self.scratch_root}/c.log"),
            ("the session's own scratch folder", f"rm -f {scratch}/probe.py"),
            ("two temporary files", f"rm -f {folder}/a.log {self.scratch_root}/c.log"),
            ("in a wrapper", f"zsh -c 'rm -f {folder}/a.log'"),
            ("after an allowed command", f"git status && rm -f {folder}/a.log"),
        ):
            for bypass in (True, None):  # left to agy, and never approved by the hook: rm is no shared rule
                with self.subTest(name, bypass=bypass):
                    self.assertIsNone(self.decide(command, bypass=bypass))

    def test_other_removals_still_ask(self):
        outside = self.tmp / "outside"
        self.write(outside / "keep.txt", "keep\n")
        folder = self.folder_in_tmp()
        self.write(folder / "a.log", "x\n")
        (folder / "leads-out").symlink_to(outside)
        gitrepo_support.copy_repo(self.repo, folder / "holder" / "repo")
        self.git(self.repo, "worktree", "add", "-q", "-b", "other", str(folder / "worktree"))
        gitrepo_support.copy_repo(self.repo / ".git", folder / "bare")
        claude = self.folder_in_tmp("claude-")
        daemon = self.folder_in_tmp("cc-daemon-")
        for program in (claude, daemon):
            self.write(program / "session" / "x.log", "x\n")
        brain = self.home / ".gemini" / "antigravity-cli" / "brain"
        self.write(brain / "conv-other" / "scratch" / "probe.py", "x = 1\n")
        self.write(brain / CONVERSATION / "scratch" / "probe.py", "x = 1\n")
        self.write(brain / CONVERSATION / "plan.md", "plan\n")
        rows = (
            ("a link that leads out", f"rm -rf {folder}/leads-out"),
            ("a path through that link", f"rm -rf {folder}/leads-out/keep.txt"),
            (".. that leads out", "rm -f /tmp/../etc/x"),
            ("/tmp itself", "rm -rf /tmp"),
            ("/tmp itself with a slash", "rm -rf /tmp/"),
            ("/tmp by its real path", f"rm -rf {REAL_TMP}"),
            ("$TMPDIR itself", f"rm -rf {self.scratch_root}"),
            ("everything in /tmp", "rm -rf /tmp/*"),
            ("a repository", f"rm -rf {folder}/holder/repo"),
            ("the .git of a repository", f"rm -rf {folder}/holder/repo/.git"),
            ("a bare repository", f"rm -rf {folder}/bare"),
            ("a worktree", f"rm -rf {folder}/worktree"),
            ("a folder that holds a repository", f"rm -rf {folder}/holder"),
            ("Claude's folder", f"rm -rf {claude}"),
            ("a file in Claude's folder", f"rm -f {claude}/session/x.log"),
            ("the same by its real path", f"rm -f {os.path.realpath(claude)}/session/x.log"),
            ("a file in the daemon's folder", f"rm -f {daemon}/session/x.log"),
            ("a variable", "rm -f $X/a.log"),
            ("a variable below /tmp", 'rm -f "/tmp/$NAME"'),
            ("$TMPDIR as a variable", 'rm -f "$TMPDIR/c.log"'),
            ("a substitution", f"rm -f {folder}/$(cat names)"),
            ("braces that lead out", f"rm -rf {folder}/{{a.log,../../../etc}}"),
            ("more targets from xargs", f"ls | xargs rm -f {folder}/a.log"),
            ("an unknown folder", 'cd "$X" && rm -f a.log'),
            ("one temporary target beside another", f"rm -f {folder}/a.log {outside}/keep.txt"),
            ("one temporary removal before another", f"zsh -c 'rm -f {folder}/a.log && rm -f {outside}/keep.txt'"),
            ("another conversation's scratch folder", f"rm -f {brain}/conv-other/scratch/probe.py"),
            ("the session's folder beside its scratch folder", f"rm -f {brain}/{CONVERSATION}/plan.md"),
            ("the scratch folder itself", f"rm -rf {brain}/{CONVERSATION}/scratch"),
        )
        self.assertDecisions("force_ask", rows)
        self.assertDecisions("force_ask", rows[:1], bypass=None)
        # An empty $TMPDIR names no folder, and not the current one.
        self.assertDecisions("force_ask", (("no $TMPDIR", "rm -f .claude/settings.json"),), TMPDIR="")

    # ---- failures and the log

    def test_an_error_never_approves(self):
        codex = self.home / ".codex" / "rules" / "own.rules"
        for name, path, content in (
            ("the manifest is no JSON", self.manifest, b"{not json"),
            ("the manifest is no object", self.manifest, b"[]"),
            ("the manifest holds an entry that is no rule", self.manifest, b'{"deny": ["gh * delete"]}'),
            ("the manifest cannot be opened", self.manifest, None),
            ("Claude's settings are no JSON", self.claude, b"{not json"),
            ("agy's settings are no JSON", self.agy, b"{not json"),
            ("a Codex rules file is no text", codex, b"\xff\xfe"),
        ):
            with self.subTest(name):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.unlink(missing_ok=True)
                if content is None:
                    path.mkdir()  # no file to open, for root too
                    self.assertIsNone(self.decide(ALLOWED))
                    path.rmdir()
                else:
                    path.write_bytes(content)
                    self.assertIsNone(self.decide(ALLOWED))
                    path.unlink()
                self.write_rules()
        with self.subTest("readable again"):
            self.assertEqual(self.decide(ALLOWED), "auto_approve")

        fired = self.tmp / "fired"
        for name, calls in (("compute_canonical", 1), ("is_ask_first", 2), ("walk", 6)):
            for after in range(calls):
                with self.subTest(name, after=after):
                    fired.unlink(missing_ok=True)
                    run = self.process(["-c", FAULT, str(HOOK), name, str(after), str(fired)],
                                       self.event(ALLOWED, True, None), self.env)
                    answer = self.read_answer(run)
                    # A later call may never come: then nothing failed and the approval stands.
                    self.assertTrue(fired.exists() or after, f"the hook never called {name}")
                    if fired.exists():
                        self.assertIsNone(answer)

    def test_approved_call_is_not_logged_as_a_prompt(self):
        with self.subTest("approved"):
            self.assertEqual(self.decide(ALLOWED), "auto_approve")
            self.assertEqual(self.logged(), [])
        self.log.unlink(missing_ok=True)
        with self.subTest("left to agy"):
            self.assertIsNone(self.decide("zsh -c 'launchctl list com.test.job'"))
            self.assertEqual(self.logged(), ["sandbox_bypass"])


if __name__ == "__main__":
    unittest.main()
