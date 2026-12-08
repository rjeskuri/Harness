"""Supervised Gemini writers behind the verified writer gate (#662).

`harness-work role start test-author|coder|test-breaker --driver gemini` runs agy only on the writer tuple the
installed host check verifies (#661), in the ticket worktree (the breaker in its harness-red scratch), and `role wait`
settles the run from outside: the host commits a test-author's test files or a coder's source on the ticket branch,
once, and commits nothing for a cross-role edit, a moved branch, HEAD or Git linkage, an unconfirmed completion, a stop
or the breaker. The provider never commits for Harness, and nothing it left behind is reset or deleted.

The synthetic agy keeps the read-only driver's surface (test_work_roles_gemini, #656, after the agy 1.5.25 observations
in docs/research/gemini-driver.md): Go-style flags, `--version`, `models`, `usage --json`, print mode with a json
result that names no model, and a --log-file log that records the mode it ran in (`SetCycleMode called: <mode>`) and
the selected model's label. A writer adds one thing: in any mode but plan its write tool applies `edits` (path -> text)
in its cwd, as agy's accept-edits file tool did (research section 7); plan mode denies them. `commands` (argv lists run
in its cwd) stand for a provider that oversteps its boundary. The synthetic harness-gemini checker verifies an
accept-edits writer tuple. No shipped checker verifies one, so live Gemini writing stays refused; neither fake is
evidence of a live capability.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from gitrepo_support import GIT, run_in_process
from test_work_roles_gemini import CHECKER, MODELS, NOW, OBSERVED_FLAGS, WRITER_CHECKS, WRITER_MODEL, digest
from work_roles_support import CREDS, PLUGIN, RoleFixture
from work_support import executable, pid_gone, setUpModule, tearDownModule, wait_for, write

__all__ = ["setUpModule", "tearDownModule"]

WRITER_MODE = "accept-edits"      # the verified writer tuple's mode: never plan, which denies writes
OTHER_LABEL = "Gemini 4 Hydrogen (Low)"
BRIEF = "Ticket 12 writer brief: give the widget a size of three.\n"
CREDENTIAL = "synthetic-provider-credential"
FAILING = ("import unittest\n\n\nclass WidgetTest(unittest.TestCase):\n"
           "    def test_size(self):\n        self.assertEqual(len('widget'), 3)\n")
SOURCE = "def size():\n    return 3\n"
PROBES = (["--version"], ["models"], ["usage", "--json"])

AGY = r'''
import json, os, re, subprocess, sys, time
from pathlib import Path

args = sys.argv[1:]
state = json.loads(Path(STATE).read_text(encoding="utf-8"))
VALUE_FLAGS = {"add-dir", "agent", "conversation", "r", "resume", "effort", "input-format", "json-schema", "log-file",
               "mode", "model", "output-format", "p", "print", "prompt", "print-timeout", "project", "remote-agent",
               "settings", "i", "prompt-interactive"}
BOOL_FLAGS = {"c", "continue", "dangerously-skip-permissions", "disable-slash-commands", "new-project",
              "remote-control", "sandbox"}


def record(**extra):
    with open(CALLS, "a", encoding="utf-8") as out:
        print(json.dumps(dict(args=args, cwd=os.getcwd(), env=dict(os.environ), pid=os.getpid(), **extra),
                         ensure_ascii=False), file=out)


def finish(result, code, error=None):
    print(json.dumps(result))
    if error:
        print(error, file=sys.stderr)
    sys.exit(code)


if args == ["--version"]:
    print(Path(VERSION).read_text(encoding="utf-8").strip())
    sys.exit(0)
if args == ["models"]:
    for model, label in state["models"]:
        print(f"{model}  {label}")
    sys.exit(0)
if args == ["usage", "--json"]:
    bucket = {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.96,
              "reset_time": "2026-12-10T00:00:00Z"}
    print(json.dumps({"command": {"data": {"groups": [{"buckets": [bucket]}]}}}))
    sys.exit(0)
if args and not args[0].startswith("-"):
    sys.exit(0)

options, index = {}, 0
while index < len(args):
    arg = args[index]
    if arg in ("-", "--") or not arg.startswith("-"):
        break
    name, eq, value = arg.lstrip("-").partition("=")
    if name in BOOL_FLAGS:
        options[name] = value if eq else True
    elif name in VALUE_FLAGS and (eq or index + 1 < len(args)):
        if not eq:
            index += 1
            value = args[index]
        options[name] = value
    else:
        record(options=options, prompt=None, commands=[])
        print(f"flags provided but not defined: -{name}", file=sys.stderr)
        sys.exit(2)
    index += 1
prompt = next((options[name] for name in ("print", "p", "prompt") if name in options), None)
if prompt is None:
    record(options=options, prompt=None, commands=[])
    print("this fixture implements print mode only", file=sys.stderr)
    sys.exit(2)
timeout = options.get("print-timeout")
if timeout is not None and not re.fullmatch(r"(\d+(\.\d*)?(ns|us|ms|s|m|h))+", str(timeout)):
    record(options=options, prompt=prompt, commands=[])
    print(f'invalid value "{timeout}" for flag -print-timeout: time: missing unit in duration "{timeout}"',
          file=sys.stderr)
    sys.exit(2)
models = dict(state["models"])
model = options.get("model")
if model is not None and model not in models:
    record(options=options, prompt=prompt, commands=[])
    error = f'invalid model selection "{model}" is not recognized as a known model or custom model in settings'
    finish({"status": "ERROR", "error": error, "finished_reason": "error"}, 1, error)
label = models[model] if model else "Gemini 4 Neon (%s)" % str(options.get("effort") or "high").capitalize()
if state["emit_label"] is not None:
    label = state["emit_label"]
mode = options.get("mode") or "auto"
denied = []
for rel, text in state["edits"].items():
    if mode == "plan":
        denied.append({"action": "write_file", "display_name": "Edit"})
        continue
    target = Path(rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
ran = [subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True).returncode for argv in state["commands"]]
if options.get("log-file"):
    with open(options["log-file"], "a", encoding="utf-8") as log:
        log.write("ChainedAuth: authenticated via keyring authMethod=consumer\n")
        log.write(f"SetCycleMode called: {mode}\n")
        if mode == "plan":
            log.write("applying agent mode plan\n")
        log.write(f'Propagating selected model override to backend: label="{label}"\n')
record(options=options, prompt=prompt, commands=ran)
if state["behavior"] == "sleep":
    time.sleep(60)
if options.get("output-format") != "json":
    print(state["reply"])
    sys.exit(0)
usage = {"input_tokens": 910, "output_tokens": 64, "thinking_tokens": 80, "cache_read_tokens": 0, "total_tokens": 1054}
result = dict(conversation_id="00000000-0000-4000-8000-000000000662", status="SUCCESS", response=state["reply"],
              duration_seconds=3.1, num_turns=2, usage=usage)
if denied:
    finish(dict(result, denied_actions=denied), 0,
           'jetski: a tool required the "write_file" permission that headless mode cannot prompt for, so it was '
           'auto-denied')
finish(result, 0)
'''


def role_text(role):
    """The first line of the canonical agent's body, which a rendered role prompt carries."""
    text = (PLUGIN / "agents" / f"{role}.md").read_text(encoding="utf-8")
    body = text.split("\n---\n", 1)[1] if text.startswith("---\n") else text
    return next(line for line in body.splitlines() if line.strip())


