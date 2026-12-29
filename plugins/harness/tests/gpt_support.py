"""Fixtures shared by the harness-gpt council modules (#663, #664, #665): test_gpt_council.py,
test_gpt_council_rounds.py and test_gpt_followup.py. Not collected.

The native CLIs are the role tests' synthetic ones (test_work_roles_claude's CLAUDE, test_work_roles_bundles' CODEX,
test_work_roles_gemini's AGY and host CHECKER), each behind WRAPPER. The wrapper records the member's model call (a
Claude print session, a Codex tool-free app-server session or checkout exec, an agy print), can hold the model calls at
a barrier that only concurrent starts pass, can hang with a descendant holding a lease (one that ignores hangup and
termination when stubborn), and can report a signed-out Claude. A copied plugin bin (harness-gpt, harness-work and the
synthetic harness-gemini) stands in for the installed one, and a fake cmux records each call's argv as one JSON line in
cmux.calls and exits with the code in cmux.exit (0 without one). The harness state records verify the tool-free launch
of the Codex CLI (#699), as a passed live capture would, and the Claude CLI (#856), as a passed verify-claude would.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

from gitrepo_support import run_in_process
from test_work_roles_bundles import (CODEX, sessions_of, requests, sign_in, toolfree_delivery, toolfree_record,
                                     write_toolfree_record)
from test_work_roles_claude import ACCOUNT, CALLER_USER, CLAUDE, STOCK_AGENTS, STOCK_PLUGINS, VERSION
from test_work_roles_gemini import AGY, CHECKER, MODELS, PLANNING_MODEL, READER_CHECKS
from work_roles_support import PLUGIN
from work_support import CopiedProject, WorkTest, executable, write

MEMBERS = ("claude", "codex", "gemini")
MODEL_OF = {"claude": "fable", "codex": "gpt-6.3-astra", "gemini": PLANNING_MODEL}
REPORT_KEYS = ("run", "head", "input_digests", "participants", "skipped", "advice", "timing", "usage")
DIGESTS = ("brief_sha256", "manifest_sha256", "evidence_sha256")
SESSION = "550e8400-e29b-41d4-a716-446655440663"

QUESTION = "Council question: how should the synthetic ledger keep its export schema compatible?"
BRIEF = QUESTION + "\n"
EVIDENCE = "Board capture: the owner approved keeping the ledger export schema stable."
FILLER = "line_{:04d} = 'alpha filler for the council fixture'\n"
MARKS = {"a_small.py": "small_marker = 'ledger source every council member reads'",
         "b_medium.py": "medium_marker = 'ledger source kept under the codex limit'",
         "c_large.py": "large_marker = 'ledger source over every reduced limit'"}
# About 1 KB, 8 KB and 40 KB (the whole three-file bundle is about 50 KB, its manifest under 2 KB): under the limits
# below, gemini's keeps only the first file, codex's the first two, claude's all three.
SOURCES = {name: MARKS[name] + "\n" + "".join(FILLER.format(i) for i in range(lines))
           for name, lines in (("a_small.py", 18), ("b_medium.py", 155), ("c_large.py", 780))}
LIMITS = {"claude": 1000000, "codex": 20000, "gemini": 6000}

CLAUDE_ADVICE = "Fable advice marker: extend the one ledger exporter and its schema test."
# A member's answer shaped like a competing plan stays that member's advice text.
CODEX_PLAN = json.dumps({"epic": {"title": "Codex plan marker"}, "tasks": [{"title": "Rewrite the exporter"}]})
GEMINI_ADVICE = "Gemini advice marker: list the export consumers before changing the schema."
REPLY_OF = {"claude": CLAUDE_ADVICE, "codex": CODEX_PLAN, "gemini": GEMINI_ADVICE}
PEER_MARKERS = ("Fable advice marker", "Codex plan marker", "Gemini advice marker")

# In front of each native fake: NAME, REAL, CONTROL and MARKERS are prepended. A model call is recorded in
# MARKERS/model.calls (member, pid, args and working folder) before the fake sees it; with a barrier it waits (at
# most 15 s) until every expected member's model call has started and records whether they all met; with hang it
# leaves a descendant holding MARKERS/lease-NAME and never answers. A stubborn descendant ignores SIGHUP, SIGTERM and SIGINT, so only a kill of
# its process group (or its own 30 s alarm) ends it.
WRAPPER = r'''
import json, os, signal, subprocess, sys, time
from pathlib import Path

args = sys.argv[1:]
control = json.loads(Path(CONTROL).read_text())
markers = Path(MARKERS)
if NAME in control["logged_out"] and NAME == "claude" and args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": False}))
    sys.exit(1)
flags = {arg.lstrip("-").partition("=")[0] for arg in args if arg.startswith("-")}
model_call = {"claude": bool(flags & {"p", "print"}),
              "codex": ("exec" in args and "app-server" not in args) or {"app-server", "--strict-config"} <= set(args),
              "gemini": bool(flags & {"p", "print", "prompt"})}[NAME]
if model_call:
    with open(markers / "model.calls", "a") as out:
        print(json.dumps({"member": NAME, "pid": os.getpid(), "args": args, "cwd": os.getcwd()}), file=out)
    (markers / f"arrived-{NAME}").touch()
    expected = control["barrier"]
    deadline = time.monotonic() + 15
    met = lambda: all((markers / f"arrived-{member}").exists() for member in expected)
    while not met() and time.monotonic() < deadline:
        time.sleep(0.02)
    (markers / f"together-{NAME}").write_text(json.dumps(met()))
    if control["hang"]:
        r, w = os.pipe()
        subprocess.Popen([sys.executable, "-c",
            "import fcntl, os, signal, sys\n"
            "if sys.argv[3] == '1':\n"
            "    for s in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT): signal.signal(s, signal.SIG_IGN)\n"
            "signal.alarm(30); f = open(sys.argv[1], 'w'); "
            "fcntl.flock(f, fcntl.LOCK_EX); os.write(int(sys.argv[2]), b'1'); signal.pause()",
            str(markers / f"lease-{NAME}"), str(w), "1" if control.get("stubborn") else "0"], pass_fds=(w,))
        os.close(w)
        assert os.read(r, 1) == b"1"
        (markers / f"ready-{NAME}").touch()
        signal.alarm(30)
        signal.pause()
        sys.exit(1)
os.execv(sys.executable, [sys.executable, "-IS", REAL, *args])
'''

CMUX = r'''
import json, sys
from pathlib import Path

with open(CALLS, "a") as out:
    print(json.dumps(sys.argv[1:]), file=out)
code = Path(EXIT)
sys.exit(int(code.read_text()) if code.exists() else 0)
'''


def digest(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode("utf-8")).hexdigest()


def option(argv, flag):
    for index, arg in enumerate(argv):
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
        if arg == flag and index + 1 < len(argv):
            return argv[index + 1]
    return None


def leaves(value):
    """Every number inside a usage indicator, whatever its nesting."""
    if isinstance(value, dict):
        return [leaf for item in value.values() for leaf in leaves(item)]
    if isinstance(value, list):
        return [leaf for item in value for leaf in leaves(item)]
    return [value] if isinstance(value, (int, float)) and not isinstance(value, bool) else []


class CouncilFixture(CopiedProject, WorkTest):
    """A committed three-file ledger project, the synthetic members behind WRAPPER, a fresh verified Gemini planning
    tuple, a private TMPDIR (tool_tmp) and a cmux workspace and surface in the environment."""

    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp)
        installed = self.root / "installed"
        (installed / "bin").mkdir(parents=True)
        for folder in ("agents", "codex"):
            shutil.copytree(PLUGIN / folder, installed / folder)
        (installed / "lib").symlink_to(PLUGIN / "lib")
        for name in ("harness-gpt", "harness-work"):
            shutil.copy2(PLUGIN / "bin" / name, installed / "bin" / name)
        self.gpt, self.tool = installed / "bin/harness-gpt", installed / "bin/harness-work"
        self.observations = self.root / "observations"
        executable(str(installed / "bin/harness-gemini"),
                   f"#!{sys.executable} -IS\nOBSERVATIONS = {str(self.observations)!r}\n" + CHECKER)

        self.markers = self.root / "markers"
        self.markers.mkdir()
        self.control()
        version = write(str(self.root / "agy.version"), "1.5.25\n")
        natives = {"claude": CLAUDE, "codex": CODEX,
                   "gemini": f"STATE = {str(self.root / 'agy-state.json')!r}\n"
                             f"CALLS = {str(self.root / 'agy.calls')!r}\nVERSION = {version!r}\n" + AGY}
        self.cli = {}
        for member, script in natives.items():
            real = executable(str(self.root / f"{member}-native"), f"#!{sys.executable} -IS\n" + script)
            constants = (f"NAME = {member!r}\nREAL = {real!r}\nCONTROL = {str(self.root / 'control.json')!r}\n"
                         f"MARKERS = {str(self.markers)!r}\n")
            self.cli[member] = Path(executable(str(self.root / f"{member}-cli"),
                                               f"#!{sys.executable} -IS\n" + constants + WRAPPER))
        self.providers()
        sign_in(self.home)
        write_toolfree_record(self.home, toolfree_record(self.cli["codex"]))
        self.verify_claude()

        # The host check's saved observation of the planning tuple, fresh at the harness clock.
        self.now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        write(str(self.observations / "boundary"), "synthetic read-only stage boundary\n")
        write(str(self.observations / "planning-selection.json"), json.dumps({"model": PLANNING_MODEL, "mode": "plan"}))
        write(str(self.observations / "planning-settings.json"), '{"hooks": [], "mcpServers": {}}\n')
        self.verify_planning()

        for name, text in SOURCES.items():
            write(os.path.join(self.repo, name), text)
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-qm", "Ledger sources")

        self.tool_tmp = self.root / "tool-tmp"
        self.tool_tmp.mkdir()
        cmux = executable(str(self.root / "cmux-bin" / "cmux"),
                          f"#!{sys.executable} -IS\nCALLS = {str(self.root / 'cmux.calls')!r}\n"
                          f"EXIT = {str(self.root / 'cmux.exit')!r}\n" + CMUX)
        self.environment = self.env(
            HARNESS_CLAUDE=str(self.cli["claude"]), HARNESS_CODEX=str(self.cli["codex"]),
            HARNESS_AGY=str(self.cli["gemini"]), HARNESS_NOW=self.now, TZ="UTC", TMPDIR=str(self.tool_tmp),
            GIT_CONFIG_GLOBAL=os.devnull, CMUX_WORKSPACE_ID="workspace:fixture", CMUX_SURFACE_ID="surface:fixture",
            USER=CALLER_USER,       # the Claude CLI finds its keychain login by the caller's USER (#733)
            PATH=os.pathsep.join([os.path.dirname(cmux), self.env()["PATH"]]))
        self.addCleanup(self.stop_leftovers)

    # ----------------------------------------------------------- fixtures
    def control(self, *, barrier=(), hang=False, logged_out=(), stubborn=False):
        write(str(self.root / "control.json"), json.dumps(
            {"barrier": list(barrier), "hang": hang, "logged_out": list(logged_out), "stubborn": stubborn}))

    def providers(self, *, models=MODELS, replies=None):
        """The native fakes' state; `replies` (member -> text) replaces REPLY_OF's answers."""
        reply = dict(REPLY_OF, **(replies or {}))
        write(str(self.root / "native.json"), json.dumps(dict(
            mode="ok", unsafe=None, reply=reply["claude"], model=None, effort=None, session_id=SESSION, stock=False,
            version=VERSION, account=ACCOUNT, reinit={},    # the verified 2.1.339 login and init (#733)
            stock_agents=STOCK_AGENTS, stock_plugins=STOCK_PLUGINS, payload=[QUESTION, EVIDENCE, *MARKS.values()])))
        write(str(self.root / "provider.json"), json.dumps(
            {"mode": "ok", "reply": reply["codex"], "observed_model": None, "profile_override": None, "version": None,
             "bundled": None, "config_override": None}))
        write(str(self.root / "agy-state.json"), json.dumps(
            dict(models=models, auth="ok", behavior="ok", reply=reply["gemini"], emit_label=None)))

    def verify_claude(self):
        """The recorded pass of verify-claude for the Claude CLI as it now stands (#856): a member's start then opens
        its one print session and no check before it. A test that rewrites the CLI calls this again."""
        write(os.path.join(self.home, ".claude", "harness", "claude", f"{VERSION}.json"), json.dumps(
            {"version": VERSION, "executable_sha256": digest(self.cli["claude"].resolve().read_bytes())}))

    def verify_planning(self):
        """The host check's fresh, passing observation of the planning tuple as the files and agy now stand: the
        selection's model and mode, the settings' and boundary's digests and the resolved agy's digest."""
        selection = json.loads((self.observations / "planning-selection.json").read_text())
        agy = self.cli["gemini"].resolve()
        current = dict(executable=str(agy), executable_sha256=digest(agy.read_bytes()), version="1.5.25",
                       config_sha256=digest((self.observations / "planning-settings.json").read_bytes()),
                       boundary_sha256=digest((self.observations / "boundary").read_bytes()), **selection)
        write(str(self.observations / "planning-proof.json"), json.dumps(
            {"verified_at": self.now, "tuple": current, "checks": {name: {"ok": True} for name in READER_CHECKS}}))
        return current

    def fresh_calls(self):
        shutil.rmtree(self.markers)
        self.markers.mkdir()
        for name in ("native.calls", "calls", "agy.calls"):
            (self.root / name).unlink(missing_ok=True)

    def discover(self, *paths, brief=BRIEF):
        """An approved discovery bundle of `paths` and the board capture at HEAD, as the caller would make it."""
        head = self.git(self.repo, "rev-parse", "HEAD")
        capture = {"kind": "board", "source": "https://github.com/example/council-fixture/issues/663",
                   "captured_at": "2026-12-01T09:15:00+00:00", "text": EVIDENCE}
        catalog = write(str(self.root / "sources.json"), json.dumps({"paths": list(paths), "evidence": [capture]}))
        p = subprocess.run([sys.executable, str(self.gpt), "discover", "--repo", self.repo, "--head", head,
                            "--brief-stdin", "--sources-file", catalog, "--json"], cwd=self.repo, input=brief,
                           env=self.environment, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.head, self.bundle = head, Path(json.loads(p.stdout)["bundle"])
        self.caller_files = self.files_of(self.bundle)

    # ----------------------------------------------------------- the tools
    def council(self, members, *, env=None):
        p = subprocess.run([sys.executable, str(self.gpt), "council", "--bundle", str(self.bundle),
                            "--members", members, "--json"], cwd=self.repo, env=env or self.environment,
                           capture_output=True, text=True, timeout=240)
        self.assertNotIn("Traceback", p.stderr)
        return p

    def report(self, p):
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        report = json.loads(p.stdout)
        for key in REPORT_KEYS:
            self.assertIn(key, report)
        self.assertTrue(isinstance(report["run"], str) and report["run"].strip(), report["run"])
        self.assertEqual(report["head"], self.head)
        return report

    def in_process(self, script, *args, env=None):
        with patch.object(tempfile, "tempdir", str(self.tool_tmp)):
            p = run_in_process(script, args, cwd=self.repo, env=dict(env or self.environment))
        self.assertNotIn("Traceback", p.stderr)
        return p

    def tool_json(self, *args, env=None):
        p = self.in_process(self.tool, *args, env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def readiness(self, member, *, env=None):
        return self.tool_json("provider-status", member, "--purpose", "planning", "--json", env=env)

    def hold(self, member):
        self.tool_json("budget", "exhaust", member, "--hours", "3", "--reason", f"synthetic {member} hold", "--json")

    def stop_leftovers(self):
        for record in self.role_records().values():
            if record.get("outcome") is None:
                subprocess.run([sys.executable, str(self.tool), "role", "stop", record["id"]], cwd=self.repo,
                               env=self.environment, capture_output=True, timeout=60)

    @staticmethod
    def end(process):
        if process.poll() is None:
            process.kill()
        process.communicate()

    # ----------------------------------------------------------- what happened
    @staticmethod
    def rows(path):
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def model_calls(self):
        return self.rows(self.markers / "model.calls")

    def cmux_calls(self):
        """The argv of each cmux call, oldest first."""
        return self.rows(self.root / "cmux.calls")

    def role_records(self):
        folder = Path(self.home, ".claude", "harness", "repos", self.key, "roles")
        if not folder.is_dir():
            return {}
        return {path.stem: json.loads(path.read_text()) for path in folder.glob("*.json")}

    @staticmethod
    def files_of(folder):
        return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}

    def delivered(self, member, marker=QUESTION):
        """(prompt, {path: text}) of the member's one model call: the files agy found in its working folder, or the
        quoted bundle files Claude received inline and Codex in its one tool-free turn (#699; its prompt is the
        thread's baseInstructions and the turn's text). `marker` tells Claude's council prompt from its other
        sessions."""
        if member == "claude":
            calls = [c for c in self.rows(self.root / "native.calls") if c.get("query") and marker in c["stdin"]]
            self.assertEqual(len(calls), 1, "Claude did not receive the council prompt exactly once")
            prompt, files = calls[0]["stdin"], {}
            for line in prompt.splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and set(row) == {"path", "text"}:
                    files[row["path"]] = row["text"]
            return prompt, files
        if member == "codex":
            sessions = [s for s in sessions_of(self.root / "calls") if requests(s, "turn/start")]
            self.assertEqual(len(sessions), 1, "Codex did not receive the council prompt in exactly one tool-free turn")
            base, text, files = toolfree_delivery(sessions[0])
            return base + "\n\n" + text, files
        calls = [c for c in self.rows(self.root / "agy.calls") if c.get("prompt") is not None]
        self.assertEqual(len(calls), 1, "agy did not receive the council prompt exactly once")
        return calls[0]["prompt"], {(k[2:] if k.startswith("./") else k): v for k, v in calls[0]["files"].items()}

    @staticmethod
    def evidence_of(files):
        """sha256 of each bundle file a member received: manifest.json, evidence.json and source/."""
        return {name: digest(text) for name, text in files.items()
                if name in ("manifest.json", "evidence.json") or name.startswith("source/")}

    def lease_held(self, member):
        with open(self.markers / f"lease-{member}") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False

    def assert_released(self):
        """Only the caller's own bundle remains, unchanged: no reduced bundle or private member copy is left."""
        self.assertEqual(sorted(path.name for path in self.tool_tmp.iterdir()), [self.bundle.parent.name])
        self.assertEqual(sorted(path.name for path in self.bundle.parent.iterdir()),
                         sorted([self.bundle.name, self.bundle.name + ".owner"]), "council material remains")
        self.assertEqual(self.files_of(self.bundle), self.caller_files, "the caller's bundle changed")
