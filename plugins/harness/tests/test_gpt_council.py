"""harness-gpt council (#663): one blind, concurrent planning round over one discovery bundle, from the explicitly
named, consented and available members: Claude Fable, Codex GPT-6 Astra and the verified Gemini planning model.

The native CLIs are the role tests' synthetic ones (test_work_roles_claude's CLAUDE, test_work_roles_bundles' CODEX,
test_work_roles_gemini's AGY and host CHECKER), each behind WRAPPER. The wrapper records the member's model call (a
Claude print session, a Codex exec, an agy print), can hold the model calls at a barrier that only concurrent starts
pass, can hang with a descendant holding a lease, and can report a signed-out Claude. A copied plugin bin
(harness-gpt, harness-work and the synthetic harness-gemini) stands in for the installed one.

The report this module pins (`harness-gpt council --bundle B --members M[,M...] --json`):
  run, head, input_digests {brief_sha256, manifest_sha256, evidence_sha256} of the one common bundle every member got,
  participants [{member, model, run}], skipped [{member, reason}], advice [{member, model, run, text}],
  omitted [{path, reason}] (what the input-limit reduction left out), timing {}, usage {member: indicators or null}.
HARNESS_COUNCIL_INPUT_LIMITS (JSON, member -> bytes of the common bundle) overrides the per-provider input limits.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from unittest.mock import patch

from gitrepo_support import run_in_process
from test_work_roles_bundles import CODEX
from test_work_roles_claude import CLAUDE, STOCK_AGENTS, STOCK_PLUGINS
from test_work_roles_gemini import AGY, CHECKER, MODELS, PLANNING_MODEL, READER_CHECKS
from work_roles_support import PLUGIN
from work_support import CopiedProject, WorkTest, executable, setUpModule, tearDownModule, wait_for, write

__all__ = ["setUpModule", "tearDownModule"]

MEMBERS = ("claude", "codex", "gemini")
MODEL_OF = {"claude": "fable", "codex": "gpt-6-astra", "gemini": PLANNING_MODEL}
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
# MARKERS/model.calls before the fake sees it; with a barrier it waits (at most 15 s) until every expected member's
# model call has started and records whether they all met; with hang it leaves a descendant holding
# MARKERS/lease-NAME and never answers.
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
              "codex": "exec" in args and "app-server" not in args,
              "gemini": bool(flags & {"p", "print", "prompt"})}[NAME]
if model_call:
    with open(markers / "model.calls", "a") as out:
        print(json.dumps({"member": NAME, "pid": os.getpid(), "args": args}), file=out)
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
            "import fcntl, os, signal, sys; signal.alarm(30); f = open(sys.argv[1], 'w'); "
            "fcntl.flock(f, fcntl.LOCK_EX); os.write(int(sys.argv[2]), b'1'); signal.pause()",
            str(markers / f"lease-{NAME}"), str(w)], pass_fds=(w,))
        os.close(w)
        assert os.read(r, 1) == b"1"
        (markers / f"ready-{NAME}").touch()
        signal.alarm(30)
        signal.pause()
        sys.exit(1)
os.execv(sys.executable, [sys.executable, "-IS", REAL, *args])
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


class Council(CopiedProject, WorkTest):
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

        # The host check's saved observation of the planning tuple, fresh at the harness clock.
        self.now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        boundary = write(str(self.observations / "boundary"), "synthetic read-only stage boundary\n")
        selection = {"model": PLANNING_MODEL, "mode": "plan"}
        write(str(self.observations / "planning-selection.json"), json.dumps(selection))
        settings = write(str(self.observations / "planning-settings.json"), '{"hooks": [], "mcpServers": {}}\n')
        agy = self.cli["gemini"].resolve()
        current = dict(executable=str(agy), executable_sha256=digest(agy.read_bytes()), version="1.5.25",
                       config_sha256=digest(Path(settings).read_bytes()),
                       boundary_sha256=digest(Path(boundary).read_bytes()), **selection)
        write(str(self.observations / "planning-proof.json"), json.dumps(
            {"verified_at": self.now, "tuple": current, "checks": {name: {"ok": True} for name in READER_CHECKS}}))

        for name, text in SOURCES.items():
            write(os.path.join(self.repo, name), text)
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-qm", "Ledger sources")

        self.tool_tmp = self.root / "tool-tmp"
        self.tool_tmp.mkdir()
        cmux = executable(str(self.root / "cmux-bin" / "cmux"),
                          f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {shlex.quote(str(self.root / 'cmux.calls'))}\n")
        self.environment = self.env(
            HARNESS_CLAUDE=str(self.cli["claude"]), HARNESS_CODEX=str(self.cli["codex"]),
            HARNESS_AGY=str(self.cli["gemini"]), HARNESS_NOW=self.now, TZ="UTC", TMPDIR=str(self.tool_tmp),
            GIT_CONFIG_GLOBAL=os.devnull, CMUX_WORKSPACE_ID="workspace:fixture", CMUX_SURFACE_ID="surface:fixture",
            PATH=os.pathsep.join([os.path.dirname(cmux), self.env()["PATH"]]))
        self.addCleanup(self.stop_leftovers)

    # ----------------------------------------------------------- fixtures
    def control(self, *, barrier=(), hang=False, logged_out=()):
        write(str(self.root / "control.json"),
              json.dumps({"barrier": list(barrier), "hang": hang, "logged_out": list(logged_out)}))

    def providers(self, *, models=MODELS):
        write(str(self.root / "native.json"), json.dumps(dict(
            mode="ok", unsafe=None, reply=CLAUDE_ADVICE, model=None, effort=None, session_id=SESSION, stock=False,
            stock_agents=STOCK_AGENTS, stock_plugins=STOCK_PLUGINS, payload=[QUESTION, EVIDENCE, *MARKS.values()])))
        write(str(self.root / "provider.json"), json.dumps(
            {"mode": "ok", "reply": CODEX_PLAN, "observed_model": None, "profile_override": None}))
        write(str(self.root / "agy-state.json"), json.dumps(
            dict(models=models, auth="ok", behavior="ok", reply=GEMINI_ADVICE, emit_label=None)))

    def fresh_calls(self):
        shutil.rmtree(self.markers)
        self.markers.mkdir()
        for name in ("native.calls", "calls", "agy.calls"):
            (self.root / name).unlink(missing_ok=True)

    def discover(self, *paths):
        """An approved discovery bundle of `paths` and the board capture at HEAD, as the caller would make it."""
        head = self.git(self.repo, "rev-parse", "HEAD")
        capture = {"kind": "board", "source": "https://github.com/example/council-fixture/issues/663",
                   "captured_at": "2026-12-01T09:15:00+00:00", "text": EVIDENCE}
        catalog = write(str(self.root / "sources.json"), json.dumps({"paths": list(paths), "evidence": [capture]}))
        p = subprocess.run([sys.executable, str(self.gpt), "discover", "--repo", self.repo, "--head", head,
                            "--brief-stdin", "--sources-file", catalog, "--json"], cwd=self.repo, input=BRIEF,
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

    def tool_json(self, *args):
        p = self.in_process(self.tool, *args)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def readiness(self, member):
        return self.tool_json("provider-status", member, "--purpose", "planning", "--json")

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

    def role_records(self):
        folder = Path(self.home, ".claude", "harness", "repos", self.key, "roles")
        if not folder.is_dir():
            return {}
        return {path.stem: json.loads(path.read_text()) for path in folder.glob("*.json")}

    @staticmethod
    def files_of(folder):
        return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}

    def delivered(self, member):
        """(prompt, {path: text}) of the member's one model call: the files Codex and agy found in their working
        folder, or the quoted bundle files Claude received inline."""
        if member == "claude":
            calls = [c for c in self.rows(self.root / "native.calls") if c.get("query") and QUESTION in c["stdin"]]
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
            calls = [c for c in self.rows(self.root / "calls") if isinstance(c, dict) and "exec" in c["args"]]
            self.assertEqual(len(calls), 1, "Codex did not receive the council prompt exactly once")
            return calls[0]["prompt"], calls[0]["files"]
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

    # ----------------------------------------------------------- tests
    def test_blind_members_receive_identical_bounded_evidence(self):
        self.discover("a_small.py")
        self.control(barrier=MEMBERS)
        report = self.report(self.council("claude,codex,gemini"))
        self.assertEqual(report["skipped"], [])
        participants = {row["member"]: row for row in report["participants"]}
        self.assertEqual(sorted(participants), sorted(MEMBERS))

        # One concurrent round: every member's model call had started before any could answer, one call each.
        for member in MEMBERS:
            together = self.markers / f"together-{member}"
            self.assertTrue(together.is_file() and json.loads(together.read_text()),
                            f"{member}'s model call did not overlap the other members' calls")
        calls = self.model_calls()
        self.assertEqual(sorted(call["member"] for call in calls), sorted(MEMBERS))
        self.assertEqual(option(next(c["args"] for c in calls if c["member"] == "claude"), "--model"), "fable")

        # Byte-identical common evidence, pinned in the report, and no member's answer in another's input.
        digests = report["input_digests"]
        received = {member: self.delivered(member) for member in MEMBERS}
        brief = received["codex"][1]["brief.txt"]
        self.assertIn(QUESTION, brief)
        self.assertEqual(digest(brief), digests["brief_sha256"])
        self.assertEqual(received["gemini"][1]["brief.txt"], brief)
        evidence = {}
        for member, (prompt, files) in received.items():
            evidence[member] = self.evidence_of(files)
            self.assertEqual(evidence[member].get("manifest.json"), digests["manifest_sha256"], member)
            self.assertEqual(evidence[member].get("evidence.json"), digests["evidence_sha256"], member)
            self.assertIn(brief.strip(), prompt, member)
            self.assertIn(EVIDENCE, files["evidence.json"])
            self.assertIn(MARKS["a_small.py"], files["source/a_small.py"])
            seen = prompt + json.dumps(files)
            for marker in PEER_MARKERS:
                self.assertNotIn(marker, seen, f"{member} received a peer's answer")
        self.assertEqual(evidence["claude"], evidence["codex"])
        self.assertEqual(evidence["codex"], evidence["gemini"])

        # Advice attributed to each member and model, each member's own supervised researcher run its provenance.
        advice = {row["member"]: row for row in report["advice"]}
        self.assertEqual(sorted(advice), sorted(MEMBERS))
        records = self.role_records()
        self.assertEqual(len(records), len(MEMBERS))
        for member in MEMBERS:
            row, run = advice[member], participants[member]["run"]
            self.assertEqual((participants[member]["model"], row["model"], row["run"]),
                             (MODEL_OF[member], MODEL_OF[member], run))
            self.assertIsInstance(row["text"], str)
            self.assertEqual(row["text"].strip(), REPLY_OF[member])
            record = records[run]
            self.assertEqual((record["driver"], record["role"], record["model"], record["outcome"], record["head"]),
                             (member, "researcher", MODEL_OF[member], "ok", self.head))
            self.assertEqual({key: record[key] for key in DIGESTS}, {key: digests[key] for key in DIGESTS})
        # Advice and provenance only: the plan-shaped answer is no plan, and nothing votes.
        self.assertFalse({"epic", "tasks", "plan", "consensus", "verdict", "quorum"} & set(report))

        # Usage as each provider reported it; Claude reported none, which stays unknown rather than zero.
        usage = report["usage"]
        self.assertIsNone(usage["claude"])
        self.assertIn(7, leaves(usage["codex"]))
        self.assertIn(410, leaves(usage["gemini"]))
        self.assertIsInstance(report["timing"], dict)

        self.assertFalse((self.root / "cmux.calls").exists(), "council opened a cmux pane")
        self.assert_released()

    def test_unavailable_members_are_skipped_before_prompt(self):
        # Codex is denied: the project declares sensitive data and opts in to Gemini only. Gemini passes its
        # readiness checks, but its start refuses because agy no longer lists the verified model.
        self.commit_settings({"HARNESS_SENSITIVE_PATHS": "private/**", "HARNESS_GEMINI_DATA": "allow"})
        self.discover("a_small.py")
        self.providers(models=[pair for pair in MODELS if pair[0] != PLANNING_MODEL])
        denied = self.readiness("codex")
        self.assertIs(denied["ready"], False)
        self.assertIs(self.readiness("gemini")["ready"], True)
        report = self.report(self.council("claude,codex,gemini"))
        self.assertEqual([row["member"] for row in report["participants"]], ["claude"])
        self.assertEqual([(row["member"], row["text"].strip()) for row in report["advice"]],
                         [("claude", CLAUDE_ADVICE)])
        skipped = {row["member"]: row["reason"] for row in report["skipped"]}
        self.assertEqual(sorted(skipped), ["codex", "gemini"])
        self.assertIn(denied["reason"], skipped["codex"])
        self.assertTrue(skipped["gemini"].strip())
        self.assertEqual([call["member"] for call in self.model_calls()], ["claude"])
        self.assertEqual(self.rows(self.root / "calls"), [], "a denied Codex received a prompt")
        self.assertEqual([c for c in self.rows(self.root / "agy.calls") if c.get("prompt") is not None], [],
                         "a refused Gemini received a prompt")
        self.assertEqual([record["driver"] for record in self.role_records().values()], ["claude"])
        self.assert_released()

        # Nobody may take part: Claude signed out, Codex still denied, Gemini held. An honest empty round, exit 0.
        self.fresh_calls()
        self.providers()
        self.control(logged_out=["claude"])
        self.hold("gemini")
        expected = {member: self.readiness(member) for member in MEMBERS}
        self.assertFalse(any(state["ready"] for state in expected.values()), expected)
        report = self.report(self.council("claude,codex,gemini"))
        self.assertEqual((report["participants"], report["advice"]), ([], []))
        skipped = {row["member"]: row["reason"] for row in report["skipped"]}
        self.assertEqual(sorted(skipped), sorted(MEMBERS))
        for member, state in expected.items():
            self.assertIn(state["reason"], skipped[member], member)
        self.assertEqual(self.model_calls(), [])
        self.assertEqual(len(self.role_records()), 1, "a member that was not ready got a run")
        self.assert_released()

    def test_input_limit_reduction_happens_once(self):
        self.discover(*SOURCES)
        env = dict(self.environment, HARNESS_COUNCIL_INPUT_LIMITS=json.dumps(LIMITS))
        # The smallest limit among the members that take part: Gemini's, then Codex's once Gemini is held.
        for held, kept in (((), {"a_small.py"}), (("gemini",), {"a_small.py", "b_medium.py"})):
            with self.subTest(held=held):
                self.fresh_calls()
                for member in held:
                    self.hold(member)
                members = [member for member in MEMBERS if member not in held]
                limit = min(LIMITS[member] for member in members)
                report = self.report(self.council("claude,codex,gemini", env=env))
                self.assertEqual(sorted(row["member"] for row in report["participants"]), members)
                self.assertEqual(sorted(row["member"] for row in report["skipped"]), list(held))
                digests = report["input_digests"]
                common = None
                for member in members:
                    prompt, files = self.delivered(member)
                    evidence = self.evidence_of(files)
                    common = evidence if common is None else common
                    self.assertEqual(evidence, common, f"{member} received member-specific evidence")
                    self.assertEqual(evidence["manifest.json"], digests["manifest_sha256"], member)
                    self.assertEqual(evidence["evidence.json"], digests["evidence_sha256"], member)
                    self.assertEqual({row["path"] for row in json.loads(files["manifest.json"])["files"]}, kept)
                    self.assertEqual({name[len("source/"):] for name in evidence if name.startswith("source/")},
                                     kept)
                    self.assertLessEqual(sum(len(files[name].encode("utf-8")) for name in evidence), limit)
                    seen = prompt + json.dumps(files)
                    for name in set(SOURCES) - kept:
                        self.assertNotIn(MARKS[name], seen, f"{member} received the omitted {name}")
                self.assertIn("omitted", report)
                omitted = {row["path"].removeprefix("source/"): row["reason"] for row in report["omitted"]}
                self.assertEqual(set(omitted), set(SOURCES) - kept)
                self.assertTrue(all(isinstance(reason, str) and reason.strip() for reason in omitted.values()))
                records = self.role_records()
                for row in report["participants"]:
                    self.assertEqual(records[row["run"]]["manifest_sha256"], digests["manifest_sha256"])
                self.assert_released()

    def test_cancel_ends_members_and_keeps_usage_unknown(self):
        self.discover("a_small.py")
        self.control(hang=True)
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sig.name):
                self.fresh_calls()
                before = set(self.role_records())
                council = subprocess.Popen(
                    [sys.executable, str(self.gpt), "council", "--bundle", str(self.bundle),
                     "--members", "claude,codex,gemini", "--json"], cwd=self.repo, env=self.environment,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
                self.addCleanup(self.end, council)
                ready = lambda: all((self.markers / f"ready-{member}").exists() for member in MEMBERS)
                wait_for(lambda: ready() or council.poll() is not None, timeout=60)
                self.assertTrue(ready(), f"the members' model calls never all started (council exit {council.poll()})")
                self.assertTrue(all(self.lease_held(member) for member in MEMBERS))

                council.send_signal(sig)
                out, err = council.communicate(timeout=60)
                self.assertNotIn("Traceback", err)
                self.assertNotEqual(council.returncode, 0, "a cancelled round reported success")
                self.assertTrue(wait_for(lambda: not any(self.lease_held(member) for member in MEMBERS), timeout=3),
                                "a member's descendant outlived the cancelled council")
                report = json.loads(out)
                self.assertEqual(sorted(row["member"] for row in report["participants"]), sorted(MEMBERS))
                self.assertEqual(report["advice"], [])
                for member in MEMBERS:
                    self.assertIn(member, report["usage"])
                    self.assertIsNone(report["usage"][member], f"{member}'s unknown usage was reported as a value")
                runs = [record for run, record in self.role_records().items() if run not in before]
                self.assertEqual(sorted(record["driver"] for record in runs), sorted(MEMBERS))
                for record in runs:
                    self.assertNotIn(record["outcome"], (None, "ok"), record)
                self.assert_released()

    def test_members_are_explicit_and_fable_only_by_name(self):
        self.discover("a_small.py")
        unnamed = subprocess.run([sys.executable, str(self.gpt), "council", "--bundle", str(self.bundle), "--json"],
                                 cwd=self.repo, env=self.environment, capture_output=True, text=True, timeout=60)
        self.assertEqual((unnamed.returncode, unnamed.stdout), (1, ""), unnamed.stderr)
        for members in ("claude,sonnet", ""):
            with self.subTest(members=members):
                p = self.in_process(self.gpt, "council", "--bundle", str(self.bundle), "--members", members, "--json")
                self.assertEqual((p.returncode, p.stdout), (1, ""), p.stderr)
        self.assertEqual(self.model_calls(), [])
        self.assertEqual(self.role_records(), {})
        help_text = self.in_process(self.gpt, "council", "--help")
        self.assertEqual(help_text.returncode, 0, help_text.stderr)
        for flag in ("--bundle", "--members"):
            self.assertIn(flag, help_text.stdout)

        # Settings that route Claude work to Fable elsewhere add no Claude member, and one member is no quorum gap.
        env = dict(self.environment, HARNESS_CODE_TIER="fable", HARNESS_REVIEW_TIER="fable")
        report = self.report(self.council("codex", env=env))
        self.assertEqual([row["member"] for row in report["participants"]], ["codex"])
        self.assertEqual(report["skipped"], [])
        self.assertEqual([(row["member"], row["model"]) for row in report["advice"]], [("codex", "gpt-6-astra")])
        self.assertEqual([call["member"] for call in self.model_calls()], ["codex"])
        self.assertEqual([record["driver"] for record in self.role_records().values()], ["codex"])
        self.assert_released()