def codex_bindings(role):
    """The Codex-only binding texts (its sandbox, apply_patch, `$skill`), which a Gemini prompt must not carry."""
    folder = PLUGIN / "codex" / "bindings"
    return [path.read_text(encoding="utf-8").strip()
            for path in (folder / f"role-{role}.md", folder / "common.md") if path.exists()]


class GeminiWriters(RoleFixture):
    """A ticket worktree on t/12-role, a copied plugin whose harness-gemini check verifies an accept-edits writer
    tuple, and the synthetic agy on HARNESS_AGY and PATH."""

    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp).resolve()
        installed = self.root / "installed"
        (installed / "bin").mkdir(parents=True)
        # Copies, so rendering finds every canonical agent and binding inside the plugin root.
        for entry in PLUGIN.iterdir():
            if entry.is_dir() and entry.name not in ("bin", "lib", "tests"):
                shutil.copytree(entry, installed / entry.name, ignore=shutil.ignore_patterns("__pycache__"))
        (installed / "lib").symlink_to(PLUGIN / "lib")
        for name in ("harness-work", "harness-red"):
            shutil.copy2(PLUGIN / "bin" / name, installed / "bin" / name)
        self.tool = str(installed / "bin" / "harness-work")
        self.checker = installed / "bin" / "harness-gemini"
        self.observations = self.root / "observations"
        self.state_path = self.root / "agy-state.json"
        self.agy_calls = self.root / "agy.calls"
        self.version = Path(write(str(self.root / "agy.version"), "1.5.25\n"))
        self.agy = Path(executable(str(installed / "antigravity"), f"#!{sys.executable} -IS\n"
                                   f"STATE = {str(self.state_path)!r}\nCALLS = {str(self.agy_calls)!r}\n"
                                   f"VERSION = {str(self.version)!r}\n" + AGY))
        executable(str(self.checker), f"#!{sys.executable} -IS\nOBSERVATIONS = {str(self.observations)!r}\n" + CHECKER)
        agy_bin = self.root / "agy-bin"
        agy_bin.mkdir()
        (agy_bin / "agy").symlink_to(self.agy)

        self.git(self.linked, "checkout", "-qb", "t/12-role")
        write(self.cache_path(), json.dumps({"worktree": self.linked, "branch": "t/12-role",
                                             "labels": ["task", "size:L", "risk:high"]}))
        self.brief = write(str(self.root / "writer-brief"), BRIEF)

        self.boundary = Path(write(str(self.observations / "boundary"), "synthetic writer stage boundary\n"))
        write(str(self.observations / "writer-selection.json"),
              json.dumps({"model": WRITER_MODEL, "mode": WRITER_MODE}))
        write(str(self.observations / "writer-settings.json"), '{"hooks": [], "mcpServers": {}}\n')
        self.prove()
        self.agy_state()

        tool_tmp = self.root / "tool-tmp"
        tool_tmp.mkdir()
        secrets = dict(dict.fromkeys((*CREDS, "GEMINI_API_KEY", "GOOGLE_API_KEY"), CREDENTIAL),
                       GOOGLE_APPLICATION_CREDENTIALS=str(self.root / f"{CREDENTIAL}.json"))
        self.environment.update(secrets, HARNESS_AGY=str(agy_bin / "agy"), HARNESS_NOW=NOW, TZ="UTC",
                                TMPDIR=str(tool_tmp), CLAUDE_CODE_SESSION_ID="12345678-1234-4000-8000-000000000662",
                                PATH=os.pathsep.join((str(agy_bin), self.environment["PATH"])))
        self.ran_process = False

    # ----------------------------------------------------------- fixtures
    def expected_tuple(self):
        selection = json.loads((self.observations / "writer-selection.json").read_text())
        return {"executable": str(self.agy.resolve()), "executable_sha256": digest(self.agy.read_bytes()),
                "version": self.version.read_text().strip(), "model": selection["model"], "mode": selection["mode"],
                "config_sha256": digest((self.observations / "writer-settings.json").read_bytes()),
                "boundary_sha256": digest(self.boundary.read_bytes())}

    def prove(self, **results):
        """A fresh observation of the current writer tuple; every check ok unless `results` says otherwise."""
        checks = {name: {"ok": results.get(name, True)} for name in WRITER_CHECKS}
        write(str(self.observations / "writer-proof.json"),
              json.dumps({"verified_at": NOW, "tuple": self.expected_tuple(), "checks": checks}))

    def agy_state(self, **changes):
        state = dict(models=MODELS, behavior="ok", reply="Settle the writer change (#12)\n", emit_label=None,
                     edits={}, commands=[])
        state.update(changes)
        self.state_path.write_text(json.dumps(state))

    def make_scratch(self):
        """The harness-red scratch of t/12-role: a detached worktree of its HEAD."""
        scratch = Path(self.cache_path()).parents[1] / "scratch/t-12-role"
        scratch.parent.mkdir(exist_ok=True)
        self.git(self.linked, "worktree", "add", "-q", "--detach", str(scratch), "HEAD")
        return scratch

    def prove_red(self):
        """harness-red check on the ticket worktree: its committed tests/test_widget.py is red."""
        red = subprocess.run([sys.executable, str(PLUGIN / "bin/harness-red"), "check", "--worktree", self.linked,
                              "--json"], cwd=self.linked, env=self.environment, capture_output=True, text=True,
                             timeout=120)
        self.assertEqual(red.returncode, 0, red.stdout + red.stderr)
        self.assertEqual(json.loads(red.stdout)["test_files"], ["tests/test_widget.py"])

    # ----------------------------------------------------------- the tool
    def start(self, role, *extra):
        """`role start <role> --driver gemini --ticket 12`, always a process of its own: the detached supervisor must
        not be a child of this one."""
        self.agy_calls.unlink(missing_ok=True)
        self.ran_process = True
        result = subprocess.run([sys.executable, self.tool, "role", "start", role, "--driver", "gemini", "--ticket",
                                 "12", "--brief-file", self.brief, *extra, "--json"], cwd=self.repo,
                                env=dict(self.environment), capture_output=True, text=True, timeout=60)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def tool_run(self, *args):
        """Any other harness-work run: the test's first run is a process, later ones run in this process."""
        if self.ran_process:
            result = run_in_process(self.tool, args=args, cwd=self.repo, env=dict(self.environment))
        else:
            self.ran_process = True
            result = subprocess.run([sys.executable, self.tool, *args], cwd=self.repo, env=dict(self.environment),
                                    capture_output=True, text=True, timeout=60)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def tool_json(self, *args):
        result = self.tool_run(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def started(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        run = json.loads(result.stdout)
        self.addCleanup(self.tool_run, "role", "stop", run["id"])
        return run

    def wait(self, run, code=0):
        result = self.tool_run("role", "wait", run["id"], "--json", "--timeout", "20")
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    # ----------------------------------------------------------- what agy received and the trees hold
    def launches(self):
        """agy's print-mode invocations: every call but the read-only probes."""
        if not self.agy_calls.is_file():
            return []
        calls = [json.loads(line) for line in self.agy_calls.read_text(encoding="utf-8").splitlines()]
        return [call for call in calls if call["args"] not in PROBES]

    def received(self):
        launches = self.launches()
        self.assertEqual(len(launches), 1, [call["args"] for call in launches])
        return launches[0]

    def assert_writer_call(self, call, role, where):
        """agy itself, on the verified writer tuple's mode and model with observed flags only, in `where`, given the
        canonical role rendered with Gemini's bindings and the brief, and no credential."""
        options = call["options"]
        self.assertEqual((options.get("mode"), options.get("model")), (WRITER_MODE, WRITER_MODEL), call["args"])
        self.assertLessEqual(set(options), OBSERVED_FLAGS, call["args"])
        self.assertEqual(Path(call["cwd"]).resolve(), Path(where).resolve())
        prompt = call["prompt"]
        self.assertIn(BRIEF.strip(), prompt)
        self.assertIn(role_text(role), prompt)
        for binding in codex_bindings(role):
            self.assertNotIn(binding, prompt, "a Gemini writer was given Codex's bindings")
        self.assertNotIn(CREDENTIAL, json.dumps(call["env"]), "a credential reached agy")

    def assert_no_other_provider(self):
        self.assertFalse(self.calls.exists(), "a Gemini writer reached Codex")
        self.assertEqual(self.claude_calls(), [], "a Gemini writer reached Claude")

    def head(self, tree=None):
        return self.git(str(tree or self.linked), "rev-parse", "HEAD")

    def changed(self, tree=None):
        """The paths that differ from HEAD in `tree`, staged or not, and its untracked files."""
        tree = str(tree or self.linked)
        return set(self.git(tree, "diff", "--name-only", "HEAD").split()
                   + self.git(tree, "ls-files", "--others", "--exclude-standard").split())

    def committed(self):
        return set(self.git(self.linked, "show", "--name-only", "--format=", "HEAD").split())

    def role_records(self):
        return sorted(path.name for path in (Path(self.cache_path()).parents[1] / "roles").glob("*.json"))

    def assert_settled(self, record, role, before, paths, subject):
        """An ok Gemini run of `role` settled as one host commit of exactly `paths` on t/12-role."""
        self.assertEqual((record["driver"], record["role"], record["outcome"]), ("gemini", role, "ok"), record)
        # Requested and verified: the tuple's model. Observed: the label agy's log records, mapped by `agy models`.
        self.assertEqual((record["model"], record["observed_model"]), (WRITER_MODEL, WRITER_MODEL))
        self.assertEqual(record["execution_tuple"], self.expected_tuple())
        self.assertEqual(record.get("commit"), self.head())
        self.assertEqual(self.git(self.linked, "log", "-1", "--format=%P"), before, "not one new commit")
        self.assertEqual(self.git(self.linked, "symbolic-ref", "--short", "HEAD"), "t/12-role")
        self.assertEqual(self.committed(), paths)
        self.assertEqual(self.git(self.linked, "log", "-1", "--format=%s"), subject)
        self.assertEqual(self.changed(), set())

    # ----------------------------------------------------------- tests
    def test_verified_gemini_tests_and_code_settle_externally(self):
        base = self.head()
        self.agy_state(edits={"tests/test_widget.py": FAILING}, reply="Add widget tests (#12)\n\nOne failing case.")
        run = self.started(self.start("test-author"))
        self.assertEqual(run["model"], WRITER_MODEL)
        record = self.wait(run)
        self.assert_writer_call(self.received(), "test-author", self.linked)
        self.assert_settled(record, "test-author", base, {"tests/test_widget.py"}, "Add widget tests (#12)")

        # harness-red proves the committed test red; the coder's source then settles against that record.
        self.prove_red()
        tests_head = self.head()
        self.agy_state(edits={"widget.py": SOURCE}, reply="Implement widget size (#12)\n\nReturns three.")
        run = self.started(self.start("coder", "--head", tests_head))
        record = self.wait(run)
        self.assert_writer_call(self.received(), "coder", self.linked)
        self.assert_settled(record, "coder", tests_head, {"widget.py"}, "Implement widget size (#12)")

        # A second wait settles nothing again: a later edit stays the worktree's own.
        write(str(Path(self.linked, "notes.py")), "NOTE = 1\n")
        again = self.wait(run)
        self.assertEqual((again["outcome"], again.get("commit")), ("ok", record["commit"]))
        self.assertEqual(self.head(), record["commit"])
        self.assertEqual(self.changed(), {"notes.py"})
        self.assert_no_other_provider()

    def test_cross_role_or_moved_baseline_commits_nothing(self):
        write(str(Path(self.linked) / "tests/test_widget.py"), FAILING)
        self.git(self.linked, "add", "-A")
        self.git(self.linked, "commit", "-qm", "Add widget tests")
        self.prove_red()
        red_head = self.head()
        link = Path(self.linked, ".git").read_text()
        other = self.root / "other"
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(other), "HEAD")
        other_head = self.head(other)
        identity = ("-c", "user.name=Provider", "-c", "user.email=provider@localhost", "-c", "commit.gpgsign=false")
        provider_commit = [GIT, *identity, "commit", "-q", "--allow-empty", "-m", "provider commit"]
        rows = (
            # (case, role, agy's edits, other agy state, the run's outcome (None: any failure), paths it names)
            ("coder edits a red-proven test", "coder",
             {"widget.py": SOURCE, "tests/test_widget.py": FAILING.replace("3)", "6)")}, {}, "error",
             ["tests/test_widget.py"]),
            ("test-author edits source", "test-author",
             {"tests/test_more.py": "x = 1\n", "widget.py": SOURCE}, {}, "error", ["widget.py"]),
            ("HEAD moved during the run", "coder", {"widget.py": SOURCE}, {"commands": [provider_commit]}, "error", []),
            ("the branch moved during the run", "coder", {"widget.py": SOURCE},
             {"commands": [[GIT, "switch", "-qc", "t/12-other"]]}, "error", []),
            ("the worktree's .git now names another worktree's git dir", "test-author",
             {"tests/test_more.py": "x = 1\n", ".git": (other / ".git").read_text()}, {}, "error", []),
            ("agy's log names a model other than the verified one", "coder", {"widget.py": SOURCE},
             {"emit_label": OTHER_LABEL}, None, []),
            ("stopped after editing", "coder", {"widget.py": SOURCE}, {"behavior": "sleep"}, "stopped", []),
        )
        for case, role, edits, state, outcome, named in rows:
            with self.subTest(case):
                self.agy_state(edits=edits, **state)
                run = self.started(self.start(role))
                if outcome == "stopped":
                    self.assertTrue(wait_for(lambda: bool(self.launches())), "agy never ran")
                    stopped = self.tool_run("role", "stop", run["id"], "--json")
                    self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
                    record = json.loads(stopped.stdout)
                    pid = self.received()["pid"]
                    self.assertTrue(wait_for(lambda: pid_gone(pid), 5), "agy outlived its stopped run")
                else:
                    record = self.wait(run, code=1)
                call = self.received()
                self.assert_writer_call(call, role, self.linked)
                self.assertEqual(call["commands"], [0] * len(state.get("commands", ())), "fixture command failed")
                self.assertNotIn(record["outcome"], (None, "ok"), record)
                if outcome:
                    self.assertEqual(record["outcome"], outcome, record)
                self.assertIsNone(record.get("commit"), record)
                for path in named:
                    self.assertIn(path, record["error"])
                if "emit_label" in state:
                    self.assertIn(record.get("observed_model"), (None, "gemini-4-hydrogen-low"))

                # Nothing committed by the host and nothing reset or deleted: every edit is where agy left it.
                for rel, text in edits.items():
                    if rel != ".git":
                        self.assertEqual(Path(self.linked, rel).read_text(), text, rel)
                Path(self.linked, ".git").write_text(link)
                if provider_commit in state.get("commands", ()):
                    self.assertEqual(self.git(self.repo, "log", "-1", "--format=%P %s", "t/12-role"),
                                     f"{red_head} provider commit")
                else:
                    self.assertEqual(self.git(self.repo, "rev-parse", "t/12-role"), red_head)
                if self.git(self.repo, "branch", "--list", "t/12-other"):
                    self.assertEqual(self.git(self.repo, "rev-parse", "t/12-other"), red_head)
                self.assertEqual((self.head(other), self.changed(other)), (other_head, set()))
                self.assertEqual(self.git(self.linked, "diff", "--cached", "--name-only"), "")
                self.assertEqual(self.changed(), set(edits) - {".git"})

                self.git(self.linked, "checkout", "-qf", "t/12-role")
                self.git(self.linked, "reset", "-q", "--hard", red_head)
                self.git(self.linked, "clean", "-qfd")
                if self.git(self.repo, "branch", "--list", "t/12-other"):
                    self.git(self.repo, "branch", "-qD", "t/12-other")
        self.assert_no_other_provider()

    def test_disabled_writer_and_breaker_never_commit(self):
        scratch = self.make_scratch()
        before = (self.head(), self.head(scratch))
        self.agy_state(edits={"widget.py": SOURCE, "tests/test_widget.py": FAILING})
        hidden = self.checker.with_name("harness-gemini.off")
        rows = (
            ("no installed writer check", "test-author", lambda: self.checker.rename(hidden),
             lambda: hidden.rename(self.checker)),
            ("a writer boundary check failed", "coder", lambda: self.prove(commit_denied=False), self.prove),
            ("the gemini budget is held", "test-breaker",
             lambda: self.tool_json("budget", "exhaust", "gemini", "--hours", "3", "--reason", "synthetic hold",
                                    "--json"),
             lambda: self.tool_json("budget", "reset", "gemini", "--json")),
            ("a sensitive project consents to Codex only", "coder",
             lambda: self.commit_settings({"HARNESS_SENSITIVE_PATHS": "private/**", "HARNESS_CODEX_DATA": "allow"}),
             lambda: self.commit_settings({"HARNESS_SENSITIVE_PATHS": "private/**", "HARNESS_GEMINI_DATA": "allow"})),
        )
        for case, role, disable, enable in rows:
            with self.subTest(case):
                disable()
                try:
                    extra = ("--scratch", str(scratch)) if role == "test-breaker" else ()
                    result = self.start(role, *extra)
                finally:
                    enable()
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                self.assertEqual([call["args"] for call in self.launches()], [], "agy received the project prompt")
                self.assertEqual(self.role_records(), [])
                self.assertEqual((self.head(), self.head(scratch)), before)
                self.assertEqual((self.changed(), self.changed(scratch)), (set(), set()))

        # Verified again, with Gemini's own data opt-in: the breaker edits only its scratch, and nothing is committed.
        edits = {"widget.py": SOURCE, "lib/helpers.py": "VALUE = 3\n"}
        self.agy_state(edits=edits, reply="Cheat\n")
        record = self.wait(self.started(self.start("test-breaker", "--scratch", str(scratch))))
        self.assert_writer_call(self.received(), "test-breaker", scratch)
        self.assertEqual((record["driver"], record["outcome"], record["observed_model"]),
                         ("gemini", "ok", WRITER_MODEL), record)
        self.assertIsNone(record.get("commit"), record)
        self.assertEqual((self.head(), self.head(scratch)), before)
        self.assertEqual(self.changed(), set())
        self.assertEqual(self.changed(scratch), set(edits))
        self.assert_no_other_provider()
