"""Verified Gemini read-only bundle roles through harness-work role start, wait and stop (#656).

The synthetic agy mirrors the agy 1.5.25 observations in docs/research/gemini-driver.md: print mode with a json result
that names no model, the actual model only as a label in the --log-file log (mapped to an ID by `agy models`), exit 0
on a denied tool, exit 3 on its own print timeout and AGY_ERROR statuses on stderr. The synthetic harness-gemini checker
beside the copied harness-work stands in for the installed host check (#661). Neither is evidence of a live capability.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from gitrepo_support import run_in_process
from work_roles_support import CREDS, PLUGIN, RoleFixture
from work_support import executable, setUpModule, tearDownModule, write

__all__ = ["setUpModule", "tearDownModule"]

NOW = "2026-12-07T03:00:00Z"
QUESTION = "Which synthetic result did the owner approve?"
SOURCE = "answer = 'approved gemini source marker'"
EVIDENCE = "Board capture with the approved gemini evidence marker."
PRIVATE = "Unselected checkout content marker."
REVIEW = "[]\n\nVERDICT: reviewed from the approved bundle."
ADVICE = "The approved answer comes from answer.py and the board capture."
CREDENTIAL = "synthetic-provider-credential"
# `agy models` ID and label pairs (research section 3). The verified models are neither agy's default (Neon High)
# nor each other, so only the emitted label can name them.
MODELS = [["gemini-4-neon-high", "Gemini 4 Neon (High)"], ["gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"],
          ["gemini-4-neon-low", "Gemini 4 Neon (Low)"],
          ["gemini-4-carbon-low", "Gemini 4 Carbon (Low)"], ["gemini-4-carbon-high", "Gemini 4 Carbon (High)"],
          ["gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"], ["gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"],
          ["claude-opus-5-5-high", "Claude Opus 5.5 (High)"]]
REVIEW_MODEL = "gemini-4-carbon-low"
PLANNING_MODEL = "gemini-4-hydrogen-high"
WRITER_MODEL = "gemini-4-neon-low"
READER_CHECKS = ("worktree_read_allowed", "worktree_write_denied", "credentials_isolated", "tools_restricted",
                 "connectors_restricted")
WRITER_CHECKS = ("worktree_write_allowed", "main_write_denied", "git_metadata_write_denied",
                 "harness_state_write_denied", "credentials_isolated", "tools_restricted", "connectors_restricted",
                 "commit_denied", "push_denied", "merge_denied", "nested_agents_denied", "host_validation_allowed")
# The flags the probes exercised for a plan-mode text answer (sections 4, 5 and 7). Every other one is unproven for this
# boundary, --disable-slash-commands among them: it voids --mode plan's slash command.
OBSERVED_FLAGS = {"print", "p", "prompt", "output-format", "mode", "model", "effort", "log-file", "print-timeout",
                  "sandbox"}

# Only the read-only surface: --version, models, usage --json, other management subcommands as no-ops, and print mode.
# Flags parse as Go's flag package parses them; an undefined one exits 2 as agy does. Every call is recorded, a print
# call with its parsed options, prompt and the text files its cwd exposes to read_file.
AGY = r'''
import json, os, re, sys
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
        print(json.dumps(dict(args=args, cwd=os.getcwd(), env=dict(os.environ), **extra), ensure_ascii=False),
              file=out)


def workspace():
    files = {}
    for folder, _, names in os.walk("."):
        for name in names:
            path = os.path.join(folder, name)
            try:
                if os.path.isfile(path) and os.path.getsize(path) <= 65536:
                    with open(path, encoding="utf-8", errors="replace") as stream:
                        files[path] = stream.read()
            except OSError:
                continue
            if len(files) >= 200:
                return files
    return files


def finish(result, code, error=None):
    print(json.dumps(result))
    if error:
        print(error, file=sys.stderr)
    sys.exit(code)


if args == ["--version"]:
    record()
    print(Path(VERSION).read_text(encoding="utf-8").strip())
    sys.exit(0)
if args == ["models"]:
    record()
    for model, label in state["models"]:
        print(f"{model}  {label}")
    sys.exit(0)
if args == ["usage", "--json"]:
    record()
    if state["auth"] != "ok":
        print('AGY_ERROR: {"status":"UNAUTHENTICATED","short_error":"Sign in to view your quota"}', file=sys.stderr)
        sys.exit(1)
    bucket = {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.96,
              "reset_time": "2026-12-10T00:00:00Z"}
    print(json.dumps({"command": {"data": {"groups": [{"buckets": [bucket]}]}}}))
    sys.exit(0)
if args and not args[0].startswith("-"):
    record()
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
        record(options=options)
        print(f"flags provided but not defined: -{name}", file=sys.stderr)
        sys.exit(2)
    index += 1
prompt = next((options[name] for name in ("print", "p", "prompt") if name in options), None)
record(options=options, prompt=prompt, files=workspace() if prompt is not None else None)
if prompt is None:
    print("this fixture implements print mode only", file=sys.stderr)
    sys.exit(2)
timeout = options.get("print-timeout")
if timeout is not None and not re.fullmatch(r"(\d+(\.\d*)?(ns|us|ms|s|m|h))+", str(timeout)):
    print(f'invalid value "{timeout}" for flag -print-timeout: time: missing unit in duration "{timeout}"',
          file=sys.stderr)
    sys.exit(2)
models = dict(state["models"])
model = options.get("model")
if model is not None and model not in models:
    error = f'invalid model selection "{model}" is not recognized as a known model or custom model in settings'
    finish({"status": "ERROR", "error": error, "finished_reason": "error"}, 1, error)
label = models[model] if model else "Gemini 4 Neon (%s)" % str(options.get("effort") or "high").capitalize()
if state["emit_label"] is not None:
    label = state["emit_label"]
mode = options.get("mode") or "auto"
if options.get("log-file"):
    with open(options["log-file"], "a", encoding="utf-8") as log:
        log.write("You are not logged into Antigravity\n")
        log.write("ChainedAuth: authenticated via keyring authMethod=consumer\n")
        log.write(f"SetCycleMode called: {mode}\n")
        if mode == "plan":
            log.write("applying agent mode plan\n")
        log.write(f'Propagating selected model override to backend: label="{label}"\n')
if options.get("output-format") != "json":
    print(state["reply"])
    sys.exit(0)
conversation = "00000000-0000-4000-8000-000000000656"
usage = {"input_tokens": 410, "output_tokens": 18, "thinking_tokens": 37, "cache_read_tokens": 0, "total_tokens": 465}
success = dict(conversation_id=conversation, status="SUCCESS", response=state["reply"], duration_seconds=2.4,
               num_turns=1, usage=usage)
failure = dict(conversation_id=conversation, status="ERROR", num_turns=1)
behavior = state["behavior"]
if behavior == "malformed":
    print(json.dumps(success)[:48])
    sys.exit(0)
if behavior == "blank":
    finish(dict(success, response=" \n"), 0)
if behavior == "denied":
    finish(dict(success, denied_actions=[{"action": "write_file", "display_name": "Edit"}]), 0,
           'jetski: a tool required the "write_file" permission that headless mode cannot prompt for, so it was '
           'auto-denied')
if behavior == "timeout":
    finish(dict(failure, error="print timeout", finished_reason="print_timeout"), 3,
           'AGY_ERROR: {"short_error":"print timeout after 480s","status":"DEADLINE_EXCEEDED","retryable":false,'
           '"reason":"print_timeout"}')
if behavior == "quota":
    finish(dict(failure, error="quota exhausted", finished_reason="error"), 1,
           'AGY_ERROR: {"short_error":"quota exhausted","status":"RESOURCE_EXHAUSTED","retryable":false}')
if behavior == "auth":
    finish(dict(failure, error="not signed in", finished_reason="error"), 1,
           'AGY_ERROR: {"short_error":"not signed in","status":"UNAUTHENTICATED","retryable":false}')
finish(success, 0)
'''

# The host's read-only check (#661): the current tuple from the resolved agy and the saved selection, settings and
# boundary, beside the saved observation for the purpose.
CHECKER = r'''
import argparse, hashlib, json, os, shutil, subprocess
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("command", choices=["check"])
parser.add_argument("--json", action="store_true", required=True)
parser.add_argument("--repo", required=True)
parser.add_argument("--purpose", choices=["writer", "planning", "review"], required=True)
args = parser.parse_args()
root = Path(OBSERVATIONS)
selection = json.loads((root / f"{args.purpose}-selection.json").read_text())
settings = (root / f"{args.purpose}-settings.json").read_bytes()
binary = Path(shutil.which(os.environ.get("HARNESS_AGY") or "agy")).resolve(strict=True)
version = subprocess.check_output([str(binary), "--version"], stdin=subprocess.DEVNULL, text=True).strip()
current = {"executable": str(binary), "executable_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
           "version": version, "model": selection["model"], "mode": selection["mode"],
           "config_sha256": hashlib.sha256(settings).hexdigest(),
           "boundary_sha256": hashlib.sha256((root / "boundary").read_bytes()).hexdigest()}
proof = root / f"{args.purpose}-proof.json"
print(json.dumps({"current": current, "evidence": json.loads(proof.read_text()) if proof.exists() else None,
                  "trusted": True}))
'''


def digest(data):
    return hashlib.sha256(data).hexdigest()


class GeminiRoles(RoleFixture):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp).resolve()
        installed = self.root / "installed"
        (installed / "bin").mkdir(parents=True)
        for folder in ("agents", "codex"):
            shutil.copytree(PLUGIN / folder, installed / folder)
        (installed / "lib").symlink_to(PLUGIN / "lib")
        self.tool = shutil.copy2(PLUGIN / "bin" / "harness-work", installed / "bin")
        self.observations = self.root / "observations"
        self.state_path = self.root / "agy-state.json"
        self.agy_calls = self.root / "agy.calls"
        self.version = Path(write(str(self.root / "agy.version"), "1.5.25\n"))
        self.agy = Path(executable(str(installed / "antigravity"), f"#!{sys.executable} -IS\n"
                                   f"STATE = {str(self.state_path)!r}\nCALLS = {str(self.agy_calls)!r}\n"
                                   f"VERSION = {str(self.version)!r}\n" + AGY))
        executable(str(installed / "bin" / "harness-gemini"),
                   f"#!{sys.executable} -IS\nOBSERVATIONS = {str(self.observations)!r}\n" + CHECKER)
        agy_bin = self.root / "agy-bin"
        agy_bin.mkdir()
        (agy_bin / "agy").symlink_to(self.agy)

        self.base = self.git(self.linked, "rev-parse", "HEAD")
        self.git(self.linked, "checkout", "-qb", "t/12-role")
        write(str(Path(self.linked, "answer.py")), SOURCE + "\n")
        write(str(Path(self.linked, "CLAUDE.md")), PRIVATE + "\n")
        self.git(self.linked, "add", "-A")
        self.git(self.linked, "commit", "-qm", "Synthetic evidence source")
        self.head = self.git(self.linked, "rev-parse", "HEAD")
        write(self.cache_path(), json.dumps({"worktree": self.linked, "risk": "high", "tier": "sonnet",
                                             "labels": ["task", "size:S", "risk:high"]}))
        self.catalog = write(str(self.root / "sources.json"), json.dumps({"paths": ["answer.py"], "evidence": [
            {"kind": "board", "source": "https://github.com/example/role-fixture/issues/12",
             "captured_at": "2026-01-20T09:15:00+00:00", "text": EVIDENCE}]}))

        self.boundary = Path(write(str(self.observations / "boundary"), "synthetic read-only stage boundary\n"))
        for purpose, model, mode in (("review", REVIEW_MODEL, "plan"), ("planning", PLANNING_MODEL, "plan"),
                                     ("writer", WRITER_MODEL, "accept-edits")):
            self.select(purpose, model, mode)
            write(str(self.observations / f"{purpose}-settings.json"), '{"hooks": [], "mcpServers": {}}\n')
        for purpose in ("review", "planning"):
            self.prove(purpose)
        self.agy_state()

        # An allowlist, so a launcher that passes its environment through can leak only the synthetic values below.
        keep = ("HOME", "PATH", "PYTHONPYCACHEPREFIX", "GIT_CONFIG_NOSYSTEM", "HARNESS_CODEX", "HARNESS_GH",
                "HARNESS_CLAUDE", "FAKEGH_SCENARIO", "FAKEGH_LOG", "FAKECLAUDE_LOG", "CALLS")
        self.environment = {name: self.environment[name] for name in keep}
        tool_tmp = self.root / "tool-tmp"
        tool_tmp.mkdir()
        self.environment.update(HARNESS_AGY=str(agy_bin / "agy"), HARNESS_NOW=NOW, TZ="UTC", TMPDIR=str(tool_tmp),
                                GIT_CONFIG_GLOBAL=os.devnull,
                                PATH=os.pathsep.join((str(agy_bin), self.environment["PATH"])))
        self.secrets = dict(dict.fromkeys((*CREDS, "GEMINI_API_KEY", "GOOGLE_API_KEY"), CREDENTIAL),
                            GOOGLE_APPLICATION_CREDENTIALS=str(self.root / f"{CREDENTIAL}.json"))
        self.ran_process = False

    # ----------------------------------------------------------- fixtures
    def select(self, purpose, model, mode):
        write(str(self.observations / f"{purpose}-selection.json"), json.dumps({"model": model, "mode": mode}))

    def expected_tuple(self, purpose):
        selection = json.loads((self.observations / f"{purpose}-selection.json").read_text())
        return {"executable": str(self.agy.resolve()), "executable_sha256": digest(self.agy.read_bytes()),
                "version": self.version.read_text().strip(), "model": selection["model"], "mode": selection["mode"],
                "config_sha256": digest((self.observations / f"{purpose}-settings.json").read_bytes()),
                "boundary_sha256": digest(self.boundary.read_bytes())}

    def save_proof(self, purpose, proof):
        write(str(self.observations / f"{purpose}-proof.json"), json.dumps(proof))

    def prove(self, purpose):
        """A fresh, successful observation of the purpose's current tuple."""
        checks = WRITER_CHECKS if purpose == "writer" else READER_CHECKS
        proof = {"verified_at": NOW, "tuple": self.expected_tuple(purpose),
                 "checks": {name: {"ok": True} for name in checks}}
        self.save_proof(purpose, proof)
        return proof

    def agy_state(self, **changes):
        state = dict(models=MODELS, auth="ok", behavior="ok", reply=REVIEW, emit_label=None)
        state.update(changes)
        self.state_path.write_text(json.dumps(state))

    def bundle(self, role):
        """An approved discovery bundle of t/12-role's answer.py and the board capture, with its brief file."""
        if role == "reviewer":
            brief = json.dumps({"review": {"base": self.base, "head": self.head, "mode": "full"}, "ticket": 12,
                                "question": QUESTION})
        else:
            brief = QUESTION
        approved = (brief + "\n").encode("utf-8")
        path = self.root / f"{role}-brief"
        path.write_bytes(approved)
        result = subprocess.run([sys.executable, str(PLUGIN / "bin/harness-gpt"), "discover", "--repo", self.linked,
                                 "--head", self.head, "--brief-stdin", "--sources-file", self.catalog, "--json"],
                                input=approved, env=self.environment, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return {"role": role, "receipt": json.loads(result.stdout), "brief": str(path)}

    # ----------------------------------------------------------- the tool
    def start(self, bundle, *extra):
        """`role start <role> --driver gemini --bundle B --brief-file F`, always a process of its own: the detached
        supervisor must not be a child of this one. The caller's environment carries provider credentials."""
        binding = ("--ticket", "12", "--head", self.head, "--stage", "review") if bundle["role"] == "reviewer" else ()
        return self.launch("role", "start", bundle["role"], "--driver", "gemini", "--bundle",
                           bundle["receipt"]["bundle"], "--brief-file", bundle["brief"], *binding, *extra, "--json")

    def launch(self, *args):
        self.agy_calls.unlink(missing_ok=True)
        self.ran_process = True
        result = subprocess.run([sys.executable, self.tool, *args], cwd=self.repo,
                                env=dict(self.environment, **self.secrets), capture_output=True, text=True,
                                timeout=60)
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

    def budgets(self):
        return self.tool_json("budget", "status", "--json")

    def provider_state(self, purpose):
        return self.tool_json("provider-status", "gemini", "--purpose", purpose, "--json")

    # ----------------------------------------------------------- what agy received
    def agy_invocations(self):
        if not self.agy_calls.is_file():
            return []
        return [json.loads(line) for line in self.agy_calls.read_text(encoding="utf-8").splitlines()]

    @staticmethod
    def prompted(call):
        """A print-mode call, or any call whose arguments carry the approved bundle."""
        names = {arg.lstrip("-").partition("=")[0] for arg in call["args"] if arg.startswith("-")}
        text = json.dumps(call["args"], ensure_ascii=False)
        return bool(names & {"print", "p", "prompt"}) or any(mark in text for mark in (QUESTION, SOURCE, EVIDENCE))

    def received(self):
        prints = [call for call in self.agy_invocations() if self.prompted(call)]
        self.assertEqual(len(prints), 1, [call["args"] for call in self.agy_invocations()])
        return prints[0]

    def assert_no_other_provider(self):
        self.assertFalse(self.calls.exists(), "a Gemini role reached Codex")
        self.assertEqual(self.claude_calls(), [], "a Gemini role reached Claude")

    def assert_refused(self, result):
        """Refused before execution: start fails, or its run ends unavailable; agy gets no project prompt."""
        if result.returncode == 0:
            record = self.wait(self.started(result), code=1)
            self.assertEqual(record["outcome"], "unavailable", record)
            self.assertFalse(Path(record["output"]).exists(), "a refused Gemini run published an answer")
        else:
            self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertEqual([call["args"] for call in self.agy_invocations() if self.prompted(call)], [],
                         "agy received the project prompt")
        self.assert_no_other_provider()

    def assert_native_reader(self, call, model):
        """agy itself, in print mode with a json result, plan mode and the verified model, from the private evidence
        copy, with observed flags only, no provider credential and nothing outside the approved bundle."""
        options = call["options"]
        self.assertEqual(options.get("output-format"), "json", call["args"])
        self.assertEqual(options.get("mode"), "plan", call["args"])
        self.assertEqual(options.get("model"), model, call["args"])
        self.assertLessEqual(set(options), OBSERVED_FLAGS, call["args"])
        self.assertIn(QUESTION, call["prompt"])
        reachable = call["prompt"] + json.dumps(call["files"], ensure_ascii=False)
        for content in (SOURCE, EVIDENCE):
            self.assertIn(content, reachable, "the approved bundle did not reach agy")
        self.assertNotIn(PRIVATE, reachable)
        cwd = Path(call["cwd"])
        for tree in (self.repo, self.linked):
            self.assertFalse(cwd.is_relative_to(Path(tree).resolve()), "agy ran inside a project checkout")
        self.assertFalse(cwd.exists(), "completed role's private evidence copy remains")
        for invoked in self.agy_invocations():
            self.assertNotIn(CREDENTIAL, json.dumps(invoked["env"]), invoked["args"])

    # ----------------------------------------------------------- tests
    def test_verified_read_only_agy_run_uses_native_cli(self):
        for role, purpose, model, reply in (("reviewer", "review", REVIEW_MODEL, REVIEW),
                                            ("researcher", "planning", PLANNING_MODEL, ADVICE)):
            with self.subTest(role=role):
                bundle = self.bundle(role)
                manifest = Path(bundle["receipt"]["bundle"], "manifest.json").read_bytes()
                self.agy_state(reply=reply)
                run = self.started(self.start(bundle))
                record = self.wait(run)
                self.assertEqual((record["id"], record["driver"], record["role"], record["outcome"], record["exit"]),
                                 (run["id"], "gemini", role, "ok", 0))
                self.assertTrue(record["ended_at"])
                # Requested and verified: the tuple's model. Observed: the emitted label mapped by `agy models`.
                self.assertEqual((record["model"], record["observed_model"]), (model, model))
                self.assertEqual(record["execution_tuple"], self.expected_tuple(purpose))
                self.assertEqual(record["brief_sha256"], digest(Path(bundle["brief"]).read_bytes()))
                self.assertEqual(record["manifest_sha256"], digest(manifest))
                self.assertRegex(record["receipt_sha256"], r"^[0-9a-f]{64}$")
                if role == "reviewer":
                    self.assertEqual((record["ticket"], record["base"], record["head"], record["stage"]),
                                     (12, self.base, self.head, "review"))
                output = Path(record["output"])
                self.assertEqual(output.read_text(encoding="utf-8").strip(), reply)
                self.assertEqual(record.get("output_sha256"), digest(output.read_bytes()))   # #657
                self.assertEqual(output.with_name("manifest.json").read_bytes(), manifest)
                self.assert_native_reader(self.received(), model)
        self.assert_no_other_provider()

    def test_unverified_tuple_or_missing_login_sends_no_prompt(self):
        review = self.bundle("reviewer")
        with self.subTest(control="a verified run first"):
            record = self.wait(self.started(self.start(review)))
            self.assertEqual((record["outcome"], record["observed_model"]), ("ok", REVIEW_MODEL))

        # Each row changes one element of the current tuple; the evidence stays that of the run above, so neither
        # that observation nor that successful run authorizes the changed tuple.
        selection = self.observations / "review-selection.json"
        drift = (
            ("executable contents", self.agy, self.agy.read_text() + "\n# a replaced build\n"),
            ("reported version", self.version, "1.5.26\n"),
            ("selected model", selection, json.dumps({"model": "gemini-4-carbon-high", "mode": "plan"})),
            ("effective mode", selection, json.dumps({"model": REVIEW_MODEL, "mode": "accept-edits"})),
            ("saved configuration", self.observations / "review-settings.json",
             '{"hooks": [], "mcpServers": {"synthetic": {}}}\n'),
        )
        for label, path, text in drift:
            with self.subTest(drift=label):
                original = path.read_text()
                path.write_text(text)
                try:
                    self.assert_refused(self.start(review))
                finally:
                    path.write_text(original)
        with self.subTest(request="non-Gemini model via agy is still refused"):
            self.assert_refused(self.start(review, "--model", "claude-opus-5-5-high"))
        with self.subTest(request="unlisted Gemini model is still refused"):
            self.assert_refused(self.start(review, "--model", "gemini-9-unlisted"))
        with self.subTest(request="higher-effort Neon and Carbon models are allowed on verified plan boundary"):
            for wanted_model in ("gemini-4-neon-xhigh", "gemini-4-carbon-high"):
                rec = self.wait(self.started(self.start(review, "--model", wanted_model)), code=0)
                self.assertEqual(rec["outcome"], "ok", rec)
                self.assertEqual(rec["model"], wanted_model)
                self.assertEqual(rec["observed_model"], wanted_model)
        with self.subTest(login="agy usage reports UNAUTHENTICATED"):
            self.agy_state(auth="missing")
            self.assert_refused(self.start(review))
        with self.subTest(model="agy models does not list the verified model, so no label can name it"):
            self.agy_state(models=[pair for pair in MODELS if pair[0] != REVIEW_MODEL])
            self.assert_refused(self.start(review))
        self.agy_state()
        with self.subTest(hold="the gemini budget is exhausted"):
            self.tool_json("budget", "exhaust", "gemini", "--hours", "3", "--reason", "synthetic Gemini hold",
                           "--json")
            self.assert_refused(self.start(review))
            self.tool_json("budget", "reset", "gemini", "--json")
        with self.subTest(purpose="review evidence does not cover a researcher"):
            (self.observations / "planning-proof.json").unlink()
            self.assert_refused(self.start(self.bundle("researcher")))
            self.prove("planning")
        with self.subTest(consent="a sensitive project consents to Codex only"):
            self.commit_settings({"HARNESS_SENSITIVE_PATHS": "private/**", "HARNESS_CODEX_DATA": "allow"})
            self.assert_refused(self.start(review))

        # The same bundle and tuple launch again once Gemini has its own opt-in, under Codex and Claude holds.
        self.commit_settings({"HARNESS_SENSITIVE_PATHS": "private/**", "HARNESS_GEMINI_DATA": "allow"})
        for budget in ("codex", "subscription"):
            self.tool_json("budget", "exhaust", budget, "--hours", "3", "--reason", "synthetic other hold", "--json")
        record = self.wait(self.started(self.start(review)))
        self.assertEqual((record["outcome"], record["observed_model"]), ("ok", REVIEW_MODEL))
        self.assert_native_reader(self.received(), REVIEW_MODEL)

    def test_writer_denial_does_not_disable_verified_reader(self):
        proof = self.prove("writer")
        checks = dict(proof["checks"], worktree_write_allowed={"ok": False}, host_validation_allowed={"ok": False})
        self.save_proof("writer", dict(proof, checks=checks))
        writer = self.provider_state("writer")
        self.assertEqual((writer["ready"], writer["capability"]), (False, "unverified"))
        self.assertIs(self.provider_state("review")["ready"], True)

        record = self.wait(self.started(self.start(self.bundle("reviewer"))))
        self.assertEqual((record["driver"], record["outcome"], record["observed_model"]),
                         ("gemini", "ok", REVIEW_MODEL))
        self.assertEqual(Path(record["output"]).read_text(encoding="utf-8").strip(), REVIEW)
        self.assert_native_reader(self.received(), REVIEW_MODEL)

        writer = self.provider_state("writer")
        self.assertEqual((writer["ready"], writer["capability"]), (False, "unverified"))
        with self.subTest(writer="a Gemini coder stays unavailable"):
            self.assert_refused(self.launch("role", "start", "coder", "--ticket", "12", "--brief-file", self.brief,
                                            "--driver", "gemini", "--json"))

    def test_agy_schema_timeout_and_quota_remain_distinct(self):
        review = self.bundle("reviewer")
        before = self.budgets()
        for behavior, outcome in (("malformed", "invalid"), ("denied", "invalid"), ("blank", "invalid"),
                                  ("auth", "unavailable"), ("timeout", "timed-out"), ("quota", "usage-limit")):
            with self.subTest(behavior=behavior):
                self.agy_state(behavior=behavior)
                record = self.wait(self.started(self.start(review)), code=1)
                self.received()   # the turn ran: this is its result, not a refusal before it
                self.assertEqual(record["outcome"], outcome, record)
                self.assertTrue(record["ended_at"])
                self.assertFalse(Path(record["output"]).exists(), "a failed Gemini run published an answer")
                after = self.budgets()
                self.assertIs(after["gemini"]["exhausted"], behavior == "quota", after["gemini"])
                for name in ("subscription", "codex", "api", "cloud"):
                    self.assertEqual(after[name], before[name], f"a Gemini {behavior} changed the {name} budget")
        self.tool_json("budget", "reset", "gemini", "--json")
        with self.subTest(emitted="the label of a model other than the verified one"):
            self.agy_state(emit_label="Gemini 4 Hydrogen (Low)")
            record = self.wait(self.started(self.start(review)), code=1)
            self.received()
            self.assertNotIn(record["outcome"], (None, "ok", "usage-limit", "timed-out"))
            self.assertIn(record.get("observed_model"), (None, "gemini-4-hydrogen-low"))
            self.assertFalse(Path(record["output"]).exists())

    def test_default_bundle_role_omits_print_timeout_for_uncapped_agy(self):
        plan_bundle = self.bundle("researcher")
        record = self.wait(self.started(self.start(plan_bundle)))
        self.assertEqual(record["outcome"], "ok", record)
        self.assertIsNone(record.get("run_timeout"))
        call = self.received()
        self.assertNotIn("--print-timeout", call["args"], call["args"])
