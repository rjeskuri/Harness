"""Tests for the harness hooks: notify, session_brief, after_edit, verify_on_stop,
readonly_bash.

Every hook runs end to end as a subprocess of the interpreter running the tests, fed sample
stdin JSON, under a temporary HOME and TMPDIR and in temporary git repositories. Nothing
here touches ~/.claude, the real hook state directory or the notification centre: the
notifiers are fake scripts on a private PATH. Finer checks (each secret pattern, each
handoff format) load the hook's source by path and call its functions directly.

Secret-shaped samples, and the allow marker, are assembled at run time, so this file never
trips the secret scan itself.

Run: python3 -m unittest discover -s plugins/harness/tests -p "test_hooks*.py" -v
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
import uuid
from pathlib import Path
from unittest import mock

from gitrepo_support import copy_repo, make_template, run_in_process

HOOKS = Path(__file__).resolve().parent.parent / "hooks"
SHIM_DIR = HOOKS.parent / "shim"


def without_shim_path(text: str) -> str:
    """The env file's text without the line session_brief adds to put the gh shim's folder on PATH (#448)."""
    return "".join(ln for ln in text.splitlines(keepends=True) if str(SHIM_DIR) not in ln)

SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"

# Secret-shaped samples, split so that no line of this file matches a pattern.
AWS_KEY = "AKIA" + "QWERTYUIOP234567"
SECRET_SAMPLES = [
    ("AWS access key id", 'aws_key_id = "' + AWS_KEY + '"'),
    ("GitHub token", "GH=" + "ghp" + "_" + "a1B2c3D4" * 4 + "e5F6"),
    (
        "GitHub fine-grained token",
        "pat: " + "github" + "_pat_" + "11AAQQ7Y0" + "Zq8Lm4Np2Rs6Tv",
    ),
    ("Slack token", "SLACK=" + "xo" + "xb-" + "2401375-8812-QwErTy"),
    ("Google API key", "maps: " + "AI" + "za" + "SyD4" + "k9" * 15 + "Q"),
    ("Anthropic API key", "ANTHROPIC=" + "sk" + "-ant-" + "api03-" + "Zz9Yy8" * 5),
    ("OpenAI API key", "OPENAI=" + "sk" + "-proj-" + "Ab1Cd2Ef3" * 3),
    ("OpenAI API key", "key: " + "sk" + "-" + "T3BlbkFJ" * 6),
    (
        "Stripe live secret key",
        "stripe = " + "sk" + "_live_" + "4eC39HqLyjWDarjtT1zdp7dc",
    ),
    ("private key block", "-----BEGIN " + "OPENSSH PRIVATE" + " KEY-----"),
    (
        "Jotform-style apiKey",
        "url = https://api.jotform.com/user?api" + "Key=" + "0123abcd" * 4,
    ),
    ("generic secret assignment", "password" + ' = "' + "Pa55w0rdQ" * 3 + '"'),
    ("generic secret assignment", "client_secret" + ": '" + "Zq8Lm4Np2Rs6Tv" * 2 + "'"),
]
PLACEHOLDER_LINES = [
    'aws = "' + AWS_KEY + '"  # example',
    "AWS_KEY=<" + AWS_KEY + ">",
    "key: ${" + AWS_KEY + "}",
    "your_key = " + AWS_KEY,
    "KEY = " + AWS_KEY + "  # Placeholder",
    "KEY = " + AWS_KEY + "  # dummy",
    "KEY = " + AWS_KEY + "  # REDACTED",
    "KEY = " + AWS_KEY + "  # XXXX",
    "AKIA" + "IOSFODNN7EXAMPLE",
]
ALLOW_MARKER = "harness: " + "allow-secrets"
SECRET_ADVICE = (
    " - remove it before continuing; read secrets from the environment or a file that is "
    "gitignored."
)
GUIDANCE = (
    "Fix the root cause and re-run. Don't delete, skip or loosen tests. If a failure "
    "predates your change or is out of scope, say so explicitly."
)

ELLIPSIS = chr(0x2026)
BEL = chr(7)
GIT_IDENTITY = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@test.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@test.invalid",
}
FAKE_NOTIFIER = """#!/bin/sh
name=${0##*/}
for a in "$@"; do printf '%s\\n' "$a"; done > "$FAKE_LOG_DIR/$name.args"
case " $FAKE_FAIL " in *" $name "*) exit 1 ;; esac
exit 0
"""

_SHARED: dict = {}


def setUpModule() -> None:
    """Fixtures built once, because each costs real time on macOS.

    - One bytecode cache for every hook subprocess: the temporary HOME hides python3's
      usual cache, and recompiling the standard library on each run is slow.
    - One fake notifier script, linked under each name: the first exec of a new
      executable costs about 150 ms while macOS assesses it.
    - One committed template repository, copied for each test instead of re-created.
    """
    base = Path(tempfile.mkdtemp(prefix="harness-hooks-shared-")).resolve()
    _SHARED["base"] = base
    _SHARED["pycache"] = str(base / "pycache")
    fake = base / "fake-notifier"
    fake.write_text(FAKE_NOTIFIER)
    fake.chmod(0o755)
    for folder, names in (
        ("bin-both", ("terminal-notifier", "osascript")),
        ("bin-osascript", ("osascript",)),
        ("bin-none", ()),
    ):
        (base / folder).mkdir()
        for name in names:
            os.symlink(fake, base / folder / name)
    # A git that works except for `rev-parse --git-common-dir`, so the main checkout
    # cannot be found while the repository itself still answers.
    real_git = shutil.which("git", path=SYSTEM_PATH) or "/usr/bin/git"
    (base / "bin-git-no-common").mkdir()
    no_common = base / "bin-git-no-common" / "git"
    no_common.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = "--git-common-dir" ]; then echo "fatal: simulated" >&2; exit 128; fi\n'
        "done\n"
        f'exec {shlex.quote(real_git)} "$@"\n'
    )
    no_common.chmod(0o755)
    template = base / "template"
    make_template(template, dict(GIT_IDENTITY, HOME=str(base), PATH=SYSTEM_PATH))
    _SHARED["template"] = template


def tearDownModule() -> None:
    base = _SHARED.pop("base", None)
    if base:
        shutil.rmtree(base, ignore_errors=True)


def load_hook(name: str) -> types.ModuleType:
    """Import a hook script by path without running its main() or writing bytecode."""
    path = HOOKS / f"{name}.py"
    module = types.ModuleType(f"harness_hook_{name}")
    module.__file__ = str(path)
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), module.__dict__)
    return module


class HookTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="harness-hooks-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.tmpdir = self.tmp / "tmp"
        for d in (self.home, self.tmpdir):
            d.mkdir()
        # Built from scratch, so nothing leaks in from a Claude Code session running the
        # tests (CLAUDE_PROJECT_DIR, CLAUDE_VERIFY_CMD, HARNESS_*).
        self.env = dict(
            GIT_IDENTITY,
            HOME=str(self.home),
            TMPDIR=str(self.tmpdir),
            PATH=SYSTEM_PATH,
            LANG="en_US.UTF-8",
            PYTHONPYCACHEPREFIX=_SHARED["pycache"],
            GIT_CEILING_DIRECTORIES=str(self.tmp),
        )

    def run_hook(
        self, name: str, payload, env: dict | None = None, timeout: float = 60
    ):
        stdin = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run(
            [sys.executable, str(HOOKS / name)],
            input=stdin,
            capture_output=True,
            text=True,
            env=dict(self.env, **(env or {})),
            cwd=str(self.tmp),
            timeout=timeout,
        )

    def git(self, repo: Path, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            env=self.env,
        )

    def make_repo(self, name: str = "proj", commit: bool = True) -> Path:
        """A git repo on branch main: README.md in one commit "Initial commit", or empty."""
        repo = self.tmp / name
        if commit:
            copy_repo(_SHARED["template"], repo)
        else:
            repo.mkdir(parents=True)
            self.git(repo, "init", "-q")
            self.git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
        return repo

    def state_dir(self, root: Path) -> Path:
        key = os.path.normcase(str(Path(root).resolve())).encode("utf-8")
        return self.tmpdir / "claude-harness" / hashlib.sha1(key).hexdigest()[:12]

    def write(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


# ---------------------------------------------------------------- notify.py


class NotifyTests(HookTestCase):
    PAYLOAD = {
        "session_id": "abc123",
        "transcript_path": "/dev/null",
        "cwd": "/Users/someone/projects/myrepo",
        "permission_mode": "default",
        "hook_event_name": "Notification",
        "message": "Claude needs your permission to use Bash",
        "title": "Permission needed",
        "notification_type": "permission_prompt",
    }

    def notify(self, payload=None, notifiers: str = "none", **env: str):
        """Run the hook with only the fake notifiers in bin-<notifiers> on PATH."""
        env.setdefault("PATH", str(_SHARED["base"] / f"bin-{notifiers}"))
        env.setdefault("FAKE_LOG_DIR", str(self.tmp))
        r = self.run_hook(
            "notify.py", self.PAYLOAD if payload is None else payload, env
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def args_of(self, name: str) -> list[str]:
        return (self.tmp / f"{name}.args").read_text().splitlines()

    def test_terminal_notifier_names_repo_and_uses_defaults(self):
        r = self.notify(notifiers="both")
        self.assertEqual(r.stdout, "")
        self.assertFalse((self.tmp / "osascript.args").exists())
        args = self.args_of("terminal-notifier")
        self.assertEqual(
            dict(zip(args[::2], args[1::2])),
            {
                "-title": "Permission needed",
                "-subtitle": "myrepo",
                "-message": "Claude needs your permission to use Bash",
                "-group": "claude-code-abc123",
                "-activate": "com.microsoft.VSCode",
                "-sound": "Glass",
            },
        )

    def test_app_and_sound_come_from_environment_and_empty_disables(self):
        self.notify(
            notifiers="both",
            HARNESS_NOTIFY_APP="com.googlecode.iterm2",
            HARNESS_NOTIFY_SOUND="Ping",
        )
        args = self.args_of("terminal-notifier")
        self.assertEqual(args[args.index("-activate") + 1], "com.googlecode.iterm2")
        self.assertEqual(args[args.index("-sound") + 1], "Ping")

        self.notify(notifiers="both", HARNESS_NOTIFY_APP="", HARNESS_NOTIFY_SOUND="")
        args = self.args_of("terminal-notifier")
        self.assertNotIn("-activate", args)
        self.assertNotIn("-sound", args)

    def test_osascript_when_terminal_notifier_is_missing(self):
        payload = dict(self.PAYLOAD, message='Say "hi"\nnow')
        del payload["title"]
        r = self.notify(payload, notifiers="osascript")
        self.assertEqual(r.stdout, "")
        self.assertEqual(
            self.args_of("osascript"),
            [
                "-e",
                'display notification "Say \\"hi\\" now" with title "Claude Code" '
                'subtitle "myrepo" sound name "Glass"',
            ],
        )

    def test_failed_terminal_notifier_falls_back_to_osascript(self):
        r = self.notify(notifiers="both", FAKE_FAIL="terminal-notifier")
        self.assertEqual(r.stdout, "")
        self.assertTrue((self.tmp / "terminal-notifier.args").exists())
        self.assertEqual(self.args_of("osascript")[0], "-e")

    def test_terminal_bell_when_nothing_can_notify(self):
        r = self.notify()
        self.assertEqual(json.loads(r.stdout), {"terminalSequence": BEL})

    def test_bad_stdin_still_exits_zero(self):
        r = self.notify("this is not json")
        self.assertEqual(json.loads(r.stdout), {"terminalSequence": BEL})


# ---------------------------------------------------------------- session_brief.py


class SessionBriefTests(HookTestCase):
    def brief(self, cwd: Path, source: str = "startup"):
        payload = {
            "session_id": "sess-1",
            "transcript_path": "/dev/null",
            "cwd": str(cwd),
            "permission_mode": "default",
            "hook_event_name": "SessionStart",
            "source": source,
        }
        r = self.run_hook("session_brief.py", payload)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def output(self, cwd: Path, source: str = "startup") -> dict:
        data = json.loads(self.brief(cwd, source).stdout)
        self.assertEqual(list(data), ["hookSpecificOutput"])
        out = data["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "SessionStart")
        self.assertIsInstance(out["additionalContext"], str)
        return out

    def test_full_brief_shape_and_sections(self):
        repo = self.make_repo()
        (repo / "README.md").write_text("changed\n")
        self.write(repo / "notes.txt", "untracked\n")
        steps = "".join(f"{n}. Step {n}\n" for n in range(1, 15))
        self.write(
            repo / "docs/agent/handoff.md",
            "# Handoff\n\n## Goal\nShip the hooks.\n\n## Next steps\n\n"
            + steps
            + "\n## Decisions\n- Decided something\n",
        )
        self.write(repo / "docs/PROGRESS.md", "## Today\nNext: from progress\n")
        newest = self.write(repo / "docs/agent/specs/2026-10-01-a.md", "spec a\n")
        older = self.write(repo / "docs/agent/specs/2026-10-07-b.md", "spec b\n")
        self.write(repo / "docs/agent/specs/.DS_Store", "")
        os.utime(older, (time.time() - 3600, time.time() - 3600))
        os.utime(newest, None)
        features = [
            {"description": "Login works", "passes": True},
            {"description": "Export CSV", "passes": False},
            {"name": "Dark mode", "passes": False},
            {"description": "Undo", "passes": False},
            {"description": "Sync", "passes": False},
        ]
        self.write(repo / "docs/plans/feature_list.json", json.dumps(features))
        today = dt.date.today()
        last_month = today.replace(day=1) - dt.timedelta(days=1)
        self.write(
            repo / "worklog/worklog.csv",
            "date,hours,blocks,description,source,zone\n"
            f"{last_month.isoformat()},9.00,,old,auto,\n"
            f'{today.strftime("%Y-%m")}-01,1.50,"10:00-11:30","Built, tested",auto,+02:00\n'
            f"{today.isoformat()},0.75,,Call,manual,\n",
        )

        out = self.output(repo)
        self.assertEqual(out["sessionTitle"], "proj")
        lines = out["additionalContext"].splitlines()
        self.assertLessEqual(len(lines), 40)
        self.assertRegex(
            lines[0],
            r"^## Session brief: proj on main, 4 uncommitted, last commit .+: Initial commit$",
        )
        start = lines.index("Next steps (docs/agent/handoff.md):")
        self.assertEqual(
            lines[start + 1 : start + 13], [f"{n}. Step {n}" for n in range(1, 13)]
        )
        self.assertNotIn("13. Step 13", lines)
        self.assertNotIn("- Decided something", lines)
        self.assertNotIn(
            "Next: from progress", lines
        )  # the handoff wins over PROGRESS.md
        self.assertIn("Latest spec: docs/agent/specs/2026-10-01-a.md", lines)
        start = lines.index("Not passing yet (docs/plans/feature_list.json, 4 of 5):")
        self.assertEqual(
            lines[start + 1 : start + 4], ["- Export CSV", "- Dark mode", "- Undo"]
        )
        self.assertEqual(lines[-1], "Hours this month: 2.25")

    def test_progress_next_lines_without_a_handoff(self):
        repo = self.make_repo()
        self.write(repo / "docs/PROGRESS.md", "## 2026-10-05\n- Did B\nNext: ship it\n")
        lines = self.output(repo)["additionalContext"].splitlines()
        self.assertEqual(lines[1:], ["docs/PROGRESS.md (2026-10-05):", "Next: ship it"])

    def test_session_title_only_on_startup(self):
        repo = self.make_repo()
        for source in ("resume", "compact"):
            out = self.output(repo, source)
            self.assertNotIn("sessionTitle", out)
            self.assertTrue(
                out["additionalContext"].startswith("## Session brief: proj on main")
            )

    def test_skips_project_with_its_own_session_start_hook(self):
        repo = self.make_repo()
        self.write(repo / "docs/agent/handoff.md", "## Next steps\n1. Something\n")
        settings = repo / ".claude/settings.json"
        self.write(settings, json.dumps({"hooks": {"PreToolUse": [{"hooks": []}]}}))
        self.assertIn("1. Something", self.output(repo)["additionalContext"])
        own = {
            "hooks": {
                "SessionStart": [{"hooks": [{"type": "command", "command": "true"}]}]
            }
        }
        self.write(settings, json.dumps(own))
        self.assertEqual(self.brief(repo).stdout, "")

    def test_not_a_git_repo_reads_sections_from_the_directory(self):
        plain = self.tmp / "plain"
        self.write(plain / "docs/agent/handoff.md", "## Next steps\n1. Something\n")
        out = self.output(plain)
        self.assertEqual(
            out["additionalContext"].splitlines(),
            [
                "## Session brief: plain",  # no git facts
                "Next steps (docs/agent/handoff.md):",
                "1. Something",
            ],
        )
        self.assertEqual(out["sessionTitle"], "plain")

    def test_repo_without_commits_and_from_a_subdirectory(self):
        repo = self.make_repo(commit=False)
        sub = repo / "src" / "pkg"
        sub.mkdir(parents=True)
        self.assertEqual(
            self.output(sub)["additionalContext"],
            "## Session brief: proj on main, 0 uncommitted, no commits yet",
        )

    def test_bad_stdin_fails_open(self):
        r = self.run_hook(
            "session_brief.py", "{not json", {"CLAUDE_PROJECT_DIR": str(self.tmp)}
        )
        self.assertEqual(r.returncode, 0)


class SessionProjectExportTests(HookTestCase):
    """Ticket #205: Claude Code sets CLAUDE_PROJECT_DIR for hook processes only, never for the
    session's Bash calls, so the SessionStart hook appends `export HARNESS_SESSION_PROJECT=<the
    project dir, shell-quoted>` to the file CLAUDE_ENV_FILE names, which every later Bash call
    sources first. Checked by what a shell that sources the file sees, never by the hook's code."""

    EARLIER = "export EARLIER_HOOK_VALUE='kept'\n"

    def setUp(self) -> None:
        super().setUp()
        # Shells that source the file: bash always, zsh (the macOS login shell) and sh when present.
        self.shells = [s for s in ("/bin/bash", "/bin/zsh", "/bin/sh") if os.path.exists(s)]
        self.assertIn("/bin/bash", self.shells)

    def project(self, name: str) -> Path:
        path = self.tmp / name
        path.mkdir(parents=True)
        return path

    def projects(self) -> list[Path]:
        """Project folders whose names a careless quoting would break or expand."""
        return [
            self.project("plain"),
            self.project("my project"),
            self.project("it's a \"quoted\" dir"),
            self.project("$HOME and `id`; echo pwned & $(touch gotcha)"),
            self.project("tab\there back\\slash"),
            self.project("ünïcødé prøject"),
        ]

    def env_file(self, text: str = EARLIER) -> Path:
        path = self.tmp / "envfiles" / f"env-{len(list(self.tmp.glob('envfiles/*')))}.sh"
        return self.write(path, text)

    def payload(self, cwd: Path, source: str = "startup") -> dict:
        return {
            "session_id": "sess-1",
            "transcript_path": "/dev/null",
            "cwd": str(cwd),
            "permission_mode": "default",
            "hook_event_name": "SessionStart",
            "source": source,
        }

    def brief_of(self, r) -> str:
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "SessionStart")
        return out["additionalContext"]

    def sourced(self, env_file: Path, shell: str = "/bin/bash") -> dict:
        """What a fresh `shell` that sources `env_file` exports to a child process: the two values
        these tests set, read back by the interpreter as it sees its own environment."""
        probe = (
            "import json, os; print(json.dumps({k: os.environ.get(k) for k in "
            "('HARNESS_SESSION_PROJECT', 'EARLIER_HOOK_VALUE')}))"
        )
        env = {k: v for k, v in self.env.items() if k != "HARNESS_SESSION_PROJECT"}
        r = subprocess.run(
            [shell, "-c", '. "$1" && exec "$2" -c "$3"', "sh", str(env_file), sys.executable, probe],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(self.tmpdir),
            timeout=30,
        )
        self.assertEqual(r.returncode, 0, f"{shell} could not source {env_file}: {r.stderr}")
        return json.loads(r.stdout)

    def assertOneExportAppended(self, env_file: Path, before: str, project: Path) -> None:
        after = env_file.read_text(encoding="utf-8")
        self.assertTrue(after.startswith(before), f"earlier content was not kept: {after!r}")
        added = without_shim_path(after[len(before):])
        self.assertEqual(added.count("\n"), 1, f"not exactly one line appended: {added!r}")
        self.assertTrue(added.endswith("\n"), added)
        self.assertTrue(added.startswith("export HARNESS_SESSION_PROJECT="), added)
        for shell in self.shells:
            with self.subTest(shell=shell):
                self.assertEqual(
                    self.sourced(env_file, shell),
                    {"HARNESS_SESSION_PROJECT": str(project), "EARLIER_HOOK_VALUE": "kept"},
                )
        self.assertFalse((self.tmpdir / "gotcha").exists(), "sourcing the file ran a command")

    # ---- broad: the export, for every kind of project path, and the brief unchanged

    def test_appends_one_export_of_the_project_dir(self):
        for project in self.projects():
            with self.subTest(project=project.name):
                plain = self.run_hook("session_brief.py", self.payload(project),
                                      {"CLAUDE_PROJECT_DIR": str(project)})
                env_file = self.env_file()
                r = self.run_hook(
                    "session_brief.py",
                    self.payload(project),
                    {"CLAUDE_PROJECT_DIR": str(project), "CLAUDE_ENV_FILE": str(env_file)},
                )
                self.assertOneExportAppended(env_file, self.EARLIER, project)
                # The brief is the one the session gets without an env file.
                self.assertEqual(self.brief_of(r), self.brief_of(plain))

    def test_the_value_is_claude_project_dir_not_the_payload_cwd(self):
        project = self.project("the project")
        sub = self.project("the project/src/pkg")
        env_file = self.env_file()
        r = self.run_hook(
            "session_brief.py",
            self.payload(sub),
            {"CLAUDE_PROJECT_DIR": str(project), "CLAUDE_ENV_FILE": str(env_file)},
        )
        self.brief_of(r)
        self.assertOneExportAppended(env_file, self.EARLIER, project)

    def test_appends_on_each_source_and_never_truncates(self):
        # One line per session start, resume or compaction, each after what was there before.
        project = self.project("proj one")
        env_file = self.env_file()
        before = self.EARLIER
        for source in ("startup", "resume", "compact"):
            with self.subTest(source):
                r = self.run_hook(
                    "session_brief.py",
                    self.payload(project, source),
                    {"CLAUDE_PROJECT_DIR": str(project), "CLAUDE_ENV_FILE": str(env_file)},
                )
                self.assertTrue(self.brief_of(r).startswith("## Session brief: proj one"))
                self.assertOneExportAppended(env_file, before, project)
                before = env_file.read_text(encoding="utf-8")

    def test_an_empty_or_unterminated_env_file(self):
        # The file Claude Code hands over may be empty, or end in a line another hook left unterminated: the
        # export still parses on its own line and the earlier value survives.
        project = self.project("p q")
        for name, text, expected_earlier in (
            ("empty", "", None),
            ("unterminated", "export EARLIER_HOOK_VALUE=kept", "kept"),
        ):
            with self.subTest(name):
                env_file = self.env_file(text)
                r = self.run_hook(
                    "session_brief.py",
                    self.payload(project),
                    {"CLAUDE_PROJECT_DIR": str(project), "CLAUDE_ENV_FILE": str(env_file)},
                )
                self.brief_of(r)
                self.assertTrue(env_file.read_text(encoding="utf-8").startswith(text))
                for shell in self.shells:
                    self.assertEqual(
                        self.sourced(env_file, shell),
                        {"HARNESS_SESSION_PROJECT": str(project), "EARLIER_HOOK_VALUE": expected_earlier},
                        shell,
                    )

    def test_exports_even_when_the_project_has_its_own_session_start_hook(self):
        # The brief steps aside for a project's own SessionStart hook; the export is a guard for harness-red's
        # settings, so it does not.
        project = self.project("own hook")
        self.write(
            project / ".claude/settings.json",
            json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "true"}]}]}}),
        )
        env_file = self.env_file()
        r = self.run_hook(
            "session_brief.py",
            self.payload(project),
            {"CLAUDE_PROJECT_DIR": str(project), "CLAUDE_ENV_FILE": str(env_file)},
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Session brief", r.stdout)
        self.assertOneExportAppended(env_file, self.EARLIER, project)

    # ---- no file to write: nothing written, the brief as always

    def test_without_a_writable_env_file_the_brief_still_works(self):
        project = self.project("proj")
        expected = self.brief_of(
            self.run_hook("session_brief.py", self.payload(project), {"CLAUDE_PROJECT_DIR": str(project)})
        )
        self.assertTrue(expected.startswith("## Session brief: proj"))
        missing_dir = self.tmp / "no-such-dir" / "env.sh"
        a_dir = self.project("a-directory")
        readonly = self.env_file()
        readonly.chmod(0o444)
        self.addCleanup(readonly.chmod, 0o644)
        # With nothing to export (CLAUDE_PROJECT_DIR unset or blank), a writable env file gains no export (the
        # shim's PATH line aside, #448).
        writable = self.env_file()
        cases = [("unset", None, str(project)), ("blank", "", str(project)),
                 ("missing directory", missing_dir, str(project)), ("a directory", a_dir, str(project)),
                 ("CLAUDE_PROJECT_DIR unset", writable, None), ("CLAUDE_PROJECT_DIR blank", writable, " ")]
        if os.geteuid() != 0:  # root writes through 0444
            cases.append(("read-only file", readonly, str(project)))
        for name, target, project_dir in cases:
            with self.subTest(name):
                env = {}
                if project_dir is not None:
                    env["CLAUDE_PROJECT_DIR"] = project_dir
                if target is not None:
                    env["CLAUDE_ENV_FILE"] = str(target)
                r = self.run_hook("session_brief.py", self.payload(project), env)
                self.assertEqual(self.brief_of(r), expected)
                self.assertFalse(missing_dir.parent.exists(), "a folder was created for the env file")
                self.assertEqual(list(a_dir.iterdir()), [])
                self.assertEqual(readonly.read_text(encoding="utf-8"), self.EARLIER)
                self.assertEqual(without_shim_path(writable.read_text(encoding="utf-8")), self.EARLIER)

    # ---- the registration: every source a Bash call can follow gets the export

    def registered(self, source: str) -> list[list[str]]:
        """argv of every SessionStart hook hooks.json runs for `source` (matcher as a full-match regex;
        empty, `*` or absent matches all), as Claude Code would expand ${CLAUDE_PLUGIN_ROOT}."""
        root = str(HOOKS.parent)
        data = json.loads((HOOKS / "hooks.json").read_text(encoding="utf-8"))
        argvs = []
        for entry in data["hooks"].get("SessionStart", []):
            matcher = entry.get("matcher")
            if matcher not in (None, "", "*") and not re.fullmatch(matcher, source):
                continue
            for hook in entry.get("hooks", []):
                self.assertEqual(hook.get("type"), "command", hook)
                if "args" in hook:
                    cmd = sys.executable if hook["command"] == "python3" else hook["command"]
                    argvs.append([cmd, *(a.replace("${CLAUDE_PLUGIN_ROOT}", root) for a in hook["args"])])
                else:
                    argvs.append(["/bin/sh", "-c", hook["command"]])
        return argvs

    def test_hooks_json_exports_on_startup_resume_clear_compact_and_fork(self):
        project = self.project("registered proj")
        bindir = self.project("bin")
        shim = self.write(bindir / "python3", f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        shim.chmod(0o755)
        for source in ("startup", "resume", "clear", "compact", "fork"):
            with self.subTest(source):
                argvs = self.registered(source)
                self.assertTrue(argvs, f"no SessionStart hook runs on {source}")
                env_file = self.env_file()
                env = dict(
                    self.env,
                    PATH=f"{bindir}:{SYSTEM_PATH}",
                    CLAUDE_PLUGIN_ROOT=str(HOOKS.parent),
                    CLAUDE_PROJECT_DIR=str(project),
                    CLAUDE_ENV_FILE=str(env_file),
                )
                briefs = []
                for argv in argvs:
                    r = subprocess.run(
                        argv,
                        input=json.dumps(self.payload(project, source)),
                        capture_output=True,
                        text=True,
                        env=env,
                        cwd=str(self.tmp),
                        timeout=60,
                    )
                    self.assertEqual(r.returncode, 0, r.stderr)
                    if r.stdout.strip():
                        ctx = json.loads(r.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")
                        briefs.append(ctx)
                self.assertOneExportAppended(env_file, self.EARLIER, project)
                if source not in ("clear", "fork"):  # after /clear or a fork the brief may or may not be printed
                    self.assertTrue(
                        any(b.startswith("## Session brief: registered proj") for b in briefs), briefs
                    )


class ForeignSessionEnvTests(HookTestCase):
    """Ticket #345: a background session claimed from a spare that another project's session started
    inherits that project's settings `env` and its HARNESS_SESSION_PROJECT. Claude Code overlays this
    project's settings, but a key only the other project set survives. So when the hook's own
    HARNESS_SESSION_PROJECT names another project than CLAUDE_PROJECT_DIR, session_brief makes each
    harness key (HARNESS_* other than HARNESS_SESSION_PROJECT, CLAUDE_VERIFY_CMD, CLAUDE_VERIFY_TIMEOUT)
    that none of this project's settings files sets (~/.claude/settings.json, <project>/.claude/
    settings.json and settings.local.json) disappear from the session's later Bash calls, through
    CLAUDE_ENV_FILE, and the brief names each dropped key and the project it came from. Checked by what
    a shell that sources the file sees (the inherited environment, then the file), never by its text."""

    EARLIER = "export EARLIER_HOOK_VALUE='kept'\n"

    def setUp(self) -> None:
        super().setUp()
        self.shells = [s for s in ("/bin/bash", "/bin/zsh", "/bin/sh") if os.path.exists(s)]
        self.assertIn("/bin/bash", self.shells)
        self.proj = self.make_repo("proj")
        self.other = self.make_repo("okinawa")  # the project whose session started the spare
        self.files = 0

    def env_file(self) -> Path:
        self.files += 1
        return self.write(self.tmp / "envfiles" / f"env-{self.files}.sh", self.EARLIER)

    def start(self, inherited: dict, project: Path | None = None, source: str = "startup"):
        """session_brief at SessionStart in a claimed spare: CLAUDE_PROJECT_DIR is this session's project,
        everything in `inherited` came with the spare. Returns (the hook's result, the env file)."""
        project = project or self.proj
        env_file = self.env_file()
        payload = {
            "session_id": "sess-345",
            "transcript_path": "/dev/null",
            "cwd": str(project),
            "permission_mode": "default",
            "hook_event_name": "SessionStart",
            "source": source,
        }
        env = dict(inherited, CLAUDE_PROJECT_DIR=str(project), CLAUDE_ENV_FILE=str(env_file))
        r = self.run_hook("session_brief.py", payload, env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        return r, env_file

    def brief_of(self, r) -> str:
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "SessionStart")
        return out["additionalContext"]

    def sourced(self, env_file: Path, inherited: dict, shell: str = "/bin/bash") -> dict:
        """The environment a later Bash call's child process sees: `shell` starts with the inherited
        environment, sources the env file, then runs the interpreter, which prints its own environment."""
        probe = "import json, os; print(json.dumps(dict(os.environ)))"
        r = subprocess.run(
            [shell, "-c", '. "$1" && exec "$2" -c "$3"', "sh", str(env_file), sys.executable, probe],
            capture_output=True,
            text=True,
            env=dict(self.env, **inherited),
            cwd=str(self.tmpdir),
            timeout=30,
        )
        self.assertEqual(r.returncode, 0, f"{shell} could not source {env_file}: {r.stderr}")
        return json.loads(r.stdout)

    def assertSourced(self, env_file: Path, inherited: dict, dropped, kept, project: Path, shells=None):
        self.assertTrue(env_file.read_text(encoding="utf-8").startswith(self.EARLIER), "the env file was truncated")
        for shell in shells or self.shells:
            with self.subTest(shell=shell):
                seen = self.sourced(env_file, inherited, shell)
                for key in dropped:
                    self.assertFalse(key in seen, f"{key}={seen.get(key)!r} is still exported after sourcing the "
                                                  f"env file in {shell}")
                for key in kept:
                    self.assertEqual(seen.get(key), inherited[key], f"{key} was not kept in {shell}")
                self.assertEqual(seen.get("HARNESS_SESSION_PROJECT"), str(project))
                self.assertEqual(seen.get("EARLIER_HOOK_VALUE"), "kept")

    @staticmethod
    def names(text: str, key: str) -> bool:
        """Does `text` name `key` as a whole name (HARNESS_TEST_CMD_EXTRA does not name HARNESS_TEST_CMD)?"""
        return re.search(rf"(?<![A-Za-z0-9_]){re.escape(key)}(?![A-Za-z0-9_])", text) is not None

    def assertBriefNames(self, brief: str, dropped, not_named, source_project=None):
        for key in dropped:
            self.assertTrue(self.names(brief, key), f"the brief does not name the dropped {key}: {brief!r}")
        for key in not_named:
            self.assertFalse(self.names(brief, key), f"the brief names {key}, which was not dropped: {brief!r}")
        if source_project is not None:
            self.assertIn(str(source_project), brief)

    def plain_brief(self, project: Path) -> str:
        """The brief of a start with no harness key and no session project in the environment."""
        r, _ = self.start({}, project=project)
        return self.brief_of(r)

    # ---- broad: every harness key only the other project set is dropped, and named in the brief

    def test_drops_each_harness_key_only_another_project_set(self):
        outside = self.tmp / "loose folder"  # no repository: GIT_CEILING_DIRECTORIES stops at self.tmp
        outside.mkdir()
        plain = self.plain_brief(self.proj)
        for other, n in ((self.other, 1), (outside, 2)):
            with self.subTest(other=other.name):
                random_key = "HARNESS_X" + uuid.uuid4().hex[:8].upper()
                strays = {
                    "HARNESS_TEST_CMD": f"npm test -- {{files}} --shard={n}",
                    "HARNESS_TEST_TIMEOUT": str(600 + n),
                    ("HARNESS_WAVE_REVIEW" if n == 1 else "HARNESS_REVIEW_TIER"): ("opus" if n == 1 else "sonnet"),
                    "CLAUDE_VERIFY_CMD": f"scripts/verify-{n}.sh",
                    "CLAUDE_VERIFY_TIMEOUT": str(900 + n),
                    random_key: uuid.uuid4().hex,
                }
                # Not harness keys: whatever else the other project set stays, near-miss names included.
                others = {
                    "OKINAWA_API_BASE": f"https://api.example.invalid/{n}",
                    "MY_HARNESS_TEST_CMD": f"make test {n}",
                    "CLAUDE_VERIFY_CMDS": f"verify both {n}",
                    "NODE_ENV": "development" if n == 1 else "test",
                }
                # The other project's own settings set the strays: that never makes them this project's.
                self.write(other / ".claude" / "settings.json", json.dumps({"env": strays}))
                inherited = dict(strays, **others, HARNESS_SESSION_PROJECT=str(other))
                r, env_file = self.start(inherited)
                self.assertSourced(env_file, inherited, dropped=strays, kept=others, project=self.proj)
                # Absence below means something only because the plain brief names none of these keys.
                self.assertBriefNames(plain, dropped=[], not_named=[*strays, *others])
                self.assertBriefNames(self.brief_of(r), dropped=strays, not_named=others, source_project=other)

    def test_keeps_the_keys_this_projects_settings_set(self):
        user = self.home / ".claude" / "settings.json"
        project = self.proj / ".claude" / "settings.json"
        local = self.proj / ".claude" / "settings.local.json"
        harness_keys = ("HARNESS_CODE_TIER", "HARNESS_TEST_CMD", "HARNESS_WAVE_REVIEW", "CLAUDE_VERIFY_CMD",
                        "CLAUDE_VERIFY_TIMEOUT")
        self.assertBriefNames(self.plain_brief(self.proj), dropped=[], not_named=harness_keys)
        for name, sets in (
            ("user settings", {user: ["HARNESS_CODE_TIER"]}),
            ("project settings", {project: ["HARNESS_TEST_CMD"]}),
            ("local settings", {local: ["CLAUDE_VERIFY_CMD"]}),
            ("all three", {user: ["HARNESS_CODE_TIER"], project: ["HARNESS_WAVE_REVIEW"],
                           local: ["CLAUDE_VERIFY_TIMEOUT", "HARNESS_TEST_CMD"]}),
        ):
            with self.subTest(name):
                # Claude Code has overlaid these: the environment holds the settings' own values.
                inherited = {key: f"{key.lower()}-{uuid.uuid4().hex[:6]}" for key in harness_keys}
                inherited["HARNESS_SESSION_PROJECT"] = str(self.other)
                for path, keys in sets.items():
                    self.write(path, json.dumps({"permissions": {"allow": []},
                                                 "env": {k: inherited[k] for k in keys}}))
                kept = [k for keys in sets.values() for k in keys]
                dropped = [k for k in harness_keys if k not in kept]
                try:
                    r, env_file = self.start(inherited)
                    self.assertSourced(env_file, inherited, dropped=dropped, kept=kept, project=self.proj)
                    self.assertBriefNames(self.brief_of(r), dropped=dropped, not_named=kept,
                                          source_project=self.other)
                finally:
                    for path in sets:
                        path.unlink()

    def test_a_key_named_only_outside_env_is_still_dropped(self):
        # This project's settings name the strays only in permission rules, hook and status-line commands, an env
        # value or a longer env key: none of that sets them, so each is still dropped. The env keys it does set stay.
        user = self.home / ".claude" / "settings.json"
        project = self.proj / ".claude" / "settings.json"
        local = self.proj / ".claude" / "settings.local.json"
        kept = {"HARNESS_CODE_TIER": "reads HARNESS_REVIEW_TIER", "HARNESS_TEST_CMD_EXTRA": "--verbose",
                "HARNESS_X" + uuid.uuid4().hex[:6].upper(): "CLAUDE_VERIFY_TIMEOUT=60"}
        extra_key = [k for k in kept if k.startswith("HARNESS_X")][0]
        self.write(user, json.dumps({
            "permissions": {"allow": ["Bash(HARNESS_TEST_CMD=* harness-red run)"]},
            "statusLine": {"type": "command", "command": "echo $HARNESS_WAVE_REVIEW"},
            "env": {"HARNESS_CODE_TIER": kept["HARNESS_CODE_TIER"]},
        }))
        self.write(project, json.dumps({
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                {"type": "command", "command": 'test -n "$CLAUDE_VERIFY_CMD"'}]}]},
            "env": {"HARNESS_TEST_CMD_EXTRA": kept["HARNESS_TEST_CMD_EXTRA"]},
        }))
        self.write(local, json.dumps({
            "permissions": {"deny": ["Bash(export CLAUDE_VERIFY_TIMEOUT=*)"]},
            "env": {extra_key: kept[extra_key]},
        }))
        strays = {"HARNESS_TEST_CMD": "npm test -- {files}", "HARNESS_WAVE_REVIEW": "opus",
                  "HARNESS_REVIEW_TIER": "sonnet", "CLAUDE_VERIFY_CMD": "scripts/verify.sh",
                  "CLAUDE_VERIFY_TIMEOUT": "900"}
        inherited = dict(strays, **kept, HARNESS_SESSION_PROJECT=str(self.other))
        r, env_file = self.start(inherited)
        self.assertSourced(env_file, inherited, dropped=strays, kept=kept, project=self.proj)
        self.assertBriefNames(self.brief_of(r), dropped=strays, not_named=kept, source_project=self.other)

    def test_only_a_session_project_of_another_repository_drops_keys(self):
        wt = self.tmp / "proj-wt"
        self.git(self.proj, "worktree", "add", "-q", str(wt), "-b", "feature")
        other_wt = self.tmp / "okinawa-wt"
        self.git(self.other, "worktree", "add", "-q", str(other_wt), "-b", "feature")
        for sub in (self.proj / "src", wt / "pkg"):
            sub.mkdir()
        link = self.tmp / "proj-link"
        os.symlink(self.proj, link)
        outside = self.tmp / "outside"
        outside.mkdir()
        # A worktree of this repository whose path shares no prefix with it, and a folder inside it.
        elsewhere = self.tmp / "elsewhere" / "wt-345"
        elsewhere.parent.mkdir()
        self.git(self.proj, "worktree", "add", "-q", str(elsewhere), "-b", "t/345-elsewhere")
        (elsewhere / "lib").mkdir()
        # Other repositories and a plain folder whose paths start with this project's path or its worktree's.
        proj2, proj_old, wt_old = self.make_repo("proj2"), self.make_repo("proj-old"), self.make_repo("proj-wt-old")
        proj_notes = self.tmp / "proj_notes"
        proj_notes.mkdir()
        for project in (self.proj, wt):
            self.assertBriefNames(self.plain_brief(project), dropped=[],
                                  not_named=["HARNESS_TEST_CMD", "HARNESS_TEST_TIMEOUT", "CLAUDE_VERIFY_CMD"])
        rows = [
            # (label, CLAUDE_PROJECT_DIR, inherited HARNESS_SESSION_PROJECT (None: unset), another project?)
            ("unset", self.proj, None, False),
            ("blank", self.proj, "", False),
            ("whitespace", self.proj, "   ", False),
            ("the project dir", self.proj, str(self.proj), False),
            ("trailing slash", self.proj, str(self.proj) + "/", False),
            ("a symlink to it", self.proj, str(link), False),
            ("a folder inside the main checkout", self.proj, str(self.proj / "src"), False),
            ("a worktree of it", self.proj, str(wt), False),
            ("a folder inside a worktree", self.proj, str(wt / "pkg"), False),
            ("the main checkout, from a worktree session", wt, str(self.proj), False),
            ("another repository", self.proj, str(self.other), True),
            ("a worktree of another repository", self.proj, str(other_wt), True),
            ("a folder outside any repository", self.proj, str(outside), True),
            ("a folder git cannot read", self.proj, str(self.tmp / "gone" / "OkinawaDream"), True),
            ("another repository, from a worktree session", wt, str(self.other), True),
            # the same repository, whatever the paths look like
            ("a worktree of it elsewhere", self.proj, str(elsewhere), False),
            ("a folder inside the worktree elsewhere", self.proj, str(elsewhere / "lib"), False),
            ("another, differently named worktree, from a worktree session", wt, str(elsewhere), False),
            ("the worktree elsewhere's folder, from a worktree session", wt, str(elsewhere / "lib"), False),
            # another repository or folder, however much of the path it shares
            ("a sibling repository sharing the prefix", self.proj, str(proj2), True),
            ("a dashed sibling repository", self.proj, str(proj_old), True),
            ("a folder sharing the prefix outside any repository", self.proj, str(proj_notes), True),
            ("a sibling repository sharing the worktree's prefix", wt, str(wt_old), True),
        ]
        for label, project, session_project, foreign in rows:
            with self.subTest(label):
                inherited = {
                    "HARNESS_TEST_CMD": f"npm test -- {{files}} # {label}",
                    "HARNESS_TEST_TIMEOUT": "777",
                    "CLAUDE_VERIFY_CMD": f"scripts/verify.sh {uuid.uuid4().hex[:6]}",
                }
                if session_project is not None:
                    inherited["HARNESS_SESSION_PROJECT"] = session_project
                r, env_file = self.start(inherited, project=project)
                keys = [k for k in inherited if k != "HARNESS_SESSION_PROJECT"]
                self.assertSourced(env_file, inherited, dropped=keys if foreign else [],
                                   kept=[] if foreign else keys, project=project, shells=["/bin/bash"])
                if foreign:
                    self.assertBriefNames(self.brief_of(r), dropped=keys, not_named=[],
                                          source_project=session_project)
                else:  # the plain brief names none of these keys (checked above), so neither may this one
                    self.assertBriefNames(self.brief_of(r), dropped=[], not_named=keys)

    def test_drops_on_every_source_and_beside_a_projects_own_session_start_hook(self):
        inherited = {"HARNESS_SESSION_PROJECT": str(self.other), "HARNESS_TEST_CMD": "npm test -- {files}",
                     "CLAUDE_VERIFY_TIMEOUT": "1200"}
        for source in ("startup", "resume", "clear", "compact", "fork"):
            with self.subTest(source=source):
                _, env_file = self.start(inherited, source=source)
                self.assertSourced(env_file, inherited, dropped=["HARNESS_TEST_CMD", "CLAUDE_VERIFY_TIMEOUT"],
                                   kept=[], project=self.proj, shells=["/bin/bash"])

        # A project with its own SessionStart hook gets no brief, but the strays still go; its own key stays.
        own = self.make_repo("own hook")
        self.write(own / ".claude" / "settings.json", json.dumps({
            "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "true"}]}]},
            "env": {"HARNESS_REVIEW_TIER": "opus"},
        }))
        inherited = dict(inherited, HARNESS_REVIEW_TIER="opus")
        r, env_file = self.start(inherited, project=own)
        self.assertNotIn("Session brief", r.stdout)
        self.assertSourced(env_file, inherited, dropped=["HARNESS_TEST_CMD", "CLAUDE_VERIFY_TIMEOUT"],
                           kept=["HARNESS_REVIEW_TIER"], project=own)


class BriefSourcesTests(unittest.TestCase):
    """The brief's file readers, called directly on a scratch directory."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.hook = load_hook("session_brief")

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="harness-brief-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_progress_uses_the_last_block_and_at_most_six_next_lines(self):
        self.write(
            "docs/PROGRESS.md",
            "# Progress\n\n## 2026-09-30\n- Did A\nNext: an old item\n\n"
            "## 2026-10-05\n- Did B\n- Next: first new item\nNext up: second\n"
            "Next: 3\nNext: 4\nNext: 5\nNext: 6\nNext: 7\nNot next\n",
        )
        self.assertEqual(
            self.hook.progress_part(self.root),
            [
                "docs/PROGRESS.md (2026-10-05):",
                "- Next: first new item",
                "Next up: second",
                "Next: 3",
                "Next: 4",
                "Next: 5",
                "Next: 6",
            ],
        )

    def test_progress_ignores_lines_inside_code_fences(self):
        self.write(
            "docs/PROGRESS.md",
            "## 2026-10-05\n- Did B\n```sh\n## not a heading\nNext: inside a fence\n```\n"
            "Next: outside\n~~~\nNext: inside a tilde fence\n~~~\n",
        )
        self.assertEqual(
            self.hook.progress_part(self.root),
            ["docs/PROGRESS.md (2026-10-05):", "Next: outside"],
        )

    def test_progress_without_next_lines_adds_nothing(self):
        self.write("docs/PROGRESS.md", "## 2026-10-05\n- Did B\n")
        self.assertEqual(self.hook.progress_part(self.root), [])

    def test_handoff_without_next_steps_shows_its_first_twenty_lines(self):
        self.write(
            "docs/agent/handoff.md", "".join(f"line {n}\n\n" for n in range(1, 26))
        )
        self.assertEqual(
            self.hook.handoff_part(self.root),
            ["docs/agent/handoff.md (no Next steps section; its first lines):"]
            + [f"line {n}" for n in range(1, 21)],
        )

    def test_missing_handoff_is_none(self):
        self.assertIsNone(self.hook.handoff_part(self.root))

    def test_next_steps_as_bold_label(self):
        self.write(
            "docs/agent/handoff.md",
            "- **Goal**: ship it\n- **Next steps**:\n  1. First thing\n  2. Second thing\n"
            "- **Decisions**: keep it small\n",
        )
        self.assertEqual(
            self.hook.handoff_part(self.root),
            [
                "Next steps (docs/agent/handoff.md):",
                "  1. First thing",
                "  2. Second thing",
            ],
        )

    def test_next_steps_label_with_inline_text(self):
        self.write(
            "docs/agent/handoff.md",
            "**Next steps:** run the suite\n\n**Gotchas**: none\n",
        )
        self.assertEqual(
            self.hook.handoff_part(self.root),
            ["Next steps (docs/agent/handoff.md):", "run the suite"],
        )

    def test_next_steps_section_keeps_code_fences_whole(self):
        self.write(
            "docs/agent/handoff.md",
            "## Next steps\n1. Run:\n```sh\n# rebuild everything\nmake\n```\n2. Check\n"
            "## Decisions\n- none\n",
        )
        self.assertEqual(
            self.hook.handoff_part(self.root),
            [
                "Next steps (docs/agent/handoff.md):",
                "1. Run:",
                "```sh",
                "# rebuild everything",
                "make",
                "```",
                "2. Check",
            ],
        )

    def test_feature_list_shapes(self):
        rel = "docs/plans/feature_list.json"
        self.write(
            rel, json.dumps({"features": [{"description": "X", "passes": False}]})
        )
        self.assertEqual(self.hook.pending_features(self.root), [])
        self.write(rel, json.dumps([{"description": "X"}, {"description": "Y"}]))
        self.assertEqual(self.hook.pending_features(self.root), [])
        self.write(rel, json.dumps([{"description": "X", "passes": True}]))
        self.assertEqual(self.hook.pending_features(self.root), [])
        self.write(rel, "not json")
        self.assertEqual(self.hook.pending_features(self.root), [])
        self.write(rel, json.dumps([{"id": 7, "steps": [], "passes": False}]))
        self.assertEqual(
            self.hook.pending_features(self.root),
            ["Not passing yet (docs/plans/feature_list.json, 1 of 1):", "- 7"],
        )

    def test_latest_spec_ignores_hidden_files_and_empty_folders(self):
        (self.root / "docs/agent/specs").mkdir(parents=True)
        self.assertEqual(self.hook.latest_spec(self.root), [])
        self.write("docs/agent/specs/.DS_Store", "")
        self.assertEqual(self.hook.latest_spec(self.root), [])
        self.write("docs/agent/specs/2026-10-06-x.md", "x\n")
        self.assertEqual(
            self.hook.latest_spec(self.root),
            ["Latest spec: docs/agent/specs/2026-10-06-x.md"],
        )

    def test_hours_this_month_tolerates_bom_and_bad_rows(self):
        month = dt.date.today().strftime("%Y-%m")
        self.write(
            "worklog/worklog.csv",
            chr(0xFEFF) + "date,hours,blocks,description,source,zone\n"
            f"{month}-01,1.25,,a,auto,\n{month}-02,,,b,manual,\n{month}-03,oops,,c,manual,\n",
        )
        self.assertEqual(
            self.hook.hours_this_month(self.root), ["Hours this month: 1.25"]
        )


# ---------------------------------------------------------------- after_edit.py


class AfterEditTests(HookTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.make_repo()

    def edit(
        self, path, tool: str = "Edit", session: str = "sess-1", cwd=None, env=None
    ):
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        payload = {
            "session_id": session,
            "transcript_path": "/dev/null",
            "cwd": str(cwd or self.repo),
            "permission_mode": "default",
            "hook_event_name": "PostToolUse",
            "tool_name": tool,
            "tool_input": {key: str(path)},
            "tool_response": {"success": True},
        }
        return self.run_hook("after_edit.py", payload, env)

    def dirty_lines(self, session: str = "sess-1", root=None) -> list[str]:
        flag = self.state_dir(root or self.repo) / f"dirty-{session}"
        return flag.read_text().splitlines()

    def test_records_every_edit_for_the_stop_hook(self):
        a = self.write(self.repo / "a.py", "x = 1\n")
        nb = self.write(self.repo / "nb.ipynb", "{}\n")
        c = self.write(self.repo / "src/c.txt", "c\n")
        for path, tool in ((a, "Edit"), (nb, "NotebookEdit"), ("src/c.txt", "Write")):
            r = self.edit(path, tool)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertEqual(self.dirty_lines(), [str(a), str(nb), str(c)])
        self.edit(a, session="sess-2")
        self.assertEqual(self.dirty_lines("sess-2"), [str(a)])

    def test_outside_a_git_repo_state_is_keyed_on_cwd(self):
        plain = self.tmp / "plain"
        f = self.write(plain / "notes.md", "hello\n")
        self.assertEqual(self.edit(f, cwd=plain).returncode, 0)
        self.assertEqual(self.dirty_lines(root=plain), [str(f)])

    def test_secret_hit_exits_2_with_location(self):
        f = self.write(
            self.repo / "settings.py",
            'DEBUG = True\nAWS_KEY = "'
            + AWS_KEY
            + '"\nNAME = "x"\n'
            + SECRET_SAMPLES[1][1]
            + "\n",
        )
        r = self.edit(f)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(
            r.stderr.splitlines(),
            [
                f"SECRET pattern in {f}:2 (AWS access key id): AKIA"
                + ELLIPSIS
                + SECRET_ADVICE,
                f"SECRET pattern in {f}:4 (GitHub token): ghp_"
                + ELLIPSIS
                + SECRET_ADVICE,
            ],
        )
        self.assertNotIn(AWS_KEY, r.stderr)
        self.assertEqual(
            self.dirty_lines(), [str(f)]
        )  # recorded even though the scan objected

    def test_placeholder_lines_are_skipped(self):
        f = self.write(self.repo / "conf.txt", "\n".join(PLACEHOLDER_LINES) + "\n")
        r = self.edit(f)
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_clean_file_is_silent(self):
        f = self.write(
            self.repo / "app.py",
            'import os\n\nTOKEN = os.environ["API_TOKEN"]\n'
            "# see docs/agent/specs/2026-10-06-task-management-dashboard-v2.md\n",
        )
        r = self.edit(f)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_scan_can_be_switched_off(self):
        f = self.write(
            self.repo / "fixture.py",
            "# " + ALLOW_MARKER + "\nKEY = '" + AWS_KEY + "'\n",
        )
        self.assertEqual(self.edit(f).returncode, 0)
        g = self.write(self.repo / "other.py", "KEY = '" + AWS_KEY + "'\n")
        self.assertEqual(self.edit(g, env={"HARNESS_SECRET_SCAN": "0"}).returncode, 0)
        self.assertEqual(self.edit(g).returncode, 2)
        self.assertEqual(self.dirty_lines(), [str(f), str(g), str(g)])

    def test_missing_file_is_recorded_and_not_scanned(self):
        gone = self.repo / "deleted.py"
        r = self.edit(gone)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(self.dirty_lines(), [str(gone)])

    def test_bad_input_fails_open(self):
        for stdin in ("{not json", json.dumps({"tool_input": {}})):
            with self.subTest(stdin=stdin):
                r = self.run_hook("after_edit.py", stdin)
                self.assertEqual((r.returncode, r.stdout), (0, ""))

    def bash(self, cwd=None):
        """The hook after a Bash call, which names no file."""
        payload = {
            "session_id": "sess-1",
            "transcript_path": "/dev/null",
            "cwd": str(cwd or self.repo),
            "permission_mode": "default",
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "sh generate.sh", "description": "Generate"},
            "tool_response": {"stdout": "", "stderr": "", "interrupted": False},
        }
        return self.run_hook("after_edit.py", payload)

    def test_bash_call_scans_the_files_git_lists(self):
        # Written through the shell, as sed -i or a redirect would: a tracked file changed
        # and an untracked one created, neither named in the Bash call.
        readme = self.write(
            self.repo / "README.md", "hello\n" + SECRET_SAMPLES[1][1] + "\n"
        )
        script = self.write(
            self.repo / "deploy/env.sh", "export AWS_KEY=" + AWS_KEY + "\n"
        )
        now = time.time()
        os.utime(readme, (now - 60, now - 60))
        os.utime(script, (now - 30, now - 30))
        r = self.bash()
        self.assertEqual(r.returncode, 2)
        self.assertEqual(
            r.stderr.splitlines(),
            [  # newest first
                f"SECRET pattern in {script}:1 (AWS access key id): AKIA"
                + ELLIPSIS
                + SECRET_ADVICE,
                f"SECRET pattern in {readme}:2 (GitHub token): ghp_"
                + ELLIPSIS
                + SECRET_ADVICE,
            ],
        )
        self.assertEqual(self.dirty_lines(), [str(script), str(readme)])

    def test_bash_scan_skips_files_older_than_the_last_one(self):
        stale = self.write(self.repo / "old.py", 'KEY = "' + AWS_KEY + '"\n')
        hour_ago = time.time() - 3600
        os.utime(stale, (hour_ago, hour_ago))  # outside the first scan's 10 minutes
        f = self.write(self.repo / "settings.py", 'AWS_KEY = "' + AWS_KEY + '"\n')
        r = self.bash()
        self.assertEqual(r.returncode, 2)
        self.assertEqual(
            r.stderr.splitlines(),
            [
                f"SECRET pattern in {f}:1 (AWS access key id): AKIA"
                + ELLIPSIS
                + SECRET_ADVICE
            ],
        )
        self.assertEqual(self.dirty_lines(), [str(f)])

        # The same file, older than the stored scan time: not scanned or recorded again.
        stamp = self.state_dir(self.repo) / "bash-scan-sess-1"
        scanned = float(stamp.read_text())
        os.utime(f, (scanned - 5, scanned - 5))
        r = self.bash()
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(self.dirty_lines(), [str(f)])

        # Changed after that scan, it is.
        later = float(stamp.read_text()) + 1
        os.utime(f, (later, later))
        self.assertEqual(self.bash().returncode, 2)
        self.assertEqual(self.dirty_lines(), [str(f), str(f)])

    def test_bash_scan_follows_a_rename(self):
        self.git(self.repo, "mv", "README.md", "GUIDE.md")
        guide = self.write(
            self.repo / "GUIDE.md", "hello\n" + SECRET_SAMPLES[0][1] + "\n"
        )
        r = self.bash()
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"SECRET pattern in {guide}:2 (AWS access key id)", r.stderr)
        self.assertEqual(self.dirty_lines(), [str(guide)])

    def test_bash_outside_a_git_repo_does_nothing(self):
        plain = self.tmp / "plain"
        self.write(plain / "keys.txt", "KEY = " + AWS_KEY + "\n")
        r = self.bash(cwd=plain)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertFalse(self.state_dir(plain).exists())  # no dirty list, no scan time


class SecretPatternTests(unittest.TestCase):
    """after_edit.py's scanner, called directly."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.hook = load_hook("after_edit")

    def test_every_pattern_is_detected_by_name(self):
        for name, line in SECRET_SAMPLES:
            with self.subTest(line=line):
                hits = self.hook.scan("first line\n" + line + "\n")
                self.assertEqual([(n, p) for n, p, _ in hits], [(2, name)])

    def test_placeholder_lines_are_skipped(self):
        for line in PLACEHOLDER_LINES:
            with self.subTest(line=line):
                self.assertEqual(self.hook.scan(line), [])

    def test_generic_assignment_in_any_case_provider_patterns_exact(self):
        value = "Zq8Lm4Np2Rs6Tv" * 2
        for line in (
            "API_KEY" + ' = "' + value + '"',
            "Secret" + ": '" + value + "'",
            "apiKey" + ': "' + value + '"',
        ):
            with self.subTest(line=line):
                hits = self.hook.scan(line + "\n")
                self.assertEqual(
                    [(n, p) for n, p, _ in hits], [(1, "generic secret assignment")]
                )
        lowercase_aws = "aws_key_id = " + '"' + "akia" + "abcdefghijklmnop" + '"'
        self.assertEqual(self.hook.scan(lowercase_aws + "\n"), [])

    def test_words_ending_in_sk_are_not_keys(self):
        text = (
            "see docs/agent/specs/2026-10-06-task-management-dashboard-v2.md\n"
            "flask-sqlalchemy-integration-guide, risk-assessment-and-mitigation-plan\n"
            "the_desk_live_streaming_feature_flag_enabled\n"
        )
        self.assertEqual(self.hook.scan(text), [])

    def test_line_numbers_count_newlines_only(self):
        text = "a\x0cb\nc" + chr(0x2028) + "d\n" + SECRET_SAMPLES[0][1] + "\n"
        self.assertEqual([n for n, _, _ in self.hook.scan(text)], [3])

    def test_large_and_non_utf8_files_are_not_scanned(self):
        tmp = Path(tempfile.mkdtemp(prefix="harness-scan-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        line = ("KEY = " + AWS_KEY + "\n").encode()
        small, big, binary = tmp / "small.txt", tmp / "big.txt", tmp / "blob.bin"
        small.write_bytes(line)
        big.write_bytes(line + b"a" * (2 * 1024 * 1024))
        binary.write_bytes(b"\xff\xfe\x00" + line)
        with mock.patch.dict(os.environ):
            os.environ.pop("HARNESS_SECRET_SCAN", None)
            self.assertEqual(len(self.hook.secret_hits(small)), 1)
            self.assertEqual(self.hook.secret_hits(big), [])
            self.assertEqual(self.hook.secret_hits(binary), [])
            self.assertEqual(self.hook.secret_hits(tmp), [])


class BashScanHelpersTests(unittest.TestCase):
    """after_edit.py's git status parsing and file selection, called directly."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.hook = load_hook("after_edit")

    def test_status_paths_skip_the_source_of_a_rename_or_copy(self):
        root = Path("/repo")
        out = (
            b" M a.py\0R  new name.py\0old.py\0C  copy.py\0orig.py\0"
            b"RM moved.py\0was.py\0?? d/e/f.txt\0"
        )
        self.assertEqual(
            self.hook.status_paths(root, out),
            [
                root / n
                for n in ("a.py", "new name.py", "copy.py", "moved.py", "d/e/f.txt")
            ],
        )
        self.assertEqual(self.hook.status_paths(root, b""), [])

    def test_recent_files_are_regular_small_newest_first_and_capped(self):
        tmp = Path(tempfile.mkdtemp(prefix="harness-recent-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        now = time.time()
        files = []
        for n in range(105):
            f = tmp / f"f{n:03}.txt"
            f.write_text("x")
            os.utime(f, (now - 500 + n, now - 500 + n))
            files.append(f)
        old, big, folder = tmp / "old.txt", tmp / "big.bin", tmp / "folder"
        old.write_text("x")
        os.utime(old, (now - 5000, now - 5000))
        big.write_bytes(b"a" * (2 * 1024 * 1024))
        folder.mkdir()
        link = tmp / "link.txt"
        os.symlink(files[-1], link)
        candidates = files + [old, big, folder, link, tmp / "missing.txt"]
        self.assertEqual(
            self.hook.recent_files(candidates, now - 1000), files[::-1][:100]
        )


# ---------------------------------------------------------------- verify_on_stop.py


class VerifyOnStopTests(HookTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.make_repo()
        self.src = self.write(self.repo / "app.py", "x = 1\n")
        self.marker = self.tmp / "ran"

    @property
    def dirty(self) -> Path:
        return self.state_dir(self.repo) / "dirty-sess-1"

    def edit(self, path: Path | None = None) -> None:
        payload = {
            "session_id": "sess-1",
            "transcript_path": "/dev/null",
            "cwd": str(self.repo),
            "permission_mode": "default",
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(path or self.src)},
        }
        r = self.run_hook("after_edit.py", payload)
        self.assertEqual(r.returncode, 0, r.stderr)

    def stop(self, cmd=None, active: bool = False, cwd=None, env=None, **extra):
        payload = {
            "session_id": "sess-1",
            "transcript_path": "/dev/null",
            "cwd": str(cwd or self.repo),
            "permission_mode": "default",
            "hook_event_name": "Stop",
            "stop_hook_active": active,
        }
        payload.update(extra)
        env = dict(env or {})
        if cmd is not None:
            env["CLAUDE_VERIFY_CMD"] = cmd
        r = self.run_hook("verify_on_stop.py", payload, env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else None

    def touch(self, path: Path) -> str:
        return "touch " + shlex.quote(str(path))

    def unchanged(self, cmd: str) -> dict:
        """What a fresh stop says instead of re-running a check that nothing has changed."""
        return {
            "systemMessage": f"verify_on_stop: {cmd} still failing and nothing changed "
            "since the last check; fix it or run it by hand."
        }

    def test_skips_ticket_branches_where_the_loop_and_ci_verify(self):
        self.git(self.repo, "switch", "-q", "-c", "t/12-widget")
        self.edit()
        self.assertIsNone(self.stop(self.touch(self.marker)))
        self.assertFalse(self.marker.exists())
        # Back on main the same edits run the command as before.
        self.git(self.repo, "switch", "-q", "main")
        self.assertEqual(
            self.stop(self.touch(self.marker)),
            {"systemMessage": f"verify_on_stop: {self.touch(self.marker)} passed."},
        )

    def test_silent_without_edits_or_without_a_command(self):
        self.assertIsNone(self.stop(self.touch(self.marker)))  # no dirty file yet
        self.assertFalse(self.marker.exists())
        self.edit()
        self.assertIsNone(self.stop())  # no verify command
        self.assertTrue(self.dirty.exists())

    def test_waits_for_background_tasks(self):
        self.edit()
        busy = [{"id": "t1", "type": "bash", "status": "running"}]
        self.assertIsNone(self.stop(self.touch(self.marker), background_tasks=busy))
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.dirty.exists())
        self.assertEqual(
            self.stop(self.touch(self.marker), background_tasks=[]),
            {"systemMessage": f"verify_on_stop: {self.touch(self.marker)} passed."},
        )

    def test_pass_records_green_and_clears_the_dirty_list(self):
        self.edit()
        self.assertEqual(
            self.stop("true"), {"systemMessage": "verify_on_stop: true passed."}
        )
        self.assertFalse(self.dirty.exists())
        state = json.loads(
            (self.state_dir(self.repo) / "verify-sess-1.json").read_text()
        )
        self.assertEqual(state["blocks"], 0)
        self.assertRegex(state["green"], r"^[0-9a-f]{64}$")

        self.edit()  # the same content again: already verified, so nothing runs
        self.assertIsNone(self.stop(self.touch(self.marker) + "; false"))
        self.assertFalse(self.marker.exists())

        self.git(self.repo, "add", "app.py")  # a new HEAD is a new state
        self.git(self.repo, "commit", "-q", "-m", "Add app")
        self.assertEqual(self.stop("false")["decision"], "block")

        self.src.write_text("x = 2\n")  # and so is new content
        self.edit()
        self.assertEqual(
            self.stop("true"), {"systemMessage": "verify_on_stop: true passed."}
        )

    def test_failure_blocks_with_the_tail_of_the_output(self):
        script = self.write(
            self.tmp / "noisy-check.sh",
            'i=1\nwhile [ $i -le 70 ]; do echo "line $i"; echo; i=$((i+1)); done\n'
            "echo 'boom' >&2\nexit 1\n",
        )
        cmd = "sh " + shlex.quote(str(script))
        self.edit()
        result = self.stop(cmd)
        self.assertEqual(list(result), ["decision", "reason"])
        self.assertEqual(result["decision"], "block")
        lines = result["reason"].split("\n")
        self.assertEqual(lines[0], f"{cmd} failed:")
        self.assertEqual(lines[1], "... (11 earlier lines omitted)")
        self.assertEqual(lines[2], "line 12")
        self.assertEqual(lines[60], "line 70")
        self.assertEqual(lines[61:], ["boom", "", GUIDANCE])
        self.assertTrue(self.dirty.exists())

    def test_at_most_two_blocks_in_a_row(self):
        self.edit()
        expected = "false failed:\n(no output; exit status 1)\n\n" + GUIDANCE
        self.assertEqual(self.stop("false"), {"decision": "block", "reason": expected})
        # A fresh stop (stop_hook_active false) after an edit starts the count again ...
        self.src.write_text("x = 2\n")
        self.edit()
        self.assertEqual(self.stop("false")["decision"], "block")
        # ... so this is the second block in a row, and the next stop is let through.
        self.assertEqual(self.stop("false", active=True)["decision"], "block")
        self.assertEqual(
            self.stop("false", active=True),
            {
                "systemMessage": "verify_on_stop: still failing after 2 automatic retries; "
                "review before trusting this turn."
            },
        )
        self.src.write_text("x = 3\n")
        self.edit()
        self.assertEqual(
            self.stop("false")["decision"], "block"
        )  # the next turn, after an edit, tries again
        self.assertTrue(self.dirty.exists())

    def test_fresh_stop_does_not_rerun_an_unchanged_failure(self):
        cmd = self.touch(self.marker) + "; exit 1"
        self.edit()
        self.assertEqual(self.stop(cmd)["decision"], "block")
        self.assertTrue(self.marker.exists())
        self.marker.unlink()
        # The next turn edits nothing (a question and its answer): one line, no run.
        self.assertEqual(self.stop(cmd), self.unchanged(cmd))
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.dirty.exists())
        # Another command is another check, so it runs.
        self.assertEqual(self.stop("false")["decision"], "block")

    def test_an_edit_after_a_failure_runs_the_command_again(self):
        cmd = self.touch(self.marker) + "; grep -q ok app.py"
        self.edit()
        self.assertEqual(self.stop(cmd)["decision"], "block")
        self.marker.unlink()
        self.src.write_text("x = 2\n")  # a new fingerprint
        self.edit()
        self.assertEqual(self.stop(cmd)["decision"], "block")
        self.assertTrue(self.marker.exists())
        self.src.write_text("x = 'ok'\n")
        self.edit()
        self.assertEqual(
            self.stop(cmd), {"systemMessage": f"verify_on_stop: {cmd} passed."}
        )
        # The green run forgot the failure, so the failing content is checked again.
        self.marker.unlink()
        self.src.write_text("x = 2\n")
        self.edit()
        self.assertEqual(self.stop(cmd)["decision"], "block")
        self.assertTrue(self.marker.exists())

    def test_a_timeout_is_remembered_like_a_failure(self):
        cmd = self.touch(self.marker) + "; sleep 8"
        env = {"CLAUDE_VERIFY_TIMEOUT": "1"}
        self.edit()
        message = self.stop(cmd, env=env)["systemMessage"]
        self.assertTrue(message.startswith(f"verify_on_stop: {cmd} timed out after 1s"))
        self.assertTrue(self.marker.exists())
        self.marker.unlink()
        self.assertEqual(self.stop(cmd, env=env), self.unchanged(cmd))
        self.assertFalse(self.marker.exists())

    def test_command_from_project_settings_env(self):
        a, b, c = (self.tmp / name for name in ("a", "b", "c"))
        settings = {"env": {"CLAUDE_VERIFY_CMD": self.touch(a) + "; exit 1"}}
        self.write(self.repo / ".claude/settings.json", json.dumps(settings))
        self.edit()
        self.assertEqual(self.stop()["decision"], "block")
        self.assertTrue(a.exists())

        local = {"env": {"CLAUDE_VERIFY_CMD": self.touch(b) + "; exit 1"}}
        self.write(self.repo / ".claude/settings.local.json", json.dumps(local))
        self.assertEqual(self.stop()["decision"], "block")
        self.assertTrue(b.exists())

        self.assertEqual(self.stop(self.touch(c) + "; exit 1")["decision"], "block")
        self.assertTrue(c.exists())

    def test_skips_project_with_its_own_stop_hook(self):
        settings = self.repo / ".claude/settings.json"
        self.edit()
        # An empty Stop list declares no hook, so the failure still blocks ...
        self.write(settings, json.dumps({"hooks": {"Stop": []}}))
        self.assertEqual(self.stop("false")["decision"], "block")
        # ... but a project that runs its own Stop hook is not verified twice.
        own = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}}
        self.write(settings, json.dumps(own))
        self.assertIsNone(self.stop(self.touch(self.marker) + "; exit 1"))
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.dirty.exists())

    def test_first_stop_records_the_tree_and_runs_nothing(self):
        cmd = self.touch(self.marker) + "; false"
        # No edit recorded, and app.py (untracked) predates the session's first stop.
        self.assertIsNone(self.stop(cmd))
        self.assertFalse(self.marker.exists())
        state = json.loads(
            (self.state_dir(self.repo) / "verify-sess-1.json").read_text()
        )
        self.assertRegex(state["tree"], r"^[0-9a-f]{64}$")
        self.assertFalse(self.dirty.exists())
        self.assertIsNone(self.stop(cmd))  # the same tree again
        self.assertFalse(self.marker.exists())

    def test_a_change_no_edit_recorded_runs_the_command(self):
        cmd = self.touch(self.marker) + "; false"
        self.assertIsNone(self.stop(cmd))  # the first stop records the tree
        # Changed through the shell (sed -i, a redirect), so after_edit.py saw nothing.
        readme = self.repo / "README.md"
        readme.write_text("changed through the shell\n")
        self.assertEqual(self.stop(cmd)["decision"], "block")
        self.assertTrue(self.marker.exists())
        # It now counts as an edit until a green run: an unchanged tree does not run the
        # failing check again, ...
        self.assertEqual(
            sorted(self.dirty.read_text().splitlines()), [str(readme), str(self.src)]
        )
        self.marker.unlink()
        self.assertEqual(self.stop(cmd), self.unchanged(cmd))
        self.assertFalse(self.marker.exists())
        # ... a pass clears it, and after that the unchanged tree runs nothing.
        self.assertEqual(
            self.stop("true"), {"systemMessage": "verify_on_stop: true passed."}
        )
        self.assertFalse(self.dirty.exists())
        self.assertIsNone(self.stop(cmd))
        self.assertFalse(self.marker.exists())

    def test_the_fingerprint_covers_every_file_git_lists(self):
        readme = self.repo / "README.md"
        readme.write_text("first\n")  # already modified when the check passes
        self.edit()
        self.assertEqual(
            self.stop("true"), {"systemMessage": "verify_on_stop: true passed."}
        )
        # Changed again through the shell: git status reads the same and the recorded
        # edit's content is what passed, but README.md is not what was checked.
        readme.write_text("second\n")
        self.edit()
        self.assertEqual(self.stop("false")["decision"], "block")

    def test_runs_from_the_repo_root(self):
        sub = self.repo / "src"
        sub.mkdir()
        self.edit()
        self.assertEqual(
            self.stop("test -f README.md", cwd=sub),
            {"systemMessage": "verify_on_stop: test -f README.md passed."},
        )

    def test_timeout_is_reported_and_stops_the_whole_command(self):
        self.edit()
        started = time.monotonic()
        result = self.stop("sleep 8; echo late", env={"CLAUDE_VERIFY_TIMEOUT": "0.5"})
        self.assertLess(
            time.monotonic() - started, 4
        )  # the shell's child was killed too
        self.assertEqual(list(result), ["systemMessage"])
        self.assertTrue(
            result["systemMessage"].startswith(
                "verify_on_stop: sleep 8; echo late timed out after 0.5s"
            )
        )
        self.assertTrue(self.dirty.exists())

    def test_command_that_cannot_start_is_reported_not_blocked(self):
        self.edit()
        cmd = "echo preparing; echo; harness-no-such-command"
        result = self.stop(cmd)
        self.assertEqual(list(result), ["systemMessage"])
        message = result["systemMessage"]
        self.assertTrue(message.startswith(f"verify_on_stop: could not start {cmd}: "))
        # The shell's own words: "sh: harness-no-such-command: command not found" from
        # bash or zsh as sh (macOS), "sh: 1: harness-no-such-command: not found" from dash
        # (Debian and Ubuntu).
        last = message[len(f"verify_on_stop: could not start {cmd}: ") :]
        self.assertIn("harness-no-such-command", last)
        self.assertTrue(last.endswith("not found"), last)
        self.assertNotIn("\n", message)
        self.assertTrue(self.dirty.exists())
        # Remembered like a failure: the next unchanged turn does not try again.
        self.assertEqual(self.stop(cmd), self.unchanged(cmd))

    def test_cancelled_hook_takes_the_command_down(self):
        self.edit()
        pidfile = self.tmp / "verify.pid"
        payload = {
            "session_id": "sess-1",
            "cwd": str(self.repo),
            "stop_hook_active": False,
        }
        env = dict(
            self.env,
            CLAUDE_VERIFY_CMD=f"echo $$ > {shlex.quote(str(pidfile))}; exec sleep 30",
        )
        hook = subprocess.Popen(
            [sys.executable, str(HOOKS / "verify_on_stop.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=str(self.tmp),
        )
        self.addCleanup(hook.kill)
        hook.stdin.write(json.dumps(payload).encode())
        hook.stdin.close()

        def started() -> bool:
            return pidfile.exists() and bool(pidfile.read_text().strip())

        # Wait for the verify command to start. The window is wide: on a loaded machine
        # the hook's interpreter, its git calls and the shell can take many seconds to
        # get there (#378: 10 s was not enough). The pidfile is read once more after the
        # loop, so the last poll racing the deadline is not a failure; a hook that exits
        # first ends the wait at once.
        deadline = time.monotonic() + 30
        while not started() and time.monotonic() < deadline and hook.poll() is None:
            time.sleep(0.02)
        self.assertTrue(
            started(), f"the verify command never started (hook exit {hook.poll()})"
        )
        pid = int(pidfile.read_text())
        hook.terminate()  # what Claude Code does to a hook it gives up on
        self.assertEqual(hook.wait(timeout=10), 0)
        self.assertEqual(hook.stdout.read(), b"")
        hook.stdout.close()
        hook.stderr.close()
        self.assert_command_gone(pid)

    def assert_command_gone(self, pid: int) -> None:
        # poll for the command's exit. The window is wide on purpose: a loaded CI runner
        # can keep a dying process visible for a while after the hook returned, and the
        # wait only runs to its end when the command really outlives its hook (the
        # command itself sleeps 30 s)
        deadline = time.monotonic() + 20
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            if time.monotonic() >= deadline:
                self.fail("the verify command outlived its hook")
            time.sleep(0.02)

    def test_cancel_while_the_command_starts_takes_it_down_too(self):
        # A cancel can land when the command already runs and Popen has not yet returned
        # it to the hook. No test hits that moment from outside, so the real hook runs
        # here under a Popen that sends the cancel itself, just before it returns.
        self.edit()
        pidfile = self.tmp / "verify.pid"
        cancelled_in_popen = (
            "import os, runpy, signal, subprocess, sys, time\n"
            "hook, pidfile = sys.argv[1:]\n"
            "class Popen(subprocess.Popen):\n"
            "    def __init__(self, *args, **kwargs):\n"
            "        super().__init__(*args, **kwargs)\n"
            "        if kwargs.get('start_new_session'):\n"
            "            deadline = time.monotonic() + 30\n"
            "            while time.monotonic() < deadline:\n"
            "                if os.path.exists(pidfile) and os.path.getsize(pidfile):\n"
            "                    break\n"
            "                time.sleep(0.02)\n"
            "            os.kill(os.getpid(), signal.SIGTERM)\n"
            "subprocess.Popen = Popen\n"
            "sys.argv = [hook]\n"
            "sys.path.insert(0, os.path.dirname(hook))\n"
            "runpy.run_path(hook, run_name='__main__')\n"
        )
        hook = subprocess.run(
            [sys.executable, "-c", cancelled_in_popen, str(HOOKS / "verify_on_stop.py"), str(pidfile)],
            input=json.dumps({"session_id": "sess-1", "cwd": str(self.repo), "stop_hook_active": False}),
            capture_output=True,
            text=True,
            env=dict(self.env, CLAUDE_VERIFY_CMD=f"echo $$ > {shlex.quote(str(pidfile))}; exec sleep 30"),
            cwd=str(self.tmp),
            timeout=60,
        )
        self.assertTrue(pidfile.exists(), f"the verify command never started: {hook.stderr}")
        self.assertEqual((hook.returncode, hook.stdout), (0, ""), hook.stderr)
        self.assert_command_gone(int(pidfile.read_text()))

    # ---- docs-and-config-only turns (#163)

    def skipped(self, n: int) -> dict:
        return {
            "systemMessage": f"verify_on_stop: only docs and config changed ({n} files); "
            "verify skipped."
        }

    def passed(self) -> dict:
        return {"systemMessage": f"verify_on_stop: {self.touch(self.marker)} passed."}

    def baseline(self, name: str | None = None, settings: dict | None = None) -> None:
        """Point the test at a repo with app.py (and the project settings, if any)
        committed, so git status lists nothing until the test changes something. A new
        name is a new repo, hence a new session state; the marker is reset."""
        if name is not None:
            self.repo = self.make_repo(name)
            self.src = self.write(self.repo / "app.py", "x = 1\n")
        if settings is not None:
            self.write(self.repo / ".claude/settings.json", json.dumps(settings))
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-q", "-m", "Baseline")
        if self.marker.exists():
            self.marker.unlink()

    def change(self, *rels: str, record: bool = True) -> None:
        """Write (or append to) each repo-relative path; record=True also reports each
        write through after_edit.py, as the Edit tool would."""
        for rel in rels:
            path = self.repo / rel
            old = path.read_text(encoding="utf-8") if path.exists() else ""
            if rel.endswith(".json"):
                text = json.dumps({"env": {}, "changed": len(old)})
            else:
                text = old + "changed\n"
            self.write(path, text)
            if record:
                self.edit(path)

    def verify_state(self) -> dict:
        try:
            return json.loads(
                (self.state_dir(self.repo) / "verify-sess-1.json").read_text()
            )
        except (OSError, ValueError):
            return {}

    DOCS_ONLY = [
        (("docs/guide/a.md", "docs/b.txt", "CHANGELOG.md"), 3),
        ((".github/workflows/ci.yml",), 1),
        (("notes/todo.txt", ".gitignore", "config/app.yaml", "LICENSE"), 4),
        ((".claude/agents/helper.md", "docs/x.md"), 2),
    ]

    def test_docs_only_turn_skips_the_command(self):
        cmd = self.touch(self.marker) + "; false"
        self.baseline()
        self.change("docs/x.md", "README.md")  # a new doc and a tracked one
        self.assertEqual(self.stop(cmd), self.skipped(2))
        self.assertFalse(self.marker.exists())
        # Varied sets under the default HARNESS_SOURCE_EXEMPT, each in a repo of its own.
        for i, (rels, n) in enumerate(self.DOCS_ONLY):
            with self.subTest(rels=rels):
                self.baseline(f"docs-only-{i}")
                self.change(*rels)
                self.assertEqual(self.stop(cmd), self.skipped(n))
                self.assertFalse(self.marker.exists())

    def test_docs_only_change_through_the_shell_skips_the_command(self):
        cmd = self.touch(self.marker) + "; false"
        self.baseline()
        self.assertIsNone(self.stop(cmd))  # the first stop records the tree
        # Nothing reported through after_edit.py: the paths come from git status alone.
        self.change("docs/x.md", "docs/y.md", "README.md", record=False)
        self.assertEqual(self.stop(cmd), self.skipped(3))
        self.assertFalse(self.marker.exists())

    def test_a_skipped_turn_records_nothing_as_green(self):
        self.baseline()
        self.change("docs/x.md")
        self.assertEqual(self.stop(self.touch(self.marker)), self.skipped(1))
        self.assertFalse(self.marker.exists())
        state = self.verify_state()
        self.assertNotIn("green", state)
        self.assertNotIn("attempted", state)  # not a failure either
        self.assertTrue(self.dirty.exists())
        # A later source change in the same session runs the command, over both files.
        self.change("app.py")
        self.assertEqual(self.stop(self.touch(self.marker)), self.passed())
        self.assertTrue(self.marker.exists())

    def test_source_path_runs_the_command(self):
        cases = [
            ("README.md", "app.py"),
            ("docs/x.md", "src/lib/util.py"),
            ("docs/x.md", "scripts/build.sh"),
            ("CHANGELOG.md", "Makefile"),
        ]
        for i, rels in enumerate(cases):
            with self.subTest(rels=rels):
                self.baseline(f"source-{i}")
                self.change(*rels)
                self.assertEqual(self.stop(self.touch(self.marker)), self.passed())
                self.assertTrue(self.marker.exists())

    def test_source_change_through_the_shell_beside_a_recorded_doc_runs(self):
        self.baseline()
        self.assertIsNone(self.stop(self.touch(self.marker)))  # records the tree
        self.change("README.md")  # reported through after_edit.py
        self.change("app.py", record=False)  # only git status sees this one
        self.assertEqual(self.stop(self.touch(self.marker)), self.passed())
        self.assertTrue(self.marker.exists())

    def test_test_file_runs_the_command(self):
        cases = [
            ("docs/x.md", "tests/test_app.py"),
            ("README.md", "pkg/test_util.py"),
            ("docs/x.md", "web/a.test.js"),
            # Exempt by extension, but a test by HARNESS_TEST_PATTERNS: a test wins.
            ("docs/x.md", "tests/fixtures/data.json"),
            ("tests/README.md",),
            ("spec/notes.txt",),
        ]
        for i, rels in enumerate(cases):
            with self.subTest(rels=rels):
                self.baseline(f"test-file-{i}")
                self.change(*rels)
                self.assertEqual(self.stop(self.touch(self.marker)), self.passed())
                self.assertTrue(self.marker.exists())

    def test_test_configuration_runs_the_command(self):
        # Each is exempt under the default HARNESS_SOURCE_EXEMPT, and still never skipped.
        configs = [
            "pyproject.toml",
            "setup.cfg",
            "tox.ini",
            "pytest.ini",
            "package.json",
            "jest.config.json",
            ".claude/settings.json",
            ".claude/settings.local.json",
            # A TEST_CONFIG entry without a slash matches the basename at any depth.
            "web/package.json",
            "pkg/setup.cfg",
            "sub/pyproject.toml",
            "vitest.config.json",
            "lib/conftest.py",
        ]
        for i, rel in enumerate(configs):
            with self.subTest(rel=rel):
                self.baseline(f"config-{i}")
                self.change("docs/x.md", rel)
                self.assertEqual(self.stop(self.touch(self.marker)), self.passed())
                self.assertTrue(self.marker.exists())

    def test_project_exempt_setting_is_honoured(self):
        cmd = self.touch(self.marker)
        own = {"env": {"HARNESS_SOURCE_EXEMPT": "assets/**,**/*.md"}}
        # (settings, environment, changed paths, files when skipped or None when it runs)
        cases = [
            # The project's list makes assets/ exempt, which the default does not ...
            (own, {}, ("assets/logo.svg", "README.md"), 2),
            (own, {}, ("assets/icons/a.png",), 1),
            # ... and replaces the default, so docs/notes.txt is no longer exempt.
            (own, {}, ("docs/notes.txt",), None),
            (own, {}, ("README.md", "app.py"), None),
            # The project's HARNESS_TEST_PATTERNS likewise: checks/ holds tests, tests/
            # no longer does.
            ({"env": {"HARNESS_TEST_PATTERNS": "checks/**"}}, {}, ("checks/notes.md",), None),
            ({"env": {"HARNESS_TEST_PATTERNS": "checks/**"}}, {}, ("tests/notes.md",), 1),
            # The environment wins over the project's settings.
            (own, {"HARNESS_SOURCE_EXEMPT": "media/**,**/*.md"}, ("media/clip.mp4",), 1),
            (own, {"HARNESS_SOURCE_EXEMPT": "media/**,**/*.md"}, ("assets/logo.svg",), None),
            (
                {"env": {"HARNESS_TEST_PATTERNS": "checks/**"}},
                {"HARNESS_TEST_PATTERNS": "probes/**"},
                ("probes/notes.md",),
                None,
            ),
            (
                {"env": {"HARNESS_TEST_PATTERNS": "checks/**"}},
                {"HARNESS_TEST_PATTERNS": "probes/**"},
                ("checks/notes.md",),
                1,
            ),
        ]
        for i, (settings, env, rels, n) in enumerate(cases):
            with self.subTest(settings=settings, env=env, rels=rels):
                self.baseline(f"project-{i}", settings=settings)
                self.change(*rels)
                result = self.stop(cmd, env=env)
                if n is None:
                    self.assertEqual(result, self.passed())
                    self.assertTrue(self.marker.exists())
                else:
                    self.assertEqual(result, self.skipped(n))
                    self.assertFalse(self.marker.exists())

    def test_local_settings_do_not_set_the_patterns(self):
        # As in tests_first: the environment, then the main checkout's settings.json, never
        # settings.local.json (gitignored here, so it is not itself a dirty path).
        cmd = self.touch(self.marker)
        local = {"env": {"HARNESS_SOURCE_EXEMPT": "assets/**,**/*.md"}}
        self.write(self.repo / ".gitignore", ".claude/settings.local.json\n")
        self.write(self.repo / ".claude/settings.local.json", json.dumps(local))
        self.baseline()
        self.change("assets/logo.svg", "README.md")
        self.assertEqual(self.stop(cmd), self.passed())
        self.assertTrue(self.marker.exists())
        # The same setting in settings.json is honoured.
        self.baseline("local-vs-shared", settings=local)
        self.change("assets/logo.svg", "README.md")
        self.assertEqual(self.stop(cmd), self.skipped(2))
        self.assertFalse(self.marker.exists())

    def test_a_worktree_reads_the_main_checkouts_settings(self):
        # The branch (not a ticket branch, which the hook skips) forked before the main checkout's settings.json gained
        # HARNESS_SOURCE_EXEMPT, so the worktree's own copy has no such setting.
        cmd = self.touch(self.marker)
        self.baseline()
        self.git(self.repo, "branch", "wt/1-settings")
        own = {"env": {"HARNESS_SOURCE_EXEMPT": "assets/**,**/*.md"}}
        self.baseline(settings=own)
        worktree = self.tmp / "proj-t1"
        self.git(self.repo, "worktree", "add", "-q", str(worktree), "wt/1-settings")
        self.assertFalse((worktree / ".claude/settings.json").exists())
        self.repo, self.src = worktree, worktree / "app.py"
        self.change("assets/logo.svg")
        self.assertEqual(self.stop(cmd), self.skipped(1))
        self.assertFalse(self.marker.exists())
        # A change only the default would exempt is not exempt under the project's list.
        self.change("docs/notes.txt")
        self.assertEqual(self.stop(cmd), self.passed())
        self.assertTrue(self.marker.exists())

    def test_a_staged_rename_counts_its_source(self):
        # git status lists only the new name of a rename; the old one counts too.
        cmd = self.touch(self.marker)
        cases = [
            # A test fixture moved to an exempt name: a test changed, so it runs.
            ("tests/fixtures/expected.json", "data/expected.json", None),
            # Source renamed to an exempt name: source changed, so it runs.
            ("app.py", "notes.txt", None),
            # Between two exempt paths: still docs only, both names counted.
            ("docs/a.md", "docs/b.md", 2),
        ]
        for i, (old, new, n) in enumerate(cases):
            with self.subTest(old=old, new=new):
                self.baseline(f"rename-{i}")
                if old != "app.py":
                    self.write(self.repo / old, "kept\n")
                    self.baseline()
                self.assertIsNone(self.stop(cmd))  # the first stop records the tree
                (self.repo / new).parent.mkdir(parents=True, exist_ok=True)
                self.git(self.repo, "mv", old, new)
                result = self.stop(cmd)
                if n is None:
                    self.assertEqual(result, self.passed())
                    self.assertTrue(self.marker.exists())
                else:
                    self.assertEqual(result, self.skipped(n))
                    self.assertFalse(self.marker.exists())

    def test_an_unchanged_docs_only_turn_is_silent_after_the_first_skip(self):
        cmd = self.touch(self.marker)
        self.baseline()
        self.change("docs/x.md")
        self.assertEqual(self.stop(cmd), self.skipped(1))
        # The next turn changes nothing (a question and its answer): no output at all.
        self.assertIsNone(self.stop(cmd))
        self.assertIsNone(self.stop(cmd))
        # New content in the same file is a change: the line again, then silence.
        self.change("docs/x.md")
        self.assertEqual(self.stop(cmd), self.skipped(1))
        self.assertIsNone(self.stop(cmd))
        # Another doc, through the shell this time.
        self.change("docs/y.md", record=False)
        self.assertEqual(self.stop(cmd), self.skipped(2))
        self.assertIsNone(self.stop(cmd))
        self.assertFalse(self.marker.exists())
        # Nothing was recorded as green along the way: a source change runs it.
        self.change("app.py")
        self.assertEqual(self.stop(cmd), self.passed())
        self.assertTrue(self.marker.exists())

    def test_source_committed_since_the_last_stop_runs_the_command(self):
        # Files that reached HEAD since the previous stop join the skip decision, even when
        # the working tree shows only docs (or nothing) afterwards.
        cmd = self.touch(self.marker)

        def commit(*rels: str) -> None:
            self.git(self.repo, "add", *rels)
            self.git(self.repo, "commit", "-q", "-m", "Through the shell")

        with self.subTest("source written and committed in one Bash call"):
            # git status lists only docs/x.md afterwards.
            self.baseline("committed-source")
            self.change("docs/x.md")
            self.assertEqual(self.stop(cmd), self.skipped(1))
            self.change("src/x.py", record=False)
            commit("src/x.py")
            self.assertEqual(self.stop(cmd), self.passed())
            self.assertTrue(self.marker.exists())

        with self.subTest("a test file committed with the doc: the tree is clean"):
            self.baseline("committed-test")
            self.change("docs/x.md")
            self.assertEqual(self.stop(cmd), self.skipped(1))
            self.change("tests/test_x.py", record=False)
            commit("tests/test_x.py", "docs/x.md")
            self.assertEqual(self.stop(cmd), self.passed())
            self.assertTrue(self.marker.exists())

        with self.subTest("a merge brings in a test file from another branch"):
            self.baseline("merged-test")
            self.git(self.repo, "checkout", "-q", "-b", "feature")
            self.change("tests/test_feature.py", record=False)
            commit("tests/test_feature.py")
            self.git(self.repo, "checkout", "-q", "main")
            self.change("docs/x.md")
            self.assertEqual(self.stop(cmd), self.skipped(1))
            self.git(self.repo, "merge", "-q", "--no-edit", "feature")
            self.assertEqual(self.stop(cmd), self.passed())
            self.assertTrue(self.marker.exists())

        with self.subTest("contrast: only docs reach HEAD, so nothing runs"):
            # The skip line or silence are both fine here.
            self.baseline("committed-doc")
            self.change("docs/x.md")
            self.assertEqual(self.stop(cmd), self.skipped(1))
            commit("docs/x.md")
            self.stop(cmd)
            self.assertFalse(self.marker.exists())
            # And a docs-only merge likewise.
            self.git(self.repo, "checkout", "-q", "-b", "notes")
            self.change("docs/notes.md", record=False)
            commit("docs/notes.md")
            self.git(self.repo, "checkout", "-q", "main")
            self.git(self.repo, "merge", "-q", "--no-edit", "notes")
            self.stop(cmd)
            self.assertFalse(self.marker.exists())

    def test_patterns_fall_back_when_the_main_checkout_cannot_be_found(self):
        # git answers everything except --git-common-dir, so main_checkout fails while the
        # repo works: the project's settings.json cannot be read, and the environment and
        # then the defaults decide. The hook still exits 0 with nothing on stderr.
        cmd = self.touch(self.marker)
        own = {"env": {"HARNESS_SOURCE_EXEMPT": "assets/**,**/*.md"}}
        no_common = str(_SHARED["base"] / "bin-git-no-common") + ":" + SYSTEM_PATH
        # (environment, changed paths, files when skipped or None when it runs)
        cases = [
            ({}, ("docs/notes.txt",), 1),  # the default exempts it, the project would not
            ({}, ("assets/logo.svg",), None),  # the project exempts it, the default does not
            ({"HARNESS_SOURCE_EXEMPT": "assets/**"}, ("assets/logo.svg",), 1),
            ({"HARNESS_SOURCE_EXEMPT": "assets/**"}, ("docs/notes.txt",), None),
        ]
        payload = {
            "session_id": "sess-1",
            "transcript_path": "/dev/null",
            "permission_mode": "default",
            "hook_event_name": "Stop",
            "stop_hook_active": False,
        }
        for i, (env, rels, n) in enumerate(cases):
            with self.subTest(env=env, rels=rels):
                self.baseline(f"no-main-{i}", settings=own)
                self.change(*rels)
                r = self.run_hook(
                    "verify_on_stop.py",
                    dict(payload, cwd=str(self.repo)),
                    dict(env, PATH=no_common, CLAUDE_VERIFY_CMD=cmd),
                )
                self.assertEqual((r.returncode, r.stderr), (0, ""))
                result = json.loads(r.stdout) if r.stdout.strip() else None
                if n is None:
                    self.assertEqual(result, self.passed())
                    self.assertTrue(self.marker.exists())
                else:
                    self.assertEqual(result, self.skipped(n))
                    self.assertFalse(self.marker.exists())

    def test_empty_dirty_set_runs_the_command_as_today(self):
        self.baseline()
        readme = self.repo / "README.md"
        readme.write_text("changed through the shell\n")
        self.assertIsNone(self.stop(self.touch(self.marker)))  # records the tree
        # The tree goes clean: a change since the last stop, but git lists nothing and
        # nothing was recorded. Not a docs-only turn, so the command runs as before.
        self.git(self.repo, "checkout", "--", "README.md")
        self.assertEqual(self.stop(self.touch(self.marker)), self.passed())
        self.assertTrue(self.marker.exists())

    def test_bad_stdin_fails_open(self):
        r = self.run_hook(
            "verify_on_stop.py", "{not json", {"CLAUDE_VERIFY_CMD": "false"}
        )
        self.assertEqual((r.returncode, r.stdout), (0, ""))


class VerifyHelpersTests(unittest.TestCase):
    """verify_on_stop.py's settings lookup and output tail, called directly."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.hook = load_hook("verify_on_stop")

    def test_environment_wins_then_local_then_shared_settings(self):
        root = Path(tempfile.mkdtemp(prefix="harness-verify-"))
        self.addCleanup(shutil.rmtree, root, True)
        (root / ".claude").mkdir()
        (root / ".claude/settings.json").write_text(
            json.dumps(
                {"env": {"CLAUDE_VERIFY_CMD": "shared", "CLAUDE_VERIFY_TIMEOUT": 90}}
            )
        )
        with mock.patch.dict(os.environ):
            for name in ("CLAUDE_VERIFY_CMD", "CLAUDE_VERIFY_TIMEOUT"):
                os.environ.pop(name, None)
            env = self.hook.settings_env(root)
            self.assertEqual(self.hook.setting("CLAUDE_VERIFY_CMD", env), "shared")
            self.assertEqual(self.hook.verify_timeout(env), 90)
            (root / ".claude/settings.local.json").write_text(
                json.dumps({"env": {"CLAUDE_VERIFY_CMD": "local"}})
            )
            env = self.hook.settings_env(root)
            self.assertEqual(self.hook.setting("CLAUDE_VERIFY_CMD", env), "local")
            os.environ["CLAUDE_VERIFY_CMD"] = "from env"
            self.assertEqual(self.hook.setting("CLAUDE_VERIFY_CMD", env), "from env")

    def test_timeout_default_and_cap(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("CLAUDE_VERIFY_TIMEOUT", None)
            self.assertEqual(self.hook.verify_timeout({}), 300)
            for raw, expected in (
                ("45", 45),
                ("2.5", 2.5),
                ("0", 300),
                ("soon", 300),
                ("500", 500),
                ("9999", 600),
            ):
                with self.subTest(raw=raw):
                    os.environ["CLAUDE_VERIFY_TIMEOUT"] = raw
                    self.assertEqual(self.hook.verify_timeout({}), expected)

    def test_tail_keeps_the_last_non_empty_lines(self):
        text = "\n".join(f"l{n}\n  " for n in range(1, 66))
        self.assertEqual(
            self.hook.tail(text).splitlines(),
            ["... (5 earlier lines omitted)"] + [f"l{n}" for n in range(6, 66)],
        )
        self.assertEqual(self.hook.tail("a\n\nb\n"), "a\nb")


# ---------------------------------------------------------------- readonly_bash.py


class ReadonlyBashTests(HookTestCase):
    DENIED = [
        "sed -i 's/a/b/' x.py",
        "echo hi > x.txt",
        "git checkout -- x",
        "rm -rf build",
    ]
    ALLOWED = [
        "git diff --cached",
        "pytest -q",
        "grep -rn foo src",
        "cat x.py | head",
        "make check",
        "ls -la",
    ]

    def guard(self, command: str, agent="harness:reviewer"):
        payload = {
            "session_id": "sess-1",
            "transcript_path": "/dev/null",
            "cwd": str(self.tmp),
            "permission_mode": "default",
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command, "description": "Run it"},
            "tool_use_id": "toolu_01",
        }
        if agent is not None:  # present only inside a subagent (or with --agent)
            payload.update(agent_id="agent-1", agent_type=agent)
        r = self.run_hook("readonly_bash.py", payload)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return json.loads(r.stdout) if r.stdout.strip() else None

    def assertRefused(self, out, command: str, role: str = "reviewer") -> None:
        self.assertEqual(list(out), ["hookSpecificOutput"])
        decision = out["hookSpecificOutput"]
        self.assertEqual(
            [decision["hookEventName"], decision["permissionDecision"]],
            ["PreToolUse", "deny"],
        )
        reason = decision["permissionDecisionReason"]
        self.assertTrue(reason.startswith(f'Refused "{command}": '), reason)
        self.assertIn(
            f"The {role} only reads, searches, diffs and runs tests, so a hook refuses "
            "Bash commands that would change files or git state",
            reason,
        )

    def test_reviewer_is_refused_commands_that_change_things(self):
        for command in self.DENIED:
            with self.subTest(command=command):
                self.assertRefused(self.guard(command), command)

    def test_reviewer_may_read_search_diff_and_test(self):
        for command in self.ALLOWED:
            with self.subTest(command=command):
                self.assertIsNone(self.guard(command))

    def test_only_the_read_only_agents_are_guarded(self):
        command = "echo hi > x.txt"
        for agent in (None, "harness:coder", "general-purpose"):
            with self.subTest(agent=agent):
                self.assertIsNone(self.guard(command, agent))
        for agent, role in (
            ("harness:researcher", "researcher"),
            ("researcher", "researcher"),
            ("reviewer", "reviewer"),
        ):
            with self.subTest(agent=agent):
                self.assertRefused(self.guard(command, agent), command, role)

    def test_bad_input_fails_open(self):
        for stdin in (
            "{not json",
            json.dumps({"agent_type": "harness:reviewer", "tool_name": "Bash"}),
            json.dumps({"agent_type": ["harness:reviewer"], "tool_input": {}}),
        ):
            with self.subTest(stdin=stdin):
                r = self.run_hook("readonly_bash.py", stdin)
                self.assertEqual((r.returncode, r.stdout), (0, ""))


class ReadonlyScratchTests(HookTestCase):
    """#853: mkdir and output redirections pass in the temporary folder Claude Code gives a session,
    /tmp/claude-<uid>/... (/private/tmp/... on a Mac), and nowhere else."""

    def setUp(self) -> None:
        super().setUp()
        temp = Path(os.path.realpath("/tmp"))
        root = temp / f"claude-{os.getuid()}"
        root.mkdir(mode=0o700, exist_ok=True)  # left in place: other tests and sessions share it
        session = Path(tempfile.mkdtemp(prefix="hr-", dir=root))
        self.addCleanup(shutil.rmtree, session, True)
        self.scratch = session / "scratchpad"
        self.scratch.mkdir()
        # Beside the scratch root, wherever TMPDIR points when an agent runs the tests.
        self.outside = Path(tempfile.mkdtemp(prefix="hr-", dir=temp))
        self.addCleanup(shutil.rmtree, self.outside, True)
        self.home, self.tmpdir = self.outside / "home", self.outside / "tmp"
        for d in (self.home, self.tmpdir):
            d.mkdir()
        self.env.update(HOME=str(self.home), TMPDIR=str(self.tmpdir))
        self.spawned = False

    def judge(self, command: str, agent: str = "harness:reviewer", cwd: Path | None = None):
        """The refusal's reason, or None when the command may run: the test's first call is a real
        process, the others run in this one."""
        payload = {
            "session_id": "sess-1",
            "cwd": str(cwd or self.scratch),
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "agent_id": "agent-1",
            "agent_type": agent,
        }
        if self.spawned:
            r = run_in_process(HOOKS / "readonly_bash.py", stdin=json.dumps(payload), cwd=str(self.tmp), env=self.env)
        else:
            self.spawned = True
            r = self.run_hook("readonly_bash.py", payload)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        if not r.stdout.strip():
            return None
        decision = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        return decision["permissionDecisionReason"]

    def test_scratch_targets_pass(self):
        s = self.scratch
        as_tmp = Path("/tmp") / s.relative_to(os.path.realpath("/tmp"))
        for command in (
            f"mkdir -p {s}/x && git diff > {s}/x/out.txt",
            f"mkdir {s}/x",
            f"mkdir -p {s}/x/y/z",
            f"mkdir -p {s}/a {s}/b",
            f"mkdir -p '{s}/with space'",
            f"echo hi > {s}/out.txt",
            f'echo hi > "{s}/out.txt"',
            f"grep -rn foo src >> {s}/out.txt",
            f"pytest -q &> {s}/out.txt",
            f"pytest -q > {s}/out.txt 2>&1",
            f"grep -rn foo src 2>/dev/null > {s}/out.txt",
            f"git log --oneline | head > {s}/log.txt; cat {s}/log.txt",
            f"(mkdir -p {s}/x; ls > {s}/x/ls.txt)",
            f"bash -c 'echo hi > {s}/out.txt'",
            f"cat > {s}/notes.txt <<'EOF'\nrm -rf build\nEOF",
            f"mkdir -p {as_tmp}/x && ls > {as_tmp}/x/out.txt",
        ):
            for agent in ("harness:reviewer", "harness:researcher"):
                with self.subTest(command=command, agent=agent):
                    self.assertIsNone(self.judge(command, agent))

    def test_everything_outside_the_scratch_is_refused(self):
        s, out, home = self.scratch, self.outside, self.home
        temp, uid = out.parent, os.getuid()
        repo = out / "repo"
        copy_repo(_SHARED["template"], repo)
        inner, tree = s / "repo", s / "tree"  # a repository and a worktree inside the scratch folder
        copy_repo(_SHARED["template"], inner)
        self.git(inner, "worktree", "add", "-q", "-b", "topic", str(tree))
        (s / "sub").mkdir()
        (s / "f").write_text("x\n")
        (out / "deep").mkdir()
        (s / "link").symlink_to(out / "deep")
        (s / "file-link").symlink_to(repo / "README.md")
        (s / "dangling").symlink_to(out / "not-yet")

        with self.subTest("control: the same folder takes both forms"):
            self.assertIsNone(self.judge(f"mkdir -p {s}/x && echo hi > {s}/x/out.txt"))

        # Judged from inside the scratch folder: a target that is not a literal absolute path must not
        # pass by being joined to it.
        places = {
            "a repository": f"{repo}/x",
            "a repository in the scratch folder": f"{inner}/new/x",
            "its .git": f"{inner}/.git/hooks/x",
            "a worktree in the scratch folder": f"{tree}/x",
            "home": f"{home}/x",
            "home as ~": "~/x",
            "home as $HOME": "$HOME/x",
            "the temporary folder": f"{temp}/x",
            "TMPDIR": f"{self.tmpdir}/x",
            "a sibling with the same prefix": f"{temp}/claude-{uid}x/x",
            "another user's folder": f"{temp}/claude-{uid + 1}/x",
            "a relative path out": f"../../../{out.name}/x",
            "a link out": f"{s}/link/x",
            "a link to a file outside": f"{s}/file-link",
            "a dangling link out": f"{s}/dangling",
            "back up through a link": f"{s}/link/../x",
            "..": f"{s}/../../../{out.name}/x",
            ".. from a folder that does not exist": f"{s}/no/../../../../{out.name}/x",
            "a variable": "$OUT",
            "a variable under the scratch folder": f"{s}/$NAME",
            "a quoted variable": f'"{s}/${{NAME}}/x"',
            "* under the scratch folder": f"{s}/*/x",
            "? under the scratch folder": f"{s}/su?/x",
            "[] under the scratch folder": f"{s}/[s]ub/x",
            "a substitution": "$(mktemp -d)/x",
            "a substitution under the scratch folder": f"{s}/$(date +%s)",
            "backticks": f"{s}/`date +%s`",
        }
        rows = [(label, form.format(target), "") for label, target in places.items()
                for form in ("mkdir -p {}", "echo hi > {}")]
        rows += [("another form", form.format(f"{repo}/x"), "")
                 for form in ("mkdir {}", "ls >> {}", "ls &> {}", "ls 2> {}")]
        # One allowed target does not carry a refused one; the reason quotes the part that is refused.
        rows += [("mixed", command, part) for command, part in (
            (f"mkdir -p {s}/x {repo}/y", "mkdir"),
            (f"mkdir -p {repo}/y {s}/x", "mkdir"),
            (f"mkdir -p {{{s}/x,{repo}/y}}", "mkdir"),
            (f"echo hi > {s}/x > {repo}/y", "echo"),
            (f"pytest -q > {s}/x 2> {repo}/y", "pytest"),
            (f"mkdir -p {s}/x > {repo}/y", "mkdir"),
            (f"mkdir -p {repo}/y > {s}/x", "mkdir"),
            (f"mkdir -p {s}/x && echo hi > {repo}/y", f"echo hi > {repo}/y"),
            (f"echo hi > {s}/x; mkdir {repo}/y", f"mkdir {repo}/y"),
            (f"D={s}; mkdir -p $D/x", "mkdir -p $D/x"),
            (f"bash -c 'echo hi > {s}/x; mkdir {repo}/y'", "bash -c"),
            # the folder a relative target lands in is the one cd went to, not the session's
            (f"cd {repo} && echo hi > y", "echo hi > y"),
            (f"cd {repo} && mkdir -p y", "mkdir -p y"),
            # xargs and find add targets the command does not show
            (f"echo {repo}/y | xargs mkdir -p", "xargs mkdir -p"),
            (f"echo {repo}/y | xargs mkdir -p {s}/x", "xargs mkdir -p"),
            (f"find {repo} -type d -exec mkdir -p {{}}/y \\;", "find"),
        )]
        rows += [("another writer in the scratch folder", command, "") for command in (
            f"rm -rf {s}/sub",
            f"rmdir {s}/sub",
            f"unlink {s}/f",
            f"mv {s}/f {s}/g",
            f"cp {repo}/README.md {s}/g",
            f"echo hi | tee {s}/g",
            f"touch {s}/g",
            f"chmod +x {s}/f",
            f"chown {uid} {s}/f",
            f"chgrp {os.getgid()} {s}/f",
            f"ln -s {repo} {s}/g",
            f"truncate -s 0 {s}/f",
            f"dd if=/dev/zero of={s}/g count=1",
            f"sed -i '' s/x/y/ {s}/f",
            f"perl -pi -e s/x/y/ {s}/f",
            f"find {s} -name f -delete",
            f"python3 -c \"open('{s}/g', 'w').write('1')\"",
            f"git init {s}/g",
            f"git diff --output={s}/g",
            f"rm -rf {s}/sub > {s}/log.txt",
            f"mkdir -p {s}/x && rm -rf {s}/sub",
        )]
        for label, command, part in rows:
            with self.subTest(label, command=command):
                reason = self.judge(command)
                self.assertIsNotNone(reason, "allowed")
                self.assertTrue(reason.startswith(f'Refused "{part}'), reason)
                self.assertIn("The reviewer only reads", reason)

        for command in ("echo hi > x", "mkdir -p x"):
            with self.subTest("a relative path, the session in a repository", command=command):
                self.assertIsNotNone(self.judge(command, "harness:researcher", cwd=repo))

    def test_unusual_syntax_voids_the_scratch_permission(self):
        """The permission holds for a command in plain syntax: a short list says what may stand outside
        quotes and here-document bodies. With anything else in the command, a write to a scratch path
        is refused and the reason names the piece."""
        s, out = self.scratch, self.outside
        repo, new = out / "repo", out / "new"
        copy_repo(_SHARED["template"], repo)
        (s / "f").write_text("x\n")
        (out / "kept.txt").write_text("x\n")
        os.link(out / "kept.txt", s / "hard")
        (s / "to-hard").symlink_to(s / "hard")

        hidden = f"mkdir -p {s}/x < <(true) {new}"  # the shells make both folders
        proc, arith, cr = r"<\(", r"\(\(", r"(?i)carriage return|\\r"
        # (what it is, the command, the piece of syntax the reason names or None)
        rows = [
            ("a process substitution as the input", hidden, proc),
            ("as the here-string", f"mkdir -p {s}/x <<< <(true) {new}", proc),
            ("a # right after it starts no comment", f"mkdir -p {s}/x <(true)# {new}", proc),
            ("an output one", f"mkdir -p {s}/x >(cat)# {new}", r">\("),
            ("a ) in its comment", f"mkdir -p {s}/x <(echo # )\n) {new}", proc),
            ("a ) in its here-document", f"mkdir -p {s}/x <(cat <<'E'\n)\nE\n) {new}", proc),
            ("a ) in its case pattern", f"mkdir -p {s}/x <(case a in a)\n true;; esac) {new}", proc),
            ("in another part of the command", f"mkdir -p {s}/x && diff <(git show HEAD:a.py) a.py", proc),
            # the same where the command is not the first or the outermost one
            ("in a script", f"bash -c 'mkdir -p {s}/x < <(true) {new}'", proc),
            ("in a script from a here-document", f"bash <<'E'\n{hidden}\nE", proc),
            ("in a substitution", f"echo $({hidden})", proc),
            ("in a quoted substitution", f'echo "$({hidden})"', proc),
            ("after a here-document", f"cat > {s}/a <<'E'\n((\nE\n{hidden}", proc),
            ("after quoted text like a here-document", f"echo \"<<'E'\" > {s}/a\n{hidden}", proc),
            ("after an apostrophe in a comment", f"ls  # don't\n{hidden}  # '", proc),
            # ((
            ("(( as the target", f"echo hi > ((README).md) {s}/x", arith),
            ("((...)) as the target", f"echo hi > ((README.md)) {s}/x", arith),
            ("((...)) as an operand", f"setopt nonomatch; mkdir -p {s}/x ((a))", arith),
            ("((...)) as the target, after a line", f"setopt nonomatch\necho hi > ((a)) {s}/x", arith),
            # a redirection followed by another one before its word
            ("a number range as the target", f"echo hi > <1-5> {s}/y", None),
            ("an open range as the target", f"echo hi > <-> {s}/y", None),
            ("a range, then >>", f"echo hi > <1-5>>{s}/y", None),
            ("a number as the target", f"echo hi > 12>{s}/y", None),
            # what stands before a redirection is a descriptor only as one plain digit
            ("two digits", f"mkdir -p {s}/x 12>{s}/y", "12"),
            ("two digits before an input", f"mkdir -p {s}/x 12</dev/null", "12"),
            ("a quoted digit", f"mkdir -p {s}/x '2'>{s}/y", None),
            ("a digit after empty quotes", f"mkdir -p {s}/x ''2>{s}/y", None),
            ("an escaped digit", f"mkdir -p {s}/x \\2>{s}/y", None),
            ("a digit outside ASCII", f"mkdir -p {s}/x \u00b2>{s}/y", None),
            # a carriage return is part of a name
            ("a carriage return as an operand", f"mkdir -p {s}/x \r\n", cr),
            ("as the target", f"echo hi > \r {s}/x", cr),
            ("in a folder's name", f"echo hi > {s}/cr\r/x", cr),
            ("at the end of a name", f"echo hi > {s}/f\r", cr),
            # the other redirections
            ("<&- with a word", f"mkdir -p {s}/x <&-{new}", "<&"),
            ("<& with a digit and a word", f"mkdir -p {s}/x <&0{new}", "<&"),
            ("<>", f"cat <> {s}/f", "<>"),
            (">& with a file", f"echo hi >& {s}/x", None),
            # harmless here, and not on the list of what a command may hold
            ("backticks", f"echo `date` > {s}/x", None),
            ("an ANSI-C string", f"echo $'a\\tb' > {s}/x", None),
            ("a ( inside a word", f"ls *(N) > {s}/x", None),
            ("a digit before &>", f"2&>{s}/x ls", "2&>"),
            ("[[", f"mkdir -p {s}/x; [[ a =~ a|#c ]] && ls", r"\[\["),
            ("a [ after a name", f"mkdir -p {s}/x; a[ # ]=1 ls", r"a\["),
            ("a word after a }", f"{{ mkdir -p {s}/x; }} always {{ ls; }}", None),
            ("a continued line right after &", f"mkdir -p {s}/x &\\\n> {s}/y", None),
        ]
        # The shell runs the substitutions in a here-document whose delimiter is not quoted.
        rows += [("an unquoted here-document", command, None) for command in (
            f"cat > {s}/notes.md <<EOF\nThe fix runs `git stash` first\nEOF",
            f"cat > {s}/notes.md <<EOF\n$(mkdir -p {repo}/y)\nEOF",
            f"cat > {s}/notes.md <<-EOF\n\t$(mkdir -p {repo}/y)\n\tEOF",
            f"cat <<EOF | head > {s}/notes.md\n$(mkdir -p {repo}/y)\nEOF",
            f"cat > {s}/a <<'EOF'\nx\nEOF\ncat > {s}/b <<EOF\n`git stash`\nEOF",
        )]
        rows += [("what find runs", command, None) for command in (
            f"find {s}/f -exec mkdir -p {s}/x + {new} \\;",
            f"find {s}/f -exec mkdir -p {s}/x \\;",
            f"find {s}/f -execdir mkdir -p {s}/x \\;",
            f"find {s}/f -ok mkdir -p {s}/x \\;",
            f"find {s}/f -okdir mkdir -p {s}/x \\;",
            f"find {s}/f -exec bash -c 'echo hi > {s}/x' \\;",
        )]
        rows += [("a file with a second name outside", command, None) for command in (
            f"echo hi > {s}/hard",
            f"echo hi >> {s}/hard",
            f"echo hi > {s}/to-hard",
        )]
        for label, command, piece in rows:
            with self.subTest(label, command=command):
                reason = self.judge(command)
                self.assertIsNotNone(reason, "allowed")
                self.assertTrue(reason.startswith('Refused "'), reason)
                self.assertIn("The reviewer only reads", reason)
                if piece:  # looked for after the quoted command, which holds it anyway
                    self.assertRegex(reason.split('": ', 1)[1].replace(str(s), "<scratch>"), piece)

    def test_everyday_commands_keep_the_scratch_permission(self):
        s = self.scratch
        (s / "sub" / "inner").mkdir(parents=True)  # a folder has several links of its own
        (s / "f").write_text("x\n")
        odd = "`git stash` $(git stash) $((1 + 1)) ((a)) <(b) >(c) <& <> 12> > > \u00b2>\r"
        for command in (
            f"mkdir -p {s}/a {s}/b {s}/c/d",
            f"mkdir -p {s}/sub {s}/sub/inner/new",
            f"echo hi > {s}/f; echo hi >> {s}/f",
            f"git diff > {s}/x 2>&1",
            f"git diff main...HEAD 2>/dev/null > {s}/x",
            f"pytest -q 1>{s}/out.txt 2>{s}/err.txt",
            f"ls >| {s}/x; ls &>> {s}/x",
            f"pytest -q 2>&1 | tail -n 20 > {s}/x",
            f"git log --oneline | head -n 20 > {s}/x || echo none",
            f"pytest -q > {s}/x 2>&1 &",
            f"sort < {s}/f > {s}/x",
            f'grep foo <<< "$USER" > {s}/x',
            f"(cd src && ls) > {s}/x",
            f"{{ git status; git diff; }} > {s}/x",
            # here-documents: data when the delimiter is quoted, and harmless without a substitution
            f"cat > {s}/notes.md <<'EOF'\n{odd}\nit's \"odd\nEOF",
            f'cat > {s}/notes.md <<"EOF"\n{odd}\nEOF\nmkdir -p {s}/x',
            f"cat > {s}/notes.md <<\\EOF\n{odd}\nEOF",
            f"cat > {s}/notes.md <<EOF\n$USER's note: 2 < 3, ((a)), <(b), 12> and <&\nEOF",
            # loops
            f"for f in a.py b.py; do wc -l $f; done > {s}/x",
            f'for f in a.py b.py; do\n  head -n 3 "$f" >> {s}/x\ndone',
            f"while read -r f; do echo ${{f}}; done < {s}/f > {s}/x",
            # substitutions as arguments
            f'git show "$(git rev-parse HEAD)" > {s}/x',
            f"git diff $(git merge-base main HEAD) > {s}/x",
            # quoted text and comments
            f"echo '{odd}' > {s}/x",
            f'grep -rnE "<\\(|\\(\\(|<&|<>|12>" src > {s}/x',
            f"mkdir -p {s}/x  # don't use <(a) or ((b)) here",
            # find's own redirection is not what -exec runs
            f"find . -name '*.py' -exec grep -l foo {{}} + > {s}/x",
            f"find . -name '*.py' -exec grep -l foo {{}} \\; > {s}/x",
            f"echo 'git status' > {s}/a.sh && bash {s}/a.sh",
            # no scratch path, so no permission to lose
            "diff <(git show HEAD:a.py) a.py 2>/dev/null",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self.judge(command))

    def test_empty_here_documents_keep_the_scratch_permission(self):
        """A here-document may hold nothing. Each command is judged twice: writing to a scratch path
        where the {} is, and writing to a path outside there."""
        s, out = self.scratch, self.outside
        for label, form in (
            ("the only command", "cat > {} <<E\nE"),
            ("first", f"cat > {s}/a <<E\nE\nls > {{}}"),
            ("in the middle", f"mkdir -p {s}/x\ncat > {s}/x/a <<E\nE\nls > {{}}"),
            ("last", f"ls > {{}}; cat > {s}/a <<E\nE"),
            ("last, with a newline", f"ls > {{}}; cat > {s}/a <<E\nE\n"),
            ("two on one line", f"cat > {s}/a <<E; cat > {{}} <<F\nE\nF"),
            ("before one with text", f"cat > {s}/a <<E\nE\ncat > {{}} <<E\nx\nE"),
            ("after one with text", f"cat > {s}/a <<E\nx\nE\ncat > {{}} <<E\nE"),
        ):
            for quote in ("", "'"):
                command = re.sub(r"<<(\w)", rf"<<{quote}\1{quote}", form)
                with self.subTest(label, command=command):
                    self.assertIsNone(self.judge(command.format(f"{s}/new")))
                    reason = self.judge(command.format(f"{out}/new"))
                    self.assertIsNotNone(reason, "allowed")
                    self.assertIn(f"it writes to {out}/new through a redirection", reason)

    def test_many_here_documents_are_judged_in_time(self):
        """The hook has 10 s, so its time may not grow with the square of their number. Measured as this
        process's CPU time, which other work on the machine hardly changes."""
        s, out = self.scratch, self.outside
        self.assertIsNone(self.judge(f"echo hi > {s}/x"))  # the real process; the others run in this one
        for delimiter in ("'E'", "E"):
            with self.subTest(delimiter=delimiter):
                many = f"cat <<{delimiter}\nx\nE\n" * 5000
                start = time.process_time()
                reason = self.judge(f"mkdir -p {s}/x && echo hi > {s}/x/o\n{many}echo hi > {out}/new")
                spent = time.process_time() - start
                # refused for its last line alone, so all before it was read and found plain
                self.assertIsNotNone(reason, "allowed")
                self.assertTrue(reason.startswith(f'Refused "echo hi > {out}/new"'), reason)
                self.assertLess(spent, 3)


class ReadonlyRulesTests(unittest.TestCase):
    """readonly_bash.py's command splitting and rules, called directly."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.hook = load_hook("readonly_bash")

    def test_every_part_of_a_command_is_checked(self):
        for command, part in (
            ("ls & rm x", "rm x"),
            (
                "cd src && grep -n x a.py; sed -i.bak 's/x/y/' a.py",
                "sed -i.bak 's/x/y/' a.py",
            ),
            ("git status || git stash", "git stash"),
            ("ls\nrm x", "rm x"),
            ('echo "$(rm x)"', "rm x"),
            ("echo `touch y`", "touch y"),
            ("(cd sub && mkdir out)", "mkdir out"),
            ("FOO=1 rm x", "FOO=1 rm x"),
            ("find . -name '*.pyc' | xargs -n 1 rm", "xargs -n 1 rm"),
            ("bash -c 'git stash'", "bash -c 'git stash'"),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.hook.refusal(command)[0], part)

    def test_rules(self):
        for command, why in (
            ("pytest -q > out.txt", "it writes to out.txt through a redirection"),
            ("echo x &> log.txt", "it writes to log.txt through a redirection"),
            ("perl -pi -e 's/a/b/' f", "perl -i edits files in place"),
            ("chmod +x run.sh", "chmod changes files"),
            ("kill 123", "kill stops processes"),
            ("find . -name '*.pyc' -delete", "find -delete deletes or writes files"),
            ("find . -name '*.pyc' -exec rm {} ;", "rm changes files"),
            ("git branch topic", "git branch can change files or git state"),
            ("git -C repo commit -m x", "git commit can change files or git state"),
            ("git diff --output=p.diff", "git diff --output writes a file"),
            ("uv add requests", "uv add changes packages"),
            ("uv pip install x", "uv pip install changes packages"),
            ("npm install", "npm install changes packages"),
            ("python3 -m pip install x", "python -m pip install changes packages"),
            (
                "python3 -c \"open('x', 'w').write('1')\"",
                "python opens a file for writing",
            ),
            (
                "python3 -c \"import pathlib; pathlib.Path('x').write_text('y')\"",
                "python writes, moves or deletes files",
            ),
            (
                "python3 - <<'EOF'\nlog = open('out.txt', mode='a')\nEOF",
                "python opens a file for writing",
            ),
            ("bash <<EOF\nrm -rf build\nEOF", "rm changes files"),
            ("make", "make without a target runs the default build"),
            ("make -C sub install", "make install is not check, test or lint"),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.hook.refusal(command)[1], why)

    def test_reading_searching_diffing_and_testing_pass(self):
        for command in (
            "pytest -q 2>&1 | tail -20",
            "grep -rn foo src 2>/dev/null",
            "echo done >&2",
            "grep -rn 'a > b' src",
            "git --no-pager log --oneline -5",
            "git -C repo show HEAD:a.py | diff - a.py",
            "git diff $(git merge-base main HEAD)",
            "diff <(git show HEAD:a.py) a.py",
            "git branch -a",
            "git stash list",
            "uv run pytest -q",
            "npm test",
            "make -j 4 test lint",
            "PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests",
            "python3 -c \"print(open('a.json').read())\"",
            "python3 - <<'EOF'\nimport json\nprint(json.load(open('x.json')))\nEOF",
            "cat <<'EOF'\nrm -rf build\nEOF",
            "ls  # rm build",
            "echo $((1 > 0))",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self.hook.refusal(command))


if __name__ == "__main__":
    unittest.main()
